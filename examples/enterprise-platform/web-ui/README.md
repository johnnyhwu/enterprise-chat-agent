# EnterpriseChat UI — Enterprise AI Workspace

Production web client for the Enterprise Agent Platform Backend BFF.
React 18 + TypeScript (strict) + Vite + Tailwind CSS v3, served by Nginx.

## Build & run (Docker only, no host Node required)

```bash
docker build -t enterprise-chat-ui:check enterprise-chat-ui          # tsc --noEmit + vite build + nginx image
docker run -d --network enterprise-chat-agent_default -p 8080:80 enterprise-chat-ui:check
```

Nginx serves the SPA on port 80 and reverse-proxies `/api/` and `/health` to
`http://backend-bff:8000` (resolved at request time via Docker DNS, so the UI
container starts before the BFF). The SSE route (`/api/v1/sessions/{id}/stream`)
runs with buffering off, cache off, HTTP/1.1, `Connection ''`, chunked transfer
off and a 3600 s read timeout. `GET /healthz` is the container's own liveness probe.

Build args:

| Arg | Default | Purpose |
|---|---|---|
| `VITE_ENABLE_DEV_IDENTITIES` | `true` | Shows *Switch dev identity* (Alice / Bob / Carol). Set to `false` for SSO deployments. |
| `VITE_MODEL_LABEL` | `Enterprise Main Agent` | Model badge text when turns don't report a model. |

Local dev (if Node is available): `npm install && npm run dev` (proxies to `VITE_BFF_URL`, default `http://localhost:8000`).

## Architecture

```
src/
  api/        types.ts (wire types mirroring backend_bff/app.py) · client.ts (typed REST client)
  store/      store.ts (zustand state, per-session runtime) · actions.ts (REST, SSE, polling, uploads)
  lib/        markdown (marked + DOMPurify + highlight.js + [n] citations) · chart · turns · format · hooks
  components/ TopBar · Sidebar · ArtifactsDrawer · CanvasModal · chat/* (messages, rich cards, composer)
```

- **History vs. live.** `GET /nodes` (the persisted session tree) is the source of truth.
  SSE events build *live* turns only for turn ids not yet in `completed_turn_ids`.
- **Per-session resume.** One `EventSource` at a time (the active session). Every session
  keeps its own `Last-Event-ID`, so switching back replays only the missed events. Background
  sessions are tracked by polling `/sessions` (pulse = running, amber = waiting for input,
  green = unread result).
- **Identity** comes only from the bearer token (`?token=` on the SSE route, which can't send headers).
  The client never sends a `user_id`.
- **Rich blocks.** ` ```ag-chart ` → SVG bar/line/stacked chart (hover tooltip, legend toggles,
  table view, canvas). ` ```ag-grid ` → searchable, sortable, CSV-exportable grid.
  All other markdown is sanitised with DOMPurify.

Keyboard: `Enter` send · `Shift+Enter` newline · `⌘/Ctrl+Shift+O` new conversation · `⌘/Ctrl+\` toggle sidebar.

## Browser E2E (Docker only)

`e2e/e2e.mjs` drives the real stack (chart, canvas, artifacts, citations, guardrail, edit → branch,
theme, upload, mobile); `e2e/mock.mjs` intercepts the API to exercise the A2A delegation card, HITL
approve → resume, tool durations, model/token footer, queue dock, running state and Last-Event-ID resume.

```bash
docker run -d --name enterprise-chat-ui --network enterprise-chat-agent_default enterprise-chat-ui:check
docker run --rm --network enterprise-chat-agent_default -v "$PWD/enterprise-chat-ui/e2e:/work" -w /work \
  mcr.microsoft.com/playwright:v1.49.1-noble \
  sh -c "mkdir -p shots && npm i -s playwright@1.49.1 && node mock.mjs && node e2e.mjs"
```
