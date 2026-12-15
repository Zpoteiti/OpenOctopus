"""HTTP streaming data-plane endpoints for paired Device file transfers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.requests import ClientDisconnect

from openctopus_server.db.engine import get_engine
from openctopus_server.devices.dependencies import get_device_registry
from openctopus_server.devices.registry import DeviceRegistry
from openctopus_server.devices.transfer_types import (
    TRANSFER_TIMEOUT_CODE,
    TransferDisconnectedError,
    TransferError,
    TransferIntegrityError,
    TransferProtocolError,
    _error_code,
)
from openctopus_server.services import devices
from openctopus_server.workspace.storage import STREAM_CHUNK_SIZE

_LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/device-transfers", tags=["Device Transfers"])


class DeviceTransferCommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bytes_transferred: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    etag: str | None = Field(default=None, min_length=1, max_length=512)
    created: bool | None = None


class DeviceTransferAbortRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: str = Field(min_length=1, max_length=128)
    message: str | None = Field(default=None, max_length=4096)


async def _get_transfer_engine() -> AsyncEngine:
    return get_engine()


async def _authenticate_device(
    authorization: str | None,
    engine: AsyncEngine,
) -> devices.DeviceSnapshot:
    if not isinstance(authorization, str):
        raise HTTPException(status_code=401, detail="Missing device bearer token")
    scheme, separator, token = authorization.partition(" ")
    if scheme != "Bearer" or not separator or not token or token.strip() != token:
        raise HTTPException(status_code=401, detail="Invalid device bearer token")
    async with AsyncSession(engine, expire_on_commit=False) as db:
        device = await devices.find_by_token(db, token)
    if device is None:
        raise HTTPException(status_code=401, detail="Unauthorized device token")
    return device


def _parse_transfer_size(value: str | None) -> int:
    if value is None:
        raise HTTPException(status_code=400, detail="Missing X-Transfer-Size header")
    try:
        parsed = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid X-Transfer-Size header") from exc
    if parsed < 0:
        raise HTTPException(status_code=400, detail="Invalid X-Transfer-Size header")
    return parsed


def _parse_optional_etag(value: str | None) -> str | None:
    if value is None:
        return None
    if not 1 <= len(value) <= 512 or any(
        character in {'"', "\x00"} or not 0x21 <= ord(character) <= 0x7E for character in value
    ):
        raise HTTPException(status_code=400, detail="Invalid X-Transfer-Etag header")
    return value


def _map_claim_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="Transfer ticket not found")
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="Transfer ticket forbidden")
    if isinstance(exc, TransferDisconnectedError):
        return HTTPException(status_code=409, detail="Transfer connection is no longer current")
    if isinstance(exc, (TransferProtocolError, TransferIntegrityError, TransferError)):
        return HTTPException(status_code=409, detail=_error_code(exc))
    return HTTPException(status_code=500, detail="Transfer initialization failed")


async def _next_chunk_or_cancel(
    stream_iter: AsyncIterator[bytes],
    cancelled: asyncio.Event,
    *,
    timeout_seconds: float,
) -> bytes | None:
    if cancelled.is_set():
        raise TransferDisconnectedError("transfer was cancelled")

    async def _read_next() -> bytes:
        return await anext(stream_iter)

    next_task: asyncio.Task[bytes] = asyncio.create_task(_read_next())
    cancel_task: asyncio.Task[bool] = asyncio.create_task(cancelled.wait())
    wait_set: set[asyncio.Future[Any]] = {next_task, cancel_task}
    try:
        async with asyncio.timeout(timeout_seconds):
            done, _ = await asyncio.wait(
                wait_set,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done and next_task not in done:
                raise TransferDisconnectedError("transfer was cancelled")
            return await next_task
    except StopAsyncIteration:
        return None
    finally:
        for task in (next_task, cancel_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(next_task, cancel_task, return_exceptions=True)


@router.put("/{ticket_token}")
async def upload_device_transfer(
    ticket_token: str,
    request: Request,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_transfer_size: Annotated[str | None, Header(alias="X-Transfer-Size")] = None,
    x_transfer_etag: Annotated[str | None, Header(alias="X-Transfer-Etag")] = None,
    x_transfer_mime: Annotated[str | None, Header(alias="X-Transfer-Mime")] = None,
    registry: DeviceRegistry = Depends(get_device_registry),
    engine: AsyncEngine = Depends(_get_transfer_engine),
) -> dict[str, Any]:
    """Stream a client-to-server file body directly into the active ticket's sink."""
    device = await _authenticate_device(authorization, engine)
    declared_size = _parse_transfer_size(x_transfer_size)
    etag = _parse_optional_etag(x_transfer_etag)
    mime = x_transfer_mime.strip() if isinstance(x_transfer_mime, str) and x_transfer_mime.strip() else None

    try:
        ticket = await registry.transfers.claim_upload(
            ticket_token,
            device_id=device.id,
            total_bytes=declared_size,
            etag=etag,
            mime=mime,
        )
    except Exception as exc:
        raise _map_claim_error(exc) from exc

    idle_timeout = registry.transfers.idle_timeout_seconds
    digest = hashlib.sha256()
    transferred = 0
    assert ticket.sink is not None
    stream_iter = aiter(request.stream())
    try:
        while True:
            try:
                raw_chunk = await _next_chunk_or_cancel(
                    stream_iter,
                    ticket.cancelled,
                    timeout_seconds=idle_timeout,
                )
            except ClientDisconnect as exc:
                raise TransferDisconnectedError("device upload stream disconnected") from exc
            if raw_chunk is None:
                break
            if not raw_chunk:
                continue
            transferred += len(raw_chunk)
            if transferred > declared_size:
                raise TransferIntegrityError("uploaded bytes exceed declared X-Transfer-Size")
            digest.update(raw_chunk)
            for start in range(0, len(raw_chunk), STREAM_CHUNK_SIZE):
                piece = raw_chunk[start : start + STREAM_CHUNK_SIZE]
                if ticket.cancelled.is_set():
                    raise TransferDisconnectedError("transfer was cancelled")
                async with asyncio.timeout(idle_timeout):
                    await ticket.sink.write(piece)

        if ticket.cancelled.is_set():
            raise TransferDisconnectedError("transfer was cancelled")
        if transferred != declared_size:
            raise TransferIntegrityError("uploaded bytes did not match declared X-Transfer-Size")

        result = await registry.transfers.complete_upload(
            ticket,
            bytes_transferred=transferred,
            sha256=digest.hexdigest(),
        )
        return {
            "bytes_transferred": result.bytes_transferred,
            "sha256": result.sha256,
        }
    except HTTPException:
        raise
    except BaseException as exc:
        if not isinstance(exc, asyncio.CancelledError):
            mapped: BaseException = (
                TransferError(TRANSFER_TIMEOUT_CODE)
                if isinstance(exc, TimeoutError)
                else exc
            )
            await registry.transfers.fail_ticket(ticket, mapped)
            status = (
                408
                if isinstance(exc, TimeoutError)
                else 409
                if isinstance(
                    mapped,
                    (
                        TransferDisconnectedError,
                        TransferIntegrityError,
                        TransferError,
                        TransferProtocolError,
                    ),
                )
                else 500
            )
            raise HTTPException(status_code=status, detail=_error_code(mapped)) from exc
        await registry.transfers.fail_ticket(
            ticket,
            TransferDisconnectedError("device upload stream cancelled"),
        )
        raise


