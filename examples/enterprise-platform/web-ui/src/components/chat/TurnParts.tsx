import { useEffect, useId, useRef, useState } from "react";
import clsx from "clsx";
import {
  AlertTriangle,
  BookOpen,
  Check,
  ChevronRight,
  CircleSlash,
  Copy,
  CornerDownRight,
  Database,
  ExternalLink,
  FileText,
  Globe,
  Hand,
  Info,
  Loader2,
  MessageSquareText,
  Network,
  Paperclip,
  ShieldAlert,
  ShieldQuestion,
  Square,
  TerminalSquare,
  ThumbsDown,
  ThumbsUp,
  Wrench,
  X,
} from "lucide-react";
import type { Citation, HitlPrompt, ToolCallPayload, Usage } from "@/api/types";
import { duration } from "@/lib/format";
import { useCopy } from "@/lib/hooks";
import { hitlLayout, splitApprovalArgs } from "@/lib/interaction";
import { isModEnter, isPlainEscape, modEnterLabel } from "@/lib/keys";
import type { ToolView } from "@/lib/turns";
import type { DomainEntry, Notice } from "@/store/store";
import { answerHitl, cancelHitl } from "@/store/actions";
import { Tip } from "@/components/ui/Tooltip";

// ------------------------------------------------------------------ human tool labels & icons

const TOOL_ICON: Record<string, typeof Wrench> = {
  search: Globe,
  tkms: Database,
  read: FileText,
  file: FileText,
  ask_user: Hand,
  delegate: Network,
  a2a: Network,
  agent: Network,
  skill: BookOpen,
  exec: TerminalSquare,
};

function toolIcon(name: string) {
  const key = Object.keys(TOOL_ICON).find((k) => name.toLowerCase().includes(k));
  return key ? TOOL_ICON[key] : Wrench;
}

const TOOL_LABELS: Array<[RegExp, string, string, string]> = [
  [/tkms|knowledge/i, "Searching knowledge base", "Searched knowledge base", "Search knowledge base"],
  [/web|search/i, "Searching the web", "Searched the web", "Search the web"],
  [/call_agent|delegate|a2a|agent/i, "Consulting domain agent", "Consulted domain agent", "Consult domain agent"],
  [/read|file|doc/i, "Reading document", "Read document", "Read document"],
  [/exec|python|code|sandbox/i, "Running code", "Ran code", "Run code"],
  [/sql|query|db/i, "Querying data", "Queried data", "Query data"],
  [/chart|plot|visual/i, "Generating chart", "Generated chart", "Generate chart"],
  [/skill/i, "Using skill", "Used skill", "Use skill"],
  [/ask_user/i, "Asking for input", "Asked for input", "Ask for input"],
];

/** Imperative label for a call awaiting approval ("Run code", "Query data"…). */
export function approvalToolLabel(name: string): string {
  for (const [re, , , imp] of TOOL_LABELS) {
    if (re.test(name)) return imp;
  }
  return humanToolLabel(name, false);
}

export function humanToolLabel(name: string, active: boolean): string {
  for (const [re, ing, ed] of TOOL_LABELS) {
    if (re.test(name)) return active ? ing : ed;
  }
  const clean = name.replace(/[_-]+/g, " ").trim();
  if (!clean) return active ? "Running tool" : "Ran tool";
  return clean.charAt(0).toUpperCase() + clean.slice(1);
}

function shortArgSummary(args?: Record<string, unknown>): string | null {
  if (!args) return null;
  const preferred = ["query", "q", "question", "agent_name", "agent", "path", "filename", "title", "url", "command"];
  for (const k of preferred) {
    const v = args[k];
    if (typeof v === "string" && v.trim()) {
      const s = v.trim().replace(/\s+/g, " ");
      return s.length > 64 ? `${s.slice(0, 61)}…` : s;
    }
  }
  for (const v of Object.values(args)) {
    if (typeof v === "string" && v.trim()) {
      const s = v.trim().replace(/\s+/g, " ");
      return s.length > 64 ? `${s.slice(0, 61)}…` : s;
    }
  }
  return null;
}

