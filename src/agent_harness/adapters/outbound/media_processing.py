"""Media processing adapter + shared helpers for the optional ``[multimodal]`` extra.

* :class:`PillowMediaProcessor` implements ``MediaProcessorPort`` (used by the pure
  ``tools/vision.py`` tools ``inspect_image`` / ``render_document_page``);
* the helpers (magic sniffing, zip / XML guards, safe image decode, display
  normalisation) are shared with ``fast_upload_ingestion.py``.

This module is NEVER imported by the SDK core: it needs ``pillow`` / ``defusedxml``
(install ``enterprise-agent-harness[multimodal]``). PyMuPDF is imported lazily.

Security notes
--------------
* :func:`detect_magic_mime` trusts bytes, never the client ``Content-Type`` or the
  extension (the extension only disambiguates *text* sub-kinds such as CSV / TSV).
* :func:`open_zip_safely` is the zip-bomb gate for OOXML; :func:`parse_xml` parses with
  ``defusedxml`` (no DTD entities, no external references → no XXE / billion laughs).
* :func:`open_image_safely` verifies integrity and rejects pixel / frame bombs before
  any full decode.
"""

from __future__ import annotations

import io
import warnings
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException
from PIL import Image, ImageOps, UnidentifiedImageError

from agent_harness.adapters.outbound._common import require_auth
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.media import (
    DISPLAY_MAX_BYTES,
    DISPLAY_MAX_EDGE,
    EncodedImage,
    InspectedImage,
    RenderedPage,
)

__all__ = [
    "DISPLAY_MAX_BYTES",
    "DISPLAY_MAX_EDGE",
    "MAX_IMAGE_FRAMES",
    "MAX_IMAGE_PIXELS",
    "EncodedImage",
    "MagicSniff",
    "PillowMediaProcessor",
    "UnsupportedMediaError",
    "base64_len",
    "detect_magic_mime",
    "has_alpha",
    "normalize_image",
    "open_image_safely",
    "open_zip_safely",
    "parse_xml",
    "read_zip_member",
]

SMALL_PNG_KEEP_BYTES = 384 * 1024
JPEG_QUALITY_LADDER = (80, 70, 55, 40)
MAX_IMAGE_PIXELS = 100_000_000
MAX_IMAGE_FRAMES = 100

ZIP_MAX_MEMBERS = 10_000
ZIP_MAX_TOTAL_BYTES = 256 * 1024 * 1024
ZIP_MAX_MEMBER_BYTES = 128 * 1024 * 1024


class UnsupportedMediaError(ValidationError):
    """The bytes are not a supported upload type (HTTP 415)."""


# =========================================================================== magic sniffing

#: text content under these names is still refused (they only make sense as binaries)
EXECUTABLE_EXTENSIONS = frozenset(
    {".exe", ".dll", ".msi", ".scr", ".com", ".sys", ".jar", ".apk", ".dmg", ".so", ".dylib"}
)
TABULAR_TEXT_EXTENSIONS = {".csv": ",", ".tsv": "\t"}
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}
_AVIF_BRANDS = {b"avif", b"avis"}
_EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"\xfe\xed\xfa", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


@dataclass(frozen=True, slots=True)
class MagicSniff:
    """What the bytes really are."""

    kind: str  # png | jpeg | gif | webp | bmp | tiff | ico | heic | avif | svg | pdf | docx
    #            xlsx | pptx | sqlite | csv | tsv | text
    mime: str
    lane: str  # text | tabular | image | document
    encoding: str | None = None  # text kinds only


def _ext(filename: str) -> str:
    name = filename.rsplit("/", 1)[-1].lower()
    return "." + name.rsplit(".", 1)[-1] if "." in name else ""


def _ooxml_kind(data: bytes) -> MagicSniff:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            listing = zf.namelist()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise ValidationError(f"corrupt ZIP container: {exc}") from exc
    if len(listing) > ZIP_MAX_MEMBERS:
        raise ValidationError(f"archive has too many members (> {ZIP_MAX_MEMBERS})")
    names = set(listing)
    if "word/document.xml" in names:
        return MagicSniff(
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "document",
        )
    if "xl/workbook.xml" in names:
        return MagicSniff(
            "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "tabular"
        )
    if "ppt/presentation.xml" in names:
        return MagicSniff(
            "pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "document",
        )
    raise UnsupportedMediaError("plain ZIP archives are not supported; upload the files directly")


