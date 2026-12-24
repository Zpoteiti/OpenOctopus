"""LiteLLM-backed metadata catalog, provider presets, ModelProfile mapping & cost estimation.

Runtime loads the bundled snapshot (``ovo_server/data/litellm_catalog_snapshot.json``,
falling back to ``models_dev_snapshot.json`` if absent) synchronously with zero network
dependency so tests and offline deployments work deterministically. In non-test
environments, an optional background task refreshes from LiteLLM's
``model_prices_and_context_window.json`` every 24 hours.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from ovo_server.core.config import Settings

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_SNAPSHOT_PATH = _DATA_DIR / "litellm_catalog_snapshot.json"
_LEGACY_SNAPSHOT_PATH = _DATA_DIR / "models_dev_snapshot.json"
_LITELLM_CATALOG_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
_REFRESH_INTERVAL_SECONDS = 24 * 3600
_ONE_MILLION = Decimal("1000000")


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    default_base_url: str | None
    catalog_key: str | None
    requires_api_key: bool = True
    protocol: str = "openai"


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openai",
        label="OpenAI",
        default_base_url=None,
        catalog_key="openai",
        protocol="openai",
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic",
        default_base_url=None,
        catalog_key="anthropic",
        protocol="anthropic",
    ),
    ProviderPreset(
        id="google_genai",
        label="Google Gemini",
        default_base_url=None,
        catalog_key="google",
        protocol="google_genai",
    ),
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        catalog_key="openrouter",
        protocol="openrouter",
    ),
    ProviderPreset(
        id="deepseek",
        label="DeepSeek",
        default_base_url="https://api.deepseek.com/v1",
        catalog_key="deepseek",
        protocol="openai",
    ),
    ProviderPreset(
        id="siliconflow",
        label="SiliconFlow",
        default_base_url="https://api.siliconflow.cn/v1",
        catalog_key="siliconflow",
        protocol="openai",
    ),
    ProviderPreset(
        id="groq",
        label="Groq",
        default_base_url="https://api.groq.com/openai/v1",
        catalog_key="groq",
        protocol="openai",
    ),
    ProviderPreset(
        id="xai",
        label="xAI (Grok)",
        default_base_url="https://api.x.ai/v1",
        catalog_key="xai",
        protocol="openai",
    ),
    ProviderPreset(
        id="mistral",
        label="Mistral",
        default_base_url="https://api.mistral.ai/v1",
        catalog_key="mistral",
        protocol="openai",
    ),
    ProviderPreset(
        id="togetherai",
        label="Together AI",
        default_base_url="https://api.together.xyz/v1",
        catalog_key="togetherai",
        protocol="openai",
    ),
    ProviderPreset(
        id="fireworks-ai",
        label="Fireworks AI",
        default_base_url="https://api.fireworks.ai/inference/v1",
        catalog_key="fireworks-ai",
        protocol="openai",
    ),
    ProviderPreset(
        id="nvidia",
        label="NVIDIA NIM",
        default_base_url="https://integrate.api.nvidia.com/v1",
        catalog_key="nvidia",
        protocol="openai",
    ),
    ProviderPreset(
        id="perplexity",
        label="Perplexity",
        default_base_url="https://api.perplexity.ai",
        catalog_key="perplexity",
        protocol="openai",
    ),
    ProviderPreset(
        id="cerebras",
        label="Cerebras",
        default_base_url="https://api.cerebras.ai/v1",
        catalog_key="cerebras",
        protocol="openai",
    ),
    ProviderPreset(
        id="zhipuai",
        label="Zhipu AI (GLM)",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        catalog_key="zhipuai",
        protocol="openai",
    ),
    ProviderPreset(
        id="zhipuai-coding-plan",
        label="Zhipu AI Coding Plan",
        default_base_url="https://open.bigmodel.cn/api/coding/paas/v4",
        catalog_key="zhipuai-coding-plan",
        protocol="openai",
    ),
    ProviderPreset(
        id="moonshotai",
        label="Moonshot AI (Kimi)",
        default_base_url="https://api.moonshot.ai/v1",
        catalog_key="moonshotai",
        protocol="openai",
    ),
    ProviderPreset(
        id="moonshotai-cn",
        label="Moonshot AI (China)",
        default_base_url="https://api.moonshot.cn/v1",
        catalog_key="moonshotai-cn",
        protocol="openai",
    ),
    ProviderPreset(
        id="alibaba",
        label="Alibaba DashScope (Intl)",
        default_base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        catalog_key="alibaba",
        protocol="openai",
    ),
    ProviderPreset(
        id="alibaba-cn",
        label="Alibaba DashScope (China)",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        catalog_key="alibaba-cn",
        protocol="openai",
    ),
    ProviderPreset(
        id="volcengine",
        label="Volcengine Ark",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        catalog_key="volcengine",
        protocol="openai",
    ),
    ProviderPreset(
        id="minimax",
        label="MiniMax",
        default_base_url="https://api.minimax.io/anthropic/v1",
        catalog_key="minimax",
        protocol="anthropic",
    ),
    ProviderPreset(
        id="minimax-cn",
        label="MiniMax (China)",
        default_base_url="https://api.minimax.cn/anthropic/v1",
        catalog_key="minimax-cn",
        protocol="anthropic",
    ),
    ProviderPreset(
        id="huggingface",
        label="Hugging Face",
        default_base_url="https://router.huggingface.co/v1",
        catalog_key="huggingface",
        protocol="openai",
    ),
    ProviderPreset(
        id="openai_compatible",
        label="OpenAI-Compatible (Custom)",
        default_base_url=None,
        catalog_key=None,
        requires_api_key=False,
        protocol="openai",
    ),
)

_PRESETS_BY_ID: dict[str, ProviderPreset] = {p.id: p for p in PROVIDER_PRESETS}

_PROVIDER_CATALOG_ALIASES: dict[str, str] = {
    "gemini": "google",
    "google": "google",
    "googleai": "google",
    "google_ai": "google",
    "google_genai": "google",
    "claude": "anthropic",
    "anthropic_ai": "anthropic",
    "openai_chat": "openai",
    "chatgpt": "openai",
}

_LITELLM_PROVIDER_MAP: dict[str, tuple[str, ...]] = {
    "openai": ("openai",),
    "anthropic": ("anthropic",),
    "google": ("gemini",),
    "openrouter": ("openrouter",),
    "deepseek": ("deepseek",),
    "groq": ("groq",),
    "xai": ("xai",),
    "mistral": ("mistral",),
    "togetherai": ("together_ai",),
    "fireworks-ai": ("fireworks_ai",),
    "nvidia": ("nvidia_nim",),
    "perplexity": ("perplexity",),
    "cerebras": ("cerebras",),
    "zhipuai": ("zai", "zhipuai"),
    "zhipuai-coding-plan": ("zai", "zhipuai"),
    "moonshotai": ("moonshot",),
    "moonshotai-cn": ("moonshot",),
    "alibaba": ("dashscope",),
    "alibaba-cn": ("dashscope",),
    "volcengine": ("volcengine",),
    "minimax": ("minimax",),
    "minimax-cn": ("minimax",),
}

_STRIP_PREFIXES: tuple[str, ...] = (
    "openai/",
    "anthropic/",
    "gemini/",
    "google/",
    "openrouter/",
    "deepseek/",
    "groq/",
    "xai/",
    "mistral/",
    "together_ai/",
    "fireworks_ai/",
    "accounts/fireworks/models/",
    "nvidia_nim/",
    "perplexity/",
    "cerebras/",
    "zai/",
    "zhipuai/",
    "moonshot/",
    "dashscope/",
    "volcengine/",
    "minimax/",
)

_SLASH_ALLOWED_PROVIDERS: frozenset[str] = frozenset(
    {"openrouter", "groq", "togetherai", "fireworks-ai", "nvidia", "huggingface", "siliconflow"}
)

_FAST_DECISION_TOKENS: tuple[str, ...] = (
    "mini",
    "nano",
    "flash",
    "haiku",
    "instant",
    "fast",
    "lite",
    "turbo",
    "small",
    "8b",
    "7b",
    "deepseek-chat",
    "air",
    "spark",
)


def get_provider_preset(provider: str) -> ProviderPreset | None:
    cleaned = provider.strip().lower()
    if cleaned in _PRESETS_BY_ID:
        return _PRESETS_BY_ID[cleaned]
    if cleaned in ("gemini", "google", "googleai", "google_ai"):
        return _PRESETS_BY_ID["google_genai"]
    if cleaned in ("claude", "anthropic_ai"):
        return _PRESETS_BY_ID["anthropic"]
    if cleaned in ("openai_chat", "chatgpt"):
        return _PRESETS_BY_ID["openai"]
    return None


def infer_model_capabilities(mode: str | None, model_id: str) -> tuple[str, ...]:
    """Map LiteLLM ``mode`` + model identifier to OpenOctopus capability tags."""
    m = (mode or "").strip().lower()
    mid = model_id.strip().lower()
    if "deep-research" in mid or "deep_research" in mid:
        return ()
    if m == "audio_transcription" or "whisper" in mid or "transcribe" in mid:
        return ("stt",)
    if m == "audio_speech" or "-tts" in mid or mid.startswith("tts-"):
        return ("tts",)
    if m == "realtime" or "realtime" in mid or ("live" in mid and "native-audio" in mid):
        return ("voice_realtime",)
    if m in ("chat", "responses", ""):
        caps = ["chat"]
        if any(tok in mid for tok in _FAST_DECISION_TOKENS):
            caps.append("fast_decision")
        return tuple(caps)
    return ()


@dataclass(frozen=True)
class ModelSpec:
    id: str
    name: str
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    image_inputs: bool = False
    pdf_inputs: bool = False
    audio_inputs: bool = False
    video_inputs: bool = False
    reasoning_output: bool = False
    reasoning_effort_levels: tuple[str, ...] = ()
    cost_input_per_1m: float | None = None
    cost_output_per_1m: float | None = None
    cost_cache_read_per_1m: float | None = None
    cost_cache_write_per_1m: float | None = None
    tool_calling: bool = True
    capabilities: tuple[str, ...] = ("chat",)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "image_inputs": self.image_inputs,
            "pdf_inputs": self.pdf_inputs,
            "audio_inputs": self.audio_inputs,
            "video_inputs": self.video_inputs,
            "reasoning_output": self.reasoning_output,
            "reasoning_effort_levels": list(self.reasoning_effort_levels),
            "cost_input_per_1m": self.cost_input_per_1m,
            "cost_output_per_1m": self.cost_output_per_1m,
            "cost_cache_read_per_1m": self.cost_cache_read_per_1m,
            "cost_cache_write_per_1m": self.cost_cache_write_per_1m,
            "tool_calling": self.tool_calling,
            "capabilities": list(self.capabilities),
        }


_CURATED_VOICE_SUPPLEMENTS: dict[str, tuple[ModelSpec, ...]] = {
    "openai": (
        ModelSpec(
            id="gpt-realtime",
            name="GPT Realtime",
            audio_inputs=True,
            tool_calling=True,
            capabilities=("voice_realtime",),
        ),
        ModelSpec(
            id="gpt-4o-realtime-preview",
            name="GPT-4o Realtime Preview",
            audio_inputs=True,
            tool_calling=True,
            capabilities=("voice_realtime",),
        ),
        ModelSpec(
            id="gpt-4o-mini-realtime-preview",
            name="GPT-4o Mini Realtime Preview",
            audio_inputs=True,
            tool_calling=True,
            capabilities=("voice_realtime",),
        ),
        ModelSpec(
            id="whisper-1",
            name="Whisper-1",
            audio_inputs=True,
            tool_calling=False,
            capabilities=("stt",),
        ),
        ModelSpec(
            id="gpt-4o-transcribe",
            name="GPT-4o Transcribe",
            audio_inputs=True,
            tool_calling=False,
            capabilities=("stt",),
        ),
        ModelSpec(
            id="gpt-4o-mini-transcribe",
            name="GPT-4o Mini Transcribe",
            audio_inputs=True,
            tool_calling=False,
            capabilities=("stt",),
        ),
        ModelSpec(
            id="tts-1",
            name="TTS-1",
            tool_calling=False,
            capabilities=("tts",),
        ),
        ModelSpec(
            id="tts-1-hd",
            name="TTS-1 HD",
            tool_calling=False,
            capabilities=("tts",),
        ),
        ModelSpec(
            id="gpt-4o-mini-tts",
            name="GPT-4o Mini TTS",
            tool_calling=False,
            capabilities=("tts",),
        ),
    ),
    "google": (
        ModelSpec(
            id="gemini-2.5-flash-native-audio-preview-12-2025",
            name="Gemini 2.5 Flash Native Audio",
            audio_inputs=True,
            tool_calling=True,
            capabilities=("voice_realtime",),
        ),
        ModelSpec(
            id="gemini-live-2.5-flash-preview",
            name="Gemini Live 2.5 Flash Preview",
            audio_inputs=True,
            tool_calling=True,
            capabilities=("voice_realtime",),
        ),
        ModelSpec(
            id="gemini-2.5-flash-preview-tts",
            name="Gemini 2.5 Flash TTS",
            tool_calling=False,
            capabilities=("tts",),
        ),
        ModelSpec(
            id="gemini-2.5-pro-preview-tts",
            name="Gemini 2.5 Pro TTS",
            tool_calling=False,
            capabilities=("tts",),
        ),
    ),
    "groq": (
        ModelSpec(
            id="whisper-large-v3",
            name="Whisper Large v3",
            audio_inputs=True,
            tool_calling=False,
            capabilities=("stt",),
        ),
        ModelSpec(
            id="whisper-large-v3-turbo",
            name="Whisper Large v3 Turbo",
            audio_inputs=True,
            tool_calling=False,
            capabilities=("stt",),
        ),
    ),
}


def _spec_from_raw(raw: dict[str, Any]) -> ModelSpec:
    efforts = raw.get("reasoning_effort_levels") or []
    raw_caps = raw.get("capabilities")
    if isinstance(raw_caps, list) and raw_caps:
        caps = tuple(str(c) for c in raw_caps)
    else:
        caps = infer_model_capabilities("chat", str(raw.get("id", ""))) or ("chat",)
    return ModelSpec(
        id=str(raw.get("id", "")),
        name=str(raw.get("name") or raw.get("id", "")),
        max_input_tokens=int(raw["max_input_tokens"])
        if raw.get("max_input_tokens") is not None
        else None,
        max_output_tokens=int(raw["max_output_tokens"])
        if raw.get("max_output_tokens") is not None
        else None,
        image_inputs=bool(raw.get("image_inputs", False)),
        pdf_inputs=bool(raw.get("pdf_inputs", False)),
        audio_inputs=bool(raw.get("audio_inputs", False)),
        video_inputs=bool(raw.get("video_inputs", False)),
        reasoning_output=bool(raw.get("reasoning_output", False)),
        reasoning_effort_levels=tuple(str(v) for v in efforts),
        cost_input_per_1m=float(raw["cost_input_per_1m"])
        if raw.get("cost_input_per_1m") is not None
        else None,
        cost_output_per_1m=float(raw["cost_output_per_1m"])
        if raw.get("cost_output_per_1m") is not None
        else None,
        cost_cache_read_per_1m=float(raw["cost_cache_read_per_1m"])
        if raw.get("cost_cache_read_per_1m") is not None
        else None,
        cost_cache_write_per_1m=float(raw["cost_cache_write_per_1m"])
        if raw.get("cost_cache_write_per_1m") is not None
        else None,
        tool_calling=bool(raw.get("tool_calling", True)),
        capabilities=caps,
    )


def _to_per_1m(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value) * 1_000_000, 6)
    except (TypeError, ValueError):
        return None


def _clean_litellm_model_id(raw_key: str, catalog_key: str) -> str:
    mid = raw_key.strip()
    if catalog_key == "openrouter":
        if mid.startswith("openrouter/"):
            mid = mid[len("openrouter/") :]
        return mid
    for pref in _STRIP_PREFIXES:
        if mid.startswith(pref):
            mid = mid[len(pref) :]
            break
    return mid


def _normalize_litellm_entry(
    raw_key: str, entry: dict[str, Any], catalog_key: str
) -> ModelSpec | None:
    mid = _clean_litellm_model_id(raw_key, catalog_key)
    if not mid or mid.startswith(("ft:", "batch/")):
        return None
    if "/" in mid and catalog_key not in _SLASH_ALLOWED_PROVIDERS:
        return None
    caps = infer_model_capabilities(str(entry.get("mode") or ""), mid)
    if not caps:
        return None
    reasoning = bool(entry.get("supports_reasoning"))
    efforts = ("low", "medium", "high") if reasoning else ()
    max_in = entry.get("max_input_tokens") or entry.get("max_tokens")
    max_out = entry.get("max_output_tokens")
    return ModelSpec(
        id=mid,
        name=mid,
        max_input_tokens=int(max_in) if isinstance(max_in, (int, float)) and max_in > 0 else None,
        max_output_tokens=int(max_out)
        if isinstance(max_out, (int, float)) and max_out > 0
        else None,
        image_inputs=bool(entry.get("supports_vision")),
        pdf_inputs=bool(entry.get("supports_pdf_input")),
        audio_inputs=bool(entry.get("supports_audio_input")),
        video_inputs=bool(entry.get("supports_video_input")),
        reasoning_output=reasoning,
        reasoning_effort_levels=efforts,
        cost_input_per_1m=_to_per_1m(entry.get("input_cost_per_token")),
        cost_output_per_1m=_to_per_1m(entry.get("output_cost_per_token")),
        cost_cache_read_per_1m=_to_per_1m(entry.get("cache_read_input_token_cost")),
        cost_cache_write_per_1m=_to_per_1m(entry.get("cache_creation_input_token_cost")),
        tool_calling=bool(entry.get("supports_function_calling", "chat" in caps)),
        capabilities=caps,
    )


def parse_litellm_catalog(
    raw: dict[str, Any],
    fallback_providers: dict[str, list[ModelSpec]] | None = None,
) -> tuple[dict[str, list[ModelSpec]], dict[tuple[str, str], ModelSpec]]:
    """Convert LiteLLM's ``model_prices_and_context_window.json`` into provider specs."""
    by_lp: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for key, entry in raw.items():
        if key == "sample_spec" or not isinstance(entry, dict):
            continue
        lp = str(entry.get("litellm_provider") or "").strip().lower()
        if lp:
            by_lp.setdefault(lp, []).append((key, entry))

    providers: dict[str, list[ModelSpec]] = {}
    by_key: dict[tuple[str, str], ModelSpec] = {}
    fallback = fallback_providers or {}

    catalog_keys = tuple(p.catalog_key for p in PROVIDER_PRESETS if p.catalog_key is not None)
    for catalog_key in catalog_keys:
        dedup: dict[str, ModelSpec] = {}
        for lp in _LITELLM_PROVIDER_MAP.get(catalog_key, ()):
            for raw_key, entry in by_lp.get(lp, ()):
                spec = _normalize_litellm_entry(raw_key, entry, catalog_key)
                if spec is None:
                    continue
                dedup.setdefault(spec.id.lower(), spec)

        # Merge curated voice/realtime/STT/TTS models so core endpoints are always available.
        for sup in _CURATED_VOICE_SUPPLEMENTS.get(catalog_key, ()):
            dedup.setdefault(sup.id.lower(), sup)

        # Preserve fallback models for providers sparse or absent in LiteLLM (e.g. openrouter,
        # siliconflow, huggingface).
        if len(dedup) < 15 and catalog_key in fallback:
            for spec in fallback[catalog_key]:
                dedup.setdefault(spec.id.lower(), spec)

        if not dedup:
            continue

        all_items = sorted(dedup.values(), key=lambda s: s.id)
        voice_items = [
            s
            for s in all_items
            if any(c in ("voice_realtime", "stt", "tts") for c in s.capabilities)
        ]
        chat_items = [s for s in all_items if s not in voice_items]
        if len(chat_items) > 100:
            chat_items = chat_items[:100]
        final_items = sorted(voice_items + chat_items, key=lambda s: s.id)
        providers[catalog_key] = final_items
        for spec in final_items:
            by_key[(catalog_key, spec.id.lower())] = spec

    return providers, by_key


