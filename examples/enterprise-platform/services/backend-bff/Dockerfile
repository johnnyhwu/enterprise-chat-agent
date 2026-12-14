# syntax=docker/dockerfile:1.7
# Backend BFF — SSO verification, Session/Queue/Upload APIs, Last-Event-ID SSE, demo Web UI
# (spec §2.1 #1, Deployment #1, HPA 3–15 pods).
#
# The BFF depends on the in-repo `enterprise-agent-harness` workspace package, so the
# build context is the REPOSITORY ROOT:
#   docker build -f examples/enterprise-platform/services/backend-bff/Dockerfile -t backend-bff:0.1.0 .
#
# Runtime configuration (env):
#   BFF_DISPATCH_MODE=http  MAIN_AGENT_URL=http://main-agent:8080   # production
#   BFF_DISPATCH_MODE=inprocess                                      # self-contained demo
#   DATABASE_URL / REDIS_URL / MINIO_ENDPOINT / MINIO_ACCESS_KEY / MINIO_SECRET_KEY / MINIO_BUCKET
#   BFF_ALLOW_DEMO_TOKENS=0 once a real OIDC TokenVerifier is wired in.

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /src
# Dependency layer first (cache-friendly): workspace manifests + lockfile only.
COPY pyproject.toml uv.lock ./
COPY examples/enterprise-platform/services/backend-bff/pyproject.toml examples/enterprise-platform/services/backend-bff/pyproject.toml
COPY examples/enterprise-platform/services/main-agent-service/pyproject.toml examples/enterprise-platform/services/main-agent-service/pyproject.toml
COPY examples/enterprise-platform/services/sandbox-executor/pyproject.toml examples/enterprise-platform/services/sandbox-executor/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package backend-bff

COPY src src
COPY examples/enterprise-platform/services/backend-bff examples/enterprise-platform/services/backend-bff
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package backend-bff

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 bff \
    && useradd --system --uid 10001 --gid bff --home-dir /nonexistent --shell /usr/sbin/nologin bff

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BFF_DISPATCH_MODE=inprocess \
    BFF_SSE_HEARTBEAT_SECONDS=15

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"]

ENTRYPOINT ["/usr/bin/tini", "--"]
# SSE needs long-lived connections: no worker timeout, proxy headers honoured behind Ingress.
CMD ["uvicorn", "backend_bff.app:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-keep-alive", "75", "--no-access-log"]
