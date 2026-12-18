from __future__ import annotations

from uuid import uuid4

from openctopus_server.channels.group_gate import GroupGate, is_noise_message
from openctopus_server.channels.types import (
    ChannelContextMessage,
    ChannelEvent,
    ExternalAttachmentDescriptor,
)


def _event(
    *,
    conversation_kind: str = "group",
    sender_kind: str = "human",
    explicitly_mentions_bot: bool = False,
    reply_to_bot: bool = False,
    mentions_other_users: bool = False,
    text: str = "hello there",
    attachments: bool = False,
    reply_context: bool = False,
) -> ChannelEvent:
    return ChannelEvent(
        platform="discord",
        binding_generation=uuid4(),
        runtime_generation=uuid4(),
        source_message_id="m-1",
        chat_id="chat-1",
        conversation_kind=conversation_kind,  # type: ignore[arg-type]
        sender_id="u-1",
        sender_display_name="User",
        sender_kind=sender_kind,  # type: ignore[arg-type]
        explicitly_mentions_bot=explicitly_mentions_bot,
        reply_to_bot=reply_to_bot,
        mentions_other_users=mentions_other_users,
        text=text,
        attachments=(
            (
                ExternalAttachmentDescriptor(
                    source_id="att-1",
                    filename="photo.png",
                    content_type="image/png",
                    size=10,
                ),
            )
            if attachments
            else ()
        ),
        reply_context=(
            (
                ChannelContextMessage(
                    source_message_id="m-0",
                    sender_id="u-2",
                    sender_display_name="Other",
                    sent_at=None,
                    text="earlier",
                ),
            )
            if reply_context
            else ()
        ),
    )


def test_noise_filter_matches_acknowledgements_and_emoji_only() -> None:
    for text in ("", "   ", "+1", "-1", "1", "ok", "OK!", "lol", "haha", "哈", "哈哈", "哈哈哈！", "好的", "收到。", "谢谢", "666", "👍", "👍👍", "!!!", "。。。"):
        assert is_noise_message(text), text
    for text in ("please check the deploy logs", "这个 bug 怎么修？", "看一下 https://example.com", "1 2 3"):
        assert not is_noise_message(text), text


def test_decision_matrix_for_mention_all_and_ai_modes() -> None:
    gate = GroupGate(clock=lambda: 100.0)
    key = ("discord", uuid4(), "chat-1")

    dm = gate.decide(_event(conversation_kind="dm"), group_mode="mention", linked=False, key=key)
    assert dm.action == "trigger" and dm.auto_reply is False

    mentioned = gate.decide(
        _event(explicitly_mentions_bot=True),
        group_mode="mention",
        linked=True,
        key=key,
    )
    assert mentioned.action == "trigger"

    replied = gate.decide(_event(reply_to_bot=True), group_mode="mention", linked=True, key=key)
    assert replied.action == "trigger"

    mention_ignored = gate.decide(_event(), group_mode="mention", linked=True, key=key)
    assert mention_ignored.action == "context_only"
    assert mention_ignored.reason == "not_addressed_to_bot"

    all_linked = gate.decide(_event(), group_mode="all", linked=True, key=key)
    assert all_linked.action == "trigger"
    all_unlinked = gate.decide(_event(), group_mode="all", linked=False, key=key)
    assert all_unlinked.action == "context_only"

    bot_sender = gate.decide(
        _event(sender_kind="bot"), group_mode="ai_decides", linked=True, key=key
    )
    assert bot_sender.action == "context_only"

    unlinked = gate.decide(_event(), group_mode="ai_decides", linked=False, key=key)
    assert unlinked.action == "context_only" and unlinked.reason == "unlinked_context"

    noise = gate.decide(_event(text="+1"), group_mode="ai_decides", linked=True, key=key)
    assert noise.action == "context_only" and noise.reason == "noise_filtered"

    with_attachment = gate.decide(
        _event(text="👍", attachments=True),
        group_mode="ai_decides",
        linked=True,
        key=key,
    )
    assert with_attachment.action == "evaluate"

    other_member = gate.decide(
        _event(mentions_other_users=True),
        group_mode="ai_decides",
        linked=True,
        key=key,
    )
    assert other_member.action == "context_only"
    assert other_member.reason == "addressed_to_other_member"

    candidate = gate.decide(_event(text="should we deploy today?"), group_mode="ai_decides", linked=True, key=key)
    assert candidate.action == "evaluate" and candidate.auto_reply is True

    # An active bot conversation window keeps other-member mentions eligible.
    gate.note_bot_activity(key, at=90.0)
    active = gate.decide(
        _event(mentions_other_users=True),
        group_mode="ai_decides",
        linked=True,
        key=key,
        at=100.0,
    )
    assert active.action == "evaluate"
    expired = gate.decide(
        _event(mentions_other_users=True),
        group_mode="ai_decides",
        linked=True,
        key=key,
        at=230.0,
    )
    assert expired.action == "context_only"


def test_auto_evaluation_rate_limit_uses_sliding_window() -> None:
    now = [0.0]
    gate = GroupGate(clock=lambda: now[0], max_auto_evaluations=3, cooldown_seconds=60.0)
    key = ("discord", uuid4(), "chat-1")
    assert gate.allow_auto_evaluation(key, at=0.0)
    assert gate.allow_auto_evaluation(key, at=10.0)
    assert gate.allow_auto_evaluation(key, at=20.0)
    assert not gate.allow_auto_evaluation(key, at=30.0)
    assert gate.allow_auto_evaluation(key, at=61.0)
    assert not gate.allow_auto_evaluation(key, at=61.0)
    assert gate.allow_auto_evaluation(key, at=70.0)
    assert gate.allow_auto_evaluation(key, at=80.0)
