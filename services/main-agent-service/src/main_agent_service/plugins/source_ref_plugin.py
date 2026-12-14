"""Source Reference plugin (spec §4.1 Layers 4–6, §8.2.3).

* ``EvidenceCollectorHook`` (``AfterToolHook``) — collects ``EvidenceItem`` entries from
  ``search_tkms`` / ``call_agent`` results (``metadata.evidences``) and from ``read_file``
  of user uploads (``/uploads/...``) into the per-turn ``EvidencePool``.
* ``SourceReferenceHook`` (``PostTurnHook``) — calls ``SourceReferencePort`` with
  ``user_query``, ``final_response`` and the evidence; the annotated answer and paragraph
  citations are written back into the POST_TURN payload, so the orchestrator persists them
  on the final node and emits a ``citation`` stream event. If the in-memory pool is empty
  (turn resumed on another pod) the evidence is rebuilt from the session tree.
* ``EvidencePoolCleanupHook`` (``OnErrorHook``) — drops the pool when the turn ends.

All hooks are fail-open: citations are an enhancement and never block an answer.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from agent_harness.application.hook_bus import (
    AfterToolHook,
    HookContext,
    HookResult,
    OnErrorHook,
    PostTurnHook,
)
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType
from agent_harness.domain.skill import PluginManifest
from agent_harness.ports.storage import SessionStorePort

from main_agent_service.plugins.evidence import (
    EVIDENCE_METADATA_KEY,
    EvidencePool,
    evidence_from_dict,
    evidences_from_path,
)
from main_agent_service.ports import SourceReferencePort

__all__ = [
    "EVIDENCE_TOOLS",
    "EvidenceCollectorHook",
    "EvidencePoolCleanupHook",
    "SourceReferenceHook",
    "SourceReferencePlugin",
]

logger = logging.getLogger(__name__)

EVIDENCE_TOOLS = frozenset({"search_tkms", "call_agent"})
UPLOADS_PREFIX = "/uploads/"
UPLOAD_EXCERPT_CHARS = 1_500


class EvidenceCollectorHook(AfterToolHook):
    name = "source_ref.evidence_collector"
    priority = 50

    def __init__(self, pool: EvidencePool) -> None:
        self._pool = pool

    async def handle(self, ctx: HookContext) -> HookResult | None:
        if ctx.get("is_error"):
            return None
        tool = ctx.get("tool_name")
        meta = ctx.get("metadata") or {}
        items: list[EvidenceItem] = []
        if tool in EVIDENCE_TOOLS:
            for raw in meta.get(EVIDENCE_METADATA_KEY) or ():
                if isinstance(raw, Mapping) and (ev := evidence_from_dict(raw)) is not None:
                    items.append(ev)
        elif tool == "read_file":
            path = meta.get("virtual_path")
            content = ctx.get("content")
            if (
                isinstance(path, str)
                and path.startswith(UPLOADS_PREFIX)
                and isinstance(content, str)
                and content.strip()
                and not meta.get("dedup_hit")
            ):
                items.append(
                    EvidenceItem(
                        source_type=EvidenceSourceType.USER_UPLOAD,
                        source_title=path.rsplit("/", 1)[-1],
                        source_locator=path,
                        excerpt=content[:UPLOAD_EXCERPT_CHARS],
                        turn_id=ctx.turn_id,
                        tool_call_id=ctx.get("tool_call_id"),
                    )
                )
        if items:
            self._pool.add(ctx.auth, ctx.session_id, ctx.turn_id, items)
        return None


class SourceReferenceHook(PostTurnHook):
    name = "source_ref.citations"
    priority = 100
    timeout_seconds = 15.0

    def __init__(
        self,
        pool: EvidencePool,
        source_ref: SourceReferencePort,
        sessions: SessionStorePort | None = None,
    ) -> None:
        self._pool = pool
        self._source_ref = source_ref
        self._sessions = sessions

    async def handle(self, ctx: HookContext) -> HookResult | None:
        text = ctx.get("final_response")
        if not isinstance(text, str) or not text.strip():
            return None
        evidences = list(self._pool.get(ctx.auth, ctx.session_id, ctx.turn_id))
        if not evidences and self._sessions is not None and ctx.session_id and ctx.turn_id:
            path = await self._sessions.get_active_path(ctx.auth, ctx.session_id)
            evidences = evidences_from_path(path, ctx.turn_id)
        if not evidences:
            return None
        result = await self._source_ref.annotate(ctx.auth, text, evidences)
        citations = citations_payload(result.citations, evidences)
        if not citations:
            return None
        return HookResult.modify(final_response=result.annotated_text, citations=citations)


def citations_payload(
    citations: Sequence[Any], evidences: Sequence[EvidenceItem]
) -> list[dict[str, Any]]:
    """Serialise citations with stable ``[n]`` numbers (order of first appearance)."""
    numbering: dict[int, int] = {}
    out: list[dict[str, Any]] = []
    for c in citations:
        idx = getattr(c, "evidence_index", None)
        if not isinstance(idx, int) or not 0 <= idx < len(evidences):
            continue  # never trust an index outside this turn's evidence
        ev = evidences[idx]
        number = numbering.setdefault(idx, len(numbering) + 1)
        out.append(
            {
                "number": number,
                "paragraph_index": int(getattr(c, "paragraph_index", 0)),
                "evidence_index": idx,
                "source_type": ev.source_type.value,
                "source_title": ev.source_title,
                "source_locator": ev.source_locator,
                "excerpt": ev.excerpt[:300],
                "score": float(getattr(c, "score", 0.0)),
            }
        )
    return out


class EvidencePoolCleanupHook(OnErrorHook):
    name = "source_ref.pool_cleanup"
    priority = -100

    def __init__(self, pool: EvidencePool) -> None:
        self._pool = pool

    async def handle(self, ctx: HookContext) -> HookResult | None:
        # keep the pool while a turn waits for the user (it resumes in the same turn)
        if ctx.get("kind") == "finally" and ctx.get("outcome") != "waiting_hitl":
            self._pool.discard(ctx.auth, ctx.session_id, ctx.turn_id)
        return None


class SourceReferencePlugin:
    plugin_id = "source-reference"

    def __init__(
        self,
        source_ref: SourceReferencePort,
        evidence_pool: EvidencePool,
        sessions: SessionStorePort | None = None,
    ) -> None:
        self.pool = evidence_pool
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id,
            version="1.0.0",
            hooks=(
                EvidenceCollectorHook(evidence_pool),
                SourceReferenceHook(evidence_pool, source_ref, sessions),
                EvidencePoolCleanupHook(evidence_pool),
            ),
        )
        self.handlers: dict = {}
