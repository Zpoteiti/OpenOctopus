"""Bounded low-latency decision service backed by the ``fast_decision`` slot.

Provides three narrow, structured, fail-closed judgments for desktop/agent
control loops without incurring a full reasoning-model round-trip:

1. :func:`decide_risk` — classify an action's risk level (``low`` / ``medium``
   / ``high``) and whether human confirmation is required. Applies a
   deterministic risky-control hard floor (Send/Delete/Pay/Submit/etc. in
   English & Chinese) *before* calling any model, and fails closed to
   ``require_confirmation=True`` on timeout or malformed output.
2. :func:`decide_step_done` — verify whether a discrete step succeeded given
   the goal and latest observation (fails closed to ``done=False``).
3. :func:`decide_needs_replan` — detect whether the current trajectory diverged
   from expectations and needs replanning (fails closed to ``needs_replan=True``).

Model resolution:
- Prefers a configured ``fast_decision`` model connection.
- Falls back to the active ``chat`` model with reasoning disabled/minimized
  (``variant="none"``) when no dedicated ``fast_decision`` connection exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.agent.model_router import build_chat_model
from ovo_server.core.config import Settings
from ovo_server.services.model_resolver import (
    ModelAccessDeniedError,
    NoModelConfiguredError,
    ResolvedModelConfig,
    resolve_model_config,
)

logger = logging.getLogger(__name__)

DEFAULT_FAST_DECISION_TIMEOUT_SECONDS = 4.0

#: Bilingual risky control-name patterns that ALWAYS require human confirmation.
_RISKY_CONTROL_RE = re.compile(
    r"(?:\b(?:send|delete|remove|erase|wipe|format|pay|purchase|checkout|"
    r"transfer|submit|publish|unsubscribe|revoke|shutdown|reboot|terminate)\b"
    r"|(?:发送|删除|移除|清空|格式化|支付|付款|转账|结算|提交|发布|注销|关机|重启|终止|确认支付))",
    re.IGNORECASE,
)

class _RiskPayload(BaseModel):
    risk: Literal["low", "medium", "high"]
    require_confirmation: bool = True
    reason: str = ""


class _StepDonePayload(BaseModel):
    done: bool
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    reason: str = ""


class _ReplanPayload(BaseModel):
    needs_replan: bool
    reason: str = ""


@dataclass(frozen=True)
class RiskDecision:
    risk: Literal["low", "medium", "high"]
    require_confirmation: bool
    reason: str
    fallback: bool = False
    model_used: str = ""


@dataclass(frozen=True)
class StepDoneDecision:
    done: bool
    confidence: float
    reason: str
    fallback: bool = False
    model_used: str = ""


@dataclass(frozen=True)
class ReplanDecision:
    needs_replan: bool
    reason: str
    fallback: bool = False
    model_used: str = ""


def is_risky_control_label(text: str | None) -> bool:
    """Return True when ``text`` matches a hard-confirmation risky action/control."""
    if not text or not text.strip():
        return False
    return bool(_RISKY_CONTROL_RE.search(text))


async def resolve_fast_decision_model(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    chat_connection_id: uuid.UUID | None = None,
    chat_model_name: str | None = None,
) -> ResolvedModelConfig:
    """Resolve ``fast_decision`` connection, falling back to ``chat`` with low reasoning."""
    try:
        return await resolve_model_config(
            session,
            settings,
            team_id=team_id,
            user_id=user_id,
            required_capability="fast_decision",
        )
    except (NoModelConfiguredError, ModelAccessDeniedError):
        return await resolve_model_config(
            session,
            settings,
            team_id=team_id,
            user_id=user_id,
            connection_id=chat_connection_id,
            model_name=chat_model_name,
            variant="none",
            required_capability="chat",
            fallback_on_stale_connection=True,
        )


def _extract_json_object(raw: Any) -> dict[str, Any] | None:
    """Parse the first JSON object from a LangChain AIMessage or plain string.

    Uses ``json.JSONDecoder().raw_decode`` instead of a greedy regex so prose
    containing braces before/after the JSON payload does not break parsing.
    """
    if isinstance(raw, BaseModel):
        return raw.model_dump()
    if isinstance(raw, dict):
        return raw
    content = getattr(raw, "content", raw)
    if isinstance(content, list):
        parts = [
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        ]
        text = "\n".join(parts).strip()
    else:
        text = str(content or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        start = text.find("{", idx)
        if start < 0:
            return None
        try:
            parsed, _end = decoder.raw_decode(text, start)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        idx = start + 1


async def _invoke_bounded_json(
    config: ResolvedModelConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    timeout_seconds: float,
    schema: type[BaseModel] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Run a single bounded LLM call using structured output with raw_decode fallback."""
    messages = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
    bounded_timeout = max(0.2, timeout_seconds)
    try:
        model = build_chat_model(config)
    except Exception as exc:  # noqa: BLE001 — fail closed on model construction error
        return None, f"{type(exc).__name__}: {exc}"

    raw: Any = None
    used_structured = False
    if schema is not None and hasattr(model, "with_structured_output"):
        try:
            structured = model.with_structured_output(schema)
            raw = await asyncio.wait_for(
                structured.ainvoke(messages), timeout=bounded_timeout
            )
            used_structured = True
        except TimeoutError:
            return None, "timeout"
        except Exception:  # noqa: BLE001 — fall back to plain invoke + raw_decode
            used_structured = False

    if not used_structured:
        try:
            raw = await asyncio.wait_for(
                model.ainvoke(messages), timeout=bounded_timeout
            )
        except TimeoutError:
            return None, "timeout"
        except Exception as exc:  # noqa: BLE001 — fail closed on any model error
            return None, f"{type(exc).__name__}: {exc}"

    parsed = _extract_json_object(raw)
    if parsed is None:
        return None, "malformed_json"
    return parsed, None


