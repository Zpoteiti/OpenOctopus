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


def chat_model_from_config(config: ResolvedModelConfig) -> BaseChatModel:
    """Construct a chat model from a resolved configuration.

    Uses LangChain's native ``init_chat_model``; ``base_url`` support covers
    OpenAI-compatible endpoints (vLLM, OpenRouter, external LiteLLM proxy).
    Provider strings are alias-normalized first (``gemini`` -> ``google_genai``,
    …) so common user input never dead-ends on a provider-id inference quirk.
    """
    kwargs: dict[str, Any] = {
        "timeout": _DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    }
    if config.api_key:
        kwargs["api_key"] = config.api_key
    if config.base_url:
        kwargs["base_url"] = config.base_url

    provider = normalize_provider(config.provider)
    try:
        model = init_chat_model(f"{provider}:{config.model_name}", **kwargs)
    except ImportError as exc:
        raise ModelBuildError(
            f"provider '{provider}' is not installed on this server ({exc}). "
            f"Install the matching langchain integration package, or pick a "
            f"provider this deployment ships (e.g. openai, anthropic, google_genai)."
        ) from exc
    except Exception as exc:
        raise ModelBuildError(
            f"cannot build chat model '{provider}:{config.model_name}': {exc}"
        ) from exc
    assert isinstance(model, BaseChatModel)  # narrow the configurable-model union
    logger.debug(
        "model built: provider=%s model=%s source=%s",
        provider,
        config.model_name,
        config.source,
    )
    return model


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
