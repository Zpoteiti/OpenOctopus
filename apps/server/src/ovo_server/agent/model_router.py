"""Model router — the LangChain-native model layer (no LiteLLM).

Responsibilities (Phase 1 iron laws):

1. Build chat models via ``langchain.chat_models.init_chat_model`` with
   per-user/team/trial configuration (BYOK, base URLs, custom endpoints).
2. Resilience: ``tenacity`` exponential backoff + jitter on transient
   provider errors (rate limit, timeout, connection, 5xx).
3. Multimodal normalization: image inputs in any common shape (raw bytes,
   base64 string, ``{"type": "image", ...}`` dicts) are normalized to the
   canonical ``image_url`` content-part form before hitting the provider.
4. Streaming usage correction: providers report usage inconsistently
   (final-chunk-only, cumulative-every-chunk, or split across events).
   ``StreamingUsageCorrector`` deduplicates by taking the per-field maximum
   across chunks, which is correct for all three reporting styles.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import tenacity
from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, UsageMetadata
from langchain_core.outputs import ChatGenerationChunk

from ovo_server.services.model_resolver import ResolvedModelConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Model factory injection slot.
#
# Production resolves real chat models via ``chat_model_from_config``. Tests
# (and any exotic deployment) may install a factory process-wide; this is a
# dependency-injection slot, NOT session state — every request still resolves
# its configuration independently through the three-tier resolver.
# ---------------------------------------------------------------------------

ModelFactory = Callable[[ResolvedModelConfig], BaseChatModel]
_custom_model_factory: ModelFactory | None = None


def set_model_factory(factory: ModelFactory | None) -> None:
    """Install (or clear, with ``None``) the process-wide model factory."""
    global _custom_model_factory
    _custom_model_factory = factory


def build_chat_model(config: ResolvedModelConfig) -> BaseChatModel:
    """Resolve a configuration into a chat model (factory slot first)."""
    if _custom_model_factory is not None:
        return _custom_model_factory(config)
    return chat_model_from_config(config)


class ModelBuildError(Exception):
    """Raised when a chat model cannot be built (alias / missing package).

    Carries a human-readable reason so the conversation surface can show
    ``run.failed`` instead of hanging on "thinking" forever (QA P0-1).
    """


#: Standard provider alias normalization (QA P0-1). LangChain 1.x infers
#: ``google_vertexai`` from a bare ``gemini:`` prefix, which explodes with an
#: ``ImportError`` when ``langchain-google-vertexai`` is not installed. The
#: resolver therefore stores user-chosen aliases (``gemini``, ``google``, …)
#: and they are normalized to canonical LangChain provider ids here.
_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "google_genai",
    "google": "google_genai",
    "googleai": "google_genai",
    "google_ai": "google_genai",
    "vertexai": "google_vertexai",
    "vertex": "google_vertexai",
    "google_vertex": "google_vertexai",
    "anthropic_ai": "anthropic",
    "claude": "anthropic",
    "openai_chat": "openai",
    "chatgpt": "openai",
    "ollama_chat": "ollama",
    "open_router": "openrouter",
    "silicon_flow": "siliconflow",
    "deepseek_ai": "deepseek",
}

_OPENAI_COMPAT_BASE_URLS: dict[str, str] = {
    "siliconflow": "https://api.siliconflow.cn/v1",
    "deepseek": "https://api.deepseek.com/v1",
}


def normalize_provider(provider: str) -> str:
    """Normalize a user-supplied provider string to a canonical LangChain id.

    Case- and whitespace-insensitive; unknown providers pass through
    (lowercased) so custom LangChain ids keep working.
    """
    cleaned = provider.strip().lower()
    return _PROVIDER_ALIASES.get(cleaned, cleaned)

# Provider error class names that are worth retrying (SDK-agnostic matching so
# both openai and anthropic — or any compatible SDK — are covered uniformly).
_RETRYABLE_ERROR_NAMES = frozenset(
    {
        "RateLimitError",
        "APITimeoutError",
        "APIConnectionError",
        "InternalServerError",
        "ServiceUnavailableError",
        "OverloadedError",
        "TimeoutError",
        "ConnectionError",
        "ConnectionResetError",
    }
)

_RETRY_MAX_ATTEMPTS = 4


def _is_retryable(exc: BaseException) -> bool:
    """True when the exception looks like a transient provider failure."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return type(exc).__name__ in _RETRYABLE_ERROR_NAMES


#: Provider HTTP timeout (seconds). The OpenAI SDK defaults to 600s, which can
#: pin a worker for ten minutes on a stalled connection; 60s keeps every
#: automation attempt bounded so the retry/DLQ layers stay effective.
_DEFAULT_PROVIDER_TIMEOUT_SECONDS = 60.0


