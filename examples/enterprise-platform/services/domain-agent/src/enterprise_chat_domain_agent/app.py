"""Department Domain Agent Template (~15 lines of business code on enterprise-chat-harness).

Demonstrates how any business department spins up a compliant Google A2A Domain Agent
with SSO verification, AAA permission enforcement, OTel tracing, and full v0.2.0 harness
resilience without re-implementing memory, session, or compaction logic.
"""

from __future__ import annotations

import os
from typing import Any

from agent_harness import AgentApp, DefaultEnterprisePlugins, HarnessPorts
from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn


def create_finance_domain_app() -> Any:
    finance_turn = MockTurn(
        reasoning="Querying Q4 finance ledger by region (North, South, Central, Overseas)...",
        text=(
            "Q4 FY2026 Finance Summary (M TWD): North 142.5 (+11.2% YoY), "
            "South 118.0 (+8.4%), Central 76.3 (+6.1%), Overseas 94.8 (+19.5%). "
            "Total revenue: 431.6 M TWD (budget attainment 104.2%)."
        ),
    )
    llm = MockLLMAdapter(rules=[lambda _req: finance_turn])
    permissions = None if os.environ.get("AAA_URL") else MockAAAPermissionAdapter()
    agent = AgentApp.for_domain_agent(
        name=os.environ.get("DOMAIN_AGENT_NAME", "finance_agent"),
        description="查詢財務報表、預算執行率與季度營收明細（支援產出 CSV）",
        system_prompt="You are the Enterprise Finance Domain Agent. Answer strictly from verified ledger data.",
        plugins=[
            *DefaultEnterprisePlugins.standard(
                permissions=permissions,
            ),
        ],
        ports=HarnessPorts(llm=llm),
    )
    return agent.to_a2a_asgi()


app = create_finance_domain_app()
