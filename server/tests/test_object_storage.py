from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import pytest_asyncio
from storage_http import object_storage_for_fake

from openctopus_server.config import Settings
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import WorkspaceError
from openctopus_server.workspace.s3_client import (
    AsyncS3Client,
    S3Error,
    S3ObjectInfo,
)
from openctopus_server.workspace.storage import (
    STARTUP_PROBE_KEY,
    STREAM_CHUNK_SIZE,
    TRANSFER_TEMP_PREFIX,
    ObjectStorage,
    ObjectUpload,
    build_object_storage,
    normalize_storage_error,
)


@pytest_asyncio.fixture(autouse=True)
async def _no_database_cleanup() -> AsyncIterator[None]:
    yield


class _Response:
    def __init__(self, data: bytes, *, etag: str | None = "response-etag"):
        self._data = data
        self.headers = {} if etag is None else {"ETag": f'"{etag}"'}
        self.closed = False
        self.released = False

    def read(self, size: int = -1) -> bytes:
        return self._data if size < 0 else self._data[:size]

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "database_pool_size": 5,
        "database_max_overflow": 10,
        "database_pool_timeout": 30,
        "database_pool_pre_ping": True,
        "host": "127.0.0.1",
        "port": 8080,
        "jwt_secret": "secret",
        "cookie_secure": False,
        "admin_token": "admin",
        "object_storage_endpoint": "https://rustfs.internal:9000",
        "object_storage_bucket": "openoctopus",
        "object_storage_region": "us-east-1",
        "object_storage_access_key": "key",
        "object_storage_secret_key": "secret",
        "object_storage_max_connections": 17,
        "rest_upload_max_concurrency": 4,
        "rest_download_max_concurrency": 8,
        "rest_transfer_max_concurrency_per_user": 2,
        "rest_transfer_queue_timeout_seconds": 5,
        "rest_transfer_idle_timeout_seconds": 30,
        "content_conversion_timeout_seconds": 20,
        "content_conversion_max_concurrency": 2,
        "content_conversion_queue_timeout_seconds": 5,
        "web_fetch_max_concurrency": 16,
        "web_fetch_max_concurrency_per_user": 2,
        "web_fetch_queue_timeout_seconds": 5,
        "chat_context_max_concurrency": 32,
        "chat_context_max_concurrency_per_user": 2,
        "chat_context_queue_timeout_seconds": 30,
        "device_pending_calls_max": 4096,
        "device_pending_calls_max_per_user": 64,
        "device_pending_bytes_max": 256 * 1024 * 1024,
        "device_pending_bytes_max_per_user": 32 * 1024 * 1024,
        "device_transfer_max_concurrency": 32,
        "device_transfer_max_concurrency_per_user": 2,
        "device_transfer_queue_timeout_seconds": 5,
        "device_transfer_idle_timeout_seconds": 30,
        "workspace_deletion_purge_timeout_seconds": 300,
        "workspace_deletion_shutdown_grace_seconds": 5,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


async def test_build_object_storage_creates_zero_threads_and_independent_health_client() -> None:
    threads_before = threading.active_count()
    storage = build_object_storage(_settings())
    try:
        assert isinstance(storage.backend, AsyncS3Client)
        assert isinstance(storage._health_backend, AsyncS3Client)
        assert storage._health_backend is not storage.backend
        assert storage.max_connections == 17
        assert storage.backend.max_connections == 17
        assert storage._health_backend.max_connections == 2
        assert threading.active_count() == threads_before
    finally:
        await storage.close()


@pytest.mark.parametrize(
    "endpoint",
    ["rustfs.internal:9000", "ftp://rustfs.internal", "https://rustfs.internal/path"],
)
def test_build_object_storage_rejects_invalid_endpoint(endpoint: str) -> None:
    with pytest.raises(ValueError, match="object storage endpoint"):
        build_object_storage(_settings(object_storage_endpoint=endpoint))


