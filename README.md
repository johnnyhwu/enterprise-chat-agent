# Enterprise Multi-User AI Agent Platform (`enterprise-chat-agent`)

Production-ready Phase 1 implementation of a **Stateless, Zero-PVC, Hexagonal Multi-User AI Agent Platform** engineered for **100K+ internal users** and **1,000+ concurrent active requests**, with **Zero Cross-User Data Leakage**.

> **Architecture Specification**: See [docs/architecture_spec.md](./docs/architecture_spec.md) for the complete system topology, Hexagonal Architecture, 6-layer Defense-in-Depth security model, PostgreSQL DDL + RLS, API contracts, ADRs, and Stakeholder Q&A.

---

## Repository Structure

```text
enterprise-chat-agent/
├── docs/
│   ├── architecture_spec.md               # Formal architecture spec (v1.3, synced with Phase 1)
│   └── diagrams/                          # 6 high-resolution architecture diagrams
├── packages/
│   └── enterprise-agent-harness/          # Shared Python SDK (Hexagonal: domain, ports, application, tools, adapters, mocks)
├── services/
│   ├── backend-bff/                       # FastAPI BFF + Multi-Session SSE + Antigravity Queue + Interactive Demo Web UI
│   ├── main-agent-service/                # Main Agent Microservice (A2A Router, TKMS, Guardrail, SourceRef, AG-Chart/Grid Skills)
│   └── sandbox-executor/                  # Isolated Ephemeral Landlock Sandbox Pool (offline, no pip install)
├── tests/
│   └── test_e2e_full_stack.py             # Cross-service E2E, Security Penetration & Chaos/Failover suite
├── loadtests/
│   ├── locustfile.py                      # Locust 1,000-user load test
│   └── run_concurrency_benchmark.py       # 1,000-concurrent multi-tenant benchmark
├── docker-compose.yml                     # PostgreSQL (pgvector/pgvector:pg16), Redis 7, MinIO
├── pyproject.toml                         # uv workspace (Python 3.12+, isolated .venv inside repo)
└── Makefile
```

---

## Quick Start (Zero Machine Pollution)

All dependencies live strictly inside this repository's `.venv/` managed by `uv`.

```bash
# 1. Sync isolated Python 3.12 workspace environment
make setup

# 2. Launch Interactive Enterprise Demo Web UI (zero Docker required, in-process mode)
make demo
# Open http://localhost:8001 in your browser!
```

### Demo Personas (Interactive UI Persona Switcher)
| Persona | Bearer Token | Capabilities |
| :--- | :--- | :--- |
| **Alice** | `token-alice` | Full Access (`finance_agent`, `hr_agent`, `ops_agent`, `ag-chart`, `ag-grid`, TKMS) |
| **Bob** | `token-bob` | Finance Only (`finance_agent`, `ag-chart`, `ag-grid`, TKMS — blocked from `hr_agent`) |
| **Carol** | `token-carol` | Restricted (no Domain Agents, `ag-grid` only) |

---

## Verification & Testing

```bash
# Lint all packages & services
make lint

# Run full unit + integration + cross-service E2E + security + failover test suite (625+ tests)
make test

# Run 1,000-concurrent multi-tenant benchmark (verifies P95 < 200ms, 0% 5xx, 0 cross-tenant leaks)
make benchmark

# Optional: Start PostgreSQL (pgvector), Redis, and MinIO via Docker Compose
make infra-up
```
