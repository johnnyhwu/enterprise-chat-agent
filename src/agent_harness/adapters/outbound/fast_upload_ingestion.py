"""``FastUploadIngestionAdapter``: Step-0 security gate + Four-Lane synchronous preprocessing.

Part of the optional ``enterprise-agent-harness[multimodal]`` extra (pillow, defusedxml,
openpyxl, pymupdf, pymupdf4llm). Implements :class:`DocumentIngestionPort` and offers a
synchronous fast path, :meth:`FastUploadIngestionAdapter.ingest_bytes`, which validates
and analyses an upload **before anything is stored** (a rejected upload leaves no
orphan artifacts), then writes the original plus its derived outputs::

    /uploads/{aid}/meta.json            lane descriptor (read by the orchestrator)
    /uploads/{aid}/profile.md           Lane B (tabular)
    /uploads/{aid}/display.{jpg|png}    Lane C (image, <= 1568 px, provider-safe)
    /uploads/{aid}/index.md             Lane D (documents) + pages/page_{n}.md

Step 0 — security gate
    50 MiB cap · magic-byte sniffing (client Content-Type / extension never trusted) ·
    encrypted-PDF rejection · zip-bomb + encrypted-entry guard and ``defusedxml`` parsing
    for OOXML · image integrity / pixel-bomb / frame-bomb checks · NFC + U+202F/U+00A0
    filename normalisation.

Lane A  text / code / JSON / Markdown / YAML / SQL / logs → line + byte counts.
Lane B  CSV / TSV / XLSX / SQLite → streaming schema profile (types, nulls, samples).
Lane C  PNG / JPEG / WebP / GIF / BMP / TIFF / ICO / AVIF (HEIC if the codec exists)
        → EXIF-upright display rendition; SVG is validated and kept as vector source.
Lane D  PDF (pymupdf4llm Markdown, page-chunked, + scanned-page gap map) / DOCX / PPTX.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_harness.adapters.outbound._common import require_auth
from agent_harness.adapters.outbound.media_processing import (
    MagicSniff,
    UnsupportedMediaError,
    detect_magic_mime,
    normalize_image,
    open_image_safely,
    open_zip_safely,
    parse_xml,
    read_zip_member,
)
from agent_harness.domain.artifact import (
    ArtifactRef,
    AttachmentStatus,
    normalize_unicode_filename,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ArtifactNotFoundError, ValidationError
from agent_harness.domain.execution import IngestionJob
from agent_harness.ports.storage import ArtifactStorePort

__all__ = [
    "MAX_PAGES",
    "MAX_UPLOAD_BYTES",
    "FastUploadIngestionAdapter",
    "LaneAnalysis",
    "UploadIngestSummary",
    "UploadTooLargeError",
    "UnsupportedMediaError",
    "analyze_upload",
    "compress_ranges",
    "detect_magic_mime",
    "normalize_unicode_filename",
]

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_PAGES = 200
SCANNED_PAGE_MIN_CHARS = 20
CSV_SCAN_ROWS = 50_000
XLSX_SCAN_ROWS = 5_000
XLSX_SCAN_COLS = 256
SAMPLE_ROWS = 5
MAX_SQLITE_TABLES = 50
MAX_CELL_CHARS = 80
DOCX_BLOCKS_PER_PAGE = 40


class UploadTooLargeError(ValidationError):
    """The upload exceeds the hard size cap (HTTP 413)."""


@dataclass(frozen=True, slots=True)
class DerivedFile:
    name: str  # relative to /uploads/{aid}/
    data: bytes
    content_type: str


@dataclass(slots=True)
class LaneAnalysis:
    """Everything computed from the bytes; nothing has been stored yet."""

    sniff: MagicSniff
    filename: str
    summary: str
    meta: dict[str, Any] = field(default_factory=dict)
    files: list[DerivedFile] = field(default_factory=list)
    display: DerivedFile | None = None

    @property
    def lane(self) -> str:
        return self.sniff.lane


@dataclass(frozen=True, slots=True)
class UploadIngestSummary:
    artifact: ArtifactRef
    lane: str
    mime: str
    summary: str
    meta: dict[str, Any]
    outputs: tuple[ArtifactRef, ...] = ()
    status: str = AttachmentStatus.READY.value

    def to_json(self) -> dict[str, Any]:
        m = self.meta
        return {
            "lane": self.lane,
            "status": self.status,
            "mime": self.mime,
            "summary": self.summary,
            "pages": m.get("pages"),
            "scanned_pages": m.get("scanned_pages"),
            "profile_path": m.get("profile_path"),
            "index_path": m.get("index_path"),
            "display_artifact_id": m.get("display_artifact_id"),
            "orig_width": m.get("orig_width"),
            "orig_height": m.get("orig_height"),
            "disp_width": m.get("disp_width"),
            "disp_height": m.get("disp_height"),
            "rows": m.get("rows"),
            "cols": m.get("cols"),
            "lines": m.get("lines"),
            "meta_path": m.get("meta_path"),
        }


# =========================================================================== helpers


def compress_ranges(pages: Iterable[int]) -> str:
    """``[1, 2, 3, 7, 9, 10]`` → ``"1-3, 7, 9-10"``."""
    items = sorted(set(pages))
    out: list[str] = []
    i = 0
    while i < len(items):
        j = i
        while j + 1 < len(items) and items[j + 1] == items[j] + 1:
            j += 1
        out.append(str(items[i]) if i == j else f"{items[i]}-{items[j]}")
        i = j + 1
    return ", ".join(out)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    text = str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"


def _md_table(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    head = [_cell(h) or f"col_{i + 1}" for i, h in enumerate(header)]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for row in rows:
        cells = [_cell(row[i]) if i < len(row) else "" for i in range(len(head))]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


_BOOL = {"true", "false", "yes", "no"}


def _infer(value: Any) -> str:
    if value is None:
        return "empty"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if not isinstance(value, str):
        return type(value).__name__  # datetime, date, time, Decimal ...
    text = value.strip()
    if not text:
        return "empty"
    if text.lower() in _BOOL:
        return "bool"
    try:
        int(text.replace(",", "") if re.fullmatch(r"-?\d{1,3}(,\d{3})+", text) else text)
        return "int"
    except ValueError:
        pass
    try:
        float(text)
        return "float"
    except ValueError:
        return "str"


class _ColumnStats:
    __slots__ = ("kinds", "nulls")

    def __init__(self) -> None:
        self.kinds: set[str] = set()
        self.nulls = 0

    def add(self, value: Any) -> None:
        kind = _infer(value)
        if kind == "empty":
            self.nulls += 1
        else:
            self.kinds.add(kind)

    def type_name(self) -> str:
        kinds = self.kinds
        if not kinds:
            return "empty"
        if kinds == {"int"}:
            return "int"
        if kinds <= {"int", "float"}:
            return "float"
        if len(kinds) == 1:
            return next(iter(kinds))
        return "str"


def _profile_columns(header: Sequence[str], stats: Sequence[_ColumnStats], scanned: int) -> str:
    rows = []
    for i, name in enumerate(header):
        st = stats[i]
        pct = (100.0 * st.nulls / scanned) if scanned else 0.0
        rows.append((i + 1, name or f"col_{i + 1}", st.type_name(), f"{pct:.1f}%"))
    return _md_table(("#", "column", "type", "null %"), rows)


# =========================================================================== Lane A


def _lane_text(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    from agent_harness.tools.base import decode_text_ex

    decoded = decode_text_ex(data)
    if decoded is None:  # pragma: no cover - sniffing already proved it is text
        raise UnsupportedMediaError("not a text file")
    lines = decoded.text.count("\n") + (
        1 if decoded.text and not decoded.text.endswith("\n") else 0
    )
    meta = {"lane": "text", "lines": lines, "bytes": len(data), "encoding": decoded.encoding}
    return LaneAnalysis(sniff, filename, f"Text file: {lines} lines, {len(data)} bytes", meta)


# =========================================================================== Lane B


def _lane_csv(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    from agent_harness.tools.base import decode_text_ex

    decoded = decode_text_ex(data)
    if decoded is None:  # pragma: no cover - sniffing already proved it is text
        raise UnsupportedMediaError("not a text file")
    delimiter = "\t" if sniff.kind == "tsv" else ","
    if sniff.kind == "csv":
        with contextlib.suppress(csv.Error):
            delimiter = csv.Sniffer().sniff(decoded.text[:65_536], delimiters=",;\t|").delimiter
    reader = csv.reader(io.StringIO(decoded.text, newline=""), delimiter=delimiter)
    try:
        header = next(reader, [])
        stats = [_ColumnStats() for _ in header]
        samples: list[list[str]] = []
        rows = scanned = 0
        for row in reader:
            if not row or all(not c.strip() for c in row):
                continue
            rows += 1
            if scanned < CSV_SCAN_ROWS:
                scanned += 1
                for i, st in enumerate(stats):
                    st.add(row[i] if i < len(row) else None)
                if len(samples) < SAMPLE_ROWS:
                    samples.append(row)
    except csv.Error as exc:
        raise ValidationError(f"malformed CSV: {exc}") from exc
    label = "TSV" if delimiter == "\t" else f"CSV (delimiter {delimiter!r})"
    body = [
        f"# Data profile: {filename}",
        "",
        f"- Format: {label}, encoding {decoded.encoding}",
        f"- Rows: {rows} data rows (header excluded) | Columns: {len(header)}",
        f"- Profiled rows: {scanned}" + (" (scan capped)" if scanned < rows else ""),
        "",
        "## Columns",
        _profile_columns(header, stats, scanned),
        "",
        f"## Sample rows (first {len(samples)})",
        _md_table(header, samples) if header else "(no header row)",
        "",
        "Use `exec` (python / pandas) on the original file for full analysis.",
    ]
    meta = {
        "lane": "tabular",
        "format": sniff.kind,
        "rows": rows,
        "cols": len(header),
        "columns": list(header)[:XLSX_SCAN_COLS],
    }
    summary = f"{label}: {rows} rows x {len(header)} columns"
    files = [DerivedFile("profile.md", "\n".join(body).encode("utf-8"), "text/markdown")]
    return LaneAnalysis(sniff, filename, summary, meta, files)


def _lane_xlsx(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    import openpyxl

    zf = open_zip_safely(data)  # zip-bomb / encrypted-entry gate before openpyxl
    try:
        parse_xml(read_zip_member(zf, "xl/workbook.xml"))  # XXE probe with defusedxml
    finally:
        zf.close()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ValidationError(f"unreadable spreadsheet: {exc}") from exc
    sections: list[str] = [f"# Data profile: {filename}", ""]
    sheets_meta: list[dict[str, Any]] = []
    hidden: list[str] = []
    total_rows = max_cols = 0
    try:
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                hidden.append(ws.title)
                continue
            header: list[str] = []
            stats: list[_ColumnStats] = []
            samples: list[Sequence[Any]] = []
            scanned = 0
            capped = False
            for row in ws.iter_rows(
                max_row=XLSX_SCAN_ROWS + 1, max_col=XLSX_SCAN_COLS, values_only=True
            ):
                if not header:
                    if any(v is not None and str(v).strip() for v in row):
                        header = [_cell(v) for v in row]
                        while header and not header[-1]:
                            header.pop()
                        stats = [_ColumnStats() for _ in header]
                    continue
                if all(v is None or not str(v).strip() for v in row):
                    continue
                if scanned >= XLSX_SCAN_ROWS:
                    capped = True
                    break
                scanned += 1
                for i, st in enumerate(stats):
                    st.add(row[i] if i < len(row) else None)
                if len(samples) < SAMPLE_ROWS:
                    samples.append(row)
            declared_rows = ws.max_row if isinstance(ws.max_row, int) else None
            rows = max(scanned, declared_rows - 1) if capped and declared_rows else scanned
            total_rows += rows
            max_cols = max(max_cols, len(header))
            sheets_meta.append({"name": ws.title, "rows": rows, "cols": len(header)})
            dims = f"{rows} data rows x {len(header)} columns" + (
                " (scan capped)" if capped else ""
            )
            sections += [
                f"## Sheet: {ws.title}",
                f"- Size: {dims}",
                "",
                _profile_columns(header, stats, scanned) if header else "(empty sheet)",
                "",
            ]
            if header:
                sections += [
                    f"### Sample rows (first {len(samples)})",
                    _md_table(header, samples),
                    "",
                ]
    finally:
        wb.close()
    if hidden:
        sections.append(f"_Hidden sheets skipped: {', '.join(hidden)}_")
    sections.append(
        "Use `exec` (python / openpyxl / pandas) on the original file for full analysis."
    )
    meta = {
        "lane": "tabular",
        "format": "xlsx",
        "sheets": sheets_meta,
        "hidden_sheets": hidden,
        "rows": total_rows,
        "cols": max_cols,
    }
    summary = f"Excel workbook: {len(sheets_meta)} visible sheet(s), {total_rows} data rows"
    files = [DerivedFile("profile.md", "\n".join(sections).encode("utf-8"), "text/markdown")]
    return LaneAnalysis(sniff, filename, summary, meta, files)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _open_sqlite_readonly(data: bytes) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(data)  # in-memory: no temp file, works on read-only root FS
    except (AttributeError, sqlite3.Error) as exc:
        conn.close()
        raise ValidationError(f"unreadable SQLite database: {exc}") from exc
    conn.execute("PRAGMA query_only = ON")
    steps = [0]

    def budget() -> int:  # abort pathological queries (non-zero return interrupts)
        steps[0] += 1
        return 1 if steps[0] > 50_000 else 0

    conn.set_progress_handler(budget, 1_000)
    return conn


def _lane_sqlite(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    if not data.startswith(b"SQLite format 3\x00"):  # pragma: no cover - sniffed already
        raise UnsupportedMediaError("not a SQLite database")
    conn = _open_sqlite_readonly(data)
    sections = [f"# Data profile: {filename}", "", "- Format: SQLite 3 (opened read-only)", ""]
    tables_meta: list[dict[str, Any]] = []
    total_rows = max_cols = 0
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        for name in names[:MAX_SQLITE_TABLES]:
            q = _quote_ident(name)
            cols = conn.execute(f"PRAGMA table_info({q})").fetchall()
            col_names = [c[1] for c in cols]
            try:
                count = int(conn.execute(f"SELECT COUNT(*) FROM {q}").fetchone()[0])
            except sqlite3.Error:
                count = -1
            samples = conn.execute(f"SELECT * FROM {q} LIMIT {SAMPLE_ROWS}").fetchall()
            total_rows += max(count, 0)
            max_cols = max(max_cols, len(col_names))
            tables_meta.append({"name": name, "rows": count, "cols": len(col_names)})
            sections += [
                f"## Table: {name}",
                f"- Rows: {count if count >= 0 else 'unknown'} | Columns: {len(col_names)}",
                "",
                _md_table(
                    ("column", "declared type", "not null", "pk"),
                    [(c[1], c[2] or "", "yes" if c[3] else "", c[5] or "") for c in cols],
                ),
                "",
                f"### Sample rows (first {len(samples)})",
                _md_table(col_names, samples) if col_names else "(no columns)",
                "",
            ]
        if len(names) > MAX_SQLITE_TABLES:
            sections.append(f"_{len(names) - MAX_SQLITE_TABLES} more tables not profiled._")
    except sqlite3.Error as exc:
        raise ValidationError(f"unreadable SQLite database: {exc}") from exc
    finally:
        conn.close()
    sections.append("Use `exec` (python sqlite3) on the original file for queries.")
    meta = {
        "lane": "tabular",
        "format": "sqlite",
        "tables": tables_meta,
        "rows": total_rows,
        "cols": max_cols,
    }
    summary = f"SQLite database: {len(tables_meta)} table(s), {total_rows} rows"
    files = [DerivedFile("profile.md", "\n".join(sections).encode("utf-8"), "text/markdown")]
    return LaneAnalysis(sniff, filename, summary, meta, files)


# =========================================================================== Lane C


def _lane_image(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    if sniff.kind == "svg":
        parse_xml(data)  # well-formed + no entity tricks; never rasterised server-side
        meta = {"lane": "image", "format": "svg", "vector": True, "bytes": len(data)}
        return LaneAnalysis(
            sniff, filename, "SVG vector image (kept as XML source; use read_file)", meta
        )
    try:
        im, fmt = open_image_safely(data)
    except ValidationError as exc:
        if sniff.kind == "heic":
            raise UnsupportedMediaError(
                "HEIC images cannot be decoded on this server; please convert to JPEG or PNG"
            ) from exc
        raise
    orig_w, orig_h = im.size
    upright_unchanged = im.format is not None  # exif_transpose returns a new image if rotated
    encoded = normalize_image(im, original=data if upright_unchanged else None, original_format=fmt)
    ext = "png" if encoded.media_type == "image/png" else "jpg"
    display = DerivedFile(f"display.{ext}", encoded.data, encoded.media_type)
    meta = {
        "lane": "image",
        "format": sniff.kind,
        "orig_width": orig_w,
        "orig_height": orig_h,
        "disp_width": encoded.width,
        "disp_height": encoded.height,
        "display_media_type": encoded.media_type,
        "display_size_bytes": len(encoded.data),
        "frames": getattr(im, "n_frames", 1),
    }
    summary = f"Image {orig_w}x{orig_h} ({sniff.kind}); display {encoded.width}x{encoded.height}"
    return LaneAnalysis(sniff, filename, summary, meta, display=display)


# =========================================================================== Lane D


def _pdf_open(data: bytes) -> Any:
    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ValidationError(f"unreadable PDF: {exc}") from exc
    if doc.needs_pass and not doc.authenticate(""):
        doc.close()
        raise ValidationError("PDF is password-protected; please unlock it before uploading.")
    return doc


_LAYOUT_OFF = False


def _pdf_markdown(doc: Any, count: int) -> list[str]:
    """Page-chunked Markdown via pymupdf4llm (legacy, non-OCR mode); ``""`` on failure."""
    global _LAYOUT_OFF
    try:
        import pymupdf4llm

        if not _LAYOUT_OFF:
            with contextlib.suppress(Exception):
                pymupdf4llm.use_layout(False)  # fast, deterministic, no OCR / ONNX model
            _LAYOUT_OFF = True
        chunks = pymupdf4llm.to_markdown(
            doc, pages=list(range(count)), page_chunks=True, show_progress=False
        )
        texts = [str(c.get("text", "")) if isinstance(c, dict) else "" for c in chunks]
        return texts if len(texts) == count else [""] * count
    except Exception:
        logger.warning("pymupdf4llm failed; falling back to plain text", exc_info=True)
        return [""] * count


def _lane_pdf(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    doc = _pdf_open(data)
    try:
        total = doc.page_count
        count = min(total, MAX_PAGES)
        markdown = _pdf_markdown(doc, count)
        pages: list[str] = []
        scanned: list[int] = []
        for i in range(count):
            page = doc.load_page(i)
            try:
                plain = page.get_text("text") or ""
            except Exception:
                plain = ""
            if len(re.sub(r"\s+", "", plain)) < SCANNED_PAGE_MIN_CHARS:
                scanned.append(i + 1)
            text = markdown[i].strip() or plain.strip()
            pages.append(text)
        toc = [(lvl, title, pno) for lvl, title, pno, *_ in doc.get_toc(simple=True)][:100]
        title = (doc.metadata or {}).get("title") or filename
    finally:
        doc.close()
    return _document_result(sniff, filename, title, pages, total, scanned, toc)


def _xml_text(el: Any, tag: str) -> str:
    return "".join(t.text or "" for t in el.iter(tag))


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _lane_docx(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    zf = open_zip_safely(data)
    try:
        root = parse_xml(read_zip_member(zf, "word/document.xml"))
    finally:
        zf.close()
    body = root.find(f"{_W}body")
    blocks: list[str] = []
    for child in list(body) if body is not None else []:
        if child.tag == f"{_W}p":
            text = _xml_text(child, f"{_W}t").strip()
            if not text:
                continue
            style = child.find(f"{_W}pPr/{_W}pStyle")
            level = 0
            if style is not None:
                m = re.match(r"(?i)heading\s*(\d)", style.get(f"{_W}val", ""))
                level = int(m.group(1)) if m else 0
            blocks.append(("#" * min(level, 6) + " " if level else "") + text)
        elif child.tag == f"{_W}tbl":
            rows = [
                [_xml_text(tc, f"{_W}t").strip() for tc in tr.iter(f"{_W}tc")]
                for tr in child.iter(f"{_W}tr")
            ]
            rows = [r for r in rows if any(r)]
            if rows:
                blocks.append(_md_table(rows[0], rows[1:]))
    pages = [
        "\n\n".join(blocks[i : i + DOCX_BLOCKS_PER_PAGE])
        for i in range(0, len(blocks), DOCX_BLOCKS_PER_PAGE)
    ][:MAX_PAGES] or [""]
    return _document_result(sniff, filename, filename, pages, len(pages), [], [])


def _slide_no(name: str) -> int:
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _lane_pptx(data: bytes, sniff: MagicSniff, filename: str) -> LaneAnalysis:
    zf = open_zip_safely(data)
    try:
        names = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=_slide_no,
        )
        pages = []
        for name in names[:MAX_PAGES]:
            root = parse_xml(read_zip_member(zf, name))
            paras = [_xml_text(p, f"{_A}t").strip() for p in root.iter(f"{_A}p")]
            pages.append("\n\n".join(p for p in paras if p))
    finally:
        zf.close()
    return _document_result(sniff, filename, filename, pages or [""], len(names), [], [])


def _document_result(
    sniff: MagicSniff,
    filename: str,
    title: str,
    pages: list[str],
    total: int,
    scanned: list[int],
    toc: list[tuple[int, str, int]],
) -> LaneAnalysis:
    unit = "Slide" if sniff.kind == "pptx" else ("Section" if sniff.kind == "docx" else "Page")
    files: list[DerivedFile] = []
    outline: list[str] = []
    for n, text in enumerate(pages, start=1):
        body = text if text.strip() else "(no extractable text on this page)"
        files.append(
            DerivedFile(
                f"pages/page_{n}.md",
                f"# {filename} — {unit.lower()} {n}\n\n{body}\n".encode(),
                "text/markdown",
            )
        )
        first = next((ln.strip("# ").strip() for ln in text.splitlines() if ln.strip()), "")
        flag = " ⚠ scanned/low-text" if n in scanned else ""
        outline.append(f"- [{unit} {n}](pages/page_{n}.md){flag}: {first[:80]}")
    index = [
        f"# {title}",
        "",
        f"- File: {filename}",
        f"- Total {unit.lower()}s: {total}"
        + (f" (first {len(pages)} extracted)" if total > len(pages) else ""),
        "",
    ]
    if scanned:
        ranges = compress_ranges(scanned)
        index += [
            "## [EXTRACTION COVERAGE WARNING]",
            f"{len(scanned)} page(s) have little or no extractable text (scanned images, charts "
            f"or figures): pages {ranges}.",
            "Their text below is incomplete. To SEE them, call "
            f'`render_document_page(path, pages="...")` (at most 4 pages per call), '
            f'e.g. pages="{ranges.split(",")[0].strip()}".',
            "",
        ]
    if toc:
        index += ["## Outline", *[f"{'  ' * (lvl - 1)}- {t} (p. {p})" for lvl, t, p in toc], ""]
    index += [f"## {unit}s", *outline, ""]
    files.append(DerivedFile("index.md", "\n".join(index).encode("utf-8"), "text/markdown"))
    meta = {
        "lane": "document",
        "format": sniff.kind,
        "pages": total,
        "extracted_pages": len(pages),
        "scanned_pages": scanned,
    }
    summary = f"{sniff.kind.upper()}: {total} {unit.lower()}(s)" + (
        f", {len(scanned)} scanned/low-text (pages {compress_ranges(scanned)})" if scanned else ""
    )
    return LaneAnalysis(sniff, filename, summary, meta, files)


# =========================================================================== dispatch


def analyze_upload(data: bytes, filename: str) -> LaneAnalysis:
    """Step 0 gate + lane processing (CPU-bound, pure: stores nothing)."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadTooLargeError(f"file exceeds {MAX_UPLOAD_BYTES} bytes")
    if not data:
        raise ValidationError("file is empty")
    filename = normalize_unicode_filename(filename)
    sniff = detect_magic_mime(data, filename)
    if sniff.lane == "image":
        return _lane_image(data, sniff, filename)
    if sniff.kind in ("csv", "tsv"):
        return _lane_csv(data, sniff, filename)
    if sniff.kind == "xlsx":
        return _lane_xlsx(data, sniff, filename)
    if sniff.kind == "sqlite":
        return _lane_sqlite(data, sniff, filename)
    if sniff.kind == "pdf":
        return _lane_pdf(data, sniff, filename)
    if sniff.kind == "docx":
        return _lane_docx(data, sniff, filename)
    if sniff.kind == "pptx":
        return _lane_pptx(data, sniff, filename)
    return _lane_text(data, sniff, filename)


