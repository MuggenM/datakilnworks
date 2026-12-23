# Scheduled data quality checks — design

Approved by the user on 2026-12-23 ("yes, run with it") as proposed in the conversation.

## Intent

Catch broken loads early, before a dashboard or a job uses the bad data: a table that suddenly has no rows, a column that should
always be filled, duplicate ids, values out of range, data that stopped arriving. Today the closest thing is a SQL alert (own SQL,
one number, no per-table record) or dbt tests (dbt models only, run by hand). Nothing is attached to a table and the catalog shows no
quality state.

## Goals

- Rules on a table without writing SQL, plus one custom-condition rule for the rest.
- A schedule per table; the checks run by themselves.
- A history per rule (pass / fail / error and the measured value), so a change over time is visible.
- A failing table is marked in the catalog.
- Messages (e-mail, Slack, Teams, webhook) when a table starts failing and when it recovers.
- A job step that runs a table's checks and fails the job when one fails, so the next steps do not run.

## Non-goals

- Profiling or anomaly detection learned from history (a monitoring product); every rule here has a fixed limit.
- Checks at write time that refuse or quarantine rows (expectations inside a pipeline).
- Checks on views, files or tables outside the catalogs.

## Anti-goals (a failure even if it works)

- A check that shows a value its viewer could not query: a masked column's null rate or a row-filtered table's row count leaking to
  someone under that mask or filter.
- A check that runs with more rights than its owner has now (a deactivated owner, a revoked grant).
- A check that quietly passes when it could not run (an unreadable table, a missing column): that is ERROR, never PASS.
- Scheduled work on the event loop (the studio is one process): every run is in a worker thread on its own read-only connection.

## What the user sees

The table page in the catalog gets a **Quality** tab (next to Descriptions):

```
Quality of warehouse.dbo.orders                 State: FAILING (since 2026-12-23 06:00)      [Run now]
Schedule: [Every day at 06:00 v]  Owner: admin  Messages: [e-mail ops@...]                    [Save]

Rule                                   Last result         Value      History (last 30)
At least 1000 rows                     PASS                 48,210    ||||||||||||||||
customer_id is never empty             FAIL                  2.4 %    |||||||||||||||x
order_id is unique                     PASS                      0    ||||||||||||||||
amount between 0 and 100000            PASS                      0    ||||||||||||||||
status in (open, paid, shipped)        ERROR  (column gone)      -    |||||||||||||||!
New data at least every 24 hours       PASS                   5.2 h   ||||||||||||||||
[+ Add rule]
```

A table whose last run failed has a red dot in the catalog tree and its header; an ERROR one an amber dot.

## Rules

Each rule has a kind, an optional column and its limits. The measured value is what the history keeps.

| Kind | Settings | Measured value | Passes when |
| --- | --- | --- | --- |
| `row_count` | min, optional max | number of rows | min <= value (<= max) |
| `not_null` | column, max % empty (default 0) | % of rows where the column is NULL | value <= max % |
| `unique` | column | number of duplicate non-NULL values | value = 0 |
| `range` | column, min and/or max | rows with a non-NULL value outside the range | value = 0 |
| `accepted_values` | column, list of values | rows with a non-NULL value not in the list | value = 0 |
| `freshness` | max hours; by commit time (default) or by a timestamp column | hours since the newest commit / max(column) | value <= max hours |
| `custom` | one boolean condition (a SQL expression over the table's columns) | rows where the condition is not true | value = 0 |

A `custom` condition is ONE expression: no subquery, no table, no table function, no statement (the same validation as a business
term's condition in `web/semantics.py`). Column names are checked against the table's schema when the rule is saved; a column that is
gone at run time is an ERROR with that reason.

## Running a check

- A table's rules run together as one **run** (scheduled, "Run now", or a job step), each rule a result with status PASS / FAIL /
  ERROR, its measured value and a short message. The table's state is FAILING if any rule failed, else ERROR if any rule errored,
  else OK (UNKNOWN before the first run).
- **Who it runs as:** the table's check owner (whoever saved the schedule last, like an alert's owner), resolved again at every run:
  no active admin / power_user / user account = ERROR. Every query goes through `enforce_sql_permissions` AND `gateway.govern_sql`
  as that owner, on a fresh read-only duckrun connection with the catalogs attached and the table's warehouse limits, in a worker
  thread. A job step runs as the job's owner instead (the job's account, `workflow._task_account`).