def _decode_text(data: bytes) -> str | None:
    """UTF-8 (with/without BOM) or Latin-1/CP1252 text, else ``None`` (binary)."""
    from agent_harness.tools.base import decode_text_ex  # pure helper (stdlib only)

    decoded = decode_text_ex(data)
    return None if decoded is None else decoded.encoding


def detect_magic_mime(data: bytes, filename: str = "") -> MagicSniff:
    """Authoritative type detection from content bytes (extension only splits text kinds)."""
    head = data[:64]
    ext = _ext(filename)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return MagicSniff("png", "image/png", "image")
    if head.startswith(b"\xff\xd8\xff"):
        return MagicSniff("jpeg", "image/jpeg", "image")
    if head.startswith((b"GIF87a", b"GIF89a")):
        return MagicSniff("gif", "image/gif", "image")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return MagicSniff("webp", "image/webp", "image")
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return MagicSniff("tiff", "image/tiff", "image")
    if (
        head[:2] == b"BM"
        and len(data) >= 26
        and int.from_bytes(head[14:18], "little") in (12, 40, 52, 56, 64, 108, 124)
    ):
        return MagicSniff("bmp", "image/bmp", "image")
    if head[:4] == b"\x00\x00\x01\x00" and len(data) >= 22 and int.from_bytes(head[4:6], "little"):
        return MagicSniff("ico", "image/x-icon", "image")
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _AVIF_BRANDS:
            return MagicSniff("avif", "image/avif", "image")
        if brand in _HEIF_BRANDS:
            return MagicSniff("heic", "image/heic", "image")
    if b"%PDF-" in data[:1024]:
        return MagicSniff("pdf", "application/pdf", "document")
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return _ooxml_kind(data)
    if head.startswith(b"SQLite format 3\x00"):
        return MagicSniff("sqlite", "application/vnd.sqlite3", "tabular")
    if head.startswith(_EXECUTABLE_MAGIC):
        raise UnsupportedMediaError("executables are not accepted")
    encoding = _decode_text(data)
    if encoding is None:
        raise UnsupportedMediaError("unsupported binary file type")
    if ext in EXECUTABLE_EXTENSIONS:
        raise UnsupportedMediaError(f"unsupported file type '{ext}'")
    sample = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if ext == ".svg" or (
        sample.startswith((b"<?xml", b"<svg", b"<!--")) and b"<svg" in data[:4096].lower()
    ):
        return MagicSniff("svg", "image/svg+xml", "image", encoding)
    if ext in TABULAR_TEXT_EXTENSIONS:
        kind = ext[1:]
        mime = "text/csv" if kind == "csv" else "text/tab-separated-values"
        return MagicSniff(kind, mime, "tabular", encoding)
    mime = {
        ".json": "application/json",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".html": "text/html",
        ".htm": "text/html",
        ".xml": "application/xml",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
    }.get(ext, "text/plain")
    return MagicSniff("text", mime, "text", encoding)


# =========================================================================== zip / xml guards