# =========================================================================== adapter


class FastUploadIngestionAdapter:
    """``DocumentIngestionPort`` + synchronous fast path for the upload endpoint."""

    def __init__(self, artifact_store: ArtifactStorePort, *, run_in_thread: bool = True) -> None:
        self._store = artifact_store
        self._threaded = run_in_thread

    async def analyze(self, data: bytes, filename: str) -> LaneAnalysis:
        if self._threaded:
            return await asyncio.to_thread(analyze_upload, data, filename)
        return analyze_upload(data, filename)

    async def ingest_bytes(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        virtual_path: str,
        data: bytes,
        *,
        node_id: str | None = None,
    ) -> UploadIngestSummary:
        """Validate + analyse, THEN store the original and its derived outputs.

        Raises ``UploadTooLargeError`` (413), ``UnsupportedMediaError`` (415) or
        ``ValidationError`` (400: encrypted PDF, corrupt image, zip bomb ...) before
        anything is written.
        """
        require_auth(auth)
        analysis = await self.analyze(data, virtual_path.rsplit("/", 1)[-1])
        return await self.store_analysis(
            auth, session_id, branch_id, virtual_path, data, analysis, node_id=node_id
        )

    async def store_analysis(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        virtual_path: str,
        data: bytes,
        analysis: LaneAnalysis,
        *,
        node_id: str | None = None,
    ) -> UploadIngestSummary:
        """Store the original (with the SNIFFED content type) + derived outputs."""
        require_auth(auth)
        ref = await self._store.put_bytes(
            auth, session_id, branch_id, virtual_path, data, analysis.sniff.mime, node_id=node_id
        )
        outputs, meta = await self._write_outputs(auth, session_id, branch_id, ref, analysis)
        return UploadIngestSummary(
            artifact=ref,
            lane=analysis.lane,
            mime=analysis.sniff.mime,
            summary=analysis.summary,
            meta=meta,
            outputs=tuple(outputs),
        )

    ingest_upload = ingest_bytes

    async def _write_outputs(
        self,
        auth: AuthContext,
        session_id: str,
        branch_id: str,
        ref: ArtifactRef,
        analysis: LaneAnalysis,
    ) -> tuple[list[ArtifactRef], dict[str, Any]]:
        base = f"/uploads/{ref.artifact_id}"
        outputs: list[ArtifactRef] = []

        async def put(name: str, payload: bytes, ctype: str) -> ArtifactRef:
            out = await self._store.put_bytes(
                auth, session_id, branch_id, f"{base}/{name}", payload, ctype
            )
            outputs.append(out)
            return out

        meta: dict[str, Any] = {
            **analysis.meta,
            "status": AttachmentStatus.READY.value,
            "artifact_id": ref.artifact_id,
            "filename": analysis.filename,
            "virtual_path": ref.virtual_path,
            "mime": analysis.sniff.mime,
            "size_bytes": ref.size_bytes,
            "summary": analysis.summary,
            "meta_path": f"{base}/meta.json",
        }
        if analysis.display is not None:
            disp = await put(
                analysis.display.name, analysis.display.data, analysis.display.content_type
            )
            meta["display_artifact_id"] = disp.artifact_id
            meta["display_path"] = disp.virtual_path
        for f in analysis.files:
            await put(f.name, f.data, f.content_type)
        if any(f.name == "profile.md" for f in analysis.files):
            meta["profile_path"] = f"{base}/profile.md"
        if any(f.name == "index.md" for f in analysis.files):
            meta["index_path"] = f"{base}/index.md"
        await put(
            "meta.json", json.dumps(meta, ensure_ascii=False, indent=1).encode(), "application/json"
        )
        return outputs, meta

    # -- DocumentIngestionPort ------------------------------------------------------------

    async def submit(self, auth: AuthContext, job: IngestionJob) -> str:
        """Process an already-stored artifact (synchronously); marks READY / FAILED."""
        require_auth(auth)
        ref = await self._store.get_ref(auth, job.artifact_id)  # tenant-checked
        if ref.session_id != job.session_id or ref.branch_id != job.branch_id:
            raise ArtifactNotFoundError(job.artifact_id)
        await self._store.set_ingest_status(auth, job.artifact_id, AttachmentStatus.PROCESSING)
        try:
            data = await self._store.get_bytes(auth, job.artifact_id)
            analysis = await self.analyze(data, ref.virtual_path.rsplit("/", 1)[-1])
            await self._write_outputs(auth, job.session_id, job.branch_id, ref, analysis)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._store.set_ingest_status(auth, job.artifact_id, AttachmentStatus.FAILED)
            raise
        except Exception:
            logger.warning("ingestion of %s failed", job.artifact_id, exc_info=True)
            await self._store.set_ingest_status(auth, job.artifact_id, AttachmentStatus.FAILED)
            raise
        await self._store.set_ingest_status(auth, job.artifact_id, AttachmentStatus.READY)
        return job.job_id

    async def wait_ready(
        self, auth: AuthContext, artifact_id: str, *, timeout_seconds: float
    ) -> bool:
        require_auth(auth)
        ref = await self._store.get_ref(auth, artifact_id)  # processing is synchronous
        return ref.ingest_status is AttachmentStatus.READY

    async def aclose(self) -> None:  # parity with the mock adapter's lifecycle
        return None
