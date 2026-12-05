# Notebooks of non-admins in the sandbox: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every account except `admin` runs notebook code in the `notebook-sandbox` container, and keeps table writes,
MLflow, volume files and scheduled notebook tasks through checked studio routes.

**Architecture:** Routing in `web/notebook_access.py` sends non-admins to the existing `RemoteKernelSession`. New doors
live under `/api/sandbox/` (one router per concern) and reuse the SQL editor's core, the volume helpers and the J1 MLflow
routes; the sandbox shim (`sandbox/shim.py`) gets the client side of each door.

**Tech Stack:** FastAPI, DuckDB/duckrun, deltalake, pyarrow (Arrow IPC streams), IPython kernels, Papermill's translator.

**Spec:** `docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md`

## Global Constraints

- Only role `admin` (and not a masking subject) runs locally; `release_approver` / `external` cannot run notebooks.
- `GOVERNANCE_NOTEBOOK_EXECUTION`: new default `admin_local`; `sandbox` keeps its old meaning (masking subjects only);
  `all` and `exempt` unchanged; `all` logs a warning at start.
- No fallback to a local kernel when the sandbox is down: fail closed with a message naming the notebook-sandbox service.
- The sandbox token is accepted only on `/api/sandbox/*`; the J1 kernel API token only on `/api/2.0/mlflow/*`. The
  `_sandbox_isolation` middleware lets sandbox peers reach exactly those two prefixes.
- Every door re-resolves the account per call (active, not deleted, role in admin/power_user/user, not expired).
- `SANDBOX_WRITE_MAX_MB` default 512 (DataFrame writes); `SANDBOX_FILE_MAX_MB` default 512 (file reads); file writes use
  `VOLUME_UPLOAD_MAX_MB`; pulls keep `DKW_MAX_ROWS` 1,000,000.
- Errors reach the cell as exceptions with the studio's message; never an empty result.
- History client label for everything from the sandbox: `NOTEBOOK_SANDBOX`.
- Commits: Conventional Commits, on `development`, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Two notebooks of the same user open at once: tokens and the "tables read" set are per user, so both must keep working
   and a write must still get every tag either notebook could have read (Task 3 test `two_notebooks_tags`).
2. A role change while a kernel is busy: the next cell moves the kernel, nothing of the old kernel keeps a token that
   works on the other side (Task 1 test `role_change_moves_kernel`).
3. A DataFrame write to a table the user may read but not write, and to a catalog they cannot see: 403 with the
   editor's message, nothing written (Task 3 test `df_write_refused`).
4. A volume path with `..`, a hidden name, a link planted by the kernel itself, or another catalog's volume (Task 5
   test `volume_paths_refused`).
5. A scheduled notebook task whose first cell fails, and one that exceeds its timeout: the task fails with the cell's
   error / a timeout, the sandbox kernel is gone afterwards (Task 6 tests `job_cell_error`, `job_timeout`).

## Rulings made while planning (from reading the code)

- The sandbox writes one token file per uid (`sandbox/worker.py` `write_token`), so the studio cannot tell which notebook
  sent a request. The "tables read" set is therefore keyed by **owner only** (spec: owner + notebook). Costs: more tags
  copied than needed (safe side); cleared only when that user has no live sandbox kernel.
- Two tokens, not one: the sandbox SQL token stays; MLflow uses the J1 kernel API token, which the worker writes to the
  kernel's home as `.dkw_api_token`. Same security (each limited to its routes), no change to the MLflow shim.
- DataFrame writes go to local catalogs only in this version; an S3-mount target is refused with a message.
- `scratch/test_notebook_sandbox.py` needs a sandbox + studio container pair whose start script was never tracked.
  Task 0 adds a tracked one; the new tests use it too. CI does not run the pair (its jobs are one container each); a CI
  job for it is out of scope.

---

### Task 0: A tracked runner for the sandbox tests

