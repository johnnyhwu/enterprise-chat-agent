"""Tool registry + dispatcher (spec §4.1 Layer 4, §6.4, §7.1).

Responsibilities of ``ToolDispatcher.dispatch``:

1. **Identity guard** — reject any call whose arguments contain identity fields
   (``user_id``, ``auth``, ``sso_token`` …, at any depth). Handlers only ever see
   the verified ``AuthContext`` via the invocation context (defence line 1).
2. **AAA visibility** — tools from a plugin with ``required_scope`` are invisible
   and un-callable without that grant; MCP-style tools need ``allows_tool``.
3. **PreToolHook** — may rewrite arguments (re-guarded) or short-circuit.
4. **Handler execution** with error isolation (exceptions become error results;
   ``asyncio.CancelledError`` propagates so force-steer can interrupt).
5. **Dual-limit truncation** — 2,000 lines / 50 KB, head- or tail-preserving;
   the full output spills to ``ArtifactStorePort`` and the result names its
   virtual path (``read_file`` never spills, it pages instead).
6. **Visibility-verified Read-Dedup** — see ``ReadDedupIndex``.
7. **AfterToolHook** — may rewrite the content (e.g. redaction) / collect evidence.
8. **Result hygiene** — a blank result becomes ``(<tool> completed with no output)``
   (some providers reject empty tool messages and models loop on them), and output
   of *untrusted* tools (``ToolDefinition.untrusted_output=True`` for any name, ``mcp_*``,
   any AAA-grant-gated MCP-style tool …) is fenced in
   ``<untrusted_tool_result source="...">`` with any embedded delimiter neutralised.

Per-turn plan (spec §18): tools named in ``ctx.disabled_tools`` or owned by a plugin in
``ctx.disabled_plugins`` are invisible and un-callable exactly like un-granted tools.
``dispatch(..., tool_params=...)`` takes the turn's namespaced ``{tool_name: params}``
map and hands each handler ONLY its own entry as ``ctx.tool_params``.

LLM ergonomics: a hallucinated ``{"arguments": {...}}`` double-wrap is unwrapped
when the tool has no ``arguments`` parameter, and an unknown tool name gets a
"Did you mean ...?" hint drawn only from tools visible to the caller.

``dispatch_batch`` partitions mixed batches into consecutive groups: parallel-safe
calls run concurrently, a non-parallel-safe call runs alone, and an opt-in
``path_scoped`` writer may join a parallel group only when its paths do not overlap
any path already in the group (order between conflicting calls is preserved).

Tools are registered structurally (see ``agent_harness.tools.base``): the
application layer never imports ``tools/``.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from agent_harness.application.hook_bus import HookBus, HookPoint
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import (
    HarnessError,
    HookExecutionError,
    NotFoundError,
    ValidationError,
)
from agent_harness.domain.llm import IMAGE_REFS_KEY, ImagePart
from agent_harness.domain.session import NodeType, SessionNode, ToolCallRecord, ToolResultRecord
from agent_harness.domain.skill import ToolDefinition, ToolSideEffect
from agent_harness.ports.storage import ArtifactStorePort

logger = logging.getLogger(__name__)

IDENTITY_ARG_KEYS = frozenset(
    {"user_id", "userid", "user", "auth", "auth_context", "sso_token", "owner_id", "tenant_id"}
)
SPILL_DIR = "/.tool_outputs"
#: spills of untrusted tool outputs live here; anything read back from under this
#: prefix is fenced again, whichever tool reads it (no fence bypass via ``read_file``)
UNTRUSTED_SPILL_DIR = f"{SPILL_DIR}/untrusted"
#: the identity guard fails closed past this argument-nesting depth
MAX_IDENTITY_SCAN_DEPTH = 8
IDENTITY_DEPTH_HIT = "<nesting too deep>"
#: tool images (``ToolOutput.images`` with raw bytes) are persisted here, bound to the
#: issuing assistant node; the tool_result node stores only byte-free ``image_refs``
TOOL_IMAGE_DIR = "/.tool_images"
MAX_TOOL_IMAGES = 8
_IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
DEDUP_NOTICE = "[File unchanged since last read: {path}]"
SKIPPED_FOR_HITL = "Skipped: the turn paused to wait for the user's answer before this call ran."
EMPTY_RESULT = "({tool_name} completed with no output)"
NON_IDEMPOTENT_REPLAY_NOTICE = (
    "WARNING: this non-idempotent write tool call ('{tool_name}') was already dispatched "
    "before an unexpected interruption and its completion was not confirmed. To prevent "
    "duplicate side effects, it was NOT re-executed. Inspect the current external state "
    "or confirm with the user before proceeding."
)
UNTRUSTED_TAG = "untrusted_tool_result"
# DEPRECATED legacy (pre-v0.2.1) name list, kept ONLY for backwards compatibility with
# registrations that predate ``ToolDefinition.untrusted_output``. Do NOT add names here:
# declare ``untrusted_output=True`` on the tool (honoured for any name), use the ``mcp_*``
# prefix, or gate the tool behind an AAA tool grant. Scheduled for removal.
DEFAULT_UNTRUSTED_TOOLS = frozenset({"search_tkms", "call_agent", "web_search", "web_fetch"})
DEFAULT_UNTRUSTED_PREFIXES = ("mcp_",)
PATH_ARG_KEYS = ("path", "virtual_path", "file", "filename", "output_path", "prefix")
PATH_LIST_ARG_KEYS = ("paths", "files")

ToolHandler = Callable[[Any, Mapping[str, Any]], Awaitable[Any]]


# =========================================================================== context


@dataclass(frozen=True, slots=True)
class ToolInvocationContext:
    """Satisfies ``agent_harness.tools.base.ToolContext`` structurally."""

    auth: AuthContext
    session_id: str
    turn_id: str
    branch_id: str
    node_id: str | None = None  # assistant node that issued the call (binds new artifacts)
    visible_node_ids: frozenset[str] = frozenset()
    visible_branch_ids: frozenset[str] = frozenset()
    tool_call_id: str = ""
    #: Deterministic idempotency key injected for ``IDEMPOTENT_WRITE`` tools (spec §21.3)
    idempotency_key: str = ""
    #: Tool call IDs already dispatched before crash/replay (protects ``NON_IDEMPOTENT_WRITE``)
    prior_dispatched_call_ids: frozenset[str] = frozenset()
    #: THIS tool's pass-through parameters only (``TurnPlan.tool_params[tool_name]``)
    tool_params: Mapping[str, Any] = field(default_factory=dict)
    #: per-Domain-Agent metadata (``{agent_name: {...}}``); an A2A router forwards one entry
    a2a_metadata: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    disabled_tools: frozenset[str] = frozenset()
    disabled_plugins: frozenset[str] = frozenset()
    run_mode: str = "interactive"

    def for_call(
        self,
        tool_call_id: str,
        *,
        tool_params: Mapping[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> ToolInvocationContext:
        if tool_params is None:
            return replace(self, tool_call_id=tool_call_id, idempotency_key=idempotency_key)
        return replace(
            self,
            tool_call_id=tool_call_id,
            idempotency_key=idempotency_key,
            tool_params=MappingProxyType(dict(tool_params)),
        )

    def tool_enabled(self, tool: RegisteredTool) -> bool:
        allowed = tool.definition.allowed_run_modes
        if allowed is not None and self.run_mode not in allowed:
            return False
        return tool.name not in self.disabled_tools and tool.plugin_id not in self.disabled_plugins


# =========================================================================== truncation


@dataclass(frozen=True, slots=True)
class TruncationLimits:
    max_lines: int = 2_000
    max_bytes: int = 50 * 1024


@dataclass(frozen=True, slots=True)
class Truncated:
    content: str
    truncated: bool
    kept_lines: int
    total_lines: int
    kept_bytes: int
    total_bytes: int


def _fit(lines: Iterable[str], limits: TruncationLimits) -> list[str]:
    kept: list[str] = []
    used = 0
    for line in lines:
        size = len(line.encode("utf-8"))
        if len(kept) >= limits.max_lines or used + size > limits.max_bytes:
            if not kept:  # a single giant line: cut by bytes on a character boundary
                cut = line.encode("utf-8")[: limits.max_bytes].decode("utf-8", errors="ignore")
                kept.append(cut)
            break
        kept.append(line)
        used += size
    return kept


def truncate_text(text: str, mode: str, limits: TruncationLimits) -> Truncated:
    """Dual-limit truncation; ``mode`` is ``head`` (keep start) or ``tail`` (keep end)."""
    total_bytes = len(text.encode("utf-8"))
    lines = text.splitlines(keepends=True)
    if mode == "none" or (len(lines) <= limits.max_lines and total_bytes <= limits.max_bytes):
        return Truncated(text, False, len(lines), len(lines), total_bytes, total_bytes)
    if mode == "tail":
        kept = list(reversed(_fit(reversed(lines), limits)))
        if kept and len(kept[0]) and kept[0] not in lines:  # byte-cut giant last line: keep its end
            raw = lines[-1].encode("utf-8")[-limits.max_bytes :]
            kept = [raw.decode("utf-8", errors="ignore")]
    else:
        kept = _fit(lines, limits)
    content = "".join(kept)
    return Truncated(
        content, True, len(kept), len(lines), len(content.encode("utf-8")), total_bytes
    )


# =========================================================================== read-dedup


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DedupEntry:
    tool_call_id: str
    content_sha256: str
    result_sha256: str
    virtual_path: str


class ReadDedupIndex:
    """Visibility-verified read de-duplication (spec §6.4).

    For each ``(virtual_path, offset, limit)`` key we remember the read's
    ``(tool_call_id, content_sha256, result_sha256)``. A repeat read is answered
    with a short notice only if **all three** hold:

    1. the earlier ``tool_call_id`` is still in the projection actually sent to
       the LLM (compaction or a branch switch removes it → full re-read);
    2. that visible tool result still hashes to ``result_sha256`` (it was not
       replaced or truncated differently);
    3. the file's current ``content_sha256`` equals the recorded one (it was not
       modified by write_file / apply_patch / exec).

    The index is rebuilt from the projected session nodes every iteration, so it
    carries no cross-request state (stateless pods, defence line 6).

    ``pruned_call_ids`` are tool results that the Pre-LLM pruner replaced with a stub
    (compaction ``pruned_tool_results``): the raw node still sits in the projection,
    but the LLM only sees the stub, so those reads must never count as visible.
    """

    def __init__(self) -> None:
        self._entries: dict[str, DedupEntry] = {}
        self._visible_results: dict[str, str] = {}

    @classmethod
    def from_projection(
        cls,
        nodes: Iterable[SessionNode],
        pruned_call_ids: Collection[str] | None = None,
    ) -> ReadDedupIndex:
        index = cls()
        pruned = frozenset(pruned_call_ids or ())
        for node in nodes:
            if node.node_type is not NodeType.TOOL_RESULT:
                continue
            payload = node.payload
            call_id = payload.get("tool_call_id")
            content = payload.get("content")
            if not isinstance(call_id, str) or not isinstance(content, str):
                continue
            if call_id in pruned:
                continue
            index._visible_results[call_id] = sha256_text(content)
            meta = payload.get("metadata") or {}
            key, csha, rsha = (
                meta.get("dedup_key"),
                meta.get("content_sha256"),
                meta.get("result_sha256"),
            )
            if all(isinstance(v, str) for v in (key, csha, rsha)):
                index._entries[key] = DedupEntry(
                    call_id, csha, rsha, str(meta.get("virtual_path", ""))
                )
        return index

    def lookup(self, key: str, content_sha256: str) -> DedupEntry | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        visible_hash = self._visible_results.get(entry.tool_call_id)
        if visible_hash is None or visible_hash != entry.result_sha256:
            return None
        if entry.content_sha256 != content_sha256:
            return None
        return entry

    def record(
        self, key: str, tool_call_id: str, content_sha256: str, result: str, path: str
    ) -> str:
        result_sha = sha256_text(result)
        self._entries[key] = DedupEntry(tool_call_id, content_sha256, result_sha, path)
        self._visible_results[tool_call_id] = result_sha
        return result_sha

    def __len__(self) -> int:
        return len(self._entries)


# =========================================================================== registry


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    definition: ToolDefinition
    handler: ToolHandler
    plugin_id: str = "core"
    required_scope: str | None = None
    requires_tool_grant: bool = False  # MCP-style tools gated by CapabilitySet.allows_tool
    parallel_safe: bool = False
    timeout_seconds: float | None = None
    untrusted: bool = False  # output comes from outside the trust boundary
    path_scoped: bool = False  # side effects confined to the paths named in its args

    @property
    def name(self) -> str:
        return self.definition.name

    def accepts_argument(self, key: str) -> bool:
        props = (self.definition.parameters_schema or {}).get("properties") or {}
        return isinstance(props, Mapping) and key in props

    def visible_to(self, auth: AuthContext) -> bool:
        caps = auth.capabilities
        if not caps.has_scope(self.required_scope):
            return False
        return not self.requires_tool_grant or caps.allows_tool(self.name)


_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_\-]{0,63}$")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        definition: ToolDefinition,
        handler: ToolHandler,
        *,
        plugin_id: str = "core",
        required_scope: str | None = None,
        requires_tool_grant: bool = False,
        parallel_safe: bool = False,
        timeout_seconds: float | None = None,
        replace: bool = False,
        untrusted: bool | None = None,
        path_scoped: bool = False,
    ) -> RegisteredTool:
        if not isinstance(definition, ToolDefinition):
            raise ValidationError("definition must be a ToolDefinition")
        if not _TOOL_NAME_RE.fullmatch(definition.name):
            raise ValidationError(f"invalid tool name {definition.name!r}")
        if not callable(handler):
            raise ValidationError(f"handler for {definition.name!r} is not callable")
        if definition.name in self._tools and not replace:
            raise ValidationError(f"tool {definition.name!r} is already registered")
        tool = RegisteredTool(
            definition,
            handler,
            plugin_id,
            required_scope,
            requires_tool_grant,
            parallel_safe,
            timeout_seconds,
            _resolve_untrusted(definition, requires_tool_grant, untrusted),
            path_scoped,
        )
        self._tools[definition.name] = tool
        return tool

    def register_builtin(self, tools: Iterable[Any], *, plugin_id: str = "core") -> None:
        """Register objects exposing ``definition``, ``handler``, ``parallel_safe``."""
        for t in tools:
            self.register(
                t.definition,
                t.handler,
                plugin_id=plugin_id,
                parallel_safe=bool(getattr(t, "parallel_safe", False)),
                untrusted=getattr(t, "untrusted", None),
                path_scoped=bool(getattr(t, "path_scoped", False)),
            )

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def unregister_plugin(self, plugin_id: str) -> int:
        names = [n for n, t in self._tools.items() if t.plugin_id == plugin_id]
        for n in names:
            del self._tools[n]
        return len(names)

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def visible_tools(self, auth: AuthContext) -> list[RegisteredTool]:
        return [self._tools[n] for n in sorted(self._tools) if self._tools[n].visible_to(auth)]

    def visible_definitions(self, auth: AuthContext) -> list[ToolDefinition]:
        return [t.definition for t in self.visible_tools(auth)]

    def enabled_tools(
        self,
        auth: AuthContext,
        *,
        disabled_tools: Collection[str] = (),
        disabled_plugins: Collection[str] = (),
        run_mode: str | None = None,
    ) -> list[RegisteredTool]:
        """Visible tools minus those switched off for the turn (``TurnPlan`` / ``run_mode``)."""
        return [
            t
            for t in self.visible_tools(auth)
            if t.name not in disabled_tools
            and t.plugin_id not in disabled_plugins
            and (
                run_mode is None
                or t.definition.allowed_run_modes is None
                or run_mode in t.definition.allowed_run_modes
            )
        ]

    def builtin_names(self, *, plugin_id: str = "core") -> frozenset[str]:
        """Names of the built-in tools (for the 2-segment, cache-stable tool ordering)."""
        return frozenset(n for n, t in self._tools.items() if t.plugin_id == plugin_id)

    def suggest(
        self,
        name: str,
        auth: AuthContext,
        *,
        exclude: Callable[[RegisteredTool], bool] | None = None,
    ) -> str | None:
        """Closest *visible* tool name for a typo (never reveals hidden tools)."""
        visible = [t.name for t in self.visible_tools(auth) if exclude is None or not exclude(t)]
        if not visible or not isinstance(name, str) or not name:
            return None
        key = _name_key(name)
        for candidate in visible:
            if _name_key(candidate) == key:
                return candidate
        keyed = {_name_key(c): c for c in visible}
        match = difflib.get_close_matches(key, list(keyed), n=1, cutoff=0.75)
        return keyed[match[0]] if match else None


def _name_key(name: str) -> str:
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.sub(r"[^a-z0-9]", "", snake.lower())


def is_untrusted_tool_name(name: str) -> bool:
    """Name-based heuristic (``mcp_*`` prefix + the deprecated legacy name list).

    Prefer declaring ``ToolDefinition(untrusted_output=True)`` on the tool itself: the
    registry honours it for ANY tool name, so the core never needs to learn new names.
    """
    return name in DEFAULT_UNTRUSTED_TOOLS or name.startswith(DEFAULT_UNTRUSTED_PREFIXES)


def _resolve_untrusted(
    definition: ToolDefinition, requires_tool_grant: bool, explicit: bool | None
) -> bool:
    """Whether a tool's output must be fenced as ``<untrusted_tool_result>``.

    1. ``definition.untrusted_output=True`` is authoritative and can never be downgraded
       by a registration flag (a plugin declaring external content stays fenced);
    2. otherwise an explicit ``register(..., untrusted=...)`` wins;
    3. otherwise generic heuristics: ``mcp_*`` / legacy names, or an AAA tool grant
       (MCP-style tools gated by ``CapabilitySet.allows_tool`` return external content).
    """
    if definition.untrusted_output:
        return True
    if explicit is not None:
        return explicit
    return is_untrusted_tool_name(definition.name) or requires_tool_grant


_UNTRUSTED_TAG_RE = re.compile(
    r"<(\s*/?\s*)(" + r"[\s\u200b-\u200f\u2060\ufeff]*".join(UNTRUSTED_TAG) + r")",
    re.IGNORECASE,
)


def neutralize_untrusted_delimiters(text: str) -> str:
    """Defuse any opening/closing ``untrusted_tool_result`` tag inside untrusted text
    (case-insensitive, tolerant of whitespace and zero-width characters)."""
    return _UNTRUSTED_TAG_RE.sub(lambda m: "&lt;" + m.group(1) + m.group(2), text)


def wrap_untrusted(source: str, content: str) -> str:
    safe_source = re.sub(r"[^A-Za-z0-9_.:\-]", "_", source)[:128]
    return (
        f'<{UNTRUSTED_TAG} source="{safe_source}">\n'
        f"{neutralize_untrusted_delimiters(content)}\n"
        f"</{UNTRUSTED_TAG}>"
    )


def unwrap_arguments(tool: RegisteredTool, args: Mapping[str, Any]) -> Mapping[str, Any]:
    """Undo a hallucinated ``{"arguments": {...}}`` (or JSON-string) double wrap."""
    if set(args) != {"arguments"} or tool.accepts_argument("arguments"):
        return args
    inner: Any = args["arguments"]
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            return args
    return inner if isinstance(inner, Mapping) else args


def call_paths(args: Mapping[str, Any]) -> frozenset[str] | None:
    """Workspace paths named by a call's arguments (``None`` if none are named)."""
    found: set[str] = set()
    for key in PATH_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            found.add(_norm_path(value))
    for key in PATH_LIST_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, list | tuple):
            found.update(_norm_path(v) for v in value if isinstance(v, str) and v.strip())
    return frozenset(found) or None


