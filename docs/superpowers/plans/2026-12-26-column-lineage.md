# Column lineage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For one column, show in the lineage view's details panel where its data comes from and which columns are built from it.

**Architecture:** `web/lineage.py` gains column links: sqlglot column lineage per recorded statement, stored in `lineage_column_edges`
tied to the table link (`lineage_edges.id`) they belong to, with a traced flag on the table link. A new read route answers a table's
columns with their transitive sources and users, filtered by the readers' table rights. The lineage view's details panel lists them.

**Tech Stack:** Python, sqlglot (`sqlglot.lineage.lineage`, called with `schema=` by keyword), SQLite (`lineage.db`), Alpine.js.

**Spec:** `docs/superpowers/specs/2026-12-26-column-lineage-design.md`

## Global Constraints

- Shown where: the existing details panel of the lineage view (no lines on the canvas).
- "Comes from" and "Used by" follow every step, with a cycle guard; cap: depth 10, 200 entries per list (`MAX_COLUMN_STEPS`, `MAX_COLUMN_ENTRIES`).
- Never invent: an untraceable statement stores no column links and marks its table link `columns_traced = 0`; the panel says "columns not traced". Never the "every column from every source column" fallback.
- Visibility: a column link is returned only when the reader may read both of its tables (`permissions.table_reader(user)`); the selected table itself unreadable = 404. No query text is ever returned by the column route.
- File ingestion pipelines and streams: every column of their target "comes from" the pipeline / stream (derived from the `AUTOLOADED_TO` / `STREAMED_TO` table links at read time; nothing stored).
- Upkeep: dropping a table or catalog removes its column links both ways; a scan that drops a table link drops its column links.
- No "Databricks" in anything the app shows.

## Review Focus

