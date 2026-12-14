"""Session virtual-filesystem tools: read_file, write_file, apply_patch, list_files.

All paths are normalised with ``normalize_virtual_path`` (rejects ``..``,
backslashes, control characters) and every operation is scoped to
``ctx.auth`` + ``ctx.session_id`` + the active branch via ``ArtifactStorePort``.
"""

from __future__ import annotations

import contextlib
import difflib
import json
import mimetypes
from collections.abc import Mapping
from typing import Any

from agent_harness.domain.artifact import (
    AttachmentStatus,
    is_read_only_virtual_path,
    normalize_virtual_path,
)
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.skill import ToolDefinition
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    CONTENT_SHA256,
    DEDUP_KEY,
    VIRTUAL_PATH,
    BuiltinTool,
    ToolContext,
    ToolOutput,
    TruncationMode,
    decode_text_ex,
    error,
    opt_int,
    req_str,
    resolve_visible_file,
    schema,
    sha256_bytes,
    visible_artifacts,
)

MAX_WRITE_BYTES = 10 * 1024 * 1024
#: opaque binary formats: a text write would silently corrupt them (Binary Write Guard)
BINARY_EXTENSIONS = frozenset(
    {
        ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".webp", ".gif",
        ".bmp", ".heic", ".avif", ".sqlite", ".db", ".zip",
    }
)  # fmt: skip
MAX_PATCH_EDITS = 50
# read_file pages itself below the dispatcher's dual limit (2,000 lines / 50 KB), with
# headroom for its own hint line, so it can tell the model exactly where to continue
# instead of being cut blindly.
MAX_READ_LINES = 1_990
MAX_READ_BYTES = 48 * 1024
MAX_DIFF_LINES = 120
DIFF_CONTEXT = 3

# Typographic look-alikes LLMs (and word processors) substitute for ASCII.
_FUZZY_CHARS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2033": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u00a0": " ",
        "\u2007": " ",
        "\u202f": " ",
    }
)


def _content_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "text/plain"


def _writable(path: str) -> str:
    normalized = normalize_virtual_path(path)
    if is_read_only_virtual_path(normalized):
        raise ValidationError(f"{normalized} is read-only (user uploads cannot be modified)")
    name = normalized.rsplit("/", 1)[-1].lower()
    ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    if ext in BINARY_EXTENSIONS:
        raise ValidationError(
            f"{normalized} is an opaque binary format ({ext}); write_file / apply_patch only "
            "produce text. Generate binary files with exec (e.g. python) instead."
        )
    return normalized


