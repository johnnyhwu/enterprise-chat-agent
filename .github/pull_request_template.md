## Summary
<!-- Briefly describe what changed and why. -->

## Architecture & Anti-Overfit Checklist (Required for Humans & AI Agents)
- [ ] **Plugin-First / Zero Core Overfit**: If adding business or department logic, it lives in `services/*/plugins/` or an Adapter—NOT hardcoded in `packages/enterprise-agent-harness/src/agent_harness/{domain,ports,application,tools}/`.
- [ ] **Hexagonal Purity**: No infrastructure/framework imports (`fastapi`, `asyncpg`, `redis`, `minio`, `httpx`, `pydantic_ai`, `dbos`) added inside `domain/`, `ports/`, `application/`, or `tools/`.
- [ ] **Multi-Tenant Security & Fail-Closed**: `user_id` comes strictly from verified `AuthContext`; PostgreSQL queries use parameterized `set_config('app.current_user_id', $1, true)`; new endpoints/stores have cross-tenant isolation tests.
- [ ] **Regression Tests Added**: Happy path, edge cases, and failure/security cases are covered; `test_generalization_audit.py` passes without weakening assertions.
- [ ] **Spec Alignment**: `docs/architecture_spec.md` updated if APIs, DB schema, Ports, Hooks, or architectural trade-offs (ADR) changed.

## Verification Output
```text
uv run ruff check . && uv run ruff format --check .
uv run pytest packages/enterprise-agent-harness/tests/test_generalization_audit.py -v
uv run pytest -q
```
