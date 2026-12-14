import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent, type RefObject } from "react";
import clsx from "clsx";
import { BarChart3, Download, Maximize2, Table2 } from "lucide-react";
import { saveBlob } from "@/api/client";
import {
  clampTooltipLeft,
  describePoint,
  formatWithUnit,
  niceTicks,
  textWidth,
  truncateToWidth,
  visibleAxisUnit,
  xAxisLayout,
  type ChartSpec,
} from "@/lib/chart";
import { csvFilename } from "@/lib/grid";
import { useElementWidth } from "@/lib/hooks";
import { setState } from "@/store/store";
import { DataTable, exportCsv } from "./DataGrid";

const color = (i: number) => `var(--series-${(i % 8) + 1})`;

const SVG_CSS_VARS = [
  "--series-1",
  "--series-2",
  "--series-3",
  "--series-4",
  "--series-5",
  "--series-6",
  "--series-7",
  "--series-8",
  "--chart-grid",
  "--chart-axis",
  "--c-subtle",
  "--c-muted",
  "--c-elev",
] as const;

const toRgb = (triplets: string): string => {
  const parts = triplets.trim().split(/\s+/);
  return parts.length >= 3 ? `rgb(${parts[0]}, ${parts[1]}, ${parts[2]})` : triplets.trim();
};

/** Clone a rendered chart `<svg>`, inline computed CSS variables & text styles, and save as `.svg`. */
export function exportChartSvg(svgEl: SVGSVGElement | null, title?: string): void {
  if (!svgEl) return;
  const clone = svgEl.cloneNode(true) as SVGSVGElement;
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  clone.setAttribute("style", "font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;");

  const computed = getComputedStyle(document.documentElement);
  const vars = new Map<string, string>();
  for (const name of SVG_CSS_VARS) {
    const val = computed.getPropertyValue(name).trim();
    if (val) vars.set(name, val);
  }

  const subtleColor = vars.get("--c-subtle") ? toRgb(vars.get("--c-subtle")!) : "#6e6e78";
  const mutedColor = vars.get("--c-muted") ? toRgb(vars.get("--c-muted")!) : "#52525b";
  clone.querySelectorAll("text").forEach((t) => {
    const cls = t.getAttribute("class") ?? "";
    if (cls.includes("fill-subtle")) t.setAttribute("fill", subtleColor);
    else if (cls.includes("fill-muted")) t.setAttribute("fill", mutedColor);
    if (cls.includes("text-2xs")) t.setAttribute("font-size", "11");
    if (cls.includes("font-medium")) t.setAttribute("font-weight", "500");
  });

  let markup = new XMLSerializer().serializeToString(clone);
  for (const [name, val] of vars) {
    markup = markup.split(`rgb(var(${name}))`).join(toRgb(val));
    markup = markup.split(`var(${name})`).join(val);
  }

  const filename = csvFilename(title, "chart").replace(/\.csv$/, ".svg");
  saveBlob(new Blob([markup], { type: "image/svg+xml;charset=utf-8" }), filename);
}

interface Props {
  spec: ChartSpec;
  height?: number;
  expanded?: boolean;
}