def _norm_path(path: str) -> str:
    p = "/" + path.strip().strip("/")
    return re.sub(r"/+", "/", p)


def paths_overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    for x in a:
        for y in b:
            if x == y or x == "/" or y == "/" or y.startswith(x + "/") or x.startswith(y + "/"):
                return True
    return False


def partition_batch(
    calls: Sequence[ToolCallRecord], registry: ToolRegistry
) -> list[list[ToolCallRecord]]:
    """Split a batch into consecutive groups that are safe to run concurrently.

    ``[read A, read B, write C, read D]`` → ``[[read A, read B], [write C], [read D]]``.
    Unknown and non-parallel-safe tools always run alone. A ``path_scoped`` writer
    joins the current group only if its paths are disjoint from every path the group
    touches; a reader joins unless it overlaps a path written in the group.
    """
    groups: list[list[ToolCallRecord]] = []
    current: list[ToolCallRecord] = []
    reads: set[str] = set()
    writes: set[str] = set()
    unbounded_read = False  # a parallel-safe reader with no path (e.g. search)

    def flush() -> None:
        nonlocal current, unbounded_read
        if current:
            groups.append(current)
        current = []
        reads.clear()
        writes.clear()
        unbounded_read = False

    for call in calls:
        tool = registry.get(call.tool_name)
        args = call.arguments if isinstance(call.arguments, Mapping) else {}
        paths = call_paths(args)
        if tool is not None and tool.parallel_safe:
            # a path-less (unbounded) reader may touch anything a pending writer writes
            if writes and (paths is None or paths_overlap(paths, writes)):
                flush()
            current.append(call)
            if paths is None:
                unbounded_read = True
            else:
                reads.update(paths)
        elif tool is not None and tool.path_scoped and paths is not None:
            if unbounded_read or paths_overlap(paths, reads | writes):
                flush()
            current.append(call)
            writes.update(paths)
        else:
            flush()
            groups.append([call])
    flush()
    return groups


