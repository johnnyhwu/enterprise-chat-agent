# EnterpriseChat Agent Platform — Engineering & Anti-Overfit Contract (`AGENTS.md`)

> **Target Audience**: Every AI coding agent (Antigravity / AGY, Claude Code, Codex, Cursor) and human engineer working in this repository.
> **Single Source of Truth**: Always read `docs/architecture_spec.md` before modifying architecture, schemas, APIs, or Core Harness behavior.

---

## 1. The #1 Rule: Zero Core Overfitting (Anti-Overfit First)

`src/agent_harness` (`enterprise-agent-harness`) is a **general-purpose, reusable Python SDK** shared across Main Agent and all department Domain Agents. The single biggest risk in long-lived agent codebases is **gradual Core overfitting**—sneaking business-specific `if/else` logic into `domain/`, `ports/`, `application/`, or `tools/`.

### Mandatory Decision Tree Before Touching Core Harness
Before editing ANY file under `src/agent_harness/{domain,ports,application,tools}/`, ask:

1. **Can this be a Plugin (`Hook` + `Tool` + `TurnPlanner`) in `examples/enterprise-platform/services/main-agent-service/src/main_agent_service/plugins/`?**
   - If YES → **DO NOT touch Core.** Implement it as an external plugin.
2. **Can this be expressed as a declarative capability on `ToolDefinition`, `HookResult`, or `TurnPlan`?**
   - Example (GOOD): `ToolDefinition(..., untrusted_output=True, side_effect=ToolSideEffect.NON_IDEMPOTENT_WRITE, allowed_run_modes=frozenset({"background"}))`
   - Example (FORBIDDEN): `if tool.name in {"search_tkms", "call_agent"}:` inside `orchestrator.py` or `tool_dispatcher.py`.
3. **Can this be a new Outbound Adapter implementing an existing Port in `ports/`?**
   - Example (GOOD): Swapping `StructuredMemoryAdapter`, `DBOSRuntimeAdapter`, or a custom `EventTriagePort` adapter at the Composition Root (`AgentApp`).
   - Example (FORBIDDEN): Hardcoding vendor/business logic inside `ContextAssembler` or `AlwaysOnWorker`.

### Hard Forbidden Patterns in Core Harness (Enforced by `test_generalization_audit.py`)
- **NEVER** reference department/product/plugin names (`tkms`, `jev`, `finance_agent`, `hr_agent`, `ops_agent`, `wiki_agent`, `ag_chart`, `ag_grid`, `docling`, etc.) anywhere in `src/agent_harness/`.
- **NEVER** add feature-specific fields (e.g., `guardrail_summary`, `tkms_spaces`) to `TurnOrchestrator`, `ContextAssembler`, or `SessionNode`. Use generic mechanisms (`HookResult.short_circuit(..., context_summary=..., redacted_input=...)`, `TurnPlan`, `TurnMetadata`).
- **NEVER** import concrete infrastructure or adapter libraries inside `domain/`, `ports/`, `application/`, or `tools/`.

---

## 2. Hexagonal Architecture & Strict `import` Direction

```text
  [Composition Root: AgentApp / services/*/app.py]  ← ONLY place allowed to wire adapters + application
                         │
                         ▼
        adapters/   (FastAPI, asyncpg, Redis, MinIO, PydanticAI, DBOS)
           │
           ├──▶ application/  (TurnOrchestrator, ContextAssembler, ToolDispatcher, AlwaysOnWorker...)
           ├──▶ tools/        (Core built-in tools)
           │       │
           ▼       ▼
        ports/      (21 Outbound Protocols + 3 Inbound UseCases — depends ONLY on domain/)
           │
           ▼
        domain/     (Pure dataclasses / StrEnums / Value Objects — ZERO external imports)
```

### 3-Second PR Self-Check
If a diff adds `import fastapi`, `import asyncpg`, `import minio`, `import redis`, `import httpx`, `import pydantic_ai`, `import dbos`, or `from agent_harness.adapters...` inside `domain/`, `ports/`, `application/`, or `tools/` → **STOP and refactor to a `Protocol` in `ports/` + Adapter in `adapters/`.**

---

## 3. Non-Negotiable Security, Multi-Tenancy & Fail-Closed Rules

1. **Identity & Tenant Isolation**:
   - Every store, tool, and adapter method MUST accept `auth: AuthContext` and enforce `user_id = auth.user_id`.
   - `user_id` MUST NEVER come from request payloads or LLM tool arguments (stripped by `TurnPlan._scrub()` and `ToolDispatcher`).