class FilesystemTools:
    def __init__(self, artifacts: ArtifactStorePort, *, show_diff: bool = False) -> None:
        """``show_diff`` appends the windowed unified diff to every apply_patch result
        (it is always in ``metadata['diff']`` and always shown for fuzzy matches)."""
        self._artifacts = artifacts
        self._show_diff = show_diff

    async def _load(self, ctx: ToolContext, path: str) -> tuple[Any, bytes] | None:
        files = await visible_artifacts(self._artifacts, ctx, prefix=path)
        ref = files.get(path)
        if ref is None:
            return None
        return ref, await self._artifacts.get_bytes(ctx.auth, ref.artifact_id)

    async def _load_lenient(self, ctx: ToolContext, path: str) -> tuple[Any, bytes, str] | None:
        """Like ``_load`` + the macOS Unicode-whitespace fallback (read-only use)."""
        found = await resolve_visible_file(self._artifacts, ctx, path)
        if found is None:
            return None
        resolved, ref = found
        return ref, await self._artifacts.get_bytes(ctx.auth, ref.artifact_id), resolved

    # ------------------------------------------------------------------ read_file
    async def read_file(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        path = normalize_virtual_path(req_str(args, "path", max_len=1024))
        offset = opt_int(args, "offset", 1, lo=1)
        limit = opt_int(args, "limit", None, lo=1, hi=100_000)
        loaded = await self._load_lenient(ctx, path)
        if loaded is None:
            return error(f"file not found: {path}")
        ref, data, path = loaded
        if ref.ingest_status is not AttachmentStatus.READY:
            return error(f"{path} is not ready yet (status: {ref.ingest_status})")
        content_sha = sha256_bytes(data)
        meta = {
            VIRTUAL_PATH: path,
            DEDUP_KEY: f"{path}#{offset}:{limit}",
            CONTENT_SHA256: content_sha,
            "artifact_id": ref.artifact_id,
        }
        if ref.content_type.startswith("image/"):
            return ToolOutput(
                content=(
                    f"[Image file: {path} ({ref.content_type}, {len(data)} bytes). "
                    "Use inspect_image to view it, if available.]"
                ),
                metadata={**meta, "image": True},
                spill=False,
            )
        decoded = decode_text_ex(data)
        if decoded is None:
            return error(f"{path} is a binary file ({ref.content_type}); use exec to inspect it")
        meta["encoding"] = decoded.encoding
        if decoded.bom:
            meta["bom"] = True
        lines = decoded.text.splitlines(keepends=True)
        start = (offset or 1) - 1
        if lines and start >= len(lines):
            return error(f"offset {offset} is beyond the end of {path} ({len(lines)} lines)")
        end = len(lines) if limit is None else min(len(lines), start + limit)
        selected, used = [], 0
        for line in lines[start:end]:
            size = len(line.encode("utf-8"))
            if len(selected) >= MAX_READ_LINES or (selected and used + size > MAX_READ_BYTES):
                break
            selected.append(line)
            used += size
        content = "".join(selected)
        shown_end = start + len(selected)
        if shown_end < end:  # cut by the page budget, not by the caller's own limit
            if content and not content.endswith("\n"):
                content += "\n"
            content += (
                f"[Showing lines {start + 1}-{shown_end} of {len(lines)}. "
                f"Use offset={shown_end + 1} to continue.]"
            )
            meta["next_offset"] = shown_end + 1
            meta["truncated"] = True
        return ToolOutput(
            content=content,
            metadata={**meta, "total_lines": len(lines)},
            truncation=TruncationMode.HEAD,
            spill=False,
        )

    # ------------------------------------------------------------------ write_file
    async def write_file(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        path = _writable(req_str(args, "path", max_len=1024))
        content = args.get("content")
        if not isinstance(content, str):
            raise ValidationError("argument 'content' must be a string")
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            return error(f"content exceeds {MAX_WRITE_BYTES} bytes")
        ref = await self._artifacts.put_bytes(
            ctx.auth,
            ctx.session_id,
            ctx.branch_id,
            path,
            data,
            _content_type(path),
            node_id=ctx.node_id,
        )
        return ToolOutput(
            content=f"Wrote {len(data)} bytes to {path}",
            metadata={VIRTUAL_PATH: path, "artifact_id": ref.artifact_id},
        )

    # ------------------------------------------------------------------ apply_patch
    async def apply_patch(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        """Atomic multi-edit patch.

        * every edit is matched against the ORIGINAL file (never against the output of
          an earlier edit); overlapping edits are rejected, the rest are applied in
          reverse offset order;
        * matching is progressive: exact, then CRLF-adapted, then fuzzy (trailing
          whitespace ignored, smart quotes / dashes / NBSP folded to ASCII). Only the
          matched span is rewritten, so untouched bytes stay exactly as they were;
        * the UTF-8 BOM, the legacy encoding and CRLF line endings survive the
          round-trip.
        """
        path = _writable(req_str(args, "path", max_len=1024))
        edits = normalize_edits(args)
        loaded = await self._load(ctx, path)
        if loaded is None:
            return error(f"file not found: {path}")
        ref, data = loaded
        decoded = decode_text_ex(data)
        if decoded is None:
            return error(f"{path} is not a text file")
        original = decoded.text
        crlf = _is_crlf(original)

        spans: list[tuple[int, int, str, int, str]] = []  # start, end, new, edit#, how
        for i, (old, new) in enumerate(edits, start=1):
            if crlf:
                new = _to_crlf(new)
            found = _locate(original, old, crlf)
            if isinstance(found, str):
                return error(f"edit #{i}: old_text {found} in {path}; nothing was written")
            start, end, how = found
            spans.append((start, end, new, i, how))
        ordered = sorted(spans)
        for prev, cur in zip(ordered, ordered[1:], strict=False):
            if cur[0] < prev[1]:
                return error(
                    f"edits #{prev[3]} and #{cur[3]} overlap in {path}; "
                    "merge them into one edit. Nothing was written."
                )
        text = original
        for start, end, new, _, _ in sorted(spans, reverse=True):
            text = text[:start] + new + text[end:]
        if text == original:
            return ToolOutput(
                content=f"No changes: the edits leave {path} unchanged",
                metadata={VIRTUAL_PATH: path, "artifact_id": ref.artifact_id},
            )
        payload, encoding = decoded.encode(text)
        new_ref = await self._artifacts.put_bytes(
            ctx.auth,
            ctx.session_id,
            ctx.branch_id,
            path,
            payload,
            ref.content_type,
            node_id=ctx.node_id,
        )
        diff = windowed_diff(original, text, path)
        fuzzy = [i for _, _, _, i, how in spans if how == "fuzzy"]
        metadata: dict[str, Any] = {
            VIRTUAL_PATH: path,
            "artifact_id": new_ref.artifact_id,
            "diff": diff,
            "encoding": encoding,
            "line_endings": "crlf" if crlf else "lf",
            "bom": bool(decoded.bom) and encoding == decoded.encoding,
        }
        if fuzzy:
            metadata["fuzzy_edits"] = fuzzy
        content = f"Applied {len(edits)} edit(s) to {path}"
        # The model must see what a fuzzy match actually changed; exact patches stay
        # terse unless the deployment opts into always showing the diff.
        if diff and (self._show_diff or fuzzy):
            note = f" (fuzzy match used for edit(s) {', '.join(map(str, fuzzy))})" if fuzzy else ""
            content += f"{note}\n{diff}"
        if encoding != decoded.encoding:
            content += f"\n[Note: file re-encoded from {decoded.encoding} to {encoding}]"
        return ToolOutput(content=content, metadata=metadata)

    # ------------------------------------------------------------------ list_files
    async def list_files(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        raw = args.get("prefix", "/")
        if not isinstance(raw, str):
            raise ValidationError("argument 'prefix' must be a string")
        prefix = "/" if raw.strip() in ("", "/") else normalize_virtual_path(raw)
        files = await visible_artifacts(self._artifacts, ctx, prefix=prefix)
        rows = [
            f"{p}\t{ref.size_bytes}\t{ref.content_type}\t{ref.ingest_status}"
            for p, ref in sorted(files.items())
            if p.startswith(prefix)
        ]
        if not rows:
            return ToolOutput(content=f"(no files under {prefix})")
        return ToolOutput(content="path\tsize_bytes\tcontent_type\tstatus\n" + "\n".join(rows))

    # ------------------------------------------------------------------ definitions
    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "read_file",
                    "Read a text file from this session's workspace. Supports 1-based line "
                    "'offset' and 'limit' for paging. Re-reading an unchanged file that is "
                    "still in context returns a short notice instead of the content.",
                    schema(
                        {
                            "path": {"type": "string"},
                            "offset": {"type": "integer", "minimum": 1},
                            "limit": {"type": "integer", "minimum": 1},
                        },
                        ["path"],
                    ),
                ),
                self.read_file,
                parallel_safe=True,
            ),
            BuiltinTool(
                ToolDefinition(
                    "write_file",
                    "Create or overwrite a file in this session's workspace (/uploads is read-only).",
                    schema(
                        {"path": {"type": "string"}, "content": {"type": "string"}},
                        ["path", "content"],
                    ),
                ),
                self.write_file,
            ),
            BuiltinTool(
                ToolDefinition(
                    "apply_patch",
                    "Apply text replacements to a workspace file. Each old_text must occur "
                    "exactly once in the ORIGINAL file (edits must not overlap); whitespace "
                    "at line ends and typographic quotes/dashes are matched leniently. The "
                    "patch is atomic (all edits or none) and keeps BOM / line endings.",
                    schema(
                        {
                            "path": {"type": "string"},
                            "edits": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "old_text": {"type": "string"},
                                        "new_text": {"type": "string"},
                                    },
                                    "required": ["old_text", "new_text"],
                                },
                            },
                        },
                        ["path", "edits"],
                    ),
                ),
                self.apply_patch,
            ),
            BuiltinTool(
                ToolDefinition(
                    "list_files",
                    "List files visible in this session's workspace on the active branch.",
                    schema({"prefix": {"type": "string"}}),
                ),
                self.list_files,
                parallel_safe=True,
            ),
        ]