async def test_startup_probe_verifies_exact_bytes_and_cleans_up() -> None:
    client = Mock()
    response = _Response(b"probe-data")
    client.bucket_exists.return_value = True
    client.put_object.return_value = SimpleNamespace(etag="probe-etag")
    client.stat_object.return_value = SimpleNamespace(size=10, etag="probe-etag")
    client.get_object.return_value = response
    storage = object_storage_for_fake(client, "openoctopus", max_connections=2)

    with patch(
        "openctopus_server.workspace.storage.secrets.token_bytes", return_value=b"probe-data"
    ):
        await storage.probe_startup()

    client.put_object.assert_called_once()
    put_args = client.put_object.call_args.args
    assert put_args[:2] == ("openoctopus", STARTUP_PROBE_KEY)
    assert isinstance(put_args[2], BytesIO)
    assert put_args[2].getvalue() == b"probe-data"
    assert put_args[3] == 10
    client.stat_object.assert_called_once_with("openoctopus", STARTUP_PROBE_KEY)
    client.get_object.assert_called_once_with(
        "openoctopus",
        STARTUP_PROBE_KEY,
        offset=0,
        length=0,
    )
    client.remove_object.assert_called_once_with("openoctopus", STARTUP_PROBE_KEY)
    assert response.closed
    assert response.released


async def test_startup_probe_rejects_missing_bucket_without_creating_it() -> None:
    client = Mock()
    client.bucket_exists.return_value = False
    storage = object_storage_for_fake(client, "openoctopus", max_connections=2)

    with pytest.raises(WorkspaceError) as exc_info:
        await storage.probe_startup()

    assert exc_info.value.code is ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE
    client.make_bucket.assert_not_called()
    client.put_object.assert_not_called()


async def test_startup_probe_attempts_cleanup_after_read_failure() -> None:
    client = Mock()
    client.bucket_exists.return_value = True
    client.put_object.return_value = SimpleNamespace(etag="probe-etag")
    client.stat_object.return_value = SimpleNamespace(size=32, etag="probe-etag")
    client.get_object.side_effect = OSError("connection lost")
    storage = object_storage_for_fake(client, "openoctopus", max_connections=2)

    with pytest.raises(WorkspaceError) as exc_info:
        await storage.probe_startup()

    assert exc_info.value.code is ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE
    client.remove_object.assert_called_once_with("openoctopus", STARTUP_PROBE_KEY)


async def test_startup_recovery_removes_transfer_temporaries_in_batches() -> None:
    backend = AsyncMock()
    backend.list_objects_v2.return_value = SimpleNamespace(
        items=(
            SimpleNamespace(
                object_name=f"{TRANSFER_TEMP_PREFIX}one",
                size=3,
                etag="one",
                is_directory=False,
                modified=None,
            ),
            SimpleNamespace(
                object_name=f"{TRANSFER_TEMP_PREFIX}two",
                size=4,
                etag="two",
                is_directory=False,
                modified=None,
            ),
        ),
        is_truncated=False,
        next_continuation_token=None,
    )
    storage = ObjectStorage(backend, "openoctopus", max_connections=2)

    removed = await storage.recover_transfer_uploads()

    assert removed == 2
    backend.delete_objects.assert_awaited_once_with(
        "openoctopus",
        [f"{TRANSFER_TEMP_PREFIX}one", f"{TRANSFER_TEMP_PREFIX}two"],
    )


async def test_health_check_is_non_mutating_and_coalesces_concurrent_callers() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class _HealthBackend:
        async def bucket_exists(self, bucket: str) -> bool:
            nonlocal calls
            assert bucket == "openoctopus"
            calls += 1
            started.set()
            await release.wait()
            return True

        async def aclose(self) -> None:
            return None

    workspace_backend = AsyncMock()
    storage = ObjectStorage(
        workspace_backend,
        "openoctopus",
        max_connections=1,
        health_backend=_HealthBackend(),  # type: ignore[arg-type]
    )
    checks = [
        asyncio.create_task(storage.check_health()),
        asyncio.create_task(storage.check_health()),
    ]
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0)
        assert calls == 1
        # Workspace operations remain unblocked while health check runs.
        workspace_backend.stat_object.return_value = S3ObjectInfo("k", 1, "e")
        meta = await asyncio.wait_for(storage.stat("k"), timeout=0.5)
        assert meta.etag == "e"
    finally:
        release.set()
        await asyncio.gather(*checks)
        await storage.close()
    assert calls == 1


