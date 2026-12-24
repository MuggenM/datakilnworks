# Quality checks while loading — design

Roadmap item 5 (`proposals/feature-roadmap-2026-12.md`, section 3.5). Approved by the user 2026-12-25 ("yes, run with it").

## Intent

The quality rules a table already has (its *Quality* tab, `web/quality.py`) only judge data after it landed, on a schedule. Bad rows
from a supplier or a feed are then already in a table people read. Row-level rules should also judge data **while a file ingestion
pipeline loads it**, before anything is written, with a per-rule choice of what happens to rows that fail.

## Goals

- Each row-level rule (`not_null`, `range`, `accepted_values`, `custom`) gets a setting **When loading**: `off` (default, today's
  behaviour), `warn`, `skip`, `stop`.
  - **warn:** the rows land; the file's history and the load check record how many failed.
  - **skip:** failing rows go to `<target>_rejected` (same catalog and schema), with the target's columns plus `_source_file`,
    `_loaded_at` and `_failed_rules` (the descriptions of the rules the row failed, as text); the good rows land.
  - **stop:** nothing from the file is written; the file is quarantined with the reason, like an unreadable file today.
- A rule that cannot be checked on the data (its column is missing from the file, the condition fails on the data) counts as failed
  for every row: under `stop` it stops the load, under `skip` every row is rejected, under `warn` it is reported.
- Results: the pipeline's file history gets rows loaded / skipped / warned; the Quality tab's run history gets a run marked as a
  load check (`triggered_by = "load:<pipeline name>"`) with each rule's failing row count.
- `<target>_rejected` gets the target's table-level tags and, per column, the same-named column's tags before its first write, so a
  masked or row-filtered target never has an open copy of its rows beside it.

## Non-goals

- Kafka streams, job SQL tasks and job ingest tasks (checking an `INSERT ... SELECT` means rewriting user SQL: a separate job).
- Table-level rules (`row_count`, `unique`, `freshness`) at load time: they need the whole table and stay with the scheduled checks.
- Repairing values, or reloading rejected rows automatically.

## Anti-goals

- A load check that quietly passes when it could not run.
- Rejected rows readable by people who could not read them in the target.
- A pipeline that floods the table's run history (500 runs kept) with one passing run per file.

## Approaches

1. **Check each batch in the load's own stream (chosen).** The pipeline already streams the file batch by batch into one Delta
   commit; each batch is checked by a small DuckDB query on that batch (the same rule SQL fragments the scheduled checks use, as
   per-row boolean expressions), failing rows split off, the rest passes on. One read of the file, memory bounded as today, `stop`
   aborts before the commit.
2. *Load first, then check and delete* — bad rows are visible between the commit and the delete, and `stop` cannot undo a commit
   cleanly: refused.
3. *Read the file twice (check pass, then load pass)* — doubles the I/O for big files and can disagree with a remote object that
   changed in between: refused.

## Calls made by Claude (correct in review)

- The incoming batch is the file's raw data, not a read through governance, so masks and row filters do not apply to the check
  (the design sketch mentioned "a masked column"; that case does not arise here). Governance applies to `<target>_rejected` via tags.
- A load check run is recorded in the run history only when some rule failed or could not run; a clean file shows only in the
  pipeline's file history. Load runs do not change the table's state dot (that dot is about what the table holds).
- `skip` with `merge` ingest mode: rejected rows are appended to `<target>_rejected` (never merged); good rows merge as today.
- When several rules with different settings fail on one row, the strictest wins: stop > skip > warn.
- Rules are read once per file (a rule edited mid-file applies from the next file).

## Left to the builder

The exact rule-to-expression mapping (reuse `quality.py`'s condition checks), the history columns, the UI control (a select per rule
on the Quality tab, shown only for row-level kinds), tests (`scratch/test_quality_load_checks.py`, the Quality tab's browser test).
