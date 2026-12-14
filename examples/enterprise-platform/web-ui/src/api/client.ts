// Thin typed client for the Backend BFF REST API (`/api/v1`).
// Identity is carried only by the bearer token; nothing here ever sends a user_id.

import type {
  ArtifactDetail,
  Artifact,
  ClientOptions,
  Health,
  HitlDecision,
  InjectionMode,
  Me,
  PendingItem,
  QueueMutation,
  Session,
  Tree,
  TurnAccepted,
  UploadResult,
  UploadStatus,
} from "./types";

export const API = "/api/v1";
const TOKEN_KEY = "enterprise-chat.token";

export const DEV_IDENTITIES = [
  { token: "token-alice", name: "Alice Chen", department: "Platform Engineering", title: "Full Access" },
  { token: "token-bob", name: "Bob Lin", department: "Finance", title: "Finance Only" },
  { token: "token-carol", name: "Carol Wu", department: "New Hire Program", title: "Restricted" },
] as const;

export const devIdentitiesEnabled = import.meta.env.VITE_ENABLE_DEV_IDENTITIES !== "false";

let token: string = readToken();

const SAFE_IMAGE_MIME = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/bmp",
]);

function readToken(): string {
  const fallback = devIdentitiesEnabled ? DEV_IDENTITIES[0].token : "";
  try {
    return localStorage.getItem(TOKEN_KEY) || fallback;
  } catch {
    return fallback;
  }
}

export function getToken(): string {
  return token;
}

const tokenListeners = new Set<() => void>();

/** Notified whenever the identity changes (e.g. to drop per-user caches). Returns an unsubscribe. */
export function onTokenChange(fn: () => void): () => void {
  tokenListeners.add(fn);
  return () => tokenListeners.delete(fn);
}

export function setToken(next: string): void {
  const changed = next !== token;
  token = next;
  if (changed) tokenListeners.forEach((fn) => fn());
  try {
    localStorage.setItem(TOKEN_KEY, next);
  } catch {
    /* private mode */
  }
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  form?: FormData;
  signal?: AbortSignal;
}

async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  let body: BodyInit | undefined;
  if (opts.form) body = opts.form;
  else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.body);
  }
  let res: Response;
  try {
    res = await fetch(`${API}${path}`, { method: opts.method ?? "GET", headers, body, signal: opts.signal });
  } catch (err) {
    if ((err as Error).name === "AbortError") throw err;
    throw new ApiError("Network error — the workspace service is unreachable", 0);
  }
  const isJson = res.headers.get("content-type")?.includes("json");
  const data = isJson ? await res.json().catch(() => null) : null;
  if (!res.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    throw new ApiError(typeof detail === "string" ? detail : `Request failed (HTTP ${res.status})`, res.status);
  }
  return data as T;
}

const enc = encodeURIComponent;

