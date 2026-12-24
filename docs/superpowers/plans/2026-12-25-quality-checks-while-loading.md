# Quality Checks While Loading Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a table's row-level quality rules can judge each batch a file ingestion pipeline loads, and warn, skip the bad rows into
`<target>_rejected`, or stop the load.

**Architecture:** `web/quality.py` stores a per-rule `on_load` setting and turns a row-level rule into a per-row "fails" expression;
a new `web/quality_load.py` checks one Arrow batch with DuckDB and splits it; `web/autoloader.py`'s `process_single_file` runs every
batch through it inside its existing stream, stops by raising inside the stream (the existing quarantine path), stages rejected rows
in a temp Arrow file and writes them after the main commit.

**Tech Stack:** Python, DuckDB (in-memory, per file), pyarrow, delta-rs (`write_deltalake` with `predicate`), Alpine.js UI.

**Spec:** `docs/superpowers/specs/2026-12-25-quality-checks-while-loading-design.md`

## Global Constraints

- `on_load` values: `off` (default), `warn`, `skip`, `stop`; only for kinds `not_null`, `range`, `accepted_values`, `custom`.
- Strictest wins on a row: stop > skip > warn.
- A rule that cannot be checked counts as failed for every row of the batch.
- Rejected table: `<target>_rejected`, same catalog and schema, target's columns + `_source_file`, `_source_hash`, `_loaded_at`,
  `_failed_rules`.
- Load runs go into `quality_runs` only when a rule failed or could not run; `triggered_by = "load:<pipeline name>"`; they never change
  `quality_tables.state`.
- Only file ingestion pipelines (`process_single_file`); streams and jobs untouched.
- No "Databricks" in anything shown; times shown ISO (`isoWhen` etc.).

## Rulings in this plan (from the spec's silence)

- `not_null` with `max_pct > 0` is a share of the whole table, not a row property: `on_load` other than `off` is refused for it
  ("a percentage rule cannot judge single rows; set it to 0 % to check while loading").
- Rejected rows are known only after the main stream, so they are staged in a temp Arrow IPC file under
  `.metadata/autoloader_staging/<pipeline id>/` (bounded memory) and written after the main commit with
  `write_deltalake(..., mode="overwrite", predicate="_source_hash = '<hash>'")` (or append when the table is new), so loading the
  same file again replaces its rejected rows instead of duplicating them. If that write fails, the file stays SUCCESS (its good rows
  are committed and cannot be taken back) with `error_message` "the rejected rows could not be saved: <class>", the pipeline's
  `last_error` set, and the load run records it.
- `REJECT_MAX_ROWS` 1,000,000 per file: beyond it the load stops ("more than 1,000,000 rejected rows").

## Review Focus

1. A file whose column a rule names is missing (or renamed) → under `stop` quarantined with the rule named; under `warn` loaded and
   reported — never a silent pass. (Task 2 test `missing_column_*`.)
2. `skip` on a target with masked / row-filtered columns → `<target>_rejected` has the same tags BEFORE its first row is written.
   (Task 3 test `rejected_tags_before_write`.)
3. The same file loaded twice (checkpoint reset) → rejected rows not duplicated. (Task 3 test `reload_no_duplicate_rejects`.)
4. A rule edited to `off` → the next file is not checked at all (no load run recorded). (Task 3 test `off_means_unchecked`.)
5. A `custom` condition that errors on the data (e.g. a cast of text) → counts as failed, not as a crash of the cycle. (Task 2 test
   `custom_error_counts_failed`.)

---

### Task 1: Rule setting and per-row expressions (`web/quality.py`)

**Files:**
- Modify: `web/quality.py`
- Test: `scratch/test_quality_load_checks.py` (new; section 1)

**Interfaces:**
- Produces: column `quality_rules.on_load TEXT NOT NULL DEFAULT 'off'` (ALTER in `init_quality_db`); `LOAD_KINDS = ("not_null",
  "range", "accepted_values", "custom")`; `LOAD_ACTIONS = ("off", "warn", "skip", "stop")`; `clean_rule` returns `on_load` too and
  `add_rule` / `update_rule` store it; rule dicts (`_row_rule`) carry `on_load`;
  `load_rules(ref: str) -> List[Dict]` (rules with `on_load != 'off'`); `row_fails_sql(rule: Dict, types: Dict[str, str]) -> str`
  (a DuckDB boolean expression, true when THIS row fails; NULL counts as false except for `not_null`; quotes columns with `quote`;
  same number comparison for `accepted_values` as `_measure`; `custom` = `NOT coalesce((<condition>), false)`);
  `record_load_run(ref: str, pipeline_name: str, results: List[Dict]) -> Optional[str]` (results = `{rule_id, status:
  PASS|FAIL|ERROR, value: failing rows, message}`; inserts a run only when some status is not PASS; does not touch
  `quality_tables.state`; prunes like `run_table`).

