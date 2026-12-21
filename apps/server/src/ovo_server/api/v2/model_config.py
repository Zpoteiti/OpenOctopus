"""Model configuration endpoints (BYOK + team config + resolve preview).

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
    ModelConfigOut,
    ModelConfigTestOut,
    ModelConfigTestRequest,
    ModelConfigUpsertRequest,
    ModelConnectionCreateRequest,
    ModelConnectionOut,
    ModelConnectionUpdateRequest,
    ModelResolveOut,
    PersonalModelConfigOut,
)
from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import (
    ModelConnection,
    OrgGroup,
    OrgGroupMember,
    Team,
    TeamMember,
    TeamModelConfig,
    TeamRole,
    UserModelConfig,
)
from ovo_server.services.model_catalog import get_model_catalog
from ovo_server.services.model_resolver import (
    NoModelConfiguredError,
    ResolvedModelConfig,
    TrialExhaustedError,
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


def _team_config_out(config: TeamModelConfig, settings: Settings) -> ModelConfigOut:
    key_set, key_masked = _masked(config.api_key, settings)
    return ModelConfigOut(
        id=config.id,
        provider=config.provider,
        model_name=config.model_name,
        api_key_set=key_set,
        api_key_masked=key_masked,
        base_url=config.base_url,
        is_default=config.is_default,
        daily_budget_usd=(
            float(config.daily_budget_usd) if config.daily_budget_usd is not None else None
        ),
    )


def _user_config_out(config: UserModelConfig, settings: Settings) -> PersonalModelConfigOut:
    key_set, key_masked = _masked(config.api_key, settings)
    return PersonalModelConfigOut(
        id=config.id,
        provider=config.provider,
        model_name=config.model_name,
        api_key_set=key_set,
        api_key_masked=key_masked,
        base_url=config.base_url,
        is_default=config.is_default,
        user_id=config.user_id,
        team_id=config.team_id,
    )


async def _require_team_member(ctx: Ctx, team_id: uuid.UUID) -> None:
    """Membership gate for team-scoped model endpoints (404/403 semantics)."""
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="team not found")
        membership = await get_membership(session, team_id=team_id, user_id=ctx.user.user_id)
        if membership is None:
            raise HTTPException(status_code=403, detail="not a team member")


# -- personal BYOK -------------------------------------------------------------------


@router.get("/me/model-config", response_model=list[PersonalModelConfigOut])
async def list_my_model_configs(ctx: Ctx) -> list[PersonalModelConfigOut]:
    """The caller's BYOK configs (masked keys only)."""
    async with ctx.database.session() as session:
        result = await session.execute(
            select(UserModelConfig)
            .where(UserModelConfig.user_id == ctx.user.user_id)
            .order_by(UserModelConfig.is_default.desc(), UserModelConfig.updated_at.desc())
        )
        configs = list(result.scalars().all())
        out = [_user_config_out(c, ctx.settings) for c in configs]
        await session.commit()
    return out


@router.put("/me/model-config", response_model=PersonalModelConfigOut)
async def upsert_my_model_config(
    payload: ModelConfigUpsertRequest, ctx: Ctx
) -> PersonalModelConfigOut:
    """Create or update one of the caller's BYOK configs (key encrypted)."""
    async with ctx.database.session() as session:
        existing = await session.execute(
            select(UserModelConfig).where(
                UserModelConfig.user_id == ctx.user.user_id,
                UserModelConfig.provider == payload.provider,
                UserModelConfig.model_name == payload.model_name,
            )
        )
        config = existing.scalar_one_or_none()
        if config is None:
            config = UserModelConfig(
                user_id=ctx.user.user_id,
                provider=payload.provider,
                model_name=payload.model_name,
            )
            session.add(config)

        config.api_key = (
            encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None
        )
        config.base_url = payload.base_url
        config.is_default = payload.is_default
        if payload.is_default:
            # Demote sibling defaults so exactly one default remains.
            siblings = await session.execute(
                select(UserModelConfig).where(
                    UserModelConfig.user_id == ctx.user.user_id,
                    UserModelConfig.id != config.id,
                    UserModelConfig.is_default.is_(True),
                )
            )
            for sibling in siblings.scalars().all():
                sibling.is_default = False

        await session.flush()
        out = _user_config_out(config, ctx.settings)
        await session.commit()
    return out


