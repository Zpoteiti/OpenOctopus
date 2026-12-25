"""Built-in Wave 5A tools: web_search, web_fetch, parse_document, message, cron, file_transfer."""

from __future__ import annotations

import base64
import io
import json
import logging
import uuid
import zipfile
from datetime import UTC, datetime
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.channels.adapters import SendTransport, get_adapter
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.core.security import decrypt_secret
from ovo_server.models import (
    AutomationJob,
    ChannelConnection,
    ChannelSessionBinding,
    MemberRole,
    MessageKind,
    MessageRole,
    Session,
    Team,
    TeamMember,
    User,
)
from ovo_server.services import cloud_workspace, session_service
from ovo_server.services.audit import record_audit
from ovo_server.services.cron import CronError, next_after
from ovo_server.services.device_rpc import DeviceNotFoundError, DeviceRpcService
from ovo_server.services.document_parser import parse_cloud_document
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path
from ovo_server.services.web_tools import run_web_fetch, run_web_search

logger = logging.getLogger(__name__)


async def resolve_search_settings(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> tuple[bool, str]:
    """Return ``(native_search_enabled, effective_searxng_url)``."""
    team = await session.get(Team, team_id)
    user = await session.get(User, user_id) if user_id is not None else None
    team_enabled = bool(team.enable_native_search) if team is not None else True
    user_enabled = bool(user.enable_native_search) if user is not None else True
    effective_url = (
        team.searxng_url.strip()
        if (team is not None and team.searxng_url and team.searxng_url.strip())
        else settings.searxng_url
    )
    return (team_enabled and user_enabled), effective_url


def _parse_transfer_endpoint(raw: str) -> tuple[str, str | None, str]:
    """Parse ``/workspace/path`` or ``/device/<uuid>/path`` into ``(kind, device_id, rel_path)``."""
    cleaned = raw.strip()
    if cleaned.startswith("/workspace/"):
        return "cloud", None, normalize_relative_path(cleaned[len("/workspace/") :])
    if cleaned == "/workspace":
        return "cloud", None, "."
    if cleaned.startswith("/device/"):
        rest = cleaned[len("/device/") :]
        if "/" in rest:
            dev_id, sub = rest.split("/", 1)
        else:
            dev_id, sub = rest, "."
        uuid.UUID(dev_id)  # validate UUID syntax
        return "device", dev_id, normalize_relative_path(sub)
    raise ValueError(f"unsupported path '{raw}'; use '/workspace/...' or '/device/<uuid>/...'")


def _decrypt_channel_creds(stored: str, settings: Settings) -> dict[str, Any]:
    if not stored:
        return {}
    try:
        parsed = json.loads(decrypt_secret(stored, settings))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


async def _zip_cloud_dir(settings: Settings, team_id: str, rel_dir: str) -> bytes | None:
    entries = await cloud_workspace.list_directory(settings, team_id, rel_dir)
    if not entries:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in entries:
            if entry.is_dir:
                continue
            data, err = await cloud_workspace.read_bytes(settings, team_id, entry.path)
            if err is None and data is not None:
                zf.writestr(entry.path.lstrip("/"), data)
    return buf.getvalue()


def build_builtin_agent_tools(
    database: Database,
    bus: NatsBus,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    native_search_enabled: bool = True,
    searxng_url: str | None = None,
    channel_transport: SendTransport | None = None,
    is_group: bool = False,
) -> list[Any]:
    """Construct Wave 5A built-in tools for one agent turn."""
    effective_searxng_url = (searxng_url or settings.searxng_url).strip()
    tools: list[Any] = []

    if native_search_enabled:

        @tool(
            "web_search",
            description=(
                "Search the web using the configured SearXNG instance. Returns "
                "titles, URLs, and snippets wrapped as untrusted external data."
            ),
        )
        async def web_search(query: str, max_results: int = 5) -> str:
            try:
                return await run_web_search(
                    query,
                    searxng_url=effective_searxng_url,
                    max_results=max(1, min(10, max_results)),
                )
            except Exception as exc:  # noqa: BLE001
                return f"error: web_search failed: {exc}"

        tools.append(web_search)

    @tool(
        "web_fetch",
        description=(
            "Fetch a public web page safely (SSRF-checked) and extract clean main "
            "text/Markdown using trafilatura."
        ),
    )
    async def web_fetch(url: str) -> str:
        try:
            return await run_web_fetch(url, allow_private=settings.mcp_allow_private_urls)
        except Exception as exc:  # noqa: BLE001
            return f"error: web_fetch failed: {exc}"

    @tool(
        "parse_document",
        description=(
            "Parse an attachment or document stored in `/workspace/...` (supports "
            ".xlsx/.xlsm with sheet/merged/header/image summary, plus .docx/.pptx/"
            ".pdf/.html/.csv via MarkItDown)."
        ),
    )
    async def parse_document(path: str, sheet: str | None = None, max_rows: int = 50) -> str:
        try:
            return await parse_cloud_document(
                settings,
                team_id=team_id,
                path=path,
                sheet=sheet,
                max_rows=max(1, min(200, max_rows)),
            )
        except Exception as exc:  # noqa: BLE001
            return f"error: parse_document failed: {exc}"

    @tool(
        "message",
        description=(
            "Send a proactive message to the user or an IM channel. "
            "channel='ovo' (aliases: 'ovochat', 'main', 'web') delivers into the "
            "user's personal OvO main chat. Other targets resolve an IM channel "
            "(e.g. 'telegram', 'discord', 'slack', 'wecom', 'wechat', connection "
            "name, '<org name> <kind>', or connection UUID) across the user's "
            "joined organizations, and sync it into that channel's history. Pass "
            "channel='NO_ACTION' or 'NO_REPLY' during cron/heartbeat runs when "
            "everything is normal and nothing should be sent."
        ),
    )
    async def message(
        channel: str,
        content: str,
        chat_id: str | None = None,
        attachment_path: str | None = None,
    ) -> str:
        target = (channel or "").strip()
        if target.upper() in {"NO_ACTION", "NO_REPLY"}:
            async with database.session() as db:
                await record_audit(
                    db,
                    action="agent.message.no_action",
                    resource=f"teams/{team_id}",
                    user_id=user_id,
                    team_id=team_id,
                    detail={"note": content[:240]},
                )
                await db.commit()
            return json.dumps(
                {
                    "status": "no_action",
                    "instruction": "Stop immediately without further tool calls or messages.",
                }
            )

        if target.lower() in {"ovo", "ovochat", "main", "web"}:
            async with database.session() as db:
                main_session = await session_service.get_or_create_main_session(
                    db, user_id=user_id, fallback_team_id=team_id
                )
                main_team_id = main_session.team_id
                main_session_id = main_session.id
                main_thread_id = session_service.effective_thread_id(main_session)
                await session_service.store_message(
                    db,
                    team_id=main_team_id,
                    session_id=main_session_id,
                    author_id=None,
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.MESSAGE,
                    content=content,
                    detail={"channel": "ovo", "proactive": True},
                )
                await record_audit(
                    db,
                    action="agent.message.send",
                    resource=f"sessions/{main_session_id}",
                    user_id=user_id,
                    team_id=main_team_id,
                    session_id=main_session_id,
                    detail={"kind": "ovo", "status": "sent"},
                )
                await db.commit()

            await bus.publish_event(
                team_session_events_subject(str(main_team_id), str(main_session_id)),
                {
                    "type": "message.created",
                    "team_id": str(main_team_id),
                    "session_id": str(main_session_id),
                    "role": "assistant",
                    "channel": "ovo",
                },
            )
            try:
                from ovo_server.agent.runtime import AgentRuntime
                from ovo_server.services import pending_queue

                runtime = AgentRuntime(database, bus, settings)
                async with pending_queue.advisory_lock(
                    database, f"session_turn:{main_session_id}", try_only=True
                ) as acquired:
                    if acquired and (
                        await runtime.get_pending_approval(
                            main_session_id, thread_id=main_thread_id
                        )
                        is None
                    ):
                        await runtime.append_assistant_note(
                            thread_id=main_thread_id, content=content
                        )
            except Exception as exc:  # noqa: BLE001 — context sync is best-effort
                logger.debug("append ovo note skipped: %s", exc)
            return json.dumps(
                {
                    "status": "sent",
                    "channel": "ovo",
                    "session_id": str(main_session_id),
                }
            )

        # Resolve enabled ChannelConnection across the current team and every
        # team the user belongs to. Priority: exact UUID > exact name >
        # "<org name> <kind>" > kind; current team wins ties.
        async with database.session() as db:
            member_team_ids = list(
                (
                    await db.execute(
                        select(TeamMember.team_id).where(TeamMember.user_id == user_id)
                    )
                ).scalars().all()
            )
            candidate_team_ids: list[uuid.UUID] = [team_id]
            for tid in member_team_ids:
                if tid != team_id and tid not in candidate_team_ids:
                    candidate_team_ids.append(tid)
            team_rows = (
                await db.execute(select(Team).where(Team.id.in_(candidate_team_ids)))
            ).scalars().all()
            team_names = {team.id: team.name for team in team_rows}
            res = await db.execute(
                select(ChannelConnection)
                .where(
                    ChannelConnection.team_id.in_(candidate_team_ids),
                    ChannelConnection.enabled.is_(True),
                )
                .order_by(ChannelConnection.updated_at.desc())
            )
            conns = list(res.scalars().all())
            conns.sort(key=lambda c: 0 if c.team_id == team_id else 1)

            conn: ChannelConnection | None = None
            lowered = target.lower()
            compact = " ".join(lowered.split())
            for c in conns:
                if str(c.id) == target:
                    conn = c
                    break
            if conn is None:
                for c in conns:
                    if c.name.lower() == lowered:
                        conn = c
                        break
            if conn is None:
                for c in conns:
                    org_name = (team_names.get(c.team_id) or "").strip().lower()
                    if f"{org_name} {c.kind.lower()}".strip() == compact:
                        conn = c
                        break
            if conn is None:
                for c in conns:
                    if c.kind.lower() == lowered:
                        conn = c
                        break
            if conn is None:
                return json.dumps(
                    {"error": "channel_not_found", "message": f"no enabled channel '{target}'"}
                )

            owner_team_id = conn.team_id
            resolved_chat_id = (chat_id or "").strip()
            binding: ChannelSessionBinding | None = None
            if resolved_chat_id:
                binding = (
                    await db.execute(
                        select(ChannelSessionBinding).where(
                            ChannelSessionBinding.connection_id == conn.id,
                            ChannelSessionBinding.external_chat_id == resolved_chat_id,
                        )
                    )
                ).scalar_one_or_none()
            else:
                binding = (
                    await db.execute(
                        select(ChannelSessionBinding)
                        .where(ChannelSessionBinding.connection_id == conn.id)
                        .order_by(
                            ChannelSessionBinding.is_group.asc(),
                            ChannelSessionBinding.created_at.desc(),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if binding is not None:
                    resolved_chat_id = binding.external_chat_id

            if not resolved_chat_id:
                return json.dumps(
                    {
                        "error": "chat_id_required",
                        "message": "no prior chat binding found; pass chat_id explicitly",
                    }
                )

            # Ensure a bound session exists so the sent message lands in history.
            if binding is None:
                target_session = Session(
                    title=f"{conn.name}: {resolved_chat_id}"[:255],
                    team_id=owner_team_id,
                    created_by=conn.user_id,
                    is_group=False,
                    kind=session_service.SESSION_KIND_CHANNEL,
                )
                db.add(target_session)
                await db.flush()
                await session_service.add_session_member(
                    db,
                    session_id=target_session.id,
                    user_id=conn.user_id,
                    role=MemberRole.OWNER,
                )
                binding = ChannelSessionBinding(
                    connection_id=conn.id,
                    external_chat_id=resolved_chat_id,
                    session_id=target_session.id,
                    is_group=False,
                )
                db.add(binding)
                await db.flush()

            target_session_id = binding.session_id
            creds = _decrypt_channel_creds(conn.credentials, settings)
            conn_kind = conn.kind
            conn_id = conn.id
            await db.commit()

        outbound_text = content
        if attachment_path:
            try:
                rel = normalize_relative_path(
                    attachment_path.strip().removeprefix("/workspace/")
                )
                presigned = await cloud_workspace.agenerate_presigned_url(
                    settings, str(team_id), rel, method="get_object", expires_in=3600
                )
                outbound_text = f"{content}\n\nAttachment: {presigned}"
            except Exception as exc:  # noqa: BLE001
                logger.warning("attachment presign failed: %s", exc)

        try:
            adapter = get_adapter(conn_kind)
            status_code = await adapter.send(
                creds, resolved_chat_id, outbound_text, transport=channel_transport
            )
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": "send_failed", "message": str(exc)})

        # Sync the outbound proactive message into the target channel's history!
        async with database.session() as db:
            target_sess = await db.get(Session, target_session_id)
            target_thread_id = (
                session_service.effective_thread_id(target_sess)
                if target_sess is not None
                else target_session_id
            )
            await session_service.store_message(
                db,
                team_id=owner_team_id,
                session_id=target_session_id,
                author_id=None,
                role=MessageRole.ASSISTANT,
                kind=MessageKind.MESSAGE,
                content=outbound_text,
                detail={"channel": conn_kind, "connection_id": str(conn_id), "proactive": True},
            )
            await record_audit(
                db,
                action="agent.message.send",
                resource=f"channels/{conn_id}",
                user_id=user_id,
                team_id=owner_team_id,
                session_id=target_session_id,
                detail={"kind": conn_kind, "chat_id": resolved_chat_id, "status": status_code},
            )
            await db.commit()

        await bus.publish_event(
            team_session_events_subject(str(owner_team_id), str(target_session_id)),
            {
                "type": "message.created",
                "team_id": str(owner_team_id),
                "session_id": str(target_session_id),
                "role": "assistant",
                "channel": conn_kind,
            },
        )
        try:
            from ovo_server.agent.runtime import AgentRuntime
            from ovo_server.services import pending_queue

            runtime = AgentRuntime(database, bus, settings)
            async with (
                pending_queue.advisory_lock(
                    database, f"channel_session:{target_session_id}", try_only=True
                ) as ch_acquired,
                pending_queue.advisory_lock(
                    database, f"session_turn:{target_session_id}", try_only=True
                ) as turn_acquired,
            ):
                if (
                    ch_acquired
                    and turn_acquired
                    and await runtime.get_pending_approval(
                        target_session_id, thread_id=target_thread_id
                    )
                    is None
                ):
                    await runtime.append_assistant_note(
                        thread_id=target_thread_id, content=outbound_text
                    )
        except Exception as exc:  # noqa: BLE001 — context sync is best-effort
            logger.debug("append channel note skipped: %s", exc)
        return json.dumps(
            {
                "status": "sent",
                "channel": conn_kind,
                "chat_id": resolved_chat_id,
                "session_id": str(target_session_id),
                "team_id": str(owner_team_id),
                "http_status": status_code,
            }
        )

    @tool(
        "cron",
        description=(
            "Manage scheduled cron and heartbeat jobs for this organization. "
            "action: 'list' | 'create' | 'update' | 'delete'. cron_expression is "
            "standard 5-field UTC cron (e.g. '0 9 * * *')."
        ),
    )
    async def cron(
        action: str,
        name: str = "",
        cron_expression: str = "",
        prompt: str = "",
        kind: str = "cron",
        job_id: str = "",
        enabled: bool = True,
    ) -> str:
        act = (action or "").strip().lower()
        async with database.session() as db:
            if act == "list":
                rows = (
                    await db.execute(
                        select(AutomationJob)
                        .where(AutomationJob.team_id == team_id)
                        .order_by(AutomationJob.created_at.desc())
                    )
                ).scalars().all()
                return json.dumps(
                    [
                        {
                            "id": str(r.id),
                            "name": r.name,
                            "kind": r.kind,
                            "cron_expression": r.cron_expression,
                            "enabled": r.enabled,
                            "scheduled_at": r.scheduled_at.isoformat(),
                        }
                        for r in rows
                    ]
                )

            if act == "create":
                if kind not in ("cron", "heartbeat", "dream"):
                    return json.dumps({"error": "invalid_kind"})
                try:
                    sched = next_after(cron_expression, datetime.now(UTC))
                except CronError as exc:
                    return json.dumps({"error": "invalid_cron", "message": str(exc)})
                job = AutomationJob(
                    team_id=team_id,
                    kind=kind,
                    name=(name.strip() or f"{kind} job")[:128],
                    cron_expression=cron_expression.strip(),
                    payload={"prompt": prompt, "user_id": str(user_id)},
                    scheduled_at=sched,
                    enabled=enabled,
                )
                db.add(job)
                await db.flush()
                await record_audit(
                    db,
                    action="agent.cron.create",
                    resource=f"automations/{job.id}",
                    user_id=user_id,
                    team_id=team_id,
                    detail={"name": job.name, "kind": kind, "cron": cron_expression},
                )
                await db.commit()
                return json.dumps(
                    {
                        "id": str(job.id),
                        "name": job.name,
                        "kind": job.kind,
                        "cron_expression": job.cron_expression,
                        "scheduled_at": job.scheduled_at.isoformat(),
                    }
                )

            if act in ("update", "delete"):
                try:
                    jid = uuid.UUID(job_id.strip())
                except ValueError:
                    return json.dumps({"error": "invalid_job_id"})
                existing = await db.get(AutomationJob, jid)
                if existing is None or existing.team_id != team_id:
                    return json.dumps({"error": "job_not_found"})
                if act == "delete":
                    await db.delete(existing)
                    await db.commit()
                    return json.dumps({"deleted": str(jid)})
                if name.strip():
                    existing.name = name.strip()[:128]
                if cron_expression.strip():
                    try:
                        existing.scheduled_at = next_after(
                            cron_expression.strip(), datetime.now(UTC)
                        )
                    except CronError as exc:
                        return json.dumps({"error": "invalid_cron", "message": str(exc)})
                    existing.cron_expression = cron_expression.strip()
                if prompt:
                    existing.payload = {**(existing.payload or {}), "prompt": prompt}
                existing.enabled = enabled
                await db.commit()
                return json.dumps(
                    {
                        "id": str(existing.id),
                        "name": existing.name,
                        "enabled": existing.enabled,
                        "cron_expression": existing.cron_expression,
                    }
                )

        return json.dumps({"error": "unknown_action", "message": f"unsupported action '{act}'"})

    @tool(
        "file_transfer",
        description=(
            "Transfer files between `/workspace/...` and `/device/<uuid>/...` (or "
            "between two devices) using S3 staging and presigned URLs without "
            "putting binary bytes into the LLM context."
        ),
    )
    async def file_transfer(source: str, destination: str) -> str:
        try:
            src_kind, src_dev, src_rel = _parse_transfer_endpoint(source)
            dst_kind, dst_dev, dst_rel = _parse_transfer_endpoint(destination)
        except (ValueError, PathEscapeError) as exc:
            return json.dumps({"error": "invalid_path", "message": str(exc)})

        rpc = DeviceRpcService(database, bus, settings)
        staged_bytes: bytes | None = None
        is_zipped = False

        # -- Read from source ------------------------------------------------
        if src_kind == "cloud":
            raw, err = await cloud_workspace.read_bytes(settings, str(team_id), src_rel)
            if err is None and raw is not None:
                staged_bytes = raw
            else:
                zipped = await _zip_cloud_dir(settings, str(team_id), src_rel)
                if zipped is None:
                    return json.dumps({"error": "source_not_found", "source": source})
                staged_bytes = zipped
                is_zipped = True
        else:
            assert src_dev is not None
            try:
                res = await rpc.call(
                    team_id=team_id,
                    device_id=uuid.UUID(src_dev),
                    op="file.read",
                    payload={"path": src_rel, "offset": 0, "limit": 10_000_000},
                    user_id=user_id,
                )
            except DeviceNotFoundError:
                return json.dumps({"error": "device_not_accessible", "device_id": src_dev})
            if not res.ok:
                code = res.error.code if res.error else "device_error"
                msg = res.error.message if res.error else "read failed"
                return json.dumps({"error": code, "message": msg})
            file_data = res.result.get("file_data") or {}
            staged_bytes = str(file_data.get("content", "")).encode("utf-8")

        # Stage through S3 and mint a short-lived presigned GET URL.
        target_name = dst_rel if not is_zipped or dst_rel.endswith(".zip") else f"{dst_rel}.zip"
        stage_key = f"transfers/{uuid.uuid4().hex[:12]}.bin"
        await cloud_workspace.write_bytes(settings, str(team_id), stage_key, staged_bytes)
        presigned_get = await cloud_workspace.agenerate_presigned_url(
            settings, str(team_id), stage_key, method="get_object", expires_in=300
        )

        # -- Write to destination --------------------------------------------
        if dst_kind == "cloud":
            err = await cloud_workspace.write_bytes(
                settings, str(team_id), target_name, staged_bytes
            )
            if err is not None:
                return json.dumps({"error": "s3_write_failed", "message": err})
            return json.dumps(
                {
                    "status": "transferred",
                    "source": source,
                    "destination": f"/workspace/{target_name}",
                    "bytes": len(staged_bytes),
                    "zipped": is_zipped,
                    "presigned_url": presigned_get,
                }
            )

        assert dst_dev is not None
        if is_zipped:
            content_to_write = base64.b64encode(staged_bytes).decode("ascii")
        else:
            content_to_write = staged_bytes.decode("utf-8", errors="replace")
        try:
            wres = await rpc.call(
                team_id=team_id,
                device_id=uuid.UUID(dst_dev),
                op="file.write",
                payload={"path": target_name, "content": content_to_write},
                user_id=user_id,
            )
        except DeviceNotFoundError:
            return json.dumps({"error": "device_not_accessible", "device_id": dst_dev})
        if not wres.ok:
            code = wres.error.code if wres.error else "device_error"
            msg = wres.error.message if wres.error else "write failed"
            return json.dumps({"error": code, "message": msg})
        return json.dumps(
            {
                "status": "transferred",
                "source": source,
                "destination": f"/device/{dst_dev}/{target_name}",
                "bytes": len(staged_bytes),
                "zipped": is_zipped,
                "presigned_url": presigned_get,
            }
        )

    @tool(
        "memory_search",
        description=(
            "Search persistent memory (hybrid semantic + keyword). In group chats, "
            "only organization-shared memory is searched — personal memory is excluded."
        ),
    )
    async def memory_search(query: str, limit: int = 5) -> str:
        from ovo_server.core.embeddings import get_embedder
        from ovo_server.services import memory_service

        cleaned = (query or "").strip()
        if not cleaned:
            return json.dumps([])
        embedder = get_embedder(settings)
        async with database.session() as db:
            hits = await memory_service.hybrid_search_for_invoker(
                db,
                embedder,
                user_id=user_id,
                team_id=team_id,
                is_group=is_group,
                query=cleaned,
                limit=max(1, min(20, limit)),
            )
        return json.dumps(
            [
                {
                    "item_id": str(h.item_id),
                    "kind": h.kind,
                    "document_key": h.document_key,
                    "version": h.version,
                    "score": round(h.score, 4),
                    "content": h.content,
                }
                for h in hits
            ]
        )

    @tool(
        "memory_save",
        description=(
            "Save a note to persistent memory. scope must be 'personal' or 'org'. "
            "Personal memory writes are blocked inside group chats."
        ),
    )
    async def memory_save(content: str, scope: str = "personal", kind: str = "note") -> str:
        from ovo_server.core.embeddings import get_embedder
        from ovo_server.services import memory_service
        from ovo_server.services.team_service import get_personal_team

        cleaned = (content or "").strip()
        if not cleaned:
            return json.dumps({"error": "content_required"})
        normalized_scope = (scope or "personal").strip().lower()
        if normalized_scope not in (memory_service.SCOPE_PERSONAL, memory_service.SCOPE_ORG):
            return json.dumps({"error": "invalid_scope", "allowed": ["personal", "org"]})
        if is_group and normalized_scope == memory_service.SCOPE_PERSONAL:
            return json.dumps({"error": "personal_memory_blocked_in_group_chat"})
        embedder = get_embedder(settings)
        normalized_kind = (kind or "note").strip()[:32] or "note"
        async with database.session() as db:
            if normalized_scope == memory_service.SCOPE_PERSONAL:
                personal = await get_personal_team(db, user_id=user_id)
                if personal is None:
                    return json.dumps({"error": "personal_workspace_not_found"})
                target_team_id = personal.id
            else:
                target_team_id = team_id
            item = await memory_service.add_note(
                db,
                embedder,
                team_id=target_team_id,
                user_id=user_id,
                content=cleaned,
                kind=normalized_kind,
                scope=normalized_scope,
            )
            await record_audit(
                db,
                action="agent.memory.save",
                resource=f"memory/{item.id}",
                user_id=user_id,
                team_id=target_team_id,
                detail={"scope": normalized_scope, "kind": normalized_kind},
            )
            await db.commit()
        return json.dumps({"saved": True, "item_id": str(item.id), "scope": normalized_scope})

    @tool(
        "memory_update_doc",
        description=(
            "Create a new version of MEMORY.md (scope: 'personal' or 'org'). "
            "SOUL.md is strictly user-editable only and cannot be edited by the agent. "
            "Personal memory writes are blocked inside group chats."
        ),
    )
    async def memory_update_doc(
        document_key: str, content: str, scope: str = "personal"
    ) -> str:
        from ovo_server.core.embeddings import get_embedder
        from ovo_server.services import memory_service

        key = (document_key or "").strip()
        if key == "SOUL.md":
            return json.dumps(
                {
                    "error": "soul_md_is_user_only",
                    "message": (
                        "SOUL.md can only be edited by the user; "
                        "the agent may only update MEMORY.md."
                    ),
                }
            )
        if key != "MEMORY.md":
            return json.dumps({"error": "invalid_document_key", "allowed": ["MEMORY.md"]})
        normalized_scope = (scope or "personal").strip().lower()
        if normalized_scope not in (memory_service.SCOPE_PERSONAL, memory_service.SCOPE_ORG):
            return json.dumps({"error": "invalid_scope", "allowed": ["personal", "org"]})
        if is_group and normalized_scope == memory_service.SCOPE_PERSONAL:
            return json.dumps({"error": "personal_memory_blocked_in_group_chat"})
        cleaned = (content or "").strip()
        if not cleaned:
            return json.dumps({"error": "content_required"})
        embedder = get_embedder(settings)
        async with database.session() as db:
            if normalized_scope == memory_service.SCOPE_PERSONAL:
                item = await memory_service.put_personal_document(
                    db, embedder, user_id=user_id, document_key=key, content=cleaned
                )
            else:
                item = await memory_service.put_document(
                    db,
                    embedder,
                    team_id=team_id,
                    user_id=user_id,
                    document_key=key,
                    content=cleaned,
                    scope=memory_service.SCOPE_ORG,
                )
            await record_audit(
                db,
                action="agent.memory.update_doc",
                resource=f"memory/{key}",
                user_id=user_id,
                team_id=item.team_id,
                detail={"scope": normalized_scope, "version": item.version},
            )
            await db.commit()
        return json.dumps(
            {
                "updated": True,
                "document_key": key,
                "scope": normalized_scope,
                "version": item.version,
            }
        )

    tools.extend(
        [
            web_fetch,
            parse_document,
            message,
            cron,
            file_transfer,
            memory_search,
            memory_save,
            memory_update_doc,
        ]
    )
    return tools
