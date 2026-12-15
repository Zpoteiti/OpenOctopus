"""Pure-async object storage layer backed by AsyncS3Backend (zero threads)."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any, TypeVar

import httpx

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.config import Settings, get_settings
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.workspace.s3_client import (
    AsyncS3Backend,
    AsyncS3Client,
    S3Error,
    S3ObjectInfo,
)

STARTUP_PROBE_KEY = "_openoctopus/startup-probe"
TRANSFER_TEMP_PREFIX = "_openoctopus-transfers/"
_PROBE_BYTES = 32
MAX_LIST_PAGE_SIZE = 1000
STREAM_CHUNK_SIZE = 64 * 1024
MULTIPART_PART_SIZE = 5 * 1024 * 1024
_T = TypeVar("_T")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredObject:
    data: bytes
    etag: str
    truncated: bool


@dataclass(frozen=True)
class ObjectMetadata:
    object_name: str
    size: int
    etag: str
    modified: datetime | None = None


@dataclass(frozen=True)
class ObjectPage:
    items: tuple[ObjectMetadata, ...]
    next_start_after: str | None


@dataclass(frozen=True)
class DirectoryObject:
    object_name: str
    size: int | None
    is_directory: bool


@dataclass(frozen=True)
class DirectoryObjectPage:
    items: tuple[DirectoryObject, ...]
    next_start_after: str | None


class ObjectStream:
    """One bounded object response that owns a storage slot until closed."""

    def __init__(
        self,
        storage: ObjectStorage,
        response: Any,
        *,
        size: int,
        etag: str,
    ) -> None:
        self.size = size
        self.etag = etag
        self._storage = storage
        self._response = response
        self._chunks = response.aiter_raw(chunk_size=STREAM_CHUNK_SIZE)
        self._closed = False
        self._lock = asyncio.Lock()

    async def read(self) -> bytes:
        failure: WorkspaceError | None = None
        try:
            async with self._lock:
                if self._closed:
                    return b""
                try:
                    chunk = await anext(self._chunks)
                except StopAsyncIteration:
                    chunk = b""
                if not isinstance(chunk, bytes):
                    raise WorkspaceError(
                        ErrorCode.WORKSPACE_STORAGE_ERROR,
                        "Object storage request failed",
                    )
                if not chunk:
                    await self._close_locked()
                return chunk
        except asyncio.CancelledError:
            close_task = asyncio.create_task(self.aclose())
            await _wait_for_task(close_task)
            raise
        except Exception as exc:
            failure = normalize_storage_error(exc)
            failure.__cause__ = None
            failure.__context__ = None
            failure.__traceback__ = None
            try:
                await self.aclose()
            except WorkspaceError:
                pass
        if failure is not None:
            raise failure from None

        raise AssertionError("unreachable object stream read state")

    async def aclose(self) -> None:
        async with self._lock:
            await self._close_locked()

    async def _close_locked(self) -> None:
        if self._closed:
            return
        self._closed = True
        failure: WorkspaceError | None = None
        try:
            await _close_async_response(self._response)
        except Exception as exc:
            failure = normalize_storage_error(exc)
            failure.__cause__ = None
            failure.__context__ = None
            failure.__traceback__ = None
        finally:
            self._storage._semaphore.release()
        if failure is not None:
            raise failure from None


class ObjectUpload:
    """Pure-async bounded streaming upload sink backed by PutObject / MultipartUpload.

    Objects <= 5 MiB complete in a single PutObject call; larger streams flush
    5 MiB parts incrementally so peak RAM stays <= ~5.1 MiB with zero OS threads.
    """

    def __init__(
        self,
        storage: ObjectStorage,
        object_name: str,
        *,
        length: int | None,
        part_size: int = MULTIPART_PART_SIZE,
    ) -> None:
        self._storage = storage
        self.object_name = object_name
        self.length = length
        self._part_size = part_size
        self._buffer = bytearray()
        self._upload_id: str | None = None
        self._parts: list[tuple[int, str]] = []
        self._written = 0
        self._closed = False
        self._aborted = False

    @property
    def written(self) -> int:
        return self._written

    async def write(self, chunk: bytes) -> None:
        if self._closed:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_STORAGE_ERROR,
                "Object upload is already closed",
            )
        if not isinstance(chunk, bytes) or len(chunk) > STREAM_CHUNK_SIZE:
            raise ValueError("object upload chunks must be at most 64 KiB")
        if not chunk:
            return
        if self.length is not None and self._written + len(chunk) > self.length:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_UPLOAD_TOO_LARGE,
                "Object upload length exceeded its declaration",
            )
        self._buffer.extend(chunk)
        self._written += len(chunk)
        try:
            while len(self._buffer) > self._part_size:
                await self._flush_part(self._part_size)
        except asyncio.CancelledError:
            self._closed = True
            self._buffer.clear()
            raise
        except BaseException:
            self._closed = True
            self._buffer.clear()
            await self._abort_multipart_safely()
            raise

    async def finish(self) -> ObjectMetadata:
        if self._closed:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_STORAGE_ERROR,
                "Object upload is already closed",
            )
        self._closed = True
        try:
            if self.length is not None and self._written != self.length:
                await self._abort_multipart_safely()
                raise self._length_mismatch_error()
            if self._upload_id is None:
                payload = bytes(self._buffer)
                self._buffer.clear()
                return await self._storage.write(self.object_name, payload)
            if self._buffer:
                await self._flush_part(len(self._buffer))
            upload_id = self._upload_id
            parts = tuple(self._parts)
            metadata = await self._storage._complete_multipart_upload(
                self.object_name,
                upload_id=upload_id,
                parts=parts,
                total_size=self._written,
            )
            self._upload_id = None
            return metadata
        except asyncio.CancelledError:
            self._buffer.clear()
            cleanup = asyncio.create_task(self._cleanup_after_abort())
            await _wait_for_task(cleanup)
            raise
        except WorkspaceError:
            self._buffer.clear()
            await self._abort_multipart_safely()
            raise
        except BaseException:
            self._buffer.clear()
            await self._abort_multipart_safely()
            await self._delete_safely()
            raise
        finally:
            self._storage._uploads.discard(self)

    async def abort(self) -> None:
        if self._aborted:
            return
        self._aborted = True
        self._closed = True
        self._buffer.clear()
        try:
            await self._cleanup_after_abort()
        finally:
            self._storage._uploads.discard(self)

    async def _flush_part(self, size: int) -> None:
        if self._upload_id is None:
            self._upload_id = await self._storage._create_multipart_upload(self.object_name)
        part_bytes = bytes(self._buffer[:size])
        del self._buffer[:size]
        part_number = len(self._parts) + 1
        etag = await self._storage._upload_part(
            self.object_name,
            upload_id=self._upload_id,
            part_number=part_number,
            data=part_bytes,
        )
        self._parts.append((part_number, etag))

    async def _cleanup_after_abort(self) -> None:
        await self._abort_multipart_safely()
        await self._delete_safely()

    async def _abort_multipart_safely(self) -> None:
        upload_id = self._upload_id
        if upload_id is None:
            return
        self._upload_id = None
        try:
            await self._storage._abort_multipart_upload(self.object_name, upload_id=upload_id)
        except Exception:
            pass

    async def _delete_safely(self) -> None:
        try:
            await self._storage.delete(self.object_name)
        except Exception:
            pass

    def _length_mismatch_error(self) -> WorkspaceError:
        return WorkspaceError(
            ErrorCode.WORKSPACE_UPLOAD_TOO_LARGE,
            "Object upload length did not match its declaration",
        )


class ObjectStorage:
    """Bounded pure-async access to S3/RustFS object storage."""

    def __init__(
        self,
        backend: AsyncS3Backend,
        bucket: str,
        max_connections: int,
        *,
        health_backend: AsyncS3Backend | None = None,
    ) -> None:
        self.backend = backend
        self.bucket = bucket
        self.max_connections = max_connections
        self._semaphore = asyncio.Semaphore(max_connections)
        self._health_backend = health_backend if health_backend is not None else backend
        self._health_lock = asyncio.Lock()
        self._health_task: asyncio.Task[bool] | None = None
        self._close_lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._uploads: set[ObjectUpload] = set()

    async def _call(
        self,
        operation_name: str,
        coro_factory: Callable[[], Awaitable[_T]],
    ) -> _T:
        await self._semaphore.acquire()
        try:
            return await coro_factory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            normalized = normalize_storage_error(exc)
            normalized.__cause__ = None
            normalized.__context__ = None
            normalized.__traceback__ = None
            logger.warning(
                "Object storage operation %s failed: %s",
                operation_name,
                normalized.code.value,
            )
            raise normalized from None
        finally:
            self._semaphore.release()

    async def bucket_exists(self) -> bool:
        return await self._call(
            "bucket_exists",
            lambda: self.backend.bucket_exists(self.bucket),
        )

    async def stat(self, object_name: str) -> ObjectMetadata:
        info = await self._call(
            "stat",
            lambda: self.backend.stat_object(self.bucket, object_name),
        )
        return _from_s3_info(info, expected_name=object_name)

    async def open_stream(self, object_name: str) -> ObjectStream:
        return await self._open_async_stream(object_name)

    def begin_upload(self, object_name: str, *, length: int | None = None) -> ObjectUpload:
        """Create a pure-async bounded upload sink into an internal RustFS object."""
        if self._closing:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
                "Object storage is unavailable",
            )
        upload = ObjectUpload(self, object_name, length=length)
        self._uploads.add(upload)
        return upload

    async def _create_multipart_upload(self, object_name: str) -> str:
        return await self._call(
            "create_multipart_upload",
            lambda: self.backend.create_multipart_upload(self.bucket, object_name),
        )

    async def _upload_part(
        self,
        object_name: str,
        *,
        upload_id: str,
        part_number: int,
        data: bytes,
    ) -> str:
        return await self._call(
            "upload_part",
            lambda: self.backend.upload_part(
                self.bucket,
                object_name,
                upload_id=upload_id,
                part_number=part_number,
                data=data,
            ),
        )

    async def _complete_multipart_upload(
        self,
        object_name: str,
        *,
        upload_id: str,
        parts: Sequence[tuple[int, str]],
        total_size: int,
    ) -> ObjectMetadata:
        info = await self._call(
            "complete_multipart_upload",
            lambda: self.backend.complete_multipart_upload(
                self.bucket,
                object_name,
                upload_id=upload_id,
                parts=parts,
                total_size=total_size,
            ),
        )
        return _from_s3_info(info, expected_name=object_name)

    async def _abort_multipart_upload(self, object_name: str, *, upload_id: str) -> None:
        await self._call(
            "abort_multipart_upload",
            lambda: self.backend.abort_multipart_upload(
                self.bucket,
                object_name,
                upload_id=upload_id,
            ),
        )

    async def _open_async_stream(
        self,
        object_name: str,
        *,
        offset: int = 0,
        length: int = 0,
    ) -> ObjectStream:
        await self._semaphore.acquire()
        response: httpx.Response | None = None
        transferred = False
        failure: WorkspaceError | None = None
        try:
            response = await self.backend.open_get_stream(
                self.bucket,
                object_name,
                offset=offset,
                length=length,
            )
            size, etag = _stream_metadata(response)
            stream = ObjectStream(self, response, size=size, etag=etag)
            transferred = True
            return stream
        except asyncio.CancelledError:
            if response is not None:
                await _close_async_response_safely(response)
            raise
        except Exception as exc:
            if response is not None:
                await _close_async_response_safely(response)
            failure = normalize_storage_error(exc)
            failure.__cause__ = None
            failure.__context__ = None
            failure.__traceback__ = None
            logger.warning("Object storage GET failed: %s", failure.code.value)
        finally:
            if not transferred:
                self._semaphore.release()
        if failure is not None:
            raise failure from None
        raise AssertionError("unreachable object storage open state")

    async def list_page(
        self,
        prefix: str,
        *,
        start_after: str | None = None,
        limit: int = MAX_LIST_PAGE_SIZE,
    ) -> ObjectPage:
        if not 1 <= limit <= MAX_LIST_PAGE_SIZE:
            raise ValueError(f"list limit must be between 1 and {MAX_LIST_PAGE_SIZE}")

        page = await self._call(
            "list_page",
            lambda: self.backend.list_objects_v2(
                self.bucket,
                prefix=prefix,
                delimiter=None,
                start_after=start_after,
                max_keys=limit,
            ),
        )
        items: list[ObjectMetadata] = []
        for entry in page.items[:limit]:
            if entry.is_directory or entry.size is None or not entry.etag:
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_ERROR,
                    "Object storage request failed",
                )
            items.append(
                ObjectMetadata(
                    object_name=entry.object_name,
                    size=entry.size,
                    etag=entry.etag,
                    modified=entry.modified,
                )
            )
        has_more = page.is_truncated or len(page.items) > limit
        return ObjectPage(
            items=tuple(items),
            next_start_after=items[-1].object_name if (has_more and items) else None,
        )

    async def list_directory_page(
        self,
        prefix: str,
        *,
        start_after: str | None = None,
        limit: int = MAX_LIST_PAGE_SIZE,
    ) -> DirectoryObjectPage:
        if not 1 <= limit <= MAX_LIST_PAGE_SIZE:
            raise ValueError(f"list limit must be between 1 and {MAX_LIST_PAGE_SIZE}")

        page = await self._call(
            "list_directory_page",
            lambda: self.backend.list_objects_v2(
                self.bucket,
                prefix=prefix,
                delimiter="/",
                start_after=start_after,
                max_keys=limit,
            ),
        )
        items: list[DirectoryObject] = []
        for entry in page.items[:limit]:
            if not entry.object_name:
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_ERROR,
                    "Object storage request failed",
                )
            if entry.is_directory or entry.object_name.endswith("/"):
                items.append(
                    DirectoryObject(
                        object_name=entry.object_name,
                        size=None,
                        is_directory=True,
                    )
                )
            else:
                if entry.size is None or entry.size < 0 or not entry.etag:
                    raise WorkspaceError(
                        ErrorCode.WORKSPACE_STORAGE_ERROR,
                        "Object storage request failed",
                    )
                items.append(
                    DirectoryObject(
                        object_name=entry.object_name,
                        size=entry.size,
                        is_directory=False,
                    )
                )
        has_more = page.is_truncated or len(page.items) > limit
        return DirectoryObjectPage(
            items=tuple(items),
            next_start_after=items[-1].object_name if (has_more and items) else None,
        )

    async def read(
        self,
        object_name: str,
        *,
        max_bytes: int,
        offset: int = 0,
        length: int = 0,
    ) -> StoredObject:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        requested_length = min(length, max_bytes) if length else max_bytes
        if not length or length > max_bytes:
            requested_length += 1
        ranged = offset > 0 or length > 0
        stream = await self._open_async_stream(
            object_name,
            offset=offset,
            length=requested_length if ranged else 0,
        )
        collected = bytearray()
        try:
            while len(collected) < requested_length:
                chunk = await stream.read()
                if not chunk:
                    break
                remaining = requested_length - len(collected)
                collected.extend(chunk[:remaining])
        finally:
            await stream.aclose()
        data = bytes(collected)
        return StoredObject(
            data=data[:max_bytes],
            etag=stream.etag,
            truncated=len(data) > max_bytes,
        )

    async def write(self, object_name: str, data: bytes) -> ObjectMetadata:
        info = await self._call(
            "write",
            lambda: self.backend.put_object(self.bucket, object_name, data),
        )
        return _from_s3_info(info, expected_name=object_name)

    async def copy_object(
        self,
        source_name: str,
        destination_name: str,
        *,
        size: int,
    ) -> ObjectMetadata:
        """Perform an S3 server-side copy without streaming payload bytes through the server."""
        info = await self._call(
            "copy_object",
            lambda: self.backend.copy_object(
                self.bucket,
                destination_name,
                self.bucket,
                source_name,
                size=size,
            ),
        )
        return _from_s3_info(info, expected_name=destination_name)

    async def promote_if_absent(
        self,
        source_name: str,
        destination_name: str,
        *,
        size: int,
    ) -> ObjectMetadata:
        """Copy an uploaded temporary object to a new destination."""
        try:
            await self.stat(destination_name)
        except WorkspaceError as exc:
            if exc.code is not ErrorCode.WORKSPACE_NOT_FOUND:
                raise
        else:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_FILE_CHANGED,
                "Workspace file already exists",
            )
        return await self.copy_object(source_name, destination_name, size=size)

    async def delete(self, object_name: str) -> None:
        await self._call(
            "delete",
            lambda: self.backend.delete_object(self.bucket, object_name),
        )

    async def delete_batch(self, object_names: Sequence[str]) -> None:
        keys = [name for name in object_names if name]
        if not keys:
            return
        await self._call(
            "delete_batch",
            lambda: self.backend.delete_objects(self.bucket, keys),
        )

    async def probe_startup(self) -> None:
        may_exist = False
        deleted = False
        try:
            if not await self.bucket_exists():
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
                    "Object storage bucket is unavailable",
                )
            probe = secrets.token_bytes(_PROBE_BYTES)
            may_exist = True
            await self.write(STARTUP_PROBE_KEY, probe)
            metadata = await self.stat(STARTUP_PROBE_KEY)
            if metadata.size != len(probe):
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_ERROR,
                    "Object storage probe metadata did not match",
                )
            stored = await self.read(STARTUP_PROBE_KEY, max_bytes=len(probe))
            if stored.truncated or stored.data != probe:
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_ERROR,
                    "Object storage probe contents did not match",
                )
            await self.delete(STARTUP_PROBE_KEY)
            deleted = True
        except WorkspaceError:
            raise
        except Exception as exc:
            raise normalize_storage_error(exc) from None
        finally:
            if may_exist and not deleted:
                try:
                    await self.delete(STARTUP_PROBE_KEY)
                except WorkspaceError:
                    pass

    async def recover_transfer_uploads(self) -> int:
        """Remove transfer temporaries left by a previous server process in batches."""
        removed = 0
        start_after: str | None = None
        while True:
            page = await self.list_page(
                TRANSFER_TEMP_PREFIX,
                start_after=start_after,
            )
            if page.items:
                keys = [item.object_name for item in page.items]
                await self.delete_batch(keys)
                removed += len(keys)
            if page.next_start_after is None:
                return removed
            start_after = page.next_start_after

    async def check_health(self) -> None:
        async with self._health_lock:
            if self._closing:
                raise WorkspaceError(
                    ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
                    "Object storage is unavailable",
                )
            task = self._health_task
            if task is None or task.done():
                task = asyncio.create_task(
                    self._health_backend.bucket_exists(self.bucket),
                    name="object-storage-health",
                )
                self._health_task = task
                task.add_done_callback(self._health_task_done)
        try:
            exists = await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            normalized = normalize_storage_error(exc)
            normalized.__cause__ = None
            normalized.__context__ = None
            logger.warning("Object storage health check failed: %s", normalized.code.value)
            raise normalized from None
        if not exists:
            raise WorkspaceError(
                ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
                "Object storage bucket is unavailable",
            )

    def _health_task_done(self, task: asyncio.Task[bool]) -> None:
        try:
            task.exception()
        except BaseException:
            pass
        if self._health_task is task:
            self._health_task = None

    async def close(self) -> None:
        async with self._close_lock:
            if self._close_task is None:
                self._close_task = asyncio.create_task(self._close_impl())
            close_task = self._close_task
        await await_future_cancellation_safe(close_task)

    async def _close_impl(self) -> None:
        async with self._health_lock:
            self._closing = True
            health_task = self._health_task
        if health_task is not None and not health_task.done():
            health_task.cancel()
            await _wait_for_task(health_task)
        if self._uploads:
            await asyncio.gather(
                *(upload.abort() for upload in tuple(self._uploads)),
                return_exceptions=True,
            )
        await self.backend.aclose()
        if self._health_backend is not self.backend:
            await self._health_backend.aclose()


async def _wait_for_task(task: asyncio.Future[Any]) -> None:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task.done():
        try:
            task.exception()
        except BaseException:
            pass


async def _close_async_response_safely(response: httpx.Response) -> None:
    try:
        await _close_async_response(response)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def _close_async_response(response: Any) -> None:
    close_task = asyncio.create_task(response.aclose())
    try:
        await asyncio.shield(close_task)
    except asyncio.CancelledError:
        await _wait_for_task(close_task)
        raise


def build_object_storage(settings: Settings) -> ObjectStorage:
    backend = AsyncS3Client(
        endpoint=settings.object_storage_endpoint,
        access_key=settings.object_storage_access_key,
        secret_key=settings.object_storage_secret_key,
        region=settings.object_storage_region,
        max_connections=settings.object_storage_max_connections,
    )
    health_backend = AsyncS3Client(
        endpoint=settings.object_storage_endpoint,
        access_key=settings.object_storage_access_key,
        secret_key=settings.object_storage_secret_key,
        region=settings.object_storage_region,
        max_connections=2,
    )
    return ObjectStorage(
        backend,
        settings.object_storage_bucket,
        settings.object_storage_max_connections,
        health_backend=health_backend,
    )


@lru_cache
def get_object_storage() -> ObjectStorage:
    return build_object_storage(get_settings())


def normalize_storage_error(exc: Exception) -> WorkspaceError:
    if isinstance(exc, WorkspaceError):
        return exc
    code = getattr(exc, "code", None)
    if code in {"NoSuchKey", "NoSuchObject", "NoSuchObjectName"}:
        return WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "Workspace file was not found")
    status_code = getattr(exc, "status_code", None)
    if (
        code
        in {
            "AccessDenied",
            "InvalidAccessKeyId",
            "InvalidToken",
            "NoSuchBucket",
            "SignatureDoesNotMatch",
            "InternalError",
            "ServiceUnavailable",
            "SlowDown",
        }
        or status_code in {401, 403, 429, 500, 502, 503, 504}
        or isinstance(
            exc,
            (
                ConnectionError,
                TimeoutError,
                OSError,
                httpx.RequestError,
            ),
        )
    ):
        return WorkspaceError(
            ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE,
            "Object storage is unavailable",
        )
    if isinstance(exc, S3Error) and exc.status_code == 404:
        return WorkspaceError(ErrorCode.WORKSPACE_NOT_FOUND, "Workspace file was not found")
    return WorkspaceError(ErrorCode.WORKSPACE_STORAGE_ERROR, "Object storage request failed")


def _stream_metadata(response: Any) -> tuple[int, str]:
    headers = getattr(response, "headers", None)
    if headers is None:
        raise ValueError("object response is missing headers")
    raw_size = headers.get("Content-Length")
    etag = headers.get("ETag")
    if not isinstance(raw_size, str):
        raise ValueError("object response is missing a Content-Length")
    try:
        size = int(raw_size)
    except ValueError as exc:
        raise ValueError("object response has an invalid Content-Length") from exc
    if size < 0:
        raise ValueError("object response has an invalid Content-Length")
    if not isinstance(etag, str) or not etag.strip('"'):
        raise ValueError("object response is missing an ETag")
    return size, etag.strip('"')


def _from_s3_info(item: S3ObjectInfo, *, expected_name: str | None = None) -> ObjectMetadata:
    if (
        not isinstance(item.object_name, str)
        or not item.object_name
        or (expected_name is not None and item.object_name != expected_name)
        or not isinstance(item.size, int)
        or item.size < 0
        or not isinstance(item.etag, str)
        or not item.etag
    ):
        raise ValueError("object metadata is malformed")
    return ObjectMetadata(
        object_name=item.object_name,
        size=item.size,
        etag=item.etag,
        modified=item.modified if isinstance(item.modified, datetime) else None,
    )