# =========================================================================== dispatcher


@dataclass(frozen=True, slots=True)
class DispatchResult:
    record: ToolResultRecord
    metadata: Mapping[str, Any] = field(default_factory=dict)
    suspended: bool = False
    truncated: bool = False
    spilled_path: str | None = None
    dedup_hit: bool = False
    #: byte-free image references (``ImagePart.to_ref()``); NEVER raw bytes / base64
    image_refs: tuple[Mapping[str, Any], ...] = ()

    def node_payload(self) -> dict[str, Any]:
        """Payload for the ``tool_result`` session node."""
        payload: dict[str, Any] = {
            "tool_call_id": self.record.tool_call_id,
            "tool_name": self.record.tool_name,
            "content": self.record.content,
            "is_error": self.record.is_error,
            "metadata": dict(self.metadata),
        }
        if self.image_refs:
            payload[IMAGE_REFS_KEY] = [dict(r) for r in self.image_refs]
        return payload


def _identity_key(key: str) -> str:
    """Case / separator-insensitive key form: ``tenantId`` / ``user-id`` → ``tenantid`` / ``userid``."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


_NORMALIZED_IDENTITY_KEYS = frozenset(_identity_key(k) for k in IDENTITY_ARG_KEYS)


def find_identity_args(value: Any, *, _depth: int = 0) -> list[str]:
    """Return identity-looking keys anywhere in the argument tree.

    Nesting deeper than :data:`MAX_IDENTITY_SCAN_DEPTH` is itself reported as a hit
    (fail closed): an unscanned subtree could hide a forged identity field.
    """
    if _depth > MAX_IDENTITY_SCAN_DEPTH:
        return [IDENTITY_DEPTH_HIT] if isinstance(value, Mapping | list | tuple) else []
    found: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and _identity_key(k) in _NORMALIZED_IDENTITY_KEYS:
                found.append(k)
            found.extend(find_identity_args(v, _depth=_depth + 1))
    elif isinstance(value, list | tuple):
        for item in value:
            found.extend(find_identity_args(item, _depth=_depth + 1))
    return found


def _safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", value)[:64]
    return cleaned or hashlib.sha256(value.encode()).hexdigest()[:16]


ResultCallback = Callable[[ToolCallRecord, DispatchResult], Awaitable[None]]


class ToolDispatcher:
    def __init__(
        self,
        registry: ToolRegistry,
        hooks: HookBus,
        artifacts: ArtifactStorePort | None = None,
        *,
        limits: TruncationLimits | None = None,
    ) -> None:
        self._registry = registry
        self._hooks = hooks
        self._artifacts = artifacts
        self._limits = limits or TruncationLimits()

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    # ------------------------------------------------------------------ single call
    async def dispatch(
        self,
        ctx: ToolInvocationContext,
        call: ToolCallRecord,
        dedup: ReadDedupIndex | None = None,
        *,
        tool_params: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> DispatchResult:
        """Run one call. ``tool_params`` is the turn's namespaced map; the handler sees
        only ``tool_params[call.tool_name]`` (never another tool's parameters)."""
        name = call.tool_name
        scoped: Mapping[str, Any] | None = None
        if tool_params is not None:
            own = tool_params.get(name) if isinstance(name, str) else None
            scoped = own if isinstance(own, Mapping) else {}
        ctx = ctx.for_call(call.tool_call_id, tool_params=scoped)
        tool = self._registry.get(name)
        if tool is None or not tool.visible_to(ctx.auth) or not ctx.tool_enabled(tool):
            hint = self._registry.suggest(name, ctx.auth, exclude=lambda t: not ctx.tool_enabled(t))
            suffix = f" Did you mean '{hint}'?" if hint and hint != name else ""
            return self._error(call, f"unknown or unavailable tool '{name}'.{suffix}".rstrip("."))

        args: Any = call.arguments
        if not isinstance(args, Mapping):
            return self._error(call, "tool arguments must be a JSON object")
        args = unwrap_arguments(tool, args)
        if bad := find_identity_args(args):
            logger.warning("rejected tool call %s with identity args %s", name, bad)
            return self._error(
                call,
                "tool arguments must not contain identity fields "
                f"({', '.join(sorted(set(bad)))}); identity comes from the authenticated session",
            )
        if tool.definition.omitted_params or tool.definition.bound_params:
            cleaned_args = {
                k: v for k, v in args.items() if k not in tool.definition.omitted_params
            }
            if tool.definition.bound_params:
                cleaned_args.update(tool.definition.bound_params)
            args = cleaned_args

        # -- Side-effect replay safety (spec §21.3)
        side_effect = tool.definition.side_effect
        if (
            side_effect is ToolSideEffect.NON_IDEMPOTENT_WRITE
            and call.tool_call_id in ctx.prior_dispatched_call_ids
        ):
            notice = NON_IDEMPOTENT_REPLAY_NOTICE.format(tool_name=name)
            return await self._after(
                ctx,
                call,
                args,
                notice,
                True,
                {"replay_blocked": True, "side_effect": side_effect.value},
            )
        if side_effect is ToolSideEffect.IDEMPOTENT_WRITE:
            idemp_raw = f"{ctx.turn_id}:{call.tool_call_id}:{name}".encode()
            ctx = ctx.for_call(
                call.tool_call_id,
                tool_params=scoped,
                idempotency_key=hashlib.sha256(idemp_raw).hexdigest(),
            )

        # -- PreToolHook
        try:
            pre = await self._hooks.dispatch(
                HookPoint.PRE_TOOL,
                ctx.auth,
                payload={
                    "tool_name": name,
                    "tool_call_id": call.tool_call_id,
                    "side_effect": side_effect.value,
                    "arguments": dict(args),
                },
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                skip_owners=ctx.disabled_plugins,
            )
        except HookExecutionError as exc:
            return self._error(call, f"blocked by policy ({exc.hook_name})")
        if pre.short_circuited:
            content = (
                pre.value if isinstance(pre.value, str) else f"Tool call blocked: {pre.reason}"
            )
            return await self._after(
                ctx, call, args, content, True, {"blocked_by": pre.short_circuit_by}
            )
        args = pre.payload.get("arguments", args)
        if not isinstance(args, Mapping) or find_identity_args(args):
            return self._error(call, "a hook produced invalid or identity-bearing arguments")
        if tool.definition.omitted_params or tool.definition.bound_params:
            cleaned_args = {
                k: v for k, v in args.items() if k not in tool.definition.omitted_params
            }
            if tool.definition.bound_params:
                cleaned_args.update(tool.definition.bound_params)
            args = cleaned_args

        # -- execute
        try:
            if tool.timeout_seconds is not None:
                async with asyncio.timeout(tool.timeout_seconds):
                    raw = await tool.handler(ctx, args)
            else:
                raw = await tool.handler(ctx, args)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return await self._after(ctx, call, args, f"Error: tool '{name}' timed out", True, {})
        except NotFoundError:
            return await self._after(ctx, call, args, "Error: not found", True, {})
        except ValidationError as exc:
            return await self._after(ctx, call, args, f"Error: invalid arguments: {exc}", True, {})
        except HarnessError as exc:
            return await self._after(ctx, call, args, f"Error: {exc}", True, {})
        except Exception as exc:  # isolate tool bugs; never leak internals to the LLM
            logger.exception("tool %s failed", name)
            return await self._after(
                ctx, call, args, f"Error: tool '{name}' failed ({type(exc).__name__})", True, {}
            )

        content, is_error, metadata, mode, spill, suspend = _normalize(raw)
        metadata = dict(metadata)
        raw_images = getattr(raw, "images", ()) if not is_error else ()

        # -- Read-Dedup (check before truncation: the stub is tiny anyway)
        dedup_key = metadata.get("dedup_key")
        content_sha = metadata.get("content_sha256")
        if (
            dedup is not None
            and not is_error
            and isinstance(dedup_key, str)
            and isinstance(content_sha, str)
        ):
            hit = dedup.lookup(dedup_key, content_sha)
            if hit is not None:
                stub = DEDUP_NOTICE.format(path=metadata.get("virtual_path", dedup_key))
                meta = {
                    "dedup_hit": True,
                    "dedup_of": hit.tool_call_id,
                    "virtual_path": metadata.get("virtual_path"),
                }
                result = await self._after(ctx, call, args, stub, False, meta)
                return DispatchResult(result.record, result.metadata, dedup_hit=True)

        # -- truncation + spill (a tool that pages itself reports metadata["truncated"])
        spilled: str | None = None
        cut = truncate_text(content, mode, self._limits)
        self_truncated = cut.truncated or metadata.get("truncated") is True
        if cut.truncated:
            if spill and self._artifacts is not None:
                spilled = await self._spill(ctx, call, content, untrusted=tool.untrusted)
            content = _with_notice(cut, mode, spilled, spill)
            metadata.update(
                {"truncated": True, "total_lines": cut.total_lines, "total_bytes": cut.total_bytes}
            )
            if spilled:
                metadata["spilled_path"] = spilled

        result = await self._after(ctx, call, args, content, is_error, metadata, suspend=suspend)
        image_refs: tuple[Mapping[str, Any], ...] = ()
        if raw_images and not result.record.is_error:
            image_refs, dropped = await self._persist_images(ctx, call, raw_images)
            if dropped:
                note = f"\n[{dropped} image(s) could not be attached to this result.]"
                result = replace(
                    result,
                    record=replace(result.record, content=result.record.content + note),
                )
        if (
            dedup is not None
            and not result.record.is_error
            and isinstance(dedup_key, str)
            and isinstance(content_sha, str)
        ):
            rsha = dedup.record(
                dedup_key,
                call.tool_call_id,
                content_sha,
                result.record.content,
                str(metadata.get("virtual_path", "")),
            )
            result = DispatchResult(
                result.record,
                {**result.metadata, "result_sha256": rsha},
                suspended=result.suspended,
                truncated=self_truncated,
                spilled_path=spilled,
                image_refs=image_refs,
            )
        else:
            result = DispatchResult(
                result.record,
                result.metadata,
                suspended=result.suspended,
                truncated=self_truncated,
                spilled_path=spilled,
                image_refs=image_refs,
            )
        return result

    async def _persist_images(
        self, ctx: ToolInvocationContext, call: ToolCallRecord, images: Any
    ) -> tuple[tuple[Mapping[str, Any], ...], int]:
        """Store wire bytes as artifacts; return ``(byte-free refs, dropped count)``."""
        refs: list[Mapping[str, Any]] = []
        candidates = list(images) if isinstance(images, list | tuple) else []
        items = [img for img in candidates if isinstance(img, ImagePart)]
        dropped = len(candidates) - len(items)
        for n, img in enumerate(items):
            if n >= MAX_TOOL_IMAGES:
                dropped += 1
                continue
            if img.data is None:
                if img.artifact_id:
                    refs.append(replace(img, source="tool").to_ref())
                else:
                    dropped += 1
                continue
            if self._artifacts is None:
                dropped += 1
                continue
            ext = _IMAGE_EXT.get(img.media_type, "bin")
            path = (
                f"{TOOL_IMAGE_DIR}/{_safe_segment(ctx.turn_id)}/"
                f"{_safe_segment(call.tool_call_id)}_{n + 1}.{ext}"
            )
            try:
                ref = await self._artifacts.put_bytes(
                    ctx.auth,
                    ctx.session_id,
                    ctx.branch_id,
                    path,
                    img.data,
                    img.media_type,
                    node_id=ctx.node_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("failed to persist image of %s", call.tool_name)
                dropped += 1
                continue
            stored = replace(
                img,
                artifact_id=ref.artifact_id,
                display_artifact_id=None,
                size_bytes=len(img.data),
                source="tool",
                virtual_path=img.virtual_path or path,
                data=None,
            )
            refs.append(stored.to_ref())
        return tuple(refs), dropped

    # ------------------------------------------------------------------ batch
    async def dispatch_batch(
        self,
        ctx: ToolInvocationContext,
        calls: Sequence[ToolCallRecord],
        dedup: ReadDedupIndex | None = None,
        *,
        on_result: ResultCallback | None = None,
        skip_call_ids: Iterable[str] = (),
        tool_params: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[DispatchResult]:
        """Run a batch as ordered groups (see ``partition_batch``); calls inside a
        group run concurrently, groups run one after another.

        ``on_result`` fires as each call settles, so a caller can checkpoint progress
        and keep completed results if the batch is cancelled (force steer).
        Calls in ``skip_call_ids`` (already settled before a crash) are not run.
        """
        skip = set(skip_call_ids)
        pending = [c for c in calls if c.tool_call_id not in skip]
        results: dict[str, DispatchResult] = {}

        async def run(call: ToolCallRecord) -> None:
            res = await self.dispatch(ctx, call, dedup, tool_params=tool_params)
            results[call.tool_call_id] = res
            if on_result is not None:
                await on_result(call, res)

        suspended = False
        for group in partition_batch(pending, self._registry):
            if suspended:
                for call in group:
                    res = DispatchResult(
                        ToolResultRecord(
                            call.tool_call_id, call.tool_name, SKIPPED_FOR_HITL, is_error=True
                        ),
                        {"skipped": True},
                    )
                    results[call.tool_call_id] = res
                    if on_result is not None:
                        await on_result(call, res)
                continue
            if len(group) == 1:
                await run(group[0])
            else:
                async with asyncio.TaskGroup() as tg:
                    for call in group:
                        tg.create_task(run(call))
            suspended = any(results[c.tool_call_id].suspended for c in group)
        return [results[c.tool_call_id] for c in pending]

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _error(call: ToolCallRecord, message: str) -> DispatchResult:
        return DispatchResult(
            ToolResultRecord(call.tool_call_id, call.tool_name, f"Error: {message}", is_error=True),
            {"rejected": True},
        )

    async def _after(
        self,
        ctx: ToolInvocationContext,
        call: ToolCallRecord,
        args: Mapping[str, Any],
        content: str,
        is_error: bool,
        metadata: Mapping[str, Any],
        *,
        suspend: bool = False,
    ) -> DispatchResult:
        try:
            after = await self._hooks.dispatch(
                HookPoint.AFTER_TOOL,
                ctx.auth,
                payload={
                    "tool_name": call.tool_name,
                    "tool_call_id": call.tool_call_id,
                    "arguments": dict(args),
                    "content": content,
                    "is_error": is_error,
                    "metadata": dict(metadata),
                },
                session_id=ctx.session_id,
                turn_id=ctx.turn_id,
                skip_owners=ctx.disabled_plugins,
            )
        except HookExecutionError as exc:
            content, is_error = f"Error: result withheld by policy ({exc.hook_name})", True
        else:
            if after.short_circuited and isinstance(after.value, str):
                content = after.value
            else:
                new = after.payload.get("content", content)
                content = new if isinstance(new, str) else content
        if not content.strip():
            content = EMPTY_RESULT.format(tool_name=call.tool_name)
        tool = self._registry.get(call.tool_name)
        if (tool is not None and tool.untrusted) or _is_untrusted_spill(
            metadata.get("virtual_path")
        ):
            content = wrap_untrusted(call.tool_name, content)
            metadata = {**metadata, "untrusted": True}
        return DispatchResult(
            ToolResultRecord(call.tool_call_id, call.tool_name, content, is_error=is_error),
            dict(metadata),
            suspended=suspend,
        )

    async def _spill(
        self,
        ctx: ToolInvocationContext,
        call: ToolCallRecord,
        content: str,
        *,
        untrusted: bool = False,
    ) -> str | None:
        assert self._artifacts is not None
        root = UNTRUSTED_SPILL_DIR if untrusted else SPILL_DIR
        path = f"{root}/{_safe_segment(ctx.turn_id)}/{_safe_segment(call.tool_call_id)}.txt"
        try:
            await self._artifacts.put_bytes(
                ctx.auth,
                ctx.session_id,
                ctx.branch_id,
                path,
                content.encode("utf-8"),
                "text/plain",
                node_id=ctx.node_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("failed to spill output of %s", call.tool_name)
            return None
        return path


def _is_untrusted_spill(path: Any) -> bool:
    return isinstance(path, str) and _norm_path(path).startswith(UNTRUSTED_SPILL_DIR + "/")


def _normalize(raw: Any) -> tuple[str, bool, Mapping[str, Any], str, bool, bool]:
    if isinstance(raw, str):
        return raw, False, {}, "head", True, False
    content = getattr(raw, "content", None)
    if not isinstance(content, str):
        raise ValidationError("tool returned an invalid result")
    mode = str(getattr(raw, "truncation", "head"))
    return (
        content,
        bool(getattr(raw, "is_error", False)),
        getattr(raw, "metadata", None) or {},
        mode if mode in ("head", "tail", "none") else "head",
        bool(getattr(raw, "spill", True)),
        bool(getattr(raw, "suspend", False)),
    )


def _with_notice(cut: Truncated, mode: str, spilled: str | None, spill_allowed: bool) -> str:
    which = "last" if mode == "tail" else "first"
    stats = (
        f"showing {which} {cut.kept_lines} of {cut.total_lines} lines "
        f"({cut.kept_bytes} of {cut.total_bytes} bytes)"
    )
    if spilled:
        hint = f"Full output saved to {spilled}; use read_file with offset/limit or grep to inspect it."
    elif not spill_allowed:
        hint = (
            "Narrow the request (e.g. 'offset'/'limit', a more specific pattern) to see the rest."
        )
    else:
        hint = "The full output could not be saved."
    notice = f"[Output truncated: {stats}. {hint}]"
    return f"{notice}\n{cut.content}" if mode == "tail" else f"{cut.content}\n{notice}"
