# Column lineage in the lineage view — design

Roadmap item 6 (`proposals/feature-roadmap-2026-12.md`). Approved in conversation 2026-12-26 ("yes, run with it").

## Intent

For one column, show where its data comes from and which columns are built from it, inside the existing lineage view. My reading of
the why (not corrected by the user): impact analysis ("if I change or drop this column, what breaks?") and tracing sensitive columns
("where does this column end up?").

## What the user sees

The lineage view keeps its layout (table cards in layer columns, a details panel on the right). When a table is selected, the panel
lists its columns. Clicking a column shows:

- **Comes from**: the source columns it is derived from, followed through every step (`catalog.schema.table.column`), plus
  "file ingestion pipeline <name>" or "stream <name>" when the column was loaded from files or a topic;
- **Used by**: the columns built from it, through every step.

Each entry is clickable and selects that table (and column) in the view. A table whose writing statement could not be traced column
by column (a `SELECT *` through a function, SQL that does not parse) says "columns not traced" instead of guessing.

## What is recorded

- **SQL that writes a table** (SQL editor; job SQL tasks and other statements the lineage scanner already finds): for each output
  column, the source columns it derives from, computed with sqlglot column lineage (the approach of `dbt_governance._leaf_sources`).
  Stored next to the table links, in a new `lineage_column_edges` table (source table + column, target table + column, the table
  link it belongs to).
- **dbt models**: the same, from the compiled model SQL dbt governance already reads after each run.
- **File ingestion pipelines and streams**: every column of the target links to its pipeline / stream (no source column).
- **Past statements**: filled in once from the statement each existing table link stores (`lineage_edges.query_text`).
- Recorded links are replaced when the same table link is recorded again (the newest statement wins, like the table link's text).

## Rules

- **Visibility**: a column link is shown when its reader may see the table link it belongs to under `lineage.visible_graph`'s rules
  (both tables readable). Column names are visible to anyone who may read a table, even when values are masked, so a link between
  two readable tables reveals nothing new. Query texts keep their existing rules; column lineage never shows a text.
- **Upkeep**: dropping a table (or its catalog) removes its column links, both directions; a scan that removes a table link removes
  its column links.
- **Never invent**: no traced columns = "columns not traced"; never "every column comes from every source column" (that fallback is
  right for tag carry-over, where it errs on the safe side, but wrong to show as lineage).

## Approaches considered

1. **Side panel (chosen)**: columns and their links in the existing details panel; cheap, fits the view as it is.
2. Lines on the canvas between expanded table cards: closer to other products, but the view draws no lines at all today, so a much
   larger change. Not now.

## Non-goals

- Lines drawn between columns on the canvas.
- Column lineage for notebooks (DataFrame code) and for Delta Sharing / portal copies.
- A separate impact-analysis report; "Used by" is the impact list.

## Left to the builder

The exact table schema and indexes, how the panel loads a table's columns and links (one request per selected table is fine), how
deep "every step" goes before it stops (a cycle guard and a sensible cap), and the wording of empty states.
