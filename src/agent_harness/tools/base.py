"""Shared contract for built-in tools.

Layering note: ``tools/`` and ``application/`` may each depend only on ``domain/``
and ``ports/``, so they never import each other. The dispatcher in
``application/tool_dispatcher.py`` therefore talks to tools *structurally*:

* a handler is ``async (ctx, args) -> ToolOutput | str``;
* ``ctx`` is any object exposing the ``ToolContext`` attributes below
  (``application.tool_dispatcher.ToolInvocationContext`` is the canonical one);
* ``ToolOutput`` is read by attribute name (``content``, ``is_error``,
  ``metadata``, ``truncation``, ``spill``, ``suspend``, ``images``).

Identity is *never* a tool argument: handlers take ``ctx.auth`` (the verified
``AuthContext``) and the dispatcher rejects any call whose arguments carry
identity fields before a handler is reached.

``ctx.tool_params`` / ``ctx.a2a_metadata`` (spec §18) are optional on hand-made
contexts: read them with :func:`tool_params_of` / :func:`a2a_metadata_for`.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from agent_harness.domain.artifact import ArtifactRef, normalize_unicode_filename
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.llm import ImagePart
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.storage import ArtifactStorePort

DEDUP_KEY = "dedup_key"
CONTENT_SHA256 = "content_sha256"
VIRTUAL_PATH = "virtual_path"


class TruncationMode(StrEnum):
    HEAD = "head"  # keep the beginning (read_file, grep, listings)
    TAIL = "tail"  # keep the end (exec: errors are at the bottom)
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ToolOutput:
    content: str
    is_error: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)
    truncation: TruncationMode = TruncationMode.HEAD
    spill: bool = True  # False for read_file: spilling would invite an infinite read loop
    suspend: bool = False  # True for ask_user: the turn pauses for human input
    #: images for the model (e.g. ``inspect_image`` crops). The dispatcher persists bytes
    #: as artifacts and stores only byte-free ``image_refs`` on the tool_result node.
    images: tuple[ImagePart, ...] = ()


#: alias: a tool's result type (``ToolOutput``) is often called a "tool result"
ToolResult = ToolOutput


class ToolContext(Protocol):
    """Per-call execution context supplied by the dispatcher (read-only)."""

    @property
    def auth(self) -> AuthContext: ...

    @property
    def session_id(self) -> str: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def tool_call_id(self) -> str: ...

    @property
    def branch_id(self) -> str: ...

    @property
    def node_id(self) -> str | None: ...

    @property
    def visible_node_ids(self) -> frozenset[str]: ...

    @property
    def visible_branch_ids(self) -> frozenset[str]: ...

    @property
    def tool_params(self) -> Mapping[str, Any]:
        """This tool's own per-turn parameters (``TurnPlan.tool_params[tool_name]``)."""
        ...

    @property
    def a2a_metadata(self) -> Mapping[str, Mapping[str, Any]]:
        """Per-Domain-Agent metadata, namespaced by agent name."""
        ...


ToolHandler = Callable[[Any, Mapping[str, Any]], Awaitable["ToolOutput | str"]]


@dataclass(frozen=True, slots=True)
class BuiltinTool:
    definition: ToolDefinition
    handler: ToolHandler
    parallel_safe: bool = False  # read-only tools may run concurrently


def tool_params_of(ctx: Any) -> Mapping[str, Any]:
    """The calling tool's own per-turn parameters (empty if the context has none)."""
    params = getattr(ctx, "tool_params", None)
    return params if isinstance(params, Mapping) else {}


def a2a_metadata_for(ctx: Any, agent_name: str) -> dict[str, Any]:
    """Scoped metadata for ONE Domain Agent as plain JSON data (empty if none planned)."""
    meta = getattr(ctx, "a2a_metadata", None)
    entry = meta.get(agent_name) if isinstance(meta, Mapping) else None
    return to_plain(entry) if isinstance(entry, Mapping) else {}


def to_plain(value: Any) -> Any:
    """Thaw frozen plan data (mapping proxies, tuples) into JSON-ready dicts / lists."""
    if isinstance(value, Mapping):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_plain(v) for v in value]
    return value


def error(message: str, **metadata: Any) -> ToolOutput:
    return ToolOutput(content=f"Error: {message}", is_error=True, metadata=metadata)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- argument parsing


