"""Three-tier model resolution (Phase 1 core product rule).

Priority order (exactly as specified in the Phase 1 roadmap):

1. **Personal BYOK** (``user_model_configs``) — used only when the current
   team has ``allow_member_byok=True`` AND the user has configured a model.
2. **Team configuration** (``team_model_configs``) — configured once by any
   authorized member, shared by the whole team, protected by a daily budget.
3. **Platform trial pool** (``instance_trial_policies`` + ``trial_usage_daily``)
   — public-beta fallback with strict per-user daily round/cost limits;
   disabled entirely on private deployments (``enabled=False``).

The resolved API key is decrypted here and stays in memory only; callers must
never log or serialize it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret
from ovo_server.models import (
    InstanceTrialPolicy,
    Team,
    TeamModelConfig,
    TrialUsageDaily,
    UserModelConfig,
)

MODEL_SOURCE_PERSONAL = "personal_byok"
MODEL_SOURCE_TEAM = "team"
MODEL_SOURCE_TRIAL = "trial"


@dataclass(frozen=True)
class ResolvedModelConfig:
    """Fully resolved model configuration ready for model construction.

    ``api_key`` is plaintext but must be treated as ephemeral: it is passed
    straight into ``init_chat_model`` and never persisted or logged.
    """

    source: str
    provider: str
    model_name: str
    api_key: str | None
    base_url: str | None


@dataclass(frozen=True)
class TrialLimit:
    """Per-user daily trial consumption snapshot."""

    rounds: int
    cost_usd: Decimal


class TrialExhaustedError(Exception):
    """The user exhausted their daily trial rounds or cost budget."""

    def __init__(self, reason: str, used: TrialLimit, limit: TrialLimit) -> None:
        super().__init__(f"trial exhausted: {reason}")
        self.reason = reason
        self.used = used
        self.limit = limit


class NoModelConfiguredError(Exception):
    """No tier produced a configuration (private deployment, nothing set)."""


async def resolve_model_config(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
) -> ResolvedModelConfig:
    """Resolve the effective model config for ``(team, user)``.

    Raises ``TrialExhaustedError`` when the trial tier is exhausted and
    ``NoModelConfiguredError`` when no tier applies.
    """
    team = await session.get(Team, team_id)
    if team is None:
        raise NoModelConfiguredError(f"unknown team {team_id}")

    # -- Tier 1: personal BYOK -------------------------------------------------
    if team.allow_member_byok:
        personal = await _load_personal_config(session, team_id=team_id, user_id=user_id)
        if personal is not None:
            return ResolvedModelConfig(
                source=MODEL_SOURCE_PERSONAL,
                provider=personal.provider,
                model_name=personal.model_name,
                api_key=decrypt_secret(personal.api_key, settings) if personal.api_key else None,
                base_url=personal.base_url,
            )

    # -- Tier 2: team configuration --------------------------------------------
    team_config = await _load_team_default_config(session, team_id=team_id)
    if team_config is not None:
        return ResolvedModelConfig(
            source=MODEL_SOURCE_TEAM,
            provider=team_config.provider,
            model_name=team_config.model_name,
            api_key=decrypt_secret(team_config.api_key, settings) if team_config.api_key else None,
            base_url=team_config.base_url,
        )

    # -- Tier 3: platform trial pool -------------------------------------------
    policy = await _load_trial_policy(session)
    if policy is not None and policy.enabled:
        usage = await _get_trial_usage(session, user_id=user_id, today=date.today())
        limit = TrialLimit(
            rounds=policy.max_rounds_per_user_per_day,
            cost_usd=policy.max_cost_usd_per_user_per_day,
        )
        used = TrialLimit(rounds=usage.rounds, cost_usd=usage.cost_usd)
        if used.rounds >= limit.rounds:
            raise TrialExhaustedError("daily rounds", used, limit)
        if used.cost_usd >= limit.cost_usd:
            raise TrialExhaustedError("daily cost", used, limit)

        return ResolvedModelConfig(
            source=MODEL_SOURCE_TRIAL,
            provider=policy.provider,
            model_name=policy.model_name,
            api_key=decrypt_secret(policy.api_key, settings) if policy.api_key else None,
            base_url=policy.base_url,
        )

    raise NoModelConfiguredError(f"no model configured for team {team_id}")


async def record_trial_usage(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    rounds: int = 1,
    cost_usd: Decimal = Decimal("0"),
) -> TrialLimit:
    """Atomically bump the caller's daily trial consumption (upsert).

    Uses PostgreSQL's ``ON CONFLICT`` so concurrent replicas never race on the
    ``(user_id, usage_date)`` unique key.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    today = date.today()
    stmt = (
        pg_insert(TrialUsageDaily)
        .values(
            user_id=user_id,
            usage_date=today,
            rounds=rounds,
            cost_usd=cost_usd,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "usage_date"],
            set_={
                "rounds": TrialUsageDaily.rounds + rounds,
                "cost_usd": TrialUsageDaily.cost_usd + cost_usd,
                "updated_at": func.now(),
            },
        )
    )
    await session.execute(stmt)

    usage = await _get_trial_usage(session, user_id=user_id, today=today)
    return TrialLimit(rounds=usage.rounds, cost_usd=usage.cost_usd)


# -- internal loaders -------------------------------------------------------------


async def _load_personal_config(
    session: AsyncSession, *, team_id: uuid.UUID, user_id: uuid.UUID
) -> UserModelConfig | None:
    """The user's default BYOK config (preferred), else any single config."""
    result = await session.execute(
        select(UserModelConfig)
        .where(UserModelConfig.user_id == user_id)
        .order_by(UserModelConfig.is_default.desc(), UserModelConfig.updated_at.desc())
    )
    configs = list(result.scalars().all())
    return configs[0] if configs else None


async def _load_team_default_config(
    session: AsyncSession, *, team_id: uuid.UUID
) -> TeamModelConfig | None:
    """The team's default model config, if any."""
    result = await session.execute(
        select(TeamModelConfig)
        .where(
            TeamModelConfig.team_id == team_id,
            TeamModelConfig.is_default.is_(True),
        )
        .order_by(TeamModelConfig.updated_at.desc())
    )
    return result.scalar_one_or_none()


async def _load_trial_policy(session: AsyncSession) -> InstanceTrialPolicy | None:
    """The singleton trial policy row, if present."""
    result = await session.execute(select(InstanceTrialPolicy).limit(1))
    return result.scalar_one_or_none()


async def _get_trial_usage(
    session: AsyncSession, *, user_id: uuid.UUID, today: date
) -> TrialUsageDaily:
    """Fetch (or materialize an empty) daily usage row."""
    result = await session.execute(
        select(TrialUsageDaily).where(
            TrialUsageDaily.user_id == user_id,
            TrialUsageDaily.usage_date == today,
        )
    )
    usage = result.scalar_one_or_none()
    if usage is None:
        usage = TrialUsageDaily(user_id=user_id, usage_date=today, rounds=0, cost_usd=Decimal("0"))
        session.add(usage)
        await session.flush()
    return usage
