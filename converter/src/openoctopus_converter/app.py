"""FastAPI HTTP sidecar exposing isolated PDF/OOXML/HTML conversion."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

from fastapi import FastAPI, Query, Request

from openoctopus_converter.engine import (
    ConversionError,
    configure_native_thread_limits,
    convert_document,
    convert_html,
    is_resource_error,
)
from openoctopus_converter.markitdown_adapter import probe_dependencies

MAX_INPUT_BYTES = 16 * 1024 * 1024
_WORKER_THREADS = 2

configure_native_thread_limits()
_executor = ThreadPoolExecutor(max_workers=_WORKER_THREADS, thread_name_prefix="oo-conv-")
_probed = False


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    global _probed
    if not _probed:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(_executor, probe_dependencies)
        _probed = True
    try:
        yield
    finally:
        _executor.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title="OpenOctopus Converter Sidecar", lifespan=_lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    global _probed
    if not _probed:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(_executor, probe_dependencies)
        _probed = True
    return {"status": "ok"}


@app.post("/convert/document")
async def convert_document_endpoint(
    request: Request,
    path: str = Query(..., min_length=1, max_length=4096),
    pages: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    data = await _read_bounded_body(request)
    if data is None:
        return {
            "ok": False,
            "code": "tool_content_conversion_resource_exceeded",
            "message": "Content conversion input exceeded size limit",
        }
    return await _run_conversion(partial(convert_document, path, data, pages=pages))


@app.post("/convert/html")
async def convert_html_endpoint(
    request: Request,
    charset: str = Query(default="utf-8", max_length=64),
    base_url: str = Query(default="", max_length=4096),
    mode: str = Query(default="markdown", max_length=32),
    max_chars: int = Query(default=50_000),
) -> dict[str, Any]:
    data = await _read_bounded_body(request)
    if data is None:
        return {
            "ok": False,
            "code": "tool_content_conversion_resource_exceeded",
            "message": "Content conversion input exceeded size limit",
        }
    return await _run_conversion(
        partial(
            convert_html,
            data,
            charset=charset,
            base_url=base_url,
            mode=mode,
            max_chars=max_chars,
        )
    )


async def _read_bounded_body(request: Request) -> bytes | None:
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > MAX_INPUT_BYTES:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


async def _run_conversion(fn: Any) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    try:
        text = await loop.run_in_executor(_executor, fn)
        return {"ok": True, "text": text}
    except ConversionError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except Exception as exc:
        if is_resource_error(exc):
            return {
                "ok": False,
                "code": "tool_content_conversion_resource_exceeded",
                "message": "Content conversion exceeded the configured memory limit",
            }
        return {
            "ok": False,
            "code": "tool_content_conversion_failed",
            "message": "Content conversion failed",
        }
