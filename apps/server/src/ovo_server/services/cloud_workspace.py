"""S3-backed cloud workspace (Phase 2): the team's durable file store.

Every team owns a private prefix ``workspaces/{team_id}/`` inside the
configured bucket. This is the persistence tier behind the DeepAgents
``CompositeBackend`` default route (``/workspace/*``): files written by the agent
survive replica restarts and horizontal scaling, unlike the Phase 1 ephemeral
sandbox workspace.

Discipline:

- All paths funnel through :func:`normalize_relative_path` — empty ``""`` /
  ``None`` / ``"/"`` list the team root instead of raising (v1's 500 bug is
  structurally impossible here).
- Tenant isolation is structural: every key is prefixed with the team id, so
  a listing for team A can never surface team B's objects.
- boto3 is called through ``asyncio.to_thread`` (the server is fully async);
  the client is a lazily-built process-wide singleton (infrastructure, like
  the DB engine pool).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from datetime import UTC
from typing import Any, cast

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from ovo_server.core.config import Settings
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path

logger = logging.getLogger(__name__)

_MAX_FILE_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class WorkspaceEntry:
    """One directory entry (file or subdirectory) in a team workspace."""

    path: str
    is_dir: bool
    size: int
    modified_at: str


@dataclass(frozen=True)
class WorkspaceRead:
    """Windowed file read result (1-indexed lines, sandbox semantics)."""

    content: str | None
    start_line: int | None
    end_line: int | None
    total_lines: int | None
    next_offset: int | None
    no_lines_requested: bool
    error: str | None


# ---------------------------------------------------------------------------
# Client singleton (infrastructure, not session state).
# ---------------------------------------------------------------------------


class _ClientHolder:
    def __init__(self) -> None:
        self._client: Any = None
        self._presign_clients: dict[tuple[str, str, str, bool], Any] = {}
        self._lock = threading.Lock()

    def get(self, settings: Settings) -> Any:
        with self._lock:
            if self._client is None:
                self._client = boto3.client(
                    "s3",
                    endpoint_url=settings.s3_endpoint,
                    aws_access_key_id=settings.s3_access_key,
                    aws_secret_access_key=settings.s3_secret_key,
                    region_name=settings.s3_region,
                    config=Config(
                        signature_version="s3v4",
                        s3={"addressing_style": "path" if settings.s3_force_path_style else "auto"},
                        retries={"max_attempts": 3, "mode": "standard"},
                    ),
                )
                logger.info("S3 client built for %s", settings.s3_endpoint)
            return self._client

    def get_presign(self, settings: Settings) -> Any:
        endpoint = settings.s3_public_endpoint or settings.s3_endpoint
        key = (
            endpoint,
            settings.s3_access_key,
            settings.s3_region,
            bool(settings.s3_force_path_style),
        )
        with self._lock:
            client = self._presign_clients.get(key)
            if client is None:
                client = boto3.client(
                    "s3",
                    endpoint_url=endpoint,
                    aws_access_key_id=settings.s3_access_key,
                    aws_secret_access_key=settings.s3_secret_key,
                    region_name=settings.s3_region,
                    config=Config(
                        signature_version="s3v4",
                        s3={
                            "addressing_style": "path"
                            if settings.s3_force_path_style
                            else "virtual"
                        },
                    ),
                )
                self._presign_clients[key] = client
            return client

    def reset(self) -> None:
        with self._lock:
            self._client = None
            self._presign_clients.clear()


_holder = _ClientHolder()


def reset_s3_client() -> None:
    """Test seam: drop the process-wide client."""
    _holder.reset()


def _team_prefix(team_id: str) -> str:
    return f"workspaces/{team_id}/"


def _object_key(team_id: str, relative_path: str) -> str:
    return _object_key_for_prefix(_team_prefix(team_id), relative_path)


def _normalize_root_prefix(root_prefix: str) -> str:
    """Normalize an arbitrary S3 key root: strip slashes, ensure trailing ``/``.

    ``"workspaces/abc"`` -> ``"workspaces/abc/"``; an empty root stays empty
    (bucket-relative keys). This is the ONLY place prefixes are massaged, so
    per-workspace helpers can never double-slash or miss a separator.
    """
    cleaned = root_prefix.strip().strip("/")
    if not cleaned:
        return ""
    return f"{cleaned}/"


def _object_key_for_prefix(root_prefix: str, relative_path: str) -> str:
    normalized = normalize_relative_path(relative_path)
    base = _normalize_root_prefix(root_prefix)
    if normalized == ".":
        return base
    return f"{base}{normalized}"


async def ensure_bucket(settings: Settings) -> None:
    """Idempotently create the workspace bucket (safe on every replica/test run)."""
    client = _holder.get(settings)

    def _ensure() -> None:
        try:
            client.head_bucket(Bucket=settings.s3_bucket)
            return
        except ClientError:
            pass
        try:
            client.create_bucket(Bucket=settings.s3_bucket)
            logger.info("Created S3 bucket %s", settings.s3_bucket)
        except ClientError as exc:
            # Concurrent creators race; "already exists" means success.
            if "AlreadyExists" in str(exc) or "BucketAlreadyExists" in str(exc):
                return
            raise

    await asyncio.to_thread(_ensure)


# ---------------------------------------------------------------------------
# Directory listing — empty path normalizes to the root.
# ---------------------------------------------------------------------------


async def list_prefix(
    settings: Settings, root_prefix: str, path: str | None
) -> list[WorkspaceEntry]:
    """List one directory level under ANY S3 root prefix (empty path -> root)."""
    try:
        normalized = normalize_relative_path(path)
    except PathEscapeError as exc:
        raise exc

    base = _normalize_root_prefix(root_prefix)
    prefix = base if normalized == "." else f"{base}{normalized}/"
    client = _holder.get(settings)

    def _list() -> list[WorkspaceEntry]:
        response = client.list_objects_v2(
            Bucket=settings.s3_bucket,
            Prefix=prefix,
            Delimiter="/",
            MaxKeys=1000,
        )
        entries: list[WorkspaceEntry] = []
        for common in response.get("CommonPrefixes") or []:
            full: str = common.get("Prefix", "")
            name = full[len(prefix):].rstrip("/")
            if name:
                entries.append(
                    WorkspaceEntry(path=name, is_dir=True, size=0, modified_at="")
                )
        for obj in response.get("Contents") or []:
            key: str = obj.get("Key", "")
            name = key[len(prefix):]
            if not name or name.endswith("/"):  # skip the prefix placeholder object
                continue
            modified = obj.get("LastModified")
            entries.append(
                WorkspaceEntry(
                    path=name,
                    is_dir=False,
                    size=int(obj.get("Size", 0)),
                    modified_at=modified.astimezone(UTC).isoformat() if modified else "",
                )
            )
        entries.sort(key=lambda e: (not e.is_dir, e.path))
        return entries

    try:
        return await asyncio.to_thread(_list)
    except ClientError as exc:
        if _is_no_such_bucket(exc):
            return []
        raise


async def list_directory(
    settings: Settings, team_id: str, path: str | None
) -> list[WorkspaceEntry]:
    """List one directory level; ``""`` / ``None`` / ``"/"`` list the team root."""
    return await list_prefix(settings, _team_prefix(team_id), path)


def _is_no_such_bucket(exc: ClientError) -> bool:
    code = exc.response.get("Error", {}).get("Code", "")
    return code in ("NoSuchBucket", "404")


# ---------------------------------------------------------------------------
# Read / write / delete — prefix-generic cores with team-specific wrappers.
# ---------------------------------------------------------------------------


async def read_prefix_file(
    settings: Settings, root_prefix: str, path: str, offset: int = 0, limit: int = 2000
) -> WorkspaceRead:
    """Windowed read under ANY root prefix (same semantics as the sandbox)."""
    key = _object_key_for_prefix(root_prefix, path)
    client = _holder.get(settings)

    def _read() -> bytes:
        response = client.get_object(Bucket=settings.s3_bucket, Key=key)
        return cast(bytes, response["Body"].read())

    try:
        raw = await asyncio.to_thread(_read)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NoSuchBody"):
            return WorkspaceRead(
                content=None,
                start_line=None,
                end_line=None,
                total_lines=None,
                next_offset=None,
                no_lines_requested=False,
                error="file_not_found",
            )
        raise

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)

    if limit == 0:
        return WorkspaceRead(
            content=None,
            start_line=None,
            end_line=None,
            total_lines=None,
            next_offset=None,
            no_lines_requested=True,
            error=None,
        )

    selected = lines[offset : offset + limit]
    if not selected:
        return WorkspaceRead(
            content=None,
            start_line=None,
            end_line=None,
            total_lines=None,
            next_offset=None,
            no_lines_requested=False,
            error=None,
        )

    return WorkspaceRead(
        content="\n".join(selected),
        start_line=offset + 1,
        end_line=offset + len(selected),
        total_lines=total,
        next_offset=offset + len(selected) if offset + len(selected) < total else None,
        no_lines_requested=False,
        error=None,
    )


async def read_file(
    settings: Settings, team_id: str, path: str, offset: int = 0, limit: int = 2000
) -> WorkspaceRead:
    """Windowed read with the same semantics as the sandbox backend."""
    return await read_prefix_file(settings, _team_prefix(team_id), path, offset, limit)


async def read_prefix_bytes(
    settings: Settings, root_prefix: str, path: str
) -> tuple[bytes | None, str | None]:
    """Read raw file bytes under ANY root prefix; returns ``(content, error)``."""
    key = _object_key_for_prefix(root_prefix, path)
    client = _holder.get(settings)

    def _read() -> bytes:
        response = client.get_object(Bucket=settings.s3_bucket, Key=key)
        return cast(bytes, response["Body"].read())

    try:
        raw = await asyncio.to_thread(_read)
        return raw, None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NoSuchBody"):
            return None, "file_not_found"
        return None, f"s3_error: {code}"


async def read_bytes(
    settings: Settings, team_id: str, path: str
) -> tuple[bytes | None, str | None]:
    """Read raw file bytes from S3; returns ``(content, error)``."""
    return await read_prefix_bytes(settings, _team_prefix(team_id), path)


async def write_prefix_bytes(
    settings: Settings, root_prefix: str, path: str, data: bytes
) -> str | None:
    """Write raw bytes under ANY root prefix without UTF-8 re-encoding."""
    normalized = normalize_relative_path(path)
    if normalized == ".":
        return "is_directory"
    key = f"{_normalize_root_prefix(root_prefix)}{normalized}"
    client = _holder.get(settings)
    body = data[:_MAX_FILE_BYTES]

    def _write() -> None:
        client.put_object(Bucket=settings.s3_bucket, Key=key, Body=body)

    try:
        await asyncio.to_thread(_write)
        return None
    except ClientError as exc:
        return f"s3_error: {exc.response.get('Error', {}).get('Code', 'unknown')}"


async def write_bytes(
    settings: Settings, team_id: str, path: str, data: bytes
) -> str | None:
    """Write raw bytes to S3 without UTF-8 re-encoding."""
    return await write_prefix_bytes(settings, _team_prefix(team_id), path, data)


async def write_prefix_file(
    settings: Settings, root_prefix: str, path: str, content: str
) -> str | None:
    """Write a UTF-8 file under ANY root prefix; error string on failure."""
    return await write_prefix_bytes(settings, root_prefix, path, content.encode("utf-8"))


async def write_file(settings: Settings, team_id: str, path: str, content: str) -> str | None:
    """Write a UTF-8 file; returns an error string on failure, None on success."""
    return await write_prefix_file(settings, _team_prefix(team_id), path, content)


async def hydrate_prefix_from_s3(
    settings: Settings,
    s3_prefix: str,
    local_dir: str,
    *,
    max_files: int = 100,
    max_total_bytes: int = 20 * 1024 * 1024,
) -> dict[str, tuple[int, int]]:
    """Copy S3 objects under ``s3_prefix`` into ``local_dir`` before sandbox execution.

    Returns a snapshot ``{relative_path: (size, mtime_ns)}`` so only files
    created or modified during execution are pushed back to S3.
    """
    from pathlib import Path

    root = Path(local_dir)
    prefix = s3_prefix.strip().lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix = f"{prefix}/"
    client = _holder.get(settings)

    def _hydrate() -> dict[str, tuple[int, int]]:
        snapshot: dict[str, tuple[int, int]] = {}
        total_bytes = 0
        continuation = None
        while len(snapshot) < max_files and total_bytes < max_total_bytes:
            kwargs: dict[str, Any] = {
                "Bucket": settings.s3_bucket,
                "Prefix": prefix,
                "MaxKeys": min(1000, max_files - len(snapshot)),
            }
            if continuation:
                kwargs["ContinuationToken"] = continuation
            response = client.list_objects_v2(**kwargs)
            for obj in response.get("Contents") or []:
                key: str = obj.get("Key", "")
                relative = key[len(prefix) :]
                if not relative or relative.endswith("/"):
                    continue
                size = int(obj.get("Size", 0))
                if total_bytes + size > max_total_bytes:
                    continue
                try:
                    normalized = normalize_relative_path(relative)
                except PathEscapeError:
                    continue
                if normalized == ".":
                    continue
                target = (root / normalized).resolve()
                if not target.is_relative_to(root.resolve()):
                    continue
                raw = cast(
                    bytes,
                    client.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read(),
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                stat = target.stat()
                snapshot[normalized] = (stat.st_size, stat.st_mtime_ns)
                total_bytes += len(raw)
                if len(snapshot) >= max_files:
                    break
            if not response.get("IsTruncated"):
                break
            continuation = response.get("NextContinuationToken")
            if not continuation:
                break
        return snapshot

    try:
        return await asyncio.to_thread(_hydrate)
    except ClientError as exc:
        if _is_no_such_bucket(exc):
            return {}
        raise


async def hydrate_workspace_from_s3(
    settings: Settings,
    team_id: str,
    local_dir: str,
    *,
    max_files: int = 100,
    max_total_bytes: int = 20 * 1024 * 1024,
) -> dict[str, tuple[int, int]]:
    """Copy team S3 workspace files into ``local_dir`` before sandbox execution."""
    return await hydrate_prefix_from_s3(
        settings,
        _team_prefix(team_id),
        local_dir,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
    )


async def delete_prefix_file(settings: Settings, root_prefix: str, path: str) -> str | None:
    """Delete a file under ANY root prefix; error string when missing."""
    key = _object_key_for_prefix(root_prefix, path)
    client = _holder.get(settings)

    def _delete() -> None:
        client.delete_object(Bucket=settings.s3_bucket, Key=key)

    try:
        await asyncio.to_thread(_delete)
        return None
    except ClientError as exc:
        return f"s3_error: {exc.response.get('Error', {}).get('Code', 'unknown')}"


def _list_all_keys_under(client: Any, bucket: str, prefix: str) -> list[str]:
    """Return every object key under ``prefix`` (handles S3 pagination)."""
    keys: list[str] = []
    continuation: str | None = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
        if continuation:
            kwargs["ContinuationToken"] = continuation
        response = client.list_objects_v2(**kwargs)
        for obj in response.get("Contents") or []:
            key = obj.get("Key")
            if isinstance(key, str) and key:
                keys.append(key)
        if not response.get("IsTruncated"):
            break
        next_token = response.get("NextContinuationToken")
        if not isinstance(next_token, str) or not next_token:
            break
        continuation = next_token
    return keys


async def create_prefix_folder(
    settings: Settings, root_prefix: str, path: str
) -> str | None:
    """Create a 0-byte folder placeholder object at ``{base}{normalized}/``."""
    normalized = normalize_relative_path(path)
    if normalized == ".":
        raise ValueError("cannot create root folder")
    base = _normalize_root_prefix(root_prefix)
    key = f"{base}{normalized}/"
    client = _holder.get(settings)

    def _mkdir() -> None:
        client.put_object(Bucket=settings.s3_bucket, Key=key, Body=b"")

    try:
        await ensure_bucket(settings)
        await asyncio.to_thread(_mkdir)
        return None
    except ClientError as exc:
        return f"s3_error: {exc.response.get('Error', {}).get('Code', 'unknown')}"


def _resolve_transfer_keys(
    client: Any, bucket: str, root_prefix: str, src_path: str, dst_path: str
) -> tuple[list[tuple[str, str]], list[str]]:
    """Validate src/dst and return ``(copy_pairs, source_keys)``."""
    src = normalize_relative_path(src_path)
    dst = normalize_relative_path(dst_path)
    if src == "." or dst == "." or dst == src or dst.startswith(f"{src}/"):
        raise ValueError("invalid destination path")

    base = _normalize_root_prefix(root_prefix)
    file_key = f"{base}{src}"
    dst_key = f"{base}{dst}"

    try:
        client.head_object(Bucket=bucket, Key=file_key)
        return [(file_key, dst_key)], [file_key]
    except ClientError:
        pass

    folder_prefix = f"{base}{src}/"
    folder_keys = _list_all_keys_under(client, bucket, folder_prefix)
    if not folder_keys:
        raise FileNotFoundError(f"source path not found: {src}")
    pairs = [
        (key, f"{base}{dst}/{key[len(folder_prefix):]}")
        for key in folder_keys
    ]
    return pairs, folder_keys


async def copy_prefix_path(
    settings: Settings, root_prefix: str, src_path: str, dst_path: str
) -> str | None:
    """Copy a file OR recursive folder within ``root_prefix``."""
    client = _holder.get(settings)

    def _copy() -> None:
        pairs, _sources = _resolve_transfer_keys(
            client, settings.s3_bucket, root_prefix, src_path, dst_path
        )
        for src_key, dst_key in pairs:
            client.copy_object(
                Bucket=settings.s3_bucket,
                Key=dst_key,
                CopySource={"Bucket": settings.s3_bucket, "Key": src_key},
            )

    try:
        await asyncio.to_thread(_copy)
        return None
    except (FileNotFoundError, ValueError, PathEscapeError):
        raise
    except ClientError as exc:
        return f"s3_error: {exc.response.get('Error', {}).get('Code', 'unknown')}"


async def move_prefix_path(
    settings: Settings, root_prefix: str, src_path: str, dst_path: str
) -> str | None:
    """Move/rename a file OR recursive folder (copy everything, then delete source)."""
    client = _holder.get(settings)

    def _move() -> None:
        pairs, sources = _resolve_transfer_keys(
            client, settings.s3_bucket, root_prefix, src_path, dst_path
        )
        for src_key, dst_key in pairs:
            client.copy_object(
                Bucket=settings.s3_bucket,
                Key=dst_key,
                CopySource={"Bucket": settings.s3_bucket, "Key": src_key},
            )
        for i in range(0, len(sources), 1000):
            batch = [{"Key": key} for key in sources[i : i + 1000]]
            client.delete_objects(Bucket=settings.s3_bucket, Delete={"Objects": batch})

    try:
        await asyncio.to_thread(_move)
        return None
    except (FileNotFoundError, ValueError, PathEscapeError):
        raise
    except ClientError as exc:
        return f"s3_error: {exc.response.get('Error', {}).get('Code', 'unknown')}"


async def delete_file(settings: Settings, team_id: str, path: str) -> str | None:
    """Delete a file; returns an error string when missing, None on success."""
    return await delete_prefix_file(settings, _team_prefix(team_id), path)


async def prefix_file_exists(settings: Settings, root_prefix: str, path: str) -> bool:
    """True when ``path`` exists as an object under ANY root prefix."""
    key = _object_key_for_prefix(root_prefix, path)
    client = _holder.get(settings)

    def _exists() -> bool:
        client.head_object(Bucket=settings.s3_bucket, Key=key)
        return True

    try:
        return await asyncio.to_thread(_exists)
    except ClientError:
        return False


async def file_exists(settings: Settings, team_id: str, path: str) -> bool:
    return await prefix_file_exists(settings, _team_prefix(team_id), path)


def generate_presigned_url(
    settings: Settings,
    team_id: str,
    path: str,
    *,
    method: str = "get_object",
    expires_in: int = 300,
) -> str:
    """Generate a short-lived presigned S3 URL for binary transfer without LLM context."""
    if method not in ("get_object", "put_object"):
        raise ValueError("method must be 'get_object' or 'put_object'")
    key = _object_key(team_id, path)
    client = _holder.get_presign(settings)
    url: str = client.generate_presigned_url(
        ClientMethod=method,
        Params={"Bucket": settings.s3_bucket, "Key": key},
        ExpiresIn=expires_in,
    )
    return url


async def agenerate_presigned_url(
    settings: Settings,
    team_id: str,
    path: str,
    *,
    method: str = "get_object",
    expires_in: int = 300,
) -> str:
    """Non-blocking wrapper around :func:`generate_presigned_url`."""
    return await asyncio.to_thread(
        generate_presigned_url,
        settings,
        team_id,
        path,
        method=method,
        expires_in=expires_in,
    )


async def sync_workspace_to_s3(
    settings: Settings,
    team_id: str,
    local_dir: str,
    *,
    before_snapshot: dict[str, tuple[int, int]] | None = None,
) -> int:
    """Upload new or modified files under ``local_dir`` into S3 (binary-safe)."""
    from pathlib import Path

    root = Path(local_dir)
    real_root = root.resolve()
    uploaded = 0
    for candidate in sorted(root.rglob("*")):
        if candidate.is_symlink():
            logger.warning("skipping symlink during workspace sync: %s", candidate)
            continue
        if any(
            parent.is_symlink()
            for parent in candidate.parents
            if parent != root and root in parent.parents
        ):
            logger.warning("skipping path under symlink directory during sync: %s", candidate)
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_relative_to(real_root):
            logger.warning("skipping path escaping workspace root: %s", candidate)
            continue
        if not resolved.is_file():
            continue
        relative = str(candidate.relative_to(root))
        if before_snapshot is not None:
            stat = resolved.stat()
            prev = before_snapshot.get(relative)
            if prev is not None and prev == (stat.st_size, stat.st_mtime_ns):
                continue
        error = await write_bytes(settings, team_id, relative, resolved.read_bytes())
        if error is None:
            uploaded += 1
    return uploaded


# ---------------------------------------------------------------------------
# Glob / grep over the workspace (used by the CompositeBackend default route).
# ---------------------------------------------------------------------------


async def glob_workspace(
    settings: Settings, team_id: str, pattern: str, path: str | None = None
) -> tuple[list[WorkspaceEntry], bool]:
    """Recursive glob (``fnmatch`` on relative paths); returns ``(matches, truncated)``."""
    import fnmatch

    normalized = normalize_relative_path(path)
    prefix = _team_prefix(team_id) if normalized == "." else f"{_team_prefix(team_id)}{normalized}/"
    client = _holder.get(settings)

    def _glob() -> tuple[list[WorkspaceEntry], bool]:
        matches: list[WorkspaceEntry] = []
        truncated = False
        continuation = None
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": settings.s3_bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if continuation:
                kwargs["ContinuationToken"] = continuation
            response = client.list_objects_v2(**kwargs)
            contents = response.get("Contents") or []
            for idx, obj in enumerate(contents):
                key: str = obj.get("Key", "")
                relative = key[len(prefix):]
                if not relative or relative.endswith("/"):
                    continue
                if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(
                    relative.rsplit("/", 1)[-1], pattern
                ):
                    matches.append(
                        WorkspaceEntry(
                            path=relative,
                            is_dir=False,
                            size=int(obj.get("Size", 0)),
                            modified_at="",
                        )
                    )
                if len(matches) >= 500:
                    has_more_in_page = idx + 1 < len(contents)
                    truncated = bool(response.get("IsTruncated")) or has_more_in_page
                    return matches, truncated
            if not response.get("IsTruncated"):
                return matches, truncated
            continuation = response.get("NextContinuationToken")
            if not continuation:
                return matches, truncated

    try:
        return await asyncio.to_thread(_glob)
    except ClientError as exc:
        if _is_no_such_bucket(exc):
            return [], False
        raise


async def grep_workspace(
    settings: Settings,
    team_id: str,
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    max_count: int = 200,
    ignore_case: bool = False,
) -> list[dict[str, Any]]:
    """Regex search over workspace files; returns GrepMatch-shaped dicts."""
    import fnmatch
    import re

    if len(pattern) > 512:
        return []
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error:
        return []

    normalized = normalize_relative_path(path)
    prefix = _team_prefix(team_id) if normalized == "." else f"{_team_prefix(team_id)}{normalized}/"
    client = _holder.get(settings)

    def _grep() -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        keys: list[str] = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(
            Bucket=settings.s3_bucket,
            Prefix=prefix,
            PaginationConfig={"PageSize": 1000},
        ):
            for obj in page.get("Contents") or []:
                key: str = obj.get("Key", "")
                relative = key[len(prefix):]
                if not relative or relative.endswith("/"):
                    continue
                if glob and not fnmatch.fnmatch(relative, glob):
                    continue
                keys.append(key)
                if len(keys) >= 200:
                    break
            if len(keys) >= 200:
                break

        for key in keys:
            if len(matches) >= max_count:
                break
            body = client.get_object(Bucket=settings.s3_bucket, Key=key)
            text = body["Body"].read().decode("utf-8", errors="replace")
            relative = key[len(prefix):]
            for line_no, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append({"path": relative, "line": line_no, "text": line})
                    if len(matches) >= max_count:
                        break
        return matches

    try:
        return await asyncio.to_thread(_grep)
    except ClientError as exc:
        if _is_no_such_bucket(exc):
            return []
        raise
