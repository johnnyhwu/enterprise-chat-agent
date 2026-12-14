# Enterprise Agent Platform — Engineering Rules for AI Workers

## Single Source of Truth
- Always read `docs/architecture_spec.md` before designing or implementing any component.
- Follow the Hexagonal Architecture (Ports & Adapters), PostgreSQL schema, API contracts, and 6-layer security rules defined in `docs/architecture_spec.md`.

## Environment & Packaging Rules (STRICT)
- **NEVER install system packages or global pip packages.**
- Use `uv` strictly inside this repo's virtual environment (`.venv/`).
- Run tests with: `uv run pytest`
- Run linter/formatter with: `uv run ruff check .` and `uv run ruff format --check .`
- Python version: **3.12+**. Use modern type annotations (`list[...]`, `X | None`, `Protocol`, `StrEnum`, `dataclass` / Pydantic v2 `BaseModel`).

## Architectural Boundaries (Hexagonal)
1. `packages/enterprise-agent-harness/src/agent_harness/domain/`
   - Pure domain models & value objects ONLY.
   - **Zero imports** from FastAPI, asyncpg, redis, minio, httpx, pydantic_ai, or any infrastructure library.
2. `packages/enterprise-agent-harness/src/agent_harness/ports/`
   - Pure `typing.Protocol` interfaces depending ONLY on `domain/`.
3. `packages/enterprise-agent-harness/src/agent_harness/application/`
   - Core orchestration (`TurnOrchestrator`, `ContextAssembler`, `HookBus`, `PluginLoader`, `ToolDispatcher`, `PendingQueueManager`).
   - Depends ONLY on `domain/` and `ports/`. NEVER import concrete adapters.
4. `packages/enterprise-agent-harness/src/agent_harness/tools/`
   - Core built-in tools depending ONLY on `domain/` and `ports/`.
5. `packages/enterprise-agent-harness/src/agent_harness/adapters/`
   - Concrete inbound/outbound/mock adapters implementing `ports/`.

## Security & Multi-Tenancy Rules (NON-NEGOTIABLE)
- Every store/tool/adapter method MUST accept `auth: AuthContext` and enforce `user_id = auth.user_id`.
- `user_id` MUST NEVER come from request body or LLM tool arguments — only from verified `AuthContext`.
- PostgreSQL queries MUST set `SET LOCAL app.current_user_id = ...` inside transactions so RLS enforces tenant isolation.
- All file paths in virtual workspace MUST prevent path traversal (`..`, absolute escape).
- Artifact storage keys MUST be prefixed with `users/{auth.user_id}/sessions/{session_id}/branches/{branch_id}/...`.
- Domain Agent thinking streams MUST bypass Main Agent LLM context and go directly to the session's SSE stream.

## Testing Standards
- Every module must ship with thorough `pytest` + `pytest-asyncio` unit tests covering happy paths, edge cases, error handling, and cross-tenant isolation.
- Keep tests fast, deterministic, and independent (no external network required for unit tests).
- Never skip failing tests or weaken assertions.