def _attach_catalog_profile(model: BaseChatModel, provider: str, model_name: str) -> None:
    """Populate ``model.profile`` from models.dev when missing or incomplete."""
    from ovo_server.services.model_catalog import get_model_catalog

    existing = getattr(model, "profile", None)
    if isinstance(existing, dict) and existing.get("max_input_tokens") and (
        "image_inputs" in existing
    ):
        return
    catalog_profile = get_model_catalog().to_model_profile(provider, model_name)
    if not catalog_profile:
        return
    merged = {**(existing if isinstance(existing, dict) else {}), **catalog_profile}
    import contextlib

    with contextlib.suppress(Exception):
        model.profile = merged  # type: ignore[assignment]
        return
    with contextlib.suppress(Exception):
        object.__setattr__(model, "profile", merged)


def _variant_kwargs(
    provider: str, variant: str | None, *, spec_provider: str | None = None
) -> dict[str, Any]:
    if not variant:
        return {}
    level = variant.strip().lower()
    if not level or level == "off":
        return {}
    effective_protocol = spec_provider or provider
    budgets = {
        "minimal": 1024,
        "low": 2048,
        "medium": 8192,
        "high": 16384,
        "xhigh": 24576,
        "max": 32768,
        "ultra": 49152,
    }
    if provider == "openrouter" or effective_protocol == "openrouter":
        if level == "none":
            return {"reasoning": {"enabled": False}}
        return {"reasoning": {"effort": level}}
    if effective_protocol == "anthropic":
        if level == "none":
            return {"thinking": {"type": "disabled"}}
        return {"thinking": {"type": "enabled", "budget_tokens": budgets.get(level, 8192)}}
    if effective_protocol == "google_genai":
        if level == "none":
            return {"thinking_budget": 0}
        return {"thinking_budget": budgets.get(level, 8192)}
    if effective_protocol == "openai":
        return {"reasoning_effort": level}
    return {}


def _is_official_openai_base_url(base_url: str | None) -> bool:
    if not base_url:
        return True
    cleaned = base_url.strip().lower().rstrip("/")
    return cleaned.startswith("https://api.openai.com")


def _build_reasoning_openai_model(kwargs: dict[str, Any], model_name: str) -> BaseChatModel:
    """Build a ChatOpenAI subclass that preserves ``delta.reasoning_content``."""
    from langchain_openai import ChatOpenAI

    class _ReasoningChatOpenAI(ChatOpenAI):
        def _convert_chunk_to_generation_chunk(
            self,
            chunk: dict[str, Any],
            default_chunk_class: type,
            base_generation_info: dict[str, Any] | None,
        ) -> ChatGenerationChunk | None:
            gen = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            if gen is None:
                return None
            choices = chunk.get("choices") or (chunk.get("chunk") or {}).get("choices") or []
            if choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta")
                if isinstance(delta, dict):
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        existing = gen.message.additional_kwargs.get("reasoning_content")
                        gen.message.additional_kwargs["reasoning_content"] = (
                            f"{existing}{reasoning}"
                            if isinstance(existing, str) and existing
                            else reasoning
                        )
            return gen

    return _ReasoningChatOpenAI(model=model_name, **kwargs)


