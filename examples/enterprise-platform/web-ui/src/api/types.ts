// Wire types mirroring services/backend-bff/src/backend_bff/app.py serialisers.

export type SessionStatus = "idle" | "running" | "waiting_hitl";
export type InjectionMode = "next_iter" | "force_steer" | "after_turn";
export type PendingStatus = "queued" | "consumed" | "cancelled";
export type AttachmentStatus = "uploading" | "processing" | "ready" | "failed";
export type NodeType = "user" | "assistant" | "tool_result" | "compaction" | "guardrail_blocked" | "hitl";

export interface DomainAgentCap {
  name: string;
  description: string;
}

export interface Me {
  user_id: string;
  display_name: string;
  department: string | null;
  roles: string[];
  persona: string;
  persona_title: string;
  capabilities: {
    domain_agents: DomainAgentCap[];
    skills: string[];
    mcp_tools: string[];
    scopes: string[];
  };
  limits: { max_active_turns: number; max_upload_bytes: number };
  dispatch_mode: string;
}

export interface Health {
  status: string;
  version: string;
  dispatch_mode: string;
  storage: string;
}

export interface Session {
  id: string;
  title: string;
  status: SessionStatus;
  is_running: boolean;
  active_leaf_id: string | null;
  active_turn_id: string | null;
  revision: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface Branch {
  branch_id: string;
  fork_node_id: string | null;
  head_node_id: string | null;
  leaf_node_id: string;
  node_count: number;
  is_active: boolean;
}

export interface ToolCallPayload {
  tool_call_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
}

/** Normalised citation (see `normalizeCitations`). */
export interface Citation {
  index: number;
  paragraph_index?: number;
  source_type: string;
  title: string;
  locator: string;
  excerpt?: string;
  score?: number;
}

/**
 * Raw citation as sent on the wire. The in-process BFF demo hook emits
 * `{index,title,locator}`; the Main Agent service emits `{number,source_title,source_locator}`.
 */
export interface RawCitation {
  index?: number;
  number?: number;
  evidence_index?: number;
  paragraph_index?: number;
  source_type?: string;
  title?: string;
  source_title?: string;
  locator?: string;
  source_locator?: string;
  excerpt?: string;
  score?: number;
}

export interface Usage {
  input_tokens?: number;
  output_tokens?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
}

/** Node payloads are free-form; these are the keys the orchestrator writes. */
export interface NodePayload {
  text?: string;
  reasoning?: string;
  tool_calls?: ToolCallPayload[];
  finish_reason?: string;
  turn_id?: string;
  final?: boolean;
  cancelled?: boolean;
  outcome?: string;
  citations?: RawCitation[];
  attachment_ids?: string[];
  /** v0.3.0: lightweight refs to images attached to a user turn (never inline base64). */
  image_refs?: ImageRef[];
  upload_notice?: boolean;
  injected?: boolean;
  injection_mode?: InjectionMode;
  pending_input_id?: string;
  // tool_result
  tool_call_id?: string;
  tool_name?: string;
  content?: string;
  is_error?: boolean;
  metadata?: Record<string, unknown> & { synthetic?: boolean };
  // guardrail_blocked
  reason?: string;
  blocked_by?: string | null;
  blocked_input?: string;
  // hitl (ask_user answer, or Plan Mode approval: `{ approval, decision, feedback }`)
  answer?: string;
  approval?: boolean;
  decision?: HitlDecision;
  feedback?: string;
  // optional model telemetry
  model?: string;
  usage?: Usage;
  [key: string]: unknown;
}

export interface SiblingRef {
  node_id: string;
  branch_id: string | null;
}

export interface PathNode {
  id: string;
  parent_id: string | null;
  branch_id: string | null;
  node_type: NodeType;
  payload: NodePayload;
  created_at: string | null;
  siblings: SiblingRef[];
  sibling_index: number;
}

export interface Tree {
  session: Session;
  branches: Branch[];
  active_path: PathNode[];
  node_count: number;
  completed_turn_ids: string[];
}

export interface TurnAccepted {
  session_id: string;
  turn_id: string;
  status: "accepted";
  dispatch_mode: string;
  stream_url: string;
  parent_node_id?: string;
}

export interface PendingItem {
  id: string;
  session_id: string;
  content: string;
  injection_mode: InjectionMode;
  status: PendingStatus;
  attachment_ids: string[];
  consumed_by_turn_id: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface QueueMutation {
  item: PendingItem;
  dispatched_turn_id?: string | null;
}

export interface Artifact {
  id: string;
  session_id: string;
  branch_id: string;
  node_id: string | null;
  virtual_path: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  storage_backend: string;
  status: AttachmentStatus;
  created_at: string | null;
  expires_at: string | null;
}

export interface ArtifactDetail extends Artifact {
  preview?: string;
}

/** The four ingestion lanes of the v0.3.0 upload pipeline. */
export type UploadLane = "text" | "tabular" | "image" | "document";

/** Lightweight reference to an image artifact (thumbnail via `display_artifact_id`). */
export interface ImageRef {
  artifact_id: string;
  display_artifact_id?: string;
  filename?: string;
  virtual_path?: string;
  media_type?: string;
  orig_width?: number;
  orig_height?: number;
  disp_width?: number;
  disp_height?: number;
}

/** Lane metadata returned by POST /uploads (all optional: older servers omit them). */
export interface UploadLaneMeta {
  lane?: UploadLane;
  summary?: string;
  pages?: number;
  scanned_pages?: number[];
  profile_path?: string;
  index_path?: string;
  display_artifact_id?: string;
  orig_width?: number;
  orig_height?: number;
  disp_width?: number;
  disp_height?: number;
}

export interface UploadResult extends UploadLaneMeta {
  artifact_id: string;
  virtual_path: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  status: "ready" | "processing" | "failed";
  /** Backward compat (`direct` / `docling` on pre-v0.3.0 servers). */
  route: string;
  upload_id?: string;
  artifact?: Artifact;
  output_folder?: string;
}

export interface UploadStatus {
  artifact: Artifact;
  status: AttachmentStatus;
  outputs: Artifact[];
}

export type StreamEventType =
  | "thinking"
  | "domain_thinking"
  | "tool_status"
  | "text_delta"
  | "citation"
  | "hitl_prompt"
  | "done"
  | "error";

export type HitlDecision = "approve" | "reject" | "cancel";

export interface HitlPrompt {
  /** `tool_approval` = Plan Mode gate before running tools; otherwise an `ask_user` question. */
  kind?: "question" | "tool_approval";
  question: string;
  options: string[];
  allow_free_text: boolean;
  tool_call_id?: string;
  /** Calls held back for approval (`kind: "tool_approval"`). */
  tool_calls?: ToolCallPayload[];
}

export interface StreamEvent {
  event_type: StreamEventType;
  session_id: string;
  turn_id: string;
  payload: Record<string, unknown>;
  event_id: string | null;
  request_id: string | null;
  created_at: string | null;
}

// ---------------------------------------------------------------- turn options (client_options -> TurnPlan)

export type TurnMode = "standard" | "fast" | "deep" | "chat_only";
export type ResponseStyle = "default" | "concise" | "executive";

/**
 * Optional per-turn hints accepted by POST /messages and POST /edit. The server
 * still intersects everything with the caller's AAA grants: these can only narrow.
 */
export interface ClientOptions {
  mode?: TurnMode;
  /** `[]` disables `search_tkms` for the turn. */
  tkms_spaces?: string[];
  disabled_agents?: string[];
  /** Plan Mode: HITL approval before running sandbox code. */
  require_exec_approval?: boolean;
  response_style?: ResponseStyle;
}
