"""Pure-async S3 client using httpx + AWS SigV4 (zero threads, zero MinIO/urllib3)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import quote, urlsplit

import httpx

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_RETRY_STATUSES = frozenset({500, 502, 503, 504})
_REQUEST_ATTEMPTS = 3
_DELETE_BATCH_MAX_KEYS = 1000


class S3Error(Exception):
    """Normalized S3 protocol error (never carries secrets or auth headers)."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class S3ObjectInfo:
    object_name: str
    size: int
    etag: str
    modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class S3ListEntry:
    object_name: str
    size: int | None
    is_directory: bool
    etag: str | None = None
    modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class S3ListPage:
    items: tuple[S3ListEntry, ...]
    is_truncated: bool
    next_continuation_token: str | None = None


class AsyncS3Backend(Protocol):
    async def bucket_exists(self, bucket: str) -> bool: ...

    async def create_bucket(self, bucket: str) -> None: ...

    async def stat_object(self, bucket: str, object_name: str) -> S3ObjectInfo: ...

    async def open_get_stream(
        self,
        bucket: str,
        object_name: str,
        *,
        offset: int = 0,
        length: int = 0,
    ) -> httpx.Response: ...

    async def put_object(
        self,
        bucket: str,
        object_name: str,
        data: bytes,
    ) -> S3ObjectInfo: ...

    async def create_multipart_upload(self, bucket: str, object_name: str) -> str: ...

    async def upload_part(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
        part_number: int,
        data: bytes,
    ) -> str: ...

    async def complete_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
        parts: Sequence[tuple[int, str]],
        total_size: int,
    ) -> S3ObjectInfo: ...

    async def abort_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
    ) -> None: ...

    async def copy_object(
        self,
        bucket: str,
        destination_name: str,
        source_bucket: str,
        source_name: str,
        *,
        size: int,
    ) -> S3ObjectInfo: ...

    async def delete_object(self, bucket: str, object_name: str) -> None: ...

    async def delete_objects(self, bucket: str, object_names: Sequence[str]) -> None: ...

    async def list_objects_v2(
        self,
        bucket: str,
        *,
        prefix: str,
        delimiter: str | None = None,
        start_after: str | None = None,
        max_keys: int = 1000,
    ) -> S3ListPage: ...

    async def aclose(self) -> None: ...


