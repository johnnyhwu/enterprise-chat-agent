"""Independent Enterprise MCP Server (TKMS Search + Source Reference Citations).

Zero dependency on enterprise-chat-harness: drop-in replaceable with live internal enterprise MCPs.
Verifies forwarded Authorization: Bearer <sso_token> on every request.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

CORPUS = [
    {
        "doc_id": "tkms-travel-001",
        "title": "Global Travel & Expense Reimbursement Policy (2026)",
        "locator": "tkms://policies/travel-expense#section-3",
        "scope": "policy:general",
        "content": (
            "Meals during domestic business travel are reimbursed up to TWD 1,200/day with receipts. "
            "International lodging caps follow regional tiers (Tier 1 cities USD 300/night). "
            "All expense reports must be submitted within 14 calendar days of trip completion."
        ),
    },
    {
        "doc_id": "tkms-sec-002",
        "title": "Enterprise Data Classification & Zero-Trust Standard",
        "locator": "tkms://security/data-classification#section-2",
        "scope": "policy:security",
        "content": (
            "Confidential financial and HR records must never leave tenant-isolated storage. "
            "All AI agent executions must enforce Row-Level Security (RLS) and offline sandboxing."
        ),
    },
    {
        "doc_id": "tkms-eng-003",
        "title": "Q4 Engineering Platform Roadmap",
        "locator": "tkms://engineering/q4-roadmap#milestones",
        "scope": "engineering:roadmap",
        "content": (
            "Phase 1 delivers stateless K8s multi-user AI platform with 1,000-concurrent SLA. "
            "Phase 2 introduces DBOS durable execution for multi-hour workflows and cron jobs."
        ),
    },
]


class TKMSSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=3, ge=1, le=20)
    scopes: list[str] = Field(default_factory=list)


class EvidenceInput(BaseModel):
    source_type: str
    source_title: str
    source_locator: str
    excerpt: str


class SourceRefRequest(BaseModel):
    user_query: str
    final_response: str
    evidences: list[EvidenceInput] = Field(default_factory=list)


def require_sso_token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing or invalid SSO Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="empty SSO Bearer token")
    return token


def create_app() -> FastAPI:
    app = FastAPI(title="enterprise-chat-mcp", version="0.2.0")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "enterprise-chat-mcp",
            "tools": ["search_tkms", "source_reference"],
        }

    @app.post("/mcp/tools/search_tkms")
    async def search_tkms(
        req: TKMSSearchRequest, _token: str = Depends(require_sso_token)
    ) -> dict[str, Any]:
        terms = set(re.findall(r"[a-zA-Z0-9\u4e00-\u9fff]+", req.query.lower()))
        scored = []
        for doc in CORPUS:
            if req.scopes and doc["scope"] not in req.scopes:
                continue
            hay = f"{doc['title']} {doc['content']}".lower()
            score = sum(1 for t in terms if t in hay)
            scored.append((score, doc))
        scored.sort(key=lambda x: x[0], reverse=True)
        hits = [d for s, d in scored[: req.top_k] if s > 0]
        return {"results": hits}

    @app.post("/mcp/tools/source_reference")
    async def source_reference(
        req: SourceRefRequest, _token: str = Depends(require_sso_token)
    ) -> dict[str, Any]:
        citations = [
            {
                "index": i + 1,
                "source_type": ev.source_type,
                "title": ev.source_title,
                "locator": ev.source_locator,
                "excerpt": ev.excerpt[:240],
            }
            for i, ev in enumerate(req.evidences)
        ]
        return {"citations": citations}

    return app


app = create_app()