@router.get("/{ticket_token}", response_class=StreamingResponse)
async def download_device_transfer(
    ticket_token: str,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    registry: DeviceRegistry = Depends(get_device_registry),
    engine: AsyncEngine = Depends(_get_transfer_engine),
) -> StreamingResponse:
    """Stream a server-to-client source directly to the paired device."""
    device = await _authenticate_device(authorization, engine)
    try:
        ticket = await registry.transfers.claim_download(ticket_token, device_id=device.id)
    except Exception as exc:
        raise _map_claim_error(exc) from exc

    idle_timeout = registry.transfers.idle_timeout_seconds
    assert ticket.source is not None

    async def body() -> AsyncIterator[bytes]:
        assert ticket.source is not None
        try:
            while True:
                if ticket.cancelled.is_set():
                    raise TransferDisconnectedError("transfer was cancelled")
                async with asyncio.timeout(idle_timeout):
                    chunk = await ticket.source.read()
                if not chunk:
                    break
                if not isinstance(chunk, bytes):
                    raise TransferProtocolError("transfer source returned a non-byte chunk")
                for start in range(0, len(chunk), STREAM_CHUNK_SIZE):
                    piece = chunk[start : start + STREAM_CHUNK_SIZE]
                    if ticket.cancelled.is_set():
                        raise TransferDisconnectedError("transfer was cancelled")
                    ticket.server_bytes += len(piece)
                    if ticket.total_bytes is not None and ticket.server_bytes > ticket.total_bytes:
                        raise TransferIntegrityError("source bytes exceeded declared transfer size")
                    ticket.server_digest.update(piece)
                    yield piece

            final_digest = ticket.server_digest.hexdigest()
            if ticket.total_bytes is not None and ticket.server_bytes != ticket.total_bytes:
                raise TransferIntegrityError("source byte count did not match transfer metadata")
            if ticket.sha256 is not None and final_digest != ticket.sha256:
                raise TransferIntegrityError("source digest did not match transfer metadata")
            ticket.server_sha256 = final_digest
        except BaseException as exc:
            mapped: BaseException = (
                TransferError(TRANSFER_TIMEOUT_CODE)
                if isinstance(exc, TimeoutError)
                else exc
            )
            ticket.stream_error = mapped
            if not isinstance(exc, asyncio.CancelledError):
                await registry.transfers.fail_ticket(ticket, mapped)
            else:
                await registry.transfers.fail_ticket(
                    ticket,
                    TransferDisconnectedError("device download stream cancelled"),
                )
            raise
        finally:
            ticket.stream_done.set()
            if not ticket.source_closed:
                ticket.source_closed = True
                try:
                    await ticket.source.aclose()
                except Exception:
                    _LOGGER.debug("Failed closing transfer source for slot %s", ticket.slot_id)

    headers: dict[str, str] = {}
    if ticket.total_bytes is not None:
        headers["Content-Length"] = str(ticket.total_bytes)
        headers["X-Transfer-Size"] = str(ticket.total_bytes)
    if ticket.sha256 is not None:
        headers["X-Transfer-Sha256"] = ticket.sha256
    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers=headers,
    )


