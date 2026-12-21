"""Multi-provider model resolution and immutable usage ledger.

Resolution order:
1. **Explicit connection override** (``connection_id``) — selects a specific
   ``ModelConnection`` owned by the caller or by the active org (enforcing
   ``team.share_org_models``, ``org_groups`` and ``allowed_models``).
2. **Implicit three-tier fallback**:
   a. Personal BYOK (``ModelConnection`` owner_type='user').
   b. Org pool (``ModelConnection`` owner_type='org', when permitted).
   c. Platform trial pool (``InstanceTrialPolicy`` + ``TrialUsageDaily``).

Billing invariant: ``billed_to`` is uniquely determined by the chosen credential:
- personal credential -> ``user:<user_id>`` (``billed_org_id=None``)
- org credential      -> ``org:<team_id>`` (``billed_org_id=<team_id>``)
- trial pool          -> ``trial:<user_id>`` (``billed_org_id=None``)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.config import Settings
from ovo_server.core.security import decrypt_secret
from ovo_server.models import (
    InstanceTrialPolicy,
    LlmUsageLedger,
    ModelConnection,
    OrgGroup,
    OrgGroupMember,
    Team,
    TeamMember,
    TeamRole,
    TrialUsageDaily,
)
from ovo_server.services.model_catalog import get_model_catalog

MODEL_SOURCE_PERSONAL = "personal_byok"
MODEL_SOURCE_TEAM = "team"
MODEL_SOURCE_TRIAL = "trial"


@dataclass(frozen=True)
class ResolvedModelConfig:
    """Fully resolved model configuration ready for model construction.

    ``api_key`` is plaintext but must be treated as ephemeral: it is passed
    straight into model construction and never persisted or logged.
    """

    source: str
    provider: str
    model_name: str
    api_key: str | None
    base_url: str | None
    connection_id: uuid.UUID | None = None
    variant: str | None = None
    billed_to: str = ""
    billed_org_id: uuid.UUID | None = None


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


class ModelAccessDeniedError(PermissionError):
    """Caller tried to use a disallowed connection or non-whitelisted model."""


def _default_model_for_connection(conn: ModelConnection) -> str:
    explicit = (conn.default_model or "").strip()
    if explicit:
        return explicit
    models = get_model_catalog().list_models(conn.provider)
    return models[0].id if models else ""


async def resolve_model_config(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    connection_id: uuid.UUID | None = None,
    model_name: str | None = None,
    variant: str | None = None,
) -> ResolvedModelConfig:
    """Resolve the effective model config for ``(team, user)``."""
    team = await session.get(Team, team_id)
    if team is None:
        raise NoModelConfiguredError(f"unknown team {team_id}")

    # -- Explicit connection picker override ---------------------------------
    if connection_id is not None:
        conn = await session.get(ModelConnection, connection_id)
        if conn is None or not conn.enabled:
            raise NoModelConfiguredError(f"unknown or disabled model connection {connection_id}")
        if conn.owner_type == "user":
            if conn.owner_id != user_id:
                raise ModelAccessDeniedError("cannot use another user's model connection")
            chosen_model = (model_name or _default_model_for_connection(conn)).strip()
            if not chosen_model:
                raise NoModelConfiguredError("no model specified for this connection")
            return _resolved_from_connection(
                conn,
                settings,
                source=MODEL_SOURCE_PERSONAL,
                model_name=chosen_model,
                variant=variant,
                billed_to=f"user:{user_id}",
                billed_org_id=None,
            )
        if conn.owner_type == "org":
            if conn.owner_id != team_id:
                raise ModelAccessDeniedError("model connection does not belong to this org")
            if not await _can_use_org_connection(
                session, team=team, user_id=user_id, connection_id=conn.id
            ):
                raise ModelAccessDeniedError("not permitted to use this organization model")
            chosen_model = (model_name or _default_model_for_connection(conn)).strip()
            if not chosen_model:
                raise NoModelConfiguredError("no model specified for this org connection")
            allowed = conn.allowed_models or []
            if allowed and chosen_model not in allowed:
                raise ModelAccessDeniedError(
                    f"model '{chosen_model}' is not in this organization's allowed list"
                )
            return _resolved_from_connection(
                conn,
                settings,
                source=MODEL_SOURCE_TEAM,
                model_name=chosen_model,
                variant=variant,
                billed_to=f"org:{team_id}",
                billed_org_id=team_id,
            )
        raise ModelAccessDeniedError(f"unsupported connection owner_type '{conn.owner_type}'")

    # -- Tier 1: personal BYOK -----------------------------------------------
    personal_conn = await _load_default_connection(
        session, owner_type="user", owner_id=user_id
    )
    personal_default = _default_model_for_connection(personal_conn) if personal_conn else ""
    if personal_conn is not None and (model_name or personal_default):
        return _resolved_from_connection(
            personal_conn,
            settings,
            source=MODEL_SOURCE_PERSONAL,
            model_name=model_name or personal_default,
            variant=variant,
            billed_to=f"user:{user_id}",
            billed_org_id=None,
        )

    # -- Tier 2: org/team pool -----------------------------------------------
    org_conn = await _load_default_connection(session, owner_type="org", owner_id=team_id)
    org_default = _default_model_for_connection(org_conn) if org_conn else ""
    if (
        org_conn is not None
        and (model_name or org_default)
        and await _can_use_org_connection(
            session, team=team, user_id=user_id, connection_id=org_conn.id
        )
    ):
        chosen_model = model_name or org_default
        allowed = org_conn.allowed_models or []
        if allowed and chosen_model not in allowed:
            raise ModelAccessDeniedError(
                f"model '{chosen_model}' is not in this organization's allowed list"
            )
        return _resolved_from_connection(
            org_conn,
            settings,
            source=MODEL_SOURCE_TEAM,
            model_name=chosen_model,
            variant=variant,
            billed_to=f"org:{team_id}",
            billed_org_id=team_id,
        )

    # -- Tier 3: platform trial pool -----------------------------------------
    policy = await _load_trial_policy(session)
    if policy is not None and policy.enabled:
        usage = await _get_trial_usage(session, user_id=user_id, today=datetime.now(UTC).date())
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
            connection_id=None,
            variant=variant,
            billed_to=f"trial:{user_id}",
            billed_org_id=None,
        )

    raise NoModelConfiguredError(f"no model configured for team {team_id}")


async def record_trial_usage(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    rounds: int = 1,
    cost_usd: Decimal = Decimal("0"),
) -> TrialLimit:
    """Atomically bump the caller's daily trial consumption (upsert)."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    today = datetime.now(UTC).date()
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


