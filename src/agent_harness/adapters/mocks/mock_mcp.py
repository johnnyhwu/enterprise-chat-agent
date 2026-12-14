"""Mock MCP backends for Phase 1 (spec §7.1 ``search_tkms``, §8.2 Source Reference).

* :class:`MockTKMSAdapter` — a Notion-like internal knowledge base. ``search`` ranks
  document chunks by token overlap (ASCII words + CJK characters), honours per-document
  AAA scopes, and returns ``EvidenceItem`` entries for the turn's EvidencePool. Every
  document lives in a knowledge *space* (``policy:general``, ``finance:reporting`` …);
  ``search(spaces=[...])`` restricts the search to those spaces.
  ``write_results_to_workspace`` stores the hits under ``/tkms/`` in the session so
  ``grep`` / ``read_file`` can drill in.
* :class:`MockSourceReferenceAdapter` — maps each paragraph of a final answer to the
  best-matching evidence and appends ``[n]`` citations plus a sources footer.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from agent_harness.adapters.outbound._common import require_auth
from agent_harness.domain.artifact import ArtifactRef, EvidenceItem, EvidenceSourceType
from agent_harness.domain.auth import AuthContext
from agent_harness.ports.storage import ArtifactStorePort

__all__ = [
    "DEFAULT_TKMS_DOCUMENTS",
    "Citation",
    "MockSourceReferenceAdapter",
    "MockTKMSAdapter",
    "SourceReferenceResult",
    "TKMSChunk",
    "TKMSDocument",
    "TKMSSearchResult",
]

_WORD_RE = re.compile(r"[a-z0-9]+|[㐀-鿿]")
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "our",
        "the",
        "to",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "you",
        "your",
    ]
)


def tokenize(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall(text.lower()) if t not in _STOPWORDS}


@dataclass(frozen=True, slots=True)
class TKMSDocument:
    doc_id: str
    title: str
    url: str
    sections: tuple[str, ...]
    required_scope: str | None = None  # AAA scope needed to see the page
    space: str = "policy:general"  # knowledge space the page belongs to


@dataclass(frozen=True, slots=True)
class TKMSChunk:
    doc_id: str
    title: str
    url: str
    chunk_index: int
    text: str
    score: float
    space: str = ""


@dataclass(frozen=True, slots=True)
class TKMSSearchResult:
    query: str
    chunks: tuple[TKMSChunk, ...]
    evidences: tuple[EvidenceItem, ...]

    def to_markdown(self) -> str:
        lines = [f"# TKMS search: {self.query}", ""]
        for i, chunk in enumerate(self.chunks, start=1):
            lines += [f"## [{i}] {chunk.title} (section {chunk.chunk_index + 1})", chunk.url, ""]
            lines += [chunk.text, ""]
        if not self.chunks:
            lines.append("_No matching documents._")
        return "\n".join(lines)


DEFAULT_TKMS_DOCUMENTS: tuple[TKMSDocument, ...] = (
    TKMSDocument(
        "tkms-001",
        "Travel & Expense Policy 2026",
        "https://tkms.internal/pages/travel-expense-policy",
        (
            "Domestic travel must be booked through the corporate travel portal. Economy class "
            "is required for flights under 6 hours.",
            "Hotel expenses are reimbursed up to 4,000 TWD per night in Taipei and 3,000 TWD "
            "elsewhere. Receipts are mandatory for every claim above 500 TWD.",
            "Expense claims must be submitted within 30 days of the trip end date via the "
            "finance expense system.",
        ),
    ),
    TKMSDocument(
        "tkms-002",
        "Annual Leave Policy",
        "https://tkms.internal/pages/annual-leave",
        (
            "Full-time employees receive 15 days of annual leave after one year of service, "
            "increasing by one day per year up to 30 days.",
            "Unused annual leave can be carried over for a maximum of 5 days into the next year.",
            "特休假申請需於三個工作天前透過人資系統提出。",
        ),
        space="policy:hr",
    ),
    TKMSDocument(
        "tkms-003",
        "Q3 Revenue Reporting Guidelines",
        "https://tkms.internal/pages/q3-revenue-guidelines",
        (
            "Quarterly revenue reports must reconcile to the general ledger before the 10th "
            "business day after quarter close.",
            "Revenue is broken down by region (North, Central, South, Overseas) and by product "
            "line. Variance above 5% versus forecast requires a written explanation.",
        ),
        required_scope="finance",
        space="finance:reporting",
    ),
    TKMSDocument(
        "tkms-004",
        "VPN Setup Guide",
        "https://tkms.internal/pages/vpn-setup",
        (
            "Install the corporate VPN client from the self-service portal and sign in with SSO.",
            "If the VPN fails to connect, verify MFA enrollment and contact the IT helpdesk at "
            "extension 5566.",
        ),
        space="it:guides",
    ),
    TKMSDocument(
        "tkms-005",
        "Incident Response Runbook",
        "https://tkms.internal/pages/incident-runbook",
        (
            "Severity 1 incidents require paging the on-call engineer and opening a war room "
            "within 15 minutes.",
            "A blameless postmortem must be published within 5 business days of resolution.",
        ),
        required_scope="ops",
        space="ops:runbooks",
    ),
)


class MockTKMSAdapter:
    def __init__(
        self,
        documents: Sequence[TKMSDocument] = DEFAULT_TKMS_DOCUMENTS,
        *,
        latency_seconds: float = 0.0,
    ) -> None:
        self._docs = tuple(documents)
        self._latency = latency_seconds
        self._index = [
            (doc, i, text, tokenize(doc.title + " " + text))
            for doc in self._docs
            for i, text in enumerate(doc.sections)
        ]

    async def search(
        self,
        auth: AuthContext,
        query: str,
        *,
        top_k: int = 3,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
        spaces: Sequence[str] | None = None,
    ) -> TKMSSearchResult:
        """``spaces=None`` searches every space; a list restricts the search to it."""
        require_auth(auth)
        allowed_spaces = None if spaces is None else frozenset(spaces)
        if self._latency:
            await asyncio.sleep(self._latency)
        terms = tokenize(query)
        scored: list[tuple[float, TKMSDocument, int, str]] = []
        for doc, idx, text, tokens in self._index:
            if not auth.capabilities.has_scope(doc.required_scope):
                continue  # page not visible to this user's AAA scopes
            if allowed_spaces is not None and doc.space not in allowed_spaces:
                continue  # outside the spaces selected for this turn
            if not terms:
                continue
            overlap = len(terms & tokens)
            if overlap:
                scored.append((overlap / len(terms), doc, idx, text))
        scored.sort(key=lambda s: (-s[0], s[1].doc_id, s[2]))
        chunks = tuple(
            TKMSChunk(doc.doc_id, doc.title, doc.url, idx, text, round(score, 4), doc.space)
            for score, doc, idx, text in scored[: max(0, top_k)]
        )
        evidences = tuple(
            EvidenceItem(
                source_type=EvidenceSourceType.TKMS,
                source_title=c.title,
                source_locator=f"{c.url}#section-{c.chunk_index + 1}",
                excerpt=c.text,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
            )
            for c in chunks
        )
        return TKMSSearchResult(query=query, chunks=chunks, evidences=evidences)

    async def write_results_to_workspace(
        self,
        auth: AuthContext,
        artifact_store: ArtifactStorePort,
        session_id: str,
        branch_id: str,
        result: TKMSSearchResult,
        *,
        node_id: str | None = None,
    ) -> ArtifactRef:
        slug = re.sub(r"[^a-z0-9]+", "-", result.query.lower()).strip("-")[:48] or "query"
        return await artifact_store.put_bytes(
            auth,
            session_id,
            branch_id,
            f"/tkms/{slug}.md",
            result.to_markdown().encode("utf-8"),
            "text/markdown",
            node_id=node_id,
        )


@dataclass(frozen=True, slots=True)
class Citation:
    paragraph_index: int
    evidence_index: int
    source_title: str
    source_locator: str
    score: float


@dataclass(frozen=True, slots=True)
class SourceReferenceResult:
    annotated_text: str
    citations: tuple[Citation, ...] = field(default_factory=tuple)


class MockSourceReferenceAdapter:
    """Attach ``[n]`` markers to paragraphs that are supported by an evidence item."""

    def __init__(self, *, min_overlap: float = 0.2) -> None:
        self._min = min_overlap

    async def annotate(
        self, auth: AuthContext, response_text: str, evidences: Sequence[EvidenceItem]
    ) -> SourceReferenceResult:
        require_auth(auth)
        paragraphs = [p for p in re.split(r"\n\s*\n", response_text.strip()) if p.strip()]
        ev_tokens = [tokenize(e.source_title + " " + e.excerpt) for e in evidences]
        numbering: dict[int, int] = {}
        citations: list[Citation] = []
        out: list[str] = []
        for p_idx, paragraph in enumerate(paragraphs):
            tokens = tokenize(paragraph)
            best, best_score = -1, 0.0
            for e_idx, et in enumerate(ev_tokens):
                if not tokens or not et:
                    continue
                score = len(tokens & et) / len(tokens)
                if score > best_score:
                    best, best_score = e_idx, score
            if best >= 0 and best_score >= self._min:
                number = numbering.setdefault(best, len(numbering) + 1)
                ev = evidences[best]
                citations.append(
                    Citation(p_idx, best, ev.source_title, ev.source_locator, round(best_score, 4))
                )
                out.append(f"{paragraph} [{number}]")
            else:
                out.append(paragraph)
        text = "\n\n".join(out)
        if numbering:
            footer = [
                f"[{n}] {evidences[e].source_title} — {evidences[e].source_locator}"
                for e, n in sorted(numbering.items(), key=lambda kv: kv[1])
            ]
            text += "\n\n**Sources**\n" + "\n".join(footer)
        return SourceReferenceResult(annotated_text=text, citations=tuple(citations))