def chat_model_from_config(config: ResolvedModelConfig) -> BaseChatModel:
    """Construct a chat model from a resolved configuration.

    Uses ``langchain_openrouter.ChatOpenRouter`` for OpenRouter, a lightweight
    reasoning-preserving ``ChatOpenAI`` subclass for third-party OpenAI-compatible
    Chat Completions endpoints, and LangChain's native ``init_chat_model``
    (composed with ``deepagents.profiles``) for official provider endpoints.
    """
    from deepagents.profiles.provider.provider_profiles import apply_provider_profile

    from ovo_server.services.model_catalog import get_provider_preset

    provider = normalize_provider(config.provider)
    preset = get_provider_preset(provider)
    base_url = config.base_url or (
        preset.default_base_url if preset is not None else _OPENAI_COMPAT_BASE_URLS.get(provider)
    )
    if preset is not None:
        spec_provider = preset.protocol
    elif provider in ("siliconflow", "deepseek", "openai_compatible"):
        spec_provider = "openai"
    else:
        spec_provider = provider
    spec = f"{spec_provider}:{config.model_name}"

    if provider == "openrouter":
        from langchain_openrouter import ChatOpenRouter

        or_profile_kwargs = apply_provider_profile(f"openrouter:{config.model_name}")
        or_kwargs: dict[str, Any] = {
            **or_profile_kwargs,
            "model": config.model_name,
            "timeout": int(_DEFAULT_PROVIDER_TIMEOUT_SECONDS),
        }
        if config.api_key:
            or_kwargs["api_key"] = config.api_key
        if base_url:
            or_kwargs["base_url"] = base_url
        or_kwargs.update(_variant_kwargs(provider, config.variant, spec_provider="openrouter"))
        try:
            model: BaseChatModel = ChatOpenRouter(**or_kwargs)
        except Exception as exc:
            raise ModelBuildError(
                f"cannot build chat model 'openrouter:{config.model_name}': {exc}"
            ) from exc
        _attach_catalog_profile(model, provider, config.model_name)
        return model

    kwargs: dict[str, Any] = {
        "timeout": _DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    }
    if config.api_key:
        kwargs["api_key"] = config.api_key
    if base_url:
        kwargs["base_url"] = base_url
    kwargs.update(_variant_kwargs(provider, config.variant, spec_provider=spec_provider))

    use_compat_completions = spec_provider == "openai" and (
        provider in ("openai_compatible", "siliconflow", "deepseek")
        or not _is_official_openai_base_url(base_url)
    )
    if use_compat_completions:
        compat_kwargs: dict[str, Any] = {
            **kwargs,
            "use_responses_api": False,
            "stream_usage": True,
        }
        try:
            compat_model = _build_reasoning_openai_model(compat_kwargs, config.model_name)
        except Exception as exc:
            raise ModelBuildError(
                f"cannot build chat model '{provider}:{config.model_name}': {exc}"
            ) from exc
        _attach_catalog_profile(compat_model, provider, config.model_name)
        return compat_model

    try:
        merged_kwargs = apply_provider_profile(spec, kwargs)
        built = init_chat_model(spec, **merged_kwargs)
    except ImportError as exc:
        raise ModelBuildError(
            f"provider '{provider}' is not installed on this server ({exc}). "
            f"Install the matching langchain integration package, or pick a "
            f"provider this deployment ships (e.g. openai, anthropic, google_genai, openrouter)."
        ) from exc
    except Exception as exc:
        raise ModelBuildError(
            f"cannot build chat model '{provider}:{config.model_name}': {exc}"
        ) from exc
    assert isinstance(built, BaseChatModel)  # narrow the configurable-model union
    _attach_catalog_profile(built, provider, config.model_name)
    logger.debug(
        "model built: provider=%s model=%s source=%s variant=%s",
        provider,
        config.model_name,
        config.source,
        config.variant,
    )
    return built


# -- resilience ------------------------------------------------------------------


@tenacity.retry(
    retry=tenacity.retry_if_exception(_is_retryable),
    wait=tenacity.wait_exponential_jitter(initial=0.5, max=8.0),
    stop=tenacity.stop_after_attempt(_RETRY_MAX_ATTEMPTS),
    reraise=True,
)
async def ainvoke_with_retry(
    model: BaseChatModel, messages: Iterable[Any], **kwargs: Any
) -> Any:
    """``model.ainvoke`` with exponential-backoff retries on transient errors."""
    return await model.ainvoke(list(messages), **kwargs)


async def astream_with_retry(
    model: BaseChatModel, messages: Iterable[Any], **kwargs: Any
) -> AsyncIterator[Any]:
    """``model.astream`` with retry that only fires before the first chunk.

    Retrying mid-stream would duplicate already-yielded tokens, so once any
    chunk has been produced the exception is re-raised immediately.
    """
    message_list = list(messages)
    started = False
    attempt = 0
    while True:
        try:
            async for chunk in model.astream(message_list, **kwargs):
                started = True
                yield chunk
            return
        except Exception as exc:  # noqa: BLE001 — classified below
            if started or not _is_retryable(exc) or attempt >= _RETRY_MAX_ATTEMPTS - 1:
                raise
            attempt += 1
            delay = min(8.0, 0.5 * (2**attempt))
            logger.warning("stream attempt %d failed (%s); retrying in %.1fs", attempt, exc, delay)
            await asyncio.sleep(delay)


# -- multimodal image normalization -----------------------------------------------