// ------------------------------------------------------------------ unified calm activity disclosure (R5 + B8)

interface ActivityProps {
  thinking: string;
  tools: ToolView[];
  domain: DomainEntry[];
  notices: Notice[];
  running: boolean;
  /** The turn is parked on a HITL prompt (ask_user / Plan Mode approval). */
  paused?: boolean;
  elapsedMs?: number;
}

export type ActivityStatus = "running" | "paused" | "done";

/** A parked turn is neither running nor finished: it's waiting on the user. */
export function activityStatus(running: boolean, paused = false): ActivityStatus {
  return paused ? "paused" : running ? "running" : "done";
}

export const PAUSED_LABEL = "⏸ Waiting for your input…";

export function ActivityDisclosure({ thinking, tools, domain, notices, running, paused = false, elapsedMs }: ActivityProps) {
  const [open, setOpen] = useState(false);
  const [expandedTool, setExpandedTool] = useState<string | null>(null);
  const [liveSec, setLiveSec] = useState(0);
  const prevRunning = useRef(running);
  const startedAt = useRef<number | null>(running ? Date.now() : null);

  // Track live elapsed seconds while running.
  useEffect(() => {
    if (!running) {
      startedAt.current = null;
      setLiveSec(0);
      return;
    }
    if (startedAt.current === null) startedAt.current = Date.now();
    const t = window.setInterval(() => {
      if (startedAt.current !== null) setLiveSec(Math.floor((Date.now() - startedAt.current) / 1000));
    }, 1000);
    return () => window.clearInterval(t);
  }, [running]);

  // Auto-collapse only when transitioning from running -> finished.
  // A live (done) -> history transition keeps prevRunning === false, preserving open state.
  useEffect(() => {
    // A turn parked on HITL isn't finished: keep whatever the user had open.
    if (prevRunning.current && !running && !paused) setOpen(false);
    prevRunning.current = running;
  }, [running, paused]);

  const hasActivity = Boolean(thinking || tools.length || domain.length || notices.length);
  if (!hasActivity) return null;
  const status = activityStatus(running, paused);

  const agents = [...new Set(domain.map((e) => e.agent))];
  const activeTool = [...tools].reverse().find((t) => t.status === "started");
  const exceptions = tools.filter(
    (t) => t.status === "error" || t.status === "rejected" || t.status === "awaiting_approval",
  );

  // Build concise single-row summary text.
  let runningStep = "Working…";
  if (activeTool) runningStep = humanToolLabel(activeTool.name, true);
  else if (domain.length) runningStep = `Consulting ${agents[agents.length - 1]}`;
  else if (thinking) runningStep = "Thinking…";

  const doneParts: string[] = [];
  if (elapsedMs !== undefined && elapsedMs > 0) doneParts.push(`Worked for ${duration(elapsedMs)}`);
  else doneParts.push("Activity");
  if (tools.length) doneParts.push(`${tools.length} tool${tools.length === 1 ? "" : "s"}`);
  if (agents.length) doneParts.push(agents.join(", "));
  if (!tools.length && !agents.length && thinking) doneParts.push("Reasoning");

  return (
    <div className="mb-3" data-testid="activity-disclosure" data-status={status}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="group inline-flex max-w-full items-center gap-1.5 rounded-md py-0.5 text-sm text-subtle transition-colors hover:text-fg"
      >
        {status === "running" ? (
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent motion-reduce:animate-none" />
        ) : status === "done" ? (
          <Check className="h-3.5 w-3.5 shrink-0 text-subtle" />
        ) : null}
        {status === "paused" ? (
          <span className="flex min-w-0 items-center gap-1.5 truncate">
            <span className="truncate font-medium text-warn">{PAUSED_LABEL}</span>
            {tools.length > 0 && (
              <span className="shrink-0 tabular-nums text-subtle">
                · {tools.length} tool{tools.length === 1 ? "" : "s"}
              </span>
            )}
          </span>
        ) : status === "running" ? (
          <span className="flex min-w-0 items-center gap-1.5 truncate">
            <span className="shimmer-text truncate font-medium">{runningStep}</span>
            {tools.length > 0 && (
              <span className="shrink-0 tabular-nums text-subtle">
                · {tools.length} tool{tools.length === 1 ? "" : "s"}
              </span>
            )}
            {liveSec > 0 && <span className="shrink-0 tabular-nums text-subtle">· {liveSec}s</span>}
          </span>
        ) : (
          <span className="truncate">{doneParts.join(" · ")}</span>
        )}
        <ChevronRight className={clsx("h-3.5 w-3.5 shrink-0 text-subtle transition-transform", open && "rotate-90")} />
      </button>

      {/* Promoted exceptions stay visible outside the fold */}
      {exceptions.length > 0 && (
        <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          {exceptions.map((t) => (
            <span
              key={t.id}
              className={clsx(
                "inline-flex items-center gap-1.5",
                t.status === "awaiting_approval" && "text-warn",
                t.status === "rejected" && "text-danger",
                t.status === "error" && "text-danger",
              )}
            >
              {t.status === "awaiting_approval" ? (
                <ShieldQuestion className="h-3.5 w-3.5 shrink-0" />
              ) : t.status === "rejected" ? (
                <ThumbsDown className="h-3.5 w-3.5 shrink-0" />
              ) : (
                <X className="h-3.5 w-3.5 shrink-0" />
              )}
              <span>
                {t.status === "awaiting_approval"
                  ? `Awaiting approval · ${t.name}`
                  : t.status === "rejected"
                    ? `Rejected · ${t.name}`
                    : `Tool error · ${t.name}`}
              </span>
            </span>
          ))}
        </div>
      )}

      {open && (
        <div className="mt-2 space-y-2.5 border-l-2 border-line pl-3.5 text-sm animate-fadeIn">
          {thinking && (
            <div className="space-y-1">
              <div className="text-xs font-medium text-subtle">Reasoning</div>
              <div className="max-h-56 overflow-y-auto whitespace-pre-wrap text-sm leading-6 text-muted">
                {thinking}
              </div>
            </div>
          )}

          {tools.length > 0 && (
            <div className="space-y-1">
              {tools.map((t) => {
                const Icon = toolIcon(t.name);
                const hasDetails = Boolean((t.args && Object.keys(t.args).length > 0) || t.error);
                const isExpanded = expandedTool === t.id;
                const argPreview = shortArgSummary(t.args);
                return (
                  <div key={t.id} className="min-w-0">
                    <button
                      type="button"
                      disabled={!hasDetails}
                      onClick={() => hasDetails && setExpandedTool(isExpanded ? null : t.id)}
                      aria-expanded={hasDetails ? isExpanded : undefined}
                      className={clsx(
                        "flex w-full min-w-0 items-center gap-2 rounded-lg px-2 py-1 text-left transition-colors",
                        hasDetails ? "cursor-pointer hover:bg-hover" : "cursor-default",
                      )}
                    >
                      {t.status === "started" ? (
                        <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent motion-reduce:animate-none" />
                      ) : t.status === "awaiting_approval" ? (
                        <ShieldQuestion className="h-3.5 w-3.5 shrink-0 text-warn" />
                      ) : t.status === "error" ? (
                        <X className="h-3.5 w-3.5 shrink-0 text-danger" />
                      ) : t.status === "rejected" ? (
                        <ThumbsDown className="h-3.5 w-3.5 shrink-0 text-danger" />
                      ) : t.status === "interrupted" || t.status === "cancelled" ? (
                        <CircleSlash className="h-3.5 w-3.5 shrink-0 text-warn" />
                      ) : (
                        <Icon className="h-3.5 w-3.5 shrink-0 text-subtle" />
                      )}
                      <span className="truncate font-medium text-fg">
                        {humanToolLabel(t.name, t.status === "started")}
                      </span>
                      <span className="shrink-0 font-mono text-xs text-subtle">{t.name}</span>
                      {argPreview && <span className="min-w-0 flex-1 truncate text-xs text-subtle">{argPreview}</span>}
                      <span className="ml-auto flex shrink-0 items-center gap-1.5">
                        {t.status === "completed" && <Check className="h-3 w-3 text-emerald-500" />}
                        {t.durationMs !== undefined && t.status !== "started" && t.status !== "awaiting_approval" && (
                          <span className="text-xs tabular-nums text-subtle">{duration(t.durationMs)}</span>
                        )}
                        {hasDetails && (
                          <ChevronRight
                            className={clsx("h-3.5 w-3.5 text-subtle transition-transform", isExpanded && "rotate-90")}
                          />
                        )}
                      </span>
                    </button>
                    {isExpanded && hasDetails && (
                      <div className="mt-1 rounded-lg border border-line bg-panel p-2.5 text-xs">
                        {t.error && (
                          <div className="mb-2 whitespace-pre-wrap break-words text-danger">
                            {t.error.slice(0, 600)}
                          </div>
                        )}
                        {t.args && Object.keys(t.args).length > 0 && (
                          <pre className="max-h-48 overflow-auto font-mono text-xs leading-5 text-muted">
                            {JSON.stringify(t.args, null, 2)}
                          </pre>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {domain.length > 0 && (
            <div className="space-y-1.5">
              <div
                className="flex items-center gap-1.5 text-xs font-medium text-subtle"
                title={`Streamed directly from ${agents.join(", ")}`}
              >
                <Network className="h-3.5 w-3.5" />
                <span>
                  {agents.join(", ")} · {domain.length} update{domain.length === 1 ? "" : "s"}
                </span>
              </div>
              <div className="max-h-52 space-y-1 overflow-y-auto border-l-2 border-line pl-3">
                {domain.map((e, i) => (
                  <div key={i} className="flex gap-2 text-sm leading-5">
                    <span className="shrink-0 font-mono text-2xs font-medium text-subtle">{e.agent}</span>
                    <span className="min-w-0 whitespace-pre-wrap break-words text-muted">
                      {e.text.replace(/^\[[^\]]+\]\s*/, "")}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {notices.length > 0 && (
            <div className="space-y-1">
              {notices.map((n, i) => (
                <div key={i} className="flex items-center gap-2 text-sm text-muted">
                  {n.kind === "steer" ? (
                    <CornerDownRight className="h-3.5 w-3.5 text-warn" />
                  ) : n.kind === "cancel" ? (
                    <Square className="h-3 w-3 text-danger" />
                  ) : n.kind === "attachment" ? (
                    <Paperclip className="h-3.5 w-3.5 text-accent" />
                  ) : (
                    <MessageSquareText className="h-3.5 w-3.5" />
                  )}
                  <span>{n.text}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ citations (R6)

const SOURCE_LABEL: Record<string, string> = {
  tkms: "Knowledge base",
  domain_agent: "Domain agent",
  user_upload: "Your file",
  web: "Web",
};

const SOURCE_ICON: Record<string, typeof FileText> = {
  tkms: Database,
  domain_agent: Network,
  user_upload: Paperclip,
  web: Globe,
};

function formatLocator(locator: string): string {
  if (!locator) return "";
  if (/^https?:\/\//.test(locator)) {
    try {
      return new URL(locator).hostname.replace(/^www\./, "");
    } catch {
      return locator.replace(/^https?:\/\//, "");
    }
  }
  const parts = locator.split("/");
  return parts[parts.length - 1] || locator;
}

export function Citations({ citations, turnId, flash }: { citations: Citation[]; turnId: string; flash: number | null }) {
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    if (flash !== null) setExpanded(true);
  }, [flash]);

  if (!citations.length) return null;
  const seen = new Set<number>();
  const unique = citations.filter((c) => !seen.has(c.index) && !!seen.add(c.index)).sort((a, b) => a.index - b.index);
  const previewChips = unique.slice(0, 4);
  const overflow = unique.length - previewChips.length;

  return (
    <div className="mt-4">
      {!expanded ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => setExpanded(true)}
            className="inline-flex items-center gap-1 text-xs font-medium text-subtle transition-colors hover:text-fg"
            aria-expanded={false}
          >
            <span>Sources</span>
            <span aria-hidden>·</span>
          </button>
          {previewChips.map((c) => {
            const Icon = SOURCE_ICON[c.source_type] ?? FileText;
            return (
              <button
                key={c.index}
                id={`cite-${turnId}-${c.index}`}
                type="button"
                onClick={() => setExpanded(true)}
                className="inline-flex max-w-[220px] items-center gap-1.5 rounded-md bg-panel/90 px-2 py-0.5 text-xs text-muted transition-colors hover:bg-hover hover:text-fg"
                title={c.title}
              >
                <span className="shrink-0 font-semibold text-subtle">{c.index}</span>
                <Icon className="h-3 w-3 shrink-0 text-subtle" />
                <span className="truncate">{c.title}</span>
              </button>
            );
          })}
          {overflow > 0 && (
            <button
              type="button"
              onClick={() => setExpanded(true)}
              className="inline-flex items-center rounded-md bg-panel/90 px-2 py-0.5 text-xs font-medium text-subtle transition-colors hover:bg-hover hover:text-fg"
            >
              +{overflow}
            </button>
          )}
        </div>
      ) : (
        <div>
          <div className="mb-2 flex items-center justify-between">
            <button
              type="button"
              onClick={() => setExpanded(false)}
              className="inline-flex items-center gap-1 text-xs font-medium text-subtle transition-colors hover:text-fg"
              aria-expanded={true}
            >
              <span>Sources ({unique.length})</span>
              <ChevronRight className="h-3.5 w-3.5 rotate-90" />
            </button>
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            {unique.map((c) => {
              const loc = formatLocator(c.locator);
              const isUrl = /^https?:\/\//.test(c.locator);
              return (
                <div
                  key={c.index}
                  id={`cite-${turnId}-${c.index}`}
                  className={clsx("card p-3 transition-shadow", flash === c.index && "flash-ring")}
                >
                  <div className="mb-1 flex items-center gap-2">
                    <span className="flex h-5 min-w-[20px] shrink-0 items-center justify-center rounded bg-fg/[0.07] px-1 text-2xs font-semibold text-muted">
                      {c.index}
                    </span>
                    <span className="truncate text-sm font-medium text-fg">{c.title}</span>
                  </div>
                  <div className="mb-1 flex items-center gap-1.5 text-xs text-subtle">
                    <span className="chip shrink-0 whitespace-nowrap py-0">
                      {SOURCE_LABEL[c.source_type] ?? c.source_type}
                    </span>
                    {loc &&
                      (isUrl ? (
                        <a
                          href={c.locator}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex min-w-0 items-center gap-1 truncate hover:text-accent hover:underline"
                        >
                          <span className="truncate">{loc}</span>
                          <ExternalLink className="h-3 w-3 shrink-0" />
                        </a>
                      ) : (
                        <span className="truncate">{loc}</span>
                      ))}
                  </div>
                  {c.excerpt && <p className="line-clamp-3 text-sm leading-5 text-muted">{c.excerpt}</p>}
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ guardrail / errors

export function GuardrailBanner({ reason, input }: { reason: string | null | undefined; input?: string }) {
  return (
    <div className="flex gap-3 rounded-xl border border-danger/30 bg-danger/[0.06] p-3.5">
      <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-danger" />
      <div className="min-w-0 text-ui">
        <div className="font-semibold text-fg">Request blocked by policy</div>
        <div className="mt-0.5 text-muted">{reason || "This request violates the workspace usage policy."}</div>
        {input && <div className="mt-2 truncate rounded-md bg-danger/[0.06] px-2 py-1 font-mono text-xs text-subtle">{input}</div>}
      </div>
    </div>
  );
}

export function ErrorBanner({ message }: { message: string }) {
  return (
    <div className="flex gap-3 rounded-xl border border-warn/30 bg-warn/[0.07] p-3.5">
      <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-warn" />
      <div className="text-ui">
        <div className="font-semibold text-fg">Couldn't complete this response</div>
        <div className="mt-0.5 text-muted">{message}</div>
      </div>
    </div>
  );
}

export function CancelledBanner() {
  return (
    <div className="inline-flex items-center gap-2 rounded-lg border border-line bg-panel px-3 py-1.5 text-sm text-muted">
      <Square className="h-3 w-3" /> Response stopped.
    </div>
  );
}

// ------------------------------------------------------------------ HITL question / approval card

function ApprovalCall({ call, defaultOpen }: { call: ToolCallPayload; defaultOpen: boolean }) {
  const { primary, rest, summary } = splitApprovalArgs(call.arguments);
  const Icon = toolIcon(call.tool_name);
  const restKeys = Object.keys(rest);
  return (
    <details open={defaultOpen} className="group/call rounded-lg border border-line bg-bg/60 text-xs" data-testid="approval-call">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-2.5 py-1.5">
        <ChevronRight className="h-3.5 w-3.5 shrink-0 text-subtle transition-transform group-open/call:rotate-90" />
        <Icon className="h-3.5 w-3.5 shrink-0 text-muted" />
        <span className="shrink-0 text-sm font-medium text-fg">{approvalToolLabel(call.tool_name)}</span>
        <span className="shrink-0 rounded bg-fg/[0.06] px-1.5 font-mono text-2xs text-muted">{call.tool_name}</span>
        {summary && <span className="min-w-0 truncate font-mono text-xs text-subtle">{summary}</span>}
      </summary>
      <div className="space-y-2 border-t border-line px-2.5 py-2">
        {primary && (
          <div>
            <div className="mb-1 text-2xs font-medium uppercase tracking-wide text-subtle">{primary.key}</div>
            <pre className="max-h-64 overflow-auto whitespace-pre rounded-md bg-fg/[0.04] px-2.5 py-2 font-mono text-xs leading-5 text-fg">
              {primary.value}
            </pre>
          </div>
        )}
        {(restKeys.length > 0 || !primary) && (
          <pre className="max-h-48 overflow-auto font-mono text-2xs text-muted">{JSON.stringify(rest, null, 2)}</pre>
        )}
      </div>
    </details>
  );
}

const COMPOSER_SELECTOR = 'textarea[aria-label="Message"]';

export function HitlCard({ sid, turnId, prompt }: { sid: string; turnId: string; prompt: HitlPrompt }) {
  const layout = hitlLayout(prompt);
  const approval = layout.variant === "approval";
  // feedback mode: free-text answer (question) or rejection feedback (tool approval)
  const [mode, setMode] = useState<"choose" | "feedback">(layout.initialMode);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const qid = useId();
  const helpId = useId();
  const cardRef = useRef<HTMLDivElement>(null);
  const primaryRef = useRef<HTMLButtonElement>(null);
  const feedbackBtnRef = useRef<HTMLButtonElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const focusInside = useRef(false);
  const prevMode = useRef(mode);
  const kbd = modEnterLabel();

  const run = async (fn: () => Promise<unknown>) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    try {
      await fn();
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };
  const answer = (value: string) => run(() => answerHitl(sid, turnId, value, "approve"));
  const approve = () => run(() => answerHitl(sid, turnId, "approve", "approve"));
  const sendFeedback = () => {
    if (approval) return run(() => answerHitl(sid, turnId, text, "reject"));
    if (!text.trim()) return;
    return answer(text);
  };
  const cancel = () => run(() => cancelHitl(sid, turnId));

  // Focus management: move keyboard users onto the card when it appears (unless they're
  // mid-sentence in the composer), and don't strand focus on <body> when it closes.
  useEffect(() => {
    const ae = document.activeElement;
    const composerIdle = ae instanceof HTMLTextAreaElement && ae.matches(COMPOSER_SELECTOR) && !ae.value.trim();
    if (!ae || ae === document.body || composerIdle) {
      (layout.initialMode === "feedback" ? taRef.current : primaryRef.current)?.focus({ preventScroll: true });
    }
    return () => {
      if (!focusInside.current) return;
      requestAnimationFrame(() => {
        if (!document.activeElement || document.activeElement === document.body) {
          document.querySelector<HTMLTextAreaElement>(COMPOSER_SELECTOR)?.focus({ preventScroll: true });
        }
      });
    };
  }, []);

  useEffect(() => {
    if (prevMode.current === mode) return;
    prevMode.current = mode;
    if (mode === "feedback") taRef.current?.focus({ preventScroll: true });
    else (feedbackBtnRef.current ?? primaryRef.current)?.focus({ preventScroll: true });
  }, [mode]);

  const calls = prompt.tool_calls ?? [];
  const canGoBack = layout.initialMode === "choose";

  return (
    <div
      ref={cardRef}
      role="group"
      aria-labelledby={qid}
      aria-describedby={approval ? helpId : undefined}
      data-testid="hitl-card"
      data-variant={layout.variant}
      onFocus={() => (focusInside.current = true)}
      onBlur={(e) => {
        if (!cardRef.current?.contains(e.relatedTarget as Node | null)) focusInside.current = false;
      }}
      onKeyDown={(e) => {
        // ⌘↵ anywhere on an approval card (outside the textarea) approves.
        if (approval && mode === "choose" && isModEnter(e)) {
          e.preventDefault();
          void approve();
        }
      }}
      className={clsx(
        "mt-3 overflow-hidden rounded-xl border animate-fadeIn",
        approval ? "border-warn/30 bg-warn/[0.07]" : "border-accent/30 bg-accent/[0.04]",
      )}
    >
      <div className="flex items-start gap-2.5 px-4 pt-3.5">
        {approval ? (
          <ShieldQuestion className="mt-0.5 h-4 w-4 shrink-0 text-warn" />
        ) : (
          <Hand className="mt-0.5 h-4 w-4 shrink-0 text-accent" />
        )}
        <div className="min-w-0 flex-1">
          <div className={clsx("text-xs font-medium", approval ? "text-warn" : "text-accent")}>
            {approval ? "Approval needed" : "Input needed"}
          </div>
          <div id={qid} className="mt-0.5 text-ui font-medium leading-6 text-fg">
            {prompt.question}
          </div>
          {approval && calls.length > 0 && (
            <div className="mt-2 space-y-1.5">
              {calls.length > 1 && (
                <div className="text-xs text-subtle">{calls.length} actions are waiting for your approval</div>
              )}
              {calls.map((c, idx) => (
                <ApprovalCall key={c.tool_call_id} call={c} defaultOpen={idx === 0} />
              ))}
            </div>
          )}
        </div>
      </div>
      {mode === "feedback" ? (
        <div className="px-4 pb-3.5 pt-3 pl-[42px]">
          {!approval && (
            <label htmlFor={`${qid}-answer`} className="mb-1 block text-xs font-medium text-muted">
              Your answer
            </label>
          )}
          <textarea
            id={`${qid}-answer`}
            ref={taRef}
            value={text}
            readOnly={busy}
            aria-label={approval ? "Rejection feedback" : undefined}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (isModEnter(e)) {
                e.preventDefault();
                e.stopPropagation();
                if (approval || text.trim()) void sendFeedback();
              } else if (isPlainEscape(e)) {
                e.preventDefault();
                e.stopPropagation();
                if (canGoBack) setMode("choose");
              }
            }}
            rows={3}
            placeholder={approval ? "Optional: tell the agent why, or what to do instead…" : "Type your answer…"}
            className="w-full resize-none rounded-lg border border-line bg-bg px-3 py-2 text-base text-fg outline-none sm:text-ui placeholder:text-subtle focus:border-accent/60"
          />
          <div className="mt-2 flex flex-wrap items-center justify-end gap-2">
            {!canGoBack && (
              <button type="button" disabled={busy} className="btn btn-ghost mr-auto" onClick={cancel} title="End this turn">
                {layout.stopLabel}
              </button>
            )}
            {canGoBack && (
              <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => setMode("choose")}>
                Back
              </button>
            )}
            {approval ? (
              <button type="button" disabled={busy} className="btn btn-danger" onClick={() => void sendFeedback()}>
                <ThumbsDown className="h-3.5 w-3.5" /> {layout.submitLabel}
                <span className="kbd ml-1 opacity-80">{kbd}</span>
              </button>
            ) : (
              <button type="button" disabled={busy || !text.trim()} className="btn btn-primary" onClick={() => void sendFeedback()}>
                {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                {layout.submitLabel}
                <span className="kbd ml-1 opacity-80">{kbd}</span>
              </button>
            )}
          </div>
        </div>
      ) : (
        <div className="px-4 pb-3.5 pt-3 pl-[42px]">
          <div className="flex flex-wrap items-center gap-2">
            {approval ? (
              <>
                <button ref={primaryRef} type="button" disabled={busy} className="btn btn-primary" onClick={() => void approve()}>
                  <ThumbsUp className="h-3.5 w-3.5" /> {layout.primaryLabel}
                  <span className="kbd ml-1 opacity-80">{kbd}</span>
                </button>
                <button ref={feedbackBtnRef} type="button" disabled={busy} className="btn btn-outline" onClick={() => setMode("feedback")}>
                  <ThumbsDown className="h-3.5 w-3.5" /> {layout.feedbackLabel}
                </button>
              </>
            ) : (
              <>
                {layout.options.map((o, i) => (
                  <button
                    key={o}
                    ref={i === 0 ? primaryRef : undefined}
                    type="button"
                    disabled={busy}
                    data-testid="hitl-option"
                    className={layout.variant === "single" ? "btn btn-primary" : "btn btn-outline"}
                    onClick={() => void answer(o)}
                  >
                    {o}
                  </button>
                ))}
                {layout.feedbackLabel && (
                  <button ref={feedbackBtnRef} type="button" disabled={busy} className="btn btn-ghost" onClick={() => setMode("feedback")}>
                    <MessageSquareText className="h-3.5 w-3.5" /> {layout.feedbackLabel}
                  </button>
                )}
              </>
            )}
            <button
              type="button"
              disabled={busy}
              className="btn btn-ghost ml-auto text-muted"
              onClick={() => void cancel()}
              title={approval ? "Stop this turn — the agent won't continue" : "End this turn without answering"}
            >
              {approval && <Square className="h-3 w-3" />} {layout.stopLabel}
            </button>
          </div>
          {approval && (
            <div id={helpId} className="mt-2 text-xs text-subtle">
              Reject lets the agent try another approach · Cancel turn stops it
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ footer (R8 + R9 + B9)

export function TurnFooter({
  text,
  model,
  usage,
  elapsedMs,
  visible = true,
  isLatest = false,
}: {
  text: string;
  model?: string;
  usage?: Usage;
  elapsedMs?: number;
  visible?: boolean;
  isLatest?: boolean;
}) {
  const [copied, copy] = useCopy();
  const tin = usage?.input_tokens ?? usage?.prompt_tokens;
  const tout = usage?.output_tokens ?? usage?.completion_tokens;
  const metaParts = [model ?? import.meta.env.VITE_MODEL_LABEL ?? "Main Agent"];
  if (tin !== undefined || tout !== undefined) {
    metaParts.push(`${tin?.toLocaleString() ?? "–"} in / ${tout?.toLocaleString() ?? "–"} out`);
  }
  if (elapsedMs !== undefined && elapsedMs > 0) metaParts.push(duration(elapsedMs));
  const metaLabel = metaParts.join(" · ");

  return (
    <div
      aria-hidden={!visible}
      className={clsx(
        "mt-2 flex h-7 items-center gap-0.5 text-xs text-subtle transition-opacity",
        !visible
          ? "pointer-events-none invisible"
          : isLatest
            ? "opacity-100"
            : "opacity-0 group-hover/turn:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100",
      )}
    >
      {text && (
        <button type="button" onClick={() => copy(text)} className="icon-btn h-7 w-7" title={copied ? "Copied" : "Copy response"} aria-label={copied ? "Copied" : "Copy response"}>
          {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
          <span className="sr-only" role="status">{copied ? "Copied to clipboard" : ""}</span>
        </button>
      )}
      <Tip side="top" label={metaLabel}>
        <button
          type="button"
          className="icon-btn h-7 w-7 text-subtle hover:text-fg"
          title={metaLabel}
          aria-label={metaLabel}
        >
          <Info className="h-3.5 w-3.5" />
        </button>
      </Tip>
    </div>
  );
}