# =========================================================================== patch helpers


def normalize_edits(args: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Tolerate common LLM schema quirks for ``edits``.

    Accepts a list of edit objects, a single edit object, a JSON string encoding
    either, or top-level ``old_text`` / ``new_text`` arguments. ``old_string`` /
    ``new_string`` aliases are accepted inside an edit.
    """
    raw: Any = args.get("edits")
    if raw is None and "old_text" in args:
        raw = {"old_text": args.get("old_text"), "new_text": args.get("new_text")}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValidationError("argument 'edits' is not valid JSON") from exc
    if isinstance(raw, Mapping):
        raw = raw.get("edits", [raw]) if "edits" in raw else [raw]
    if not isinstance(raw, list) or not raw or len(raw) > MAX_PATCH_EDITS:
        raise ValidationError(f"argument 'edits' must be a list of 1..{MAX_PATCH_EDITS} edits")
    out: list[tuple[str, str]] = []
    for i, edit in enumerate(raw, start=1):
        if isinstance(edit, str):
            with contextlib.suppress(ValueError):
                edit = json.loads(edit)
        if not isinstance(edit, Mapping):
            raise ValidationError(f"edit #{i} must be an object")
        old = edit.get("old_text", edit.get("old_string"))
        new = edit.get("new_text", edit.get("new_string"))
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValidationError(f"edit #{i} needs non-empty 'old_text' and string 'new_text'")
        out.append((old, new))
    return out


def _is_crlf(text: str) -> bool:
    crlf = text.count("\r\n")
    return crlf > 0 and crlf >= text.count("\n") - crlf


def _to_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _fold(text: str) -> tuple[str, list[int]]:
    """Fuzzy-normalise ``text``; also return normalised-index → original-index map.

    Trailing whitespace before each line break is dropped, CRLF folds to LF and
    typographic look-alikes fold to ASCII.
    """
    out: list[str] = []
    index: list[int] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in " \t\u00a0\u2007\u202f\r":
            j = i
            while j < n and text[j] in " \t\u00a0\u2007\u202f\r":
                j += 1
            if j == n or text[j] == "\n":
                i = j  # trailing whitespace (incl. the CR of CRLF): drop
                continue
            for k in range(i, j):
                out.append(" " if text[k] != "\t" else "\t")
                index.append(k)
            i = j
            continue
        out.append(ch.translate(_FUZZY_CHARS))
        index.append(i)
        i += 1
    return "".join(out), index


def _locate(text: str, old: str, crlf: bool) -> tuple[int, int, str] | str:
    """Find the unique span of ``old`` in ``text``: ``(start, end, how)`` or an error."""
    candidates = [old]
    if crlf and "\r\n" not in old and "\n" in old:
        candidates.append(_to_crlf(old))
    for cand in candidates:
        count = text.count(cand)
        if count == 1:
            start = text.index(cand)
            return start, start + len(cand), "exact"
        if count > 1:
            return f"found {count} times"
    folded, index = _fold(text)
    needle, _ = _fold(old)
    if not needle.strip():
        return "not found"
    first, eat_newline = folded.find(needle), False
    if first < 0:  # tolerate leading / trailing blank-line differences
        needle, eat_newline = needle.strip("\n"), old.endswith("\n")
        first = folded.find(needle)
    if first < 0:
        return "not found"
    if folded.find(needle, first + 1) >= 0:
        return f"found {folded.count(needle)} times (fuzzy)"
    start = index[first]
    end = index[first + len(needle) - 1] + 1
    # A match that ends a line swallows its trailing whitespace too, so the rewrite
    # does not leave dangling spaces before the original line break. Mid-line matches
    # keep the whitespace that separates them from the following text.
    if text[end - 1] != "\n":
        scan = end
        while scan < len(text) and text[scan] in " \t\u00a0\u2007\u202f":
            scan += 1
        if scan == len(text) or text[scan] in "\r\n":
            end = scan
    if eat_newline:  # old_text ended with a line break that was stripped for matching
        if text.startswith("\r\n", end):
            end += 2
        elif text.startswith("\n", end):
            end += 1
    return start, end, "fuzzy"


def windowed_diff(before: str, after: str, path: str, *, context: int = DIFF_CONTEXT) -> str:
    """Unified diff with ``context`` lines around each change, capped in size."""
    a = [line.rstrip("\r\n") for line in before.splitlines()]
    b = [line.rstrip("\r\n") for line in after.splitlines()]
    lines = list(difflib.unified_diff(a, b, f"a{path}", f"b{path}", n=context, lineterm=""))
    if len(lines) > MAX_DIFF_LINES:
        hidden = len(lines) - MAX_DIFF_LINES
        lines = [*lines[:MAX_DIFF_LINES], f"... [{hidden} more diff lines omitted]"]
    return "\n".join(lines)
