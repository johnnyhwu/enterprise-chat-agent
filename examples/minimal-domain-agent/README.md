# Minimal Domain Agent Example

A ~75-line standalone starter showing how another team builds a Domain Agent on top of `enterprise-agent-harness` **without touching Harness Core**:

- **Custom Adapter (`InMemoryDepartmentGlossary`)**: Implements `MemoryPort` structurally and plugs into `HarnessPorts(memory=...)`.
- **Custom Plugin (`ReportingToolPlugin`)**: Declares `ToolDefinition` with `untrusted_output=True`, `bound_params={"region": "apac"}`, and `omitted_params=frozenset({"debug_sql"})` so sensitive/fixed arguments are automatically hidden from the LLM schema and enforced at execution time.

## Run Locally

From the repository root:

```bash
uv run uvicorn --app-dir examples/minimal-domain-agent app:asgi_app --port 8090
```

Verify the Google A2A Agent Card:

```bash
curl -s http://127.0.0.1:8090/.well-known/agent.json | python3 -m json.tool
```
