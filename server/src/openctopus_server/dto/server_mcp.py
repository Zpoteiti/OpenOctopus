from pydantic import BaseModel, ConfigDict


class ServerMcpRuntimeError(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str
    message: str


class ServerMcpRuntimeSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    configured: bool
    active_sessions: int
    idle_sessions: int
    closing_sessions: int
    active_calls: int
    last_error: ServerMcpRuntimeError | None
