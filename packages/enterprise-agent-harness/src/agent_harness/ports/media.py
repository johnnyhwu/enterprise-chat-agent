"""Media processing port: image crop / rotate / normalise and PDF page rendering.

Implemented by ``adapters/outbound/media_processing.PillowMediaProcessor`` (optional
``[multimodal]`` extra: pillow + pymupdf). Keeping imaging behind a port lets the
vision tools stay dependency-free and testable with fakes. Methods are synchronous,
CPU-bound transforms (callers run them in a worker thread); ``auth`` is carried so a
remote / quota-enforcing implementation can scope work to the verified caller.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.media import InspectedImage, RenderedPage


@runtime_checkable
class MediaProcessorPort(Protocol):
    def inspect_image(
        self,
        auth: AuthContext,
        data: bytes,
        *,
        region: tuple[int, int, int, int] | None = None,
        rotate: int = 0,
    ) -> InspectedImage:
        """Decode safely, apply EXIF orientation, crop ``region`` (original pixel
        coordinates, validated) BEFORE downscaling, rotate clockwise, normalise.
        Raises ``ValidationError`` for unreadable images / out-of-bounds regions."""
        ...

    def pdf_page_count(self, auth: AuthContext, data: bytes) -> int:
        """Raises ``ValidationError`` for non-PDF / encrypted input."""
        ...

    def render_pdf_pages(
        self, auth: AuthContext, data: bytes, pages: Sequence[int], *, dpi: int
    ) -> list[RenderedPage]: ...
