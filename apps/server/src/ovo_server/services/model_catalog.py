"""models.dev metadata catalog, provider presets, ModelProfile mapping & cost estimation.

Runtime loads the bundled snapshot (``ovo_server/data/models_dev_snapshot.json``)
synchronously with zero network dependency so tests and offline deployments work
deterministically. In non-test environments, an optional background task refreshes
from ``https://models.dev/api.json`` every 24 hours.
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

_SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "data" / "models_dev_snapshot.json"
_MODELS_DEV_URL = "https://models.dev/api.json"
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
        }


def _spec_from_raw(raw: dict[str, Any]) -> ModelSpec:
    efforts = raw.get("reasoning_effort_levels") or []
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
    )


def _normalize_models_dev_entry(m: dict[str, Any]) -> ModelSpec:
    mods_in = set((m.get("modalities") or {}).get("input") or ["text"])
    lim = m.get("limit") or {}
    cost = m.get("cost") or {}
    reasoning = bool(m.get("reasoning"))
    efforts: list[str] = []
    for opt in m.get("reasoning_options") or []:
        if (
            isinstance(opt, dict)
            and opt.get("type") == "effort"
            and isinstance(opt.get("values"), list)
        ):
            efforts = [str(v) for v in opt["values"]]
            break
    if reasoning and not efforts:
        efforts = ["low", "medium", "high"]
    return ModelSpec(
        id=str(m.get("id", "")),
        name=str(m.get("name") or m.get("id", "")),
        max_input_tokens=int(lim.get("input") or lim.get("context") or 0)
        if (lim.get("input") or lim.get("context")) is not None
        else None,
        max_output_tokens=int(lim["output"]) if lim.get("output") is not None else None,
        image_inputs="image" in mods_in,
        pdf_inputs="pdf" in mods_in,
        audio_inputs="audio" in mods_in,
        video_inputs="video" in mods_in,
        reasoning_output=reasoning,
        reasoning_effort_levels=tuple(efforts),
        cost_input_per_1m=float(cost["input"]) if cost.get("input") is not None else None,
        cost_output_per_1m=float(cost["output"]) if cost.get("output") is not None else None,
        cost_cache_read_per_1m=float(cost["cache_read"])
        if cost.get("cache_read") is not None
        else None,
        cost_cache_write_per_1m=float(cost["cache_write"])
        if cost.get("cache_write") is not None
        else None,
        tool_calling=bool(m.get("tool_call", True)),
    )


class ModelCatalogService:
    """In-memory models.dev catalog backed by a local static snapshot."""

    def __init__(self, snapshot_path: Path = _SNAPSHOT_PATH) -> None:
        self._snapshot_path = snapshot_path
        self._providers: dict[str, list[ModelSpec]] = {}
        self._by_key: dict[tuple[str, str], ModelSpec] = {}
        self._generated_at: str = ""
        self._refresh_task: asyncio.Task[None] | None = None
        self._load_snapshot()

    def _load_snapshot(self) -> None:
        if not self._snapshot_path.is_file():
            logger.warning("models.dev snapshot missing at %s", self._snapshot_path)
            return
        data = json.loads(self._snapshot_path.read_text(encoding="utf-8"))
        self._generated_at = str(data.get("generated_at", ""))
        providers: dict[str, list[ModelSpec]] = {}
        by_key: dict[tuple[str, str], ModelSpec] = {}
        for prov, entries in (data.get("providers") or {}).items():
            specs = [_spec_from_raw(e) for e in entries if isinstance(e, dict) and e.get("id")]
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
                "models": [s.to_dict() for s in self.list_models(p.id)],
            }
            for p in PROVIDER_PRESETS
        ]

    def list_models(self, provider: str) -> list[ModelSpec]:
        key = self._catalog_key(provider)
        return list(self._providers.get(key, ()))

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
        """Estimate USD cost using models.dev per-1M-token pricing."""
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
        """Fetch live ``models.dev/api.json`` and swap in updated catalog entries."""
        async with httpx.AsyncClient(
            timeout=20.0, headers={"User-Agent": "OpenOctopus/2.0"}
        ) as client:
            resp = await client.get(_MODELS_DEV_URL)
            resp.raise_for_status()
            raw = resp.json()
        if not isinstance(raw, dict):
            return 0
        providers: dict[str, list[ModelSpec]] = {}
        by_key: dict[tuple[str, str], ModelSpec] = {}
        total = 0
        catalog_keys = tuple(
            p.catalog_key for p in PROVIDER_PRESETS if p.catalog_key is not None
        )
        for prov in catalog_keys:
            models_map = (raw.get(prov) or {}).get("models") or {}
            items = [
                _normalize_models_dev_entry(m)
                for m in models_map.values()
                if isinstance(m, dict) and m.get("id")
            ]
            if not items:
                continue
            items.sort(key=lambda s: s.id)
            if prov == "openrouter":
                items = items[:120]
            providers[prov] = items
            for spec in items:
                by_key[(prov, spec.id.lower())] = spec
                total += 1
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
                    logger.info("models.dev catalog refreshed: %d models", count)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — keep bundled snapshot
                    logger.debug("models.dev background refresh skipped: %s", exc)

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
