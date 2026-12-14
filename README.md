# EnterpriseChat Agent Platform & Harness SDK (`enterprise-chat-agent`)

> **The centerpiece of this repository is [`packages/enterprise-agent-harness`](./packages/enterprise-agent-harness/)** — a reusable, zero-PVC, Hexagonal Python 3.12+ Agent SDK built for **100K+ internal users**, **1,000+ concurrent requests**, and **strict multi-tenant isolation**.
>
> Everything else in this repository (`services/*`, `enterprise-chat-ui/`, `docker-compose.yml`, `loadtests/`) is a **complete, runnable Reference Platform** demonstrating how to wire the SDK into a real enterprise stack (SSO/AAA, PostgreSQL RLS, MinIO, Redis, Linux Landlock Sandbox, Google A2A Domain Agents, MCP, and React Web UI).

---

## 1. Core SDK: `enterprise-agent-harness`

If you are building a **Main Agent** or a department **Domain Agent**, you only need the SDK package under [`packages/enterprise-agent-harness`](./packages/enterprise-agent-harness/). See the standalone **[SDK Guide](./packages/enterprise-agent-harness/README.md)** and the 60-line **[Minimal Domain Agent Example](./examples/minimal-domain-agent/)**.

### Install Only the SDK (No UI / BFF / Sandbox Pulled)

```toml
# In your service's pyproject.toml
[tool.uv.sources]
enterprise-agent-harness = { git = "https://github.com/johnnyhwu/enterprise-chat-agent", subdirectory = "packages/enterprise-agent-harness" }
```

Optional extras keep the core lightweight:
- `enterprise-agent-harness[multimodal]` — Four-Lane upload preprocessing (PDF/Office/CSV/images) + VLM vision tools.
- `enterprise-agent-harness[durable]` — Phase 2 Always-On execution (DBOS step replay, AES-256-GCM token cipher, Cron/Timer scheduler).

### Key Capabilities
- **Hexagonal Architecture (21 Outbound Ports + 3 Inbound UseCases)**: Swap `MemoryPort`, `CompactionPort`, `SessionStorePort`, `ArtifactStorePort`, `RealtimeBusPort`, or `TaskRuntimePort` at the Composition Root (`AgentApp`) without touching Core.
- **Anti-Overfit Plugin System**: Extend via `PluginManifest` (Tools + Skills + 6 Lifecycle Hooks + `TurnPlanner` + `PromptFragment`) and declarative `ToolDefinition` flags (`side_effect`, `untrusted_output`, `allowed_run_modes`, `omitted_params`, `bound_params`).
- **Context Engineering**: KV-cache-friendly frozen prefix, token-aware non-destructive compaction, visibility-verified Read-Dedup, Pi-style Session Tree & Edit-and-Fork, and Antigravity-style Pending Queue (`next_iter` / `force_steer` / `after_turn`).
- **Phase 2 Always-On & Concurrency Isolation**: Event Inbox (`pg_advisory_xact_lock`), atomic leased Timers with CAS `expected_status`, AES-256-GCM AEAD token encryption, DBOS durable replay, and pod-level `RunConcurrencyGuard` protecting interactive users from background cron floods (`HTTP 429` + `Retry-After`).

---

## 2. Reference Platform (Complete Runnable Stack)

The directories outside `packages/enterprise-agent-harness/` form a working enterprise reference deployment so teams can see how every port, plugin, and security boundary connects end-to-end:

| Path | Role | Purpose |
|---|---|---|
| [`packages/enterprise-agent-harness/`](./packages/enterprise-agent-harness/) | **Core SDK (Star)** | Reusable Hexagonal Agent Harness Python SDK (`v0.5`) |
| [`examples/minimal-domain-agent/`](./examples/minimal-domain-agent/) | **SDK Starter** | ~60-line Domain Agent with custom Tool + custom `MemoryPort` adapter |
| [`services/main-agent-service/`](./services/main-agent-service/) | Reference Service | Main Agent wiring (`A2ARouter`, `TKMS`, `Guardrail`, `SourceRef`, `TurnPlanner`, `AlwaysOnWorker`) |
| [`services/backend-bff/`](./services/backend-bff/) | Reference Service | FastAPI BFF, SSE streaming, file upload/download proxy (`nosniff`, CSP `sandbox`, RFC 5987) |
| [`services/sandbox-executor/`](./services/sandbox-executor/) | Reference Service | Ephemeral offline Linux Landlock sandbox (`egress: []`, startup live self-check, `O_NOFOLLOW`/`fstat`) |
| [`services/domain-agent/`](./services/domain-agent/) | Reference Service | Example stateless A2A Domain Agent built on `AgentApp.for_domain_agent()` |
| [`services/mcp-server/`](./services/mcp-server/) | Reference Service | Example MCP server (`search_tkms`, `source_reference`) |
| [`enterprise-chat-ui/`](./enterprise-chat-ui/) | Reference Web UI | React 18 + Vite + Tailwind + Nginx production-grade chat UI (AG-Grid / AG-Charts / multi-session) |
| [`docs/architecture_spec.md`](./docs/architecture_spec.md) | Architecture Spec | Formal spec (`v3.0`) with 10 architecture diagrams, DDL + RLS, ADRs, and Q&A |
| [`AGENTS.md`](./AGENTS.md) & [`CLAUDE.md`](./CLAUDE.md) | Governance | Anti-Overfit & Hexagonal Architecture contract enforced by CI |

---

## 3. Quick Start

All Python dependencies are isolated inside this repo's `.venv/` managed by `uv` (zero global host pollution).

### Run the Full Reference Stack (Docker Compose — 9 Containers)

```bash
cp .env.example .env
docker compose up -d --build
# Open http://localhost:8080 in your browser
```

### Run Local Development & Verification Gate

```bash
# Sync isolated Python 3.12 workspace environment
uv sync --all-packages --all-extras

# Lint & format check
uv run ruff check .
uv run ruff format --check .

# Anti-Overfit & Hexagonal boundary audit (18 checks)
uv run pytest packages/enterprise-agent-harness/tests/test_generalization_audit.py -v

# Full unit + integration + security regression suite (1,275+ tests)
uv run pytest -q

# Live Docker E2E suite (6/6 tests including real Linux Landlock & PostgreSQL RLS)
RUN_DOCKER_E2E=1 uv run pytest tests/test_docker_e2e.py -vv
```

### Demo Personas (Dev Mode)

| Persona | Bearer Token | Capabilities |
| :--- | :--- | :--- |
| **Alice** | `token-alice` | Full Access (`finance_agent`, `hr_agent`, `ops_agent`, `ag-chart`, `ag-grid`, TKMS) |
| **Bob** | `token-bob` | Finance Only (`finance_agent`, `ag-chart`, `ag-grid`, TKMS — blocked from `hr_agent`) |
| **Carol** | `token-carol` | Restricted (no Domain Agents, `ag-grid` only) |
