"""``MultimodalVisionPlugin``: ``inspect_image`` and ``render_document_page``.

Pure Python: imaging is delegated to a ``MediaProcessorPort`` (the Pillow / PyMuPDF
implementation, ``PillowMediaProcessor``, ships in the optional
``enterprise-agent-harness[multimodal]`` extra). Mount it like any tool plugin::

    from agent_harness.adapters.outbound.media_processing import PillowMediaProcessor

    MultimodalVisionPlugin(artifacts, PillowMediaProcessor())

Both tools return ``ToolOutput.images`` with wire bytes; the ``ToolDispatcher`` persists
the bytes as artifacts and keeps only byte-free ``image_refs`` on the tool_result node.
The media policy keeps tool images visible for the rest of the current turn only
(Golden Rule 1), so the model re-inspects when it needs a picture again.

* ``inspect_image(path, region=None, rotate=0)`` — loads the ORIGINAL upload (not the
  1568 px display copy), applies EXIF orientation, crops ``region=[x1, y1, x2, y2]`` (in
  original pixel coordinates) BEFORE downscaling — so small text stays legible — then
  rotates (clockwise) and normalises to <= 1568 px / <= 4 MiB PNG or JPEG.
* ``render_document_page(path, pages="1", dpi=150)`` — renders up to 4 PDF pages
  (``"7"``, ``"1-3"``, ``"2,5"``) at 72..200 DPI for scanned pages, charts and figures.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.artifact import normalize_virtual_path
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.llm import ImagePart
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.ports.media import MediaProcessorPort
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    ToolContext,
    ToolOutput,
    error,
    opt_int,
    opt_str,
    req_str,
    resolve_visible_file,
    schema,
)

__all__ = [
    "INSPECT_IMAGE_TOOL",
    "MAX_RENDER_PAGES",
    "RENDER_DOCUMENT_PAGE_TOOL",
    "VISION_PROMPT_FRAGMENT",
    "MultimodalVisionPlugin",
    "parse_page_spec",
]

MAX_RENDER_PAGES = 4
MIN_DPI, MAX_DPI, DEFAULT_DPI = 72, 200, 150
MAX_SOURCE_BYTES = 50 * 1024 * 1024

INSPECT_IMAGE_TOOL = ToolDefinition(
    name="inspect_image",
    description=(
        "Look at an image file from the workspace (uploads or generated files) at full "
        "fidelity. Optionally zoom into region=[x1, y1, x2, y2] in ORIGINAL pixel "
        "coordinates (crop happens before downscaling, so fine print stays readable) "
        "and/or rotate it clockwise by 90/180/270 degrees."
    ),
    parameters_schema=schema(
        {
            "path": {"type": "string", "description": "Virtual path of the image file."},
            "region": {
                "type": "array",
                "items": {"type": "integer", "minimum": 0},
                "minItems": 4,
                "maxItems": 4,
                "description": "Optional crop box [x1, y1, x2, y2] in original pixels.",
            },
            "rotate": {"type": "integer", "enum": [0, 90, 180, 270], "default": 0},
        },
        ["path"],
    ),
)

RENDER_DOCUMENT_PAGE_TOOL = ToolDefinition(
    name="render_document_page",
    description=(
        "Render PDF page(s) as images to SEE scanned pages, charts, diagrams or complex "
        "layouts that text extraction misses. pages: '7', '1-3' or '2,5' "
        f"(at most {MAX_RENDER_PAGES} pages per call)."
    ),
    parameters_schema=schema(
        {
            "path": {"type": "string", "description": "Virtual path of the PDF file."},
            "pages": {"type": "string", "default": "1"},
            "dpi": {"type": "integer", "minimum": MIN_DPI, "maximum": MAX_DPI, "default": 150},
        },
        ["path"],
    ),
)

VISION_PROMPT_FRAGMENT = (
    "- Images: user-attached images are shown to you directly (at most 1568 px on the long "
    "edge; a note gives the original size and the factor to map coordinates back). To read "
    "small text or details, call `inspect_image(path, region=[x1, y1, x2, y2])` with "
    "ORIGINAL pixel coordinates; use `rotate` (90/180/270, clockwise) for sideways scans. "
    "If an image was evicted from context, call `inspect_image(path)` instead of guessing.\n"
    "- Documents: read `/uploads/<id>/index.md` first. When it shows an EXTRACTION "
    "COVERAGE WARNING (scanned or chart pages), or a page's text looks incomplete, call "
    '`render_document_page(path, pages="3")` (max 4 pages per call) to see the page.\n'
    "- Tool images are only visible during the current turn; describe what you need from "
    "them in your answer."
)

_PAGE_PART = re.compile(r"^\s*(\d{1,5})\s*(?:-\s*(\d{1,5})\s*)?$")


def parse_page_spec(spec: str, page_count: int) -> list[int]:
    """1-based page numbers from ``"7"`` / ``"1-3"`` / ``"2,5"`` (validated, deduplicated)."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValidationError("pages must be like '7', '1-3' or '2,5'")
    pages: list[int] = []
    for part in spec.split(","):
        m = _PAGE_PART.match(part)
        if m is None:
            raise ValidationError(f"invalid page spec {part.strip()!r} (use '7', '1-3', '2,5')")
        lo = int(m.group(1))
        hi = int(m.group(2) or lo)
        if lo < 1 or hi < lo:
            raise ValidationError(f"invalid page range {part.strip()!r}")
        if hi > page_count:
            raise ValidationError(f"page {hi} is out of range (document has {page_count} pages)")
        if hi - lo > 1_000:
            raise ValidationError("page range is too large")
        for n in range(lo, hi + 1):
            if n not in pages:
                pages.append(n)
    return pages


