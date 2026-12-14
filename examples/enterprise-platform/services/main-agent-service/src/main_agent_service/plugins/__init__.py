"""Main Agent plugins: A2A router, TKMS search, input guardrail, Source References and the
TurnPlanner (``client_options`` -> ``TurnPlan``)."""

from main_agent_service.plugins.a2a_router import CALL_AGENT_TOOL, A2ARouterPlugin
from main_agent_service.plugins.evidence import EvidencePool
from main_agent_service.plugins.guardrail_plugin import (
    GuardrailPlugin,
    InputGuardrailHook,
    KeywordGuardrail,
)
from main_agent_service.plugins.source_ref_plugin import (
    EvidenceCollectorHook,
    SourceReferenceHook,
    SourceReferencePlugin,
)
from main_agent_service.plugins.tkms_plugin import SEARCH_TKMS_TOOL, TKMSPlugin
from main_agent_service.plugins.turn_planner import (
    DataSourceAndModePlannerHook,
    TurnPlannerPlugin,
    build_turn_plan,
)

__all__ = [
    "CALL_AGENT_TOOL",
    "SEARCH_TKMS_TOOL",
    "A2ARouterPlugin",
    "DataSourceAndModePlannerHook",
    "EvidenceCollectorHook",
    "EvidencePool",
    "GuardrailPlugin",
    "InputGuardrailHook",
    "KeywordGuardrail",
    "SourceReferenceHook",
    "SourceReferencePlugin",
    "TKMSPlugin",
    "TurnPlannerPlugin",
    "build_turn_plan",
]
