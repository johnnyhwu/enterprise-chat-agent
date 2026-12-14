"""Service-level outbound ports for the Main Agent plugins (Protocols only).

TKMS search and Source Reference are Main-Agent-specific MCP backends, so their contracts
live with the service rather than in the shared SDK. Results are described structurally,
so the SDK's mocks (``MockTKMSAdapter`` / ``MockSourceReferenceAdapter``) and the real MCP
clients both satisfy them without inheritance.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from agent_harness.domain.artifact import EvidenceItem
from agent_harness.domain.auth import AuthContext


class TKMSChunk(Protocol):
    @property
    def doc_id(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def url(self) -> str: ...

    @property
    def chunk_index(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def score(self) -> float: ...

    # optional: ``space`` (str) — the knowledge space; read with getattr


class TKMSResult(Protocol):
    @property
    def query(self) -> str: ...

    @property
    def chunks(self) -> Sequence[TKMSChunk]: ...

    @property
    def evidences(self) -> Sequence[EvidenceItem]: ...


@runtime_checkable
class TKMSPort(Protocol):
    """Enterprise knowledge base search; MUST honour the caller's AAA scopes."""

    async def search(
        self,
        auth: AuthContext,
        query: str,
        *,
        top_k: int = 3,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
        spaces: Sequence[str] | None = None,
    ) -> TKMSResult:
        """``spaces`` restricts the search to those knowledge spaces (``None`` = all)."""
        ...


class Citation(Protocol):
    @property
    def paragraph_index(self) -> int: ...

    @property
    def evidence_index(self) -> int: ...

    @property
    def source_title(self) -> str: ...

    @property
    def source_locator(self) -> str: ...

    @property
    def score(self) -> float: ...


class SourceReferenceResult(Protocol):
    @property
    def annotated_text(self) -> str: ...

    @property
    def citations(self) -> Sequence[Citation]: ...


@runtime_checkable
class SourceReferencePort(Protocol):
    """Map final-answer paragraphs to the turn's evidence (Source Reference MCP)."""

    async def annotate(
        self, auth: AuthContext, response_text: str, evidences: Sequence[EvidenceItem]
    ) -> SourceReferenceResult: ...
