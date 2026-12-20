"""Model configuration endpoints (BYOK + team config + resolve preview).

Encryption rule: ``api_key`` is AES-GCM encrypted before it touches the
database; every response exposes only ``api_key_set`` + ``api_key_masked``.
The plaintext key is never returned, logged or audited.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from ovo_server.api.deps import Ctx, require_team_member
from ovo_server.api.schemas import (
    ModelConfigOut,
    ModelConfigUpsertRequest,
    ModelResolveOut,
    PersonalModelConfigOut,
)
from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import Team, TeamModelConfig, TeamRole, UserModelConfig
from ovo_server.services.model_resolver import (
    NoModelConfiguredError,
    TrialExhaustedError,
    resolve_model_config,
)
from ovo_server.services.team_service import get_membership

router = APIRouter(tags=["model-config"])

MemberGate = Annotated[None, Depends(require_team_member(None))]
AdminGate = Annotated[None, Depends(require_team_member(TeamRole.ADMIN))]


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
        config.is_default = payload.is_default
        if payload.daily_budget_usd is not None:
            config.daily_budget_usd = Decimal(str(payload.daily_budget_usd))
        else:
            config.daily_budget_usd = None
        if payload.is_default:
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
