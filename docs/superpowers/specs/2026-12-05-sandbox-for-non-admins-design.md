# Notebooks of non-admins run in the sandbox

Date: 2026-12-05. Status: draft for approval.

## Why

A local notebook kernel runs in the studio container under its own uid (`web/kernel_isolation.py`). It cannot read keys
any more, but it is in the data group (20000), so it can read and write the files of every table in every catalog. That
ignores catalog grants, table grants and row filters. Today every user no masking policy applies to (admins, power users
and plain users) gets such a kernel. The user wants that closed: "sandbox all users except admins", and "the same
functionality for power users ... in a secure form".

## Goals

- Every account except `admin` runs notebook code (cells and scheduled notebook tasks) in the `notebook-sandbox`
  container, which has no warehouse, no internet, no compute nodes and no Ray.
- Power users and plain users can still do what they do in a notebook today, each through a checked door of the studio,
  with their own rights (user's choice: plain users get the same doors as power users; their grants limit them):
  1. read tables (exists: `POST /api/sandbox/sql`);
  2. write tables: SQL (`INSERT`, `MERGE`, `CREATE TABLE AS`, `UPDATE`, `DELETE`, `DROP`) and DataFrame writes
     (`df.write.saveAsTable`, `mode("append"|"overwrite")`);
  3. MLflow: runs, params, metrics, artifacts, models, registry, `load_model` (the J1 routes);
  4. volume files: list, read, write, delete under `/Volumes/<catalog>/<schema>/<volume>/...` (`dbutils.fs`,
     `spark.read.csv/parquet/json('/Volumes/...')`, `open`-like helpers the shim provides);
  5. scheduled notebook tasks of jobs, run as the job's owner.
- Every door re-resolves the user per call (disabled account, changed grant, new policy apply at once) and refuses with a
  message the cell shows.

## Non-goals

- Admins: unchanged (local kernel, full file access).
- A container per user or per kernel (approach C, rejected).
- Direct file access of any kind from the sandbox (`open()` of a table path, duckrun, delta-rs on paths).
- `%run` of other notebooks / Shared helpers, `%pip install` (the sandbox has no internet), Spark-only APIs the shim does
  not emulate today.
- Time travel or table history from the sandbox (can come later through the SQL door if the SQL editor allows it).

## Anti-goals (would make this a failure even if it works)

- A route the sandbox can reach without a token bound to a user, or a token accepted outside the routes it is for.
- A write that skips the SQL editor's checks (`enforce_sql_permissions` WRITE, governance, tag propagation, lineage,
  history).
- Masked or filtered data written back where someone with wider rights reads it as if it were the source (see
  "Tags on DataFrame writes").
- Admin notebooks breaking, or a power user's kernel silently staying local after the change.
- Errors swallowed into empty results (the J1 lesson).

## Approaches considered

- **A. Grow the existing sandbox (chosen by the user).** Keep the separate container; add doors under `/api/sandbox/`
  (and the MLflow routes), all with the user-bound token. The wall exists and was tested; the work is the doors.
- B. Keep local kernels and drop their data group. Less work, but kernels stay inside the studio container next to the
  compute nodes, Ray (no login), the controller and the internet; a weaker wall.
- C. A fresh container per user/kernel. Strongest, but needs the Docker socket or the controller to create containers
  (the studio must never hold the socket), slow starts, heavy on the VPS.

## Design

### 1. Who runs where (`web/notebook_access.py`)

- `execution_route(user)`: role `admin` and not a masking subject = `local`; everyone else = `sandbox` when the sandbox
  is available, else None (cannot run, fail closed, with a message naming the notebook-sandbox service).