- [ ] **Step 1: Write the failing test** (`scratch/test_quality_load_checks.py`, throwaway warehouse like `test_quality_checks.py`):
  - `clean_rule({"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "skip"}, cols)["on_load"] == "skip"`;
    default `"off"`; `"later"` refused; `on_load: "stop"` on `row_count` / `unique` / `freshness` refused; on `not_null` with
    `max_pct: 5` refused with "percentage".
  - `add_rule(...)` then `list_rules(ref)[0]["on_load"] == "skip"`; `update_rule(..., on_load="off")` then `load_rules(ref) == []`.
  - `row_fails_sql` evaluated with DuckDB on `VALUES (1,'a'),(-1,'b'),(NULL,'c')`: range min 0 fails only row 2; not_null fails
    only row 3; accepted_values ['a','c'] on the text column fails row 2; on a DOUBLE column ['1'] accepts 1.0; custom `amount > 0`
    fails rows 2 and 3.
  - `record_load_run(ref, "p1", [all PASS])` returns None and adds no run; with one FAIL it adds a run with `triggered_by ==
    "load:p1"` and the table's `state` is unchanged.
- [ ] **Step 2: Run, expect FAIL** — `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh quality_load_checks`:
  `AttributeError` / `[FAIL]` on `on_load`.
- [ ] **Step 3: Implement** the Interfaces above in `web/quality.py`.
- [ ] **Step 4: Run, expect section 1 PASS**; also `ci/run_test.sh quality_checks` still passes.
- [ ] **Step 5: Commit** `feat(quality): a when-loading setting per row-level rule`.

### Task 2: Checking one batch (`web/quality_load.py`)

**Files:**
- Create: `web/quality_load.py`
- Test: `scratch/test_quality_load_checks.py` (section 2)

**Interfaces:**
- Consumes: `quality.load_rules`, `quality.row_fails_sql`, `quality.describe_rule`.
- Produces: `class LoadStopped(Exception)` (message names the rule text and failing row count);
  `class BatchCheck` with `__init__(self, rules: List[Dict], types: Dict[str, str])`,
  `check(self, batch: pa.RecordBatch) -> Tuple[Optional[pa.RecordBatch], Optional[pa.RecordBatch]]` (good rows, rejected rows with
  `_failed_rules` = '; '-joined rule texts; raises `LoadStopped` when a `stop` rule fails on any row), and `results(self) -> List[Dict]`
  (per rule: status, failing row count summed over batches, message). One in-memory DuckDB connection per `BatchCheck`; the batch is
  registered as a view; a rule whose expression errors (missing column, conversion error) is ERROR and fails every row of that batch;
  `types` = the batch's own column types (Arrow -> DuckDB names) so a missing column is detected from the batch, not the target.

- [ ] **Step 1: Write the failing test** (section 2): with rules warn(range amount min 0), skip(not_null name), stop(custom
  `qty < 100`) on a batch of 5 rows: good/rejected split right, rejected `_failed_rules` names "name is never empty"; a row failing
  only the warn rule is in good; a row with `qty = 100` raises `LoadStopped` mentioning `qty < 100`; `results()` counts per rule
  over two batches; `missing_column_stop` (rule on `price`, batch without it, action stop) raises LoadStopped naming the rule;
  `missing_column_warn` keeps all rows and reports ERROR; `custom_error_counts_failed` (`CAST(name AS INTEGER) > 0` on text) with
  skip rejects every row, ERROR in results.
- [ ] **Step 2: Run, expect FAIL** (`ModuleNotFoundError: web.quality_load`).
- [ ] **Step 3: Implement** `web/quality_load.py` as in Interfaces.
- [ ] **Step 4: Run, expect sections 1–2 PASS.**
- [ ] **Step 5: Commit** `feat(quality): check an incoming batch against the load rules`.

### Task 3: In the file ingestion pipeline (`web/autoloader.py`)

**Files:**
- Modify: `web/autoloader.py`, `web/governance/ALLOWLIST.md` (only if the coverage lint asks for the new DuckDB site)
- Test: `scratch/test_quality_load_checks.py` (section 3)