1. `SELECT *` from a source table → each output column links to the same-named source column (the source's columns come from its Delta schema); without a known schema → not traced, never guessed.
2. `INSERT INTO t SELECT ...` without a column list → output columns map by POSITION to the target's columns, not by name.
3. A chain through CTEs and subqueries (`WITH a AS (SELECT x AS y FROM s) SELECT y AS z FROM a`) → `z` comes from `s.x`, no CTE or alias appears as a table.
4. A table written from itself (`INSERT INTO t SELECT x + 1 AS x FROM t`) → "comes from" stops (cycle guard) and lists `t.x` once.
5. A column link to a table the reader may not read → left out, and its name appears nowhere in the answer.

Each has its test in Task 1 or Task 2.

---

### Task 1: Column links from a statement, stored with its table links

**Files:**
- Modify: `web/lineage.py`
- Create: `scratch/test_column_lineage.py`
- Modify: `ci/plan.json` (entry `{"name": "column_lineage", "extras": ""}` after `lineage_access`)

**Interfaces:**
- Produces: `column_links(stmt_sql: str, catalog: str, schema: str, columns_of: Callable[[str, str, str], Optional[List[str]]]) -> Optional[List[Tuple[str, str, str, str]]]`
  = `[(source_table_ref, source_column, target_table_ref, target_column)]` with table refs as `make_table_id(...)` ids, or `None` when the statement cannot be traced. `columns_of(cat, sch, tbl)` returns a table's column names in order or None.
- Produces: `local_columns(cat: str, sch: str, tbl: str) -> Optional[List[str]]` (Delta schema of a local catalog table, path rule of `table_ref` / the default catalog's `WAREHOUSE_DIR/<schema>/<table>`, other local catalogs `catalogs/<id>/<schema>/<table>`; None for mounts or missing tables).
- Produces: table `lineage_column_edges(edge_id TEXT, source_id TEXT, source_column TEXT, target_id TEXT, target_column TEXT, PRIMARY KEY(edge_id, source_column, target_column))` with indexes on `(target_id, target_column)` and `(source_id, source_column)`; column `lineage_edges.columns_traced INTEGER` (NULL = not attempted, 0 = not traced, 1 = traced; ALTER for older databases).
- Produces: `_record_statement` and the job scan (step 2 of `_scan_and_sync`) call `record_column_links(stmt_sql, catalog, schema, target_id, source_ids)`: deletes the column edges of each table link `source -> target` (`edge_id` = that link's id) and inserts the new ones, then sets `columns_traced` on those links.

- [ ] **Step 1: Write the failing tests** in `scratch/test_column_lineage.py` (throwaway warehouse like `test_lineage_access.py`; Delta tables `dbo.src(x, y)`, `dbo.s2(k, v)` written with `write_deltalake`):
  - `plain_ctas`: `CREATE TABLE dbo.o AS SELECT x AS a, y FROM dbo.src` → `{(src,x,o,a), (src,y,o,y)}`.
  - `expression`: `SELECT x + y AS t FROM dbo.src` → `t` from `src.x` and `src.y`.
  - `join`: `CREATE TABLE dbo.j AS SELECT s.x, b.v FROM dbo.src s JOIN dbo.s2 b ON s.x = b.k` → `j.x` from `src.x`, `j.v` from `s2.v` only (a join key is not a source of an output column).
  - `star` (Review Focus 1): `CREATE TABLE dbo.st AS SELECT * FROM dbo.src` → `st.x` from `src.x`, `st.y` from `src.y`; the same with `columns_of` returning None → `None`.
  - `insert_by_position` (Review Focus 2): target `dbo.tgt(p, q)` exists; `INSERT INTO dbo.tgt SELECT y, x FROM dbo.src` → `tgt.p` from `src.y`, `tgt.q` from `src.x`; with a column list `INSERT INTO dbo.tgt (q, p) SELECT y, x ...` → `tgt.q` from `src.y`.
  - `cte_chain` (Review Focus 3): `CREATE TABLE dbo.c AS WITH a AS (SELECT x AS y2 FROM dbo.src) SELECT y2 AS z FROM a` → exactly `{(src,x,c,z)}`.
  - `literal_and_count`: `SELECT 1 AS one, count(*) AS n FROM dbo.src` → no link for `one` or `n`, but the statement IS traced (returns a list).
  - `unparsable`: `CREATE TABLE dbo.u AS SELECT FROM WHERE` → `None`.
  - `recorded`: `lineage.record_query_lineage("CREATE TABLE dbo.o AS SELECT x AS a FROM dbo.src", user="admin")` → one row in `lineage_column_edges` for `src.x -> o.a` with `edge_id` = the `src -> o` table link's id, and that link's `columns_traced == 1`; recording `CREATE OR REPLACE TABLE dbo.o AS SELECT y AS a FROM dbo.src` replaces it (only `src.y -> o.a` left); an unparsable statement on a link sets `columns_traced == 0` and leaves no column rows.
  - `old_db`: a `lineage.db` created with the OLD `lineage_edges` schema (copy the CREATE from `test_lineage_access.py`) gets `columns_traced` and the new table on `init_lineage_db()`.

- [ ] **Step 2: Run them, expect FAIL**
  Run: `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh column_lineage`
  Expected: FAIL (`column_links` not defined).

- [ ] **Step 3: Implement** `column_links`, `local_columns`, `record_column_links`, the table, the column and the two call sites in `web/lineage.py`.
  Approach: parse with sqlglot (duckdb); find the target and the SELECT (CTAS, `INSERT ... SELECT`, `CREATE OR REPLACE`); qualify unqualified table names with `catalog` / `schema`; output column names from the SELECT's projections, expanding `*` / `t.*` with `columns_of` (None anywhere = untraceable); for INSERT, map projections by position to the column list or to `columns_of(target)`; per output column call `sqlglot.lineage.lineage(col, select_sql, schema=<mapping of source tables to their columns>, dialect="duckdb")` and keep leaves whose `source` is an `exp.Table` with a db (as `dbt_governance._leaf_sources` does); a leaf of `*`, a literal or a count gives no link. Any exception = None.

- [ ] **Step 4: Run, expect PASS** (same command; also `ci/run_test.sh lineage_access` still passes, and `python3 scratch/test_governance_coverage.py` passes; new sqlite sites get `ALLOWLIST.md` rows as `sqlite`).

- [ ] **Step 5: Commit** `feat(lineage): column links of each recorded statement`.

### Task 2: The column route, visibility, upkeep, back-fill and dbt

**Files:**
- Modify: `web/lineage.py`, `web/app.py`, `web/dbt_governance.py`
- Modify: `scratch/test_column_lineage.py`

**Interfaces:**
- Consumes: Task 1's table, `columns_traced`, `local_columns`, `column_links`.
- Produces: `table_columns_lineage(table_id: str, can_read: Callable[[str, str, str], bool]) -> Dict[str, Any]` =
  `{"table_id", "traced": bool, "loaded_by": [{"kind": "pipeline"|"stream", "id", "name"}], "columns": [{"name", "comes_from": [{"table_id", "table", "column", "steps"}], "used_by": [...]}]}`
  (`traced` false when any incoming TRANSFORMS_TO / INGESTS_TO link has `columns_traced` 0 or NULL; `columns` = the table's `local_columns` plus every column named by its links, in that order).
- Produces: route `GET /api/lineage/columns/{catalog}/{schema}/{table}` (signed in; `table_reader(user)`; 404 when the table is unreadable or unknown to lineage).
- Produces: `purge_table(table_id: str) -> None` (column edges both ways), called from `app._purge_dropped_table` and catalog deletion; `_scan_and_sync` ends with `DELETE FROM lineage_column_edges WHERE edge_id NOT IN (SELECT id FROM lineage_edges)`.
- Produces: `backfill_column_links() -> int`, run once per database (`PRAGMA user_version` 1) at the start of `_scan_and_sync`: every TRANSFORMS_TO link with a `query_text` and `columns_traced IS NULL`.
- Produces: in `dbt_governance.propagate_tags`, for each output model, `lineage.record_dbt_columns(model_table_id, {output column: leaves})` storing model column -> leaf lakehouse column (from `_leaf_sources`; a column with `None` leaves marks the model's links `columns_traced = 0`; the fallback leaves are NEVER stored). The model node id is the one the lineage scan uses (`make_table_id("dbt_analytics", schema, name)`).

- [ ] **Step 1: Write the failing tests** (add to `scratch/test_column_lineage.py`; in-process `TestClient`, users `alice` (user) and `admin`; a second catalog `secret` alice may not read, with table `secret.dbo.hidden(h)`):
  - `route_basics`: after `CREATE TABLE dbo.o AS SELECT x AS a FROM dbo.src` and `CREATE TABLE dbo.o2 AS SELECT a AS b FROM dbo.o` (both via `/api/sql/execute` as admin), `GET /api/lineage/columns/warehouse/dbo/o2` → column `b` comes from `o.a` (steps 1) and `src.x` (steps 2); `GET .../src` → `x` used by `o.a` and `o2.b`.
  - `cycle` (Review Focus 4): `INSERT INTO dbo.o SELECT a + 1 AS a FROM dbo.o` → the answer for `o.a` returns, lists `o.a` at most once and does not hang.
  - `hidden_link` (Review Focus 5): record `CREATE TABLE dbo.mix AS SELECT h AS m FROM secret.dbo.hidden` (as admin); alice's answer for `dbo.mix` has column `m` with empty `comes_from` and the text `hidden` appears nowhere in the response body; admin's lists it.
  - `unreadable_table`: alice `GET .../secret/dbo/hidden` → 404.
  - `not_traced`: a link recorded from an untraceable statement → `traced` false.
  - `pipeline`: an `AUTOLOADED_TO` link from a volume node to `dbo.o` (via `upsert_edge`) → `loaded_by` names it.
  - `purge`: dropping `dbo.o` through `/api/sql/execute` (`DROP TABLE dbo.o`) removes every column edge naming `o` (source or target).
  - `backfill`: a database whose TRANSFORMS_TO link has a `query_text` and no column rows (insert it raw, `columns_traced` NULL) gets its column links after `lineage.scan_and_sync_all_assets()`; a second scan does not run it again (`PRAGMA user_version` = 1).
  - `dbt`: `lineage.record_dbt_columns("table:dbt_analytics.main.m", {"c": [("warehouse", "dbo", "src", "x")], "d": None})` stores `src.x -> m.c`, nothing for `d`, and the model's links are `columns_traced` 0.

- [ ] **Step 2: Run them, expect FAIL** (`ci/run_test.sh column_lineage`; the route answers 404 for everything).

- [ ] **Step 3: Implement** the functions, the route, the purge calls, the scan clean-up, the back-fill and the dbt hook. Transitive walk: breadth-first over `(table_id, column)` with a visited set, stop at `MAX_COLUMN_STEPS` = 10 and `MAX_COLUMN_ENTRIES` = 200; a hop to a table `can_read` refuses is not followed and not listed.

- [ ] **Step 4: Run, expect PASS**; also `lineage_access`, `dbt_governance`, `sql_ddl` tests and the governance lint.

- [ ] **Step 5: Commit** `feat(lineage): where a column comes from and what uses it`.

### Task 3: The details panel, browser test, docs

**Files:**
- Modify: `web/templates/index.html`
- Create: `scratch/verify_column_lineage_ui.py` (throwaway studio `clui` on 8152 through `_ui_studio.self_started`; `ci/plan.json` ui entry)
- Modify: `README.md`, `docs/index.html`, `CLAUDE.md`, `FEATURE_COMPARISON.md`, `proposals/feature-roadmap-2026-12.md` (item 6 done)

**Interfaces:**
- Consumes: Task 2's route and answer shape.
- Produces: in the lineage details panel for a TABLE node: section `data-testid="lineage-columns"` with one `data-testid="lineage-column"` button per column (`data-name`), the selected column's lists `data-testid="lineage-comes-from"` / `data-testid="lineage-used-by"` of `data-testid="lineage-column-link"` buttons (text `catalog.schema.table.column`, clicking selects that table's node and that column), `data-testid="lineage-not-traced"` when `traced` is false, `data-testid="lineage-loaded-by"` for pipelines/streams. State `lineageCols` (`{tableId, data, selected, loading, error}`); the answer of a table that is no longer selected is dropped.

- [ ] **Step 1: Write the failing browser test**: setup creates `dbo.src(x, y)` and, through `/api/sql/execute`, `dbo.o AS SELECT x AS a, y FROM dbo.src` and `dbo.o2 AS SELECT a AS b FROM dbo.o`; the test opens the lineage view, selects `o2`, clicks column `b`: "comes from" lists `warehouse.dbo.o.a` and `warehouse.dbo.src.x`; clicking `warehouse.dbo.src.x` selects `src` with column `x`, whose "used by" lists `warehouse.dbo.o.a` and `warehouse.dbo.o2.b`; contrast >= 4.5 in light and dark mode for the lists; no page errors.

- [ ] **Step 2: Run, expect FAIL**: `timeout 900 env DOCKER_NETWORK=datakilnworks_default /usr/bin/python3 scratch/verify_column_lineage_ui.py`.

- [ ] **Step 3: Implement** the panel section and `loadLineageColumns(node)` (called from `selectLineageNode` for TABLE nodes; `node.id` `table:<cat>.<schema>.<table>` gives the route's path), `selectLineageColumnLink(link)`.

- [ ] **Step 4: Run, expect PASS**; also `verify_csp_ui.py`.

- [ ] **Step 5: Docs and commit**: README (lineage bullet), manual (lineage section: columns, comes from / used by, "columns not traced"), CLAUDE.md (lineage rules paragraph: column links, visibility, never invent, upkeep, tests), FEATURE_COMPARISON.md (column lineage row), roadmap item 6 done. Commit `feat(ui): column lineage in the lineage view` and push.
