"""Pure value objects for image processing results (no imaging library here)."""

from __future__ import annotations

from dataclasses import dataclass, field

#: provider-safe display limits (Claude / OpenAI / vLLM all accept these)
DISPLAY_MAX_EDGE = 1568
DISPLAY_MAX_BYTES = 4 * 1024 * 1024  # measured as base64 length


@dataclass(frozen=True, slots=True)
class EncodedImage:
    """A provider-safe rendition: ``image/png`` or ``image/jpeg``."""

    data: bytes = field(repr=False)
    media_type: str
    width: int
    height: int
    reused_original: bool = False


@dataclass(frozen=True, slots=True)
class InspectedImage:
    """Result of crop / rotate / normalise on an original image."""

    full_width: int  # EXIF-upright original size
    full_height: int
    source_width: int  # size of the crop (after rotation) before downscaling
    source_height: int
    encoded: EncodedImage


@dataclass(frozen=True, slots=True)
class RenderedPage:
    page: int  # 1-based
    pixel_width: int  # rendered pixmap size before normalisation
    pixel_height: int
    encoded: EncodedImage