# -- immutable usage ledger --------------------------------------------------


async def record_llm_usage(
    session: AsyncSession,
    *,
    resolved: ResolvedModelConfig,
    invoker_user_id: uuid.UUID | None,
    session_id: uuid.UUID | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_input_tokens: int = 0,
    reasoning_tokens: int = 0,
    total_tokens: int = 0,
) -> LlmUsageLedger:
    """Append an immutable billing/token snapshot row."""
    billed_to = resolved.billed_to
    billed_org_id = resolved.billed_org_id
    if not billed_to:
        if resolved.source == MODEL_SOURCE_TEAM and billed_org_id is not None:
            billed_to = f"org:{billed_org_id}"
        elif resolved.source == MODEL_SOURCE_TRIAL and invoker_user_id is not None:
            billed_to = f"trial:{invoker_user_id}"
        elif invoker_user_id is not None:
            billed_to = f"user:{invoker_user_id}"
        else:
            billed_to = "unknown"

    effective_total = max(total_tokens, input_tokens + output_tokens)
    cost = get_model_catalog().estimate_cost_usd(
        resolved.provider,
        resolved.model_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
    )
    if cost == 0 and resolved.connection_id is not None:
        conn = await session.get(ModelConnection, resolved.connection_id)
        if conn is not None:
            one_million = Decimal("1000000")
            uncached = max(0, input_tokens - cached_input_tokens)
            custom_cost = Decimal("0")
            if conn.cost_input_per_1m is not None:
                custom_cost += conn.cost_input_per_1m * Decimal(uncached) / one_million
            if cached_input_tokens > 0:
                cache_rate = (
                    conn.cost_cache_read_per_1m
                    if conn.cost_cache_read_per_1m is not None
                    else conn.cost_input_per_1m
                )
                if cache_rate is not None:
                    custom_cost += cache_rate * Decimal(cached_input_tokens) / one_million
            if conn.cost_output_per_1m is not None:
                custom_cost += conn.cost_output_per_1m * Decimal(output_tokens) / one_million
            cost = custom_cost.quantize(Decimal("0.000001"))
    row = LlmUsageLedger(
        billed_to=billed_to,
        billed_org_id=billed_org_id,
        invoker_user_id=invoker_user_id,
        session_id=session_id,
        connection_id=resolved.connection_id,
        provider=resolved.provider,
        model_name=resolved.model_name,
        variant=resolved.variant,
        input_tokens=max(0, input_tokens),
        output_tokens=max(0, output_tokens),
        cached_input_tokens=max(0, cached_input_tokens),
        reasoning_tokens=max(0, reasoning_tokens),
        total_tokens=max(0, effective_total),
        estimated_cost_usd=cost,
    )
    session.add(row)
    await session.flush()
    return row


def _ledger_row_dict(row: LlmUsageLedger) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "billed_to": row.billed_to,
        "billed_org_id": str(row.billed_org_id) if row.billed_org_id else None,
        "invoker_user_id": str(row.invoker_user_id) if row.invoker_user_id else None,
        "session_id": str(row.session_id) if row.session_id else None,
        "connection_id": str(row.connection_id) if row.connection_id else None,
        "provider": row.provider,
        "model_name": row.model_name,
        "variant": row.variant,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cached_input_tokens": row.cached_input_tokens,
        "reasoning_tokens": row.reasoning_tokens,
        "total_tokens": row.total_tokens,
        "estimated_cost_usd": float(row.estimated_cost_usd),
        "created_at": row.created_at.isoformat(),
    }


