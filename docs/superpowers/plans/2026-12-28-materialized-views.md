# Self-refreshing views (materialized views) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `CREATE MATERIALIZED VIEW c.s.v [REFRESH ...] AS SELECT ...` makes a Delta table that refreshes itself as its owner, with the
sources' rules following the result.

**Architecture:** a new module `web/mviews.py` holds the parser, the definition store (`.metadata/mviews.db`), the refresh (as the owner,
governed, one overwrite commit on its own duckrun connection, tags carried over, lineage, history) and a managed job per view (task type
`refresh_view`, table triggers for ON CHANGE, cron otherwise). `execute_sql` dispatches the statements before governance like SHALLOW
CLONE / RESTORE / GRANT; `permissions._enforce_write` and `autoloader.resolve_target` / `app_forms.table_schema` refuse other writers.
Routes `/api/mviews/...` feed a *Refresh* tab and a mark in the catalog tree.

**Tech Stack:** Python 3.14, FastAPI, duckrun / DuckDB 2.0, deltalake 1.5 (delta-rs), sqlglot 30, SQLite, Alpine.js.

**Spec:** `docs/superpowers/specs/2026-12-28-materialized-views-design.md`

## Global Constraints

- Every refresh runs as the owner, re-resolved each time (no active admin / power_user / user account = FAILED "the owner's account is
  not active"); `enforce_sql_permissions` + `govern_sql`; own duckrun connection in a worker thread, never the loop or the shared one.
- Tags always follow (column tags via lineage + every table-level / inherited tag of every source), whatever the owner's own rights.
- Rights refusal, owner gone or a missing source = result emptied (0 rows, same columns, one commit) + `vacuum(retention_hours=0)`;
  any other error keeps the last result. Old versions also removed after `OR REPLACE` by another owner.
- Intervals: 5, 10, 15, 20, 30 minutes; 1, 2, 3, 4, 6, 8, 12 hours; 1 day. CRON: 5 fields, at most every 5 minutes.
- ON CHANGE: every source a local Delta table; a view reading itself (directly or through views) refused.
- Writes to a view's table by anything but its refresh: refused, admins too, with: "This is a self-refreshing view: change its query
  with CREATE OR REPLACE MATERIALIZED VIEW, or drop it with DROP MATERIALIZED VIEW".
- The query, sources and errors only for managers (owner, admin, `can_user_manage_catalog`); readers get mode, state, time, rows.
- Audit `MVIEW_CREATE`, `MVIEW_REPLACE`, `MVIEW_DROP`, `MVIEW_PAUSE`, `MVIEW_RESUME`, `MVIEW_REFRESH_REFUSED`, no SQL text. History client
  `MATERIALIZED_VIEW`, user = owner.
- No "Databricks" in anything shown. Dates on screen through `isoTime` / `isoWhen`.

## Review Focus

- A filtered owner (row filter "region = EU") and a reader under another value: the reader sees no EU rows through the view (test in Task 2).
- A source dropped after the view was made: the next refresh empties the view and time travel cannot read the old rows (Task 2).
- `INSERT INTO c.s.v`, `DROP TABLE c.s.v`, an app form or ingestion pipeline targeting the view: refused (Task 3).
- Refresh now while a refresh runs: 409, never two commits interleaved (Task 3).
- A reader without manager rights asks the view's details: no query text, no source names, no error text (Task 4).

---

### Task 1: Parser, store, schedules

**Files:** Create `web/mviews.py`; modify `web/init.py` (`_database_steps`: `("self-refreshing views", "web.mviews:init_db")`);
test `scratch/test_mviews.py` (throwaway warehouse like `test_app_forms.py`; section 1).

**Interfaces — Produces:**
- `class MviewError(ValueError)` (`status` 400), `MviewRefused` (403), `MviewConflict` (409), `MviewMissing` (404).
- `parse(sql: str) -> Optional[Dict]`: None for any other statement; dict `{"action": "create"|"refresh"|"drop"|"pause"|"resume",
  "name": [parts], "replace": bool, "if_not_exists": bool, "if_exists": bool, "refresh": {"mode": "on_change"|"every"|"cron",
  "value": str}, "query": str}`; raises MviewError for a malformed one of these statements.
- `schedule_cron(refresh: Dict) -> Optional[str]` (None for on_change).
- `init_db()`, `get(catalog, schema, name) -> Optional[Dict]`, `get_by_id(vid)`, `list_all() -> List[Dict]`, `save(view: Dict)`,
  `delete(vid)`, `is_view(catalog, schema, name) -> bool`, `record_refresh(vid, status, rows, error_class, message)`,
  `refreshes(vid, limit=20) -> List[Dict]`.
  View dict: `id` ("mv_" + 12 hex), `catalog`, `schema`, `name`, `query` (the user's text after AS), `owner`, `refresh` (as above),
  `paused` bool, `state` ("ok"|"failed"|"paused"|"refreshing"|"new"), `last_refresh_at`, `rows`, `created_at`, `sources` (list of
  "c.s.t").

- [ ] **Step 1: tests**: `parse` of every form (`CREATE MATERIALIZED VIEW warehouse.s.v AS SELECT 1`, OR REPLACE, IF NOT EXISTS,
  `REFRESH EVERY '15 minutes'`, `REFRESH CRON '0 * * * *'`, `REFRESH ON CHANGE`, `REFRESH MATERIALIZED VIEW x`, `DROP MATERIALIZED
  VIEW IF EXISTS x`, `ALTER MATERIALIZED VIEW x PAUSE|RESUME`, case and comments), `parse("SELECT 1") is None`,
  `parse("CREATE VIEW v AS SELECT 1") is None`; refusals: `EVERY '7 minutes'` (message names the allowed values and REFRESH CRON),
  `CRON '* * * * *'`, a query that is not one read-only SELECT (`INSERT`, two statements), a one-part name. `schedule_cron`:
  '15 minutes' -> `*/15 * * * *`, '2 hours' -> `0 */2 * * *`, '1 day' -> `0 0 * * *`. Store round trip; `is_view` case-insensitive.
- [ ] **Step 2: run** `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh mviews` — Expected: FAIL (no module).
- [ ] **Step 3: implement** in `web/mviews.py` (sqlglot for the query: exactly one `exp.Select`/`exp.Union`/... read-only tree; sources
  = its tables, fully qualified against the view's catalog with `dbo`; the statement prefix parsed by a regex/tokenizer, the query is the
  text after the top-level `AS`).
- [ ] **Step 4: run** — Expected: section 1 PASS.
- [ ] **Step 5: commit** `feat(mviews): parser, definition store and schedules`.

### Task 2: The refresh

**Files:** modify `web/mviews.py`; test section 2 of `scratch/test_mviews.py`.

**Interfaces — Consumes:** Task 1. **Produces:**
- `refresh(vid: str, actor: str = "system") -> Dict` (`{"ok": bool, "rows": int, "state": str, "message": str}`); raises nothing for a
  refresh failure (records it), MviewConflict when one is running (`_RUNNING` set + lock per view).
- `carry_tags(view: Dict, raw_con) -> None`, `writing(ref: str)` context manager that lets `permissions._enforce_write` allow exactly
  this view's refresh (thread-local).
- `empty(view: Dict) -> None` (delta-rs delete of all rows in one commit, then `vacuum(retention_hours=0, enforce_retention_duration=
  False, dry_run=False)`).

- [ ] **Step 1: tests** (real Delta tables, `auth.create_user`, policies through `web.governance`):
  - a refresh as an admin owner writes the rows (`rows` = count), one new Delta version per refresh;
  - a source column tag `pii=email` reaches the view's column; a row filter policy bound to a source's table tag applies to a plain
    reader of the view (reader sees only their rows); **a filtered owner (attribute filter region=EU) and a reader with region=US: the
    reader sees 0 rows through the view**;
  - the owner deactivated: state failed, message "the owner's account is not active", view emptied, `VERSION AS OF` older version
    raises (vacuumed);
  - a source dropped: state failed, emptied; an engine error (a source column renamed so the query fails) keeps the rows;
  - two refreshes at once: the second raises MviewConflict;
  - history row client `MATERIALIZED_VIEW`, user = owner; lineage link source -> view recorded by the owner.
- [ ] **Step 2: run** — Expected: FAIL.
- [ ] **Step 3: implement**: resolve owner (`auth.get_user_by_username`, active, role in admin/power_user/user); check sources exist
  (`_table_version`-like log check) and READ (`table_access.can_access_table`); statement `CREATE OR REPLACE TABLE c.s.v AS <query>`
  through `enforce_sql_permissions` (inside `writing(ref)`) + `gateway.govern_sql(..., client="materialized_view", copy_to=False)`;
  run `conn.sql(governed.sql)` on `duckrun.connect(WAREHOUSE_DIR)` with the catalogs attached (`warehouses.sync_catalogs_with_duckrun`),
  then `table_changes.mark()` on the first build; `carry_tags` (column tags via `propagate._projection_plan` like
  `portal_build.copy_tags`, plus `tags.effective_tags` table-level/inherited of each source, `set_tag(..., source="propagated")` only
  where different); `lineage.record_query_lineage(query, client="MATERIALIZED_VIEW", user=owner)` + column links; `log_query`. Error
  classes: HTTPException 403 / governance block / owner / missing source -> `empty` + `MVIEW_REFRESH_REFUSED` audit; else keep.
- [ ] **Step 4: run** — Expected: sections 1-2 PASS.
- [ ] **Step 5: commit** `feat(mviews): refresh as the owner; the sources' rules follow the result`.

### Task 3: SQL statements, managed job, write guards

**Files:** modify `web/mviews.py`, `web/app.py` (`run_sql_as` dispatch next to `sql_grants.parse`; `_purge_dropped_table` unchanged),
`web/workflow.py` (`TASK_TYPES` + `"refresh_view"`, `execute_task` branch calling `mviews.refresh`, `validate_job`: only in a job with
`managed_by == "mview"`), `web/permissions.py` (`_enforce_write`), `web/autoloader.py` (`resolve_target`), `web/app_forms.py`
(`table_schema`); test section 3 (TestClient through `/api/sql/execute`).

**Interfaces — Produces:** `execute_statement(stmt: Dict, user: Dict, default_catalog: str) -> Dict` (the editor answer: `success`,
`message`, `warnings` list); `sync_job(view)` (job id `mview_<vid>`, owner `system`, `managed_by: "mview"`, `max_concurrent_runs: 1`,
`schedule_cron` or `triggers: [{"type":"table","table": src} ...]`, `enabled = not paused`); `delete_job(vid)`;
`filter_warnings(view, columns) -> List[str]`; `guard_write(catalog, schema, table)` raising MviewRefused with the Global Constraints text.

- [ ] **Step 1: tests**: create through the editor (answer rows count; table readable; job `mview_<id>` exists, managed, 409 on
  `DELETE /api/jobs/mview_<id>`); OR REPLACE by another user makes them owner and removes old versions; IF NOT EXISTS on an existing one
  = success, unchanged; a plain user without WRITE on the target = 403; ON CHANGE over a bucket source refused with the hint; a view
  reading itself through another view refused; warning text for a row filter column the view leaves out; `REFRESH MATERIALIZED VIEW`
  as a reader = 403, as owner ok; refresh while running = 409; PAUSE disables the job, RESUME enables; `INSERT INTO`, `DELETE FROM`,
  `DROP TABLE` the view (admin) refused with the text; `app_forms.clean_form` and `autoloader.resolve_target` on it refused; DROP
  MATERIALIZED VIEW removes table folder, job, definition, grants; `DROP SCHEMA` of a schema holding a view refused (not empty);
  a source change fires the refresh (call `workflow.check_table_triggers()` twice around an INSERT into the source and wait for the run).
- [ ] **Step 2: run** — Expected: FAIL.
- [ ] **Step 3: implement**.
- [ ] **Step 4: run** sections 1-3 plus `ci/run_test.sh workflow_orchestration`, `sql_ddl`, `app_forms`, `quality_load_checks` —
  Expected: PASS.
- [ ] **Step 5: commit** `feat(mviews): CREATE / REFRESH / DROP / ALTER MATERIALIZED VIEW, managed refresh job, write guards`.

### Task 4: Routes, tree mark, Refresh tab

**Files:** modify `web/mviews.py` (router `GET /api/mviews/{catalog}/{schema}/{name}`, `POST .../refresh`, `POST .../pause`,
`POST .../resume`; included in `app.py`), `web/warehouses.py` (`scan_all_catalogs_and_tables`: a table that is a view carries
`"materialized": true` — tables are names today: add a parallel `materialized` list per schema), `web/templates/index.html` (tree icon
`ph-arrows-clockwise` + title "Refreshes itself"; tab `tab-mview` / panel `mview-panel` shown only for a view; state `mv`, `loadMview`);
test section 4 + `scratch/verify_mviews_ui.py` (throwaway studio `mvui` on 8157) + `ci/plan.json` entries (`mviews`, `mviews_ui`).

**Interfaces — Produces:** GET answer for a reader `{name, refresh: {mode, value}, state, last_refresh_at, rows, can_manage: false}`;
for a manager also `query`, `sources`, `refreshes` (time, status, rows, message). 404 when the caller may not read the view.

- [ ] **Step 1: tests**: route as reader (no `query` / `sources` / message keys, nothing of the query text in the body), as manager,
  as someone without READ (404); refresh route rights; browser: create via the editor, tree mark visible, Refresh tab shows state and
  rows, Refresh now updates the time, a reader sees no query, both modes readable, zero page errors.
- [ ] **Step 2: run** — Expected: FAIL.
- [ ] **Step 3: implement**.
- [ ] **Step 4: run** `ci/run_test.sh mviews`, `verify_mviews_ui.py`, `verify_csp_ui.py`, `test_api_auth_gate`, `test_iso_dates.py`,
  `test_governance_coverage.py` — Expected: PASS.
- [ ] **Step 5: commit** `feat(mviews): Refresh tab and tree mark`.

### Task 5: Documentation

**Files:** `README.md`, `docs/index.html` (section `#materialized-views`), `FEATURE_COMPARISON.md` (the row with a docs link per vendor,
DKW ✅ with what is not in v1), `proposals/feature-roadmap-2026-12.md` (3.8 done), `CLAUDE.md` (one bullet).

- [ ] **Step 1**: write them; `python3 ci/test_run_local.py` — Expected: PASS. Commit `docs(mviews): ...`.

## Final checks

`python3 scratch/test_governance_coverage.py` (new DuckDB sites allowlisted or gateway-governed), the gate on aiserver.
