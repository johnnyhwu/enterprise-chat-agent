FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
COPY packages/enterprise-agent-harness ./packages/enterprise-agent-harness
COPY services/domain-agent/pyproject.toml ./
COPY services/domain-agent/src ./src
RUN uv pip install --system --no-cache ./packages/enterprise-agent-harness .
EXPOSE 8084
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8084/.well-known/agent.json')"]
CMD ["uvicorn", "enterprise_chat_domain_agent.app:app", "--host", "0.0.0.0", "--port", "8084"]