def open_zip_safely(data: bytes) -> zipfile.ZipFile:
    """Open an OOXML container after the zip-bomb / encryption checks."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise ValidationError(f"corrupt ZIP container: {exc}") from exc
    infos = zf.infolist()
    if len(infos) > ZIP_MAX_MEMBERS:
        zf.close()
        raise ValidationError(f"archive has too many members (> {ZIP_MAX_MEMBERS})")
    total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            zf.close()
            raise ValidationError("encrypted archive entries are not supported")
        if info.file_size > ZIP_MAX_MEMBER_BYTES:
            zf.close()
            raise ValidationError(f"archive member {info.filename!r} is too large")
        total += info.file_size
        if total > ZIP_MAX_TOTAL_BYTES:
            zf.close()
            raise ValidationError("archive expands beyond the uncompressed size limit")
    return zf


def read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    """Read one member; sizes were validated by :func:`open_zip_safely` (and zipfile
    never decompresses beyond the declared size)."""
    try:
        return zf.read(name)
    except (zipfile.BadZipFile, KeyError, OSError, EOFError) as exc:
        raise ValidationError(f"corrupt archive member {name!r}") from exc


def parse_xml(data: bytes) -> Any:
    """Parse XML with ``defusedxml`` (entity expansion / external refs forbidden)."""
    try:
        return SafeET.fromstring(data)
    except DefusedXmlException as exc:
        raise ValidationError(f"forbidden XML construct ({type(exc).__name__})") from exc
    except SafeET.ParseError as exc:
        raise ValidationError(f"malformed XML: {exc}") from exc


# =========================================================================== images


def base64_len(n: int) -> int:
    return 4 * ((n + 2) // 3)


def has_alpha(im: Image.Image) -> bool:
    if im.mode in ("RGBA", "LA", "PA"):
        return im.getextrema()[-1][0] < 255 if im.mode == "RGBA" else True
    return im.mode == "P" and "transparency" in im.info


def open_image_safely(data: bytes) -> tuple[Image.Image, str]:
    """Verify + fully decode an image; returns ``(upright image, PIL format)``.

    The returned image keeps ``.format`` only if no EXIF rotation was applied.

    Rejects truncated / corrupt files, more than ``MAX_IMAGE_PIXELS`` pixels and more
    than ``MAX_IMAGE_FRAMES`` frames. EXIF orientation is applied.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        try:
            with Image.open(io.BytesIO(data)) as probe:
                width, height = probe.size
                if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                    raise ValidationError(
                        f"image is too large ({width}x{height} > {MAX_IMAGE_PIXELS} pixels)"
                    )
                if getattr(probe, "n_frames", 1) > MAX_IMAGE_FRAMES:
                    raise ValidationError(f"image has more than {MAX_IMAGE_FRAMES} frames")
                probe.verify()
            im = Image.open(io.BytesIO(data))
            fmt = im.format or ""
            im.load()  # full decode: catches truncation verify() cannot see
        except ValidationError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise ValidationError(f"unreadable or unsupported image: {exc}") from exc
        except (OSError, SyntaxError, ValueError, EOFError) as exc:
            raise ValidationError(f"corrupt or truncated image: {exc}") from exc
    try:
        orientation = im.getexif().get(0x0112, 1)
    except Exception:  # malformed EXIF must not reject an otherwise valid image
        orientation = 1
    if orientation in (None, 1):
        return im, fmt  # untouched: ``im.format`` stays set (lets callers reuse the bytes)
    try:
        upright = ImageOps.exif_transpose(im)
    except Exception:
        return im, fmt
    return (upright or im), fmt


def _fit(im: Image.Image, max_edge: int) -> Image.Image:
    w, h = im.size
    if max(w, h) <= max_edge:
        return im
    scale = max_edge / max(w, h)
    return im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)


def _png(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _jpeg(im: Image.Image, quality: int) -> bytes:
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGBA").convert("RGB") if has_alpha(im) else im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def normalize_image(
    im: Image.Image,
    *,
    original: bytes | None = None,
    original_format: str = "",
    max_edge: int = DISPLAY_MAX_EDGE,
    max_bytes: int = DISPLAY_MAX_BYTES,
) -> EncodedImage:
    """Provider-safe rendition: ``image/png`` or ``image/jpeg``, long edge <= ``max_edge``,
    base64 size <= ``max_bytes``.

    * transparency → PNG (downscaled further if still too big);
    * a small original PNG (<= 384 KiB) that already fits is reused byte-for-byte;
    * otherwise JPEG with a quality ladder (80 → 70 → 55 → 40), then 0.75x steps.
    """
    if getattr(im, "n_frames", 1) > 1:
        im.seek(0)
    if im.mode in ("I;16", "I", "F"):
        im = ImageOps.autocontrast(im.convert("I").point(lambda v: v / 256).convert("L"))
    if im.mode == "CMYK":
        im = im.convert("RGB")
    fitted = _fit(im, max_edge)
    if (
        original is not None
        and original_format.upper() == "PNG"
        and fitted is im
        and len(original) <= SMALL_PNG_KEEP_BYTES
        and base64_len(len(original)) <= max_bytes
    ):
        return EncodedImage(original, "image/png", im.width, im.height, reused_original=True)
    if has_alpha(fitted):
        current = fitted if fitted.mode in ("RGBA", "LA") else fitted.convert("RGBA")
        for _ in range(12):
            data = _png(current)
            if base64_len(len(data)) <= max_bytes:
                return EncodedImage(data, "image/png", current.width, current.height)
            current = current.resize(
                (max(1, int(current.width * 0.75)), max(1, int(current.height * 0.75))),
                Image.LANCZOS,
            )
        raise ValidationError("image could not be reduced below the display size limit")
    current = fitted
    for _ in range(12):
        for quality in JPEG_QUALITY_LADDER:
            data = _jpeg(current, quality)
            if base64_len(len(data)) <= max_bytes:
                return EncodedImage(data, "image/jpeg", current.width, current.height)
        current = current.resize(
            (max(1, int(current.width * 0.75)), max(1, int(current.height * 0.75))),
            Image.LANCZOS,
        )
    raise ValidationError("image could not be reduced below the display size limit")