@router.delete("/me/model-config/{config_id}", status_code=204)
async def delete_my_model_config(ctx: Ctx, config_id: uuid.UUID) -> None:
    """Remove one of the caller's BYOK configs."""
    async with ctx.database.session() as session:
        config = await session.get(UserModelConfig, config_id)
        if config is None or config.user_id != ctx.user.user_id:
            raise HTTPException(status_code=404, detail="model config not found")
        await session.delete(config)
        await session.commit()


# -- team configuration ---------------------------------------------------------------


@router.get("/teams/{team_id}/model-config", response_model=list[ModelConfigOut])
async def list_team_model_configs(
    ctx: Ctx, team_id: uuid.UUID, _gate: MemberGate
) -> list[ModelConfigOut]:
    """Team-level model configs (masked keys; member-visible read)."""
    async with ctx.database.session() as session:
        result = await session.execute(
            select(TeamModelConfig)
            .where(TeamModelConfig.team_id == team_id)
            .order_by(TeamModelConfig.is_default.desc(), TeamModelConfig.updated_at.desc())
        )
        configs = list(result.scalars().all())
        out = [_team_config_out(c, ctx.settings) for c in configs]
        await session.commit()
    return out


@router.put("/teams/{team_id}/model-config", response_model=ModelConfigOut)
async def upsert_team_model_config(
    ctx: Ctx,
    team_id: uuid.UUID,
    payload: ModelConfigUpsertRequest,
    _gate: AdminGate,
) -> ModelConfigOut:
    """Create or update a team model config (admin+; key encrypted)."""
    async with ctx.database.session() as session:
        existing = await session.execute(
            select(TeamModelConfig).where(
                TeamModelConfig.team_id == team_id,
                TeamModelConfig.provider == payload.provider,
                TeamModelConfig.model_name == payload.model_name,
            )
        )
        config = existing.scalar_one_or_none()
        if config is None:
            config = TeamModelConfig(
                team_id=team_id, provider=payload.provider, model_name=payload.model_name
            )
            session.add(config)

        config.api_key = (
            encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None
        )
        config.base_url = payload.base_url
        effective_default = payload.is_default
        if not effective_default:
            existing_default = await session.execute(
                select(TeamModelConfig.id)
                .where(
                    TeamModelConfig.team_id == team_id,
                    TeamModelConfig.is_default.is_(True),
                    TeamModelConfig.id != config.id,
                )
                .limit(1)
            )
            if existing_default.scalar_one_or_none() is None:
                effective_default = True
        config.is_default = effective_default
        if payload.daily_budget_usd is not None:
            config.daily_budget_usd = Decimal(str(payload.daily_budget_usd))
        else:
            config.daily_budget_usd = None
        if effective_default:
            siblings = await session.execute(
                select(TeamModelConfig).where(
                    TeamModelConfig.team_id == team_id,
                    TeamModelConfig.id != config.id,
                    TeamModelConfig.is_default.is_(True),
                )
            )
            for sibling in siblings.scalars().all():
                sibling.is_default = False

        await session.flush()
        out = _team_config_out(config, ctx.settings)
        await session.commit()
    return out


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
        except TrialExhaustedError as exc:
            raise HTTPException(
                status_code=429,
                detail={"error": "trial exhausted", "reason": exc.reason},
            ) from None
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