- Roles other than admin, power_user and user (`release_approver`, `external`) cannot run notebooks at all (unchanged in
  effect: the token's account check refuses them; now the route says so up front).
- `GOVERNANCE_NOTEBOOK_EXECUTION` keeps `all` (everyone local, old behaviour, logged as a warning at start) and `exempt`;
  the default changes from `sandbox` (masking subjects only) to `admin_local` (this design). `sandbox` stays a valid
  value with its old meaning, for a deployment that wants it. (Claude's call: a new name rather than silently changing
  what `sandbox` means.)
- The route is checked at EVERY cell run, not only at kernel start: a kernel whose route no longer matches (role changed,
  policy added) is shut down and the cell answers "the kernel was restarted in the sandbox / locally, run it again".
  Today a running kernel keeps its route. (Claude's call.)
- The UI shows where a notebook runs (a small "sandbox" badge on the kernel status), so a power user knows why `open()`
  of a table path fails.

### 2. One token, a fixed list of routes

- The sandbox kernel already gets a user-bound token (`sandbox_client.mint_kernel_token`, file `DKW_TOKEN_FILE`). It is
  accepted on `/api/sandbox/*` and, through `kernel_api_token.user_for`-style resolution, on `/api/2.0/mlflow/*`. No
  other route. The middleware in app.py that confines sandbox peers to `/api/sandbox/*` adds exactly `/api/2.0/mlflow/`.
- Each call re-resolves the account (active, not deleted, role in admin/power_user/user, not expired), as the J1 token
  does.

### 3. Writing tables

- **SQL:** `POST /api/sandbox/sql` accepts statements that write. It runs them through the same core as the SQL editor
  (`execute_sql`): `enforce_sql_permissions` (WRITE on the target, READ on sources), `govern_sql`, table DDL through
  duckrun (`sql_kind`), `_purge_tables_dropped_by`, `gateway.propagate_tags`, lineage with `recorded_by`, history with
  client `NOTEBOOK_SANDBOX`. The builder extracts a synchronous core from the `execute_sql` route that both call, rather
  than copying its steps. `ai_query` LLM calls stay SQL-editor only (refused here, as today for kernels).
- The shim sends a write statement to the studio when every table it names is a warehouse table; a write that names a
  local DataFrame / temp view goes the DataFrame way below. A statement that mixes is refused with a message.
- **DataFrame writes:** `POST /api/sandbox/tables/write` with an Arrow stream body and `{catalog, schema, table, mode}`
  (`append` | `overwrite` | `error_if_exists`). The studio checks WRITE like a `CREATE TABLE AS` / `INSERT` on that
  target, writes the Delta table with duckrun, records history (no lineage: the studio cannot tell which of the tables read fed the DataFrame; accepted by the user
  2026-12-05), and refuses
  bodies over `SANDBOX_WRITE_MAX_MB` (default 512; checked from Content-Length and while streaming).
- **Tags on DataFrame writes** (Claude's call, the user should check this one): the rows came through the SQL door, so
  they are already masked and filtered for this user; nothing unmasked can be written. But a user no policy applies to
  can read a tagged column and write it into an untagged table. Rule: the studio remembers, per kernel token (owner +
  notebook), which warehouse tables that kernel read since it started; a DataFrame write gets, for each target column,
  the column tags of every same-named column in those tables, plus their table-level tags. Over-tagging is the safe side.
  The cell output says which tags were copied.

### 4. MLflow

- The sandbox kernel gets the mlflow shim (`web/mlflow_shim.py`) in API mode, `DKW_KERNEL_API_URL` = the gateway URL.
  The worker mounts `web/mlflow_shim.py` read-only like `notebook_runner.py`, and `sandbox/shim.py` installs it as
  `mlflow`. Artifacts and models go as bytes to the J1 upload route; `load_model` downloads through the API. Models are
  never unpickled in the studio (unchanged); a kernel may unpickle its own downloads inside its own uid, as today.

### 5. Volume files

- New routes `GET /api/sandbox/files/list`, `GET /api/sandbox/files/read`, `PUT /api/sandbox/files/write`,
  `DELETE /api/sandbox/files/delete`, each with a `/Volumes/<catalog>/<schema>/<volume>/<path>` path, going through
  `_volume_for`'s rules (registered volume, catalog READ to look, WRITE to change; delete keeps its admin/power_user
  check) and `volumes.open_volume_dir` / `clean_component` (O_NOFOLLOW, no links, no hidden names). Reads are capped at
  `SANDBOX_FILE_MAX_MB` (default 512), writes at `VOLUME_UPLOAD_MAX_MB`; writes stream to a `.upload-*.part` file and
  rename, 409 on an existing name unless `overwrite`.
- The shim's `dbutils.fs` (`ls`, `head`, `cp` within volumes and between a volume and the kernel's own home, `put`,
  `rm`) and `spark.read.<format>('/Volumes/...')` (download to the kernel's temp dir, read locally) use them. Any path
  outside `/Volumes/` is refused with a message naming the rule.

### 6. Scheduled notebook tasks

- `workflow.py`'s notebook task: when the owner's route is `sandbox`, the studio runs the notebook through a
  `RemoteKernelSession` keyed by (owner, job run, task): the parameters cell first (Papermill's injected cell, same
  values, same injection guard), then each code cell in order, stopping at the first error; the outputs are written to
  the run's output notebook like Papermill's. Task timeout = the job's. The kernel is shut down at the end.
  `deny_if_subject` for notebook tasks goes (the sandbox covers masking subjects too).
- Admin-owned jobs keep Papermill locally.

### 7. What changes for users

- Any power user / user notebook that reads table files by path, uses duckrun or delta-rs directly, or `dbutils` on
  warehouse paths stops working; the error says to use `spark.table` / `spark.sql` / `/Volumes/...`. The release note
  and the deploy doc say so. Claude checks the notebooks on the VPS of non-admins before the update and lists the ones
  that would break.
- Data pulled into the kernel is capped at `DKW_MAX_ROWS` (1,000,000) per table; memory is the sandbox's 4 GB.

## Testing

- `scratch/test_notebook_sandbox.py` grows: a power user's and a plain user's kernel land in the sandbox, admin's stays
  local; a role change moves a kernel; SQL writes allowed / refused by grants; DataFrame write + tags copied; MLflow run,
  model, registration, `load_model` from the sandbox; volume list/read/write/delete allowed and refused (other catalog,
  `..`, a link, hidden name, size caps); a token used on any other route = 401/403; a disabled account mid-session.
- `scratch/test_job_access.py` / workflow tests: a power user's notebook task runs in the sandbox, its output notebook
  is written, a failing cell fails the task.
- Hand test on the VPS (ledger) after the update.

## Left to the builder

- Exact shape of the Arrow write request and how `saveAsTable` options map onto it.
- The table layout of the per-kernel "tables read" set. It must survive a studio restart (sandbox kernels live in their
  own container and outlive it), so it goes in a small SQLite table in `.metadata`, keyed by (owner, notebook or job
  run), cleared when that kernel is shut down.
- Splitting the work into tasks in the order: routing, SQL writes, DataFrame writes, MLflow, volume files, jobs.
