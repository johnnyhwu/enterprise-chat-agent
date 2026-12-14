---
name: ag-grid
version: 1.1.0
scope: official
description: Render sortable, filterable data tables in the chat UI with the AG Grid JSON contract (```ag-grid fenced block).
aaa_resource_id: ag-grid
owner: platform-ux
---

# AG Grid — chat table rendering contract

The web UI renders any fenced code block tagged `ag-grid` with
[AG Grid](https://www.ag-grid.com/) (`createGrid(container, gridOptions)`). Use it for
tabular results the user will want to sort, filter or export (more than ~5 rows or
~4 columns). Small results can stay as a Markdown table.

## Workflow

1. Get the rows from a tool result (domain agent CSV, uploaded file, `exec` output).
2. When cleaning or aggregation is needed, use `exec` with pandas and print
   `json.dumps(grid, ensure_ascii=False)`; save a copy to `outputs/<name>.grid.json`.
3. Answer with one sentence of context, then exactly one fenced block:

   ````
   ```ag-grid
   { "columnDefs": [...], "rowData": [...] }
   ```
   ````

   Strict JSON only: no functions (`valueFormatter`, `cellRenderer` callbacks), comments
   or `NaN`. Maximum 5,000 rows; summarise or paginate larger results.

## Grid options schema (subset supported by the UI)

| Key | Type | Required | Notes |
|---|---|---|---|
| `columnDefs` | `ColDef[]` | yes | Order = display order. |
| `rowData` | `object[]` | yes | Keys match `field`s; numbers as JSON numbers. |
| `defaultColDef` | `ColDef` | no | e.g. `{ "sortable": true, "filter": true, "resizable": true }` |
| `pagination` | bool | no | Recommended above 100 rows. |
| `paginationPageSize` | int | no | 20, 50 or 100. |
| `domLayout` | `"autoHeight"` \| `"normal"` | no | `autoHeight` for ≤ 15 rows. |

### ColDef

| Key | Type | Notes |
|---|---|---|
| `field` | string | Required; key in `rowData`. |
| `headerName` | string | Human label (user's language). |
| `type` | `"numericColumn"` \| `"rightAligned"` | Right-align numbers. |
| `filter` | `"agTextColumnFilter"` \| `"agNumberColumnFilter"` \| `"agDateColumnFilter"` | |
| `sort` | `"asc"` \| `"desc"` | Initial sort (one column). |
| `pinned` | `"left"` \| `"right"` | Pin identifier columns. |
| `width` / `minWidth` / `flex` | number | Layout hints. |
| `valueFormatterPreset` | `"thousands"` \| `"percent1"` \| `"currencyTWD"` \| `"date"` | UI-side formatters (functions are not allowed). |

## Example — headcount and attrition by department

```json
{
  "columnDefs": [
    { "field": "department", "headerName": "Department", "pinned": "left" },
    { "field": "headcount", "headerName": "Headcount", "type": "numericColumn",
      "filter": "agNumberColumnFilter", "valueFormatterPreset": "thousands" },
    { "field": "attrition_pct", "headerName": "Attrition %", "type": "numericColumn",
      "valueFormatterPreset": "percent1", "sort": "desc" }
  ],
  "rowData": [
    { "department": "Engineering", "headcount": 412, "attrition_pct": 6.1 },
    { "department": "Sales", "headcount": 198, "attrition_pct": 9.4 }
  ],
  "defaultColDef": { "sortable": true, "filter": true, "resizable": true },
  "domLayout": "autoHeight"
}
```

## Rules

- Never include personal identifiers (names, employee ids, e-mails) unless the user's
  data source already scoped them to the user; prefer aggregates.
- Column `field` names: lowercase snake_case; `headerName` in the user's language.
- Mention the data source and period in the sentence before the block.
