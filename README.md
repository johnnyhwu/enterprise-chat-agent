# `enterprise-agent-harness` — Enterprise Hexagonal Agent SDK

A reusable, stateless, zero-PVC, Hexagonal Python 3.12+ Agent SDK engineered for **100K+ internal users**, **1,000+ concurrent requests**, and **zero cross-tenant data leakage**.

> This repository **is** the `enterprise-agent-harness` Python package (`src/agent_harness/`), accompanied by progressive runnable examples under [`examples/`](./examples/) — from a 75-line Domain Agent starter to a complete 9-container enterprise reference platform.

---

## 1. Install the SDK

Install directly from GitHub — only `src/agent_harness/` is packaged (zero example services or UI pulled):

```bash
# Core SDK
uv add "enterprise-agent-harness @ git+https://github.com/johnnyhwu/enterprise-chat-agent.git"

# With optional multimodal upload/vision or Phase 2 Always-On (DBOS + AES-256-GCM + Cron)
uv add "enterprise-agent-harness[multimodal,durable] @ git+https://github.com/johnnyhwu/enterprise-chat-agent.git"
```

---

## 2. Quick Start (15-Line Domain Agent)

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

### Hexagonal Design: Adapter vs. Plugin
- **Adapter (`ports/` + `adapters/`) — 1-to-1 slot swap**: Replace `MemoryPort`, `CompactionPort`, `SessionStorePort`, `ArtifactStorePort`, `RealtimeBusPort`, `TaskRuntimePort`, `LLMEnginePort`, or `SandboxPort` at the Composition Root (`HarnessPorts`) without touching Core.
- **Plugin (`PluginManifest`) — 1-to-many composition**: Bundle domain **Tools**, **Skills**, **6 Lifecycle Hooks**, **`TurnPlanner`**, and **`prompt_fragment`**. Tools declare capabilities (`side_effect`, `untrusted_output`, `allowed_run_modes`, `omitted_params`, `bound_params`) so Core stays 100% business-agnostic.

---

## 3. Repository Layout & Progressive Examples

```text
enterprise-chat-agent/
├── src/agent_harness/                 # ★ Core SDK (domain, ports, application, tools, adapters, app.py)
├── tests/                             # ★ Core SDK unit, security & anti-overfit audit tests
├── migrations/                        # ★ PostgreSQL DDL + FORCE ROW LEVEL SECURITY migrations
├── examples/
│   ├── minimal-domain-agent/          # Example 1 (~75 lines): custom Tool + custom MemoryPort adapter
│   └── enterprise-platform/           # Example 2 (9-container stack): BFF, Main Agent, Sandbox, Domain Agent, MCP, React UI
├── docs/
│   ├── architecture_spec.md           # Complete architecture specification (v3.0, 10 diagrams, ADRs, Q&A)
│   └── diagrams/                      # High-resolution architecture diagrams
├── AGENTS.md & CLAUDE.md              # Anti-Overfit & Hexagonal Architecture governance contract
└── pyproject.toml                     # Root package: enterprise-agent-harness (v0.5.0)
```

| Example | What It Shows | Quick Start |
|---|---|---|
| [`examples/minimal-domain-agent/`](./examples/minimal-domain-agent/) | Custom `MemoryPort` adapter + declarative `ToolDefinition` (`bound_params`, `omitted_params`, `untrusted_output`) | `uv run uvicorn --app-dir examples/minimal-domain-agent app:asgi_app --port 8090` |
| [`examples/enterprise-platform/`](./examples/enterprise-platform/) | Full 9-container enterprise stack: SSO/AAA, PG RLS, MinIO, Redis, Landlock Sandbox, A2A, MCP, React 18 UI, Locust 1,000-user loadtest | `make docker-up` → http://localhost:8080 |

---

## 4. Development & Verification Gate

All dependencies live strictly inside `.venv/` managed by `uv` (zero global host pollution):

```bash
# Sync SDK + example workspace packages + dev tools
make setup

# Lint & format check
uv run ruff check .
uv run ruff format --check .

# Anti-Overfit & Hexagonal boundary audit (18 checks)
uv run pytest tests/test_generalization_audit.py -v

# Full Python unit + integration + security regression suite (1,275+ tests)
uv run pytest -q

# Full 9-container Docker stack + live E2E (real Linux Landlock & PostgreSQL RLS)
make docker-up
make docker-e2e
```
