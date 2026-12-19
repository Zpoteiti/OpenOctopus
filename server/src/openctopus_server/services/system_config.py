from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.config import get_settings
from openctopus_server.db.advisory import (
    lock_personal_quota_write,
    lock_shared_quota_write,
)
from openctopus_server.db.models import SystemConfig
from openctopus_server.dto.config import AdminConfig, ConfigPatch, ModelProtocol
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError, ToolError
from openctopus_server.http_client import get_shared_http_client
from openctopus_server.network_policy import (
    DEFAULT_SSRF_DENYLIST,
    SsrfPolicy,
    canonicalize_ssrf_denylist,
    compile_ssrf_policy,
)

_QUOTA_DEFAULT = 524288000  # 500 MiB
LLM_MAX_OUTPUT_TOKENS_DEFAULT = 16_384
DEFAULT_SOUL = "You are OvO, the user's personal AI partner."
_REDACTED = "<redacted>"
_TOKEN_LIMIT_KEYS = {
    "llm_max_context_tokens",
    "llm_compaction_threshold_tokens",
    "llm_max_output_tokens",
}
_SPEND_LIMIT_KEYS = {
    "spend_daily_usd_limit",
    "spend_daily_token_limit",
    "spend_monthly_usd_limit",
    "spend_monthly_token_limit",
}
_SHARED_SEARCH_KEYS = {"exa_api_key", "youdotcom_api_key"}
_SHARED_SEARCH_KEY_BY_PLUGIN = {"exa": "exa_api_key", "youdotcom": "youdotcom_api_key"}

_CONFIG_KEYS = {
    "llm_protocol",
    "quota_bytes",
    "shared_workspace_quota_bytes",
    "llm_endpoint",
    "llm_api_key",
    "llm_model",
    "llm_max_context_tokens",
    "llm_compaction_threshold_tokens",
    "llm_max_concurrent_requests",
    "llm_max_output_tokens",
    "default_soul",
    "web_fetch_denylist",
    "web_search_enabled",
    "browser_enabled",
    "prompt_injection_defender_enabled",
    "tool_call_judge_enabled",
    "cloud_sandbox_enabled",
    *_SPEND_LIMIT_KEYS,
    *_SHARED_SEARCH_KEYS,
}


@dataclass(frozen=True)
class SpendLimitConfig:
    """Per-user spend ceilings; any None window means unlimited."""

    daily_usd: float | None = None
    daily_tokens: int | None = None
    monthly_usd: float | None = None
    monthly_tokens: int | None = None

    @property
    def configured(self) -> bool:
        return any(
            value is not None
            for value in (self.daily_usd, self.daily_tokens, self.monthly_usd, self.monthly_tokens)
        )


def _spend_limit_config(rows: dict[str, Any]) -> SpendLimitConfig:
    def number(key: str) -> Any:
        value = rows.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    return SpendLimitConfig(
        daily_usd=number("spend_daily_usd_limit"),
        daily_tokens=number("spend_daily_token_limit"),
        monthly_usd=number("spend_monthly_usd_limit"),
        monthly_tokens=number("spend_monthly_token_limit"),
    )


async def _get_all_rows(db: AsyncSession) -> dict[str, Any]:
    result = await db.execute(select(SystemConfig))
    return {row.key: row.value for row in result.scalars().all()}