def req_str(args: Mapping[str, Any], key: str, *, max_len: int = 200_000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value:
        raise ValidationError(f"argument '{key}' must be a non-empty string")
    if len(value) > max_len:
        raise ValidationError(f"argument '{key}' is too long")
    return value


def opt_str(args: Mapping[str, Any], key: str, default: str | None = None) -> str | None:
    value = args.get(key, default)
    if value is not None and not isinstance(value, str):
        raise ValidationError(f"argument '{key}' must be a string")
    return value


def opt_int(
    args: Mapping[str, Any], key: str, default: int | None, *, lo: int = 0, hi: int = 10_000_000
) -> int | None:
    """Optional bounded integer.

    LLM JSON emitters often send whole numbers as floats (``2.0``); those are coerced
    to ``int``. Fractional floats (``2.5``), booleans, NaN/inf and strings are rejected.
    """
    value = args.get(key, default)
    if value is None:
        return None
    if isinstance(value, float) and not isinstance(value, bool):
        if not math.isfinite(value) or not value.is_integer():
            raise ValidationError(f"argument '{key}' must be an integer in [{lo}, {hi}]")
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValidationError(f"argument '{key}' must be an integer in [{lo}, {hi}]")
    return value


def opt_bool(args: Mapping[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ValidationError(f"argument '{key}' must be a boolean")
    return value


def opt_str_list(args: Mapping[str, Any], key: str, *, max_items: int = 200) -> list[str]:
    value = args.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValidationError(f"argument '{key}' must be a list of strings")
    if len(value) > max_items:
        raise ValidationError(f"argument '{key}' has too many items")
    return value


def schema(properties: Mapping[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


# --------------------------------------------------------------------------- workspace view


async def visible_artifacts(
    artifacts: ArtifactStorePort, ctx: ToolContext, *, prefix: str = "/"
) -> dict[str, ArtifactRef]:
    """Latest artifact per virtual path that is visible on the active branch.

    Only artifacts bound to a node on the active path (or branch-level artifacts of
    a branch on that path) are visible, so files produced on an abandoned branch
    never leak into the current one (spec §5.1).
    """
    refs = await artifacts.list_visible(
        ctx.auth, ctx.session_id, sorted(ctx.visible_branch_ids), prefix=prefix
    )
    latest: dict[str, ArtifactRef] = {}
    for ref in refs:
        if ref.user_id != ctx.auth.user_id or ref.session_id != ctx.session_id:
            continue  # defence in depth: never trust an adapter blindly
        if ref.node_id is not None:
            if ref.node_id not in ctx.visible_node_ids:
                continue
        elif ref.branch_id not in ctx.visible_branch_ids:
            continue
        current = latest.get(ref.virtual_path)
        if current is None or _newer(ref, current):
            latest[ref.virtual_path] = ref
    return latest


async def resolve_visible_file(
    artifacts: ArtifactStorePort, ctx: ToolContext, path: str
) -> tuple[str, ArtifactRef] | None:
    """Exact visible path, else a UNIQUE sibling equal under Unicode normalisation.

    macOS names screenshots with U+202F (narrow no-break space) and office exports use
    U+00A0; models type an ASCII space. NFC + space folding bridges that gap without
    ever guessing between two candidates.
    """
    files = await visible_artifacts(artifacts, ctx, prefix=path)
    ref = files.get(path)
    if ref is not None:
        return path, ref
    parent = path.rsplit("/", 1)[0] + "/"
    wanted = normalize_unicode_filename(path)
    siblings = await visible_artifacts(artifacts, ctx, prefix=parent)
    matches = [
        (vp, r)
        for vp, r in siblings.items()
        if vp != path and normalize_unicode_filename(vp) == wanted
    ]
    return matches[0] if len(matches) == 1 else None


def _newer(a: ArtifactRef, b: ArtifactRef) -> bool:
    if a.created_at is None or b.created_at is None:
        return a.created_at is not None or b.created_at is None
    return a.created_at >= b.created_at


# --------------------------------------------------------------------------- text decoding

UTF8_BOM = b"\xef\xbb\xbf"
UTF16_LE_BOM = b"\xff\xfe"
UTF16_BE_BOM = b"\xfe\xff"
# C0 controls that legitimately appear in text files (tab, LF, VT, FF, CR, ESC).
_TEXT_CONTROLS = frozenset(b"\t\n\x0b\x0c\r\x1b")
_MAX_CONTROL_RATIO = 0.01


@dataclass(frozen=True, slots=True)
class DecodedText:
    """A decoded text file plus what is needed to write it back byte-faithfully."""

    text: str
    encoding: str  # "utf-8" | "utf-16-le" | "utf-16-be" | "cp1252" | "latin-1"
    bom: bytes = b""

    def encode(self, text: str) -> tuple[bytes, str]:
        """Encode ``text`` like the original (same BOM + encoding).

        A legacy single-byte file that now contains characters its code page cannot
        represent is upgraded to UTF-8 (lossless) instead of failing; the returned
        encoding says which one was used.
        """
        try:
            return self.bom + text.encode(self.encoding), self.encoding
        except UnicodeEncodeError:
            return text.encode("utf-8"), "utf-8"


def _looks_binary(text: str) -> bool:
    if "\x00" in text:
        return True
    if not text:
        return False
    controls = sum(1 for ch in text if ord(ch) < 0x20 and ord(ch) not in _TEXT_CONTROLS)
    return controls / len(text) > _MAX_CONTROL_RATIO


def decode_text_ex(data: bytes) -> DecodedText | None:
    """Decode workspace bytes as text, or ``None`` for genuine binary data.

    Order: UTF-8 BOM (stripped, remembered) → UTF-16 BOM → NUL bytes mean binary →
    strict UTF-8 → Windows-1252 / Latin-1 fallback for legacy enterprise CSV/text
    exports. Every candidate is rejected if it is dominated by control characters.
    """
    if data.startswith(UTF8_BOM):
        try:
            text = data[len(UTF8_BOM) :].decode("utf-8")
        except UnicodeDecodeError:
            return None
        return None if _looks_binary(text) else DecodedText(text, "utf-8", UTF8_BOM)
    for bom, enc in ((UTF16_LE_BOM, "utf-16-le"), (UTF16_BE_BOM, "utf-16-be")):
        if data.startswith(bom):
            try:
                text = data[len(bom) :].decode(enc)
            except UnicodeDecodeError:
                return None
            return None if _looks_binary(text) else DecodedText(text, enc, bom)
    if b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        return None if _looks_binary(text) else DecodedText(text, "utf-8")
    for enc in ("cp1252", "latin-1"):
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        # C1 controls (U+0080..U+009F) only appear in Latin-1 decodes of binary junk
        c1 = sum(1 for ch in text if 0x80 <= ord(ch) <= 0x9F)
        if _looks_binary(text) or c1 / max(len(text), 1) > _MAX_CONTROL_RATIO:
            return None
        return DecodedText(text, enc)
    return None


def decode_text(data: bytes) -> str | None:
    """Text content of ``data`` (BOM stripped), or ``None`` if it is binary."""
    decoded = decode_text_ex(data)
    return None if decoded is None else decoded.text