- **Freshness by commit time** reads the newest commit time of the table's Delta log through the code time travel already uses (local
  tables and tables in an S3 mount, with that mount's own credentials).
- Every run records its results; the last 500 runs per table are kept.

## Schedule and messages

- One schedule per table: off, hourly, every N hours, daily at a time, or a 5-field cron line (croniter, the scheduler's local
  time, like jobs).
- A scheduler loop started in `startup_event` looks every 30 s for due tables and runs each in a worker thread; a table never runs
  twice at once.
- Messages reuse the alerts' channels and rules (`alerts.clean_notifications`, `NOTIFY_ROLES`: only an admin or power user sets
  them, and the owner's role is checked again at each send). Sent on a state change (OK -> FAILING / ERROR, FAILING -> OK), never
  for a first OK. They name the table and the failing rules, never a measured value or data.

## Who may do what

- **Set up** (rules, schedule, messages, run now): `can_user_manage_catalog` on the table's catalog.
- **See** the tab and the badge: anyone who may read the table (`table_access.can_access_table`, READ).
- **Measured values**: only to a viewer to whom no mask and no row filter applies on that table (and to those who may set up the
  checks); everyone else sees pass / fail / error and the rule text only. A viewer's masks and filters come from the same functions
  the query gateway uses.
- The catalog's badge list (`GET /api/quality/states`) lists only tables the caller may read.

## Jobs

A new task type `quality` with parameter `table` (`catalog.schema.table`): runs that table's rules now (as the job's owner, see above),
records the run with `triggered_by = job:<job id>`, and fails the task when a rule failed or errored, with the failing rules in the
task's log. It writes nothing, so it never conflicts with another task in a parallel job.

## Lifecycle

- Dropping a table (Drop Table button, SQL `DROP TABLE`) and deleting a catalog remove its rules, schedule and history (the places
  that already purge grants and tags).
- An audit row per change of rules, schedule or messages (`QUALITY_*`, without SQL or values).

## Storage

`.metadata/quality.db` (own `init_quality_db()`, added to `web/init.py`'s `_database_steps()`): a table per check set (one per table:
owner, schedule, enabled, messages, state, last run), its rules, its runs and the results per rule. New DuckDB execution sites go
through the gateway (`scratch/test_governance_coverage.py`).

## Approaches considered

1. **Quality checks attached to tables (chosen).** Rules without SQL, history per rule, catalog badge, own scheduler, a job step.
   The most to build, but it is the only one that gives a per-table record and a state in the catalog.
2. **Generate SQL alerts from rules.** Reuses the alert machinery entirely, but an alert holds one number and one condition, so a
   table with six rules is six unrelated alerts, with no table view and no badge.
3. **dbt tests on a schedule.** Covers dbt models only, needs an admin or power user and a dbt project.

## Left to the builder

The exact table layout of quality.db, the route names under `/api/quality/`, the UI's form controls and the history's rendering,
and how many rules one run evaluates per query (one query per rule is fine).

## Tests

`scratch/test_quality_checks.py` (throwaway warehouse; every rule kind passing and failing on a real Delta table; ERROR for a missing
column and an unreadable table; a masked viewer and a row-filtered viewer see no values; permissions; the scheduler's due logic; the
job step failing a job; purge on drop) and `scratch/verify_quality_ui.py` (a throwaway studio `qcui` on 8151: add rules, run now,
results and history, the catalog badge, no page errors). Both into `ci/plan.json`.
