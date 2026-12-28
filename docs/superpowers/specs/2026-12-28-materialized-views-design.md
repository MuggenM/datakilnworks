# Self-refreshing views (materialized views): design

Roadmap item 8 (`proposals/feature-roadmap-2026-12.md`). User decisions (2026-12-28): "yes, run with it, the same rules follow the
result" (option A below).

## Why

A summary table that dashboards, Ask Data or a supplier copy read has to be kept current. Today that is done by hand: a job with a SQL step
`CREATE OR REPLACE TABLE ... AS SELECT ...` plus a "table changed" trigger, and nothing makes sure the job runs as the right person, keeps
the sources' tags, or stops when the owner leaves. A self-refreshing view is that pattern as one statement, with the rules built in.

## What the user gets

- SQL in the editor:
  - `CREATE [OR REPLACE] MATERIALIZED VIEW [IF NOT EXISTS] c.s.v [REFRESH ON CHANGE | REFRESH EVERY '<interval>' | REFRESH CRON '<cron>'] AS SELECT ...`
    (default `REFRESH ON CHANGE`). The first refresh runs as part of the statement; the answer says how many rows the view holds.
  - `REFRESH MATERIALIZED VIEW c.s.v` (refresh now, waits for it), `DROP MATERIALIZED VIEW [IF EXISTS] c.s.v`.
  - `ALTER MATERIALIZED VIEW c.s.v PAUSE | RESUME`.
- The result is a Delta table at the normal place of `c.s.v`: readers query it like any table (SQL editor, dashboards, notebooks, Ask
  Data, Postgres gateway, time travel, grants, quality checks, search indexes all work unchanged).
- The catalog tree marks it as a view (an icon + "refreshes itself"); its details panel gets a *Refresh* tab: the query, its sources, how it
  refreshes, state OK / FAILED / PAUSED / REFRESHING, the last refresh time and rows, the last 20 refreshes with their error (to managers),
  *Refresh now*, *Pause* / *Resume*. Creating and changing a view is SQL only in this version.

## Rules

- **Who may create / replace**: the SQL editor's rules for `CREATE TABLE c.s.v AS <query>` (`enforce_sql_permissions` = WRITE on the
  target, READ on every source; reserved schemas refused; local catalogs only as a target). The creator is the owner; `OR REPLACE` by
  someone else needs the same rights and makes them the owner. Refresh now / pause / resume / drop: the owner, an admin, or whoever may
  manage the target's catalog (`can_user_manage_catalog`).
- **Every refresh runs as the owner**, resolved again each time (no active admin / power_user / user account = state FAILED "the owner's
  account is not active", nothing refreshes), through `enforce_sql_permissions` + `govern_sql`, on its own duckrun connection in a worker
  thread (never the loop, never the shared connection), with the job timeout of the managed job.
- **The same rules follow the result** (user decision, option A): after each refresh the sources' tags are carried onto the view, so
  every reader's masks and row filters apply when they read the view, under their own rights. **Always, whatever the owner's own rights**:
  `gateway.propagate_tags` copies tags only after an EXEMPT read (a masked or filtered owner's write carries nothing, on purpose for the
  editor), which here would let a reader under another filter value see the owner's rows. So the view gets its own carry-over: every
  column tag of each source column a view column derives from (column lineage, like `portal_build.copy_tags`) plus every table-level and
  inherited tag of every source, set only where they differ. A row filter whose column the view leaves out closes the view for the
  readers under it (existing fail-closed rule). **The CREATE answer warns** when that happens: "Readers under the row filter '<name>' will
  see no rows: the view leaves out the column '<col>'." (checked against every row filter policy that applies to a source, for any
  principal). An owner under a mask or filter writes what they see (masked values, their rows only), so a view never holds more than its
  owner may read.
