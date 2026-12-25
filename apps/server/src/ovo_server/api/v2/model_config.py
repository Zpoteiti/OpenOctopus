"""Model configuration endpoints (unified model connections + resolve preview).

Encryption rule: ``api_key`` is AES-GCM encrypted before it touches the
database; every response exposes only ``api_key_set`` + ``api_key_masked``.
The plaintext key is never returned, logged or audited.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    ModelConfigTestOut,
    ModelConfigTestRequest,
    ModelConnectionCreateRequest,
    ModelConnectionOut,
    ModelConnectionUpdateRequest,
    ModelResolveOut,
)
from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import (
    ALLOWED_MODEL_CAPABILITIES,
    ModelConnection,
    OrgGroup,
    OrgGroupMember,
    Team,
    TeamMember,
    TeamRole,
)
from ovo_server.services.model_catalog import get_model_catalog
from ovo_server.services.model_resolver import (
    NoModelConfiguredError,
    ResolvedModelConfig,
    get_org_usage_summary,
    get_user_usage_summary,
    resolve_model_config,
)
from ovo_server.services.team_service import TeamMembership, get_membership

router = APIRouter(tags=["model-config"])

MemberGate = Annotated[None, Depends(require_team_member(None))]
AdminGate = Annotated[None, Depends(require_team_member(TeamRole.ADMIN))]

#: Label used for user-owned connections in unified model listings (v2.1).
_PERSONAL_OWNER_LABEL = "Personal"


def _masked(stored: str | None, settings: Settings) -> tuple[bool, str]:
    """``(api_key_set, masked)`` — plaintext decrypted only for masking."""
    if not stored:
        return False, ""
    return True, mask_secret(decrypt_secret(stored, settings))


async def _require_team_member(ctx: Ctx, team_id: uuid.UUID) -> None:
    """Membership gate for team-scoped model endpoints (404/403 semantics)."""
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        membership = await get_membership(session, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")


# -- resolve preview --------------------------------------------------------------------


@router.get("/teams/{team_id}/model-resolve", response_model=ModelResolveOut)
async def preview_model_resolution(ctx: Ctx, team_id: uuid.UUID) -> ModelResolveOut:
    """Show which resolver tier applies for the caller inside ``team_id``."""
    await _require_team_member(ctx, team_id)

    async with ctx.database.session() as session:
        try:
            resolved = await resolve_model_config(
                session, ctx.settings, team_id=team_id, user_id=ctx.user.user_id
            )
        except NoModelConfiguredError:
            raise HTTPException(status_code=404, detail="no model configured") from None
        await session.commit()

    return ModelResolveOut(
        source=resolved.source,
        provider=resolved.provider,
        model_name=resolved.model_name,
        base_url=resolved.base_url,
        api_key_set=bool(resolved.api_key),
    )


# -- connectivity probe (QA P2-10: "Test Connection" button) --------------------------

#: Hard wall-clock bound for the probe — a stalled provider must never pin the
#: request; the Settings UI shows the failure instead.
_TEST_CONNECTION_TIMEOUT_SECONDS = 30.0

_ALLOWED_REASONING_EFFORTS = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)


def _normalize_reasoning_efforts(levels: list[str] | None) -> list[str] | None:
    if levels is None:
        return None
    wanted = {str(item).strip().lower() for item in levels}
    return [level for level in _ALLOWED_REASONING_EFFORTS if level in wanted]


def _normalize_model_capabilities(capabilities: list[str] | None) -> list[str] | None:
    """Validate/dedup capability tags against the canonical allow-list."""
    if capabilities is None:
        return None
    wanted = {str(item).strip().lower() for item in capabilities}
    return [tag for tag in ALLOWED_MODEL_CAPABILITIES if tag in wanted]


def _default_probe_model(provider: str) -> str:
    models = get_model_catalog().list_models(provider)
    return models[0].id if models else ""


@router.post("/model-config/test", response_model=ModelConfigTestOut)
async def test_model_config(payload: ModelConfigTestRequest, ctx: Ctx) -> ModelConfigTestOut:
    """Lightweight connectivity probe for the model configuration form.

    Builds the model through the SAME construction path a real chat turn uses
    (factory slot first; provider alias normalization inside ``build_chat_model``)
    and issues one tiny prompt under a hard timeout. The plaintext API key is
    never echoed — only ``ok`` + latency + a short reply preview.

    Resolution order for the probe configuration:
    1. saved ``connection_id`` (decrypts stored key inside a short DB session);
    2. explicit ``api_key``/``base_url`` from the form (test before saving);
    3. when no key is given but ``team_id`` is, the team's resolved config;
    4. otherwise the form values as-is (defaulting catalog model when omitted).
    """
    from langchain_core.messages import HumanMessage

    from ovo_server.agent.model_router import ModelBuildError, build_chat_model

    if payload.connection_id is not None:
        async with ctx.database.session() as session:
            conn = await session.get(ModelConnection, payload.connection_id)
            if conn is None:
                raise HTTPException(status_code=404, detail="model connection not found")
            if conn.owner_type == "user":
                if conn.owner_id != ctx.user.user_id:
                    raise HTTPException(
                        status_code=403, detail="not authorized for this connection"
                    )
            elif conn.owner_type == "org":
                membership = await get_membership(
                    session, team_id=conn.owner_id, user_id=ctx.user.user_id
                )
                if membership is None:
                    raise HTTPException(status_code=403, detail="not a team member")
            else:
                raise HTTPException(status_code=403, detail="unsupported connection owner type")
            api_key = decrypt_secret(conn.api_key, ctx.settings) if conn.api_key else None
            probe_model = (
                payload.model_name.strip()
                or (conn.default_model or "").strip()
                or _default_probe_model(conn.provider)
            )
            if not probe_model:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "model_name_required",
                        "message": "specify a model name to probe this connection",
                    },
                )
            config = ResolvedModelConfig(
                source="saved_connection",
                provider=conn.provider,
                model_name=probe_model,
                api_key=api_key,
                base_url=conn.base_url,
                connection_id=conn.id,
            )
    elif payload.api_key or payload.base_url:
        probe_model = payload.model_name.strip() or _default_probe_model(payload.provider)
        if not probe_model:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "model_name_required",
                    "message": "specify a model name to probe this provider",
                },
            )
        config = ResolvedModelConfig(
            source="test_form",
            provider=payload.provider,
            model_name=probe_model,
            api_key=payload.api_key or None,
            base_url=payload.base_url or None,
        )
    elif payload.team_id is not None:
        await _require_team_member(ctx, payload.team_id)
        async with ctx.database.session() as session:
            try:
                config = await resolve_model_config(
                    session,
                    ctx.settings,
                    team_id=payload.team_id,
                    user_id=ctx.user.user_id,
                    required_capability=None,
                )
            except NoModelConfiguredError:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "no_model_configured",
                        "message": "no model configured for this team — save one first",
                    },
                ) from None
            await session.commit()
    else:
        probe_model = payload.model_name.strip() or _default_probe_model(payload.provider)
        if not probe_model:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "model_name_required",
                    "message": "specify a model name to probe this provider",
                },
            )
        config = ResolvedModelConfig(
            source="test_form",
            provider=payload.provider,
            model_name=probe_model,
            api_key=None,
            base_url=None,
        )

    if config.base_url:
        from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url

        try:
            validate_mcp_url(
                config.base_url, allow_private=ctx.settings.mcp_allow_private_urls
            )
        except SsrfRefusedError as exc:
            raise HTTPException(
                status_code=422,
                detail={"error": "invalid_base_url", "message": f"base_url refused: {exc.reason}"},
            ) from None

    try:
        model = build_chat_model(config)
    except ModelBuildError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "model_build_failed", "message": str(exc)},
        ) from None
    except Exception as exc:  # noqa: BLE001 — any construction failure is user-facing
        raise HTTPException(
            status_code=422,
            detail={
                "error": "model_build_failed",
                "message": f"cannot build the model: {exc}",
            },
        ) from None

    started = time.monotonic()
    try:
        result = await asyncio.wait_for(
            model.ainvoke([HumanMessage(content="Reply with exactly one word: pong")]),
            timeout=_TEST_CONNECTION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={
                "error": "probe_timeout",
                "message": "the provider did not answer within the probe window",
            },
        ) from None
    except Exception as exc:  # noqa: BLE001 — sanitize internal details
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": f"provider rejected the probe ({type(exc).__name__})",
            },
        ) from None

    from ovo_server.agent.runtime import extract_message_text

    latency_ms = int((time.monotonic() - started) * 1000)
    reply_preview = extract_message_text(result).strip()[:120]
    return ModelConfigTestOut(
        ok=True,
        provider=config.provider,
        model_name=config.model_name,
        latency_ms=latency_ms,
        reply_preview=reply_preview,
    )


# -- Step 4: catalog, multi-provider connections & immutable usage ledger ------------


def _connection_out(
    conn: ModelConnection, settings: Settings, *, owner_name: str | None = None
) -> ModelConnectionOut:
    key_set, key_masked = _masked(conn.api_key, settings)
    return ModelConnectionOut(
        id=conn.id,
        owner_type=conn.owner_type,
        owner_id=conn.owner_id,
        name=conn.name,
        provider=conn.provider,
        api_key_set=key_set,
        api_key_masked=key_masked,
        base_url=conn.base_url,
        default_model=conn.default_model,
        default_variant=conn.default_variant,
        allowed_models=conn.allowed_models,
        is_default=conn.is_default,
        enabled=conn.enabled,
        created_at=conn.created_at,
        updated_at=conn.updated_at,
        context_window=conn.context_window,
        supports_reasoning=(
            bool(conn.supports_reasoning) if conn.supports_reasoning is not None else None
        ),
        reasoning_effort_levels=(
            list(conn.reasoning_effort_levels)
            if conn.reasoning_effort_levels is not None
            else None
        ),
        model_capabilities=(
            list(conn.model_capabilities) if conn.model_capabilities is not None else None
        ),
        cost_input_per_1m=(
            float(conn.cost_input_per_1m) if conn.cost_input_per_1m is not None else None
        ),
        cost_output_per_1m=(
            float(conn.cost_output_per_1m) if conn.cost_output_per_1m is not None else None
        ),
        cost_cache_read_per_1m=(
            float(conn.cost_cache_read_per_1m)
            if conn.cost_cache_read_per_1m is not None
            else None
        ),
        cost_cache_write_per_1m=(
            float(conn.cost_cache_write_per_1m)
            if conn.cost_cache_write_per_1m is not None
            else None
        ),
        owner_name=owner_name,
    )


def _connection_metadata_fields(payload: ModelConnectionCreateRequest) -> dict[str, object]:
    """Custom metadata from a create request (Decimal for NUMERIC columns)."""
    efforts = _normalize_reasoning_efforts(payload.reasoning_effort_levels)
    supports_reasoning = payload.supports_reasoning
    if supports_reasoning is None and efforts is not None:
        supports_reasoning = bool(efforts)
    return {
        "context_window": payload.context_window,
        "supports_reasoning": supports_reasoning,
        "reasoning_effort_levels": efforts,
        "model_capabilities": _normalize_model_capabilities(payload.model_capabilities),
        "cost_input_per_1m": (
            Decimal(str(payload.cost_input_per_1m))
            if payload.cost_input_per_1m is not None
            else None
        ),
        "cost_output_per_1m": (
            Decimal(str(payload.cost_output_per_1m))
            if payload.cost_output_per_1m is not None
            else None
        ),
        "cost_cache_read_per_1m": (
            Decimal(str(payload.cost_cache_read_per_1m))
            if payload.cost_cache_read_per_1m is not None
            else None
        ),
        "cost_cache_write_per_1m": (
            Decimal(str(payload.cost_cache_write_per_1m))
            if payload.cost_cache_write_per_1m is not None
            else None
        ),
    }


def _apply_connection_metadata(
    conn: ModelConnection, payload: ModelConnectionUpdateRequest
) -> None:
    """Apply only the metadata fields present on an update request."""
    if payload.context_window is not None:
        conn.context_window = payload.context_window
    if payload.reasoning_effort_levels is not None:
        efforts = _normalize_reasoning_efforts(payload.reasoning_effort_levels)
        conn.reasoning_effort_levels = efforts
        if payload.supports_reasoning is None:
            conn.supports_reasoning = bool(efforts)
    if payload.supports_reasoning is not None:
        conn.supports_reasoning = payload.supports_reasoning
    if payload.model_capabilities is not None:
        conn.model_capabilities = _normalize_model_capabilities(payload.model_capabilities)
    if payload.cost_input_per_1m is not None:
        conn.cost_input_per_1m = Decimal(str(payload.cost_input_per_1m))
    if payload.cost_output_per_1m is not None:
        conn.cost_output_per_1m = Decimal(str(payload.cost_output_per_1m))
    if payload.cost_cache_read_per_1m is not None:
        conn.cost_cache_read_per_1m = Decimal(str(payload.cost_cache_read_per_1m))
    if payload.cost_cache_write_per_1m is not None:
        conn.cost_cache_write_per_1m = Decimal(str(payload.cost_cache_write_per_1m))


@router.get("/models/catalog")
async def get_catalog(ctx: Ctx) -> dict[str, object]:
    """Curated models.dev catalog with provider presets, profiles & pricing."""
    _ = ctx
    catalog = get_model_catalog()
    return {"providers": catalog.list_providers()}


async def _filter_org_connections_for_member(
    session: AsyncSession,
    *,
    team: Team,
    membership: TeamMembership,
    conns: list[ModelConnection],
) -> list[ModelConnection]:
    """v2.1 org-model visibility for one member (``conns`` already enabled-only):

    - ``ADMIN`` / ``OWNER`` -> every enabled org connection.
    - plain members       -> org-group whitelists: caller in NO groups -> all;
      ANY group with ``allowed_model_connection_ids IS NULL`` -> all; else the
      UNION of allowed ids across the caller's groups.
    """
    if membership.role in (TeamRole.ADMIN, TeamRole.OWNER):
        return conns

    group_rows = (
        await session.execute(
            select(OrgGroup)
            .join(OrgGroupMember, OrgGroupMember.group_id == OrgGroup.id)
            .where(OrgGroupMember.user_id == membership.user_id, OrgGroup.team_id == team.id)
        )
    ).scalars().all()
    if not group_rows:
        return conns

    union: set[str] | None = None
    for group in group_rows:
        if group.allowed_model_connection_ids is None:
            return conns
        if union is None:
            union = set()
        union.update(str(item) for item in group.allowed_model_connection_ids)
    if union is None:  # pragma: no cover — group_rows non-empty guarantees union
        return conns
    return [conn for conn in conns if str(conn.id) in union]


@router.get("/models/available")
async def list_available_models(
    ctx: Ctx, team_id: uuid.UUID | None = None
) -> dict[str, object]:
    """Grouped model connections callable by the user.

    v2.1 unified listing:

    - With ``team_id``: that org's connections, filtered by
      ``_filter_org_connections_for_member`` and tagged ``owner_name=<org>``.
    - Without ``team_id``: EVERY non-personal org the caller belongs to —
      permitted org connections tagged with the org name — PLUS the caller's
      enabled personal connections tagged ``"Personal"``.
    """
    org_conns: list[ModelConnectionOut] = []
    personal_conns: list[ModelConnectionOut] = []

    async with ctx.database.session() as session:
        if team_id is not None:
            team = await session.get(Team, team_id)
            if team is None:
                raise HTTPException(status_code=404, detail="team not found")
            membership = await get_membership(
                session, team_id=team_id, user_id=ctx.user.user_id
            )
            if membership is None:
                raise HTTPException(status_code=403, detail="not a team member")
            teams_with_roles = [(team, membership)]
        else:
            org_teams = (
                await session.execute(
                    select(Team)
                    .join(TeamMember, TeamMember.team_id == Team.id)
                    .where(
                        TeamMember.user_id == ctx.user.user_id,
                        Team.is_personal.is_(False),
                    )
                    .order_by(Team.name.asc())
                )
            ).scalars().all()
            teams_with_roles = []
            for team in org_teams:
                membership = await get_membership(
                    session, team_id=team.id, user_id=ctx.user.user_id
                )
                if membership is not None:
                    teams_with_roles.append((team, membership))

        for team, membership in teams_with_roles:
            res_org = await session.execute(
                select(ModelConnection)
                .where(
                    ModelConnection.owner_type == "org",
                    ModelConnection.owner_id == team.id,
                    ModelConnection.enabled.is_(True),
                )
                .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
            )
            permitted = await _filter_org_connections_for_member(
                session, team=team, membership=membership, conns=list(res_org.scalars().all())
            )
            org_conns.extend(
                _connection_out(conn, ctx.settings, owner_name=team.name) for conn in permitted
            )

        res_me = await session.execute(
            select(ModelConnection)
            .where(
                ModelConnection.owner_type == "user",
                ModelConnection.owner_id == ctx.user.user_id,
                ModelConnection.enabled.is_(True),
            )
            .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
        )
        personal_conns = [
            _connection_out(conn, ctx.settings, owner_name=_PERSONAL_OWNER_LABEL)
            for conn in res_me.scalars().all()
        ]

    return {
        "org": [c.model_dump(mode="json") for c in org_conns],
        "personal": [c.model_dump(mode="json") for c in personal_conns],
    }


async def _demote_connection_defaults(
    session: AsyncSession, *, owner_type: str, owner_id: uuid.UUID, exclude_id: uuid.UUID
) -> None:
    res = await session.execute(
        select(ModelConnection).where(
            ModelConnection.owner_type == owner_type,
            ModelConnection.owner_id == owner_id,
            ModelConnection.id != exclude_id,
            ModelConnection.is_default.is_(True),
        )
    )
    for sibling in res.scalars().all():
        sibling.is_default = False


def _validate_connection_base_url(base_url: str | None, settings: Settings) -> None:
    if not base_url or not base_url.strip():
        return
    from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url

    try:
        validate_mcp_url(base_url.strip(), allow_private=settings.mcp_allow_private_urls)
    except SsrfRefusedError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"base_url rejected by SSRF guard: {exc}",
        ) from None


async def _create_connection(
    ctx: Ctx,
    *,
    owner_type: str,
    owner_id: uuid.UUID,
    owner_name: str | None,
    payload: ModelConnectionCreateRequest,
) -> ModelConnectionOut:
    _validate_connection_base_url(payload.base_url, ctx.settings)
    async with ctx.database.session() as session:
        conn = ModelConnection(
            owner_type=owner_type,
            owner_id=owner_id,
            name=payload.name.strip(),
            provider=payload.provider.strip().lower(),
            api_key=encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None,
            base_url=payload.base_url,
            default_model=payload.default_model,
            default_variant=payload.default_variant,
            allowed_models=payload.allowed_models,
            is_default=payload.is_default,
            enabled=payload.enabled,
            created_by=ctx.user.user_id,
            **_connection_metadata_fields(payload),
        )
        session.add(conn)
        await session.flush()
        if payload.is_default:
            await _demote_connection_defaults(
                session, owner_type=owner_type, owner_id=owner_id, exclude_id=conn.id
            )
        out = _connection_out(conn, ctx.settings, owner_name=owner_name)
        await session.commit()
    return out


async def _update_connection(
    ctx: Ctx,
    *,
    owner_type: str,
    owner_id: uuid.UUID,
    owner_name: str | None,
    connection_id: uuid.UUID,
    payload: ModelConnectionUpdateRequest,
) -> ModelConnectionOut:
    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != owner_type or conn.owner_id != owner_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        if payload.name is not None:
            conn.name = payload.name.strip()
        if payload.api_key is not None:
            conn.api_key = (
                encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None
            )
        if payload.base_url is not None:
            _validate_connection_base_url(payload.base_url, ctx.settings)
            conn.base_url = payload.base_url or None
        if payload.default_model is not None:
            conn.default_model = payload.default_model or None
        if payload.default_variant is not None:
            conn.default_variant = payload.default_variant or None
        if payload.allowed_models is not None:
            conn.allowed_models = payload.allowed_models
        if payload.enabled is not None:
            conn.enabled = payload.enabled
        if payload.is_default is not None:
            conn.is_default = payload.is_default
            if payload.is_default:
                await _demote_connection_defaults(
                    session, owner_type=owner_type, owner_id=owner_id, exclude_id=conn.id
                )
        _apply_connection_metadata(conn, payload)
        await session.flush()
        await session.refresh(conn)
        out = _connection_out(conn, ctx.settings, owner_name=owner_name)
        await session.commit()
    return out


async def _delete_connection(
    ctx: Ctx, *, owner_type: str, owner_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != owner_type or conn.owner_id != owner_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        await session.delete(conn)
        await session.commit()


@router.get("/me/model-connections", response_model=list[ModelConnectionOut])
async def list_my_connections(ctx: Ctx) -> list[ModelConnectionOut]:
    async with ctx.database.session() as session:
        res = await session.execute(
            select(ModelConnection)
            .where(
                ModelConnection.owner_type == "user",
                ModelConnection.owner_id == ctx.user.user_id,
            )
            .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
        )
        return [
            _connection_out(c, ctx.settings, owner_name=_PERSONAL_OWNER_LABEL)
            for c in res.scalars().all()
        ]


@router.post("/me/model-connections", response_model=ModelConnectionOut, status_code=201)
async def create_my_connection(
    payload: ModelConnectionCreateRequest, ctx: Ctx
) -> ModelConnectionOut:
    return await _create_connection(
        ctx,
        owner_type="user",
        owner_id=ctx.user.user_id,
        owner_name=_PERSONAL_OWNER_LABEL,
        payload=payload,
    )


@router.patch("/me/model-connections/{connection_id}", response_model=ModelConnectionOut)
async def update_my_connection(
    connection_id: uuid.UUID, payload: ModelConnectionUpdateRequest, ctx: Ctx
) -> ModelConnectionOut:
    return await _update_connection(
        ctx,
        owner_type="user",
        owner_id=ctx.user.user_id,
        owner_name=_PERSONAL_OWNER_LABEL,
        connection_id=connection_id,
        payload=payload,
    )


@router.delete("/me/model-connections/{connection_id}", status_code=204)
async def delete_my_connection(connection_id: uuid.UUID, ctx: Ctx) -> None:
    await _delete_connection(
        ctx, owner_type="user", owner_id=ctx.user.user_id, connection_id=connection_id
    )


async def _org_name(ctx: Ctx, team_id: uuid.UUID) -> str | None:
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        return team.name if team else None


@router.get("/teams/{team_id}/model-connections", response_model=list[ModelConnectionOut])
async def list_org_connections(
    ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> list[ModelConnectionOut]:
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        res = await session.execute(
            select(ModelConnection)
            .where(
                ModelConnection.owner_type == "org",
                ModelConnection.owner_id == team_id,
            )
            .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
        )
        return [
            _connection_out(c, ctx.settings, owner_name=team.name if team else None)
            for c in res.scalars().all()
        ]


@router.post(
    "/teams/{team_id}/model-connections", response_model=ModelConnectionOut, status_code=201
)
async def create_org_connection(
    ctx: Ctx, team_id: uuid.UUID, payload: ModelConnectionCreateRequest, _gate: AdminGate
) -> ModelConnectionOut:
    return await _create_connection(
        ctx,
        owner_type="org",
        owner_id=team_id,
        owner_name=await _org_name(ctx, team_id),
        payload=payload,
    )


@router.patch(
    "/teams/{team_id}/model-connections/{connection_id}", response_model=ModelConnectionOut
)
async def update_org_connection(
    ctx: Ctx,
    team_id: uuid.UUID,
    connection_id: uuid.UUID,
    payload: ModelConnectionUpdateRequest,
    _gate: AdminGate,
) -> ModelConnectionOut:
    return await _update_connection(
        ctx,
        owner_type="org",
        owner_id=team_id,
        owner_name=await _org_name(ctx, team_id),
        connection_id=connection_id,
        payload=payload,
    )


@router.delete("/teams/{team_id}/model-connections/{connection_id}", status_code=204)
async def delete_org_connection(
    ctx: Ctx, team_id: uuid.UUID, connection_id: uuid.UUID, _gate: AdminGate
) -> None:
    await _delete_connection(
        ctx, owner_type="org", owner_id=team_id, connection_id=connection_id
    )


@router.get("/me/usage")
async def get_my_usage(
    ctx: Ctx, days: int = Query(default=30, ge=1, le=365)
) -> dict[str, object]:
    async with ctx.database.session() as session:
        return await get_user_usage_summary(session, user_id=ctx.user.user_id, days=days)


@router.get("/me/usage/overview")
async def get_my_usage_overview(
    ctx: Ctx,
    range: str = Query(default="all", pattern="^(all|30d|7d)$"),
    tz_offset_minutes: int = Query(default=0, ge=-720, le=840),
) -> dict[str, object]:
    from ovo_server.services.model_resolver import get_usage_overview

    async with ctx.database.session() as session:
        return await get_usage_overview(
            session,
            scope="me",
            user_id=ctx.user.user_id,
            range_key=range,  # type: ignore[arg-type]
            tz_offset_minutes=tz_offset_minutes,
        )


@router.get("/teams/{team_id}/usage")
async def get_org_usage(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    days: int = Query(default=30, ge=1, le=365),
) -> dict[str, object]:
    async with ctx.database.session() as session:
        return await get_org_usage_summary(session, org_id=team_id, days=days)


@router.get("/teams/{team_id}/usage/overview")
async def get_org_usage_overview(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: MemberGate,
    range: str = Query(default="all", pattern="^(all|30d|7d)$"),
    tz_offset_minutes: int = Query(default=0, ge=-720, le=840),
    user_id: uuid.UUID | None = None,
) -> dict[str, object]:
    from ovo_server.models import TeamMember, User
    from ovo_server.services.model_resolver import get_usage_overview

    async with ctx.database.session() as session:
        target_info: dict[str, object] | None = None
        if user_id is not None:
            tm = await session.get(TeamMember, (team_id, user_id))
            if tm is None:
                raise HTTPException(status_code=404, detail="member not found in organization")
            u = await session.get(User, user_id)
            if u is None:
                raise HTTPException(status_code=404, detail="user not found")
            target_info = {
                "user_id": str(u.id),
                "display_name": u.display_name,
                "role": tm.role.value,
            }
        data = await get_usage_overview(
            session,
            scope="org",
            user_id=ctx.user.user_id,
            org_id=team_id,
            target_user_id=user_id,
            range_key=range,  # type: ignore[arg-type]
            tz_offset_minutes=tz_offset_minutes,
        )
        if target_info is not None:
            data["target_user"] = target_info
        return data
