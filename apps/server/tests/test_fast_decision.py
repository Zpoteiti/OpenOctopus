"""Unit tests for the P2 ``fast_decision`` bounded decider service."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from ovo_server.core.config import Settings
from ovo_server.services.fast_decision import (
    decide_needs_replan,
    decide_risk,
    decide_step_done,
    is_risky_control_label,
    resolve_fast_decision_model,
)
from ovo_server.services.model_resolver import NoModelConfiguredError, ResolvedModelConfig


def _resolved(model_name: str, variant: str | None = None) -> ResolvedModelConfig:
    return ResolvedModelConfig(
        source="personal_byok",
        provider="openai",
        model_name=model_name,
        api_key="sk-test",
        base_url=None,
        variant=variant,
    )


class _FakeChatModel:
    def __init__(
        self,
        response_text: str | None = None,
        *,
        delay: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self.response_text = response_text
        self.delay = delay
        self.error = error

    async def ainvoke(self, messages: Any) -> Any:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=self.response_text or "")


def test_is_risky_control_label_covers_en_and_zh() -> None:
    assert is_risky_control_label("Send") is True
    assert is_risky_control_label("Delete Account") is True
    assert is_risky_control_label("Pay $49.00") is True
    assert is_risky_control_label("提交订单") is True
    assert is_risky_control_label("确认支付") is True
    assert is_risky_control_label("发送") is True
    assert is_risky_control_label("删除文件") is True
    assert is_risky_control_label("Open Settings") is False
    assert is_risky_control_label("查看详情") is False
    assert is_risky_control_label("") is False


async def test_resolve_fast_decision_falls_back_to_chat_with_variant_none() -> None:
    chat_cfg = _resolved("gpt-5", variant="none")
    mock_resolve = AsyncMock(side_effect=[NoModelConfiguredError("none"), chat_cfg])
    with patch("ovo_server.services.fast_decision.resolve_model_config", new=mock_resolve):
        cfg = await resolve_fast_decision_model(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            chat_model_name="gpt-5",
        )
    assert cfg.model_name == "gpt-5"
    assert mock_resolve.await_count == 2
    assert mock_resolve.await_args_list[0].kwargs["required_capability"] == "fast_decision"
    assert mock_resolve.await_args_list[1].kwargs["required_capability"] == "chat"
    assert mock_resolve.await_args_list[1].kwargs["variant"] == "none"


async def test_decide_risk_hard_floor_short_circuits_without_llm() -> None:
    with patch("ovo_server.services.fast_decision.resolve_fast_decision_model") as mock_resolve:
        decision = await decide_risk(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action_summary="click button",
            target_label="发送",
        )
    assert decision.risk == "high"
    assert decision.require_confirmation is True
    assert decision.fallback is False
    assert decision.model_used == "deterministic_floor"
    mock_resolve.assert_not_called()


async def test_decide_risk_parses_low_and_fails_closed_on_timeout_or_garbage() -> None:
    fast_cfg = _resolved("gpt-4o-mini")
    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel('{"risk":"low","require_confirmation":false,"reason":"read_only"}'),
        ),
    ):
        ok = await decide_risk(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action_summary="click sidebar tab",
            target_label="Inbox",
        )
    assert ok.risk == "low"
    assert ok.require_confirmation is False
    assert ok.fallback is False

    # Timeout -> fail closed
    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel("{}", delay=1.0),
        ),
    ):
        timed_out = await decide_risk(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action_summary="click unknown button",
            timeout_seconds=0.2,
        )
    assert timed_out.risk == "high"
    assert timed_out.require_confirmation is True
    assert timed_out.fallback is True
    assert "timeout" in timed_out.reason

    # Malformed output -> fail closed
    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel("not json at all"),
        ),
    ):
        bad = await decide_risk(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            action_summary="click unknown button",
        )
    assert bad.risk == "high"
    assert bad.require_confirmation is True
    assert bad.fallback is True


async def test_decide_step_done_and_needs_replan_parse_and_fail_closed() -> None:
    fast_cfg = _resolved("gpt-4o-mini")
    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel(
                '```json\n{"done": true, "confidence": 0.92, "reason": "dialog opened"}\n```'
            ),
        ),
    ):
        done = await decide_step_done(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            goal="open settings",
            observation="settings window visible",
        )
    assert done.done is True
    assert done.confidence == 0.92
    assert done.fallback is False

    # Replan parses false cleanly, and fails closed to True on error.
    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel('{"needs_replan": false, "reason": "on track"}'),
        ),
    ):
        replan_ok = await decide_needs_replan(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            goal="save file",
            expected="save modal",
            actual="save modal",
        )
    assert replan_ok.needs_replan is False
    assert replan_ok.fallback is False

    with (
        patch(
            "ovo_server.services.fast_decision.resolve_fast_decision_model",
            new=AsyncMock(return_value=fast_cfg),
        ),
        patch(
            "ovo_server.services.fast_decision.build_chat_model",
            return_value=_FakeChatModel(error=RuntimeError("provider 503")),
        ),
    ):
        replan_err = await decide_needs_replan(
            AsyncMock(),
            Settings(),
            team_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            goal="save file",
            expected="save modal",
            actual="error popup",
        )
    assert replan_err.needs_replan is True
    assert replan_err.fallback is True
