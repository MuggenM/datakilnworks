# Metric views (design, 2026-12-31)

Roadmap item 3 of `proposals/feature-roadmap-2027-01.md`. Owner decision (2026-12-31): the first version serves SQL, Ask Data and the
SQL copilot; a dashboard picker (measure + dimension without SQL) comes later. Dashboards already get it through SQL.

## Why

A number such as *revenue* or *active customers* is written by hand in every query, dashboard and LLM answer, and two of them can
compute it differently while both look right. A metric view defines it once: the formula, the source, the ways it can be broken down.
Everyone, people and assistants, then asks for `MEASURE(revenue)` and gets the same number.

## Goals

- Define a metric view in the studio: a source (one table, or a table plus saved joins), measures, dimensions (with time grains), an
  optional fixed filter, descriptions.
- Query it in SQL wherever governance runs: `SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue_metrics GROUP BY ALL`.
- Ask Data and the copilot see the metric views the asker may read and prefer them to their own formulas.

## Non-goals (this version)

- A dashboard widget that picks a measure without SQL.
- Local (admin) notebook kernels: they do not run governance, so they do not understand `MEASURE()`. Sandboxed notebooks do (their SQL
  is governed in the studio).
- Metric views in `information_schema` or the Postgres gateway's catalogue listings; the result cache (a query naming a metric view is not
  cached: it is not a Delta table); a self-refreshing view that reads a metric view (refused).
- Measures built from other measures beyond one ratio of two; window functions; semi-additive measures.

## Anti-goals

- Never a way around a grant, mask or row filter: a query on a metric view is governed exactly like the same query written by hand.
- Never a metric view that tells someone about a table they cannot read (its name, formula, columns or numbers).
- Never a silently wrong number: a join that can multiply rows, an unknown name, a column that is no dimension = an error.

## Defining one

Ask Data > Knowledge > *Metric views* > *New* (and *Edit* / *Delete*), stored in `semantics.db` table `metric_views`:

- **name**: `catalog.schema.name` (three parts, lower case, `[a-z0-9_]`); refused when a table or view of that name exists. A table made
  later under the same name wins at query time, and the metric view's page says so.
- **source**: one table `catalog.schema.table` + zero or more saved joins from the business definitions whose left side is the source
  or an already joined table. Only `many_to_one` and `one_to_one` joins, followed from their left side: a `one_to_many` or `many_to_many` join would
  count source rows twice, so it is refused. Each joined table is reachable under its table name (`customers.region`); source columns under the source's table name or bare.
- **filter** (optional): one boolean expression over source columns (same check as a term's SQL condition), always applied.
- **measures** (1-50): `name`, `description`, and either `expr` = ONE expression containing at least one aggregate (`sum`, `count`,
  `count(DISTINCT ...)`, `avg`, `min`, `max`, ...), no nested aggregate, window, subquery, table or file function, only source / joined
  columns; or `ratio` = `{numerator, denominator}` (names of two other non-ratio measures), computed as `numerator / NULLIF(denominator, 0)`
  over the whole group, never an average of per-row ratios.
- **dimensions** (0-50): `name`, `description`, `expr` (a column or an expression without aggregates); a dimension of type date or
  timestamp may list `grains` from day, week, month, quarter, year, which adds dimensions `<name>_<grain>` = `date_trunc('<grain>', expr)`.
- Names of measures and dimensions: `[a-z_][a-z0-9_]*`, unique across both within the metric view (my call: one namespace, so
  `ORDER BY revenue` is never ambiguous).
- The metric view's own catalog may be any catalog the definer manages (my call); its sources follow the normal read rules.
- **Rights**: saving, editing or deleting needs `can_user_manage_catalog` on the metric view's catalog AND on the catalog of every table
  it reads (the rule for describing tables). Every column is checked against the tables' schemas at save time. Audited
  `SEMANTICS_METRIC_VIEW_SAVE` / `_DELETE` without the expressions.

- **Who sees the definition**: the Knowledge list, the catalog tree and the prompts show a metric view only to someone who can read every
  table it uses (my call: the same rule as for querying it, so the formula never reaches someone who may not read its tables).

## Querying one

The expansion runs at the top of `enforce.govern` (next to time travel and `vector_search`), for every client, and only when the SQL
mentions a metric view name or `MEASURE(`. The user's text stays in history.

- A query block that reads a metric view must read only that one (no join with something else at the same level; put it in a CTE or a
  subquery and join that). Several blocks of one statement may each read one.
- Allowed in that block: dimension names (with or without the metric view's name in front) and `MEASURE(<measure>)` in SELECT, WHERE
  (dimensions only, applied to source rows before grouping), GROUP BY (ALL, or exactly the selected dimensions), HAVING (measures and
  dimensions), ORDER BY (dimensions, measures, output aliases), LIMIT / OFFSET; literals and ordinary functions around them. Refused:
  `*`, a source column that is no dimension, `MEASURE()` outside such a block or of an unknown name, an aggregate written by hand,
  DISTINCT in that block's SELECT.
- Without GROUP BY: the selected dimensions are grouped (a query with only measures gives one row).
- Becomes: `SELECT <dimension expr> AS <name>, <measure expr> AS <alias or name> FROM <source> AS <table> LEFT JOIN ... WHERE (<filter>)
  AND (<where>) GROUP BY ALL HAVING ... ORDER BY ... LIMIT ...`, which governance then rewrites like any read: grants on every source
  table, masks (a measure over a masked column is computed from the masked values, as if written by hand), row filters on every table.
- A caller who cannot read every source table gets "metric view <name> does not exist" (the same answer as an unknown one).
- Errors: `MetricViewError`, returned like a time-travel error (`blocked_by_policy=False`), so the editor shows a plain error. A source
  column dropped or renamed since the metric view was saved fails at query time with an error that names the metric view and the
  missing column (my call: no background re-check).

## Ask Data and the copilot

`semantics.context_for` adds, after the other business definitions, the metric views whose source tables are all in the asker's
visible tables: name, description, measures (name, description, formula), dimensions (name, description), as data under a heading, and
a rule: when a question asks for a defined measure, use `SELECT <dimensions>, MEASURE(<measure>) FROM <metric view> GROUP BY ALL`
instead of writing the formula. Within the existing `SEMANTICS_PROMPT_CHARS` budget, the best word matches first.

## Catalog explorer

Metric views appear under their schema (own icon, `metric-view-icon`); selecting one shows description, source, joins, filter, measures
and dimensions (formulas included: every reader can read the tables), and *Open in SQL editor* with a starter query. Managers get *Edit*
and *Delete*. Dropping a source table or a catalog removes its metric views (`semantics.purge`).

## Approaches

- **Expanded by sqlglot before governance (chosen):** one rewrite, then the existing rules apply unchanged; works in every governed path.
- A DuckDB view or macro per metric view: DuckDB cannot express `MEASURE()` grouping on the caller's dimensions, and views over files are
  refused by governance anyway.
- A separate metrics API (no SQL): Ask Data and dashboards would need a second query path and a second set of rights.

## Left to the builder

- Wording and layout of the form and the details panel; the starter query; how ORDER BY on an alias is resolved.
