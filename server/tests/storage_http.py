"""Test-only adapter wrapping synchronous MinIO-shaped fakes as an AsyncS3Backend."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from io import BytesIO
from types import SimpleNamespace
from typing import Any, TypeVar
from uuid import uuid4

import httpx

from openctopus_server.async_utils import await_future_cancellation_safe
from openctopus_server.workspace.s3_client import (
    S3Error,
    S3ListEntry,
    S3ListPage,
    S3ObjectInfo,
)
from openctopus_server.workspace.storage import ObjectStorage

_T = TypeVar("_T")


async def _run_sync(func: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    return await await_future_cancellation_safe(task)


class _BytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data


class _FakeSyncS3Backend:
    """Adapt synchronous in-memory test fakes to the pure-async AsyncS3Backend protocol."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._multiparts: dict[str, dict[int, bytes]] = {}

    async def bucket_exists(self, bucket: str) -> bool:
        return bool(await asyncio.to_thread(self._client.bucket_exists, bucket))

    async def create_bucket(self, bucket: str) -> None:
        await asyncio.to_thread(self._client.make_bucket, bucket)

    async def stat_object(self, bucket: str, object_name: str) -> S3ObjectInfo:
        result = await asyncio.to_thread(self._client.stat_object, bucket, object_name)
        return S3ObjectInfo(
            object_name=getattr(result, "object_name", object_name),
            size=result.size,
            etag=result.etag,
            modified=getattr(result, "last_modified", None),
        )

    async def open_get_stream(
        self,
        bucket: str,
        object_name: str,
        *,
        offset: int = 0,
        length: int = 0,
    ) -> httpx.Response:
        ranged = offset > 0 or length > 0
        status = 206 if ranged else 200
        response = None
        try:
            response = await asyncio.to_thread(
                self._client.get_object,
                bucket,
                object_name,
                offset=offset,
                length=length,
            )
            if length:
                data = await asyncio.to_thread(response.read, length)
            else:
                data = await asyncio.to_thread(response.read)
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code in {"NoSuchKey", "NoSuchObject", "NoSuchObjectName"}:
                raise S3Error("Object not found", code=code, status_code=404) from None
            if isinstance(exc, OSError):
                raise S3Error("Object storage is unavailable", status_code=503) from None
            raise
        finally:
            if response is not None:
                await asyncio.to_thread(response.close)
                release = getattr(response, "release_conn", None)
                if release is not None:
                    await asyncio.to_thread(release)
        response_headers = getattr(response, "headers", {})
        headers = {"Content-Length": str(len(data))}
        etag = response_headers.get("ETag")
        if isinstance(etag, str):
            headers["ETag"] = etag
        return httpx.Response(status, stream=_BytesStream(data), headers=headers)

    async def put_object(
        self,
        bucket: str,
        object_name: str,
        data: bytes,
    ) -> S3ObjectInfo:
        result = await _run_sync(
            self._client.put_object,
            bucket,
            object_name,
            BytesIO(data),
            len(data),
            num_parallel_uploads=1,
        )
        etag = getattr(result, "etag", None)
        if not isinstance(etag, str) or not etag:
            raise ValueError("object write response is missing an ETag")
        return S3ObjectInfo(
            object_name=object_name,
            size=len(data),
            etag=etag,
            modified=None,
        )

    async def create_multipart_upload(self, bucket: str, object_name: str) -> str:
        del bucket, object_name
        upload_id = uuid4().hex
        self._multiparts[upload_id] = {}
        return upload_id

    async def upload_part(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
        part_number: int,
        data: bytes,
    ) -> str:
        del bucket, object_name
        self._multiparts[upload_id][part_number] = data
        return f"part-{part_number}-{len(data)}"

    async def complete_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
        parts: Sequence[tuple[int, str]],
        total_size: int,
    ) -> S3ObjectInfo:
        del total_size
        part_map = self._multiparts.pop(upload_id)
        data = b"".join(part_map[part_number] for part_number, _ in parts)
        return await self.put_object(bucket, object_name, data)

    async def abort_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
    ) -> None:
        del bucket, object_name
        self._multiparts.pop(upload_id, None)

    async def copy_object(
        self,
        bucket: str,
        destination_name: str,
        source_bucket: str,
        source_name: str,
        *,
        size: int,
    ) -> S3ObjectInfo:
        if hasattr(self._client, "copy_object"):
            source = SimpleNamespace(bucket_name=source_bucket, object_name=source_name)
            result = await _run_sync(
                self._client.copy_object,
                bucket,
                destination_name,
                source,
            )
            etag = getattr(result, "etag", None)
            if not isinstance(etag, str) or not etag:
                raise ValueError("object copy response is missing an ETag")
            return S3ObjectInfo(
                object_name=destination_name,
                size=size,
                etag=etag,
                modified=None,
            )
        # Fallback for minimal test fakes that only implement get_object/put_object.
        resp = await self.open_get_stream(source_bucket, source_name)
        try:
            data = await resp.aread()
        finally:
            await resp.aclose()
        return await self.put_object(bucket, destination_name, data)

    async def delete_object(self, bucket: str, object_name: str) -> None:
        await asyncio.to_thread(self._client.remove_object, bucket, object_name)

    async def delete_objects(self, bucket: str, object_names: Sequence[str]) -> None:
        for object_name in object_names:
            await asyncio.to_thread(self._client.remove_object, bucket, object_name)

    async def list_objects_v2(
        self,
        bucket: str,
        *,
        prefix: str,
        delimiter: str | None = None,
        start_after: str | None = None,
        max_keys: int = 1000,
    ) -> S3ListPage:
        recursive = delimiter is None

        def collect() -> S3ListPage:
            entries: list[S3ListEntry] = []
            has_more = False
            for item in self._client.list_objects(
                bucket,
                prefix=prefix,
                recursive=recursive,
                start_after=start_after,
            ):
                if len(entries) == max_keys:
                    has_more = True
                    break
                object_name = getattr(item, "object_name", None)
                if not isinstance(object_name, str) or not object_name:
                    raise ValueError("object listing entry is malformed")
                is_dir = bool(getattr(item, "is_dir", False)) or object_name.endswith("/")
                if is_dir:
                    entries.append(
                        S3ListEntry(
                            object_name=object_name,
                            size=None,
                            is_directory=True,
                        )
                    )
                else:
                    entries.append(
                        S3ListEntry(
                            object_name=object_name,
                            size=getattr(item, "size", None),
                            is_directory=False,
                            etag=getattr(item, "etag", None),
                            modified=getattr(item, "last_modified", None),
                        )
                    )
            return S3ListPage(items=tuple(entries), is_truncated=has_more)

        return await asyncio.to_thread(collect)

    async def aclose(self) -> None:
        return None


def object_storage_for_fake(
    client: Any,
    bucket: str,
    *,
    max_connections: int,
    health_client: Any | None = None,
) -> ObjectStorage:
    backend = _FakeSyncS3Backend(client)
    health_backend = _FakeSyncS3Backend(health_client) if health_client is not None else backend
    return ObjectStorage(
        backend,
        bucket,
        max_connections=max_connections,
        health_backend=health_backend,
    )
