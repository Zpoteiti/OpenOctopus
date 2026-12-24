"""Unit tests for the LiteLLM-backed ModelCatalogService and capability classification."""

from __future__ import annotations

from decimal import Decimal

from ovo_server.services.model_catalog import (
    ModelCatalogService,
    infer_model_capabilities,
    parse_litellm_catalog,
)


def test_infer_model_capabilities_maps_litellm_modes() -> None:
    assert infer_model_capabilities("audio_transcription", "whisper-1") == ("stt",)
    assert infer_model_capabilities("audio_speech", "tts-1") == ("tts",)
    assert infer_model_capabilities("realtime", "gpt-realtime") == ("voice_realtime",)
    assert infer_model_capabilities("chat", "gpt-4o-mini") == ("chat", "fast_decision")
    assert infer_model_capabilities("chat", "claude-sonnet-4-5") == ("chat",)
    assert infer_model_capabilities("embedding", "text-embedding-3-small") == ()
    assert infer_model_capabilities("image_generation", "dall-e-3") == ()


def test_parse_litellm_catalog_normalizes_and_merges_voice_supplements() -> None:
    sample = {
        "sample_spec": {"mode": "chat"},
        "gpt-4o-mini": {
            "litellm_provider": "openai",
            "mode": "chat",
            "max_input_tokens": 128000,
            "max_output_tokens": 16384,
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.0000006,
            "supports_vision": True,
            "supports_function_calling": True,
        },
        "text-embedding-3-small": {
            "litellm_provider": "openai",
            "mode": "embedding",
        },
        "gemini/gemini-2.5-flash": {
            "litellm_provider": "gemini",
            "mode": "chat",
            "max_input_tokens": 1000000,
            "supports_reasoning": True,
        },
        "groq/whisper-large-v3": {
            "litellm_provider": "groq",
            "mode": "audio_transcription",
        },
    }
    providers, by_key = parse_litellm_catalog(sample)

    assert ("openai", "gpt-4o-mini") in by_key
    spec = by_key[("openai", "gpt-4o-mini")]
    assert spec.capabilities == ("chat", "fast_decision")
    assert spec.cost_input_per_1m == 0.15
    assert spec.cost_output_per_1m == 0.6

    # Embedding models are excluded from chat/voice pickers.
    assert ("openai", "text-embedding-3-small") not in by_key

    # Curated voice/realtime/STT/TTS supplements are always present.
    assert ("openai", "gpt-realtime") in by_key
    assert by_key[("openai", "gpt-realtime")].capabilities == ("voice_realtime",)
    assert ("openai", "whisper-1") in by_key
    assert ("openai", "tts-1") in by_key

    # Gemini prefix stripped cleanly.
    assert ("google", "gemini-2.5-flash") in by_key
    assert by_key[("google", "gemini-2.5-flash")].reasoning_output is True

    # Groq STT present.
    assert ("groq", "whisper-large-v3") in by_key
    assert providers["groq"]


def test_bundled_litellm_snapshot_loads_with_capabilities_and_pricing() -> None:
    catalog = ModelCatalogService()
    openai_chat = catalog.list_models("openai", capability="chat")
    openai_stt = catalog.list_models("openai", capability="stt")
    openai_tts = catalog.list_models("openai", capability="tts")
    openai_rt = catalog.list_models("openai", capability="voice_realtime")

    assert len(openai_chat) > 10
    assert any(m.id == "whisper-1" for m in openai_stt)
    assert any(m.id == "tts-1" for m in openai_tts)
    assert any(m.id == "gpt-realtime" for m in openai_rt)
    # Chat list must not include STT/TTS/realtime-only models.
    assert all(m.id not in {"whisper-1", "tts-1", "gpt-realtime"} for m in openai_chat)

    # Cost estimation still works against bundled LiteLLM prices.
    cost = catalog.estimate_cost_usd(
        "openai", "gpt-4o-mini", input_tokens=1_000_000, output_tokens=500_000
    )
    assert cost > Decimal("0")