@router.post("/model-config/test", response_model=ModelConfigTestOut)
async def test_model_config(payload: ModelConfigTestRequest, ctx: Ctx) -> ModelConfigTestOut:
    """Lightweight connectivity probe for the model configuration form.

    Builds the model through the SAME construction path a real chat turn uses
    (factory slot first; provider alias normalization inside ``build_chat_model``)
    and issues one tiny prompt under a hard timeout. The plaintext API key is
    never echoed — only ``ok`` + latency + a short reply preview.

    Resolution order for the probe configuration:
    1. explicit ``api_key``/``base_url`` from the form (test before saving);
    2. when no key is given but ``team_id`` is, the team's resolved config;
    3. otherwise the form values as-is (likely a provider auth error — shown).
    """
    from langchain_core.messages import HumanMessage

    from ovo_server.agent.model_router import ModelBuildError, build_chat_model

    if payload.api_key or payload.base_url:
        config = ResolvedModelConfig(
            source="test_form",
            provider=payload.provider,
            model_name=payload.model_name,
            api_key=payload.api_key or None,
            base_url=payload.base_url or None,
        )
    elif payload.team_id is not None:
        await _require_team_member(ctx, payload.team_id)
        async with ctx.database.session() as session:
            try:
                config = await resolve_model_config(
                    session, ctx.settings, team_id=payload.team_id, user_id=ctx.user.user_id
                )
            except NoModelConfiguredError:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "no_model_configured",
                        "message": "no model configured for this team — save one first",
                    },
                ) from None
            except TrialExhaustedError:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": "trial_exhausted",
                        "message": "trial pool exhausted — the probe cannot run",
                    },
                ) from None
            await session.commit()
    else:
        config = ResolvedModelConfig(
            source="test_form",
            provider=payload.provider,
            model_name=payload.model_name,
            api_key=None,
            base_url=None,
        )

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
    except Exception as exc:  # noqa: BLE001 — provider error surfaced verbatim
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "message": f"provider rejected the probe: {exc}",
            },
        ) from None

    latency_ms = int((time.monotonic() - started) * 1000)
    text = getattr(result, "text", None)
    reply_preview = (text if isinstance(text, str) else str(result)).strip()[:120]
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
        cost_input_per_1m=(
            float(conn.cost_input_per_1m) if conn.cost_input_per_1m is not None else None
        ),
        cost_output_per_1m=(
            float(conn.cost_output_per_1m) if conn.cost_output_per_1m is not None else None
        ),
        owner_name=owner_name,
    )


def _connection_metadata_fields(payload: ModelConnectionCreateRequest) -> dict[str, object]:
    """Custom metadata from a create request (Decimal for NUMERIC columns)."""
    return {
        "context_window": payload.context_window,
        "supports_reasoning": payload.supports_reasoning,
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
    }