# =========================================================================== port adapter

MIN_REGION_PX = 4
MAX_RENDER_EDGE_PX = 4_000  # pixmap cap before normalisation (A0 at 200 dpi is huge)


def _open_pdf(data: bytes) -> Any:
    import pymupdf

    if b"%PDF-" not in data[:1024]:
        raise ValidationError("not a PDF file")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ValidationError(f"unreadable PDF ({type(exc).__name__})") from exc
    if doc.needs_pass and not doc.authenticate(""):
        doc.close()
        raise ValidationError("PDF is password-protected")
    return doc


class PillowMediaProcessor:
    """``MediaProcessorPort`` over Pillow (images) and PyMuPDF (PDF rendering)."""

    def __init__(
        self, *, max_edge: int = DISPLAY_MAX_EDGE, max_bytes: int = DISPLAY_MAX_BYTES
    ) -> None:
        self._max_edge = max_edge
        self._max_bytes = max_bytes

    def inspect_image(
        self,
        auth: AuthContext,
        data: bytes,
        *,
        region: tuple[int, int, int, int] | None = None,
        rotate: int = 0,
    ) -> InspectedImage:
        require_auth(auth)
        if rotate not in (0, 90, 180, 270):
            raise ValidationError("rotate must be 0, 90, 180 or 270")
        im, _ = open_image_safely(data)
        width, height = im.size
        if region is not None:
            x1, y1, x2, y2 = region
            if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
                raise ValidationError(
                    f"region {list(region)} is outside the image bounds (0..{width}, "
                    f"0..{height}); use ORIGINAL pixel coordinates [x1, y1, x2, y2] with "
                    "x1 < x2 and y1 < y2"
                )
            if x2 - x1 < MIN_REGION_PX or y2 - y1 < MIN_REGION_PX:
                raise ValidationError(f"region must be at least {MIN_REGION_PX}x{MIN_REGION_PX} px")
            im = im.crop(region)  # crop BEFORE any downscaling: full-resolution detail
        if rotate:
            im = im.rotate(-rotate, expand=True)  # PIL rotates counter-clockwise
        encoded = normalize_image(im, max_edge=self._max_edge, max_bytes=self._max_bytes)
        return InspectedImage(width, height, im.width, im.height, encoded)

    def pdf_page_count(self, auth: AuthContext, data: bytes) -> int:
        require_auth(auth)
        doc = _open_pdf(data)
        try:
            return int(doc.page_count)
        finally:
            doc.close()

    def render_pdf_pages(
        self, auth: AuthContext, data: bytes, pages: Sequence[int], *, dpi: int
    ) -> list[RenderedPage]:
        import pymupdf

        require_auth(auth)
        doc = _open_pdf(data)
        out: list[RenderedPage] = []
        try:
            for n in pages:
                if not 1 <= n <= doc.page_count:
                    raise ValidationError(f"page {n} is out of range")
                page = doc.load_page(n - 1)
                rect = page.rect
                zoom = min(dpi / 72.0, MAX_RENDER_EDGE_PX / max(rect.width, rect.height, 1.0))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                encoded = normalize_image(im, max_edge=self._max_edge, max_bytes=self._max_bytes)
                out.append(RenderedPage(n, pix.width, pix.height, encoded))
        finally:
            doc.close()
        return out
