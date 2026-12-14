# Enterprise Platform Reference Example

A complete, runnable **9-container enterprise reference stack** demonstrating how to wire `enterprise-agent-harness` into production infrastructure:

- `services/main-agent-service/` — Main Agent (`A2ARouter`, `TKMS`, `Guardrail`, `SourceRef`, `TurnPlanner`, `AlwaysOnWorker`, `RunConcurrencyGuard`)
- `services/backend-bff/` — FastAPI BFF, multi-session SSE streaming, secure upload/download proxy (`nosniff`, CSP `sandbox`, RFC 5987)
- `services/sandbox-executor/` — Ephemeral offline Linux Landlock sandbox (`egress: []`, startup live self-check, `O_NOFOLLOW`/`fstat`)
- `services/domain-agent/` — Stateless Google A2A Domain Agent built on `AgentApp.for_domain_agent()`
- `services/mcp-server/` — Example MCP tool server (`search_tkms`, `source_reference`)
- `web-ui/` — React 18 + Vite + Tailwind + Nginx production chat UI (AG-Grid / AG-Charts / multimodal upload)
- `loadtests/` — Locust 1,000-user load test & concurrency benchmark
- `tests/` — Full-stack & live Docker E2E test suites

## Run the Full Stack

From the repository root:

```bash
cp .env.example .env
make docker-up          # or: docker compose -f examples/enterprise-platform/docker-compose.yml up -d --build
# Open http://localhost:8080
```

Run live Docker E2E verification:

```bash
make docker-e2e
```

## Demo Personas (Dev Mode)

| Persona | Bearer Token | Capabilities |
| :--- | :--- | :--- |
| **Alice** | `token-alice` | Full Access (`finance_agent`, `hr_agent`, `ops_agent`, `ag-chart`, `ag-grid`, TKMS) |
| **Bob** | `token-bob` | Finance Only (`finance_agent`, `ag-chart`, `ag-grid`, TKMS — blocked from `hr_agent`) |
| **Carol** | `token-carol` | Restricted (no Domain Agents, `ag-grid` only) |