async def test_upload_uses_single_put_under_part_size_and_multipart_above() -> None:
    backend = AsyncMock()
    backend.put_object.return_value = S3ObjectInfo("small.bin", 10, "small-etag")
    backend.create_multipart_upload.return_value = "upload-123"
    backend.upload_part.side_effect = ["part-etag-1", "part-etag-2"]
    backend.complete_multipart_upload.return_value = S3ObjectInfo("big.bin", 150, "mp-etag")
    storage = ObjectStorage(backend, "openoctopus", max_connections=4)

    # Single PUT when total bytes <= part_size
    small = ObjectUpload(storage, "small.bin", length=10, part_size=100)
    await small.write(b"0123456789")
    meta = await small.finish()
    assert meta.etag == "small-etag"
    backend.put_object.assert_awaited_once_with("openoctopus", "small.bin", b"0123456789")
    backend.create_multipart_upload.assert_not_awaited()

    # Multipart upload when total bytes > part_size
    big = ObjectUpload(storage, "big.bin", length=150, part_size=100)
    await big.write(b"a" * 60)
    await big.write(b"b" * 60)
    await big.write(b"c" * 30)
    mp_meta = await big.finish()
    assert mp_meta.etag == "mp-etag"
    backend.create_multipart_upload.assert_awaited_once_with("openoctopus", "big.bin")
    assert backend.upload_part.await_count == 2
    backend.complete_multipart_upload.assert_awaited_once_with(
        "openoctopus",
        "big.bin",
        upload_id="upload-123",
        parts=((1, "part-etag-1"), (2, "part-etag-2")),
        total_size=150,
    )


async def test_upload_abort_cancels_multipart_and_rejects_length_mismatch() -> None:
    backend = AsyncMock()
    backend.create_multipart_upload.return_value = "upload-abort"
    backend.upload_part.return_value = "part-1"
    storage = ObjectStorage(backend, "openoctopus", max_connections=2)

    upload = ObjectUpload(storage, "aborted.bin", length=200, part_size=50)
    await upload.write(b"x" * 60)
    await upload.abort()
    backend.abort_multipart_upload.assert_awaited_once_with(
        "openoctopus", "aborted.bin", upload_id="upload-abort"
    )

    mismatch = ObjectUpload(storage, "short.bin", length=100, part_size=50)
    await mismatch.write(b"short")
    with pytest.raises(WorkspaceError) as caught:
        await mismatch.finish()
    assert caught.value.code is ErrorCode.WORKSPACE_UPLOAD_TOO_LARGE

    exceeded = ObjectUpload(storage, "long.bin", length=4, part_size=50)
    with pytest.raises(WorkspaceError) as caught2:
        await exceeded.write(b"12345")
    assert caught2.value.code is ErrorCode.WORKSPACE_UPLOAD_TOO_LARGE

    chunk_too_big = ObjectUpload(storage, "chunk.bin", length=None)
    with pytest.raises(ValueError, match="64 KiB"):
        await chunk_too_big.write(b"x" * (STREAM_CHUNK_SIZE + 1))


async def test_s3_client_signs_sigv4_and_batches_deletes() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST" and "delete=" in str(request.url):
            assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=ak/")
            assert "content-md5" in request.headers
            return httpx.Response(200, content=b"<DeleteResult></DeleteResult>")
        return httpx.Response(200, headers={"ETag": '"etag-1"'})

    client = AsyncS3Client(
        endpoint="http://rustfs.test:9000",
        access_key="ak",
        secret_key="sk",
        region="us-east-1",
        transport=httpx.MockTransport(handler),
    )
    try:
        await client.put_object("bucket", "dir/hello world.txt", b"payload")
        await client.delete_objects("bucket", ["a", "b"])
    finally:
        await client.aclose()

    assert len(seen) == 2
    assert seen[0].url.raw_path == b"/bucket/dir/hello%20world.txt"
    assert "x-amz-content-sha256" in seen[0].headers
    assert "x-amz-date" in seen[0].headers
    assert "sk" not in seen[0].headers["authorization"]


def test_normalize_storage_error_maps_s3_and_transport_errors() -> None:
    assert normalize_storage_error(S3Error("missing", code="NoSuchKey", status_code=404)).code is (
        ErrorCode.WORKSPACE_NOT_FOUND
    )
    assert (
        normalize_storage_error(S3Error("denied", code="AccessDenied", status_code=403)).code
        is ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE
    )
    assert (
        normalize_storage_error(httpx.ReadTimeout("timeout")).code
        is ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE
    )
    assert (
        normalize_storage_error(ValueError("bad")).code is ErrorCode.WORKSPACE_STORAGE_ERROR
    )
