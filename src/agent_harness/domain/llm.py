"""Provider-neutral LLM message model consumed by ``LLMEnginePort``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from agent_harness.domain.session import ToolCallRecord


class MessageRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class FinishReason(StrEnum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    ERROR = "error"


#: keys of a persisted image reference (``SessionNode.payload["image_refs"][i]``). The
#: raw bytes (``ImagePart.data``) are wire-only and are NEVER persisted.
IMAGE_REFS_KEY = "image_refs"
_REF_INT_FIELDS = (
    "orig_width",
    "orig_height",
    "disp_width",
    "disp_height",
    "size_bytes",
)


@dataclass(frozen=True, slots=True)
class ImagePart:
    """An image attached to a message: an artifact *reference* plus optional wire bytes.

    ``artifact_id`` points at the original upload / tool output in the ArtifactStore and
    ``display_artifact_id`` at its normalised (<= 1568 px, JPEG/PNG) rendition. ``data``
    is filled only at wire time (or by a tool for the current request) and is never
    written to the session tree.
    """

    artifact_id: str
    display_artifact_id: str | None = None
    media_type: str = "image/jpeg"
    filename: str = ""
    virtual_path: str = ""
    orig_width: int = 0
    orig_height: int = 0
    disp_width: int = 0
    disp_height: int = 0
    size_bytes: int = 0
    source: Literal["user", "tool"] = "user"
    region: tuple[int, int, int, int] | None = None
    data: bytes | None = field(default=None, repr=False, compare=False)

    @property
    def label(self) -> str:
        return self.virtual_path or self.filename or self.artifact_id or "image"

    @property
    def wire_artifact_id(self) -> str:
        return self.display_artifact_id or self.artifact_id

    def scale_note(self) -> str:
        """Coordinate hint so the model can map displayed pixels back to the original."""
        name = self.virtual_path or self.filename
        if (
            self.orig_width > 0
            and self.disp_width > 0
            and (self.orig_width != self.disp_width or self.orig_height != self.disp_height)
        ):
            return (
                f"[Image {name}: original {self.orig_width}x{self.orig_height}, displayed at "
                f"{self.disp_width}x{self.disp_height}. Multiply coordinates by "
                f"{self.orig_width / self.disp_width:.2f} to map to original.]"
            )
        if self.orig_width > 0:
            return f"[Image {name}: {self.orig_width}x{self.orig_height}]"
        return ""

    def to_ref(self) -> dict[str, Any]:
        """JSON-safe, byte-free reference for ``payload["image_refs"]``."""
        ref: dict[str, Any] = {
            "artifact_id": self.artifact_id,
            "display_artifact_id": self.display_artifact_id,
            "media_type": self.media_type,
            "filename": self.filename,
            "virtual_path": self.virtual_path,
            "source": self.source,
        }
        for key in _REF_INT_FIELDS:
            ref[key] = int(getattr(self, key))
        if self.region is not None:
            ref["region"] = list(self.region)
        return ref

    @classmethod
    def from_ref(cls, ref: Mapping[str, Any]) -> ImagePart | None:
        """Rebuild a reference from persisted JSON (``None`` if it is unusable)."""
        if not isinstance(ref, Mapping):
            return None
        aid = ref.get("artifact_id")
        if not isinstance(aid, str) or not aid:
            return None
        display = ref.get("display_artifact_id")
        ints: dict[str, int] = {}
        for key in _REF_INT_FIELDS:
            value = ref.get(key, 0)
            ints[key] = value if isinstance(value, int) and not isinstance(value, bool) else 0
        region_raw = ref.get("region")
        region: tuple[int, int, int, int] | None = None
        if (
            isinstance(region_raw, list | tuple)
            and len(region_raw) == 4
            and all(isinstance(v, int) and not isinstance(v, bool) for v in region_raw)
        ):
            region = (region_raw[0], region_raw[1], region_raw[2], region_raw[3])
        source = "tool" if ref.get("source") == "tool" else "user"
        return cls(
            artifact_id=aid,
            display_artifact_id=display if isinstance(display, str) and display else None,
            media_type=str(ref.get("media_type") or "image/jpeg"),
            filename=str(ref.get("filename") or ""),
            virtual_path=str(ref.get("virtual_path") or ""),
            source=source,
            region=region,
            **ints,
        )


def image_parts_from_refs(raw: Any) -> tuple[ImagePart, ...]:
    """Parse ``payload["image_refs"]`` defensively (unknown shapes are ignored)."""
    if not isinstance(raw, list | tuple):
        return ()
    parts = (ImagePart.from_ref(r) for r in raw)
    return tuple(p for p in parts if p is not None)


@dataclass(frozen=True, slots=True)
class LLMMessage:
    role: MessageRole
    content: str = ""
    tool_calls: tuple[ToolCallRecord, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    #: attached images (user uploads, or tool output such as ``inspect_image`` crops)
    images: tuple[ImagePart, ...] = ()


@dataclass(frozen=True, slots=True)
class LLMRequest:
    messages: tuple[LLMMessage, ...]
    tools: tuple[Mapping[str, Any], ...] = ()
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    allow_tool_calls: bool = True
    #: ``"none"`` keeps tool schemas in the request (KV-cache friendly) but forbids calls.
    tool_choice: str | None = None
    #: provider-neutral reasoning effort hint (``"low"`` | ``"medium"`` | ``"high"`` ...).
    reasoning_effort: str | None = None


@dataclass(frozen=True, slots=True)
class LLMUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    finish_reason: FinishReason
    tool_calls: tuple[ToolCallRecord, ...] = ()
    reasoning: str = ""
    usage: LLMUsage = field(default_factory=LLMUsage)
    #: the upstream provider stopped because of ``max_tokens`` (tool args may be cut off).
    truncated_by_length: bool = False


@dataclass(frozen=True, slots=True)
class LLMStreamDelta:
    text: str = ""
    reasoning: str = ""
    tool_call: ToolCallRecord | None = None
    finish_reason: FinishReason | None = None
    #: real token usage, carried on the terminal delta of a stream.
    usage: LLMUsage | None = None


#: key that marks tool-call arguments the model emitted as unparseable JSON. Such calls
#: must be rejected with a corrective error, never executed.
MALFORMED_ARGS_KEY = "__malformed_tool_arguments__"
MALFORMED_ERROR_KEY = "__parse_error__"


def malformed_arguments(raw: str, error: str) -> dict[str, Any]:
    return {MALFORMED_ARGS_KEY: raw[:4_000], MALFORMED_ERROR_KEY: error[:500]}


def is_malformed_arguments(arguments: Mapping[str, Any]) -> bool:
    return MALFORMED_ARGS_KEY in arguments