@router.post("/{ticket_token}/commit")
async def commit_device_transfer(
    ticket_token: str,
    payload: DeviceTransferCommitRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    registry: DeviceRegistry = Depends(get_device_registry),
    engine: AsyncEngine = Depends(_get_transfer_engine),
) -> dict[str, Any]:
    """Acknowledge durable local commit on the device after downloading."""
    device = await _authenticate_device(authorization, engine)
    try:
        await registry.transfers.complete_download_commit(
            ticket_token,
            device_id=device.id,
            bytes_transferred=payload.bytes_transferred,
            sha256=payload.sha256,
            etag=payload.etag,
            created=payload.created,
        )
    except Exception as exc:
        raise _map_claim_error(exc) from exc
    return {"ok": True}


@router.post("/{ticket_token}/abort")
async def abort_device_transfer(
    ticket_token: str,
    payload: DeviceTransferAbortRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    registry: DeviceRegistry = Depends(get_device_registry),
    engine: AsyncEngine = Depends(_get_transfer_engine),
) -> dict[str, Any]:
    """Report a client-side rejection or error for an active transfer ticket."""
    device = await _authenticate_device(authorization, engine)
    try:
        await registry.transfers.abort_by_client(
            ticket_token,
            device_id=device.id,
            code=payload.code,
            message=payload.message,
        )
    except Exception as exc:
        raise _map_claim_error(exc) from exc
    return {"ok": True}