class AsyncS3Client:
    """Minimal, strict, pure-async path-style S3 client signed with AWS SigV4."""

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        max_connections: int = 32,
        connect_timeout: float = 5.0,
        read_timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._origin, self._host = parse_s3_endpoint(endpoint)
        self._access_key = access_key
        self._secret_key = secret_key
        self._region = region
        self._max_connections = max_connections
        if transport is None:
            transport = httpx.AsyncHTTPTransport(
                limits=httpx.Limits(
                    max_connections=max_connections,
                    max_keepalive_connections=max_connections,
                    keepalive_expiry=30.0,
                )
            )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    @property
    def max_connections(self) -> int:
        return self._max_connections

    async def bucket_exists(self, bucket: str) -> bool:
        response = await self._request("HEAD", bucket=bucket)
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        raise _response_error(response)

    async def create_bucket(self, bucket: str) -> None:
        response = await self._request("PUT", bucket=bucket)
        if response.status_code in {200, 204}:
            return
        if response.status_code == 409:
            code, _ = _parse_error_xml(response.content)
            if code in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                return
        raise _response_error(response)

    async def stat_object(self, bucket: str, object_name: str) -> S3ObjectInfo:
        response = await self._request("HEAD", bucket=bucket, object_name=object_name)
        if response.status_code == 404:
            raise S3Error("Object not found", code="NoSuchKey", status_code=404)
        if response.status_code != 200:
            raise _response_error(response)
        size = _parse_content_length(response.headers)
        etag = _parse_etag(response.headers.get("etag"))
        modified = _parse_http_datetime(response.headers.get("last-modified"))
        return S3ObjectInfo(
            object_name=object_name,
            size=size,
            etag=etag,
            modified=modified,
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
        headers: dict[str, str] = {"accept-encoding": "identity"}
        if ranged:
            last_byte = offset + length - 1
            headers["range"] = f"bytes={offset}-{last_byte}"
        response = await self._send_streaming(
            "GET",
            bucket=bucket,
            object_name=object_name,
            headers=headers,
        )
        expected_status = 206 if ranged else 200
        if response.status_code == expected_status:
            return response
        # Empty 0-byte objects return 416 on Range: bytes=0-N (with or without Content-Range);
        # re-issue an unranged GET and accept only an empty 200 response.
        if ranged and offset == 0 and response.status_code == 416:
            await _close_response_cancellation_safe(response)
            fallback = await self._send_streaming(
                "GET",
                bucket=bucket,
                object_name=object_name,
                headers={"accept-encoding": "identity"},
            )
            if fallback.status_code == 200 and fallback.headers.get("content-length") == "0":
                return fallback
            status = fallback.status_code
            await _close_response_cancellation_safe(fallback)
            raise _status_error(status if status != 200 else 416)
        status = response.status_code
        await _close_response_cancellation_safe(response)
        raise _status_error(status)

    async def put_object(
        self,
        bucket: str,
        object_name: str,
        data: bytes,
    ) -> S3ObjectInfo:
        response = await self._request(
            "PUT",
            bucket=bucket,
            object_name=object_name,
            body=data,
            headers={"content-type": "application/octet-stream"},
        )
        if response.status_code not in {200, 201}:
            raise _response_error(response)
        etag = _parse_etag(response.headers.get("etag"))
        return S3ObjectInfo(
            object_name=object_name,
            size=len(data),
            etag=etag,
            modified=None,
        )

    async def create_multipart_upload(self, bucket: str, object_name: str) -> str:
        response = await self._request(
            "POST",
            bucket=bucket,
            object_name=object_name,
            query=(("uploads", ""),),
            headers={"content-type": "application/octet-stream"},
        )
        if response.status_code != 200:
            raise _response_error(response)
        root = _parse_xml_root(response.content)
        upload_id = _find_text(root, "UploadId")
        if not upload_id:
            raise S3Error("Multipart upload response missing UploadId")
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
        response = await self._request(
            "PUT",
            bucket=bucket,
            object_name=object_name,
            query=(("partNumber", str(part_number)), ("uploadId", upload_id)),
            body=data,
        )
        if response.status_code != 200:
            raise _response_error(response)
        return _parse_etag(response.headers.get("etag"))

    async def complete_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
        parts: Sequence[tuple[int, str]],
        total_size: int,
    ) -> S3ObjectInfo:
        root_elem = ET.Element("CompleteMultipartUpload")
        for part_number, etag in parts:
            part_elem = ET.SubElement(root_elem, "Part")
            ET.SubElement(part_elem, "PartNumber").text = str(part_number)
            ET.SubElement(part_elem, "ETag").text = f'"{etag.strip(chr(34))}"'
        body = ET.tostring(root_elem, encoding="utf-8", xml_declaration=True)
        response = await self._request(
            "POST",
            bucket=bucket,
            object_name=object_name,
            query=(("uploadId", upload_id),),
            body=body,
            headers={"content-type": "application/xml"},
        )
        if response.status_code != 200:
            raise _response_error(response)
        root = _parse_xml_root(response.content)
        if _strip_ns(root.tag) == "Error":
            code = _find_text(root, "Code")
            message = _find_text(root, "Message") or "CompleteMultipartUpload failed"
            raise S3Error(message, code=code, status_code=500)
        etag = _parse_etag(_find_text(root, "ETag") or response.headers.get("etag"))
        return S3ObjectInfo(
            object_name=object_name,
            size=total_size,
            etag=etag,
            modified=None,
        )

    async def abort_multipart_upload(
        self,
        bucket: str,
        object_name: str,
        *,
        upload_id: str,
    ) -> None:
        response = await self._request(
            "DELETE",
            bucket=bucket,
            object_name=object_name,
            query=(("uploadId", upload_id),),
        )
        if response.status_code in {200, 204, 404}:
            return
        raise _response_error(response)

    async def copy_object(
        self,
        bucket: str,
        destination_name: str,
        source_bucket: str,
        source_name: str,
        *,
        size: int,
    ) -> S3ObjectInfo:
        copy_source = (
            f"/{quote(source_bucket, safe='-_.~')}/{quote(source_name, safe='/-_.~')}"
        )
        response = await self._request(
            "PUT",
            bucket=bucket,
            object_name=destination_name,
            headers={"x-amz-copy-source": copy_source},
        )
        if response.status_code != 200:
            raise _response_error(response)
        root = _parse_xml_root(response.content)
        if _strip_ns(root.tag) == "Error":
            code = _find_text(root, "Code")
            message = _find_text(root, "Message") or "CopyObject failed"
            raise S3Error(message, code=code, status_code=500)
        etag = _parse_etag(_find_text(root, "ETag") or response.headers.get("etag"))
        return S3ObjectInfo(
            object_name=destination_name,
            size=size,
            etag=etag,
            modified=None,
        )

    async def delete_object(self, bucket: str, object_name: str) -> None:
        response = await self._request("DELETE", bucket=bucket, object_name=object_name)
        if response.status_code in {200, 204, 404}:
            return
        raise _response_error(response)

    async def delete_objects(self, bucket: str, object_names: Sequence[str]) -> None:
        keys = [name for name in object_names if name]
        if not keys:
            return
        for start in range(0, len(keys), _DELETE_BATCH_MAX_KEYS):
            chunk = keys[start : start + _DELETE_BATCH_MAX_KEYS]
            root_elem = ET.Element("Delete")
            ET.SubElement(root_elem, "Quiet").text = "true"
            for key in chunk:
                obj_elem = ET.SubElement(root_elem, "Object")
                ET.SubElement(obj_elem, "Key").text = key
            body = ET.tostring(root_elem, encoding="utf-8", xml_declaration=True)
            content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
            response = await self._request(
                "POST",
                bucket=bucket,
                query=(("delete", ""),),
                body=body,
                headers={
                    "content-type": "application/xml",
                    "content-md5": content_md5,
                },
            )
            if response.status_code != 200:
                raise _response_error(response)
            if response.content.strip():
                root = _parse_xml_root(response.content)
                for err_elem in _iter_children(root, "Error"):
                    code = _find_text(err_elem, "Code")
                    if code in {"NoSuchKey", "NoSuchObject"}:
                        continue
                    message = _find_text(err_elem, "Message") or "Batch delete failed"
                    raise S3Error(message, code=code, status_code=500)

    async def list_objects_v2(
        self,
        bucket: str,
        *,
        prefix: str,
        delimiter: str | None = None,
        start_after: str | None = None,
        max_keys: int = 1000,
    ) -> S3ListPage:
        query: list[tuple[str, str]] = [
            ("list-type", "2"),
            ("max-keys", str(max_keys)),
            ("prefix", prefix),
        ]
        if delimiter is not None:
            query.append(("delimiter", delimiter))
        if start_after is not None:
            query.append(("start-after", start_after))
        response = await self._request("GET", bucket=bucket, query=tuple(query))
        if response.status_code != 200:
            raise _response_error(response)
        root = _parse_xml_root(response.content)
        entries: list[S3ListEntry] = []
        for elem in _iter_children(root, "Contents"):
            key = _find_text(elem, "Key")
            size_text = _find_text(elem, "Size")
            etag_text = _find_text(elem, "ETag")
            modified_text = _find_text(elem, "LastModified")
            if not key or size_text is None:
                raise ValueError("object listing entry is malformed")
            size = int(size_text)
            if size < 0:
                raise ValueError("object listing size is negative")
            etag = etag_text.strip().strip('"') if etag_text else None
            modified = _parse_iso_datetime(modified_text)
            entries.append(
                S3ListEntry(
                    object_name=key,
                    size=size,
                    is_directory=False,
                    etag=etag,
                    modified=modified,
                )
            )
        for elem in _iter_children(root, "CommonPrefixes"):
            common_prefix = _find_text(elem, "Prefix")
            if not common_prefix:
                raise ValueError("object listing prefix is malformed")
            entries.append(
                S3ListEntry(
                    object_name=common_prefix,
                    size=None,
                    is_directory=True,
                )
            )
        if delimiter is not None:
            entries.sort(key=lambda entry: entry.object_name.encode("utf-8"))
        is_truncated = (_find_text(root, "IsTruncated") or "").lower() == "true"
        next_token = _find_text(root, "NextContinuationToken")
        return S3ListPage(
            items=tuple(entries),
            is_truncated=is_truncated,
            next_continuation_token=next_token,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _build_signed_request(
        self,
        method: str,
        *,
        bucket: str,
        object_name: str | None = None,
        query: Sequence[tuple[str, str]] = (),
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> httpx.Request:
        encoded_bucket = quote(bucket, safe="-_.~")
        if object_name is not None:
            encoded_key = quote(object_name, safe="/-_.~")
            canonical_uri = f"/{encoded_bucket}/{encoded_key}"
        else:
            canonical_uri = f"/{encoded_bucket}"

        encoded_query = sorted(
            (quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in query
        )
        canonical_querystring = "&".join(f"{k}={v}" for k, v in encoded_query)
        url = f"{self._origin}{canonical_uri}"
        if canonical_querystring:
            url = f"{url}?{canonical_querystring}"

        now = datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = _EMPTY_SHA256 if not body else hashlib.sha256(body).hexdigest()

        req_headers: dict[str, str] = {
            "host": self._host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if headers:
            for k, v in headers.items():
                req_headers[k.lower()] = v

        sorted_header_names = sorted(req_headers)
        canonical_headers = "".join(
            f"{name}:{' '.join(req_headers[name].strip().split())}\n"
            for name in sorted_header_names
        )
        signed_headers = ";".join(sorted_header_names)
        canonical_request = "\n".join(
            (
                method,
                canonical_uri,
                canonical_querystring,
                canonical_headers,
                signed_headers,
                payload_hash,
            )
        )
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        string_to_sign = "\n".join(
            (
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            )
        )
        signing_key = _derive_signing_key(self._secret_key, date_stamp, self._region, "s3")
        signature = hmac.new(
            signing_key,
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        req_headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self._access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return self._client.build_request(
            method,
            url,
            headers=req_headers,
            content=body if body else None,
        )

    async def _request(
        self,
        method: str,
        *,
        bucket: str,
        object_name: str | None = None,
        query: Sequence[tuple[str, str]] = (),
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        for attempt in range(_REQUEST_ATTEMPTS):
            request = self._build_signed_request(
                method,
                bucket=bucket,
                object_name=object_name,
                query=query,
                body=body,
                headers=headers,
            )
            try:
                response = await self._client.send(request, follow_redirects=False)
            except httpx.RequestError:
                if attempt + 1 == _REQUEST_ATTEMPTS:
                    raise S3Error("Object storage is unavailable", status_code=503) from None
                await asyncio.sleep(0.2 * (2**attempt))
                continue
            if response.status_code in _RETRY_STATUSES and attempt + 1 < _REQUEST_ATTEMPTS:
                await asyncio.sleep(0.2 * (2**attempt))
                continue
            return response
        raise AssertionError("unreachable S3 retry state")

    async def _send_streaming(
        self,
        method: str,
        *,
        bucket: str,
        object_name: str,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        for attempt in range(_REQUEST_ATTEMPTS):
            request = self._build_signed_request(
                method,
                bucket=bucket,
                object_name=object_name,
                headers=headers,
            )
            try:
                response = await self._client.send(
                    request,
                    stream=True,
                    follow_redirects=False,
                )
            except httpx.RequestError:
                if attempt + 1 == _REQUEST_ATTEMPTS:
                    raise S3Error("Object storage is unavailable", status_code=503) from None
                await asyncio.sleep(0.2 * (2**attempt))
                continue
            if response.status_code in _RETRY_STATUSES:
                await _close_response_cancellation_safe(response)
                if attempt + 1 == _REQUEST_ATTEMPTS:
                    raise S3Error("Object storage is unavailable", status_code=503)
                await asyncio.sleep(0.2 * (2**attempt))
                continue
            return response
        raise AssertionError("unreachable S3 streaming retry state")


def parse_s3_endpoint(endpoint: str) -> tuple[str, str]:
    """Validate an http(s) origin URL and return (origin, canonical Host header)."""
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("object storage endpoint must be an http(s) origin URL")
    default_port = 443 if parsed.scheme == "https" else 80
    hostname = parsed.hostname or ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = parsed.port
    host = hostname if (port is None or port == default_port) else f"{hostname}:{port}"
    return f"{parsed.scheme}://{parsed.netloc}", host


def _derive_signing_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = hmac.new(f"AWS4{secret_key}".encode(), date_stamp.encode("utf-8"), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml_root(body: bytes) -> ET.Element:
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise S3Error("Object storage returned malformed XML") from exc


def _find_text(element: ET.Element, local_name: str) -> str | None:
    for child in element:
        if _strip_ns(child.tag) == local_name:
            return child.text
    return None


def _iter_children(element: ET.Element, local_name: str) -> list[ET.Element]:
    return [child for child in element if _strip_ns(child.tag) == local_name]


def _parse_error_xml(body: bytes) -> tuple[str | None, str | None]:
    if not body:
        return None, None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None, None
    return _find_text(root, "Code"), _find_text(root, "Message")


def _response_error(response: httpx.Response) -> S3Error:
    code, message = _parse_error_xml(response.content)
    if code is None:
        if response.status_code == 404:
            code = "NoSuchKey"
        elif response.status_code in {401, 403}:
            code = "AccessDenied"
    return S3Error(
        message or f"Object storage returned HTTP {response.status_code}",
        code=code,
        status_code=response.status_code,
    )


def _status_error(status_code: int) -> S3Error:
    if status_code == 404:
        return S3Error("Object not found", code="NoSuchKey", status_code=404)
    if status_code in {401, 403, 429}:
        return S3Error("Object storage is unavailable", code="AccessDenied", status_code=status_code)
    if status_code in _RETRY_STATUSES:
        return S3Error("Object storage is unavailable", status_code=status_code)
    return S3Error("Object storage request failed", status_code=status_code)


def _parse_content_length(headers: httpx.Headers) -> int:
    raw = headers.get("content-length")
    if raw is None:
        raise ValueError("object response is missing a Content-Length")
    size = int(raw)
    if size < 0:
        raise ValueError("object response has an invalid Content-Length")
    return size


def _parse_etag(raw: str | None) -> str:
    if not isinstance(raw, str) or not raw.strip().strip('"'):
        raise ValueError("object response is missing an ETag")
    return raw.strip().strip('"')


def _parse_http_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


async def _close_response_cancellation_safe(response: httpx.Response) -> None:
    close_task = asyncio.create_task(response.aclose())
    cancelled = False
    while not close_task.done():
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if close_task.done():
        try:
            close_task.exception()
        except BaseException:
            pass
    if cancelled:
        raise asyncio.CancelledError


async def _ensure_bucket_cli() -> None:
    endpoint = os.environ.get("OPENOCTOPUS_OBJECT_STORAGE_ENDPOINT", "http://rustfs:9000")
    access_key = os.environ.get("OPENOCTOPUS_STORAGE_ACCESS_KEY") or os.environ["OPENOCTOPUS_OBJECT_STORAGE_ACCESS_KEY"]
    secret_key = os.environ.get("OPENOCTOPUS_STORAGE_SECRET_KEY") or os.environ["OPENOCTOPUS_OBJECT_STORAGE_SECRET_KEY"]
    bucket = os.environ.get("OPENOCTOPUS_OBJECT_STORAGE_BUCKET", "openoctopus")
    region = os.environ.get("OPENOCTOPUS_OBJECT_STORAGE_REGION", "us-east-1")
    client = AsyncS3Client(
        endpoint=endpoint,
        access_key=access_key,
        secret_key=secret_key,
        region=region,
        max_connections=2,
    )
    try:
        if not await client.bucket_exists(bucket):
            await client.create_bucket(bucket)
    finally:
        await client.aclose()


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "ensure-bucket":
        asyncio.run(_ensure_bucket_cli())
    else:
        raise SystemExit("Usage: python -m openctopus_server.workspace.s3_client ensure-bucket")
