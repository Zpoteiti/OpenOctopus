from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema


def _bounded_deny_entry(value: str) -> str:
    if "\x00" in value or len(value.encode("utf-8")) > 512:
        raise ValueError("denylist entry must be at most 512 UTF-8 bytes and contain no NUL")
    return value


WebFetchDenyEntry = Annotated[
    str,
    Field(min_length=1, pattern=r".*\S.*"),
    AfterValidator(_bounded_deny_entry),
]
WebFetchDenylist = Annotated[list[WebFetchDenyEntry], Field(max_length=256)]
PositiveInt = Annotated[int, Field(ge=1)]
NonEmptyString = Annotated[str, Field(min_length=1)]
CompactionThreshold = Annotated[int, Field(ge=4001)]
ConcurrencyLimit = Annotated[int, Field(ge=0, le=1_000_000)]
OutputTokenLimit = Annotated[int, Field(ge=1, le=1_000_000)]
NonNegativeFloat = Annotated[float, Field(ge=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]
ModelProtocol = Literal["anthropic", "openai"]
DefaultSoul = Annotated[str, Field(min_length=1, max_length=32_000, pattern=r".*\S.*")]


class ConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_protocol: ModelProtocol | SkipJsonSchema[None] = Field(
        default=None, description="Model API protocol used by the configured endpoint.",
    )

    quota_bytes: PositiveInt | SkipJsonSchema[None] = Field(
        default=None,
        description="Per-user personal workspace quota in bytes.",
        examples=[524_288_000],
    )
    shared_workspace_quota_bytes: PositiveInt | SkipJsonSchema[None] = Field(
        default=None,
        description="Maximum quota for one shared workspace in bytes.",
        examples=[524_288_000],
    )
    llm_endpoint: NonEmptyString | SkipJsonSchema[None] = Field(
        default=None,
        description="Unversioned model API base URL; omit /v1.",
        examples=["https://api.siliconflow.cn"],
    )
    llm_api_key: NonEmptyString | SkipJsonSchema[None] = Field(
        default=None,
        description="New provider credential; omit to retain the configured key.",
        examples=["sk-your-provider-key"],
    )
    llm_model: NonEmptyString | SkipJsonSchema[None] = Field(
        default=None,
        description="Provider model identifier.",
        examples=["Qwen/Qwen3.5-4B"],
    )
    llm_max_context_tokens: PositiveInt | SkipJsonSchema[None] = Field(
        default=None,
        description="Provider context-window size.",
        examples=[131_072],
    )
    llm_compaction_threshold_tokens: CompactionThreshold | SkipJsonSchema[None] = Field(
        default=None,
        description="Remaining-token headroom that triggers history compaction.",
        examples=[16_000],
    )
    llm_max_concurrent_requests: ConcurrencyLimit | SkipJsonSchema[None] = Field(
        default=None,
        description="Maximum in-flight provider calls; zero means unlimited.",
        examples=[8],
    )
    llm_max_output_tokens: OutputTokenLimit | SkipJsonSchema[None] = Field(
        default=None,
        description="Provider output budget, including thinking tokens.",
        examples=[16_384],
    )
    default_soul: DefaultSoul | SkipJsonSchema[None] = Field(
        default=None,
        description="Default agent identity used when a personal SOUL.md is absent.",
        examples=["You are OvO, the user's personal AI partner."],
    )
    web_fetch_denylist: WebFetchDenylist | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Complete canonical Server web_fetch denylist; an empty list permits "
            "every otherwise-valid HTTP(S) target."
        ),
        examples=[["127.0.0.0/8", "169.254.169.254/32"]],
    )
    web_search_enabled: bool | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Enable or disable the native SearXNG web_search tool when "
            "OPENOCTOPUS_SEARXNG_URL is configured."
        ),
        examples=[True],
    )
    browser_enabled: bool | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Enable or disable the cloud browser (@browser) sidecar capability when "
            "OPENOCTOPUS_BROWSER_CDP_URL is configured."
        ),
        examples=[True],
    )
    prompt_injection_defender_enabled: bool | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Mount the Prompt Injection Defender guardrail that classifies tool "
            "results for indirect prompt injection."
        ),
        examples=[True],
    )
    tool_call_judge_enabled: bool | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Run the optional ToolCallJudge semantic risk judge before device exec; "
            "high-risk calls are escalated to an approval card or blocked."
        ),
        examples=[False],
    )
    cloud_sandbox_enabled: bool | SkipJsonSchema[None] = Field(
        default=None,
        description="Enable the zero-host cloud Python sandbox (@sandbox / run_python_sandbox).",
        examples=[True],
    )
    spend_daily_usd_limit: NonNegativeFloat | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Per-user daily USD spend ceiling; send null to clear an existing ceiling."
        ),
        examples=[10.0],
    )
    spend_daily_token_limit: NonNegativeInt | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "Per-user daily token spend ceiling; send null to clear an existing ceiling."
        ),
        examples=[200_000],
    )
    spend_monthly_usd_limit: NonNegativeFloat | SkipJsonSchema[None] = Field(
        default=None,
        description="Per-user monthly USD spend ceiling; send null to clear an existing ceiling.",
        examples=[100.0],
    )
    spend_monthly_token_limit: NonNegativeInt | SkipJsonSchema[None] = Field(
        default=None,
        description="Per-user monthly token spend ceiling; send null to clear an existing ceiling.",
        examples=[2_000_000],
    )
    exa_api_key: NonEmptyString | SkipJsonSchema[None] = Field(
        default=None,
        description="Organization-shared Exa API key; omit to retain the configured key.",
        examples=["exa-your-key"],
    )
    youdotcom_api_key: NonEmptyString | SkipJsonSchema[None] = Field(
        default=None,
        description="Organization-shared You.com API key; omit to retain the configured key.",
        examples=["you-your-key"],
    )


class AdminConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm_protocol: ModelProtocol = Field(description="Model API protocol used by the configured endpoint.")

    quota_bytes: int = Field(
        description="Per-user personal workspace quota in bytes.",
        examples=[524_288_000],
    )
    shared_workspace_quota_bytes: int = Field(
        description="Maximum quota for one shared workspace in bytes.",
        examples=[524_288_000],
    )
    llm_endpoint: str | None = Field(
        description="Unversioned model API base URL; omit /v1.",
        examples=["https://api.siliconflow.cn"],
    )
    llm_api_key: str | None = Field(
        description='Null when unset; "<redacted>" when configured.',
        examples=["<redacted>"],
    )
    llm_model: str | None = Field(
        description="Provider model identifier.",
        examples=["Qwen/Qwen3.5-4B"],
    )
    llm_max_context_tokens: int | None = Field(
        description="Configured provider context-window size.",
        examples=[131_072],
    )
    llm_compaction_threshold_tokens: int | None = Field(
        description="Remaining-token headroom that triggers history compaction.",
        examples=[16_000],
    )
    llm_max_concurrent_requests: int | None = Field(
        description="Maximum in-flight provider calls; zero means unlimited.",
        examples=[8],
    )
    llm_max_output_tokens: int = Field(
        description="Provider output budget, including thinking tokens.",
        examples=[16_384],
    )
    default_soul: str = Field(
        description="Default agent identity used when a personal SOUL.md is absent.",
        examples=["You are OvO, the user's personal AI partner."],
    )
    web_fetch_denylist: list[str] = Field(
        description=(
            "Canonical Server web_fetch CIDR, IP, hostname, or host:port entries; "
            "an empty list permits every otherwise-valid HTTP(S) target."
        ),
        examples=[["127.0.0.0/8", "169.254.169.254/32"]],
    )
    web_search_enabled: bool = Field(
        description="Whether the native SearXNG web_search tool is enabled.",
        examples=[True],
    )
    web_search_configured: bool = Field(
        description="Whether OPENOCTOPUS_SEARXNG_URL is configured on the server.",
        examples=[True],
    )
    browser_enabled: bool = Field(
        description="Whether the cloud browser (@browser) capability is enabled.",
        examples=[True],
    )
    browser_configured: bool = Field(
        description="Whether OPENOCTOPUS_BROWSER_CDP_URL is configured on the server.",
        examples=[True],
    )
    prompt_injection_defender_enabled: bool = Field(
        description="Whether the Prompt Injection Defender guardrail is mounted.",
        examples=[False],
    )
    tool_call_judge_enabled: bool = Field(
        description="Whether the optional ToolCallJudge risk judge gates device exec.",
        examples=[False],
    )
    cloud_sandbox_enabled: bool = Field(
        description="Whether the zero-host cloud Python sandbox is enabled.",
        examples=[True],
    )
    prompt_injection_defender_available: bool = Field(
        description="Whether the optional stackone-defender dependency is installed.",
        examples=[True],
    )
    spend_daily_usd_limit: float | None = Field(
        description="Per-user daily USD spend ceiling; null means unlimited.",
        examples=[10.0],
    )
    spend_daily_token_limit: int | None = Field(
        description="Per-user daily token spend ceiling; null means unlimited.",
        examples=[200_000],
    )
    spend_monthly_usd_limit: float | None = Field(
        description="Per-user monthly USD spend ceiling; null means unlimited.",
        examples=[100.0],
    )
    spend_monthly_token_limit: int | None = Field(
        description="Per-user monthly token spend ceiling; null means unlimited.",
        examples=[2_000_000],
    )
    exa_api_key: str | None = Field(
        description='Null when unset; "<redacted>" when configured.',
        examples=["<redacted>"],
    )
    youdotcom_api_key: str | None = Field(
        description='Null when unset; "<redacted>" when configured.',
        examples=["<redacted>"],
    )