- **Readers** need a grant on the view itself (catalog READ, schema or table SELECT), like any table; READ on the sources is not needed.
- **A refresh is a full rewrite in ONE Delta commit** (overwrite through duckrun); readers see the old result or the new one, never half.
  Two refreshes of one view never run at the same time (the managed job's `max_concurrent_runs: 1`; Refresh now while one runs = 409).
- **A failed refresh keeps the last good result** and marks the view FAILED with the reason (shown to managers; readers see only "the
  last refresh failed" and the time of the result). Exception, my call: when the refresh is **refused by rights** (the owner may no longer
  read a source: `enforce_sql_permissions` refusal or a `govern_sql` block), the owner is gone, or **a source no longer exists** (dropped,
  folder gone: often dropped precisely to remove data), the result is emptied (same columns, 0 rows, one commit) so readers stop seeing
  data that may no longer be read; a transient error (engine, disk, timeout, a bucket that does not answer) keeps it. The sorting is
  explicit code (refusal / missing source / anything else), checked before the query runs where possible (every source must exist and be
  readable by the owner).
- **Old versions**: ordinary refreshes keep the table's history, so `VERSION AS OF` / `table_changes` work for readers as on any table
  (they saw those rows at the time). My call: after an emptying (above) and after `OR REPLACE` by another owner, the old versions are
  removed at once (`vacuum(retention_hours=0)`, column statistics off, like the portal's copies), so time travel cannot bring back what
  the emptying took away or a previous owner's data.
- **What the Refresh tab shows**: to everyone who may read the view: that it refreshes itself, how (on change / every ... / cron), state,
  time and rows of the current result. The query, the source list and errors only to managers (owner, admin, catalog managers), my call:
  the query can name tables and filter values a reader may not see, the same rule as lineage texts.
- **Nobody else writes the view's table**: INSERT / UPDATE / DELETE / MERGE / CREATE TABLE / DROP TABLE naming it are refused with "This
  is a self-refreshing view: change its query with CREATE OR REPLACE MATERIALIZED VIEW, or drop it with DROP MATERIALIZED VIEW" (admins
  too), so the next refresh never silently undoes a write. File ingestion, streams, app forms and dbt may not target it either (the same
  check where they resolve a target).
- **Refresh triggers**:
  - `ON CHANGE`: the managed job gets a table trigger per source (`workflow.check_table_triggers`, 15 s); every source must be a local
    Delta table, else the statement is refused with a hint to use `REFRESH EVERY`. A view over views is fine (a chain of triggers);
    a view that reads itself, directly or through other views, is refused.
  - `EVERY '<n> minutes|hours|day'`: 5, 10, 15, 20, 30 minutes; 1, 2, 3, 4, 6, 8, 12 hours; 1 day (they map exactly onto a cron);
    anything else refused, naming the allowed values and `REFRESH CRON`.
  - `CRON '<5 fields>'`: validated like jobs (croniter), at most every 5 minutes.
- **Lineage**: links from each source to the view with the query as text, recorded by the owner (`record_query_lineage(..., user=owner)`),
  and column lineage (`record_column_links`). Query history gets one row per refresh, client `MATERIALIZED_VIEW`, user = owner, the
  owner's text.
- **DROP MATERIALIZED VIEW** removes the managed job, the definition and the table (the Drop Table purge: folder, grants, tags, quality
  rules, semantics, lineage). DROP SCHEMA of a schema with a view is refused like any non-empty schema.
- **Audit**: `MVIEW_CREATE`, `MVIEW_REPLACE`, `MVIEW_DROP`, `MVIEW_PAUSE`, `MVIEW_RESUME`, `MVIEW_REFRESH_REFUSED` (no SQL text).

## Approaches considered

1. **A managed job per view + a definition store** (chosen): reuses the job engine (schedules, table triggers, runs, timeouts, concurrency,
   repair-free) exactly as the supplier portal's copies do (`managed_by`, `validate_job` allowing the task type only there, POST / DELETE
   on a managed job = 409). Refresh history = the job's runs.
2. **A separate refresh loop of its own** (like the vector index refresher): simpler store, but a second scheduler with its own triggers,
   timeouts and run history to maintain.
3. **A DuckDB view refreshed into a cache** (no Delta table): readers outside DuckDB (Postgres gateway, notebooks, time travel, grants)
   would not see a table; rejected.

Reader rights: **A. the same rules follow the result** (chosen by the user) vs **B. the owner's result shared as is** (simpler, but a way
around row filters).

## Not in this version

Incremental refresh (only changed rows), a view stored in a bucket (S3 mount) as target, ON CHANGE for bucket sources, creating a view
from a dialog, refreshing when a governance policy changes (not needed: readers' rules apply at read time through the tags).

## Left to the builder

The store's file and schema (a `.metadata` SQLite db with its `init_*` in `web/init.py`'s `_database_steps`), the statement parser (it runs
before governance like SHALLOW CLONE / RESTORE / GRANT, `execute_sql`), the task type's name, how the warning is computed, the exact tab
layout, tests (a throwaway-warehouse script for the rules, a browser test for the tab and the tree mark, both in `ci/plan.json`).
My calls marked as such: emptying the result on a rights refusal or a missing source; removing old versions after an emptying or an owner
change; the query and sources shown to managers only; tags removed from a source stay on the view until removed by hand (the carry-over
only adds, which is the stricter side).
