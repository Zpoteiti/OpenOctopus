"""M4.4 voice backend: STT, TTS, ephemeral realtime tokens + session cancel.

All upstream calls run AFTER the short-lived PostgreSQL session that resolved
the ``ModelConnection`` has closed, so no DB connection is ever held across
network I/O. Audio for realtime voice never flows through the VPS: we only
mint an ephemeral short-lived client secret and hand the client the provider
endpoint + the two thin realtime tool schemas.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    SessionCancelOut,
    VoiceRealtimeTokenOut,
    VoiceRealtimeTokenRequest,
    VoiceTranscriptionOut,
    VoiceTtsRequest,
)
from ovo_server.core.security import decrypt_secret
from ovo_server.models import (
    ModelConnection,
    Team,
    TeamMember,
    effective_model_capabilities,
)
from ovo_server.services.model_resolver import (
    ResolvedModelConfig,
    _can_use_org_connection,
    record_llm_usage,
)
from ovo_server.services.team_service import get_membership

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["voice"])
sessions_cancel_router = APIRouter(prefix="/teams", tags=["sessions"])

MemberGate = Annotated[None, Depends(require_team_member(None))]

_MAX_STT_UPLOAD_BYTES = 25 * 1024 * 1024
_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
_GEMINI_LIVE_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContent"
)
_TTS_MEDIA_TYPES: dict[str, str] = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "opus": "audio/opus",
}


@dataclass(frozen=True)
class VoiceConnection:
    """Ephemeral resolved connection snapshot (never persisted or logged)."""

    id: uuid.UUID
    owner_type: str
    owner_id: uuid.UUID
    provider: str
    base_url: str | None
    api_key: str | None
    default_model: str | None
    model_capabilities: tuple[str, ...]
    billed_to: str
    billed_org_id: uuid.UUID | None
    allowed_models: tuple[str, ...] = ()


def _connection_from_row(
    conn: ModelConnection,
    ctx: Ctx,
    *,
    billed_to: str,
    billed_org_id: uuid.UUID | None,
) -> VoiceConnection:
    return VoiceConnection(
        id=conn.id,
        owner_type=conn.owner_type,
        owner_id=conn.owner_id,
        provider=conn.provider,
        base_url=conn.base_url,
        api_key=decrypt_secret(conn.api_key, ctx.settings) if conn.api_key else None,
        default_model=conn.default_model,
        model_capabilities=tuple(effective_model_capabilities(conn.model_capabilities)),
        billed_to=billed_to,
        billed_org_id=billed_org_id,
        allowed_models=tuple(
            str(m).strip() for m in (conn.allowed_models or []) if str(m).strip()
        ),
    )


async def _load_explicit_connection(ctx: Ctx, connection_id: uuid.UUID) -> VoiceConnection:
    """Load one connection and enforce personal/org ACL."""
    from ovo_server.api.v2.model_config import _filter_org_connections_for_member

    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None:
            raise HTTPException(status_code=404, detail="model connection not found")
        if not conn.enabled:
            raise HTTPException(
                status_code=422,
                detail={"error": "connection_disabled", "message": "model connection is disabled"},
            )
        if conn.owner_type == "user":
            if conn.owner_id != ctx.user.user_id:
                raise HTTPException(status_code=403, detail="not authorized for this connection")
            billed_to = f"user:{ctx.user.user_id}"
            billed_org_id: uuid.UUID | None = None
        elif conn.owner_type == "org":
            team = await session.get(Team, conn.owner_id)
            membership = await get_membership(
                session, team_id=conn.owner_id, user_id=ctx.user.user_id
            )
            if team is None or membership is None:
                raise HTTPException(status_code=403, detail="not a team member")
            permitted = await _filter_org_connections_for_member(
                session, team=team, membership=membership, conns=[conn]
            )
            if not permitted or not await _can_use_org_connection(
                session, team=team, user_id=ctx.user.user_id, connection_id=conn.id
            ):
                raise HTTPException(status_code=403, detail="not authorized for this connection")
            billed_to = f"org:{conn.owner_id}"
            billed_org_id = conn.owner_id
        else:
            raise HTTPException(status_code=403, detail="unsupported connection owner type")
        return _connection_from_row(
            conn, ctx, billed_to=billed_to, billed_org_id=billed_org_id
        )


async def _auto_select_connection(ctx: Ctx, capability: str) -> VoiceConnection:
    """Pick the first user-accessible enabled connection declaring ``capability``."""
    from ovo_server.api.v2.model_config import _filter_org_connections_for_member

    async with ctx.database.session() as session:
        personal = (
            await session.execute(
                select(ModelConnection)
                .where(
                    ModelConnection.owner_type == "user",
                    ModelConnection.owner_id == ctx.user.user_id,
                    ModelConnection.enabled.is_(True),
                )
                .order_by(
                    ModelConnection.is_default.desc(), ModelConnection.updated_at.desc()
                )
            )
        ).scalars().all()
        candidates: list[tuple[ModelConnection, str, uuid.UUID | None]] = [
            (conn, f"user:{ctx.user.user_id}", None) for conn in personal
        ]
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
        for team in org_teams:
            membership = await get_membership(
                session, team_id=team.id, user_id=ctx.user.user_id
            )
            if membership is None:
                continue
            org_conns = (
                await session.execute(
                    select(ModelConnection)
                    .where(
                        ModelConnection.owner_type == "org",
                        ModelConnection.owner_id == team.id,
                        ModelConnection.enabled.is_(True),
                    )
                    .order_by(
                        ModelConnection.is_default.desc(), ModelConnection.updated_at.desc()
                    )
                )
            ).scalars().all()
            permitted = await _filter_org_connections_for_member(
                session, team=team, membership=membership, conns=list(org_conns)
            )
            for conn in permitted:
                candidates.append((conn, f"org:{team.id}", team.id))
        for conn, billed_to, billed_org_id in candidates:
            if capability not in effective_model_capabilities(conn.model_capabilities):
                continue
            return _connection_from_row(
                conn, ctx, billed_to=billed_to, billed_org_id=billed_org_id
            )
    raise HTTPException(
        status_code=422,
        detail={
            "error": "no_voice_model_configured",
            "capability": capability,
            "message": (
                f"configure a model connection declaring the '{capability}' capability"
            ),
        },
    )


async def _resolve_connection(
    ctx: Ctx,
    *,
    capability: str,
    connection_id: uuid.UUID | None,
) -> VoiceConnection:
    if connection_id is not None:
        conn = await _load_explicit_connection(ctx, connection_id)
        if capability not in conn.model_capabilities:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "capability_not_supported",
                    "capability": capability,
                    "message": (
                        f"this model connection does not declare the '{capability}' capability"
                    ),
                },
            )
        return conn
    return await _auto_select_connection(ctx, capability)


def _enforce_voice_model_allowed(conn: VoiceConnection, model: str) -> None:
    if conn.allowed_models and model.strip() not in conn.allowed_models:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "model_not_allowed",
                "message": f"model '{model}' is not in this connection's allowed list",
            },
        )


def _is_gemini(conn: VoiceConnection) -> bool:
    provider = conn.provider.strip().lower()
    base = (conn.base_url or "").lower()
    return (
        provider in {"gemini", "google", "google_genai", "google-gemini"}
        or "gemini" in provider
        or "google" in provider
        or "generativelanguage.googleapis.com" in base
    )


def _openai_base_url(conn: VoiceConnection, *, allow_private: bool = False) -> str:
    from ovo_server.services.ssrf import SsrfRefusedError, validate_mcp_url

    if conn.base_url and conn.base_url.strip():
        url = conn.base_url.strip().rstrip("/")
    else:
        provider = conn.provider.strip().lower()
        if provider == "openai" or provider.startswith("openai"):
            url = _DEFAULT_OPENAI_BASE_URL
        elif _is_gemini(conn):
            url = _DEFAULT_GEMINI_BASE_URL
        else:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "base_url_required",
                    "message": "this model connection requires a base_url for voice calls",
                },
            )
    try:
        validate_mcp_url(url, allow_private=allow_private)
    except SsrfRefusedError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "ssrf_refused",
                "message": f"voice base_url rejected by SSRF guard: {exc}",
            },
        ) from None
    return url


def _bearer_headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _new_http_client(timeout: float) -> httpx.AsyncClient:
    """Injectable/mockable httpx client factory for voice upstream calls."""
    return httpx.AsyncClient(timeout=timeout)


def _provider_error(conn: VoiceConnection, response: httpx.Response) -> HTTPException:
    text = ""
    try:
        text = response.text[:300]
    except Exception:  # noqa: BLE001 — best-effort error body
        text = ""
    if conn.api_key and conn.api_key in text:
        text = text.replace(conn.api_key, "[redacted]")
    message = f"voice provider returned HTTP {response.status_code}"
    if text.strip():
        message = f"{message}: {text.strip()}"
    return HTTPException(
        status_code=502,
        detail={"error": "provider_error", "message": message},
    )


async def _record_voice_usage(ctx: Ctx, conn: VoiceConnection, model_name: str) -> None:
    """Best-effort usage-ledger row for one voice call (never fails the request)."""
    resolved = ResolvedModelConfig(
        source="team" if conn.owner_type == "org" else "personal_byok",
        provider=conn.provider,
        model_name=model_name,
        api_key=None,
        base_url=conn.base_url,
        connection_id=conn.id,
        billed_to=conn.billed_to,
        billed_org_id=conn.billed_org_id,
    )
    try:
        async with ctx.database.session() as db:
            await record_llm_usage(
                db,
                resolved=resolved,
                invoker_user_id=ctx.user.user_id,
                session_id=None,
                input_tokens=0,
                output_tokens=0,
                total_tokens=0,
            )
            await db.commit()
    except Exception:  # noqa: BLE001 — usage logging is best-effort
        logger.debug("voice usage record skipped", exc_info=True)


# -- STT ----------------------------------------------------------------------------


@router.post("/stt", response_model=VoiceTranscriptionOut)
async def transcribe_audio(
    ctx: Ctx,
    file: Annotated[UploadFile, File(...)],
    model_connection_id: Annotated[uuid.UUID | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
    language: Annotated[str | None, Form()] = None,
) -> VoiceTranscriptionOut:
    """Transcribe an uploaded audio file through an OpenAI-compatible endpoint."""
    filename = file.filename or "audio.webm"
    content_type = file.content_type or "application/octet-stream"
    try:
        data = await file.read(_MAX_STT_UPLOAD_BYTES + 1)
    finally:
        await file.close()
    if len(data) > _MAX_STT_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "file_too_large",
                "max_bytes": _MAX_STT_UPLOAD_BYTES,
            },
        )
    if not data:
        raise HTTPException(status_code=422, detail={"error": "empty_file"})

    conn = await _resolve_connection(
        ctx, capability="stt", connection_id=model_connection_id
    )
    model_name = (
        (model or "").strip() or (conn.default_model or "").strip() or "whisper-1"
    )
    _enforce_voice_model_allowed(conn, model_name)
    base = _openai_base_url(conn, allow_private=ctx.settings.mcp_allow_private_urls)
    form: dict[str, str] = {"model": model_name}
    if language and language.strip():
        form["language"] = language.strip()
    try:
        async with _new_http_client(60.0) as client:
            response = await client.post(
                f"{base}/audio/transcriptions",
                headers=_bearer_headers(conn.api_key),
                files={"file": (filename, data, content_type)},
                data=form,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "provider_error", "message": str(exc)},
        ) from None
    if response.status_code >= 400:
        raise _provider_error(conn, response)
    try:
        payload = response.json()
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned invalid JSON",
            },
        ) from None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned an unexpected payload",
            },
        )
    text = payload.get("text")
    if not isinstance(text, str):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider response is missing text",
            },
        )
    raw_language = payload.get("language")
    detected_language = (
        raw_language if isinstance(raw_language, str) and raw_language else language
    )
    raw_duration = payload.get("duration")
    duration_seconds = (
        float(raw_duration) if isinstance(raw_duration, (int, float)) else None
    )
    await _record_voice_usage(ctx, conn, model_name)
    return VoiceTranscriptionOut(
        text=text,
        language=detected_language,
        duration_seconds=duration_seconds,
    )


# -- TTS ----------------------------------------------------------------------------


@router.post("/tts")
async def synthesize_speech(payload: VoiceTtsRequest, ctx: Ctx) -> Response:
    """Synthesize speech through an OpenAI-compatible endpoint; return audio bytes."""
    conn = await _resolve_connection(
        ctx, capability="tts", connection_id=payload.model_connection_id
    )
    model_name = (
        (payload.model or "").strip() or (conn.default_model or "").strip() or "tts-1"
    )
    _enforce_voice_model_allowed(conn, model_name)
    voice = (payload.voice or "").strip() or "alloy"
    base = _openai_base_url(conn, allow_private=ctx.settings.mcp_allow_private_urls)
    body = {
        "model": model_name,
        "input": payload.text,
        "voice": voice,
        "response_format": payload.format,
    }
    try:
        async with _new_http_client(60.0) as client:
            response = await client.post(
                f"{base}/audio/speech",
                headers=_bearer_headers(conn.api_key),
                json=body,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "provider_error", "message": str(exc)},
        ) from None
    if response.status_code >= 400:
        raise _provider_error(conn, response)
    media_type = _TTS_MEDIA_TYPES.get(payload.format, "application/octet-stream")
    upstream_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if upstream_type.startswith("audio/"):
        media_type = upstream_type
    await _record_voice_usage(ctx, conn, model_name)
    return Response(content=response.content, media_type=media_type)


# -- Realtime ephemeral token -------------------------------------------------------


def _realtime_tools_schema() -> list[dict[str, Any]]:
    """The two thin realtime tools; heavy work is delegated to the OvO brain."""
    return [
        {
            "type": "function",
            "name": "check_device_status",
            "description": (
                "Check whether the user's paired desktop device is online and "
                "which capabilities (screen/input/browser) are enabled."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {
                        "type": "string",
                        "description": "Optional device name or UUID.",
                    }
                },
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "ask_ovo_brain",
            "description": (
                "Delegate a complex desktop/cloud task to the full OvO agent "
                "brain and return its result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "The task to delegate to the OvO brain.",
                    }
                },
                "required": ["task"],
                "additionalProperties": False,
            },
        },
    ]


def _normalize_expires(value: Any) -> int | float | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def _extract_provider_token(
    data: dict[str, Any],
) -> tuple[str | None, int | float | str | None]:
    """Extract the ephemeral secret/expiry from OpenAI or Gemini response shapes."""
    secret: str | None = None
    expires_raw: Any = None
    client_secret = data.get("client_secret")
    if isinstance(client_secret, dict):
        for key in ("value", "secret", "client_secret", "token"):
            candidate = client_secret.get(key)
            if isinstance(candidate, str) and candidate:
                secret = candidate
                break
        expires_raw = client_secret.get("expires_at") or client_secret.get("expire_time")
    elif isinstance(client_secret, str) and client_secret:
        secret = client_secret
    if secret is None:
        for key in ("value", "token", "access_token", "name", "ephemeral_token", "secret"):
            candidate = data.get(key)
            if isinstance(candidate, str) and candidate:
                secret = candidate
                break
    if expires_raw is None:
        for key in ("expires_at", "expire_time", "expires_in", "expiration"):
            candidate = data.get(key)
            if candidate is not None:
                expires_raw = candidate
                break
    if secret is None:
        session = data.get("session")
        if isinstance(session, dict):
            return _extract_provider_token(session)
    return secret, _normalize_expires(expires_raw)


def _ws_base(base_url: str) -> str:
    if base_url.startswith("https://"):
        return "wss://" + base_url[len("https://") :]
    if base_url.startswith("http://"):
        return "ws://" + base_url[len("http://") :]
    return base_url


async def _mint_openai_realtime_token(
    conn: VoiceConnection,
    *,
    model: str,
    voice: str | None,
    tools_schema: list[dict[str, Any]],
    allow_private: bool = False,
) -> VoiceRealtimeTokenOut:
    base = _openai_base_url(conn, allow_private=allow_private)
    session_body: dict[str, Any] = {
        "model": model,
        "voice": (voice or "").strip() or "alloy",
        "modalities": ["audio", "text"],
        "tools": tools_schema,
    }
    headers = _bearer_headers(conn.api_key)
    try:
        async with _new_http_client(30.0) as client:
            response = await client.post(
                f"{base}/realtime/sessions", headers=headers, json=session_body
            )
            if response.status_code in (404, 405):
                response = await client.post(
                    f"{base}/realtime/client_secrets",
                    headers=headers,
                    json={"session": session_body},
                )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "provider_error", "message": str(exc)},
        ) from None
    if response.status_code >= 400:
        raise _provider_error(conn, response)
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned invalid JSON",
            },
        ) from None
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned an unexpected payload",
            },
        )
    secret, expires_at = _extract_provider_token(data)
    if not secret or (conn.api_key is not None and secret == conn.api_key):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider did not return an ephemeral client secret",
            },
        )
    endpoint_url = f"{_ws_base(base)}/realtime?model={quote(model, safe='')}"
    return VoiceRealtimeTokenOut(
        provider="openai_realtime",
        client_secret=secret,
        expires_at=expires_at,
        endpoint_url=endpoint_url,
        model=model,
        tools_schema=tools_schema,
    )


async def _mint_gemini_live_token(
    conn: VoiceConnection,
    *,
    model: str,
    voice: str | None,
    tools_schema: list[dict[str, Any]],
) -> VoiceRealtimeTokenOut:
    _ = voice  # Gemini Live voice is selected by the client session config.
    base = (
        conn.base_url.strip().rstrip("/")
        if conn.base_url and conn.base_url.strip()
        else _DEFAULT_GEMINI_BASE_URL
    )
    auth_url = (
        f"{base}/auth_tokens"
        if base.endswith("/v1alpha")
        else f"{base}/v1alpha/auth_tokens"
    )
    headers: dict[str, str] = {}
    if conn.api_key:
        headers["x-goog-api-key"] = conn.api_key
    expire_time = (datetime.now(UTC) + timedelta(minutes=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    body = {
        "uses": 1,
        "expire_time": expire_time,
        "live_connect_constraints": {
            "model": model if model.startswith("models/") else f"models/{model}"
        },
    }
    try:
        async with _new_http_client(30.0) as client:
            response = await client.post(auth_url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "provider_error", "message": str(exc)},
        ) from None
    if response.status_code >= 400:
        raise _provider_error(conn, response)
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned invalid JSON",
            },
        ) from None
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider returned an unexpected payload",
            },
        )
    secret, expires_at = _extract_provider_token(data)
    if not secret or (conn.api_key is not None and secret == conn.api_key):
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": "voice provider did not return an ephemeral client secret",
            },
        )
    return VoiceRealtimeTokenOut(
        provider="gemini_live",
        client_secret=secret,
        expires_at=expires_at,
        endpoint_url=_GEMINI_LIVE_ENDPOINT,
        model=model,
        tools_schema=tools_schema,
    )


@router.post("/realtime-token", response_model=VoiceRealtimeTokenOut)
async def mint_realtime_token(
    payload: VoiceRealtimeTokenRequest, ctx: Ctx
) -> VoiceRealtimeTokenOut:
    """Mint a short-lived realtime client secret (zero audio through the VPS)."""
    conn = await _load_explicit_connection(ctx, payload.model_connection_id)
    if "voice_realtime" not in conn.model_capabilities:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "capability_not_supported",
                "capability": "voice_realtime",
                "message": (
                    "this model connection does not declare the "
                    "'voice_realtime' capability"
                ),
            },
        )
    tools_schema = _realtime_tools_schema()
    model = payload.model.strip()
    _enforce_voice_model_allowed(conn, model)
    if _is_gemini(conn):
        return await _mint_gemini_live_token(
            conn,
            model=model,
            voice=payload.voice,
            tools_schema=tools_schema,
        )
    return await _mint_openai_realtime_token(
        conn,
        model=model,
        voice=payload.voice,
        tools_schema=tools_schema,
        allow_private=ctx.settings.mcp_allow_private_urls,
    )


# -- Session cancel -----------------------------------------------------------------


@sessions_cancel_router.post(
    "/{team_id}/sessions/{session_id}/cancel", response_model=SessionCancelOut
)
async def cancel_session(
    ctx: Ctx,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    _gate: MemberGate,
) -> SessionCancelOut:
    """Cancel the in-flight turn for this session (idempotent when idle)."""
    from ovo_server.api.v2.sessions import _require_session, cancel_active_turn

    await _require_session(ctx, team_id, session_id)
    cancelled = cancel_active_turn(session_id)
    return SessionCancelOut(cancelled=cancelled, session_id=str(session_id))