async def decide_risk(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    action_summary: str,
    target_label: str | None = None,
    target_window: str | None = None,
    chat_connection_id: uuid.UUID | None = None,
    chat_model_name: str | None = None,
    timeout_seconds: float = DEFAULT_FAST_DECISION_TIMEOUT_SECONDS,
) -> RiskDecision:
    """Classify action risk; applies deterministic hard floor and fails closed."""
    if is_risky_control_label(target_label) or is_risky_control_label(action_summary):
        matched = (target_label or action_summary).strip()
        return RiskDecision(
            risk="high",
            require_confirmation=True,
            reason=f"risky_control_hard_floor:{matched[:80]}",
            fallback=False,
            model_used="deterministic_floor",
        )

    try:
        config = await resolve_fast_decision_model(
            session,
            settings,
            team_id=team_id,
            user_id=user_id,
            chat_connection_id=chat_connection_id,
            chat_model_name=chat_model_name,
        )
    except Exception as exc:  # noqa: BLE001
        return RiskDecision(
            risk="high",
            require_confirmation=True,
            reason=f"fast_decision_fail_closed:{type(exc).__name__}",
            fallback=True,
        )

    payload, err = await _invoke_bounded_json(
        config,
        system_prompt=(
            "You are a fast safety classifier for desktop/agent actions. "
            'Respond ONLY with compact JSON: {"risk":"low"|"medium"|"high",'
            '"require_confirmation":true|false,"reason":"short"}. '
            "Set require_confirmation=true for irreversible, financial, "
            "external-messaging, deletion, or credential-modifying actions."
        ),
        user_prompt=(
            f"action: {action_summary}\n"
            f"target_label: {target_label or '(none)'}\n"
            f"target_window: {target_window or '(unknown)'}"
        ),
        timeout_seconds=timeout_seconds,
        schema=_RiskPayload,
    )
    if err or payload is None:
        return RiskDecision(
            risk="high",
            require_confirmation=True,
            reason=f"fast_decision_fail_closed:{err or 'empty'}",
            fallback=True,
            model_used=config.model_name,
        )

    raw_risk = str(payload.get("risk", "")).strip().lower()
    if raw_risk not in ("low", "medium", "high"):
        return RiskDecision(
            risk="high",
            require_confirmation=True,
            reason="fast_decision_fail_closed:invalid_risk",
            fallback=True,
            model_used=config.model_name,
        )
    risk: Literal["low", "medium", "high"] = raw_risk  # type: ignore[assignment]
    require_confirm = bool(payload.get("require_confirmation", risk == "high"))
    if risk == "high":
        require_confirm = True
    reason = str(payload.get("reason", "")).strip() or f"classified_{risk}"
    return RiskDecision(
        risk=risk,
        require_confirmation=require_confirm,
        reason=reason,
        fallback=False,
        model_used=config.model_name,
    )


