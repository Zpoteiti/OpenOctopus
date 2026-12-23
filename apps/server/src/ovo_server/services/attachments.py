"""Unified attachment storage (/workspace/attachments/...) and multimodal message builder.

Every Web upload and IM channel attachment is saved to S3 under
``attachments/{YYYYMMDD}/{uuid8}_{safe_name}``. Non-VLM models then rely on
DeepAgents' official ``UnsupportedContentMiddleware`` to strip ``image_url``
content blocks while keeping the text summary carrying the exact ``/workspace/...``
paths so the agent can still inspect or parse them with tools.
"""

from __future__ import annotations

import base64
import mimetypes
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace
from ovo_server.services.file_paths import PathEscapeError, normalize_relative_path

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class AttachmentTooLargeError(ValueError):
    """Uploaded payload exceeds ``settings.attachment_max_bytes``."""


@dataclass(frozen=True)
class StoredAttachment:
    path: str  # "/workspace/attachments/..."
    relative_path: str  # "attachments/..."
    filename: str
    content_type: str
    size_bytes: int
    is_image: bool
    is_pdf: bool


def sanitize_filename(name: str) -> str:
    cleaned = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = _SAFE_NAME_RE.sub("_", cleaned).strip("._")
    return (cleaned or "file")[:120]


def guess_content_type(filename: str, provided: str | None = None) -> str:
    if provided and provided != "application/octet-stream":
        return provided.split(";", 1)[0].strip().lower()
    guessed, _enc = mimetypes.guess_type(filename)
    return (guessed or "application/octet-stream").lower()


async def store_attachment(
    settings: Settings,
    *,
    team_id: uuid.UUID | str,
    filename: str,
    data: bytes,
    content_type: str | None = None,
) -> StoredAttachment:
    if len(data) > settings.attachment_max_bytes:
        raise AttachmentTooLargeError(
            f"attachment exceeds max size ({settings.attachment_max_bytes} bytes)"
        )
    safe_name = sanitize_filename(filename)
    day = datetime.now(UTC).strftime("%Y%m%d")
    rel_path = f"attachments/{day}/{uuid.uuid4().hex[:8]}_{safe_name}"
    mime = guess_content_type(safe_name, content_type)
    err = await cloud_workspace.write_bytes(settings, str(team_id), rel_path, data)
    if err is not None:
        raise RuntimeError(f"failed to store attachment: {err}")
    return StoredAttachment(
        path=f"/workspace/{rel_path}",
        relative_path=rel_path,
        filename=safe_name,
        content_type=mime,
        size_bytes=len(data),
        is_image=mime.startswith("image/"),
        is_pdf=mime == "application/pdf",
    )


def _strip_cloud_prefix(path: str) -> str:
    cleaned = path.strip()
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    elif cleaned == "/workspace":
        cleaned = ""
    return normalize_relative_path(cleaned)


async def build_multimodal_content(
    text: str,
    attachment_paths: list[str],
    settings: Settings,
    team_id: uuid.UUID | str,
) -> str | list[dict[str, Any]]:
    """Return plain ``text`` when no attachments exist; else multimodal parts.

    Always includes a text block listing every ``/workspace/attachments/...`` path
    (mime + size) so even after ``UnsupportedContentMiddleware`` strips images
    for non-VLM models, the agent knows the exact persisted paths.
    """
    if not attachment_paths:
        return text

    notes: list[str] = ["[Attached files saved in cloud workspace:]"]
    image_blocks: list[dict[str, Any]] = []

    for raw_path in attachment_paths:
        try:
            rel = _strip_cloud_prefix(raw_path)
        except PathEscapeError:
            notes.append(f"- (skipped invalid path: {raw_path})")
            continue
        raw_bytes, err = await cloud_workspace.read_bytes(settings, str(team_id), rel)
        display_path = f"/workspace/{rel}"
        if err is not None or raw_bytes is None:
            notes.append(f"- {display_path} (unavailable: {err or 'missing'})")
            continue
        mime = guess_content_type(rel)
        notes.append(f"- {display_path} ({mime}, {len(raw_bytes)} bytes)")
        if mime.startswith("image/") and len(raw_bytes) <= 10 * 1024 * 1024:
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            image_blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                }
            )

    combined_text = f"{text}\n\n" + "\n".join(notes) if text else "\n".join(notes)
    if not image_blocks:
        return combined_text
    return [{"type": "text", "text": combined_text}, *image_blocks]
