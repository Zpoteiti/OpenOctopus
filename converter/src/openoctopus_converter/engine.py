"""Safe document (PDF/OOXML) and HTML-to-Markdown conversion engine."""

from __future__ import annotations

import errno
import ntpath
import os
import re
from collections.abc import Sequence
from importlib import import_module
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any, Literal, cast
from urllib.parse import urljoin
from zipfile import BadZipFile, ZipFile, ZipInfo

MAX_CONVERTED_CHARS = 128_000
MAX_OOXML_MEMBERS = 10_000
MAX_OOXML_MEMBER_BYTES = 128 * 1024 * 1024
MAX_OOXML_TOTAL_BYTES = 256 * 1024 * 1024
MAX_OOXML_COMPRESSION_RATIO = 100
MIN_RATIO_CHECK_BYTES = 1024 * 1024
_TRUNCATION_MARKER = "\n[truncated]"
_TOOL_TRUNCATION_MARKER = "\n... (truncated)"
_SKIP_HTML_TAGS = ("script", "style", "noscript", "template", "svg")
_BLOCK_HTML_TAGS = (
    "article",
    "aside",
    "blockquote",
    "div",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tr",
    "ul",
)
_NATIVE_THREAD_ENV = (
    "BLIS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


class ConversionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def configure_native_thread_limits() -> None:
    for name in _NATIVE_THREAD_ENV:
        os.environ[name] = "1"


def convert_document(path: str, data: bytes, *, pages: str | None = None) -> str:
    if pages is not None and not isinstance(pages, str):
        raise ConversionError("tool_invalid_args", "PDF pages must be a page number or range")
    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in {".pdf", ".docx", ".xlsx", ".pptx"}:
        raise ConversionError(
            "tool_content_conversion_failed",
            "Workspace document format is not supported",
        )

    selected_start = selected_end = total_pages = 0
    if suffix == ".pdf":
        data, selected_start, selected_end, total_pages = prepare_pdf(data, pages)
    else:
        preflight_ooxml(data)

    from openoctopus_converter.markitdown_adapter import convert_bytes

    conversion_format = cast(Literal["pdf", "docx", "xlsx", "pptx"], suffix[1:])
    rendered = convert_bytes(data, conversion_format)
    if suffix == ".pdf":
        return render_pdf_markdown(rendered, selected_start, selected_end, total_pages)
    return _cap(rendered, MAX_CONVERTED_CHARS, _TRUNCATION_MARKER)


def convert_html(
    data: bytes,
    *,
    charset: str,
    base_url: str,
    mode: str,
    max_chars: int,
) -> str:
    if mode not in {"markdown", "text"}:
        raise ConversionError("tool_invalid_args", "HTML extraction mode is invalid")
    if not 1 <= max_chars <= MAX_CONVERTED_CHARS:
        raise ConversionError("tool_invalid_args", "HTML output limit is invalid")
    normalized, plain_text = preprocess_html(data, charset=charset, base_url=base_url)
    if mode == "text":
        rendered = plain_text
    else:
        from openoctopus_converter.markitdown_adapter import convert_bytes

        rendered = convert_bytes(normalized, "html")
    return _cap(rendered, max_chars, _TOOL_TRUNCATION_MARKER, marker_inside_limit=False)


def preflight_ooxml(data: bytes) -> None:
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
    except (BadZipFile, OSError) as exc:
        raise ConversionError(
            "tool_content_conversion_failed",
            "Workspace document is not a valid OOXML file",
        ) from exc
    validate_ooxml_members(members)


def validate_ooxml_members(members: Sequence[ZipInfo]) -> None:
    if len(members) > MAX_OOXML_MEMBERS:
        raise _unsafe_ooxml()
    total_size = 0
    for member in members:
        name = member.orig_filename
        normalized_name = name.replace("\\", "/")
        path = PurePosixPath(normalized_name)
        drive, _ = ntpath.splitdrive(name)
        if (
            not name
            or "\x00" in name
            or drive
            or name.startswith(("/", "\\"))
            or path.is_absolute()
            or ".." in path.parts
        ):
            raise _unsafe_ooxml()
        if member.flag_bits & 0x1:
            raise _unsafe_ooxml()
        if member.file_size < 0 or member.compress_size < 0:
            raise _unsafe_ooxml()
        if member.file_size > MAX_OOXML_MEMBER_BYTES:
            raise _unsafe_ooxml()
        total_size += member.file_size
        if total_size > MAX_OOXML_TOTAL_BYTES:
            raise _unsafe_ooxml()
        if (
            member.file_size >= MIN_RATIO_CHECK_BYTES
            and member.file_size / max(1, member.compress_size) > MAX_OOXML_COMPRESSION_RATIO
        ):
            raise _unsafe_ooxml()


def prepare_pdf(data: bytes, pages: str | None) -> tuple[bytes, int, int, int]:
    try:
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise ConversionError(
                "tool_content_conversion_failed",
                "Encrypted PDF documents are not supported",
            )
        total = len(reader.pages)
        start, end = parse_page_range(pages, total)
        writer = PdfWriter()
        for index in range(start - 1, end):
            writer.add_page(reader.pages[index])
        output = BytesIO()
        writer.write(output)
        return output.getvalue(), start, end, total
    except ConversionError:
        raise
    except (MemoryError, OSError):
        raise
    except Exception as exc:
        raise ConversionError(
            "tool_content_conversion_failed",
            "Workspace PDF could not be parsed",
        ) from exc


def parse_page_range(value: str | None, total: int) -> tuple[int, int]:
    if total < 1:
        raise ConversionError(
            "tool_content_conversion_failed",
            "Workspace PDF does not contain any pages",
        )
    if value is None:
        return 1, min(20, total)
    if re.fullmatch(r"[1-9]\d*(?:-[1-9]\d*)?", value) is None:
        raise ConversionError(
            "tool_invalid_args",
            "PDF pages must be a page number or range such as 1 or 1-5",
        )
    start_text, separator, end_text = value.partition("-")
    start = int(start_text)
    end = int(end_text) if separator else start
    if end < start or end - start + 1 > 20 or end > total:
        raise ConversionError(
            "tool_invalid_args",
            "PDF page range is invalid or exceeds 20 pages",
        )
    return start, end


def render_pdf_markdown(markdown: str, start: int, end: int, total: int) -> str:
    header = f"[PDF pages {start}-{end} of {total}]"
    footer = ""
    if end < total:
        next_end = min(total, end + 20)
        footer = f'[More pages available. Call read_file with pages="{end + 1}-{next_end}".]'
    body = markdown.strip()
    if not body:
        body = "No extractable text was found. OCR is not enabled."

    separators = 2 + (2 if footer else 0)
    body_budget = MAX_CONVERTED_CHARS - len(header) - len(footer) - separators
    body = _cap(body, body_budget, _TRUNCATION_MARKER)
    parts = [header, body]
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def preprocess_html(data: bytes, *, charset: str, base_url: str) -> tuple[bytes, str]:
    try:
        source = data.decode(charset, errors="replace")
    except LookupError:
        source = data.decode("utf-8", errors="replace")
    beautiful_soup = import_module("bs4").BeautifulSoup
    soup = beautiful_soup(source, "html.parser")
    for element in soup.find_all(_SKIP_HTML_TAGS):
        element.decompose()
    for image in soup.find_all("img"):
        source_values = (image.get("src"), image.get("data-src"))
        if any(
            isinstance(value, str) and value.lstrip().lower().startswith("data:")
            for value in source_values
        ):
            image.decompose()
    for element in soup.find_all(True):
        for attribute in ("href", "src", "data-src"):
            value = element.get(attribute)
            if isinstance(value, str) and value:
                element[attribute] = urljoin(base_url, value)
    normalized = str(soup).encode("utf-8")
    body = soup.body or soup
    plain_text = _extract_plain_text(body)
    return normalized, plain_text


def is_resource_error(exc: BaseException) -> bool:
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, MemoryError):
            return True
        if isinstance(current, OSError) and current.errno == errno.ENOMEM:
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
        attempts = getattr(current, "attempts", None)
        if isinstance(attempts, list):
            for attempt in attempts:
                exc_info = getattr(attempt, "exc_info", None)
                if (
                    isinstance(exc_info, tuple)
                    and len(exc_info) >= 2
                    and isinstance(exc_info[1], BaseException)
                ):
                    pending.append(exc_info[1])
    return False


def _extract_plain_text(body: Any) -> str:
    for line_break in body.find_all("br"):
        line_break.replace_with("\n")
    for element in body.find_all(_BLOCK_HTML_TAGS):
        element.insert_before("\n\n")
        element.insert_after("\n\n")
    for cell in body.find_all(("th", "td")):
        cell.insert_after("\t")
    return _normalize_plain_text(str(body.get_text()))


def _normalize_plain_text(value: str) -> str:
    value = value.replace("\r", "\n")
    value = re.sub(r"[\t\f\v ]+", " ", value)
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def _cap(
    value: str,
    max_chars: int,
    marker: str,
    *,
    marker_inside_limit: bool = True,
) -> str:
    if len(value) <= max_chars:
        return value
    if marker_inside_limit:
        if max_chars <= len(marker):
            return marker[-max_chars:]
        return value[: max_chars - len(marker)] + marker
    return value[:max_chars] + marker


def _unsafe_ooxml() -> ConversionError:
    return ConversionError(
        "tool_content_conversion_failed",
        "Workspace OOXML document failed safety validation",
    )