async def get_config_view(db: AsyncSession) -> AdminConfig:
    rows = await _get_all_rows(db)
    spend = _spend_limit_config(rows)
    return AdminConfig(
        llm_protocol=rows.get("llm_protocol", "anthropic"),
        quota_bytes=rows.get("quota_bytes", _QUOTA_DEFAULT),
        shared_workspace_quota_bytes=rows.get("shared_workspace_quota_bytes", _QUOTA_DEFAULT),
        llm_endpoint=rows.get("llm_endpoint"),
        llm_api_key=_REDACTED if "llm_api_key" in rows else None,
        llm_model=rows.get("llm_model"),
        llm_max_context_tokens=rows.get("llm_max_context_tokens"),
        llm_compaction_threshold_tokens=rows.get("llm_compaction_threshold_tokens"),
        llm_max_concurrent_requests=rows.get("llm_max_concurrent_requests"),
        llm_max_output_tokens=rows.get("llm_max_output_tokens", LLM_MAX_OUTPUT_TOKENS_DEFAULT),
        default_soul=rows.get("default_soul", DEFAULT_SOUL),
        web_fetch_denylist=list(
            canonicalize_ssrf_denylist(
                rows.get("web_fetch_denylist", DEFAULT_SSRF_DENYLIST)
            )
        ),
        web_search_enabled=bool(rows.get("web_search_enabled", True)),
        web_search_configured=bool(get_settings().searxng_url),
        browser_enabled=bool(rows.get("browser_enabled", True)),
        browser_configured=bool(get_settings().browser_cdp_url),
        prompt_injection_defender_enabled=bool(rows.get("prompt_injection_defender_enabled", False)),
        tool_call_judge_enabled=bool(rows.get("tool_call_judge_enabled", False)),
        cloud_sandbox_enabled=bool(rows.get("cloud_sandbox_enabled", True)),
        prompt_injection_defender_available=_defender_installed(),
        spend_daily_usd_limit=spend.daily_usd,
        spend_daily_token_limit=spend.daily_tokens,
        spend_monthly_usd_limit=spend.monthly_usd,
        spend_monthly_token_limit=spend.monthly_tokens,
        exa_api_key=_REDACTED if "exa_api_key" in rows else None,
        youdotcom_api_key=_REDACTED if "youdotcom_api_key" in rows else None,
    )


def _defender_installed() -> bool:
    from importlib.util import find_spec

    return find_spec("stackone_defender") is not None


async def patch_config(db: AsyncSession, payload: ConfigPatch) -> AdminConfig:
    null_allowed = _SPEND_LIMIT_KEYS
    if any(
        getattr(payload, field) is None
        for field in payload.model_fields_set
        if field not in null_allowed
    ):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "Config values cannot be null",
        )

    data = payload.model_dump(exclude_unset=True)
    existing = await _get_all_rows(db)

    if data.get("llm_api_key") == _REDACTED:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "Cannot set llm_api_key to the redaction marker",
        )

    for shared_key in _SHARED_SEARCH_KEYS:
        if data.get(shared_key) == _REDACTED:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                f"Cannot set {shared_key} to the redaction marker",
            )

    for spend_key in _SPEND_LIMIT_KEYS:
        if spend_key in data and data[spend_key] is not None:
            value = data[spend_key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ConfigError(
                    ErrorCode.CONFIG_VALIDATION_FAILED,
                    f"{spend_key} must be a non-negative number or null",
                )
            if spend_key.endswith("token_limit") and not isinstance(value, int):
                raise ConfigError(
                    ErrorCode.CONFIG_VALIDATION_FAILED,
                    f"{spend_key} must be a whole number of tokens",
                )

    if "web_fetch_denylist" in data:
        data["web_fetch_denylist"] = list(
            canonicalize_ssrf_denylist(data["web_fetch_denylist"])
        )

    # Validate LLM identity before opening the write transaction.
    llm_identity_keys = {"llm_endpoint", "llm_api_key", "llm_model", "llm_protocol"}
    if llm_identity_keys & data.keys():
        endpoint = data.get("llm_endpoint", existing.get("llm_endpoint"))
        api_key = data.get("llm_api_key", existing.get("llm_api_key"))
        model = data.get("llm_model", existing.get("llm_model"))
        if not (endpoint and api_key and model):
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "First-time LLM setup requires llm_endpoint, llm_api_key, and llm_model together",
            )
        await validate_llm_identity(
            str(endpoint), str(api_key), str(model),
            protocol=data.get("llm_protocol", existing.get("llm_protocol", "anthropic")),
        )

    if _TOKEN_LIMIT_KEYS & data.keys():
        await db.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended('openoctopus:llm_token_limits', 0))"
            )
        )
        existing = await _get_all_rows(db)

    if "quota_bytes" in data:
        await lock_personal_quota_write(db)
        existing = await _get_all_rows(db)

    if "shared_workspace_quota_bytes" in data:
        await lock_shared_quota_write(db)
        existing = await _get_all_rows(db)

    max_output_tokens = int(
        data.get(
            "llm_max_output_tokens",
            existing.get("llm_max_output_tokens", LLM_MAX_OUTPUT_TOKENS_DEFAULT),
        )
    )
    raw_context_tokens = data.get("llm_max_context_tokens", existing.get("llm_max_context_tokens"))
    if raw_context_tokens is not None and max_output_tokens > int(raw_context_tokens):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "llm_max_output_tokens must not exceed llm_max_context_tokens",
        )
    raw_compaction_threshold = data.get(
        "llm_compaction_threshold_tokens",
        existing.get("llm_compaction_threshold_tokens"),
    )
    if raw_compaction_threshold is not None and (
        raw_context_tokens is None or int(raw_compaction_threshold) >= int(raw_context_tokens)
    ):
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            "llm_compaction_threshold_tokens must be less than llm_max_context_tokens",
        )

    # Upsert rows after validation succeeds.
    for key, value in data.items():
        if key not in _CONFIG_KEYS:
            continue
        result = await db.execute(select(SystemConfig).where(SystemConfig.key == key))
        row = result.scalar_one_or_none()
        if row is None:
            db.add(SystemConfig(key=key, value=value))
        else:
            row.value = value
    await db.commit()

    return await get_config_view(db)


