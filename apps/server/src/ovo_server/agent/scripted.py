"""Deterministic chat model for dual-replica load tests (``OVO_TEST_MODE=1``).

Behaviour (content-addressed, stateless — safe across replicas):

- A user message starting with ``hitl:`` triggers exactly one ``execute``
  tool-call turn (which the HITL matrix gates), then a final acknowledgement.
- Any other message gets a deterministic acknowledgement immediately.

No network, no tokens, no shared state: every replica produces identical
responses for identical inputs, which is what makes the 200-concurrency
cross-replica load test deterministic.
"""

from __future__ import annotations

import hashlib
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

HITL_MARKER = "hitl:"


class LoadTestModel(BaseChatModel):
    """Scripted model used only when ``OVO_TEST_MODE`` is enabled."""

    @property
    def _llm_type(self) -> str:
        return "loadtest-scripted"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        from langchain_core.outputs import ChatGeneration, ChatResult

        tool_call_turns = sum(
            1 for m in messages if isinstance(m, AIMessage) and m.tool_calls
        )
        last_user_text = ""
        for message in reversed(messages):
            if getattr(message, "type", "") == "human":
                last_user_text = str(getattr(message, "content", ""))
                break

        wants_hitl = last_user_text.startswith(HITL_MARKER) and tool_call_turns == 0
        if wants_hitl:
            digest = hashlib.sha256(last_user_text.encode("utf-8")).hexdigest()[:12]
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="requesting approval",
                            tool_calls=[
                                {
                                    "name": "execute",
                                    "args": {"command": f"print('{digest}')"},
                                    "id": f"lt-{digest}",
                                }
                            ],
                        )
                    )
                ]
            )

        digest = hashlib.sha256(last_user_text.encode("utf-8")).hexdigest()[:12]
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content=f"ack:{digest}:{tool_call_turns}"))
            ]
        )