def normalize_message_content(content: Any) -> list[dict[str, Any]]:
    """Normalize message content into canonical LangChain content parts.

    Accepts and converts:
    - plain strings                                  -> ``[{"type": "text", ...}]``
    - ``{"type": "text", ...}`` parts                -> passthrough
    - ``{"type": "image_url", ...}`` parts           -> passthrough (canonical)
    - ``{"type": "image", "data"/"base64"/"b64_json"}`` dicts -> ``image_url``
      (raw base64 or data-URL strings both accepted)
    - ``{"type": "image", "url": "http(s)://..."}``  -> ``image_url``
    - ``bytes`` elements                             -> data-URL ``image_url``
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}]

    if isinstance(content, (bytes, bytearray)):
        return [{"type": "image_url", "image_url": {"url": _bytes_to_data_url(bytes(content))}}]

    if not isinstance(content, Iterable):
        return [{"type": "text", "text": str(content)}]

    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
            continue
        if isinstance(part, (bytes, bytearray)):
            parts.append(
                {"type": "image_url", "image_url": {"url": _bytes_to_data_url(bytes(part))}}
            )
            continue
        if isinstance(part, BaseMessage):
            parts.append({"type": "text", "text": part.text})
            continue
        if isinstance(part, dict):
            parts.append(_normalize_part_dict(part))
            continue
        parts.append({"type": "text", "text": str(part)})
    return parts


def _normalize_part_dict(part: dict[str, Any]) -> dict[str, Any]:
    """Normalize one dict content part to the canonical form."""
    part_type = str(part.get("type", "")).lower()

    if part_type in ("text", "image_url"):
        return part  # already canonical

    if part_type == "image":
        url = part.get("url")
        if isinstance(url, str) and url:
            return {"type": "image_url", "image_url": {"url": url}}
        data = part.get("data") or part.get("base64") or part.get("b64_json")
        mime = str(part.get("mime_type") or part.get("media_type") or "image/png")
        if isinstance(data, str) and data:
            return {"type": "image_url", "image_url": {"url": _to_data_url(data, mime)}}
        if isinstance(data, (bytes, bytearray)):
            return {
                "type": "image_url",
                "image_url": {"url": _bytes_to_data_url(bytes(data), mime)},
            }

    # Unknown shape: keep it verbatim so provider-specific parts survive.
    return part


def _bytes_to_data_url(data: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _to_data_url(value: str, mime: str) -> str:
    """Accept bare base64 or an existing data URL; return a data URL."""
    if value.startswith("data:"):
        return value
    return _bytes_to_data_url(base64.b64decode(value), mime)


# -- streaming usage deduplication correction ---------------------------------------


@dataclass
class StreamingUsageCorrector:
    """Accumulate usage across stream chunks with de-duplication.

    Provider reporting styles observed in the wild:

    - final-chunk-only (OpenAI ``stream_options.include_usage``)
    - cumulative values repeated in every chunk (some gateways)
    - split across events (Anthropic: input at ``message_start``,
      output at ``message_delta``)

    Naive summation overcounts the cumulative style. Taking the **per-field
    maximum** across all observed usage payloads is correct for every style:
    cumulative values are monotonically non-decreasing, so the maximum equals
    the true final count; single-event and split styles contribute their only
    value; duplicated payloads collapse to one.
    """

    _input_tokens: int = 0
    _output_tokens: int = 0
    _cached_input_tokens: int = 0
    _reasoning_tokens: int = 0
    _total_tokens: int = 0
    _chunks_seen: int = 0

    def update(self, usage: dict[str, Any] | None) -> None:
        """Ingest one chunk's usage payload (``None`` when absent)."""
        if not usage:
            return
        self._chunks_seen += 1
        self._input_tokens = max(self._input_tokens, _coerce_int(usage.get("input_tokens")))
        self._output_tokens = max(self._output_tokens, _coerce_int(usage.get("output_tokens")))
        self._total_tokens = max(self._total_tokens, _coerce_int(usage.get("total_tokens")))
        input_details = usage.get("input_token_details")
        if isinstance(input_details, dict):
            self._cached_input_tokens = max(
                self._cached_input_tokens, _coerce_int(input_details.get("cache_read"))
            )
        output_details = usage.get("output_token_details")
        if isinstance(output_details, dict):
            self._reasoning_tokens = max(
                self._reasoning_tokens, _coerce_int(output_details.get("reasoning"))
            )

    def detailed_usage(self) -> dict[str, int] | None:
        """Extended usage dict for immutable ledger persistence."""
        if (
            self._input_tokens == 0
            and self._output_tokens == 0
            and self._total_tokens == 0
        ):
            return None
        total = max(self._total_tokens, self._input_tokens + self._output_tokens)
        return {
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "cached_input_tokens": self._cached_input_tokens,
            "reasoning_tokens": self._reasoning_tokens,
            "total_tokens": total,
        }

    def final_usage(self) -> UsageMetadata | None:
        """The corrected usage metadata, or ``None`` when nothing was seen.

        The total is the maximum of (reported totals, input+output sum), so
        split-style reporting (input in one event, output in another) still
        yields the correct combined total.
        """
        if self._input_tokens == 0 and self._output_tokens == 0 and self._total_tokens == 0:
            return None
        total = max(self._total_tokens, self._input_tokens + self._output_tokens)
        return UsageMetadata(
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            total_tokens=total,
        )


def _coerce_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def merge_usage(usages: Iterable[dict[str, Any] | None]) -> UsageMetadata | None:
    """De-duplicated merge of multiple usage payloads (non-streaming helper)."""
    corrector = StreamingUsageCorrector()
    for usage in usages:
        corrector.update(usage)
    return corrector.final_usage()
