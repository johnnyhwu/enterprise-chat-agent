# EnterpriseChat Agent Platform — Claude Code Rules (`CLAUDE.md`)

> **Master Ruleset**: Read and strictly follow [`AGENTS.md`](./AGENTS.md) and [`docs/architecture_spec.md`](./docs/architecture_spec.md) before making any changes.
> `AGENTS.md` is the canonical cross-agent engineering contract for this repository (shared by AGY, Claude Code, Codex, and human engineers).

## Quick-Reference Non-Negotiables
1. **Zero Core Overfitting**: Never hardcode business/department/plugin names (`tkms`, `jev`, `docling`, `ag_chart`, etc.) or feature-specific branches inside `packages/enterprise-agent-harness/src/agent_harness/`. Prefer Plugins (`services/main-agent-service/src/main_agent_service/plugins/`) or declarative `ToolDefinition` / `TurnPlan` / `HookResult` fields.
2. **Strict Hexagonal Imports**: `domain/` → zero external deps; `ports/` → `domain/` only; `application/` & `tools/` → `domain/` + `ports/` only; `adapters/` → implements `ports/`.
3. **Parameterized RLS & Multi-Tenancy**: Always use `tenant_transaction(auth)` (`SELECT set_config('app.current_user_id', $1, true)`) — NEVER string-interpolated `SET LOCAL`. `user_id` comes ONLY from verified `AuthContext`.
4. **Zero Host Pollution**: Use `.venv/` via `uv` strictly; never install global Python/Node packages.
5. **Mandatory Pre-Finish Gate**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   uv run pytest packages/enterprise-agent-harness/tests/test_generalization_audit.py -v
   uv run pytest -q
   ```
   (Plus `RUN_DOCKER_E2E=1 uv run pytest tests/test_docker_e2e.py -vv` whenever changing Docker, migrations, or cross-service integration.)
6. **Spec Alignment**: Keep `docs/architecture_spec.md` aligned whenever changing APIs, schemas, Ports, or architectural decisions.