**Files:**
- Create: `scratch/sandbox_pair.sh`
- Modify: `scratch/test_notebook_sandbox.py` (docstring only: how to run it)

**Interfaces:**
- Produces: `scratch/sandbox_pair.sh <test file>` runs that file inside a throwaway studio container paired with a
  throwaway sandbox container; exit code = the test's.

- [ ] **Step 1: Write `scratch/sandbox_pair.sh`.** Containers `sbxt_studio` and `sbxt_sandbox`, internal network
  `sbxt_net`, shared volume `sbxt_secret` for the worker token, a throwaway warehouse dir with `.throwaway`, the same
  sandbox flags as `docker-compose.yml` (read_only, cap_drop ALL + its cap_add, tmpfs `/root` `/tmp`, mounts of
  `./sandbox`, `./web/notebook_runner.py`), image `localspark-lakehouse-notebook`. The studio container also joins
  `${DOCKER_NETWORK:-datakilnworks_default}` (DuckDB's delta extension download) and mounts `./web`, `./config`,
  `./scratch` read-only. Env for the studio: `NOTEBOOK_SANDBOX_URL` / `SANDBOX_*` exactly as compose passes them.
  `set -euo pipefail`, a `trap` that removes both containers, the network and the volume.
- [ ] **Step 2: Run the existing test through it.**
  Run: `scratch/sandbox_pair.sh scratch/test_notebook_sandbox.py`
  Expected: every line `[PASS]`, exit 0. Any FAIL here is a pre-existing problem: record it in the ledger before Task 1.
- [ ] **Step 3: Commit** `test(sandbox): tracked runner for the sandbox + studio pair`.

### Task 1: Non-admins run in the sandbox

**Files:**
- Modify: `web/notebook_access.py`, `web/notebook_runner.py` (session lookup), `web/app.py` (`/api/notebooks/access`
  answer, start-up warning for `all`), `web/templates/index.html` (badge), `docker-compose.yml` (default value comment)
- Create: `scratch/test_sandbox_doors.py` (grows in every task; same structure as `test_notebook_sandbox.py`: `check()`,
  `Client`, `start_studio()`, sections per task)

**Interfaces:**
- Produces: `notebook_access.MODES = ("admin_local", "sandbox", "exempt", "all")`; `execution_mode()` default
  `"admin_local"`; `execution_route(user) -> Optional[str]` (`"local"` | `"sandbox"` | None);
  `notebook_access.may_run_notebooks(user) -> bool` (role in admin/power_user/user).
- Produces: in `notebook_runner`, the session getter compares the existing session's class with the current route on
  every execute; on a mismatch it shuts the session down, creates the right one and returns the cell answer
  `{"status": "error", ... "ename": "KernelMoved", "evalue": "The kernel was restarted in the <sandbox|studio>: run the cell again."}`.

- [ ] **Step 1: Write the failing tests** in `scratch/test_sandbox_doors.py`, section `routing`:
  - `power_user_sandboxed`: `lead_engineer` (power_user) running `import os; print(os.getuid())` gets a uid from the
    sandbox (the access endpoint says `sandboxed: true`), `os.path.exists("/workspace/warehouse/hr")` is False.
  - `plain_user_sandboxed`: same for `analyst_bob` (user, no policy applies).
  - `admin_local`: admin's cell sees `/workspace/warehouse/hr`.
  - `approver_refused`: a `release_approver` gets the not-allowed answer, no kernel.
  - `role_change_moves_kernel`: admin's kernel exists; `auth.update_user` makes a second admin `power_user`; the next
    cell answers `KernelMoved`; the cell after that runs in the sandbox.
  - `sandbox_down_fails_closed`: with `NOTEBOOK_SANDBOX_URL` pointing at `http://127.0.0.1:9` (restart the studio
    process for this one), a power user's cell is refused with the message naming `notebook-sandbox`.
  - `mode_sandbox_old_meaning`: with `GOVERNANCE_NOTEBOOK_EXECUTION=sandbox`, a power user no policy applies to runs locally.
- [ ] **Step 2: Run** `scratch/sandbox_pair.sh scratch/test_sandbox_doors.py`. Expected: the routing checks FAIL
  (power user / plain user still local; no KernelMoved).
- [ ] **Step 3: Implement** the interfaces above. The access endpoint keeps its fields and adds `route`. The UI shows a
  small "sandbox" badge next to the kernel status when `route == "sandbox"` (Alpine `x-show`, no inline handler).
  `test_notebook_sandbox.py`'s section 1 expects exempt non-admins local: change those checks to the new rule.
- [ ] **Step 4: Run** both `scratch/sandbox_pair.sh scratch/test_sandbox_doors.py` and
  `scratch/sandbox_pair.sh scratch/test_notebook_sandbox.py`. Expected: all PASS.
- [ ] **Step 5: Commit** `feat(notebooks): non-admins run in the notebook sandbox`.

### Task 2: SQL writes from the sandbox, and the "tables read" record

**Files:**
- Modify: `web/app.py` (extract the body of `execute_sql`), `web/sandbox_gateway.py`, `sandbox/shim.py`, `web/init.py`
- Create: `web/sandbox_reads.py`

**Interfaces:**
- Produces: `app.run_sql_as(payload: QueryRequest, user: dict, client: str = "SQL_EDITOR") -> dict` (async): the whole
  current body of `execute_sql` after `resolve_principal`, with every `client="SQL_EDITOR"` / `client="sql_editor"`
  replaced by the parameter (lower-cased for `govern_sql`). `execute_sql` = resolve principal + `await run_sql_as(...)`.
  With `client != "SQL_EDITOR"` a statement that calls the LLM (`ai_sql.detect_llm_use`) is refused: `ai_query` with an
  LLM stays SQL-editor only (spec 3).
- Produces: `sandbox_reads.init_sandbox_reads_db()`, `record(owner: str, tables: Iterable[str]) -> None`
  (`catalog.schema.table` strings, lower-case), `tables_for(owner: str) -> List[str]`, `clear(owner: str) -> None`.
  SQLite file `.metadata/sandbox_reads.db`; init added to `web/init.py` `_database_steps()`.
- Produces: `POST /api/sandbox/sql` accepts a statement that is not a plain query (`permissions._plain_query` false):
  it runs `await run_sql_as(QueryRequest(query=sql, catalog="warehouse"), user, client="NOTEBOOK_SANDBOX")` and answers
  an Arrow stream with columns `rows_affected` (int64) and `message` (string), status 400/403 with the editor's error
  when `success` is false. Reads keep the current `_run` path and call `sandbox_reads.record(owner, gov.tables)`.
- Produces: `RemoteKernelSession.shutdown()` calls `sandbox_reads.clear(owner)` when no other sandbox session of that
  owner is registered in `notebook_runner`.

- [ ] **Step 1: Write the failing tests**, section `sql_writes`:
  - `ctas_allowed`: `lead_engineer` (WRITE on `warehouse`) runs
    `spark.sql("create table hr.emp_copy as select id, email from hr.employees")`; the SQL editor (as admin) reads 3 rows;
    `email` of `hr.emp_copy` carries tag `pii` (propagation); the history has the statement with client `NOTEBOOK_SANDBOX`.
  - `insert_refused`: `analyst_bob` with only READ on a second catalog `sales` (create it, grant READ) runs
    `insert into sales.dbo.t select 1` -> the cell shows a 403 with the editor's text; the table is unchanged.
  - `drop_purges`: `lead_engineer` drops `hr.emp_copy`; the folder is gone (`_purge_tables_dropped_by`).
  - `sbx_no_llm`: `lead_engineer` (power user) running `select ai_query('m', 'hi')` with `m` in `ai_query_models` -> refused,
    no LLM call (point `local_openai_base_url` at `http://127.0.0.1:9`; the refusal must come before any connect).
  - `editor_unchanged`: `POST /api/sql/execute` as admin still answers the same shape (`success`, `data`, `columns`).
  - `reads_recorded`: after `lead_engineer` reads `hr.employees`, `sandbox_reads.tables_for("lead_engineer")` contains
    `warehouse.hr.employees`.
- [ ] **Step 2: Run** the test file. Expected: the `sql_writes` checks FAIL (writes refused by `action="READ"`).
- [ ] **Step 3: Implement** the interfaces. In the shim, `_remote` already sends whole statements; a write that names
  only warehouse tables is sent as is; a write naming a local DataFrame or temp view raises
  `RuntimeError("Write to a warehouse table from a DataFrame with df.write.saveAsTable(...)")`.
- [ ] **Step 4: Run** `test_sandbox_doors.py`, `test_notebook_sandbox.py` (the `drop` gating check now expects the
  editor's own refusal or success according to grants: update it to "a plain user without WRITE gets 403"), and in a
  throwaway container `scratch/test_sql_ddl.py` and `scratch/test_api_auth_gate.py` (`ci/run_test.sh sql_ddl`,
  `ci/run_test.sh api_auth_gate`). Expected: all PASS.
- [ ] **Step 5: Commit** `feat(sandbox): SQL writes from sandboxed notebooks through the editor's checks`.

### Task 3: DataFrame writes with tags copied

**Files:**
- Create: `web/sandbox_writes.py`
- Modify: `web/sandbox_gateway.py` (route), `sandbox/shim.py` (`DataFrameWriter.saveAsTable`, `mode`, `insertInto`)

**Interfaces:**
- Consumes: `sandbox_reads.tables_for(owner)`, `tags.effective_tags`, `tags.effective_table_tags`, `tags.set_tag`.
- Produces: `sandbox_writes.write_dataframe(user: dict, catalog: str, schema: str, table: str, mode: str, data: pa.Table) -> dict`
  returning `{"rows": int, "table": "c.s.t", "tags_copied": [{"column": str|None, "tag": str, "value": str}]}`; raises
  `HTTPException` 400 (names, mode, mount target), 403 (permission), 409 (`error_if_exists` on an existing table).
- Produces: `POST /api/sandbox/tables/write?catalog=&schema=&table=&mode=` with an Arrow IPC stream body; 413 over
  `SANDBOX_WRITE_MAX_MB` (from Content-Length before reading, and while reading); JSON answer = the dict above.
- Permission rule: exactly the editor's. Call `enforce_sql_permissions` with the statement the write is equivalent to
  (`CREATE TABLE "c"."s"."t" AS SELECT 1` for a new or overwritten table, `INSERT INTO "c"."s"."t" SELECT 1` for append).
- Writing: through duckrun on its own connection (never the shared studio connection from a worker thread), at the
  location an editor `CREATE TABLE AS` would write; history row (client `NOTEBOOK_SANDBOX`, text
  `-- DataFrame write <mode> c.s.t (<rows> rows)`), lineage edge from `notebook:<owner>` to the table.
- Tags: for each target column, every column tag of a same-named column in `tables_for(owner)`, plus the table-level
  tags of those tables, set with `tags.set_tag` (source `sandbox`) only where missing. The shim prints
  `Tags copied: pii=email on email, ...` when the list is not empty.

- [ ] **Step 1: Write the failing tests**, section `df_writes`:
  - `df_write_append`: `lead_engineer` builds `df = spark.createDataFrame([(4, "Dee")], ["id", "name"])`,
    `df.write.mode("append").saveAsTable("hr.people")` twice -> the editor reads 2 rows.
  - `df_write_overwrite` -> 1 row after overwrite.
  - `df_tags_copied`: after reading `hr.employees`, writing a DataFrame with a column `email` to `hr.mail_list` gives
    `hr.mail_list.email` the tag `pii=email`; the cell output contains `Tags copied`.
  - `two_notebooks_tags`: the read happens in notebook A, the write in notebook B of the same user -> tag still copied.
  - `df_write_refused`: `analyst_bob` writing to `sales.dbo.t` (READ only) -> 403 message in the cell, no folder created;
    writing to a catalog he cannot see -> 403/404, nothing created.
  - `df_write_too_big`: with `SANDBOX_WRITE_MAX_MB=1`, a 2 MB DataFrame -> 413 message.
  - `df_write_bad_names`: table name `../x` and `a"b` -> 400.
- [ ] **Step 2: Run.** Expected: FAIL (`saveAsTable` not available / 404 route).
- [ ] **Step 3: Implement** the interfaces.
- [ ] **Step 4: Run** `test_sandbox_doors.py` and `test_notebook_sandbox.py`. Expected: all PASS.
- [ ] **Step 5: Commit** `feat(sandbox): DataFrame writes from sandboxed notebooks, tags of read tables copied`.

### Task 4: MLflow in the sandbox

**Files:**
- Modify: `web/app.py` (`_sandbox_isolation`: allow `/api/2.0/mlflow/` too), `web/notebook_runner.py`
  (`RemoteKernelSession.execute_code` / `restart` send `api_token`), `sandbox/worker.py` (write it; env), `sandbox/shim.py`
  (install `mlflow`), `docker-compose.yml` (mount `./web/mlflow_shim.py:/opt/runner/mlflow_shim.py:ro`),
  `scratch/sandbox_pair.sh` (same mount)

**Interfaces:**
- Consumes: `kernel_api_token.mint(username, lifetime)`; J1 routes and `mlflow_shim` API mode (`DKW_KERNEL_API_URL`).
- Produces: execute/restart payload field `api_token: str`; the worker writes it to `<home>/.dkw_api_token`, 0600, owned
  by the kernel's uid, through an `O_NOFOLLOW` home fd, temp file + rename (same rules as `kernel_api_token.write_for`).
  Kernel env gains `DKW_KERNEL_API_URL=<gateway url>` and `DKW_MLFLOW_SHIM=/opt/runner/mlflow_shim.py`; the shim loads
  that file as module `mlflow` (`importlib.util.spec_from_file_location`) and puts `mlflow` / `MlflowClient` in the user
  namespace.

- [ ] **Step 1: Write the failing tests**, section `mlflow` (reuse the J1 cell from `scratch/test_kernel_mlflow.py`):
  - `sbx_mlflow_run`: `lead_engineer` logs params, metrics and an sklearn model with `registered_model_name="sbx_model"`;
    the studio's experiments DB has the run owned by `lead_engineer` and the model version.
  - `sbx_load_model`: `mlflow.pyfunc.load_model("models:/sbx_model/1").predict(...)` in the sandbox returns a prediction.
  - `sbx_mlflow_refused`: `analyst_bob` uploading an artifact to `lead_engineer`'s run -> exception with 403 text.
  - `sbx_token_scope`: the `.dkw_api_token` used on `/api/workspace/tree` and `/api/sandbox/sql` -> 401/403; the sandbox
    token used on `/api/2.0/mlflow/experiments/list` -> 401; a sandbox peer without a token on the MLflow route -> 401.
  - `sbx_token_link`: a kernel that replaces `~/.dkw_api_token` by a link to `/etc/passwd` -> the next cell's write does
    not follow it (the link is replaced or the token is not written), `/etc/passwd` unchanged.
- [ ] **Step 2: Run.** Expected: FAIL (`mlflow` not defined / 403 from the middleware).
- [ ] **Step 3: Implement** the interfaces.
- [ ] **Step 4: Run** `test_sandbox_doors.py`, `test_notebook_sandbox.py` (its "every route but /api/sandbox/* is 403"
  check: now also expect the MLflow prefix to answer 401 without a token, not 403) and `scratch/test_kernel_mlflow.py`
  (command in its docstring). Expected: all PASS.
- [ ] **Step 5: Commit** `feat(sandbox): mlflow in sandboxed notebooks through the kernel API token`.

### Task 5: Volume files

**Files:**
- Create: `web/sandbox_files.py` (router `/api/sandbox/files`)
- Modify: `web/app.py` (include the router; reuse `_volume_for`'s checks: move them to a function both use if they are
  route-local), `sandbox/shim.py` (`dbutils.fs`, `spark.read.<csv|parquet|json>` on `/Volumes/...`)

**Interfaces:**
- Produces routes (sandbox token; path = `/Volumes/<catalog>/<schema>/<volume>/<rel>`):
  `GET /list?path=` -> `[{"name", "is_dir", "size", "modified"}]`; `GET /read?path=` -> bytes (413 over
  `SANDBOX_FILE_MAX_MB`); `PUT /write?path=&overwrite=false` body = bytes -> `{"size"}` (409 existing, 413 over
  `VOLUME_UPLOAD_MAX_MB`); `DELETE /delete?path=` (also admin/power_user only, as today).
- Rules: registered volume, catalog READ to list/read, WRITE to write/delete (`permissions.can_user_access_catalog`), all
  file access through `volumes.open_volume_dir` / `open_regular_file` / `clean_component`; writes to `.upload-<uuid>.part`
  then rename.
- Shim: `dbutils.fs.ls/head/put/rm/cp` (cp: volume<->volume, volume<->kernel home path), `spark.read.csv/parquet/json`
  and `spark.read.format(f).load(p)` with a `/Volumes/` path download into `$TMPDIR` and read with the local DuckDB. Any
  other path: `PermissionError("Only /Volumes/<catalog>/<schema>/<volume>/... paths are available in the notebook sandbox.")`.

- [ ] **Step 1: Write the failing tests**, section `files`:
  - `volume_roundtrip`: `lead_engineer` `dbutils.fs.put("/Volumes/warehouse/default/files/a.csv", "x\n1\n")`,
    `dbutils.fs.ls(...)` lists it, `spark.read.csv(..., header=True).count() == 1`, `dbutils.fs.rm` removes it.
  - `volume_paths_refused`: `..` in the path, a hidden name `.x`, a path outside `/Volumes`, a volume of a catalog
    `analyst_bob` cannot read -> refused with a message; nothing written outside the volume.
  - `volume_link_refused`: the studio side plants a link `files/l -> /etc` in the volume; reading `.../l/passwd` is refused.
  - `volume_overwrite`: a second `put` without overwrite -> 409 text; with `overwrite=True` -> replaced.
  - `volume_read_cap`: `SANDBOX_FILE_MAX_MB=1` and a 2 MB file -> 413 text.
  - `plain_user_no_delete`: `analyst_bob` `dbutils.fs.rm` -> 403.
- [ ] **Step 2: Run.** Expected: FAIL (`dbutils is not available`).
- [ ] **Step 3: Implement** the interfaces.
- [ ] **Step 4: Run** `test_sandbox_doors.py`, `test_notebook_sandbox.py` (its `dbutils is unavailable` check becomes
  "`dbutils.fs.ls('/workspace/warehouse')` is refused with the /Volumes message"), and `ci/run_test.sh volume_routes`.
  Expected: all PASS.
- [ ] **Step 5: Commit** `feat(sandbox): volume files from sandboxed notebooks`.

### Task 6: Scheduled notebook tasks in the sandbox

**Files:**
- Modify: `web/workflow.py` (notebook task), `web/notebook_runner.py`

**Interfaces:**
- Consumes: `notebook_access.execution_route`, `RemoteKernelSession`.
- Produces: `RemoteKernelSession(notebook_rel_path, owner, kid_seed: Optional[str] = None)` (kid from `kid_seed` when
  given); `notebook_runner.run_notebook_in_sandbox(owner: str, input_path: str, output_path: str, parameters: dict,
  timeout: int) -> None`: reads the notebook, inserts a code cell tagged `injected-parameters` after the cell tagged
  `parameters` (or first) with `papermill.translators.PythonTranslator.codify(parameters)`, runs each code cell in order,
  stores outputs and execution counts in the cell, writes `output_path` with nbformat, raises
  `RuntimeError("Cell <n> failed: <ename>: <evalue>")` at the first error and `TimeoutError` when the total exceeds
  `timeout`; always shuts the kernel down (finally).
- The notebook task: owner's route `sandbox` -> `run_notebook_in_sandbox(...)` (timeout = task `timeout_seconds` or 6 h);
  route `local` -> Papermill as today; None -> the task fails with `execution_denied_message()`.
  `gateway.deny_if_subject(principal, "Notebook tasks")` is removed. Parameters keep their existing injection guard.

- [ ] **Step 1: Write the failing tests**, section `jobs` (create the job with `workflow` functions, run it with
  `run_pipeline`, read the run row):
  - `job_power_user_sandbox`: `lead_engineer`'s job runs a notebook that prints `os.path.exists('/workspace/warehouse')`
    and the parameter `x`; run SUCCESS, output notebook contains `False` and the parameter's value.
  - `job_cell_error`: second cell raises `ValueError("boom")` -> task FAILED, error text contains `Cell 2 failed` and
    `boom`; the third cell did not run.
  - `job_timeout`: `timeout_seconds=5`, a cell `time.sleep(30)` -> FAILED with a timeout; the sandbox has no kernel of
    that kid afterwards (`GET /kernels/<kid>/status` -> not alive).
  - `job_admin_local`: admin's job still runs through Papermill (output notebook shows `True`).
  - `job_masked_user`: a masking subject's job runs (it used to be refused) and sees masked values.
- [ ] **Step 2: Run.** Expected: FAIL (`deny_if_subject` refusal / local Papermill for power users).
- [ ] **Step 3: Implement** the interfaces.
- [ ] **Step 4: Run** `test_sandbox_doors.py`, `test_notebook_sandbox.py`, `ci/run_test.sh workflow_orchestration`,
  `ci/run_test.sh job_access`. Expected: all PASS.
- [ ] **Step 5: Commit** `feat(jobs): notebook tasks of non-admins run in the sandbox`.

### Task 7: Documentation and the deploy check

**Files:**
- Modify: `CLAUDE.md` (Notebooks bullet: routing, doors, tokens, limits, tests), `docs/` deploy guide section on notebook
  kernels ("Know the limits first"), `README.md` feature line, `docker-compose.yml` comments, `.env.example` if it lists
  `GOVERNANCE_NOTEBOOK_EXECUTION`.
- Create: `scratch/find_direct_file_notebooks.py`

**Interfaces:**
- Produces: `python scratch/find_direct_file_notebooks.py <notebooks dir>` prints every notebook under `Users/<name>/`
  (and `Shared/`) whose code mentions `/workspace/warehouse`, `duckrun`, `deltalake`, `write_deltalake`, `open(` of a
  warehouse path or `dbutils.fs` on a non-`/Volumes` path, with the owner's name; exit 0 always.

- [ ] **Step 1: Write the script** and run it on the local `notebooks/`. Expected: a list (possibly empty), no crash.
- [ ] **Step 2: Update the docs.** The deploy guide says plainly: admins' kernels read table files directly; everyone
  else's run in the sandbox and use `spark.table` / `spark.sql` / `saveAsTable` / `/Volumes/...` / `mlflow`.
- [ ] **Step 3: Run** `python scratch/test_governance_coverage.py` (new DuckDB sites must be allowlisted or governed)
  and `python -m compileall -q web sandbox`. Expected: PASS, no output.
- [ ] **Step 4: Commit** `docs(notebooks): non-admin notebooks run in the sandbox`.

The VPS update (backup, pull, build, and first `find_direct_file_notebooks.py` on the VPS notebooks to tell the user
which notebooks would break) is a separate step that needs the user's approval, as always.