def _aggregate_rows(rows: list[LlmUsageLedger]) -> dict[str, Any]:
    return {
        "calls": len(rows),
        "input_tokens": sum(r.input_tokens for r in rows),
        "output_tokens": sum(r.output_tokens for r in rows),
        "cached_input_tokens": sum(r.cached_input_tokens for r in rows),
        "reasoning_tokens": sum(r.reasoning_tokens for r in rows),
        "total_tokens": sum(r.total_tokens for r in rows),
        "estimated_cost_usd": float(sum((r.estimated_cost_usd for r in rows), Decimal("0"))),
    }


async def get_user_usage_summary(
    session: AsyncSession, *, user_id: uuid.UUID, days: int = 30
) -> dict[str, Any]:
    """Personal usage summary split by self-funded, org-funded, and trial."""
    since = datetime.now(UTC) - timedelta(days=days)
    result = await session.execute(
        select(LlmUsageLedger)
        .where(
            LlmUsageLedger.created_at >= since,
            LlmUsageLedger.invoker_user_id == user_id,
        )
        .order_by(LlmUsageLedger.created_at.desc())
        .limit(500)
    )
    rows = list(result.scalars().all())
    self_key = f"user:{user_id}"
    trial_key = f"trial:{user_id}"
    self_rows = [r for r in rows if r.billed_to == self_key]
    org_rows = [r for r in rows if r.billed_org_id is not None]
    trial_rows = [r for r in rows if r.billed_to == trial_key]
    return {
        "days": days,
        "self_funded": _aggregate_rows(self_rows),
        "org_funded": _aggregate_rows(org_rows),
        "trial": _aggregate_rows(trial_rows),
        "recent": [_ledger_row_dict(r) for r in rows[:50]],
    }


async def get_org_usage_summary(
    session: AsyncSession, *, org_id: uuid.UUID, days: int = 30
) -> dict[str, Any]:
    """Org usage summary strictly limited to ``billed_org_id == org_id``.

    Personal BYOK calls made by org members are structurally excluded.
    """
    since = datetime.now(UTC) - timedelta(days=days)
    result = await session.execute(
        select(LlmUsageLedger)
        .where(
            LlmUsageLedger.created_at >= since,
            LlmUsageLedger.billed_org_id == org_id,
        )
        .order_by(LlmUsageLedger.created_at.desc())
        .limit(500)
    )
    rows = list(result.scalars().all())
    return {
        "org_id": str(org_id),
        "days": days,
        "total": _aggregate_rows(rows),
        "recent": [_ledger_row_dict(r) for r in rows[:50]],
    }


# -- internal loaders --------------------------------------------------------


def _resolved_from_connection(
    conn: ModelConnection,
    settings: Settings,
    *,
    source: str,
    model_name: str,
    variant: str | None,
    billed_to: str,
    billed_org_id: uuid.UUID | None,
) -> ResolvedModelConfig:
    return ResolvedModelConfig(
        source=source,
        provider=conn.provider,
        model_name=model_name,
        api_key=decrypt_secret(conn.api_key, settings) if conn.api_key else None,
        base_url=conn.base_url,
        connection_id=conn.id,
        variant=variant or conn.default_variant,
        billed_to=billed_to,
        billed_org_id=billed_org_id,
    )


async def _can_use_org_connection(
    session: AsyncSession, *, team: Team, user_id: uuid.UUID, connection_id: uuid.UUID
) -> bool:
    """Admins/owners always see org models; members obey share_org_models + org_groups."""
    role = (
        await session.execute(
            select(TeamMember.role).where(
                TeamMember.team_id == team.id, TeamMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if role in (TeamRole.ADMIN, TeamRole.OWNER):
        return True
    if not team.share_org_models:
        return False
    group_rows = (
        await session.execute(
            select(OrgGroup)
            .join(OrgGroupMember, OrgGroupMember.group_id == OrgGroup.id)
            .where(OrgGroupMember.user_id == user_id, OrgGroup.team_id == team.id)
        )
    ).scalars().all()
    if not group_rows:
        return True
    for group in group_rows:
        if group.allowed_model_connection_ids is None:
            return True
        if str(connection_id) in {str(item) for item in group.allowed_model_connection_ids}:
            return True
    return False


async def _load_default_connection(
    session: AsyncSession, *, owner_type: str, owner_id: uuid.UUID
) -> ModelConnection | None:
    result = await session.execute(
        select(ModelConnection)
        .where(
            ModelConnection.owner_type == owner_type,
            ModelConnection.owner_id == owner_id,
            ModelConnection.enabled.is_(True),
        )
        .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
        .limit(1)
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
        return TrialUsageDaily(user_id=user_id, usage_date=today, rounds=0, cost_usd=Decimal("0"))
    return usage
