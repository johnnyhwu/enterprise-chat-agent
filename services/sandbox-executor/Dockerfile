# syntax=docker/dockerfile:1.7
# Sandbox Executor — isolated, network-less Python/Bash execution pool (spec §2.1 #4, §9 line 6).
#
# Build (context = this directory):
#   docker build -t sandbox-executor:0.1.0 services/sandbox-executor
#
# Runtime hardening expected from the orchestrator (not expressible in a Dockerfile):
#   - Kubernetes NetworkPolicy with `egress: []` (deny all egress)
#   - cgroup CPU / memory / pids limits (resources.limits + pids limit)
#   - securityContext: runAsNonRoot, readOnlyRootFilesystem, allowPrivilegeEscalation: false,
#     capabilities.drop: [ALL], seccompProfile: RuntimeDefault
#   - an emptyDir (medium: Memory, sizeLimit) mounted at /tmp/sandbox-jobs
#   - a kernel with Landlock (>= 5.13; >= 6.7 for TCP denial) and SANDBOX_REQUIRE_LANDLOCK=1

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

RUN uv venv --python /usr/local/bin/python /opt/venv

# Pre-baked data / charting stack: runtime `pip install` is forbidden and impossible offline.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python \
        "numpy>=2.1,<3" \
        "pandas>=2.2,<3" \
        "scipy>=1.14,<2" \
        "pyarrow>=18,<20" \
        "openpyxl>=3.1,<4" \
        "matplotlib>=3.9,<4" \
        "plotly>=5.24,<7" \
        "seaborn>=0.13,<1" \
        "tabulate>=0.9,<1" \
        "python-dateutil>=2.9,<3" \
        "pydantic>=2.9,<3"

COPY pyproject.toml ./src-build/pyproject.toml
COPY src ./src-build/src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python ./src-build

# ---------------------------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ripgrep tini \
    && rm -rf /var/lib/apt/lists/* \
    # No package managers inside the sandbox image.
    && python -m pip uninstall -y pip setuptools wheel || true \
    && rm -f /usr/local/bin/pip* /usr/local/bin/easy_install*

RUN groupadd --system --gid 10001 sandbox \
    && useradd --system --uid 10001 --gid sandbox --home-dir /nonexistent --shell /usr/sbin/nologin sandbox \
    && install -d -o sandbox -g sandbox -m 0700 /tmp/sandbox-jobs

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MPLBACKEND=Agg \
    SANDBOX_WORK_ROOT=/tmp/sandbox-jobs \
    SANDBOX_REQUIRE_LANDLOCK=0 \
    SANDBOX_MAX_CONCURRENT_JOBS=4

USER 10001:10001
WORKDIR /tmp/sandbox-jobs
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status == 200 else 1)"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "sandbox_executor.app:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
