"""Instance-level endpoints: the platform trial policy (tier 3).

- ``GET  /api/v2/instance/trial-policy`` — any authenticated user.
- ``PUT  /api/v2/instance/trial-policy`` — platform admin only (bootstrap:
  the first registered user). The API key is encrypted at rest like every
  other secret; responses expose masked form only.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.api.deps import Ctx, require_platform_admin
from ovo_server.api.schemas import TrialPolicyOut, TrialPolicyUpdateRequest
from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret, encrypt_secret, mask_secret
from ovo_server.models import InstanceTrialPolicy
from ovo_server.services.audit import record_audit

router = APIRouter(prefix="/instance", tags=["instance"])


async def _load_policy(session: AsyncSession) -> InstanceTrialPolicy | None:
    result = await session.execute(select(InstanceTrialPolicy).limit(1))
    return result.scalar_one_or_none()


def _policy_out(policy: InstanceTrialPolicy, settings: Settings) -> TrialPolicyOut:
    stored = policy.api_key
    masked = mask_secret(decrypt_secret(stored, settings)) if stored else ""
    return TrialPolicyOut(
        enabled=policy.enabled,
        allow_user_org_creation=policy.allow_user_org_creation,
        max_rounds_per_user_per_day=policy.max_rounds_per_user_per_day,
        max_cost_usd_per_user_per_day=float(policy.max_cost_usd_per_user_per_day),
        provider=policy.provider,
        model_name=policy.model_name,
        api_key_set=bool(stored),
        api_key_masked=masked,
        base_url=policy.base_url,
    )


@router.get("/trial-policy", response_model=TrialPolicyOut)
async def get_trial_policy(ctx: Ctx) -> TrialPolicyOut:
    """Current trial pool configuration (masked key); materialized on first read."""
    async with ctx.database.session() as session:
        policy = await _load_policy(session)
        if policy is None:
            policy = InstanceTrialPolicy(
                enabled=ctx.settings.trial_enabled,
                allow_user_org_creation=ctx.settings.allow_user_org_creation,
                max_rounds_per_user_per_day=20,
                max_cost_usd_per_user_per_day=1,
                provider=ctx.settings.trial_default_provider,
                model_name=ctx.settings.trial_default_model,
                api_key=(
                    encrypt_secret(ctx.settings.trial_default_api_key, ctx.settings)
                    if ctx.settings.trial_default_api_key
                    else None
                ),
                base_url=ctx.settings.trial_default_base_url or None,
            )
            session.add(policy)
            await session.flush()
        out = _policy_out(policy, ctx.settings)
        await session.commit()
    return out


@router.put("/trial-policy", response_model=TrialPolicyOut)
async def update_trial_policy(payload: TrialPolicyUpdateRequest, ctx: Ctx) -> TrialPolicyOut:
    """Platform admin updates the trial pool (private deployments disable it)."""
    await require_platform_admin(ctx)

    async with ctx.database.session() as session:
        policy = await _load_policy(session)
        if policy is None:
            policy = InstanceTrialPolicy(
                enabled=True,
                max_rounds_per_user_per_day=20,
                max_cost_usd_per_user_per_day=1,
                provider=ctx.settings.trial_default_provider,
                model_name=ctx.settings.trial_default_model,
            )
            session.add(policy)

        if payload.enabled is not None:
            policy.enabled = payload.enabled
        if payload.allow_user_org_creation is not None:
            policy.allow_user_org_creation = payload.allow_user_org_creation
        if payload.max_rounds_per_user_per_day is not None:
            policy.max_rounds_per_user_per_day = payload.max_rounds_per_user_per_day
        if payload.max_cost_usd_per_user_per_day is not None:
            policy.max_cost_usd_per_user_per_day = Decimal(
                str(payload.max_cost_usd_per_user_per_day)
            )
        if payload.provider is not None:
            policy.provider = payload.provider
        if payload.model_name is not None:
            policy.model_name = payload.model_name
        if payload.base_url is not None:
            policy.base_url = payload.base_url
        if payload.api_key is not None:
            policy.api_key = encrypt_secret(payload.api_key, ctx.settings)

        await session.flush()
        await record_audit(
            session,
            action="instance.trial_policy.update",
            resource="instance/trial-policy",
            user_id=ctx.user.user_id,
            detail={
                "enabled": policy.enabled,
                "max_rounds_per_user_per_day": policy.max_rounds_per_user_per_day,
            },
        )
        out = _policy_out(policy, ctx.settings)
        await session.commit()
    return out