def _region(args: Mapping[str, Any]) -> tuple[int, int, int, int] | None:
    raw = args.get("region")
    if raw is None:
        return None
    if (
        not isinstance(raw, list | tuple)
        or len(raw) != 4
        or not all(
            isinstance(v, int | float) and not isinstance(v, bool) and float(v).is_integer()
            for v in raw
        )
    ):
        raise ValidationError("region must be [x1, y1, x2, y2] (4 integers)")
    x1, y1, x2, y2 = (int(v) for v in raw)
    return x1, y1, x2, y2


class MultimodalVisionPlugin:
    """Tool plugin exposing ``inspect_image`` and ``render_document_page``."""

    plugin_id = "multimodal-vision"
    parallel_safe = ("inspect_image", "render_document_page")

    def __init__(self, artifacts: ArtifactStorePort, processor: MediaProcessorPort) -> None:
        self._artifacts = artifacts
        self._media = processor
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id,
            version="1.0.0",
            tools=(INSPECT_IMAGE_TOOL, RENDER_DOCUMENT_PAGE_TOOL),
            prompt_fragment=VISION_PROMPT_FRAGMENT,
        )
        self.handlers = {
            "inspect_image": self.inspect_image,
            "render_document_page": self.render_document_page,
        }

    async def _read(self, ctx: ToolContext, raw_path: str) -> tuple[str, Any, bytes] | ToolOutput:
        path = normalize_virtual_path(raw_path)
        found = await resolve_visible_file(self._artifacts, ctx, path)
        if found is None:
            return error(f"file not found: {path}")
        resolved, ref = found
        if ref.size_bytes > MAX_SOURCE_BYTES:
            return error(f"{resolved} is too large to inspect")
        return resolved, ref, await self._artifacts.get_bytes(ctx.auth, ref.artifact_id)

    # ------------------------------------------------------------------ inspect_image
    async def inspect_image(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        loaded = await self._read(ctx, req_str(args, "path", max_len=1024))
        if isinstance(loaded, ToolOutput):
            return loaded
        path, ref, data = loaded
        rotate = opt_int(args, "rotate", 0, lo=0, hi=270) or 0
        if rotate not in (0, 90, 180, 270):
            raise ValidationError("rotate must be 0, 90, 180 or 270")
        region = _region(args)
        try:
            result = await asyncio.to_thread(
                self._media.inspect_image, ctx.auth, data, region=region, rotate=rotate
            )
        except ValidationError as exc:
            return error(f"cannot inspect {path}: {exc}")
        enc = result.encoded
        image = ImagePart(
            artifact_id="",
            media_type=enc.media_type,
            filename=path.rsplit("/", 1)[-1],
            virtual_path=path,
            orig_width=result.source_width,
            orig_height=result.source_height,
            disp_width=enc.width,
            disp_height=enc.height,
            size_bytes=len(enc.data),
            source="tool",
            region=region,
            data=enc.data,
        )
        scale = result.source_width / enc.width if enc.width else 1.0
        lines = [f"Image {path}: original {result.full_width}x{result.full_height}."]
        if region is not None:
            lines.append(
                f"Showing region [{', '.join(map(str, region))}] "
                f"({result.source_width}x{result.source_height} px, cropped before downscaling)."
            )
        if rotate:
            lines.append(f"Rotated {rotate} degrees clockwise.")
        lines.append(f"Displayed at {enc.width}x{enc.height} (scale {scale:.2f}).")
        if not rotate and region is not None:
            lines.append(
                f"To map a displayed point (x, y) to the original image: "
                f"({region[0]} + x*{scale:.2f}, {region[1]} + y*{scale:.2f})."
            )
        elif not rotate and abs(scale - 1.0) > 1e-9:
            lines.append(f"Multiply displayed coordinates by {scale:.2f} to map to the original.")
        return ToolOutput(
            content=" ".join(lines),
            metadata={"virtual_path": path, "artifact_id": ref.artifact_id, "image": True},
            spill=False,
            images=(image,),
        )

    # ------------------------------------------------------------------ render_document_page
    async def render_document_page(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        loaded = await self._read(ctx, req_str(args, "path", max_len=1024))
        if isinstance(loaded, ToolOutput):
            return loaded
        path, ref, data = loaded
        spec = opt_str(args, "pages", "1") or "1"
        raw_dpi = args.get("dpi", DEFAULT_DPI)
        if isinstance(raw_dpi, bool) or not isinstance(raw_dpi, int | float):
            raise ValidationError("dpi must be a number")
        dpi = int(min(MAX_DPI, max(MIN_DPI, raw_dpi)))  # clamped, never rejected
        try:
            total = await asyncio.to_thread(self._media.pdf_page_count, ctx.auth, data)
        except ValidationError as exc:
            return error(f"cannot render {path}: {exc}")
        pages = parse_page_spec(spec, total)
        skipped = pages[MAX_RENDER_PAGES:]
        pages = pages[:MAX_RENDER_PAGES]
        try:
            rendered = await asyncio.to_thread(
                self._media.render_pdf_pages, ctx.auth, data, pages, dpi=dpi
            )
        except ValidationError as exc:
            return error(f"cannot render {path}: {exc}")
        name = path.rsplit("/", 1)[-1]
        images = tuple(
            ImagePart(
                artifact_id="",
                media_type=r.encoded.media_type,
                filename=f"{name}#page={r.page}",
                virtual_path=f"{path}#page={r.page}",
                orig_width=r.pixel_width,
                orig_height=r.pixel_height,
                disp_width=r.encoded.width,
                disp_height=r.encoded.height,
                size_bytes=len(r.encoded.data),
                source="tool",
                data=r.encoded.data,
            )
            for r in rendered
        )
        text = (
            f"Rendered page(s) {', '.join(map(str, pages))} of {path} ({total} pages) at {dpi} dpi."
        )
        if skipped:
            more = "…" if len(skipped) > 20 else ""
            text += (
                f" At most {MAX_RENDER_PAGES} pages per call: page(s) "
                f"{', '.join(map(str, skipped[:20]))}{more} were NOT rendered; call again for them."
            )
        return ToolOutput(
            content=text,
            metadata={"virtual_path": path, "artifact_id": ref.artifact_id, "pages": pages},
            spill=False,
            images=images,
        )