export const api = {
  health: async (): Promise<Health | null> => {
    try {
      const res = await fetch("/health");
      return res.ok ? ((await res.json()) as Health) : null;
    } catch {
      return null;
    }
  },
  me: () => request<Me>("/me"),

  listSessions: (limit = 100) => request<{ sessions: Session[] }>(`/sessions?limit=${limit}`),
  createSession: (title?: string) => request<Session>("/sessions", { method: "POST", body: { title } }),
  getSession: (sid: string) => request<Session>(`/sessions/${enc(sid)}`),
  nodes: (sid: string) => request<Tree>(`/sessions/${enc(sid)}/nodes`),

  sendMessage: (sid: string, content: string, attachment_ids: string[] = [], client_options?: ClientOptions) =>
    request<TurnAccepted>(`/sessions/${enc(sid)}/messages`, {
      method: "POST",
      body: { content, attachment_ids, ...(client_options ? { client_options } : {}) },
    }),
  edit: (sid: string, node_id: string, content: string, attachment_ids: string[] = [], client_options?: ClientOptions) =>
    request<TurnAccepted>(`/sessions/${enc(sid)}/edit`, {
      method: "POST",
      body: { node_id, content, attachment_ids, ...(client_options ? { client_options } : {}) },
    }),
  switchBranch: (sid: string, branchId: string) =>
    request<Tree>(`/sessions/${enc(sid)}/branches/${enc(branchId)}/switch`, { method: "POST" }),
  cancel: (sid: string) =>
    request<{ session_id: string; turn_id: string | null; signalled: boolean }>(`/sessions/${enc(sid)}/cancel`, {
      method: "POST",
    }),
  /** Resume a HITL-suspended turn. `decision` is omitted when not given (server default: approve). */
  submitHitl: (sid: string, requestId: string, answer: string, decision?: HitlDecision) =>
    request<{ status: string }>(`/sessions/${enc(sid)}/hitl/${enc(requestId)}`, {
      method: "POST",
      body: { answer, ...(decision ? { decision } : {}) },
    }),

  queue: (sid: string) => request<{ items: PendingItem[] }>(`/sessions/${enc(sid)}/queue`),
  enqueue: (sid: string, content: string, injection_mode: InjectionMode, attachment_ids: string[] = []) =>
    request<QueueMutation>(`/sessions/${enc(sid)}/queue`, {
      method: "POST",
      body: { content, injection_mode, attachment_ids },
    }),
  patchQueue: (sid: string, qid: string, body: { content?: string; injection_mode?: InjectionMode; force_steer?: boolean }) =>
    request<QueueMutation>(`/sessions/${enc(sid)}/queue/${enc(qid)}`, { method: "PATCH", body }),
  steer: (sid: string, qid: string) =>
    request<QueueMutation>(`/sessions/${enc(sid)}/queue/${enc(qid)}/steer`, { method: "POST" }),
  deleteQueue: (sid: string, qid: string) =>
    request<QueueMutation>(`/sessions/${enc(sid)}/queue/${enc(qid)}`, { method: "DELETE" }),

  upload: (sid: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<UploadResult>(`/sessions/${enc(sid)}/uploads`, { method: "POST", form });
  },
  uploadStatus: (sid: string, aid: string) => request<UploadStatus>(`/sessions/${enc(sid)}/uploads/${enc(aid)}`),

  artifacts: (sid: string, scope: "active" | "all") =>
    request<{ artifacts: Artifact[]; branch_ids: string[] }>(`/sessions/${enc(sid)}/artifacts?scope=${scope}`),
  artifact: (sid: string, aid: string) => request<ArtifactDetail>(`/sessions/${enc(sid)}/artifacts/${enc(aid)}`),
  downloadArtifact: async (sid: string, aid: string, filename: string): Promise<void> => {
    const res = await fetch(`${API}/sessions/${enc(sid)}/artifacts/${enc(aid)}?download=true`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new ApiError(`Download failed (HTTP ${res.status})`, res.status);
    saveBlob(await res.blob(), filename);
  },
};

/**
 * Fetch an artifact's bytes with the bearer token and return an object URL for `<img src>`
 * (browsers cannot attach `Authorization` to plain image requests). The caller owns the
 * URL: revoke it with `URL.revokeObjectURL` when it is no longer needed.
 */
export async function fetchArtifactBlobUrl(artifactId: string, inline = true): Promise<string> {
  const qs = inline ? "?inline=1" : "";
  let res: Response;
  try {
    res = await fetch(`${API}/artifacts/${enc(artifactId)}/download${qs}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
  } catch {
    throw new ApiError("Network error — the workspace service is unreachable", 0);
  }
  if (!res.ok) throw new ApiError(`Image download failed (HTTP ${res.status})`, res.status);
  const blob = await res.blob();
  const mime = (blob.type || "").split(";")[0].trim().toLowerCase();
  if (!SAFE_IMAGE_MIME.has(mime)) {
    throw new ApiError(`Unsupported image content type: ${mime || "unknown"}`, 415);
  }
  return URL.createObjectURL(blob);
}

/** EventSource cannot send headers: the BFF accepts `?token=` on the stream endpoint only. */
export function streamUrl(sid: string, lastEventId: string | null): string {
  const params = new URLSearchParams({ token });
  if (lastEventId) params.set("last_event_id", lastEventId);
  return `${API}/sessions/${enc(sid)}/stream?${params.toString()}`;
}

export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
