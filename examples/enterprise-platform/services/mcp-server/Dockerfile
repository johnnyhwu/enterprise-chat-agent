FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn[standard] pydantic
COPY src ./src
ENV PYTHONPATH=/app/src
EXPOSE 8085
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8085/health')"]
CMD ["uvicorn", "enterprise_chat_mcp.app:app", "--host", "0.0.0.0", "--port", "8085"]