/** Multi-series SVG bar/line/area chart: gridlines, hover crosshair + tooltip, legend, table view. */
export function ChartCard({ spec, height = 260, expanded = false }: Props) {
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const [view, setView] = useState<"chart" | "table">("chart");
  const svgRef = useRef<SVGSVGElement>(null);
  const multi = spec.series.length > 1;

  const toggle = (key: string) =>
    setHidden((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else if (spec.series.length - next.size > 1) next.add(key);
      return next;
    });

  const catHeader = spec.xLabel ?? "Category";
  const tableRows = useMemo(
    () =>
      spec.categories.map((c, i) => ({
        [catHeader]: c,
        ...Object.fromEntries(
          spec.series.map((s) => {
            const v = s.values[i];
            const unit = s.unit ?? spec.unit;
            return [s.name, v === null ? null : unit ? formatWithUnit(v, unit) : v];
          }),
        ),
      })),
    [spec, catHeader],
  );
  const tableCols = useMemo(() => Object.keys(tableRows[0] ?? {}), [tableRows]);

  return (
    <figure className={clsx("not-prose", !expanded && "card my-4")}>
      <figcaption className={clsx("flex items-start justify-between gap-3", expanded ? "pb-3" : "px-4 pb-1 pt-3")}>
        <div className="min-w-0">
          {!expanded && <div className="truncate text-ui font-semibold text-fg">{spec.title}</div>}
          {spec.subtitle && <div className="truncate text-xs text-subtle">{spec.subtitle}</div>}
        </div>
        <div className="flex shrink-0 items-center gap-0.5">
          {view === "chart" ? (
            <button
              type="button"
              className="icon-btn h-7 w-7"
              title="Export as SVG"
              aria-label="Export as SVG"
              onClick={() => exportChartSvg(svgRef.current, spec.title)}
            >
              <Download className="h-3.5 w-3.5" />
            </button>
          ) : (
            <button
              type="button"
              className="icon-btn h-7 w-7"
              title="Export as CSV"
              aria-label="Export as CSV"
              onClick={() => exportCsv(spec.title, tableCols.map((c) => ({ field: c, header: c })), tableRows)}
            >
              <Download className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            className="icon-btn h-7 w-7"
            title={view === "chart" ? "Show data table" : "Show chart"}
            aria-label={view === "chart" ? "Show data table" : "Show chart"}
            onClick={() => setView(view === "chart" ? "table" : "chart")}
          >
            {view === "chart" ? <Table2 className="h-3.5 w-3.5" /> : <BarChart3 className="h-3.5 w-3.5" />}
          </button>
          {!expanded && (
            <button
              type="button"
              className="icon-btn h-7 w-7"
              title="Open in canvas"
              aria-label="Open in canvas"
              onClick={() => setState({ canvas: { kind: "chart", title: spec.title, spec } })}
            >
              <Maximize2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </figcaption>
      {view === "table" ? (
        <div className={clsx(!expanded && "px-4 pb-4 pt-2")}>
          <DataTable columns={tableCols} rows={tableRows} maxHeight={height + 40} />
        </div>
      ) : (
        <>
          {multi && (
            <div className={clsx("flex flex-wrap gap-x-3 gap-y-1", expanded ? "pb-2" : "px-4 pb-1")}>
              {spec.series.map((s, i) => (
                <button
                  key={s.key}
                  type="button"
                  onClick={() => toggle(s.key)}
                  className={clsx(
                    "inline-flex items-center gap-1.5 rounded-md px-1 py-0.5 text-xs text-muted hover:bg-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50",
                    hidden.has(s.key) && "opacity-40",
                  )}
                  aria-pressed={!hidden.has(s.key)}
                  title={!hidden.has(s.key) && spec.series.length - hidden.size <= 1 ? "At least one series must stay visible" : undefined}
                >
                  <span
                    className={clsx(
                      "inline-block",
                      s.type === "line" ? "h-[2px] w-3 rounded" : s.type === "area" ? "h-2.5 w-3 rounded-[3px] opacity-80" : "h-2.5 w-2.5 rounded-[3px]",
                    )}
                    style={{ background: color(i) }}
                  />
                  {s.name}
                </button>
              ))}
            </div>
          )}
          <Plot spec={spec} hidden={hidden} height={height} padded={!expanded} svgRef={svgRef} />
        </>
      )}
    </figure>
  );
}

const FONT = 11;

function Plot({
  spec,
  hidden,
  height,
  padded,
  svgRef,
}: {
  spec: ChartSpec;
  hidden: Set<string>;
  height: number;
  padded: boolean;
  svgRef: RefObject<SVGSVGElement>;
}) {
  const [ref, width] = useElementWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  const [tipW, setTipW] = useState(160);
  const pointerType = useRef<string>("mouse");

  const visible = spec.series.map((s, i) => ({ s, i })).filter(({ s }) => !hidden.has(s.key));
  const bars = visible.filter(({ s }) => s.type === "bar");
  const lines = visible.filter(({ s }) => s.type === "line" || s.type === "area");
  const stacked = bars.length > 1 && bars.every(({ s }) => s.stacked);
  const values = visible.flatMap(({ s }) => s.values.filter((v): v is number => v !== null));
  if (stacked) {
    spec.categories.forEach((_, ci) => {
      values.push(bars.reduce((acc, { s }) => acc + Math.max(0, s.values[ci] ?? 0), 0));
      values.push(bars.reduce((acc, { s }) => acc + Math.min(0, s.values[ci] ?? 0), 0));
    });
  }
  const ticks = niceTicks(Math.min(0, ...values), Math.max(0, ...values));
  const yMin = ticks[0];
  const yMax = ticks[ticks.length - 1];
  // Compute axis unit from currently visible series (so hiding a `%` series restores `$`).
  const axisUnit = visibleAxisUnit(visible.map(({ s }) => s));
  const tickLabel = (t: number) => formatWithUnit(t, axisUnit, true);

  const labelW = Math.max(28, ...ticks.map((t) => textWidth(tickLabel(t), FONT))) + 12;
  const W = Math.max(0, width);
  const H = height;
  const showLabels = W >= 200;
  const yTitleW = spec.yLabel && showLabels ? 18 : 0;
  const left = (showLabels ? labelW : 8) + yTitleW;
  const iw0 = Math.max(0, W - left - 12);
  const axis = xAxisLayout(spec.categories, iw0, FONT);
  const xTitleH = spec.xLabel && showLabels ? 18 : 0;
  const M = { l: left, r: 12, t: 10, b: (showLabels ? axis.bottom : 12) + xTitleH };
  const iw = iw0;
  const ih = Math.max(20, H - M.t - M.b);
  const n = Math.max(1, spec.categories.length);
  const band = iw / n;
  const y = (v: number) => M.t + ih * (1 - (v - yMin) / (yMax - yMin || 1));
  const cx = (i: number) => M.l + band * i + band / 2;
  const groupW = stacked ? Math.min(band * 0.6, 56) : Math.min(band * 0.72, 28 * Math.max(1, bars.length) + 2 * (bars.length - 1));
  const bw = stacked ? groupW : bars.length ? (groupW - 2 * (bars.length - 1)) / bars.length : 0;
  const dots = band >= 8;

  const barPath = (x: number, v: number, w: number) => {
    const y0 = y(0);
    const y1 = y(v);
    const top = Math.min(y0, y1);
    const h = Math.abs(y1 - y0);
    const r = Math.min(4, w / 2, h);
    if (h < 0.5) return "";
    return v >= 0
      ? `M${x},${y0} V${top + r} Q${x},${top} ${x + r},${top} H${x + w - r} Q${x + w},${top} ${x + w},${top + r} V${y0} Z`
      : `M${x},${y0} V${top + h - r} Q${x},${top + h} ${x + r},${top + h} H${x + w - r} Q${x + w},${top + h} ${x + w},${top + h - r} V${y0} Z`;
  };

  const stackTop = (x: number, top: number, w: number, h: number, up: boolean) => {
    const r = Math.min(4, w / 2, h);
    return up
      ? `M${x},${top + h} V${top + r} Q${x},${top} ${x + r},${top} H${x + w - r} Q${x + w},${top} ${x + w},${top + r} V${top + h} Z`
      : `M${x},${top} V${top + h - r} Q${x},${top + h} ${x + r},${top + h} H${x + w - r} Q${x + w},${top + h} ${x + w},${top + h - r} V${top} Z`;
  };

  // Measure the tooltip so it can be clamped inside the card.
  useLayoutEffect(() => {
    if (hover !== null && tipRef.current) setTipW(tipRef.current.offsetWidth);
  }, [hover, hidden]);

  // Dismiss on outside tap / page scroll (touch has no mouseleave).
  const open = hover !== null;
  useEffect(() => {
    if (!open) return;
    const onDown = (e: Event) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setHover(null);
    };
    const onScroll = (e: Event) => {
      if (pointerType.current !== "mouse" || !(ref.current && ref.current.contains(e.target as Node))) setHover(null);
    };
    document.addEventListener("pointerdown", onDown);
    window.addEventListener("scroll", onScroll, { capture: true, passive: true });
    return () => {
      document.removeEventListener("pointerdown", onDown);
      window.removeEventListener("scroll", onScroll, { capture: true });
    };
  }, [open, ref]);

  const padX = padded ? 8 : 0;
  const tipLeft = hover !== null ? clampTooltipLeft(padX + cx(hover), tipW, W + 2 * padX, band / 2 + 6) : 0;

  const indexAt = (clientX: number, rect: DOMRect) => {
    const x = clientX - rect.left - padX - M.l;
    if (x < 0 || x > iw) return null;
    return Math.min(n - 1, Math.max(0, Math.floor(x / band)));
  };
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    pointerType.current = e.pointerType;
    if (e.pointerType !== "mouse") return;
    setHover(indexAt(e.clientX, e.currentTarget.getBoundingClientRect()));
  };
  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    pointerType.current = e.pointerType;
    if (e.pointerType === "mouse") return;
    const i = indexAt(e.clientX, e.currentTarget.getBoundingClientRect());
    setHover((h) => (i === null || h === i ? null : i)); // tap toggles
  };
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!spec.categories.length) return;
    const last = spec.categories.length - 1;
    let next: number | null | undefined;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") next = hover === null ? 0 : Math.min(last, hover + 1);
    else if (e.key === "ArrowLeft" || e.key === "ArrowUp") next = hover === null ? last : Math.max(0, hover - 1);
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = last;
    else if (e.key === "Escape" && hover !== null) {
      next = null;
      e.stopPropagation(); // don't also close an enclosing canvas / drawer
    }
    if (next === undefined) return;
    e.preventDefault();
    setHover(next);
  };

  const live = hover !== null ? describePoint(spec, hover, hidden) : "";

  return (
    <div
      ref={ref}
      className={clsx(
        "relative rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-accent/50",
        padded && "px-2 pb-3",
      )}
      tabIndex={0}
      role="group"
      aria-roledescription="chart"
      aria-label={`${spec.title}. Use left and right arrow keys to read values.`}
      onMouseLeave={() => pointerType.current === "mouse" && setHover(null)}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setHover(null);
      }}
      onPointerMove={onPointerMove}
      onPointerDown={onPointerDown}
      onKeyDown={onKeyDown}
    >
      <span className="sr-only" aria-live="polite">
        {live}
      </span>
      {width > 0 && (
        <svg ref={svgRef} width={W} height={H} aria-hidden="true" className="block select-none overflow-visible">
          {showLabels &&
            ticks.map((t) => (
              <g key={t}>
                <line x1={M.l} x2={W - M.r} y1={y(t)} y2={y(t)} stroke={t === 0 ? "var(--chart-axis)" : "var(--chart-grid)"} strokeWidth={1} />
                <text x={M.l - 8} y={y(t)} dy="0.32em" textAnchor="end" className="fill-subtle text-2xs tabular-nums">
                  {tickLabel(t)}
                </text>
              </g>
            ))}
          {showLabels && spec.yLabel && (
            <text
              x={0}
              y={0}
              transform={`translate(${10}, ${M.t + ih / 2}) rotate(-90)`}
              textAnchor="middle"
              dy="0.32em"
              className="fill-muted text-2xs font-medium"
            >
              {truncateToWidth(spec.yLabel, ih, FONT)}
            </text>
          )}
          {showLabels && spec.xLabel && (
            <text x={M.l + iw / 2} y={H - 4} textAnchor="middle" className="fill-muted text-2xs font-medium">
              {truncateToWidth(spec.xLabel, iw, FONT)}
            </text>
          )}
          {hover !== null && (
            <rect x={M.l + band * hover} y={M.t} width={band} height={ih} className="fill-fg/[0.05]" rx={4} />
          )}
          {hover !== null && lines.length > 0 && (
            <line
              x1={cx(hover)}
              x2={cx(hover)}
              y1={M.t}
              y2={M.t + ih}
              stroke="var(--chart-axis)"
              strokeDasharray="3 3"
              strokeWidth={1}
            />
          )}
          {spec.categories.map((c, ci) => (
            <g key={ci}>
              {stacked &&
                (() => {
                  let pos = 0;
                  let neg = 0;
                  const segs = bars
                    .map(({ s, i }) => ({ s, i, v: s.values[ci] }))
                    .filter((x): x is { s: (typeof bars)[number]["s"]; i: number; v: number } => x.v !== null && x.v !== 0);
                  const topPos = [...segs].reverse().find((x) => x.v > 0);
                  const topNeg = [...segs].reverse().find((x) => x.v < 0);
                  const x = cx(ci) - bw / 2;
                  return segs.map(({ s, i, v }) => {
                    const base = v > 0 ? pos : neg;
                    const end = base + v;
                    if (v > 0) pos = end;
                    else neg = end;
                    const isTop = v > 0 ? topPos?.s === s : topNeg?.s === s;
                    const y0 = y(base);
                    const y1 = y(end);
                    const top = Math.min(y0, y1);
                    // 2px surface gap between stacked segments
                    const h = Math.max(0, Math.abs(y1 - y0) - (isTop ? 0 : 2));
                    const yy = v > 0 ? (isTop ? top : top + 2) : top;
                    if (h < 0.5) return null;
                    const d = isTop ? stackTop(x, yy, bw, h, v > 0) : `M${x},${yy} h${bw} v${h} h${-bw} Z`;
                    return <path key={s.key} d={d} style={{ fill: color(i) }} opacity={hover === null || hover === ci ? 1 : 0.55} />;
                  });
                })()}
              {!stacked && bars.map(({ s, i }, bi) => {
                const v = s.values[ci];
                if (v === null) return null;
                const x = cx(ci) - groupW / 2 + bi * (bw + 2);
                return <path key={s.key} d={barPath(x, v, bw)} style={{ fill: color(i) }} opacity={hover === null || hover === ci ? 1 : 0.55} />;
              })}
              {showLabels && ci % axis.every === 0 && (
                <text
                  x={cx(ci)}
                  y={M.t + ih + 16}
                  textAnchor={axis.rotate ? "end" : "middle"}
                  transform={axis.rotate ? `rotate(-35 ${cx(ci)} ${M.t + ih + 12})` : undefined}
                  className="fill-subtle text-2xs"
                >
                  <title>{c}</title>
                  {truncateToWidth(c, axis.maxW, FONT)}
                </text>
              )}
            </g>
          ))}
          {lines.map(({ s, i }) => {
            const pts = s.values.map((v, ci) => (v === null ? null : ([cx(ci), y(v)] as const)));
            const d = pts.reduce((acc, p, k) => (p ? `${acc}${acc && pts[k - 1] ? "L" : "M"}${p[0]},${p[1]}` : acc), "");
            let areaD = "";
            if (s.type === "area") {
              const baseY = y(Math.max(yMin, Math.min(0, yMax)));
              let seg: (readonly [number, number])[] = [];
              const flush = () => {
                if (seg.length >= 2) {
                  areaD += `M${seg[0][0]},${baseY} ${seg.map((p) => `L${p[0]},${p[1]}`).join(" ")} L${seg[seg.length - 1][0]},${baseY} Z `;
                }
                seg = [];
              };
              for (const p of pts) {
                if (p) seg.push(p);
                else flush();
              }
              flush();
            }
            return (
              <g key={s.key}>
                {areaD && <path d={areaD} opacity={0.14} style={{ fill: color(i) }} />}
                <path d={d} fill="none" style={{ stroke: color(i) }} strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
                {pts.map((p, k) =>
                  p && (dots || hover === k) ? (
                    <circle
                      key={k}
                      cx={p[0]}
                      cy={p[1]}
                      r={hover === k ? 5 : 3.5}
                      style={{ fill: color(i), stroke: "rgb(var(--c-elev))" }}
                      strokeWidth={2}
                    />
                  ) : null,
                )}
              </g>
            );
          })}
        </svg>
      )}
      {hover !== null && (
        <div
          ref={tipRef}
          aria-hidden="true"
          className="pointer-events-none absolute top-2 z-10 min-w-[140px] max-w-[min(280px,100%)] rounded-lg border border-line bg-elev px-3 py-2 text-xs shadow-modal"
          style={{ left: tipLeft }}
        >
          <div className="mb-1 break-words font-semibold text-fg">{spec.categories[hover]}</div>
          {visible.map(({ s, i }) => (
            <div key={s.key} className="flex items-center justify-between gap-4 text-muted">
              <span className="flex min-w-0 items-center gap-1.5">
                <span className="h-2 w-2 shrink-0 rounded-sm" style={{ background: color(i) }} />
                <span className="truncate">{s.name}</span>
              </span>
              <span className="shrink-0 font-medium tabular-nums text-fg">
                {s.values[hover] === null ? "—" : formatWithUnit(s.values[hover]!, s.unit)}
              </span>
            </div>
          ))}
          {stacked && (
            <div className="mt-1 flex justify-between gap-4 border-t border-line pt-1 text-muted">
              <span>Total</span>
              <span className="font-semibold tabular-nums text-fg">
                {formatWithUnit(
                  bars.reduce((acc, { s }) => acc + (s.values[hover] ?? 0), 0),
                  axisUnit,
                )}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
