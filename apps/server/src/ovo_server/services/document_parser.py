"""Layered cloud document parser (openpyxl for Excel, MarkItDown for Office/HTML/CSV).

No Docling / PyTorch dependency: complex Excel slicing runs directly inside
the sandbox against ``/workspace/...``.
"""

from __future__ import annotations

import asyncio
import io
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace
from ovo_server.services.file_paths import normalize_relative_path

_MAX_OUTPUT_CHARS = 16_000


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " ").replace("|", "\\|")[:120]


def _parse_excel_bytes(
    data: bytes, *, sheet: str | None = None, max_rows: int = 50
) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    try:
        names = list(wb.sheetnames)
        lines: list[str] = [f"Excel workbook — sheets ({len(names)}): {', '.join(names)}"]
        selected = [sheet] if sheet and sheet in names else names
        if sheet and sheet not in names:
            lines.append(f"(Requested sheet '{sheet}' not found; showing all sheets.)")
            selected = names

        for ws_name in selected:
            ws = wb[ws_name]
            merged = [str(rng) for rng in ws.merged_cells.ranges]
            images = getattr(ws, "_images", None) or []
            lines.append(
                f"\n### Sheet: {ws_name} "
                f"(rows={ws.max_row}, cols={ws.max_column}, images={len(images)})"
            )
            if merged:
                lines.append(f"Merged cells: {', '.join(merged[:30])}")
            rows = list(ws.iter_rows(min_row=1, max_row=max_rows + 1, values_only=True))
            if not rows:
                lines.append("(empty sheet)")
                continue
            header_idx = 0
            for idx, r in enumerate(rows):
                if any(v is not None for v in r):
                    header_idx = idx
                    break
            header = [_cell_str(c) for c in rows[header_idx]]
            lines.append("| " + " | ".join(header) + " |")
            lines.append("| " + " | ".join(["---"] * len(header)) + " |")
            data_rows = rows[header_idx + 1 : header_idx + 1 + max_rows]
            for r in data_rows:
                vals = [_cell_str(c) for c in r]
                while len(vals) < len(header):
                    vals.append("")
                lines.append("| " + " | ".join(vals[: len(header)]) + " |")
            if (ws.max_row or 0) > header_idx + 1 + len(data_rows):
                lines.append(
                    f"... truncated at {max_rows} rows (use Python `execute` with openpyxl "
                    "on `/workspace/...` for full slicing or formulas)."
                )
        return "\n".join(lines)
    finally:
        wb.close()


def _parse_markitdown_bytes(data: bytes, ext: str) -> str:
    from markitdown import MarkItDown

    suffix = ext if ext.startswith(".") else f".{ext}" if ext else ".bin"
    fd, tmp_path = tempfile.mkstemp(prefix="ovo-parse-", suffix=suffix)
    try:
        os.write(fd, data)
        os.close(fd)
        fd = -1
        md = MarkItDown()
        result = md.convert(tmp_path)
        return str(getattr(result, "text_content", "") or "")
    finally:
        import contextlib

        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


#: Extensions routed to openpyxl (Excel) inside the v2.1 rich preview.
PREVIEW_EXCEL_EXTS = frozenset({".xlsx", ".xlsm"})

#: Extensions routed to MarkItDown (Office / CSV) inside the v2.1 rich preview.
PREVIEW_OFFICE_EXTS = frozenset({".docx", ".pptx", ".doc", ".xls", ".csv"})

#: All extensions routed through ``preview_office_markdown`` (Excel + Office/CSV).
PREVIEW_EXCEL_AND_OFFICE = PREVIEW_EXCEL_EXTS | PREVIEW_OFFICE_EXTS

#: Binary Office/PDF extensions auto-parsed when read via ``read_file``.
RICH_DOCUMENT_EXTS = frozenset({".xlsx", ".xlsm", ".docx", ".pptx", ".doc", ".xls", ".pdf"})


def preview_office_markdown(data: bytes, ext: str) -> str:
    """Best-effort Markdown preview for Excel/Office bytes; NEVER raises.

    Parse failures surface as a concise error-note Markdown block so preview
    endpoints return 200 with an explanatory body instead of a 500.
    """
    cleaned = ext if ext.startswith(".") else f".{ext}" if ext else ""
    try:
        if cleaned in PREVIEW_EXCEL_EXTS:
            return _parse_excel_bytes(data)
        return _parse_markitdown_bytes(data, cleaned)
    except Exception as exc:  # noqa: BLE001 — preview degrades to an error note
        return (
            f"> Preview unavailable for `{cleaned or 'this file'}` "
            f"({exc.__class__.__name__}). Download the file instead."
        )


async def parse_document_bytes(
    data: bytes,
    ext: str,
    *,
    sheet: str | None = None,
    max_rows: int = 50,
) -> str:
    """Parse raw document bytes into bounded Markdown/text (openpyxl + MarkItDown)."""
    cleaned_ext = ext.lower()
    if cleaned_ext and not cleaned_ext.startswith("."):
        cleaned_ext = f".{cleaned_ext}"
    if cleaned_ext in (".xlsx", ".xlsm"):
        text = await asyncio.to_thread(_parse_excel_bytes, data, sheet=sheet, max_rows=max_rows)
    elif cleaned_ext in (".txt", ".md", ".json", ".yaml", ".yml", ".py", ".ts", ".js"):
        text = data.decode("utf-8", errors="replace")
    else:
        text = await asyncio.to_thread(_parse_markitdown_bytes, data, cleaned_ext)

    if len(text) > _MAX_OUTPUT_CHARS:
        return (
            text[:_MAX_OUTPUT_CHARS]
            + f"\n\n... [truncated at {_MAX_OUTPUT_CHARS} chars of {len(text)} total]"
        )
    return text or "(empty document)"


async def parse_cloud_document(
    settings: Settings,
    *,
    team_id: uuid.UUID | str,
    path: str,
    sheet: str | None = None,
    max_rows: int = 50,
) -> str:
    """Parse a cloud workspace file into compact Markdown/text."""
    cleaned = path.strip()
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    rel = normalize_relative_path(cleaned)
    data, err = await cloud_workspace.read_bytes(settings, str(team_id), rel)
    if err is not None or data is None:
        return f"error: cannot read /workspace/{rel}: {err or 'missing'}"
    return await parse_document_bytes(
        data, Path(rel).suffix.lower(), sheet=sheet, max_rows=max_rows
    )