class ModelCatalogService:
    """In-memory LiteLLM-backed model catalog with local static snapshot + 24h refresh."""

    def __init__(self, snapshot_path: Path = _SNAPSHOT_PATH) -> None:
        self._snapshot_path = snapshot_path
        self._providers: dict[str, list[ModelSpec]] = {}
        self._by_key: dict[tuple[str, str], ModelSpec] = {}
        self._generated_at: str = ""
        self._refresh_task: asyncio.Task[None] | None = None
        self._load_snapshot()

    def _load_snapshot(self) -> None:
        path = self._snapshot_path
        if not path.is_file() and _LEGACY_SNAPSHOT_PATH.is_file():
            path = _LEGACY_SNAPSHOT_PATH
        if not path.is_file():
            logger.warning("model catalog snapshot missing at %s", self._snapshot_path)
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        self._generated_at = str(data.get("generated_at", ""))
        providers: dict[str, list[ModelSpec]] = {}
        by_key: dict[tuple[str, str], ModelSpec] = {}
        for prov, entries in (data.get("providers") or {}).items():
            dedup: dict[str, ModelSpec] = {}
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id"):
                    spec = _spec_from_raw(entry)
                    dedup[spec.id.lower()] = spec
            for sup in _CURATED_VOICE_SUPPLEMENTS.get(prov, ()):
                dedup.setdefault(sup.id.lower(), sup)
            specs = sorted(dedup.values(), key=lambda s: s.id)
            providers[prov] = specs
            for spec in specs:
                by_key[(prov, spec.id.lower())] = spec
        self._providers = providers
        self._by_key = by_key

    def _catalog_key(self, provider: str) -> str:
        cleaned = provider.strip().lower()
        return _PROVIDER_CATALOG_ALIASES.get(cleaned, cleaned)

    def list_providers(self) -> list[dict[str, Any]]:
        return [
            {
                "id": p.id,
                "label": p.label,
                "default_base_url": p.default_base_url,
                "requires_api_key": p.requires_api_key,
                "protocol": p.protocol,
                "models": [s.to_dict() for s in self.list_models(p.id)],
            }
            for p in PROVIDER_PRESETS
        ]

    def list_models(self, provider: str, *, capability: str | None = None) -> list[ModelSpec]:
        key = self._catalog_key(provider)
        models = list(self._providers.get(key, ()))
        if capability:
            cap = capability.strip().lower()
            models = [m for m in models if cap in m.capabilities]
        return models

    def lookup_model(self, provider: str, model_name: str) -> ModelSpec | None:
        key = self._catalog_key(provider)
        needle = model_name.strip().lower()
        direct = self._by_key.get((key, needle))
        if direct is not None:
            return direct
        # Fallback: match bare model id against OpenRouter/canonical entries.
        for (_prov, mid), spec in self._by_key.items():
            if mid == needle or mid.endswith(f"/{needle}"):
                return spec
        return None

    def to_model_profile(self, provider: str, model_name: str) -> dict[str, Any]:
        """Return a LangChain ``ModelProfile``-compatible dict for this model."""
        spec = self.lookup_model(provider, model_name)
        if spec is None:
            return {}
        profile: dict[str, Any] = {
            "name": spec.name,
            "image_inputs": spec.image_inputs,
            "pdf_inputs": spec.pdf_inputs,
            "audio_inputs": spec.audio_inputs,
            "video_inputs": spec.video_inputs,
            "reasoning_output": spec.reasoning_output,
            "tool_calling": spec.tool_calling,
        }
        if spec.max_input_tokens is not None:
            profile["max_input_tokens"] = spec.max_input_tokens
        if spec.max_output_tokens is not None:
            profile["max_output_tokens"] = spec.max_output_tokens
        if spec.reasoning_effort_levels:
            profile["reasoning_effort_levels"] = list(spec.reasoning_effort_levels)
        return profile

    def estimate_cost_usd(
        self,
        provider: str,
        model_name: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
    ) -> Decimal:
        """Estimate USD cost using LiteLLM per-1M-token pricing."""
        spec = self.lookup_model(provider, model_name)
        if spec is None:
            return Decimal("0")
        uncached_input = max(0, input_tokens - cached_input_tokens)
        total = Decimal("0")
        if spec.cost_input_per_1m is not None:
            total += Decimal(str(spec.cost_input_per_1m)) * Decimal(uncached_input) / _ONE_MILLION
        if cached_input_tokens > 0:
            cache_rate = (
                spec.cost_cache_read_per_1m
                if spec.cost_cache_read_per_1m is not None
                else spec.cost_input_per_1m
            )
            if cache_rate is not None:
                total += Decimal(str(cache_rate)) * Decimal(cached_input_tokens) / _ONE_MILLION
        if spec.cost_output_per_1m is not None:
            total += Decimal(str(spec.cost_output_per_1m)) * Decimal(output_tokens) / _ONE_MILLION
        return total.quantize(Decimal("0.000001"))

    async def refresh_once(self) -> int:
        """Fetch live LiteLLM ``model_prices_and_context_window.json`` and swap in entries."""
        async with httpx.AsyncClient(
            timeout=25.0, headers={"User-Agent": "OpenOctopus/2.0"}
        ) as client:
            resp = await client.get(_LITELLM_CATALOG_URL)
            resp.raise_for_status()
            raw = resp.json()
        if not isinstance(raw, dict):
            return 0
        providers, by_key = parse_litellm_catalog(raw, fallback_providers=self._providers)
        total = sum(len(items) for items in providers.values())
        if total > 0:
            self._providers = providers
            self._by_key = by_key
        return total

    def start_background_refresh(self, settings: Settings) -> None:
        if (
            not settings.model_catalog_refresh_enabled
            or settings.environment.lower() == "test"
            or self._refresh_task is not None
        ):
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(_REFRESH_INTERVAL_SECONDS)
                try:
                    count = await self.refresh_once()
                    logger.info("LiteLLM catalog refreshed: %d models", count)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — keep bundled snapshot
                    logger.debug("LiteLLM background refresh skipped: %s", exc)

        self._refresh_task = asyncio.create_task(_loop())

    async def stop_background_refresh(self) -> None:
        import contextlib

        if self._refresh_task is None:
            return
        self._refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._refresh_task
        self._refresh_task = None


_catalog_singleton: ModelCatalogService | None = None


def get_model_catalog() -> ModelCatalogService:
    global _catalog_singleton
    if _catalog_singleton is None:
        _catalog_singleton = ModelCatalogService()
    return _catalog_singleton