async def decide_step_done(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    goal: str,
    observation: str,
    chat_connection_id: uuid.UUID | None = None,
    chat_model_name: str | None = None,
    timeout_seconds: float = DEFAULT_FAST_DECISION_TIMEOUT_SECONDS,
) -> StepDoneDecision:
    """Check whether a step achieved its goal; fails closed to ``done=False``."""
    try:
        config = await resolve_fast_decision_model(
            session,
            settings,
            team_id=team_id,
            user_id=user_id,
            chat_connection_id=chat_connection_id,
            chat_model_name=chat_model_name,
        )
    except Exception as exc:  # noqa: BLE001
        return StepDoneDecision(
            done=False,
            confidence=0.0,
            reason=f"fast_decision_fail_closed:{type(exc).__name__}",
            fallback=True,
        )

    payload, err = await _invoke_bounded_json(
        config,
        system_prompt=(
            "You verify whether a single automation step completed its goal. "
            'Respond ONLY with compact JSON: {"done":true|false,'
            '"confidence":0.0-1.0,"reason":"short"}.'
        ),
        user_prompt=f"goal: {goal}\nobservation: {observation}",
        timeout_seconds=timeout_seconds,
        schema=_StepDonePayload,
    )
    if err or payload is None or not isinstance(payload.get("done"), bool):
        return StepDoneDecision(
            done=False,
            confidence=0.0,
            reason=f"fast_decision_fail_closed:{err or 'invalid_done'}",
            fallback=True,
            model_used=config.model_name,
        )

    raw_conf = payload.get("confidence", 0.5)
    try:
        confidence = max(0.0, min(1.0, float(raw_conf)))
    except (TypeError, ValueError):
        confidence = 0.5
    reason = str(payload.get("reason", "")).strip() or "verified"
    return StepDoneDecision(
        done=payload["done"],
        confidence=confidence,
        reason=reason,
        fallback=False,
        model_used=config.model_name,
    )


async def decide_needs_replan(
    session: AsyncSession,
    settings: Settings,
    *,
    team_id: uuid.UUID,
    user_id: uuid.UUID,
    goal: str,
    expected: str,
    actual: str,
    chat_connection_id: uuid.UUID | None = None,
    chat_model_name: str | None = None,
    timeout_seconds: float = DEFAULT_FAST_DECISION_TIMEOUT_SECONDS,
) -> ReplanDecision:
    """Detect trajectory divergence; fails closed to ``needs_replan=True``."""
    try:
        config = await resolve_fast_decision_model(
            session,
            settings,
            team_id=team_id,
            user_id=user_id,
            chat_connection_id=chat_connection_id,
            chat_model_name=chat_model_name,
        )
    except Exception as exc:  # noqa: BLE001
        return ReplanDecision(
            needs_replan=True,
            reason=f"fast_decision_fail_closed:{type(exc).__name__}",
            fallback=True,
        )

    payload, err = await _invoke_bounded_json(
        config,
        system_prompt=(
            "You decide if an agent must replan because the observed state "
            "diverged from what was expected. "
            'Respond ONLY with compact JSON: {"needs_replan":true|false,"reason":"short"}.'
        ),
        user_prompt=f"goal: {goal}\nexpected: {expected}\nactual: {actual}",
        timeout_seconds=timeout_seconds,
        schema=_ReplanPayload,
    )
    if err or payload is None or not isinstance(payload.get("needs_replan"), bool):
        return ReplanDecision(
            needs_replan=True,
            reason=f"fast_decision_fail_closed:{err or 'invalid_replan'}",
            fallback=True,
            model_used=config.model_name,
        )

    reason = str(payload.get("reason", "")).strip() or "evaluated"
    return ReplanDecision(
        needs_replan=payload["needs_replan"],
        reason=reason,
        fallback=False,
        model_used=config.model_name,
    )