**Interfaces:**
- Consumes: `quality.load_rules`, `quality.record_load_run`, `quality_load.BatchCheck`, `LoadStopped`.
- Produces: `autoloader_file_history.rows_skipped INTEGER DEFAULT 0`, `rows_warned INTEGER DEFAULT 0` (ALTER in
  `init_autoloader_db`); `get_pipeline_history` returns them; `process_single_file` result gains `rows_skipped`, `rows_warned`.

- [ ] **Step 1: Write the failing test** (section 3; a real pipeline on a local volume, like `test_autoloader_links.py`): CSV with 4
  rows into `warehouse.dbo.orders`:
  - skip rule: target has 3 rows, `warehouse.dbo.orders_rejected` has 1 row with `_source_file`, `_failed_rules`; history row
    `rows_ingested == 3, rows_skipped == 1`; one load run with `triggered_by == "load:<name>"`.
  - warn rule: target gets all 4, `rows_warned == 1`.
  - stop rule: target unchanged, file status `QUARANTINED`, error names the rule; the next cycle does not retry it.
  - `off_means_unchecked`: rule set to off, new file with a bad row lands whole, no new load run.
  - `rejected_tags_before_write`: target column `email` tagged `pii=yes` and table tag `class=x` before the first skip; after it,
    `orders_rejected.email` has `pii=yes` and the table `class=x` (via `tags.list_assignments`).
  - `reload_no_duplicate_rejects`: reset checkpoints, run again: rejected still 1 row.
  - a clean file with load rules: no load run added.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** in `process_single_file`: read `quality.load_rules("<catalog>.<schema>.<table>")` once; when non-empty
  wrap `_batches()` so each (rescued) batch goes through `BatchCheck.check`; good rows yield on, rejected rows go to a
  `pa.ipc.new_file` writer in the staging folder (counting toward `REJECT_MAX_ROWS`); `LoadStopped` raised inside the stream is
  stored in `read_state["error"]` so the existing quarantine path handles it; after the main commit copy tags (table-level + same-named
  columns, `actor="autoloader"`, `source="propagated"`) onto `<target>_rejected` and then write it per the Rulings; count
  `rows_skipped` / `rows_warned` (rows of the batch failing only warn rules) into the history; call `record_load_run`; remove the
  staging file in `finally`. Error texts never include row values.
- [ ] **Step 4: Run, expect sections 1–3 PASS**; also `ci/run_test.sh autoloader_links`, `autoloader_watch`, `quality_checks` and
  `python3 scratch/test_governance_coverage.py` pass.
- [ ] **Step 5: Commit** `feat(ingestion): quality rules checked while a file loads`.

### Task 4: Screens, docs, CI

**Files:**
- Modify: `web/quality.py` (routes pass `on_load` through, nothing else), `web/templates/index.html`, `scratch/verify_quality_ui.py`,
  `ci/plan.json`, `README.md`, `docs/index.html`, `CLAUDE.md`, `FEATURE_COMPARISON.md`, `proposals/feature-roadmap-2026-12.md`

**Interfaces:**
- Consumes: rule dicts with `on_load`; history rows with `rows_skipped`, `rows_warned`.

- [ ] **Step 1: Write the failing browser check** in `scratch/verify_quality_ui.py`: the add form has a `qc-on-load` select (shown
  only for the four row-level kinds); a rule added with "Skip bad rows" shows a `qc-on-load-badge` "while loading: skip"; the
  pipeline's file history (ingestion view) shows a `history-skipped` cell with the count after a load with one bad row.
- [ ] **Step 2: Run, expect FAIL** — `timeout 900 env DOCKER_NETWORK=datakilnworks_default /usr/bin/python3 scratch/verify_quality_ui.py`.
- [ ] **Step 3: Implement** the select (`qc.form.on_load`, options Off / Warn / Skip bad rows / Stop the load), sent by
  `addQualityRule`; a badge per rule; a per-rule select for managers to change it (PUT the rule with its own settings + new
  `on_load`); "Skipped" and "Warned" columns in the file history table.
- [ ] **Step 4: Run, expect PASS**; add `quality_load_checks` to `ci/plan.json` after `quality_checks`.
- [ ] **Step 5: Docs** — README and manual (Quality section: the setting, the rejected table and its tags, stop = quarantine,
  only file ingestion), CLAUDE.md (data quality bullet), FEATURE_COMPARISON.md (pipeline expectations row), roadmap item 5 done.
- [ ] **Step 6: Commit** `feat(ui): when-loading setting on the Quality tab` and `docs: quality checks while loading`; push.
