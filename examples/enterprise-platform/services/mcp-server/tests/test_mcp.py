"""Standalone tests for enterprise-chat-mcp."""

from __future__ import annotations

import httpx
from enterprise_chat_mcp.app import create_app


async def test_mcp_health_and_auth() -> None:
    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp"
    ) as c:
        assert (await c.get("/health")).status_code == 200
        assert (await c.post("/mcp/tools/search_tkms", json={"query": "travel"})).status_code == 401
        r = await c.post(
            "/mcp/tools/search_tkms",
            headers={"Authorization": "Bearer token-alice"},
            json={"query": "travel reimbursement policy"},
        )
        assert r.status_code == 200
        assert r.json()["results"][0]["doc_id"] == "tkms-travel-001"

        # C4-2: zero-match / out-of-scope queries must return empty results, never fall back to CORPUS[0]
        r_miss = await c.post(
            "/mcp/tools/search_tkms",
            headers={"Authorization": "Bearer token-alice"},
            json={"query": "zzzznonexistentterm", "scopes": ["engineering:roadmap"]},
        )
        assert r_miss.status_code == 200
        assert r_miss.json()["results"] == []