2. **PostgreSQL RLS (`NOBYPASSRLS` + `FORCE ROW LEVEL SECURITY`)**:
   - Every tenant query MUST run inside `tenant_transaction(auth)` using parameterized `SELECT set_config('app.current_user_id', $1, true)` (NEVER string-interpolated `SET LOCAL`).
   - `app.system_scheduler = '1'` is **ONLY** permitted inside `PgTimerStore._scheduler_transaction()` for `claim_due`. Never reuse it for any other query.
   - `POST /api/v1/timers/tick` MUST remain strictly tenant-scoped (`user_id=auth.user_id`).
3. **Concurrency & Replay Safety (Phase 2 Always-On)**:
   - `PgEventInboxAdapter.claim_batch` MUST acquire `pg_advisory_xact_lock` per `(user_id, session_id)` before checking `processing` events.
   - `PgTimerStore.claim_due` MUST atomically advance `next_run_at` by the lease window (`300s`), and status updates MUST use CAS (`expected_status`) so cancelled/paused timers are never resurrected.
   - `ToolSideEffect.NON_IDEMPOTENT_WRITE` tools MUST never be auto-replayed after an ambiguous crash (`prior_dispatched_call_ids` two-phase checkpoint).
4. **Zero-Trust Files, Sandbox & Web Security**:
   - Artifact keys MUST include `users/{user_id}/sessions/{session_id}/branches/{branch_id}/...`.
   - `/uploads/` is **strictly read-only** for both Agent tools and Sandbox write-back.
   - Sandbox runs with `egress: []` (no network). Main Agent validates 2-minute GET tickets and pushes bytes into `/v1/exec`; Domain Agent validates PUT tickets and blocks link-local / cloud metadata IPs (`169.254.169.254`, IPv4-mapped IPv6).
   - Linux Landlock MUST keep `/proc` restricted to `/proc/self`, `/proc/cpuinfo`, `/proc/meminfo`, `/proc/stat`.
   - UI downloads MUST stream through BFF with `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`, RFC 5987 CJK `Content-Disposition`, and raster-only inline MIME allowlists (NEVER inline SVG/HTML).
   - **Fail-Closed Defaults**: Empty `REDACT` output → block; empty TKMS `spaces` → return 0 results (never broaden to all spaces); `VITE_ENABLE_DEV_IDENTITIES=false` → empty token (never fallback to demo user); Nginx SSE `/stream` → `access_log off` + bounded `asyncio.Queue(maxsize=2_000)`.

---

## 4. Environment & Packaging Rules (STRICT)

- **NEVER install global system Python/Node packages on the host.**
- Python: **3.12+**, managed strictly inside `.venv/` via `uv` (`uv run ...` or `.venv/bin/...`).
- UI (`examples/enterprise-platform/web-ui/`): Node 20 / Vite / Vitest runs cleanly inside Docker or project-local `node_modules`.
- Modern Python typing only: `list[...]`, `X | None`, `Protocol`, `StrEnum`, `@dataclass(frozen=True)`, Pydantic v2.

---

## 5. Mandatory AI Agent Workflow (Follow Every Time)

When starting any non-trivial task in this repository:

1. **Read First**: Inspect `docs/architecture_spec.md` for the relevant section + existing tests for the target module.
2. **Design Check**: Verify your change belongs in a Plugin/Adapter rather than Core Harness (Section 1 & 2).
3. **Implement Minimal, Clean Diff**: Keep functions small, typed, and fail-closed.
4. **Add Regression Tests**:
   - Every bug fix MUST include a regression test that fails without the fix and passes with it.
   - Every new Core capability MUST preserve or extend `tests/test_generalization_audit.py`.
   - Every new store/endpoint MUST include a cross-tenant isolation test (User A cannot read/write/trigger User B's data).
5. **Run the Full Verification Gate (ALL must pass before finishing)**:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   uv run pytest tests/test_generalization_audit.py -v
   uv run pytest -q
   ```
   - If you modified Dockerfiles, migrations, BFF/Main Agent/Sandbox/UI integration, also verify:
     ```bash
     docker compose -f examples/enterprise-platform/docker-compose.yml up -d --build
     RUN_DOCKER_E2E=1 uv run pytest examples/enterprise-platform/tests/test_docker_e2e.py -vv
     ```
6. **Spec Alignment**: If you changed public APIs, DB schema, Ports, Hook semantics, or architectural decisions, update `docs/architecture_spec.md` (and add an ADR in `§18` if introducing a new trade-off) in the same PR.

---

## 6. Never Do These

- Never skip, weaken, or `@pytest.mark.skip` failing tests to make CI green.
- Never commit `.env`, real API keys, SSO tokens, or internal company product names.
- Never bypass `test_generalization_audit.py` by weakening its regex or AST checks.
- Never leave dead code, duplicate adapters, or undocumented magic constants.
