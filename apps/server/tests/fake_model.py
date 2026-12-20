"""Deterministic scripted chat model for engine/HITL/SSE tests.

No network, no tokens: responses are canned ``AIMessage``s. Tool-call turns are
counted from the message history so the script advances exactly like a real
agent loop would.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage


class ScriptedModel(BaseChatModel):
    """Returns canned responses; the last one repeats when exhausted."""

    responses: list[Any]

    @property
    def _llm_type(self) -> str:
        return "scripted"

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

        turn = sum(1 for m in messages if isinstance(m, AIMessage) and m.tool_calls)
        idx = min(turn, len(self.responses) - 1)
        return ChatResult(generations=[ChatGeneration(message=self.responses[idx])])


def tool_call_message(
    tool_name: str, args: dict[str, Any], call_id: str = "call-1", content: str = ""
) -> AIMessage:
    """An AIMessage that requests one tool call."""
    return AIMessage(
        content=content,
        tool_calls=[{"name": tool_name, "args": args, "id": call_id}],
    )


def final_message(content: str = "all done") -> AIMessage:
    """A plain final assistant message."""
    return AIMessage(content=content)
