from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

_BINARY_IMAGE_TOKENS = 2_000
_MAX_ENCODE_CHARS = 64 * 1024
_MAX_JSON_SOURCE_CHARS = _MAX_ENCODE_CHARS // 6


class Encoding(Protocol):
    def encode(
        self,
        text: str,
        *,
        disallowed_special: tuple[()],
    ) -> list[int]: ...


class _HeuristicEncoding:
    """Fast, zero-dependency, O(N) CJK-aware token count heuristic.

    Replaces the 3.6 MiB bundled tiktoken BPE vocabulary while preserving the
    TokenEstimator protocol for deterministic request-size budgeting.
    """

    def count(self, text: str) -> int:
        if not text:
            return 0
        utf8_len = len(text.encode("utf-8"))
        # ASCII prose averages ~4 bytes/token; CJK (3 UTF-8 bytes/char) averages ~1.5 chars/token (~2 bytes/token).
        # utf8_len / 3 gives a tight, conservative upper-ish estimate across mixed English/CJK/JSON payloads.
        return max(1, math.ceil(utf8_len / 3))

    def encode(
        self,
        text: str,
        *,
        disallowed_special: tuple[()] = (),
    ) -> list[int]:
        del disallowed_special
        return [0] * self.count(text)


class TokenEstimator:
    """Provider-independent request-size estimator."""

    def __init__(self, encoding: Encoding | None = None) -> None:
        self._encoding = encoding

    def count_text(self, text: str) -> int:
        if self._encoding is None:
            return _DEFAULT_ENCODING.count(text)
        counter = _BoundedTokenCounter(self._encoding)
        counter.write(text)
        return counter.finish()

    def estimate_request(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> int:
        counter = _BoundedTokenCounter(self._encoding)
        counter.write('{"messages":')
        image_count = _write_json(messages, counter, redact_images=True)
        counter.write(',"system":')
        _write_json(system, counter, redact_images=False)
        counter.write(',"tools":')
        _write_json(tools, counter, redact_images=False)
        counter.write("}")
        return counter.finish() + image_count * _BINARY_IMAGE_TOKENS


class _BoundedTokenCounter:
    def __init__(self, encoding: Encoding | None) -> None:
        self._encoding = encoding
        self._parts: list[str] = []
        self._length = 0
        self._tokens = 0

    def write(self, text: str) -> None:
        if self._encoding is None:
            self._tokens += _DEFAULT_ENCODING.count(text)
            return
        offset = 0
        while offset < len(text):
            remaining = _MAX_ENCODE_CHARS - self._length
            end = min(offset + remaining, len(text))
            self._parts.append(text[offset:end])
            self._length += end - offset
            offset = end
            if self._length == _MAX_ENCODE_CHARS:
                self._flush()

    def finish(self) -> int:
        self._flush()
        return self._tokens

    def _flush(self) -> None:
        if not self._parts or self._encoding is None:
            return
        text = "".join(self._parts)
        self._tokens += len(self._encoding.encode(text, disallowed_special=()))
        self._parts.clear()
        self._length = 0


_DEFAULT_ENCODING = _HeuristicEncoding()
_estimator: TokenEstimator = TokenEstimator()


def initialize_token_estimator(*, asset_path: Path | None = None) -> TokenEstimator:
    """Return the pure-Python heuristic estimator (no native vocab asset required)."""
    del asset_path
    return _estimator


def get_token_estimator() -> TokenEstimator:
    return _estimator


def count_text_tokens(text: str) -> int:
    return _estimator.count_text(text)


def estimate_request_tokens(
    *,
    system: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]],
) -> int:
    return _estimator.estimate_request(
        system=system,
        messages=messages,
        tools=tools,
    )


def _write_json(
    value: Any,
    counter: _BoundedTokenCounter,
    *,
    redact_images: bool,
    omit_data_key: bool = False,
) -> int:
    if isinstance(value, Mapping):
        image = redact_images and value.get("type") == "image"
        image_count = 1 if image else 0
        counter.write("{")
        first = True
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            if (image or omit_data_key) and key == "data":
                continue
            if not first:
                counter.write(",")
            first = False
            _write_json_string(str(key), counter)
            counter.write(":")
            image_count += _write_json(
                item,
                counter,
                redact_images=redact_images,
                omit_data_key=image and key == "source" and isinstance(item, Mapping),
            )
        counter.write("}")
        return image_count
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        counter.write("[")
        image_count = 0
        for index, item in enumerate(value):
            if index:
                counter.write(",")
            image_count += _write_json(item, counter, redact_images=redact_images)
        counter.write("]")
        return image_count
    if isinstance(value, str):
        _write_json_string(value, counter)
    else:
        counter.write(
            json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    return 0


def _write_json_string(value: str, counter: _BoundedTokenCounter) -> None:
    counter.write('"')
    for offset in range(0, len(value), _MAX_JSON_SOURCE_CHARS):
        serialized = json.dumps(
            value[offset : offset + _MAX_JSON_SOURCE_CHARS],
            ensure_ascii=False,
        )
        counter.write(serialized[1:-1])
    counter.write('"')
