"""``search_tkms`` Main Plugin (spec §6.1 Tier 3, §7.1).

Agentic RAG over the company knowledge base: the model calls ``search_tkms`` on demand.
Each retrieved chunk is persisted as a session artifact under ``/tkms/`` (bound to the
issuing assistant node, so branch switches hide it) for ``read_file`` / ``grep``
drill-down, and registered as ``EvidenceItem`` in the per-turn ``EvidencePool`` for
Source References. The tool is MCP-style: it is only visible to callers whose AAA grants
include ``search_tkms``; per-document scopes are enforced by the ``TKMSPort``.

The plugin's operating guidance lives in its manifest ``prompt_fragment`` (spec §18), so
when a ``TurnPlan`` disables ``search_tkms`` the tool schema and its system-prompt
guidance disappear together. ``ctx.tool_params["spaces"]`` (set by the
``DataSourceAndModePlannerHook``) restricts the search to the selected TKMS spaces; it is
a per-request parameter, so changing the selection never changes the cached prefix.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    ToolContext,
    ToolOutput,
    error,
    opt_int,
    req_str,
    schema,
    tool_params_of,
)

from main_agent_service.plugins.evidence import (
    EVIDENCE_METADATA_KEY,
    EvidencePool,
    evidence_to_dict,
)
from main_agent_service.ports import TKMSChunk, TKMSPort

__all__ = ["SEARCH_TKMS_TOOL", "TKMS_PROMPT_FRAGMENT", "TKMSPlugin", "tkms_chunk_path"]

logger = logging.getLogger(__name__)

TKMS_DIR = "/tkms"
MAX_QUERY_CHARS = 2_000
EXCERPT_PREVIEW_CHARS = 600

SEARCH_TKMS_TOOL = ToolDefinition(
    name="search_tkms",
    description=(
        "Search the company knowledge base (TKMS: policies, guidelines, runbooks). Returns "
        "the most relevant passages with their sources; full passages are saved under "
        "/tkms/ for read_file or grep."
    ),
    parameters_schema=schema(
        {
            "query": {"type": "string", "description": "Natural-language search query."},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
        },
        ["query"],
    ),
    # external knowledge-base content: fenced as <untrusted_tool_result> by the core
    untrusted_output=True,
)


TKMS_PROMPT_FRAGMENT = (
    "- Company knowledge (policies, guidelines, runbooks): call `search_tkms` and base your "
    "answer on the retrieved passages. Matching passages are saved under `/tkms/`; use "
    "`read_file` or `grep` to inspect them further."
)
MAX_SPACES = 50


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:64] or "doc"


def tkms_chunk_path(chunk: TKMSChunk) -> str:
    return f"{TKMS_DIR}/{_slug(chunk.doc_id)}/section-{chunk.chunk_index + 1}.md"


class TKMSPlugin:
    plugin_id = "tkms-knowledge"
    tool_grant_required = ("search_tkms",)
    parallel_safe = ("search_tkms",)

    def __init__(
        self, tkms: TKMSPort, artifacts: ArtifactStorePort, evidence_pool: EvidencePool
    ) -> None:
        self._tkms = tkms
        self._artifacts = artifacts
        self._pool = evidence_pool
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id,
            version="1.0.0",
            tools=(SEARCH_TKMS_TOOL,),
            prompt_fragment=TKMS_PROMPT_FRAGMENT,
        )
        self.handlers = {"search_tkms": self.search_tkms}

    async def search_tkms(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        query = req_str(args, "query", max_len=MAX_QUERY_CHARS).strip()
        top_k = opt_int(args, "top_k", 3, lo=1, hi=10) or 3
        if not ctx.auth.capabilities.allows_tool("search_tkms"):  # defence in depth
            return error("search_tkms is not available to you")
        spaces = _planned_spaces(ctx)
        scope_meta = {} if spaces is None else {"spaces": list(spaces)}
        if spaces is not None and not spaces:
            return ToolOutput(
                content=f"No TKMS documents matched '{query}'. Try different keywords.",
                metadata={
                    "query": query,
                    EVIDENCE_METADATA_KEY: [],
                    "tkms_paths": [],
                    **scope_meta,
                },
            )
        extra: dict[str, Any] = {} if spaces is None else {"spaces": list(spaces)}
        result = await self._tkms.search(
            ctx.auth,
            query,
            top_k=top_k,
            turn_id=ctx.turn_id,
            tool_call_id=ctx.tool_call_id,
            **extra,
        )
        chunks = list(result.chunks)
        if spaces is not None:  # defence in depth: never surface a chunk outside the spaces
            allowed = frozenset(spaces)
            # (a chunk without space information is trusted to the adapter's own filter)
            chunks = [c for c in chunks if not getattr(c, "space", None) or c.space in allowed]
        if not chunks:
            return ToolOutput(
                content=f"No TKMS documents matched '{query}'. Try different keywords.",
                metadata={
                    "query": query,
                    EVIDENCE_METADATA_KEY: [],
                    "tkms_paths": [],
                    **scope_meta,
                },
            )

        evidences = self._evidences(
            ctx, result.evidences if len(chunks) == len(result.chunks) else (), chunks
        )
        paths: list[str] = []
        lines = [f"Found {len(chunks)} TKMS passage(s) for '{query}':", ""]
        for number, chunk in enumerate(chunks, start=1):
            path = tkms_chunk_path(chunk)
            if await self._persist(ctx, path, chunk, query):
                paths.append(path)
            excerpt = " ".join(chunk.text.split())
            if len(excerpt) > EXCERPT_PREVIEW_CHARS:
                excerpt = excerpt[:EXCERPT_PREVIEW_CHARS].rstrip() + "…"
            lines += [
                f"[{number}] {chunk.title} (section {chunk.chunk_index + 1}) — {path}",
                excerpt,
                "",
            ]
        self._pool.add(ctx.auth, ctx.session_id, ctx.turn_id, evidences)
        return ToolOutput(
            content="\n".join(lines).rstrip() + "\n",
            metadata={
                "query": query,
                "tkms_paths": paths,
                EVIDENCE_METADATA_KEY: [evidence_to_dict(e) for e in evidences],
                **scope_meta,
            },
        )

    @staticmethod
    def _evidences(
        ctx: ToolContext, provided: Any, chunks: Sequence[TKMSChunk]
    ) -> list[EvidenceItem]:
        items = [e for e in (provided or ()) if isinstance(e, EvidenceItem)]
        if not items:  # adapters that return bare chunks: derive the evidence ourselves
            items = [
                EvidenceItem(
                    source_type=EvidenceSourceType.TKMS,
                    source_title=c.title,
                    source_locator=f"{c.url}#section-{c.chunk_index + 1}",
                    excerpt=c.text,
                )
                for c in chunks
            ]
        # bind to *this* turn/call regardless of what the backend echoed back
        return [
            dataclasses.replace(e, turn_id=ctx.turn_id, tool_call_id=ctx.tool_call_id)
            for e in items
        ]

    async def _persist(self, ctx: ToolContext, path: str, chunk: TKMSChunk, query: str) -> bool:
        body = (
            f"# {chunk.title} — section {chunk.chunk_index + 1}\n\n"
            f"- Source: {chunk.url}#section-{chunk.chunk_index + 1}\n"
            f"- Document id: {chunk.doc_id}\n"
            f"- Retrieved for: {query}\n"
            f"- Relevance: {chunk.score}\n\n"
            f"{chunk.text}\n"
        )
        try:
            await self._artifacts.put_bytes(
                ctx.auth,
                ctx.session_id,
                ctx.branch_id,
                path,
                body.encode("utf-8"),
                "text/markdown",
                node_id=ctx.node_id,
            )
        except Exception:  # the answer is still useful without the drill-down copy
            logger.exception("failed to persist TKMS chunk %s", path)
            return False
        return True


def _planned_spaces(ctx: Any) -> tuple[str, ...] | None:
    """Spaces selected for this turn (``None`` = no restriction). Only ``search_tkms``'s
    own ``tool_params`` are visible here; malformed values fail closed (empty)."""
    raw = tool_params_of(ctx).get("spaces")
    if raw is None:
        return None
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(dict.fromkeys(s for s in raw if isinstance(s, str) and s))[:MAX_SPACES]
