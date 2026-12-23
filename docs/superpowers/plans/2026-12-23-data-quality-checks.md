# Scheduled Data Quality Checks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rules attached to a table (row count, not null, unique, range, accepted values, freshness, custom condition) that run on a
schedule as their owner, keep a history, mark failing tables in the catalog, send messages, and can fail a job.

**Architecture:** One new module `web/quality.py` owns `quality.db`, rule validation, the SQL of each rule, running a table's rules as
one governed run, the scheduler loop and the messages. `web/app.py` gets the routes and the purge hooks, `web/workflow.py` a task
type, `web/templates/index.html` the Quality tab and the badge.

**Tech Stack:** Python 3.14, FastAPI, SQLite, duckrun/DuckDB, sqlglot, croniter, Alpine.js.

**Spec:** `docs/superpowers/specs/2026-12-23-data-quality-checks-design.md`

## Global Constraints

- Rule kinds exactly: `row_count`, `not_null`, `unique`, `range`, `accepted_values`, `freshness`, `custom`.
- Results: PASS / FAIL / ERROR per rule; table state OK / FAILING / ERROR / UNKNOWN (FAILING wins over ERROR).
- A rule that could not run is ERROR, never PASS.
- Every query: `enforce_sql_permissions(sql, owner, "READ")` then `gateway.govern_sql(sql, owner, client="quality", con=...)`,
  executing `governed.sql`, on `duckrun.connect(WAREHOUSE_DIR, read_only=True)` + `sync_catalogs_with_duckrun` +
  `apply_warehouse_limits`, in a worker thread, never on the event loop.
- Owner resolved at every run; no active admin / power_user / user account = ERROR.
- Set up = `permissions.can_user_manage_catalog(user, catalog)`; see = `table_access.can_access_table(user, c, s, t, "READ")`.
- Measured values only to managers and to viewers with no mask and no row filter on the table.
- Messages via the alerts' channels, `alerts.NOTIFY_ROLES`, on a state change only, never a first OK, never a value.
- Keep the last 500 runs per table. Scheduler tick 30 s. Audit actions `QUALITY_*` without SQL or values.
- No "Databricks" in anything shown. Times shown in ISO (`isoTime` / `dkwIsoLocal`). Values through `x-text`.

## Review Focus

1. A column or table name with quotes, spaces or upper case: rules must quote identifiers (`"col"""`), never paste names raw.
2. An empty table: `not_null` on 0 rows measures 0 % (PASS), `unique` 0, freshness by column with no rows is ERROR ("no rows").
3. A `custom` condition trying `1=1) OR (SELECT ...` or `; DROP`: refused at save (one expression, no subquery / statement).
4. A table in an S3 mount: freshness by commit time works through `time_travel_sql._history` on the checked log copy.
5. Two runs of one table at once (scheduler + Run now): the second is refused, not run twice.

---

### Task 1: The engine — rules, their SQL and a governed run

**Files:**
- Create: `web/quality.py`
- Modify: `web/init.py` (add `quality.init_quality_db` to `_database_steps()`), `web/governance/ALLOWLIST.md` if the coverage lint
  asks (it should not: every execution goes through the gateway)
- Test: `scratch/test_quality_checks.py` (sections 1-2)

**Interfaces:**
- Produces:
  - `init_quality_db() -> None` (tables `quality_tables(ref PK, owner, schedule, enabled, notifications JSON, state, state_since,
    last_run_at, running)`, `quality_rules(id PK, ref, kind, column, params JSON, position, created_by, created_at)`,
    `quality_runs(id PK, ref, started_at, finished_at, triggered_by, state)`, `quality_results(run_id, rule_id, status, value REAL,
    message)`)
  - `class QualityError(ValueError)`
  - `parse_ref(ref: str) -> tuple[str, str, str]` (lower-cased `catalog.schema.table`; QualityError otherwise)
  - `clean_rule(data: dict, columns: dict[str, str]) -> dict` (`columns` = name -> type of the table; returns `{kind, column,
    params}`; QualityError with a user-safe reason)
  - `describe_rule(rule: dict) -> str` ("customer_id is never empty", "At least 1000 rows", ...)
  - `add_rule(ref, data, user) -> dict`, `update_rule(rule_id, data, user) -> dict`, `delete_rule(rule_id, user) -> bool`,
    `list_rules(ref) -> list[dict]`
  - `run_table(ref: str, account: dict, triggered_by: str) -> dict` (`{run_id, state, results: [{rule_id, status, value,
    message}]}`; QualityError "already running" when `running` is set)
  - `table_columns(ref, con) -> dict[str, str]`
  - `purge(catalog, schema=None, table=None) -> None`

