import { describe, expect, it } from "vitest";
import { lexMarkdownBlocks, renderMarkdown, renderMarkdownToken } from "@/lib/markdown";

describe("markdown citations (B4)", () => {
  it("renders a single inline citation badge", () => {
    const html = renderMarkdown("Revenue grew 12% [1].");
    expect(html).toContain('class="cite-badge" data-cite="1"');
  });

  it("renders adjacent citations [1][2] as two badges", () => {
    const html = renderMarkdown("Revenue grew 12% [1][2].");
    expect(html).toContain('data-cite="1"');
    expect(html).toContain('data-cite="2"');
    expect(html).not.toContain("[1]");
    expect(html).not.toContain("[2]");
  });

  it("expands comma-separated citations [1, 2] and [1,2]", () => {
    const html1 = renderMarkdown("See [1, 2].");
    expect(html1).toContain('data-cite="1"');
    expect(html1).toContain('data-cite="2"');

    const html2 = renderMarkdown("See [1,2].");
    expect(html2).toContain('data-cite="1"');
    expect(html2).toContain('data-cite="2"');
  });

  it("expands range citations [1-3] and en-dash [1–3]", () => {
    for (const src of ["Sources [1-3].", "Sources [1–3]."]) {
      const html = renderMarkdown(src);
      expect(html).toContain('data-cite="1"');
      expect(html).toContain('data-cite="2"');
      expect(html).toContain('data-cite="3"');
    }
  });

  it("does not convert citations inside inline code `[1]`", () => {
    const html = renderMarkdown("Use `[1]` as an index.");
    expect(html).toContain("<code>[1]</code>");
    expect(html).not.toContain("cite-badge");
  });

  it("does not convert markdown links [1](url) into citations", () => {
    const html = renderMarkdown("See [1](https://example.com) for details.");
    expect(html).toContain('href="https://example.com"');
    expect(html).not.toContain("cite-badge");
  });

  it("does not convert reference definitions [1]: url into citations", () => {
    const html = renderMarkdown("[1]: https://example.com\n\nPlain text.");
    expect(html).not.toContain("cite-badge");
    expect(html).toContain("Plain text.");
  });
});

describe("GFM task lists (B5)", () => {
  it("renders .md-task spans with data-checked and forbids <input>", () => {
    const html = renderMarkdown("- [ ] Draft memo\n- [x] Send to CFO");
    expect(html).toContain('class="md-task" data-checked="false"');
    expect(html).toContain('class="md-task" data-checked="true"');
    expect(html).not.toContain("<input");
  });
});

describe("wide tables (B1)", () => {
  it("wraps tables in .md-table", () => {
    const html = renderMarkdown("| Col A | Col B |\n| --- | --- |\n| 1 | 2 |");
    expect(html).toContain('<div class="md-table"><table>');
    expect(html).toContain("<thead><tr><th>Col A</th><th>Col B</th></tr></thead>");
    expect(html).toContain("<tbody><tr><td>1</td><td>2</td></tr></tbody>");
  });
});

describe("code blocks (R3)", () => {
  it("hides language label when language is omitted or text", () => {
    const emptyLang = renderMarkdown("```\nhello world\n```");
    expect(emptyLang).not.toContain("code-lang");
    expect(emptyLang).not.toContain("language-text");
    expect(emptyLang).toContain('data-wrap-code="1"');
    expect(emptyLang).toContain('data-copy-code="1"');
    expect(emptyLang).toContain('aria-live="polite"');

    const textLang = renderMarkdown("```text\nhello world\n```");
    expect(textLang).not.toContain("code-lang");
  });

  it("renders language label for specified languages", () => {
    const html = renderMarkdown("```python\nprint(1)\n```");
    expect(html).toContain('<span class="code-lang">python</span>');
    expect(html).toContain("language-python");
  });

  it("adds Show all N lines expander only for blocks over 30 lines", () => {
    const shortCode = "```js\n" + Array.from({ length: 10 }, (_, i) => `const x${i} = ${i};`).join("\n") + "\n```";
    expect(renderMarkdown(shortCode)).not.toContain("data-expand-code");

    const longCode = "```js\n" + Array.from({ length: 35 }, (_, i) => `const x${i} = ${i};`).join("\n") + "\n```";
    const html = renderMarkdown(longCode);
    expect(html).toContain('data-expand-code="1"');
    expect(html).toContain("Show all 35 lines");
  });
});

describe("per-block Markdown streaming stability (B2)", () => {
  it("keeps earlier block raw strings identical when streaming appends to the tail block", () => {
    const t1 = lexMarkdownBlocks("First paragraph.\n\n```js\nconst a = 1;\n```\n\nStreaming tail");
    const t2 = lexMarkdownBlocks("First paragraph.\n\n```js\nconst a = 1;\n```\n\nStreaming tail continues...");

    expect(t1.blocks).toHaveLength(3);
    expect(t2.blocks).toHaveLength(3);
    expect(t1.blocks[0].raw).toBe(t2.blocks[0].raw);
    expect(t1.blocks[1].raw).toBe(t2.blocks[1].raw);
    expect(t1.blocks[2].raw).not.toBe(t2.blocks[2].raw);

    // Earlier blocks render identically via renderMarkdownToken
    expect(renderMarkdownToken(t1.blocks[0].token, t1.links)).toBe("<p>First paragraph.</p>\n");
  });

  it("resolves document-level reference links inside individual lexed blocks", () => {
    const { blocks, links } = lexMarkdownBlocks("Read [the guide][g].\n\n[g]: https://example.com/guide");
    expect(blocks).toHaveLength(1);
    const html = renderMarkdownToken(blocks[0].token, links);
    expect(html).toContain('href="https://example.com/guide"');
  });
});