async def load_web_search_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "web_search_enabled")
    )
    if value is None:
        return True
    return bool(value)


async def load_browser_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "browser_enabled")
    )
    if value is None:
        return True
    return bool(value)


async def load_prompt_injection_defender_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "prompt_injection_defender_enabled")
    )
    if value is None:
        return False
    return bool(value)


async def load_tool_call_judge_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "tool_call_judge_enabled")
    )
    if value is None:
        return False
    return bool(value)


async def load_cloud_sandbox_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "cloud_sandbox_enabled")
    )
    if value is None:
        return True
    return bool(value)


async def load_spend_limits(db: AsyncSession) -> SpendLimitConfig:
    rows = await _get_all_rows(db)
    return _spend_limit_config(rows)


async def load_shared_search_key(db: AsyncSession, plugin_id: str) -> str | None:
    """Return the organization-shared API key for `exa` or `youdotcom`."""
    key = _SHARED_SEARCH_KEY_BY_PLUGIN.get(plugin_id)
    if key is None:
        return None
    value = await db.scalar(select(SystemConfig.value).where(SystemConfig.key == key))
    if not isinstance(value, str) or not value:
        return None
    return value


async def load_web_fetch_policy(engine: AsyncEngine) -> SsrfPolicy:
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            value = await db.scalar(
                select(SystemConfig.value).where(SystemConfig.key == "web_fetch_denylist")
            )
        if value is None:
            return compile_ssrf_policy(None)
        if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
            raise ValueError("stored web_fetch_denylist is invalid")
        return compile_ssrf_policy(value)
    except Exception as exc:
        raise ToolError(
            ErrorCode.TOOL_DB_ERROR,
            "web_fetch network policy is unavailable",
        ) from exc


async def validate_llm_identity(
    endpoint: str,
    api_key: str,
    model: str,
    *,
    protocol: ModelProtocol = "anthropic",
    client: httpx.AsyncClient | None = None,
) -> None:
    active_client = client or get_shared_http_client()
    try:
        response = await active_client.get(
            f"{endpoint.rstrip('/')}/v1/models",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            } if protocol == "anthropic" else {"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        if response.status_code != 200:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                f"LLM endpoint returned HTTP {response.status_code}",
            )
        try:
            body = response.json()
            found = isinstance(body, dict) and isinstance(body.get("data"), list) and any(
                isinstance(item, dict) and item.get("id") == model for item in body["data"]
            )
        except ValueError:
            found = False
        if not found:
            raise ConfigError(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                f"Model '{model}' not found in endpoint models response",
            )
    except httpx.HTTPError as exc:
        raise ConfigError(
            ErrorCode.CONFIG_VALIDATION_FAILED,
            f"LLM endpoint unreachable: {exc}",
        ) from exc