- [ ] **Step 1: Write the failing tests (sections 1-2)**

Throwaway warehouse (the `INIT_ADMIN_*` prelude other tests use), table `warehouse.dbo.orders` written with duckrun:
rows `(order_id, customer_id, amount, status, created_at)` = 5 rows, one `customer_id` NULL, `order_id` 3 duplicated once, one
`amount` 250000, one `status` 'lost'. Then:

```python
check("row_count min 1 passes, value 5", run_rule({"kind": "row_count", "params": {"min": 1}}) == ("PASS", 5))
check("row_count min 10 fails", run_rule({"kind": "row_count", "params": {"min": 10}})[0] == "FAIL")
check("not_null measures the % empty", run_rule({"kind": "not_null", "column": "customer_id"}) == ("FAIL", 20.0))
check("...and passes under its limit", run_rule({"kind": "not_null", "column": "customer_id", "params": {"max_pct": 25}})[0] == "PASS")
check("unique counts duplicates", run_rule({"kind": "unique", "column": "order_id"}) == ("FAIL", 1))
check("range counts rows outside", run_rule({"kind": "range", "column": "amount", "params": {"min": 0, "max": 100000}}) == ("FAIL", 1))
check("accepted_values counts others", run_rule({"kind": "accepted_values", "column": "status", "params": {"values": ["open", "paid", "shipped"]}}) == ("FAIL", 1))
check("custom counts rows not true", run_rule({"kind": "custom", "params": {"condition": "amount >= 0"}}) == ("PASS", 0))
check("freshness by commit time is a few hours at most", run_rule({"kind": "freshness", "params": {"max_hours": 24}})[0] == "PASS")
check("freshness by column", run_rule({"kind": "freshness", "column": "created_at", "params": {"max_hours": 1}})[0] in ("PASS", "FAIL"))
# errors, never PASS
check("a column dropped after saving is ERROR", ...)   # save a rule on column x, rewrite the table without x, run: ERROR + reason names x
check("a table the owner can no longer read is ERROR", ...)  # owner = plain user without the catalog: ERROR, value None
check("an inactive owner is ERROR", ...)
check("state is FAILING when any rule fails, ERROR when one errors and none fails, OK otherwise", ...)
check("a run while one runs is refused", ...)   # set quality_tables.running = 1, run_table raises QualityError
# validation (Review Focus 1, 2, 3)
for bad in ("1=1) OR (SELECT 1", "amount > 0; DROP TABLE x", "(SELECT max(amount) FROM t) > 0", "read_csv('x') IS NULL"):
    check(f"custom condition refused: {bad}", raises(QualityError, clean_rule, {"kind": "custom", "params": {"condition": bad}}, COLS))
check("an unknown column is refused at save", raises(QualityError, clean_rule, {"kind": "not_null", "column": "nope"}, COLS))
check("a column named with a quote and capitals works", ...)  # table with column 'Odd "Name"': not_null runs
check("not_null on an empty table is PASS 0", ...); check("freshness by column on an empty table is ERROR", ...)
check("history keeps 500 runs", ...)   # insert 505 runs, run once more, count == 500
```

And in `scratch/test_remote_logs.py` (`CI_SERVICES=s3`, a table in an S3 mount): a `freshness` rule by commit time on
`lake.dbo.good` is PASS with a value below 1 hour (Review Focus 4).

- [ ] **Step 2: Run it**

Run: `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh quality_checks`
Expected: FAIL (`No module named 'web.quality'`)

- [ ] **Step 3: Implement `web/quality.py`**

Rule SQL (`T` = the quoted three-part name, `C` = the quoted column), one query per rule:

| kind | query | value |
| --- | --- | --- |
| row_count | `SELECT count(*) FROM T` | count |
| not_null | `SELECT count(*), count(C) FROM T` | 0 if no rows else 100*(n-nn)/n, rounded to 2 |
| unique | `SELECT count(C) - count(DISTINCT C) FROM T` | that |
| range | `SELECT count(*) FROM T WHERE C IS NOT NULL AND (C < min OR C > max)` (only the given side) | that |
| accepted_values | `SELECT count(*) FROM T WHERE C IS NOT NULL AND CAST(C AS VARCHAR) NOT IN (<literals>)` | that |
| custom | `SELECT count(*) FROM T WHERE NOT coalesce((<condition>), false)` | that |
| freshness, column | `SELECT max(C) FROM T` -> hours since it (NULL = ERROR "no rows") | hours, 1 decimal |
| freshness, commit | newest commit of `time_travel_sql._history(time_travel_sql._table_path(ident, cur), ident)` | hours |

