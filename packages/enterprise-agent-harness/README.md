# `enterprise-agent-harness` — Enterprise Hexagonal Agent SDK

`enterprise-agent-harness` is a reusable, stateless, multi-tenant Python 3.12+ Agent SDK designed to power both **Main Agents** and department **Domain Agents** across Kubernetes clusters with zero shared PVCs and zero cross-tenant leakage.

---

## Installation

Install directly from the repository subdirectory without pulling any reference services or UI:

```toml
# pyproject.toml
dependencies = [
    "enterprise-agent-harness",
    # Optional extras:
    # "enterprise-agent-harness[multimodal]",
    # "enterprise-agent-harness[durable]",
]

[tool.uv.sources]
enterprise-agent-harness = { git = "https://github.com/johnnyhwu/enterprise-chat-agent", subdirectory = "packages/enterprise-agent-harness" }
```

---

## Hexagonal Design: Adapter vs. Plugin

The SDK strictly separates **1-to-1 core slots (Adapters)** from **1-to-many feature modules (Plugins)**:

- **Port (`ports/`) + Adapter (`adapters/`) — 1-to-1 replacement**:
  Swap any infrastructure or core strategy (`MemoryPort`, `CompactionPort`, `SessionStorePort`, `ArtifactStorePort`, `RealtimeBusPort`, `TaskRuntimePort`, `LLMEnginePort`, `SandboxPort`, `PermissionPort`) by passing your own implementation to `HarnessPorts(...)` — **zero changes to Core**.
- **Plugin (`PluginManifest`) — 1-to-many composition**:
  Bundle domain **Tools**, **Skills**, **Lifecycle Hooks** (`PreRun`, `PreTool`, `AfterTool`, `PostTurn`, `OnError`), **`TurnPlanner`**, and **`prompt_fragment`** into a reusable module. You can also wrap a custom Adapter as an Infrastructure Plugin (`configure(ports: HarnessPorts)`) for one-line installation.

```text
  [Your Service / AgentApp]  <-- Composition Root (wires Ports + Plugins)
              |
              v
         adapters/           <-- Concrete Postgres, Redis, MinIO, PydanticAI, DBOS, FastAPI/A2A
         /        \
        v          v
  application/   tools/      <-- TurnOrchestrator, ContextAssembler, ToolDispatcher, RunConcurrencyGuard
        \        /
         v      v
          ports/             <-- 21 Outbound Protocols + 3 Inbound UseCases
            |
            v
          domain/            <-- Pure frozen dataclasses / StrEnums (zero external deps)
```

---

## Quick Start: Build a Domain Agent in 15 Lines

See the complete runnable starter in [`examples/minimal-domain-agent/`](../../examples/minimal-domain-agent/).

```python
from agent_harness import AgentApp, DefaultEnterprisePlugins, HarnessPorts

app = AgentApp.for_domain_agent(
    name="reporting_agent",
    description="Answers department KPI questions from the reporting warehouse",
    system_prompt="You are a concise reporting assistant.",
    plugins=[*DefaultEnterprisePlugins.standard(), my_reporting_plugin],
    ports=HarnessPorts(memory=MyCustomMemoryAdapter()),  # swap any Port cleanly
)

# Exposes Google A2A endpoints + /.well-known/agent.json
asgi_app = app.to_a2a_asgi()
```

---

## Declarative `ToolDefinition` Capabilities

Instead of writing `if tool.name == ...` inside Core, declare tool semantics directly on `ToolDefinition`:

```python
from agent_harness.domain.skill import ToolDefinition, ToolSideEffect

lookup_kpi = ToolDefinition(
    name="lookup_kpi",
    description="Query department KPI metrics.",
    parameters_schema={
        "type": "object",
        "properties": {
            "metric": {"type": "string"},
            "region": {"type": "string"},
            "internal_debug": {"type": "boolean"},
        },
        "required": ["metric", "region"],
    },
    side_effect=ToolSideEffect.READ_ONLY,  # READ_ONLY | IDEMPOTENT_WRITE | NON_IDEMPOTENT_WRITE
    untrusted_output=True,  # auto-fenced in <untrusted_tool_result>
    allowed_run_modes=None,  # or frozenset({"background"})
    bound_params={"region": "apac"},  # pruned from LLM schema, force-injected at runtime
    omitted_params=frozenset({"internal_debug"}),  # pruned from LLM schema, dropped if hallucinated
)
```

---

## Key Modules

| Module | Responsibility |
|---|---|
| `agent_harness.app` | `AgentApp`, `HarnessPorts`, `DefaultEnterprisePlugins` |
| `agent_harness.domain.skill` | `ToolDefinition`, `ToolSideEffect`, `SkillDefinition`, `PluginManifest` |
| `agent_harness.domain.turn_plan` | `TurnPlan` (business-agnostic per-turn knobs derived from UI options) |
| `agent_harness.application.orchestrator` | `TurnOrchestrator` (stateless loop, checkpoints, compaction, HITL, pending queue) |
| `agent_harness.application.context_assembler` | Frozen KV-cache prefix, anchored token counting, Read-Dedup, media budget |
| `agent_harness.application.tool_dispatcher` | Identity guard, schema/bound enforcement, dual-limit truncation & spill, untrusted fencing |
| `agent_harness.application.concurrency` | `RunConcurrencyGuard` & `ConcurrencyPolicy` (interactive reservation + per-user caps) |
| `agent_harness.application.always_on_worker` | Phase 2 `AlwaysOnWorker` (leased timers, advisory-locked inbox batching, re-auth recovery) |

---

## Architecture & Governance

- Full architecture specification: [`docs/architecture_spec.md`](../../docs/architecture_spec.md)
- Anti-Overfit engineering contract: [`AGENTS.md`](../../AGENTS.md)
- Automated boundary fitness test: `pytest packages/enterprise-agent-harness/tests/test_generalization_audit.py`
