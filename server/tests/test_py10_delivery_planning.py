from uuid import UUID

import pytest

from openctopus_server.channels.adapters.discord import DiscordAdapter
from openctopus_server.channels.delivery import (
    MAX_DELIVERY_ACTIONS,
    DeliveryPlanTooLargeError,
)
from openctopus_server.channels.types import OutboundMessage

USER_ID = UUID("10000000-0000-4000-8000-000000000001")
BINDING_GENERATION = UUID("20000000-0000-4000-8000-000000000001")
RUNTIME_GENERATION = UUID("30000000-0000-4000-8000-000000000001")


def _adapter() -> DiscordAdapter:
    return DiscordAdapter(
        bot_token="token",
        bot_user_id="999",
        binding_generation=BINDING_GENERATION,
        runtime_generation=RUNTIME_GENERATION,
        gateway_factory=lambda _cb: object(),  # type: ignore[arg-type, return-value]
        rest_client=object(),  # type: ignore[arg-type]
    )


def _message(content: str) -> OutboundMessage:
    return OutboundMessage(
        delivery_key="delivery-key",
        user_id=USER_ID,
        turn_id=None,
        origin="final",
        channel="discord",
        chat_id="123456789",
        binding_generation=BINDING_GENERATION,
        content=content,
    )


def test_discord_text_at_limit_stays_in_one_action() -> None:
    content = "x" * 2_000

    plan = _adapter().plan_delivery(_message(content))

    assert len(plan.actions) == 1
    assert plan.actions[0].content == content
    assert plan.actions[0].chat_id == "123456789"
    assert plan.actions[0].idempotency_key is not None


def test_discord_split_prefers_newline_over_later_space_without_losing_text() -> None:
    content = "a" * 1_500 + "\n" + "b" * 400 + " " + "c" * 200

    plan = _adapter().plan_delivery(_message(content))

    assert plan.actions[0].content == "a" * 1_500 + "\n"
    assert "".join(action.content or "" for action in plan.actions) == content
    assert all(len(action.content or "") <= 2_000 for action in plan.actions)


def test_discord_split_falls_back_to_whitespace_then_hard_unicode_code_points() -> None:
    whitespace_content = "a" * 1_500 + "\t" + "b" * 700
    unicode_content = "🙂" * 2_001

    whitespace_plan = _adapter().plan_delivery(_message(whitespace_content))
    unicode_plan = _adapter().plan_delivery(_message(unicode_content))

    assert whitespace_plan.actions[0].content == "a" * 1_500 + "\t"
    assert "".join(action.content or "" for action in whitespace_plan.actions) == whitespace_content
    assert [len(action.content or "") for action in unicode_plan.actions] == [2_000, 1]
    assert "".join(action.content or "" for action in unicode_plan.actions) == unicode_content


def test_discord_split_preserves_markdown_and_all_whitespace() -> None:
    content = ("**heading**\n" + "word " * 500 + "\n```text\nvalue\n```\n") * 3

    plan = _adapter().plan_delivery(_message(content))

    assert "".join(action.content or "" for action in plan.actions) == content
    assert all(action.kind == "text_message" and action.visible for action in plan.actions)


def test_discord_plan_accepts_exact_action_bound_and_rejects_overflow() -> None:
    exact = _adapter().plan_delivery(_message("x" * (2_000 * MAX_DELIVERY_ACTIONS)))

    assert len(exact.actions) == MAX_DELIVERY_ACTIONS
    with pytest.raises(DeliveryPlanTooLargeError):
        _adapter().plan_delivery(_message("x" * (2_000 * MAX_DELIVERY_ACTIONS + 1)))