Literals with `sqlglot.exp.Literal`; limits must be numbers (QualityError otherwise). `custom` validation: `sqlglot.parse_one(cond,
read="duckdb")` must be one expression whose tree has no `exp.Select`, `exp.Subquery`, `exp.Table`, `exp.Command`, no function in
`enforce.SANDBOX_TABLE_FUNCS | FILE_SCAN_FUNCS`, and every `exp.Column` in `columns` (reuse `semantics`' term-condition checker if
it is importable as a function; otherwise this rule). The run: mark `running`, open the connection per Global Constraints, check
`table_access.can_access_table(owner, ...)` first (ERROR for every rule otherwise), run each rule through the governed path, write
run + results + state (`state_since` changes only with the state), prune to 500, clear `running` in a `finally`.

- [ ] **Step 4: Run it**

Run: the command of Step 2. Expected: sections 1-2 `ALL PASSED`. Also `python3 scratch/test_governance_coverage.py` passes.

- [ ] **Step 5: Commit** — `feat(quality): rules on a table and a governed run`

### Task 2: Routes, visibility and purge

**Files:**
- Modify: `web/app.py` (routes, `_purge_dropped_table`, catalog deletion next to `_semantics.purge(cat_id)`), `web/quality.py`
- Test: `scratch/test_quality_checks.py` (section 3)

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `quality.view(ref, user) -> dict` (`{ref, can_manage, schedule, enabled, notifications (managers only), owner, state,
    state_since, last_run_at, rules: [{id, kind, column, params, text, last: {status, value?, message}, history: [{at, status,
    value?}] (last 30)}]}`; `value` omitted unless `show_values(ref, user)`)
  - `quality.show_values(ref, user) -> bool` (manager, or no mask (`policies.masks_for_table`) and no row filter
    (`row_filters.filters_for_table`) for `Principal.from_user(user)` on the table's columns)
  - `quality.states_for(user) -> dict[str, str]` (ref -> state, only readable tables, only refs with a run)
  - `quality.set_schedule(ref, data, user) -> dict` (schedule `off|hourly|every_6h|daily@HH:MM|cron:<5 fields>`, enabled,
    notifications via `alerts.clean_notifications(rules, user, stored)`; the saver becomes the owner)
  - Routes: `GET /api/quality/tables/{catalog}/{schema}/{table}`, `PUT .../schedule`, `POST .../rules`, `PUT .../rules/{rule_id}`,
    `DELETE .../rules/{rule_id}`, `POST .../run` (worker thread; 409 when running), `GET /api/quality/states`.
    Unknown or unreadable table = 404; read but not manage = 403 on changes. Each change writes `QUALITY_RULE_ADD|UPDATE|DELETE`,
    `QUALITY_SCHEDULE` via `store.write_audit` (object = ref, no SQL).

- [ ] **Step 1: Write the failing tests (section 3)** with `TestClient` and `auth.create_access_token` bearer tokens:
  admin manages; `bob` (user, READ on the catalog) sees the tab without `value` keys only when a mask applies to him on
  `customer_id` (tag + masking policy) or a row filter on the table, and with values otherwise; `bob` gets 403 on POST rules and on
  run; `carol` (no access) gets 404 and her `/api/quality/states` lacks the ref; a plain user's notifications are refused (400) and a
  viewer's answer has no `notifications`; dropping the table via `DROP TABLE` in `/api/sql/execute` removes its rules and runs;
  deleting the catalog does too.
- [ ] **Step 2: Run it** — command of Task 1. Expected: section 3 FAILS (404 on the routes).
- [ ] **Step 3: Implement** the routes and the two purge calls (`quality.purge(...)` inside try/except with a warning, like
  `_semantics.purge`).
- [ ] **Step 4: Run it** — Expected: `ALL PASSED`; also `ci/run_test.sh api_auth_gate` (every new route needs a session).
- [ ] **Step 5: Commit** — `feat(quality): routes, who sees values, purge on drop`

### Task 3: Scheduler and messages

**Files:**
- Modify: `web/quality.py`, `web/app.py` (`startup_event`: `asyncio.create_task(quality.scheduler_loop())`)
- Test: `scratch/test_quality_checks.py` (section 4)

**Interfaces:**
- Produces: `quality.is_due(row: dict, now: datetime) -> bool`, `quality.next_due(row, now) -> datetime | None`,
  `async quality.scheduler_loop()` (every 30 s: due, enabled, not running tables -> `asyncio.to_thread(run_table, ref,
  owner_account, "scheduler")`, one at a time per table), `quality._notify(row, old_state, new_state, failing_rule_texts)`.

- [ ] **Step 1: Failing tests:** `is_due` for hourly (last run 61 min ago = due, 59 = not), `daily@06:00` (due once after 06:00),
  `cron:*/15 * * * *`, `off` never, disabled never; `_notify` with the three send functions recorded (monkeypatched like
  `test_portal_notifications.py`): OK->FAILING sends one message per rule whose text names the table and the failing rules and
  contains no measured value; FAILING->OK sends; UNKNOWN->OK does not; an owner who is now a plain user sends nothing.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** (`croniter` for cron and daily; messages built like `alerts._send_notifications`, channels email /
  slack / webhook).
- [ ] **Step 4: Run** — Expected: `ALL PASSED`.
- [ ] **Step 5: Commit** — `feat(quality): schedule and messages`

### Task 4: The job step

**Files:**
- Modify: `web/workflow.py` (`TASK_TYPES` + `"quality"`, `execute_task` branch, `validate_job` requires `parameters.table` via
  `quality.parse_ref`, `_task_write_targets` returns no targets for it)
- Test: `scratch/test_quality_checks.py` (section 5)

**Interfaces:**
- Consumes: `quality.run_table(ref, account, "job:<job id>")`, `workflow._task_account(principal)`.

- [ ] **Step 1: Failing tests:** a job with a `quality` task on a passing table SUCCEEDS and records a run with `triggered_by`
  starting `job:`; on a failing table the task FAILS with the failing rule texts in its log and the dependent SQL task is SKIPPED /
  not run; a task without `table` is refused by `validate_job`; a parallel job with a quality task next to a writing task saves.
- [ ] **Step 2: Run** — Expected: FAIL (unknown task type).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — Expected: `ALL PASSED`; also `ci/run_test.sh workflow_orchestration`.
- [ ] **Step 5: Commit** — `feat(quality): a job step that runs a table's checks`

### Task 5: The Quality tab, the badge and the docs

**Files:**
- Modify: `web/templates/index.html` (tab button `data-testid="tab-quality"` after Descriptions; panel; Alpine state `qc` and
  methods `loadQuality`, `addQualityRule`, `deleteQualityRule`, `saveQualitySchedule`, `runQualityNow`, `loadQualityStates`
  (called from `loadCoreData` and after a run); a dot `data-testid="quality-dot"` next to table names in the catalog tree and the
  table header, red for FAILING, amber for ERROR), `README.md`, `docs/index.html`, `CLAUDE.md` (one bullet),
  `FEATURE_COMPARISON.md` (a row with links), `ci/plan.json` (`quality_checks`, `quality_ui`)
- Create: `scratch/verify_quality_ui.py` (throwaway studio `qcui` on 8151 via `_ui_studio.self_started`, `_ui_slow.open_studio`)

- [ ] **Step 1: Failing UI test:** admin opens `warehouse.dbo.orders` > Quality, adds "never empty" on `customer_id` and "at least
  1 row", clicks Run now; the rows show FAIL 20 % and PASS 5; the table gets a red dot in the tree; the schedule saves as daily
  06:00 and survives a reload; bob (masked on `customer_id`) sees FAIL without "20"; zero page errors; light and dark mode readable.
- [ ] **Step 2: Run** — `DOCKER_NETWORK=datakilnworks_default /usr/bin/python3 scratch/verify_quality_ui.py` — Expected: FAIL.
- [ ] **Step 3: Implement** the tab and the dot; then the docs.
- [ ] **Step 4: Run** — Expected: `ALL PASSED`; `scratch/verify_csp_ui.py` and `scratch/verify_mobile_ui.py` still pass;
  `python3 ci/test_run_local.py` passes.
- [ ] **Step 5: Commit** — `feat(ui): the Quality tab of a table`
