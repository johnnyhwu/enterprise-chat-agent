# syntax=docker/dockerfile:1.7
# Main Agent Service — stateless agent execution engine (spec §2.1 #2, Deployment #2).
#
# Build from the REPOSITORY ROOT (the service depends on the workspace SDK package):
#   docker build -f examples/enterprise-platform/services/main-agent-service/Dockerfile -t main-agent-service:0.1.0 .
#
# Runtime configuration (environment):
#   LLM_MODE=mock|litellm      LITELLM_BASE_URL, LITELLM_API_KEY (secret), LLM_MODEL
#   A2A_MODE=mock|http         FINANCE_AGENT_URL, HR_AGENT_URL, OPS_AGENT_URL (agent_config.yaml)
#   SANDBOX_MODE=http|none     SANDBOX_URL, SANDBOX_TOKEN (secret)
#   SSO_JWT_SECRET (secret), SSO_ISSUER, SSO_AUDIENCE, ALLOW_MOCK_SSO=false in production
#   AAA_URL                    real AAA service (mock personas when unset)
#   OTEL_EXPORTER_OTLP_ENDPOINT  Langfuse / OTel collector
#
# Expected orchestrator hardening: runAsNonRoot, readOnlyRootFilesystem, drop ALL capabilities,
# no Ingress sticky sessions (the pod keeps no per-user state; checkpoints live in PostgreSQL).

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# 1) Dependency layer: only lock + workspace manifests, so code edits keep this layer cached.
COPY pyproject.toml uv.lock ./
COPY examples/enterprise-platform/services/main-agent-service/pyproject.toml examples/enterprise-platform/services/main-agent-service/pyproject.toml
COPY examples/enterprise-platform/services/backend-bff/pyproject.toml examples/enterprise-platform/services/backend-bff/pyproject.toml
COPY examples/enterprise-platform/services/sandbox-executor/pyproject.toml examples/enterprise-platform/services/sandbox-executor/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package main-agent-service

# 2) Project layer: the SDK and the service, installed non-editable into the venv.
COPY src src
COPY examples/enterprise-platform/services/main-agent-service examples/enterprise-platform/services/main-agent-service
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package main-agent-service

# 3) OpenAI-compatible client for LLM_MODE=litellm (PydanticAI -> LiteLLM proxy -> vLLM).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python "openai>=1.40,<3"

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 agent \
    && useradd --system --uid 10001 --gid agent --home-dir /nonexistent --shell /usr/sbin/nologin agent

COPY --from=builder /opt/venv /opt/venv
COPY examples/enterprise-platform/services/main-agent-service/config /srv/main-agent/config
COPY examples/enterprise-platform/services/main-agent-service/skills /srv/main-agent/skills
COPY examples/enterprise-platform/services/main-agent-service/prompts /srv/main-agent/prompts

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AGENT_CONFIG_PATH=/srv/main-agent/config/agent_config.yaml \
    SKILLS_DIR=/srv/main-agent/skills \
    SYSTEM_PROMPT_PATH=/srv/main-agent/prompts/main_agent.md \
    LLM_MODE=mock \
    A2A_MODE=mock \
    SANDBOX_MODE=http \
    SANDBOX_URL=http://sandbox-executor:8080

USER 10001:10001
WORKDIR /srv/main-agent
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status == 200 else 1)"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "main_agent_service.app:create_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--no-access-log", \
     "--timeout-graceful-shutdown", "30"]
