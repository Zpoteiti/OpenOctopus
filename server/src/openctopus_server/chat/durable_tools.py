"""Register Harness tools as DBOS durable operations.

DBOSDurability journals dynamic toolsets, but not ordinary FunctionToolsets.
Keep the official capability implementations and expose their tools through that public
boundary so completed reads and mutations replay from the execution journal.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic_ai.capabilities import AbstractCapability, WrapperCapability
from pydantic_ai.tools import AgentDepsT, RunContext
from pydantic_ai.toolsets import AbstractToolset, DynamicToolset


class _NoopCapability(AbstractCapability[AgentDepsT]):
    pass


@dataclass
class DurableTools(WrapperCapability[AgentDepsT]):
    wrapped: AbstractCapability[AgentDepsT]
    enabled: Callable[[RunContext[AgentDepsT]], bool] | None = None
    _tools: DynamicToolset[AgentDepsT] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        # Register a stable toolset; tenant data is resolved from task-local scope.
        tools = self.wrapped.get_toolset()
        assert isinstance(tools, AbstractToolset)
        enabled = self.enabled

        def resolve(ctx: RunContext[AgentDepsT]) -> AbstractToolset[AgentDepsT] | None:
            if enabled is not None and not enabled(ctx):
                return None
            return tools

        self._tools = DynamicToolset(resolve, id=f"{self.wrapped.id or type(self.wrapped).__name__}-tools")

    async def for_run(self, ctx: RunContext[AgentDepsT]) -> AbstractCapability[AgentDepsT]:
        if self.enabled is not None and not self.enabled(ctx):
            return _NoopCapability()
        return await super().for_run(ctx)

    def get_toolset(self) -> DynamicToolset[AgentDepsT]:
        return self._tools
