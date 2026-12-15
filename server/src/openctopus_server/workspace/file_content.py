"""Document and HTML content parsing via isolated HTTP converter sidecar."""

from __future__ import annotations

import asyncio
import base64
import codecs
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

import httpx

from openctopus_server.admission import AdmissionTimeoutError, KeyedAdmission
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ToolError

MAX_READ_CHARS = 128_000
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)


class DocumentParser:
    """Async client for the isolated document/HTML conversion sidecar.

    In production, talks over internal HTTP to ``OPENOCTOPUS_CONVERTER_URL``
    (e.g. ``http://converter:8090``), keeping heavy parsing dependencies out of
    the main server process. In local dev/test without a sidecar URL, falls back
    lazily to an in-process ASGI transport against ``openoctopus_converter.app``
    when the optional dev package is installed.
    """

    def __init__(
        self,
        *,
        admission: KeyedAdmission,
        timeout_seconds: float,
        converter_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("Document parser timeout must be positive")
        self._admission = admission
        self._timeout_seconds = timeout_seconds
        self._converter_url = converter_url.strip().rstrip("/") if converter_url else None
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._client.is_closed:
            return self._client
        timeout = httpx.Timeout(self._timeout_seconds, connect=5.0)
        if self._transport is not None:
            self._client = httpx.AsyncClient(
                base_url=self._converter_url or "http://converter.internal",
                transport=self._transport,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            return self._client
        if self._converter_url:
            self._client = httpx.AsyncClient(
                base_url=self._converter_url,
                timeout=timeout,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=30.0,
                ),
                follow_redirects=False,
                trust_env=False,
            )
            return self._client
        try:
            converter_module = import_module("openoctopus_converter.app")
        except ImportError as exc:
            raise _conversion_failed(
                "Content converter sidecar is not configured (set OPENOCTOPUS_CONVERTER_URL)"
            ) from exc
        asgi_app = getattr(converter_module, "app")
        self._client = httpx.AsyncClient(
            base_url="http://converter.local",
            transport=httpx.ASGITransport(app=asgi_app),
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        return self._client

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    @asynccontextmanager
    async def admit(self, user_id: UUID) -> AsyncIterator[_AdmittedConversion]:
        try:
            async with self._admission.slot(user_id):
                yield _AdmittedConversion(self)
        except AdmissionTimeoutError as exc:
            raise ToolError(
                ErrorCode.TOOL_CONTENT_CONVERSION_BUSY,
                "Content conversion is busy; try again",
            ) from exc

    async def parse(
        self,
        path: str,
        data: bytes,
        *,
        user_id: UUID,
        pages: str | None = None,
    ) -> str:
        async with self.admit(user_id) as conversion:
            return await conversion.parse(path, data, pages=pages)

    async def parse_html(
        self,
        data: bytes,
        *,
        user_id: UUID,
        charset: str,
        base_url: str,
        mode: str,
        max_chars: int,
    ) -> str:
        async with self.admit(user_id) as conversion:
            return await conversion.parse_html(
                data,
                charset=charset,
                base_url=base_url,
                mode=mode,
                max_chars=max_chars,
            )

    async def probe(self) -> None:
        client = self._get_client()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                response = await client.get("/health")
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ToolError(
                ErrorCode.TOOL_EXEC_TIMEOUT,
                "Content conversion probe timed out",
            ) from exc
        except httpx.RequestError as exc:
            raise _conversion_failed(f"Content converter sidecar is unreachable: {exc}") from exc
        if response.status_code != 200:
            raise _conversion_failed(
                f"Content converter sidecar health check returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise _conversion_failed("Content converter sidecar returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise _conversion_failed("Content converter sidecar reported unhealthy status")

    async def _post_conversion(
        self,
        endpoint: str,
        *,
        params: dict[str, str | int],
        data: bytes,
    ) -> str:
        client = self._get_client()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                response = await client.post(
                    endpoint,
                    params=params,
                    content=data,
                    headers={"Content-Type": "application/octet-stream"},
                )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ToolError(
                ErrorCode.TOOL_EXEC_TIMEOUT,
                "Content conversion timed out",
            ) from exc
        except httpx.RequestError as exc:
            raise _conversion_failed("Content conversion sidecar request failed") from exc
        if response.status_code != 200:
            raise _conversion_failed("Content conversion sidecar returned an unexpected status")
        try:
            payload: object = response.json()
        except ValueError as exc:
            raise _conversion_failed("Content conversion sidecar returned invalid JSON") from exc
        return _parse_sidecar_response(payload)


class _AdmittedConversion:
    def __init__(self, parser: DocumentParser) -> None:
        self._parser = parser

    async def parse(self, path: str, data: bytes, *, pages: str | None = None) -> str:
        params: dict[str, str | int] = {"path": path}
        if pages is not None:
            params["pages"] = pages
        return await self._parser._post_conversion(
            "/convert/document",
            params=params,
            data=data,
        )

    async def parse_html(
        self,
        data: bytes,
        *,
        charset: str,
        base_url: str,
        mode: str,
        max_chars: int,
    ) -> str:
        return await self._parser._post_conversion(
            "/convert/html",
            params={
                "charset": charset,
                "base_url": base_url,
                "mode": mode,
                "max_chars": max_chars,
            },
            data=data,
        )


def _parse_sidecar_response(payload: object) -> str:
    if not isinstance(payload, dict):
        raise _conversion_failed("Content conversion sidecar returned invalid content")
    ok = payload.get("ok")
    if ok is True:
        text = payload.get("text")
        if not isinstance(text, str):
            raise _conversion_failed("Content conversion sidecar returned invalid text")
        return text
    if ok is False:
        code = payload.get("code")
        message = payload.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            raise _conversion_failed("Content conversion sidecar returned an invalid error")
        try:
            error_code = ErrorCode(code)
        except ValueError as exc:
            raise _conversion_failed(
                "Content conversion sidecar returned an unknown error"
            ) from exc
        raise ToolError(error_code, message)
    raise _conversion_failed("Content conversion sidecar returned invalid content")


def render_file_content(
    path: str,
    data: bytes,
    *,
    offset: int = 1,
    limit: int = 2000,
    pages: str | None = None,
) -> str | list[dict[str, Any]]:
    del pages
    if offset < 1 or limit < 1:
        raise _invalid("File offset and limit must be positive")
    media_type = image_media_type(data)
    if media_type is not None:
        return [
            {"type": "text", "text": f"Image: {path}"},
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.b64encode(data).decode("ascii"),
                },
            },
        ]

    suffix = PurePosixPath(path).suffix.lower()
    if suffix in {".pdf", ".docx", ".xlsx", ".pptx"}:
        raise _invalid("Workspace documents must be read through the isolated parser")
    if b"\x00" in data:
        raise _invalid("Workspace file is binary and cannot be read as text")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _invalid("Workspace file is not readable UTF-8 text") from exc
    lines = text.splitlines()
    selected = lines[offset - 1 : offset - 1 + limit]
    rendered = "\n".join(
        f"{line_number}|{line}" for line_number, line in enumerate(selected, start=offset)
    )
    if selected and offset - 1 + len(selected) < len(lines):
        end = offset + len(selected) - 1
        rendered += (
            f"\n\n(Showing lines {offset}-{end} of {len(lines)}. Use offset={end + 1} to continue.)"
        )
    return _cap(rendered)


async def render_streamed_text(
    read: Callable[[], Awaitable[bytes]],
    *,
    offset: int,
    limit: int,
) -> str:
    if offset < 1 or limit < 1:
        raise _invalid("File offset and limit must be positive")
    decoder = codecs.getincrementaldecoder("utf-8")()
    line_number = 0
    current = ""
    current_truncated = False
    selected: list[str] = []
    selected_chars = 0
    content_truncated = False

    def consume(value: str) -> None:
        nonlocal current, current_truncated
        wanted = offset <= line_number + 1 < offset + limit
        if not wanted or current_truncated:
            return
        remaining = MAX_READ_CHARS - selected_chars - len(current)
        current += value[:remaining]
        if len(value) > remaining:
            current_truncated = True

    def finish_line() -> None:
        nonlocal line_number, current, current_truncated, selected_chars, content_truncated
        line_number += 1
        if offset <= line_number < offset + limit:
            rendered_line = f"{line_number}|{current.rstrip(chr(13))}"
            separator_size = 1 if selected else 0
            remaining = MAX_READ_CHARS - selected_chars - separator_size
            if remaining > 0:
                selected.append(rendered_line[:remaining])
                selected_chars += separator_size + min(len(rendered_line), remaining)
            content_truncated = (
                content_truncated or current_truncated or len(rendered_line) > remaining
            )
        current = ""
        current_truncated = False

    try:
        while chunk := await read():
            text = decoder.decode(chunk)
            if "\x00" in text:
                raise _invalid("Workspace file is binary and cannot be read as text")
            parts = text.split("\n")
            for part in parts[:-1]:
                consume(part)
                finish_line()
            consume(parts[-1])
        tail = decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise _invalid("Workspace file is not readable UTF-8 text") from exc
    if "\x00" in tail:
        raise _invalid("Workspace file is binary and cannot be read as text")
    consume(tail)
    if current or current_truncated:
        finish_line()

    rendered = "\n".join(selected)
    if selected and offset - 1 + len(selected) < line_number:
        end = offset + len(selected) - 1
        rendered += (
            f"\n\n(Showing lines {offset}-{end} of {line_number}. "
            f"Use offset={end + 1} to continue.)"
        )
    if content_truncated:
        rendered += "\n[truncated]"
    return _cap(rendered)


def image_media_type(data: bytes) -> str | None:
    for signature, media_type in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            if media_type == "image/webp" and data[8:12] != b"WEBP":
                continue
            return media_type
    return None


def _cap(value: str) -> str:
    marker = "\n[truncated]"
    if len(value) <= MAX_READ_CHARS:
        return value
    return value[: MAX_READ_CHARS - len(marker)] + marker


def _invalid(message: str) -> ToolError:
    return ToolError(ErrorCode.TOOL_INVALID_ARGS, message)


def _conversion_failed(message: str) -> ToolError:
    return ToolError(ErrorCode.TOOL_CONTENT_CONVERSION_FAILED, message)
