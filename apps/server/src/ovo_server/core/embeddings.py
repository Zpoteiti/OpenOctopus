"""Embedding providers for pgvector memory retrieval.

Two providers behind one contract:

- ``openai`` — real embeddings via ``init_embeddings`` when an API key is
  available (production semantic quality).
- ``hash``   — deterministic local bag-of-words projection (1536 dims,
  L2-normalised). Zero network: tests, CI and air-gapped deployments. Exact
  and near-duplicate texts map to near-identical vectors, so vector recall is
  demonstrably correct without any external service.

``auto`` selects openai when a key exists, hash otherwise.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from ovo_server.core.config import Settings

EMBEDDING_DIMENSIONS = 1536

# ASCII alphanumeric words + individual CJK characters (Han/Hiragana/Katakana/Hangul)
# so non-Latin text produces meaningful non-zero hash embeddings instead of zero vectors.
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


class Embedder(Protocol):
    """Text -> fixed-dimension embedding vector."""

    provider: str

    def embed(self, text: str) -> list[float]: ...


class HashEmbedder:
    """Deterministic hashed bag-of-words embedding (no network)."""

    provider = "hash"

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSIONS
        tokens = _TOKEN_RE.findall(text.lower())
        if not tokens:
            return vector
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSIONS
            # Sign bit spreads collisions; magnitude decays with token length
            # so very long tokens carry slightly less weight.
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign * (1.0 / (1.0 + len(token) * 0.01))
        norm = math.sqrt(sum(value * value for value in vector))
        if norm > 0:
            vector = [value / norm for value in vector]
        return vector


class OpenAIEmbedder:
    """Real embeddings via LangChain's ``init_embeddings``."""

    provider = "openai"

    def __init__(self, settings: Settings) -> None:
        from langchain.embeddings import init_embeddings

        kwargs: dict[str, str] = {}
        if settings.openai_api_key:
            kwargs["api_key"] = settings.openai_api_key
        if settings.openai_base_url:
            kwargs["base_url"] = settings.openai_base_url
        self._embeddings = init_embeddings(f"openai:{settings.embedding_model}", **kwargs)

    def embed(self, text: str) -> list[float]:
        result = self._embeddings.embed_query(text)
        if len(result) != EMBEDDING_DIMENSIONS:
            # Pad/truncate defensively so pgvector Vector(1536) never breaks.
            result = (result + [0.0] * EMBEDDING_DIMENSIONS)[:EMBEDDING_DIMENSIONS]
        return result


_embedder: Embedder | None = None


def get_embedder(settings: Settings) -> Embedder:
    """Process-level embedder selection (``auto`` resolves once)."""
    global _embedder
    if _embedder is None:
        _embedder = _build_embedder(settings)
    return _embedder


def reset_embedder() -> None:
    """Test seam: drop the cached embedder."""
    global _embedder
    _embedder = None


def _build_embedder(settings: Settings) -> Embedder:
    provider = settings.embedding_provider
    if provider == "hash":
        return HashEmbedder()
    if provider == "openai":
        return OpenAIEmbedder(settings)
    if provider == "auto":
        if settings.openai_api_key:
            return OpenAIEmbedder(settings)
        return HashEmbedder()
    raise ValueError(f"unknown embedding_provider: {provider}")