def _apply_connection_metadata(
    conn: ModelConnection, payload: ModelConnectionUpdateRequest
) -> None:
    """Apply only the metadata fields present on an update request."""
    if payload.context_window is not None:
        conn.context_window = payload.context_window
    if payload.supports_reasoning is not None:
        conn.supports_reasoning = payload.supports_reasoning
    if payload.cost_input_per_1m is not None:
        conn.cost_input_per_1m = Decimal(str(payload.cost_input_per_1m))
    if payload.cost_output_per_1m is not None:
        conn.cost_output_per_1m = Decimal(str(payload.cost_output_per_1m))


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

    - ``ADMIN`` / ``OWNER``       -> every enabled org connection.
    - ``share_org_models=False``  -> nothing for regular members.
    - otherwise org-group whitelists: the caller in NO groups -> all; ANY group
      with ``allowed_model_connection_ids IS NULL`` -> all; else the UNION of
      allowed ids across the caller's groups.
    """
    if membership.role in (TeamRole.ADMIN, TeamRole.OWNER):
        return conns
    if not team.share_org_models:
        return []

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
    allow_byok = True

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
            allow_byok = bool(team.allow_member_byok or team.is_personal)
            res_org = await session.execute(
                select(ModelConnection)
                .where(
                    ModelConnection.owner_type == "org",
                    ModelConnection.owner_id == team_id,
                    ModelConnection.enabled.is_(True),
                )
                .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
            )
            permitted = await _filter_org_connections_for_member(
                session, team=team, membership=membership, conns=list(res_org.scalars().all())
            )
            org_conns = [
                _connection_out(conn, ctx.settings, owner_name=team.name) for conn in permitted
            ]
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
            for team in org_teams:
                membership = await get_membership(
                    session, team_id=team.id, user_id=ctx.user.user_id
                )
                if membership is None:  # pragma: no cover — joined above
                    continue
                res_org = await session.execute(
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
                permitted = await _filter_org_connections_for_member(
                    session, team=team, membership=membership, conns=list(res_org.scalars().all())
                )
                org_conns.extend(
                    _connection_out(conn, ctx.settings, owner_name=team.name)
                    for conn in permitted
                )

        if allow_byok:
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
        "allow_member_byok": allow_byok,
    }


async def _demote_connection_defaults(
    session: object, *, owner_type: str, owner_id: uuid.UUID, exclude_id: uuid.UUID
) -> None:
    res = await session.execute(  # type: ignore[attr-defined]
        select(ModelConnection).where(
            ModelConnection.owner_type == owner_type,
            ModelConnection.owner_id == owner_id,
            ModelConnection.id != exclude_id,
            ModelConnection.is_default.is_(True),
        )
    )
    for sibling in res.scalars().all():
        sibling.is_default = False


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
        out = [
            _connection_out(c, ctx.settings, owner_name=_PERSONAL_OWNER_LABEL)
            for c in res.scalars().all()
        ]
    return out


@router.post("/me/model-connections", response_model=ModelConnectionOut, status_code=201)
async def create_my_connection(
    payload: ModelConnectionCreateRequest, ctx: Ctx
) -> ModelConnectionOut:
    async with ctx.database.session() as session:
        conn = ModelConnection(
            owner_type="user",
            owner_id=ctx.user.user_id,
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
                session, owner_type="user", owner_id=ctx.user.user_id, exclude_id=conn.id
            )
        out = _connection_out(conn, ctx.settings, owner_name=_PERSONAL_OWNER_LABEL)
        await session.commit()
    return out


@router.patch("/me/model-connections/{connection_id}", response_model=ModelConnectionOut)
async def update_my_connection(
    connection_id: uuid.UUID, payload: ModelConnectionUpdateRequest, ctx: Ctx
) -> ModelConnectionOut:
    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != "user" or conn.owner_id != ctx.user.user_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        if payload.name is not None:
            conn.name = payload.name.strip()
        if payload.api_key is not None:
            conn.api_key = (
                encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None
            )
        if payload.base_url is not None:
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
                    session, owner_type="user", owner_id=ctx.user.user_id, exclude_id=conn.id
                )
        _apply_connection_metadata(conn, payload)
        await session.flush()
        await session.refresh(conn)
        out = _connection_out(conn, ctx.settings, owner_name=_PERSONAL_OWNER_LABEL)
        await session.commit()
    return out


@router.delete("/me/model-connections/{connection_id}", status_code=204)
async def delete_my_connection(connection_id: uuid.UUID, ctx: Ctx) -> None:
    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != "user" or conn.owner_id != ctx.user.user_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        await session.delete(conn)
        await session.commit()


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
        out = [
            _connection_out(c, ctx.settings, owner_name=team.name if team else None)
            for c in res.scalars().all()
        ]
    return out


@router.post(
    "/teams/{team_id}/model-connections", response_model=ModelConnectionOut, status_code=201
)
async def create_org_connection(
    ctx: Ctx, team_id: uuid.UUID, payload: ModelConnectionCreateRequest, _gate: AdminGate
) -> ModelConnectionOut:
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        conn = ModelConnection(
            owner_type="org",
            owner_id=team_id,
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
                session, owner_type="org", owner_id=team_id, exclude_id=conn.id
            )
        out = _connection_out(conn, ctx.settings, owner_name=team.name if team else None)
        await session.commit()
    return out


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
    async with ctx.database.session() as session:
        team = await session.get(Team, team_id)
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != "org" or conn.owner_id != team_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        if payload.name is not None:
            conn.name = payload.name.strip()
        if payload.api_key is not None:
            conn.api_key = (
                encrypt_secret(payload.api_key, ctx.settings) if payload.api_key else None
            )
        if payload.base_url is not None:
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
                    session, owner_type="org", owner_id=team_id, exclude_id=conn.id
                )
        _apply_connection_metadata(conn, payload)
        await session.flush()
        await session.refresh(conn)
        out = _connection_out(conn, ctx.settings, owner_name=team.name if team else None)
        await session.commit()
    return out


@router.delete("/teams/{team_id}/model-connections/{connection_id}", status_code=204)
async def delete_org_connection(
    ctx: Ctx, team_id: uuid.UUID, connection_id: uuid.UUID, _gate: AdminGate
) -> None:
    async with ctx.database.session() as session:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or conn.owner_type != "org" or conn.owner_id != team_id:
            raise HTTPException(status_code=404, detail="model connection not found")
        await session.delete(conn)
        await session.commit()


@router.get("/me/usage")
async def get_my_usage(
    ctx: Ctx, days: int = Query(default=30, ge=1, le=365)
) -> dict[str, object]:
    async with ctx.database.session() as session:
        return await get_user_usage_summary(session, user_id=ctx.user.user_id, days=days)


@router.get("/teams/{team_id}/usage")
async def get_org_usage(
    ctx: Ctx,
    team_id: uuid.UUID,
    _gate: AdminGate,
    days: int = Query(default=30, ge=1, le=365),
) -> dict[str, object]:
    async with ctx.database.session() as session:
        return await get_org_usage_summary(session, org_id=team_id, days=days)
