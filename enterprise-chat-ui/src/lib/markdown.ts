import { Marked, type Token, type Tokens, type TokensList, type TokenizerExtension, type RendererExtension } from "marked";
import DOMPurify from "dompurify";
import hljs from "highlight.js/lib/common";

const escapeHtml = (s: string): string =>
  s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);

const CITE_RE = /\[(\d{1,3}(?:\s*[,–-]\s*\d{1,3})*)\](?![(:])/;
const CITE_HEAD_RE = /^\[(\d{1,3}(?:\s*[,–-]\s*\d{1,3})*)\](?![(:])/;

/** Expand `"1, 3-5"` or `"1–3"` into `[1, 3, 4, 5]`. */
function expandCitationSpec(spec: string): number[] {
  const out: number[] = [];
  for (const rawPart of spec.split(",")) {
    const part = rawPart.trim();
    const range = /^(\d{1,3})\s*[–-]\s*(\d{1,3})$/.exec(part);
    if (range) {
      const start = Number(range[1]);
      const end = Number(range[2]);
      if (start <= end && end - start <= 20) {
        for (let n = start; n <= end; n++) out.push(n);
      } else {
        out.push(start, end);
      }
    } else if (/^\d{1,3}$/.test(part)) {
      out.push(Number(part));
    }
  }
  return out;
}

/** Inline `[1]`, `[1][2]`, `[1, 2]`, `[1-3]` citation markers (not links `[1](url)` or defs `[1]: url`). */
const citation: TokenizerExtension & RendererExtension = {
  name: "citation",
  level: "inline",
  start(src: string) {
    const i = src.search(CITE_RE);
    return i < 0 ? undefined : i;
  },
  tokenizer(src: string) {
    const m = CITE_HEAD_RE.exec(src);
    if (!m) return undefined;
    const nums = expandCitationSpec(m[1]);
    if (!nums.length) return undefined;
    return { type: "citation", raw: m[0], nums };
  },
  renderer(token) {
    const nums = (token as unknown as { nums: number[] }).nums ?? [];
    return nums
      .map((n) => {
        const s = escapeHtml(String(n));
        return `<button type="button" class="cite-badge" data-cite="${s}" aria-label="Source ${s}">${s}</button>`;
      })
      .join("");
  },
};

let skipHighlight = false;

const md = new Marked({ gfm: true, breaks: false });
md.use({
  extensions: [citation],
  renderer: {
    code(token: Tokens.Code) {
      const lang = (token.lang ?? "").trim().split(/\s+/)[0]?.toLowerCase() ?? "";
      const hasLang = !skipHighlight && !!lang && !!hljs.getLanguage(lang);
      let html: string;
      try {
        html = hasLang
          ? hljs.highlight(token.text, { language: lang, ignoreIllegals: true }).value
          : escapeHtml(token.text);
      } catch {
        html = escapeHtml(token.text);
      }
      const displayLang = lang && lang !== "text" ? escapeHtml(lang) : "";
      const lines = token.text ? token.text.split("\n").length : 0;
      const expandBtn =
        lines > 20
          ? `<button type="button" class="code-expand" data-expand-code="1" data-lines="${lines}">Show all ${lines} lines</button>`
          : "";
      return (
        `<div class="code-block" data-lines="${lines}">` +
        `<div class="code-head">` +
        (displayLang ? `<span class="code-lang">${displayLang}</span>` : "") +
        `<div class="code-actions">` +
        `<button type="button" class="code-btn code-wrap" data-wrap-code="1" aria-pressed="false">Wrap</button>` +
        `<button type="button" class="code-btn code-copy" data-copy-code="1" aria-live="polite">Copy</button>` +
        `</div></div>` +
        `<div class="code-body"><pre><code class="hljs${displayLang ? ` language-${displayLang}` : ""}">${html}</code></pre></div>` +
        expandBtn +
        `</div>`
      );
    },
    checkbox({ checked }: Tokens.Checkbox) {
      return `<span class="md-task" data-checked="${checked ? "true" : "false"}" aria-hidden="true"></span>`;
    },
    link({ href, title, tokens }: Tokens.Link) {
      const text = this.parser.parseInline(tokens);
      const safe = escapeHtml(href ?? "");
      const t = title ? ` title="${escapeHtml(title)}"` : "";
      return `<a href="${safe}"${t} target="_blank" rel="noopener noreferrer">${text}</a>`;
    },
    table(token: Tokens.Table) {
      const head = token.header
        .map((c) => `<th${c.align ? ` style="text-align:${c.align}"` : ""}>${this.parser.parseInline(c.tokens)}</th>`)
        .join("");
      const body = token.rows
        .map(
          (r) =>
            `<tr>${r
              .map((c) => `<td${c.align ? ` style="text-align:${c.align}"` : ""}>${this.parser.parseInline(c.tokens)}</td>`)
              .join("")}</tr>`,
        )
        .join("");
      return `<div class="md-table"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
    },
  },
});

if (DOMPurify.isSupported) {
  DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName === "A") {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
    }
  });
}

const PURIFY_CFG = {
  USE_PROFILES: { html: true },
  ADD_ATTR: [
    "target",
    "data-cite",
    "data-copy-code",
    "data-wrap-code",
    "data-expand-code",
    "data-lines",
    "data-checked",
    "aria-label",
    "aria-pressed",
    "aria-live",
    "aria-hidden",
  ],
  FORBID_TAGS: ["style", "form", "input", "textarea", "select", "iframe", "object", "embed"],
};

function sanitizeHtml(raw: string): string {
  if (typeof window === "undefined" && !DOMPurify.isSupported) return raw;
  return DOMPurify.sanitize(raw, PURIFY_CFG);
}

export function renderMarkdown(text: string): string {
  const raw = md.parse(text, { async: false }) as string;
  return sanitizeHtml(raw);
}

export interface LexedBlock {
  raw: string;
  token: Token;
}

/** Lex markdown into top-level renderable block tokens (plus document link definitions). */
export function lexMarkdownBlocks(text: string): { blocks: LexedBlock[]; links: TokensList["links"] } {
  const list = md.lexer(text);
  const blocks: LexedBlock[] = [];
  for (const token of list) {
    if (token.type === "space" || token.type === "def") continue;
    blocks.push({ raw: token.raw, token });
  }
  return { blocks, links: list.links };
}

export interface RenderTokenOptions {
  /** Render code blocks as escaped plain text (skip hljs) while a fence is still streaming open. */
  plainCode?: boolean;
}

/** Render and sanitize a single lexed top-level token. */
export function renderMarkdownToken(
  token: Token,
  links: TokensList["links"] = {},
  opts?: RenderTokenOptions,
): string {
  const list = [token] as TokensList;
  list.links = links;
  const prev = skipHighlight;
  skipHighlight = !!opts?.plainCode;
  let raw: string;
  try {
    raw = md.parser(list);
  } finally {
    skipHighlight = prev;
  }
  return sanitizeHtml(raw);
}

export type Segment =
  | { kind: "md"; text: string }
  | { kind: "chart"; body: string; complete: boolean }
  | { kind: "grid"; body: string; complete: boolean };

/** Split out ```ag-chart / ```ag-grid fences so they can render as React components. */
export function splitRich(text: string): Segment[] {
  const out: Segment[] = [];
  const re = /(^|\n)```(ag-chart|ag-grid)[^\n]*\n([\s\S]*?)(\n```[^\n]*(?=\n|$)|$)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    const start = m.index + m[1].length;
    if (start > last) out.push({ kind: "md", text: text.slice(last, start) });
    const complete = m[4] !== "";
    out.push({ kind: m[2] === "ag-chart" ? "chart" : "grid", body: m[3], complete });
    last = re.lastIndex;
    if (m[0].length === 0) re.lastIndex++;
  }
  if (last < text.length) out.push({ kind: "md", text: text.slice(last) });
  return out;
}

/** Wrap raw text in a backtick fence strictly longer than any backtick run inside `body`. */
export function fencedCodeBlock(lang: string, body: string): string {
  let maxRun = 0;
  for (const m of body.matchAll(/`+/g)) {
    if (m[0].length > maxRun) maxRun = m[0].length;
  }
  const fence = "`".repeat(Math.max(3, maxRun + 1));
  return `${fence}${lang}\n${body}\n${fence}`;
}

/** Plain text for clipboard (strip citation markers' surrounding nothing; keep markdown). */
export const plainForCopy = (text: string): string => text.trim();
