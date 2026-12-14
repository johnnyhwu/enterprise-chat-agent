---
name: ag-chart
version: 1.2.0
scope: official
description: Render bar, line, area, pie/donut and scatter charts in the chat UI with the AG Charts JSON contract (```ag-chart fenced block).
aaa_resource_id: ag-chart
owner: platform-ux
---

# AG Charts — chat chart rendering contract

The web UI renders any fenced code block tagged `ag-chart` with
[AG Charts](https://www.ag-grid.com/charts/) (`AgCharts.create({...options, container})`).
Use this skill whenever the user asks for a chart, graph, plot, trend or visual comparison.

## Workflow

1. **Get the data first.** Use data from a domain agent (`call_agent`), an uploaded file
   (`/uploads/...`) or a tool result. Never invent numbers; if no data exists, ask for it.
2. **Shape it with `exec`** (offline Python sandbox; `pandas` is available) when the data
   needs aggregation, pivoting or cleaning. Print the final options object with
   `print(json.dumps(options, ensure_ascii=False))` and save a copy to
   `outputs/<name>.chart.json` so the user can download it.
3. **Answer** with one short sentence of insight, then exactly one fenced block:

   ````
   ```ag-chart
   { ...AgChartOptions JSON... }
   ```
   ````

   The block must be **strict JSON** (double quotes, no comments, no trailing commas, no
   functions/formatters, no `NaN`/`Infinity`). Maximum 2,000 data rows; aggregate otherwise.

## Options schema (subset supported by the UI)

| Key | Type | Required | Notes |
|---|---|---|---|
| `title` | `{ "text": string }` | yes | Short and specific: metric + period. |
| `subtitle` | `{ "text": string }` | no | Units, data source, filters. |
| `data` | `object[]` | yes | Flat rows; keys referenced by series. Numbers must be JSON numbers. |
| `series` | `Series[]` | yes | 1–8 series. |
| `axes` | `Axis[]` | cartesian only | Omit for `pie` / `donut`. |
| `legend` | `{ "enabled": bool, "position": "bottom"\|"right"\|"top"\|"left" }` | no | Enable when > 1 series. |
| `footnote` | `{ "text": string }` | no | Source attribution, e.g. "Source: finance_agent". |

### Series

| `type` | Required keys | Optional keys |
|---|---|---|
| `bar` | `xKey`, `yKey` | `yName`, `stacked` (bool), `direction` (`"vertical"`\|`"horizontal"`), `normalizedTo` (100) |
| `line` | `xKey`, `yKey` | `yName`, `marker` (`{ "enabled": bool }`) |
| `area` | `xKey`, `yKey` | `yName`, `stacked` |
| `scatter` | `xKey`, `yKey` | `xName`, `yName`, `sizeKey` |
| `pie` / `donut` | `angleKey` | `calloutLabelKey`, `sectorLabelKey`, `legendItemKey`, `innerRadiusRatio` (donut, 0–1) |

### Axes (cartesian)

```json
[
  { "type": "category", "position": "bottom", "title": { "text": "Quarter" } },
  { "type": "number", "position": "left", "title": { "text": "Revenue (M TWD)" } }
]
```

Use `"type": "time"` for real timestamps (ISO-8601 strings in `data`) and `"log"` only
when values span several orders of magnitude.

## Choosing the chart

- Comparison across categories → `bar` (stacked when parts sum to a meaningful total).
- Trend over time → `line` (≤ 6 series) or `area` (cumulative composition).
- Share of a whole (≤ 7 slices) → `donut`; otherwise use a sorted `bar`.
- Correlation between two measures → `scatter`.

## Example — quarterly revenue by region (stacked bar)

```python
import json, os

rows = [
    {"quarter": "Q1", "North": 120, "Central": 95, "South": 88, "Overseas": 60},
    {"quarter": "Q2", "North": 132, "Central": 101, "South": 92, "Overseas": 71},
]
options = {
    "title": {"text": "Revenue by region, 2026"},
    "subtitle": {"text": "M TWD"},
    "data": rows,
    "series": [
        {"type": "bar", "xKey": "quarter", "yKey": r, "yName": r, "stacked": True}
        for r in ("North", "Central", "South", "Overseas")
    ],
    "axes": [
        {"type": "category", "position": "bottom"},
        {"type": "number", "position": "left", "title": {"text": "M TWD"}},
    ],
    "legend": {"enabled": True, "position": "bottom"},
    "footnote": {"text": "Source: finance_agent"},
}
os.makedirs("outputs", exist_ok=True)
with open("outputs/revenue_by_region.chart.json", "w") as f:
    json.dump(options, f, ensure_ascii=False)
print(json.dumps(options, ensure_ascii=False))
```

## Rules

- One chart per block; at most three blocks per answer.
- Do not embed personal data (names, employee ids) in chart data; aggregate instead.
- Keep labels in the user's language; keep JSON keys in English.
- If the sandbox fails, explain the error briefly instead of emitting a broken block.
