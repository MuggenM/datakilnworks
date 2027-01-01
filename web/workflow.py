import os
import time
import uuid
import copy
import json
import logging
import sqlite3
import datetime
import asyncio
import math
import re
import threading
import concurrent.futures
from typing import Dict, Any, List, Optional
try:
    from croniter import croniter
except ImportError:
    croniter = None

logger = logging.getLogger("localspark.workflow")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
NOTEBOOKS_DIR = os.getenv("NOTEBOOKS_DIR", "/workspace/notebooks")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
JOBS_FILE = os.path.join(METADATA_DIR, "jobs.json")
DB_PATH = os.path.join(METADATA_DIR, "history.db")

os.makedirs(METADATA_DIR, exist_ok=True)

DEFAULT_JOBS = [
    {
        "id": "job_medallion_pipeline",
        "name": "Medallion Lakehouse Pipeline",
        "description": "Auto-ingests raw sensor telemetry, cleanses to silver layer, aggregates gold metrics, and compacts Delta files.",
        "schedule_cron": "0 * * * *",
        "enabled": True,
        "created_by": "system",
        "created_at": "2026-09-12 03:00:00",
        "tasks": [
            {
                "id": "task_1_bronze",
                "name": "Ingest Bronze Telemetry",
                "type": "sql",
                "depends_on": [],
                "parameters": {
                    "query": "CREATE OR REPLACE TABLE bronze_telemetry AS SELECT 'dev_' || range as device_id, 'sensor_' || (range % 4) as sensor_type, round(20 + random() * 15, 2) as temp_c, current_timestamp as recorded_at FROM range(250)"
                }
            },
            {
                "id": "task_2_silver",
                "name": "Cleanse & Enrich Silver Events",
                "type": "sql",
                "depends_on": ["task_1_bronze"],
                "parameters": {
                    "query": "CREATE OR REPLACE TABLE silver_telemetry AS SELECT device_id, sensor_type, temp_c, round(temp_c * 9/5 + 32, 2) as temp_f, recorded_at, CASE WHEN temp_c > 30 THEN 'CRITICAL_HIGH' WHEN temp_c > 26 THEN 'WARNING' ELSE 'NORMAL' END as alert_status FROM bronze_telemetry"
                }
            },
            {
                "id": "task_3_gold",
                "name": "Aggregate Gold KPI Summary",
                "type": "sql",
                "depends_on": ["task_2_silver"],
                "parameters": {
                    "query": "CREATE OR REPLACE TABLE gold_telemetry_kpis AS SELECT sensor_type, count(*) as event_count, round(avg(temp_c), 2) as avg_temp_c, round(max(temp_c), 2) as max_temp_c, sum(case when alert_status != 'NORMAL' then 1 else 0 end) as alert_count FROM silver_telemetry GROUP BY sensor_type"
                }
            },
            {
                "id": "task_4_optimize",
                "name": "Compact & Optimize Gold Table",
                "type": "optimize",
                "depends_on": ["task_3_gold"],
                "parameters": {
                    "target_table": "dbo.gold_telemetry_kpis",
                    "vacuum_retention_hours": 168
                }
            }
        ]
    },
    {
        "id": "job_table_maintenance",
        "name": "Automated Delta Compaction & Vacuum",
        "description": "Weekly file compaction and tombstone vacuuming across production Delta tables.",
        "schedule_cron": "0 2 * * 0",
        "enabled": False,
        "created_at": "2026-09-12 03:00:00",
        "tasks": [
            {
                "id": "task_opt_employees",
                "name": "Optimize Silver Employees",
                "type": "optimize",
                "depends_on": [],
                "parameters": {
                    "target_table": "dbo.silver_employees",
                    "vacuum_retention_hours": 168
                }
            },
            {
                "id": "task_opt_tickers",
                "name": "Optimize NYSE Tickers",
                "type": "optimize",
                "depends_on": [],
                "parameters": {
                    "target_table": "dbo.nyse_tickers",
                    "vacuum_retention_hours": 168
                }
            }
        ]
    }
]

def init_runs_db():
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_runs (
                    run_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    job_name TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_sec REAL,
                    tasks_summary TEXT,
                    tasks_detail TEXT
                );
            """)
            for col in ("run_params", "parent_run_id", "trigger_detail", "notifications", "graph"):      # v2; `graph` = the job's task graph when the run started
                if col not in {r[1] for r in conn.execute("PRAGMA table_info(job_runs)")}:
                    conn.execute(f"ALTER TABLE job_runs ADD COLUMN {col} TEXT")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS workflow_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_job_id ON job_runs(job_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_started_at ON job_runs(started_at DESC);")
    except Exception as e:
        logger.error(f"Error initializing job_runs table: {e}")

init_runs_db()

def load_jobs() -> List[Dict[str, Any]]:
    if not os.path.exists(JOBS_FILE):
        save_jobs(DEFAULT_JOBS)
        return DEFAULT_JOBS
    try:
        with open(JOBS_FILE, "r") as f:
            data = json.load(f)
            return data.get("jobs", DEFAULT_JOBS)
    except Exception as e:
        logger.warning(f"Error loading jobs: {e}")
        return DEFAULT_JOBS

def save_jobs(jobs: List[Dict[str, Any]]):
    with open(JOBS_FILE, "w") as f:
        json.dump({"jobs": jobs}, f, indent=2)

def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    jobs = load_jobs()
    return next((j for j in jobs if j["id"] == job_id), None)

def may_access(job: Optional[Dict[str, Any]], user: Optional[Dict[str, Any]]) -> bool:
    """THE rule for a job, its runs and its SQL: its owner and admins, to look as well as to start or change it. A job without an owner
    (the samples, old ones) and a deleted job (None: its runs are left) are for admins."""
    if not user:
        return False
    return user.get("role") == "admin" or bool(job and job.get("created_by") and job["created_by"] == user.get("username"))


SHARE_LEVELS = {"VIEW": "view", "RUN": "run"}          # groups.RESOURCE_TYPES["job"]: a job is shared to look at or to run, never to edit
_LEVEL_ORDER = ("view", "run", "manage")


def shareable(job: Optional[Dict[str, Any]]) -> bool:
    """A job takes grants only when it has an owner and is not managed (portal builds, self-refreshing views): those stay admins' only."""
    return bool(job and job.get("created_by") and job.get("created_by") != "system" and not job.get("managed_by"))


def access_level(job: Optional[Dict[str, Any]], user: Optional[Dict[str, Any]]) -> Optional[str]:
    """manage (owner, admin) | run | view | None. A grant never changes whose rights the job runs with: always its owner's."""
    if not user:
        return None
    if may_access(job, user):
        return "manage"
    if not shareable(job) or user.get("role") not in ("admin", "power_user", "user"):
        return None
    try:
        from web.groups import permission_of
        return SHARE_LEVELS.get(permission_of(user, "job", job["id"]) or "")
    except Exception as exc:                                   # a broken grant store means no grant, never more
        logger.warning(f"job grants of {job.get('id')} could not be read: {type(exc).__name__}")
        return None


def level_at_least(level: Optional[str], needed: str) -> bool:
    return level in _LEVEL_ORDER and _LEVEL_ORDER.index(level) >= _LEVEL_ORDER.index(needed)


def may_view(job: Optional[Dict[str, Any]], user: Optional[Dict[str, Any]]) -> bool:
    return access_level(job, user) is not None


def public_job(job: Dict[str, Any], level: str) -> Dict[str, Any]:
    """The job as a caller at `level` may see it: below manage without its notification targets (addresses, webhooks)."""
    out = dict(job)
    if level != "manage":
        out["notifications"] = []
    out["access"] = level
    return out


_RUN_TEXTS = ("output", "output_log", "error", "message", "stdout", "stderr", "traceback", "log")


def _without_texts(value):
    """A task entry without its texts at any depth (its attempts carry their own errors)."""
    if isinstance(value, dict):
        return {k: _without_texts(v) for k, v in value.items() if k not in _RUN_TEXTS}
    if isinstance(value, list):
        return [_without_texts(v) for v in value]
    return value


def public_run(run: Dict[str, Any], level: str) -> Dict[str, Any]:
    """A run as a caller at `level` may see it. Logs and errors were produced with the OWNER's rights and can quote data: only for
    run and manage; below manage the notification results (targets) are left out."""
    out = dict(run)
    out["access"] = level
    if level != "manage":
        out["notifications"] = []
    if level == "view":
        for key in ("tasks_detail", "tasks_summary"):
            if isinstance(out.get(key), list):
                out[key] = _without_texts(out[key])
    return out


def may_follow(job: Dict[str, Any], upstream_id: str) -> bool:
    """May this job start after that one? Its owner must be allowed to see it (the system's own jobs may follow any)."""
    try:
        account = _task_account(job_principal(job))
    except ValueError:
        return False
    return account is None or may_view(get_job(upstream_id), account)


def create_or_update_job(job: Dict[str, Any]) -> Dict[str, Any]:
    validate_job(job)
    jobs = load_jobs()
    if not job.get("id"):
        job["id"] = f"job_{uuid.uuid4().hex[:8]}"
    if not job.get("created_at"):
        job["created_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    existing_idx = next((i for i, j in enumerate(jobs) if j["id"] == job["id"]), -1)
    if existing_idx >= 0:
        jobs[existing_idx] = job
    else:
        jobs.append(job)
    save_jobs(jobs)
    return job

def delete_job(job_id: str) -> bool:
    jobs = load_jobs()
    orig_len = len(jobs)
    jobs = [j for j in jobs if j["id"] != job_id]
    if len(jobs) != orig_len:
        save_jobs(jobs)
        return True
    return False

def resolve_table_path(table_ref: str) -> str:
    clean = table_ref.replace(".", "/")
    direct = os.path.join(WAREHOUSE_DIR, clean)
    if os.path.exists(direct):
        return direct
    if "." in table_ref:
        schema, table = table_ref.split(".", 1)
        st_path = os.path.join(WAREHOUSE_DIR, schema, table)
        if os.path.exists(st_path):
            return st_path
    table_only = os.path.join(WAREHOUSE_DIR, table_ref.split(".")[-1])
    if os.path.exists(table_only):
        return table_only
    dbo_path = os.path.join(WAREHOUSE_DIR, "dbo", table_ref.split(".")[-1])
    if os.path.exists(dbo_path):
        return dbo_path
    return direct

def job_principal(job: Dict[str, Any]):
    """
    Jobs run as their owner (`created_by`, set server-side when saved), so a masked owner cannot use a job to copy raw
    columns into an untagged table. The seeded default jobs are system jobs; a job with no recorded owner is anonymous.
    """
    from web.governance import gateway
    owner = job.get("created_by")
    if not owner and job.get("id") in {j["id"] for j in DEFAULT_JOBS}:
        owner = "system"
    return gateway.principal_for_username(owner)


def _task_account(principal) -> Optional[Dict[str, Any]]:
    """The account whose rights a task has (None = the system's own jobs). Resolved when the task runs: an owner without an active
    studio account runs nothing, like an alert's owner."""
    from web import auth
    if principal is not None and principal.is_system:
        return None
    name = getattr(principal, "username", "")
    user = auth.get_user_by_username(name) if name else None
    if user is None and name == auth.LOCAL_ADMIN["username"] and not auth.governance_require_auth():
        return dict(auth.LOCAL_ADMIN)
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in ("admin", "power_user", "user"):
        raise ValueError("The job's owner has no active studio account.")
    return user


def _check_sql(query: str, account: Optional[Dict[str, Any]]) -> None:
    """The SQL editor's catalog rules (governance comes after it)."""
    if account is None:
        return
    from fastapi import HTTPException
    from web.permissions import enforce_sql_permissions
    try:
        enforce_sql_permissions(query, account, action="READ")
    except HTTPException as exc:
        raise ValueError(exc.detail)


_TABLE_NAME = re.compile(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+){0,2}")


def _table_name(value: str) -> str:
    """A target as it goes into SQL or a path: one to three plain names."""
    if not _TABLE_NAME.fullmatch((value or "").strip()):
        raise ValueError(f"Invalid table name: {value!r}")
    return value.strip()


def _check_notebook(path: str, account: Optional[Dict[str, Any]]) -> str:
    """The notebook's real path: inside the workspace (links resolved) and one its owner may open."""
    root = os.path.realpath(NOTEBOOKS_DIR)
    real = os.path.realpath(path)
    rel = os.path.relpath(real, root)
    from web.workspace import can_access_workspace_path
    if rel.split(os.sep)[0] == ".." or (account is not None and not can_access_workspace_path(rel, account)):
        raise ValueError("Access denied: the job's owner cannot open this notebook.")
    return real


def execute_task(task: Dict[str, Any], conn, principal=None) -> Dict[str, Any]:
    task_type = task.get("type", "sql").lower()
    task_name = task.get("name", task.get("id"))
    params = task.get("parameters", {})
    t0 = time.perf_counter()
    started_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        if task_type == "sql":
            query = params.get("query", "").strip()
            if not query:
                raise ValueError("SQL task missing query parameter")
            from web.governance import gateway
            _check_sql(query, _task_account(principal))
            gateway.ensure_masks(conn)
            governed = gateway.govern_sql(query, principal, client="job", con=getattr(conn, "con", conn).cursor(), copy_to=True)
            if governed.blocked:
                raise ValueError(f"Blocked by governance: {governed.blocked}")
            try:
                res = conn.sql(governed.sql)
                governed.finish_outputs()
            except Exception as exc:
                from web import scan_pins
                if "scan_pins" in str(exc):
                    raise ValueError(scan_pins.public_text(str(exc))) from None
                raise
            finally:
                governed.discard_outputs()
            if governed.exempt_reads:
                try:
                    gateway.propagate_tags(query, principal, governed, con=getattr(conn, "con", conn).cursor())
                except Exception as e_prop:
                    logger.warning(f"Tag propagation failed for job task: {e_prop}")
            duration_sec = round(time.perf_counter() - t0, 3)
            row_count = 0
            if res is not None and hasattr(res, "df"):
                df = res.df()
                row_count = len(df)
            else:
                try:
                    conn.refresh()
                except Exception:
                    pass
            log_output = f"Successfully executed SQL statement in {duration_sec * 1000:.1f}ms.\nAffected/Returned rows: {row_count}\nQuery: {query[:120]}..."
            return {
                "task_id": task["id"],
                "task_name": task_name,
                "name": task_name,
                "task_type": task_type,
                "type": task_type,
                "status": "SUCCESS",
                "started_at": started_at,
                "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": duration_sec,
                "output_log": log_output,
                "output": log_output
            }

        elif task_type == "optimize":
            target_table = params.get("target_table", "")
            if not target_table:
                raise ValueError("Optimize task missing target_table parameter")
            target_table = _table_name(target_table)
            account = _task_account(principal)
            if account is not None:
                from web import table_access
                names = ["warehouse", "dbo"][:3 - len(target_table.split("."))] + target_table.split(".")
                if not table_access.can_access_table(account, names[0], names[1], names[2], "WRITE"):
                    raise ValueError(f"Access denied: the job's owner cannot change '{target_table}'.")
            from deltalake import DeltaTable
            table_path = resolve_table_path(target_table)
            root = os.path.realpath(WAREHOUSE_DIR)
            if os.path.realpath(table_path) != os.path.join(root, os.path.relpath(os.path.abspath(table_path), os.path.abspath(WAREHOUSE_DIR))):
                raise ValueError("Access denied: links are not followed.")
            if not os.path.exists(table_path):
                raise FileNotFoundError(f"Delta table at {table_path} does not exist.")

            dt = DeltaTable(table_path)
            opt_res = dt.optimize.compact()
            vacuum_hours = int(params.get("vacuum_retention_hours", 168))
            vac_res = dt.vacuum(retention_hours=vacuum_hours, enforce_retention_duration=False, dry_run=False)
            duration_sec = round(time.perf_counter() - t0, 3)
            log_output = (
                f"Delta table {target_table} optimized successfully in {duration_sec * 1000:.1f}ms.\n"
                f"- Compaction: Added {opt_res.get('numFilesAdded', 0)} files, removed {opt_res.get('numFilesRemoved', 0)} small files.\n"
                f"- Vacuum: Cleaned {len(vac_res)} unreferenced parquet tombstones (retention: {vacuum_hours}h)."
            )
            return {
                "task_id": task["id"],
                "task_name": task_name,
                "name": task_name,
                "task_type": task_type,
                "type": task_type,
                "status": "SUCCESS",
                "started_at": started_at,
                "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": duration_sec,
                "output_log": log_output,
                "output": log_output
            }

        elif task_type == "materialize":
            # Always built as the dataset's audience, whatever the job's principal (web/portal_build.py).
            from web import portal_build
            out = portal_build.run_task(str(params.get("dataset_id") or ""), conn)
            if out.get("status") == "failed":
                raise RuntimeError(out.get("error") or "The portal build failed.")
            duration_sec = round(time.perf_counter() - t0, 3)
            log_output = (f"Portal copy built: {out.get('rows')} rows, Delta version {out.get('delta_version')}." if out.get("status") == "ok"
                          else f"Portal copy not written: {out.get('reason')}")
            return {"task_id": task["id"], "task_name": task_name, "name": task_name, "task_type": task_type, "type": task_type,
                    "status": "SUCCESS", "started_at": started_at, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "duration_sec": duration_sec, "output_log": log_output, "output": log_output}

        elif task_type == "refresh_view":
            # A self-refreshing view, always as the view's owner (web/mviews.py); a failed refresh fails the task.
            from web import mviews
            try:
                out = mviews.refresh(str(params.get("view_id") or ""))
            except mviews.MviewConflict:          # a refresh (by hand, or a CREATE / REPLACE / DROP) is already busy with it
                return {"task_id": task["id"], "task_name": task_name, "name": task_name, "task_type": task_type, "type": task_type,
                        "status": "SKIPPED", "started_at": started_at, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "duration_sec": round(time.perf_counter() - t0, 3),
                        "output_log": "Skipped: the view was being refreshed or changed already.",
                        "output": "Skipped: the view was being refreshed or changed already."}
            if not out.get("ok"):
                raise RuntimeError(f"The view's refresh failed: {out.get('message')}")
            duration_sec = round(time.perf_counter() - t0, 3)
            log_output = f"Self-refreshing view refreshed: {out.get('rows')} rows."
            return {"task_id": task["id"], "task_name": task_name, "name": task_name, "task_type": task_type, "type": task_type,
                    "status": "SUCCESS", "started_at": started_at, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "duration_sec": duration_sec, "output_log": log_output, "output": log_output}

        elif task_type == "quality":
            # The table's data quality checks (web/quality.py), as the job's owner; any rule not passing fails the task.
            from web import quality
            ref = str(params.get("table") or "")
            account = _task_account(principal)
            if account is None:
                raise ValueError("A quality step needs a job owner with a studio account.")
            from web.permissions import can_user_manage_catalog
            try:
                cat = quality.parse_ref(ref)[0]
            except quality.QualityError:
                cat = ""
            if not cat or not can_user_manage_catalog(account, cat):
                # The same text whether or not the table exists, is readable or has checks: a run writes the table's state and
                # sends its messages, which needs the right to set the checks up (as Run now does).
                raise ValueError(f"The job's owner may not run the quality checks of {ref}: that needs the right to manage its catalog.")
            limit = task.get("_timeout") or 0
            # stop the checks a little before the step is abandoned, so the run is recorded and the table freed for a retry
            out = quality.run_table(ref, account, f"job:{task.get('_job_id') or ''}",
                                    timeout_s=max(0.5, limit - min(2.0, limit * 0.2)) if limit else None)
            quality.after_run(ref, out)
            texts = {r["id"]: r["text"] for r in quality.list_rules(ref)}
            bad = [f"{texts.get(r['rule_id'], r['rule_id'])}: {r['status']}" + (f" ({r['message']})" if r.get("message") else "")
                   for r in out["results"] if r["status"] != "PASS"]
            if bad:
                raise RuntimeError(f"Data quality of {ref} is {out['state']}: " + "; ".join(bad))
            duration_sec = round(time.perf_counter() - t0, 3)
            log_output = f"Data quality of {ref}: {len(out['results'])} rule(s) passed."
            return {"task_id": task["id"], "task_name": task_name, "name": task_name, "task_type": task_type, "type": task_type,
                    "status": "SUCCESS", "started_at": started_at, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "duration_sec": duration_sec, "output_log": log_output, "output": log_output}

        elif task_type == "notebook":
            nb_rel = params.get("notebook_path", "").strip()
            if not nb_rel:
                raise ValueError("Notebook task missing notebook_path parameter")

            account = _task_account(principal)
            # Resolve notebook file path flexibly
            if os.path.isabs(nb_rel) and os.path.exists(nb_rel):
                input_path = nb_rel
            elif os.path.exists(os.path.join(NOTEBOOKS_DIR, nb_rel)):
                input_path = os.path.join(NOTEBOOKS_DIR, nb_rel)
            elif nb_rel.startswith("/workspace/notebooks/") and os.path.exists(nb_rel):
                input_path = nb_rel
            elif nb_rel.startswith("notebooks/") and os.path.exists(os.path.join(os.path.dirname(NOTEBOOKS_DIR), nb_rel)):
                input_path = os.path.join(os.path.dirname(NOTEBOOKS_DIR), nb_rel)
            else:
                input_path = os.path.join(NOTEBOOKS_DIR, nb_rel)

            input_path = _check_notebook(input_path, account)
            if not os.path.exists(input_path):
                raise FileNotFoundError(f"Notebook file '{nb_rel}' not found in {NOTEBOOKS_DIR}")

            out_dir = "/tmp/papermill_runs"
            os.makedirs(out_dir, exist_ok=True)
            output_path = os.path.join(out_dir, f"out_{uuid.uuid4().hex[:6]}_{os.path.basename(nb_rel)}")

            import papermill as pm
            pm_params = params.get("parameters", {})
            if isinstance(pm_params, str):
                try:
                    pm_params = json.loads(pm_params)
                except Exception:
                    pm_params = {}
            if not isinstance(pm_params, dict):
                pm_params = {}

            # Where the owner's notebook code runs (web/notebook_access.py): admins locally through Papermill, everyone else (and a
            # masked admin) in the notebook sandbox, cell by cell, as that user; nowhere when the sandbox is down (fail closed).
            from web import notebook_access
            route = notebook_access.LOCAL if account is None else notebook_access.execution_route(account)   # None = the system's own job
            run_as = getattr(principal, "username", None) or "anonymous"
            if route is None:
                raise PermissionError(notebook_access.execution_denied_message(account))
            if route == notebook_access.SANDBOX:
                from web import notebook_runner
                timeout = int(task.get("timeout_seconds") or 0) or 6 * 3600
                notebook_runner.run_notebook_in_sandbox(run_as, input_path, output_path, pm_params, timeout,
                                                        kid_seed=f"job\0{run_as}\0{uuid.uuid4().hex}")
                duration_sec = round(time.perf_counter() - t0, 3)
                log_output = (f"Notebook '{nb_rel}' executed in the notebook sandbox as {run_as} in {duration_sec:.2f}s.\n"
                              f"Injected Parameters:\n{json.dumps(pm_params, indent=2) if pm_params else '{}'}\n"
                              f"Output notebook saved to: {output_path}")
                return {"task_id": task["id"], "task_name": task_name, "name": task_name, "task_type": task_type, "type": task_type,
                        "status": "SUCCESS", "started_at": started_at,
                        "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "duration_sec": duration_sec, "output_log": log_output, "output": log_output}

            # The kernel runs as the job owner's own OS uid, like an interactive local kernel (web/kernel_isolation.py).
            from web import kernel_isolation
            kernel_name = kernel_isolation.kernelspec_for(run_as) if kernel_isolation.enabled() else "python3"
            if kernel_isolation.enabled():
                # The notebook's mlflow calls the studio as the owner (web/kernel_api_token.py): one token for the whole task.
                from web import kernel_api_token
                kernel_api_token.write_for(run_as, lifetime=int(task.get("timeout_seconds") or 0) or 6 * 3600)
            try:
                pm.execute_notebook(input_path, output_path, kernel_name=kernel_name, language="python", parameters=pm_params)
            finally:
                if kernel_isolation.enabled():
                    try:
                        kernel_isolation.ingest_history(run_as)
                    except Exception as exc:
                        logger.warning(f"could not ingest notebook query history: {exc}")
            duration_sec = round(time.perf_counter() - t0, 3)

            params_formatted = json.dumps(pm_params, indent=2) if pm_params else "{}"
            log_output = (
                f"Notebook '{nb_rel}' executed headlessly via Papermill in {duration_sec:.2f}s.\n"
                f"Injected Parameters:\n{params_formatted}\n"
                f"Output notebook saved to: {output_path}"
            )
            return {
                "task_id": task["id"],
                "task_name": task_name,
                "name": task_name,
                "task_type": task_type,
                "type": task_type,
                "status": "SUCCESS",
                "started_at": started_at,
                "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": duration_sec,
                "output_log": log_output,
                "output": log_output
            }

        elif task_type == "ingest":
            source_file = params.get("source_file", "")
            target_table = _table_name(params.get("target_table") or "dbo.ingest_output")
            account = _task_account(principal)
            mode = params.get("mode", "overwrite").lower()
            # The path is quoted and the statement below gets the same checks as in the SQL editor: an owner can ingest the files
            # they could query there (volumes, exports, tables they may read), nothing else of the server.
            quoted = "'" + source_file.replace("'", "''") + "'"
            _, ext = os.path.splitext(source_file)
            if ext == ".csv":
                scan_sql = f"read_csv_auto({quoted}, header=True)"
            elif ext == ".parquet":
                scan_sql = f"read_parquet({quoted})"
            elif ext == ".json":
                scan_sql = f"read_json_auto({quoted})"
            else:
                scan_sql = f"read_csv_auto({quoted})"

            if mode == "append":
                sql = f"INSERT INTO {target_table} SELECT * FROM {scan_sql}"
            else:
                sql = f"CREATE OR REPLACE TABLE {target_table} AS SELECT * FROM {scan_sql}"

            from web.governance import gateway
            _check_sql(sql, account)
            gateway.ensure_masks(conn)
            governed = gateway.govern_sql(sql, principal, client="job", con=getattr(conn, "con", conn).cursor())
            if governed.blocked:
                raise ValueError(f"Blocked by governance: {governed.blocked}")
            if not os.path.exists(source_file):
                raise FileNotFoundError(f"Source file {source_file} not found")
            conn.sql(governed.sql)
            if governed.exempt_reads:
                gateway.propagate_tags(sql, principal, governed, con=getattr(conn, "con", conn).cursor())
            conn.refresh()
            duration_sec = round(time.perf_counter() - t0, 3)
            return {
                "task_id": task["id"],
                "task_name": task_name,
                "name": task_name,
                "task_type": task_type,
                "type": task_type,
                "status": "SUCCESS",
                "started_at": started_at,
                "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": duration_sec,
                "output_log": f"Ingested {source_file} into {target_table} (mode: {mode}) in {duration_sec * 1000:.1f}ms.",
                "output": f"Ingested {source_file} into {target_table} (mode: {mode}) in {duration_sec * 1000:.1f}ms."
            }

        elif task_type == "dbt":
            from web.governance import gateway
            gateway.deny_if_subject(principal, "dbt tasks")
            account = _task_account(principal)
            if account is not None and account["role"] not in ("admin", "power_user"):
                raise ValueError("dbt runs as the system, so only jobs of admins and power users can run it.")
            from web.dbt_service import check_dbt_arguments, run_dbt_cli
            action = params.get("action", "run")
            select = params.get("select", None)
            check_dbt_arguments(action, select, params.get("target", "dev"))
            full_refresh = bool(params.get("full_refresh", False))
            target = params.get("target", "dev")

            run_res = run_dbt_cli(action=action, select=select, full_refresh=full_refresh, target=target)
            duration_sec = run_res.get("duration_seconds", round(time.perf_counter() - t0, 3))
            status = "SUCCESS" if run_res.get("status") == "SUCCESS" else "FAILED"
            log_output = run_res.get("output", "")
            return {
                "task_id": task["id"],
                "task_name": task_name,
                "name": task_name,
                "task_type": task_type,
                "type": task_type,
                "status": status,
                "started_at": started_at,
                "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": duration_sec,
                "output_log": log_output,
                "output": log_output
            }

        else:
            raise ValueError(f"Unknown task type: {task_type}")

    except Exception as e:
        duration_sec = round(time.perf_counter() - t0, 3)
        return {
            "task_id": task["id"],
            "task_name": task_name,
            "name": task_name,
            "task_type": task_type,
            "type": task_type,
            "status": "FAILED",
            "started_at": started_at,
            "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "duration_sec": duration_sec,
            "output_log": f"Task execution failed: {str(e)}",
            "output": f"Task execution failed: {str(e)}"
        }

# =====================================================================================================================
# Orchestration: validation, parameters, retries, timeouts, run conditions, cancel, repair, notifications, triggers.
#
# A job is a DAG of tasks run in dependency order, as the job's owner. By default (parallel=False, unchanged since before this existed)
# they run one after another on one shared connection. With parallel=True, any tasks whose dependencies are already satisfied run at once
# (bounded by max_parallel_tasks), each on its own fresh connection (see _run_tasks_parallel / _run_one_parallel_task) -- opting in also
# means validate_job refuses to save the job if two tasks that could end up running at the same time (no dependency path between them,
# in either direction) write to the same table, or either one's write target cannot be determined (a notebook or a dbt task); see
# _validate_parallel_safety. Everything below is optional and additive: a job saved before these fields existed behaves exactly as it did.
#
#   task  retries / retry_delay_seconds / retry_backoff   a failed attempt is retried; the delay grows by the backoff factor
#         timeout_seconds                                 an attempt still running after this long is abandoned (a SQL task is interrupted)
#         run_if                                          when the task runs given how its dependencies ended (see RUN_IF)
#   job   parameters      [{name, default, allowed?, pattern?}] substituted for {{ params.name }} in every task parameter; a supplied value
#                         must match the declared allowed list / pattern (default: letters, digits and _.:@- and space only), because the
#                         job runs with its OWNER's rights and whoever starts it must not be able to inject SQL
#         timeout_seconds, max_concurrent_runs, catch_up
#         parallel, max_parallel_tasks (1-16, default 4)   see above
#         triggers        [{type: job|autoloader|table, ...}]  besides the cron schedule
#         notifications   [{on: [failure|success|cancelled], channel: email|slack|webhook, target}]
# =====================================================================================================================

RUN_IF = ("all_success", "all_done", "at_least_one_failed", "all_failed", "at_least_one_success", "none_failed")
TASK_TYPES = ("sql", "optimize", "notebook", "ingest", "dbt", "materialize", "quality", "refresh_view")   # materialize: supplier-portal copies, managed jobs only; quality: a table's data quality checks
MAX_CHAIN_DEPTH = 5
DEFAULT_PARAM_PATTERN = re.compile(r"^[A-Za-z0-9_.:@\- ]{0,100}$")
_PARAM_REF = re.compile(r"\{\{\s*params\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_TABLE_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+){1,2}$")


class JobValidationError(ValueError):
    """The job definition is not acceptable; the message says what to change."""


def _int(v, lo, hi, default, what):
    if v in (None, ""):
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise JobValidationError(f"{what} must be a whole number.")
    if not lo <= n <= hi:
        raise JobValidationError(f"{what} must be between {lo} and {hi}.")
    return n


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


def _has_cycle(tasks: List[Dict[str, Any]]) -> bool:
    deps = {t["id"]: list(t.get("depends_on") or []) for t in tasks}
    state: Dict[str, int] = {}

    def visit(n: str) -> bool:
        if state.get(n) == 1:
            return True
        if state.get(n) == 2:
            return False
        state[n] = 1
        if any(visit(d) for d in deps.get(n, [])):
            return True
        state[n] = 2
        return False
    return any(visit(n) for n in deps)


# ---------------------------------------------------------------- parallel-safety: can two tasks with no dependency between them ever
# safely run at the same time, or would they race on the same Delta table? See _validate_parallel_safety and run_pipeline's parallel branch.

def _sql_write_targets(query: str) -> Optional[List[str]]:
    """The table(s) a SQL statement (or `;`-separated script) writes to, lower-cased, as given (1 to 3 dotted parts, not forced to 3).
    None means "could write anywhere, or this could not be determined" -- a bare SELECT contributes nothing, but anything sqlglot cannot
    parse, or a statement kind this does not recognise, makes the WHOLE task unknown (fail closed: better an unnecessary dependency edge
    than a missed race)."""
    import sqlglot
    from sqlglot import exp
    try:
        statements = sqlglot.parse(query, read="duckdb")
    except Exception:
        return None
    targets: List[str] = []
    for stmt in statements:
        if stmt is None or isinstance(stmt, exp.Select):
            continue
        if not isinstance(stmt, (exp.Insert, exp.Merge, exp.Create, exp.Update, exp.Delete, exp.Copy)):
            return None
        node = stmt.this
        if isinstance(node, exp.Schema):                 # CREATE TABLE x (col ...) AS ...: the table sits one level deeper
            node = node.this
        if not isinstance(node, exp.Table) or not node.name:
            return None
        targets.append(".".join(p for p in (node.catalog, node.db, node.name) if p).lower())
    return targets


def _task_write_targets(task: Dict[str, Any]) -> Optional[List[str]]:
    """The table(s) a task writes to, or None for "unknown / could be anything" (fail closed). `notebook` and `dbt` tasks are always
    unknown: a notebook runs arbitrary code, and a dbt task's real targets depend on its `select` and the project's own DAG, which is
    not something this function re-derives (dbt_service / dbt_governance already do that at run time, for a different purpose)."""
    ttype = str(task.get("type", "sql")).lower()
    params = task.get("parameters") or {}
    if ttype == "sql":
        return _sql_write_targets(str(params.get("query") or ""))
    if ttype in ("optimize", "ingest"):
        t = str(params.get("target_table") or "").strip().lower()
        return [t] if t else None
    if ttype == "quality":
        return []                                        # it only reads
    if ttype == "refresh_view":
        try:
            from web import mviews
            v = mviews.get_by_id(str(params.get("view_id") or ""))
            return [mviews.ref_of(v)] if v else None
        except Exception:
            return None
    if ttype == "materialize":
        try:
            from web import portal_store
            ds = portal_store.get_dataset(str(params.get("dataset_id") or ""))
            return [portal_store.copy_table_name(ds)] if ds else None
        except Exception:
            return None
    return None                                          # notebook, dbt, or an unrecognised type


def _targets_overlap(a: List[str], b: List[str]) -> bool:
    """Two dotted table names are treated as the same table when they are equal, or one is a dot-suffix of the other (a task naming
    `sch.tbl` and one naming `cat.sch.tbl` might well be the same table under the run's default catalog; a false positive here only
    costs the user an extra dependency edge, a false negative could lose data)."""
    for x in a:
        for y in b:
            xp, yp = x.split("."), y.split(".")
            shorter, longer = (xp, yp) if len(xp) <= len(yp) else (yp, xp)
            if longer[-len(shorter):] == shorter:
                return True
    return False


def _task_ancestors(tasks: List[Dict[str, Any]]) -> Dict[str, set]:
    """Every task's transitive dependencies (its id is never in its own set)."""
    deps = {t["id"]: list(t.get("depends_on") or []) for t in tasks}
    memo: Dict[str, set] = {}

    def anc(n: str) -> set:
        if n in memo:
            return memo[n]
        memo[n] = set()                                  # break any cycle defensively; _has_cycle already refuses a job with one
        out = set()
        for d in deps.get(n, []):
            out.add(d)
            out |= anc(d)
        memo[n] = out
        return out
    return {n: anc(n) for n in deps}


def _validate_parallel_safety(tasks: List[Dict[str, Any]]) -> None:
    """For a job with `parallel` on: any two tasks that have no dependency path between them (in either direction) could end up
    running at the same time, so if they write to the same table -- or either one's targets cannot be determined at all (a notebook
    or a dbt task) -- the job is refused. Add a `depends_on` edge between them (even one not otherwise needed) to serialise that pair,
    or turn `parallel` off."""
    ancestors = _task_ancestors(tasks)
    targets = {t["id"]: _task_write_targets(t) for t in tasks}
    for i, a in enumerate(tasks):
        for b in tasks[i + 1:]:
            ai, bi = a["id"], b["id"]
            if bi in ancestors[ai] or ai in ancestors[bi]:
                continue                                  # ordered relative to each other: never actually concurrent
            ta, tb = targets[ai], targets[bi]
            if ta is None or tb is None:
                unknown = ai if ta is None else bi
                raise JobValidationError(
                    f"Tasks '{ai}' and '{bi}' have no dependency between them, so they could run at the same time under 'parallel', but "
                    f"'{unknown}' is a {a['type'] if unknown == ai else b['type']} task whose write target cannot be determined in advance. "
                    f"Add a depends_on edge between them, or turn parallel execution off for this job.")
            if _targets_overlap(ta, tb):
                shared = next(x for x in ta for y in tb if _targets_overlap([x], [y]))
                raise JobValidationError(
                    f"Tasks '{ai}' and '{bi}' have no dependency between them, so they could run at the same time under 'parallel', but "
                    f"both write to '{shared}'. Add a depends_on edge between them, or turn parallel execution off for this job.")


def validate_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """Normalises a job definition (clamping and defaulting the orchestration fields) or raises JobValidationError."""
    if not isinstance(job, dict):
        raise JobValidationError("A job is an object.")
    name = str(job.get("name") or "").strip()
    if not name or len(name) > 120:
        raise JobValidationError("The job needs a name (at most 120 characters).")
    job["name"] = name
    tasks = job.get("tasks") or []
    if not isinstance(tasks, list):
        raise JobValidationError("tasks must be a list.")
    seen = set()
    for t in tasks:
        if not isinstance(t, dict) or not _ID_RE.match(str(t.get("id") or "")):
            raise JobValidationError("Every task needs an id (letters, digits, '_' or '-', at most 64 characters).")
        if t["id"] in seen:
            raise JobValidationError(f"Task id '{t['id']}' is used twice.")
        seen.add(t["id"])
    for t in tasks:
        who = f"Task '{t['id']}'"
        if str(t.get("type", "sql")).lower() not in TASK_TYPES:
            raise JobValidationError(f"{who}: the type must be one of {', '.join(TASK_TYPES)}.")
        if str(t.get("type", "sql")).lower() == "materialize":
            # Builds a supplier-portal copy (web/portal_build.py); only the job the portal manages for a dataset may have one.
            if job.get("managed_by") != "portal":
                raise JobValidationError(f"{who}: materialize tasks belong to the jobs the supplier portal manages.")
            if not re.match(r"^ds_[0-9a-f]{10}$", str((t.get("parameters") or {}).get("dataset_id") or "")):
                raise JobValidationError(f"{who}: a materialize task names a dataset id.")
        if str(t.get("type", "sql")).lower() == "refresh_view":
            if job.get("managed_by") != "mview":
                raise JobValidationError(f"{who}: refresh_view tasks belong to the jobs of self-refreshing views.")
            if not re.match(r"^mv_[0-9a-f]{12}$", str((t.get("parameters") or {}).get("view_id") or "")):
                raise JobValidationError(f"{who}: a refresh_view task names a view id.")
        if str(t.get("type", "sql")).lower() == "quality":
            from web import quality
            try:
                (t.setdefault("parameters", {}))["table"] = ".".join(quality.parse_ref((t.get("parameters") or {}).get("table")))
            except quality.QualityError:
                raise JobValidationError(f"{who}: a quality step names its table as catalog.schema.table.")
        deps = t.get("depends_on") or []
        if not isinstance(deps, list) or any(d not in seen or d == t["id"] for d in deps):
            raise JobValidationError(f"{who}: depends_on must list other tasks of this job.")
        t["depends_on"] = list(dict.fromkeys(deps))
        t["retries"] = _int(t.get("retries"), 0, 10, 0, f"{who}: retries")
        t["retry_delay_seconds"] = _int(t.get("retry_delay_seconds"), 0, 3600, 30, f"{who}: the retry delay")
        try:
            t["retry_backoff"] = max(1.0, min(float(t.get("retry_backoff") or 2), 10.0))
        except (TypeError, ValueError):
            raise JobValidationError(f"{who}: the retry backoff must be a number.")
        t["timeout_seconds"] = _int(t.get("timeout_seconds"), 0, 86400, 0, f"{who}: the timeout")
        t["run_if"] = str(t.get("run_if") or "all_success").lower()
        if t["run_if"] not in RUN_IF:
            raise JobValidationError(f"{who}: run_if must be one of {', '.join(RUN_IF)}.")
        pos = t.get("position")                                     # where the task sits on the graph canvas (optional, cosmetic)
        if pos is None:
            t.pop("position", None)
        else:
            try:
                x, y = float(pos["x"]), float(pos["y"])
            except (TypeError, KeyError, ValueError):
                raise JobValidationError(f"{who}: position must be {{x, y}} numbers.")
            if not (abs(x) <= 100000 and abs(y) <= 100000):
                raise JobValidationError(f"{who}: position is out of range.")
            t["position"] = {"x": round(x, 1), "y": round(y, 1)}
    if _has_cycle(tasks):
        raise JobValidationError("The tasks depend on each other in a circle.")
    job["parallel"] = bool(job.get("parallel"))
    job["max_parallel_tasks"] = _int(job.get("max_parallel_tasks"), 1, 16, 4, "Max parallel tasks")
    if job["parallel"]:
        _validate_parallel_safety(tasks)
    cron = str(job.get("schedule_cron") or "").strip()
    if cron and croniter and not croniter.is_valid(cron):
        raise JobValidationError(f"'{cron}' is not a valid cron expression.")
    job["schedule_cron"] = cron
    job["timeout_seconds"] = _int(job.get("timeout_seconds"), 0, 7 * 86400, 0, "The job timeout")
    job["max_concurrent_runs"] = _int(job.get("max_concurrent_runs"), 1, 10, 1, "Max concurrent runs")
    job["catch_up"] = bool(job.get("catch_up"))
    # parameters
    params, names = [], set()
    for p in job.get("parameters") or []:
        pn = str((p or {}).get("name") or "")
        if not _NAME_RE.match(pn) or pn in names:
            raise JobValidationError(f"Parameter names are letters, digits and '_' (starting with a letter) and must be unique: '{pn}'.")
        names.add(pn)
        allowed = [str(a) for a in (p.get("allowed") or []) if str(a) != ""]
        pat = str(p.get("pattern") or "").strip()
        if pat:
            try:
                re.compile(pat)
            except re.error:
                raise JobValidationError(f"Parameter '{pn}': the pattern is not a valid regular expression.")
        entry = {"name": pn, "default": str(p.get("default") if p.get("default") is not None else ""), "description": str(p.get("description") or "")[:200],
                 "allowed": allowed, "pattern": pat}
        _check_param_value(entry, entry["default"])
        params.append(entry)
    job["parameters"] = params
    for t in tasks:
        for text in _walk_strings(t.get("parameters") or {}):
            for ref in _PARAM_REF.findall(text):
                if ref not in names:
                    raise JobValidationError(f"Task '{t['id']}' uses {{{{ params.{ref} }}}} but the job declares no parameter '{ref}'.")
    # triggers
    triggers = []
    for tr in job.get("triggers") or []:
        kind = str((tr or {}).get("type") or "")
        if kind == "job":
            if not tr.get("job_id") or tr.get("job_id") == job.get("id"):
                raise JobValidationError("A 'job' trigger needs the id of another job.")
            on = tr.get("on") or "success"
            if on not in ("success", "failure", "completion"):
                raise JobValidationError("A 'job' trigger runs on success, failure or completion.")
            triggers.append({"type": "job", "job_id": str(tr["job_id"]), "on": on})
        elif kind == "autoloader":
            if not tr.get("pipeline_id"):
                raise JobValidationError("An 'autoloader' trigger needs a pipeline id.")
            triggers.append({"type": "autoloader", "pipeline_id": str(tr["pipeline_id"]), "min_files": _int(tr.get("min_files"), 1, 100000, 1, "Minimum files")})
        elif kind == "table":
            tb = str(tr.get("table") or "").strip().lower()
            if not _TABLE_RE.match(tb):
                raise JobValidationError("A 'table' trigger names a table as schema.table or catalog.schema.table.")
            triggers.append({"type": "table", "table": tb})
        else:
            raise JobValidationError("A trigger is of type job, autoloader or table.")
    job["triggers"] = triggers
    job["notifications"] = clean_notifications(job.get("notifications"))
    return job


def clean_notifications(rules: Any) -> List[Dict[str, Any]]:
    notes = []
    for n in rules or []:
        on = [e for e in (n or {}).get("on") or [] if e in ("failure", "success", "cancelled")]
        channel = str((n or {}).get("channel") or "")
        target = str((n or {}).get("target") or "").strip()
        if not on or channel not in ("email", "slack", "webhook") or len(target) > 500:
            raise JobValidationError("A notification needs at least one event (failure, success, cancelled) and a channel (email, slack, webhook).")
        if channel == "email":
            addrs = [a.strip() for a in re.split(r"[,;\s]+", target) if a.strip()]
            if not addrs or len(addrs) > 20 or any(not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", a) for a in addrs):
                raise JobValidationError("An email notification needs one to twenty valid addresses.")
            target = ", ".join(addrs)
        notes.append({"on": on, "channel": channel, "target": target})
    return notes


def _owner_may_notify(job: Dict[str, Any]) -> bool:
    """Messages go out with the OWNER's rights: an admin or power user, or the system's own jobs (resolved now, not when saved)."""
    from web.alerts import NOTIFY_ROLES
    try:
        account = _task_account(job_principal(job))
    except ValueError:
        return False
    return account is None or account.get("role") in NOTIFY_ROLES


def check_notification_rights(job: Dict[str, Any], stored: Optional[Dict[str, Any]], user: Dict[str, Any]) -> None:
    """Before a save by `user`: adding or changing a notification needs somebody who may send messages (PermissionError) and an owner
    who may (JobValidationError), otherwise it would never be sent. Keeping or removing stored ones is always allowed."""
    from web.alerts import NOTIFY_ROLES
    before = (stored or {}).get("notifications") or []
    if all(n in before for n in clean_notifications(job.get("notifications"))):
        return
    if user.get("role") not in NOTIFY_ROLES:
        raise PermissionError("Only administrators and power users can set notifications.")
    if not _owner_may_notify(job):
        raise JobValidationError("This job's owner may not send messages, so its notifications would never be sent.")


def _check_param_value(p: Dict[str, Any], value: str) -> None:
    if len(value) > 200:
        raise JobValidationError(f"Parameter '{p['name']}': the value is too long.")
    if p.get("allowed"):
        if value not in p["allowed"]:
            raise JobValidationError(f"Parameter '{p['name']}' must be one of: {', '.join(p['allowed'])}.")
    elif p.get("pattern"):
        if not re.fullmatch(p["pattern"], value):
            raise JobValidationError(f"Parameter '{p['name']}' does not match its pattern.")
    elif not DEFAULT_PARAM_PATTERN.match(value):
        raise JobValidationError(f"Parameter '{p['name']}' may only contain letters, digits and _ . : @ - and spaces "
                                 "(the job owner can declare an allowed list or a pattern to permit more).")


def resolve_run_params(job: Dict[str, Any], supplied: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """The parameter values of one run: the declared defaults overridden by validated supplied values (unknown names are refused)."""
    declared = {p["name"]: p for p in job.get("parameters") or []}
    supplied = supplied or {}
    for k in supplied:
        if k not in declared:
            raise JobValidationError(f"The job has no parameter '{k}'.")
    out = {}
    for name, p in declared.items():
        v = supplied.get(name)
        out[name] = str(p["default"] if v is None else (str(v).lower() if isinstance(v, bool) else v))
        _check_param_value(p, out[name])
    return out


def substitute_params(obj: Any, params: Dict[str, str]) -> Any:
    if isinstance(obj, str):
        return _PARAM_REF.sub(lambda m: params.get(m.group(1), m.group(0)), obj)
    if isinstance(obj, dict):
        return {k: substitute_params(v, params) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute_params(v, params) for v in obj]
    return obj


def should_run(run_if: str, dep_statuses: List[str]) -> bool:
    """Whether a task runs, given how its dependencies ended. A root task (no dependencies) always runs."""
    if not dep_statuses:
        return True
    ok = [s == "SUCCESS" for s in dep_statuses]
    failed = [s in ("FAILED",) for s in dep_statuses]
    return {
        "all_success": all(ok),
        "all_done": True,
        "at_least_one_failed": any(failed),
        "all_failed": all(failed),
        "at_least_one_success": any(ok),
        "none_failed": not any(failed),
    }.get(run_if, all(ok))


def topological_sort_tasks(tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    task_map = {t["id"]: t for t in tasks}
    in_degree = {t["id"]: len(t.get("depends_on", [])) for t in tasks}
    graph = {t["id"]: [] for t in tasks}
    for t in tasks:
        for dep in t.get("depends_on", []):
            if dep in graph:
                graph[dep].append(t["id"])

    queue = [t_id for t_id, deg in in_degree.items() if deg == 0]
    sorted_tasks = []

    while queue:
        curr = queue.pop(0)
        sorted_tasks.append(task_map[curr])
        for child in graph[curr]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    if len(sorted_tasks) != len(tasks):
        logger.warning("Cycle detected or missing dependencies in task graph; falling back to declaration order.")
        return tasks
    return sorted_tasks


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _task_result(task: Dict[str, Any], status: str, message: str, started: Optional[str] = None, duration: float = 0.0, **extra) -> Dict[str, Any]:
    name = task.get("name", task["id"])
    ttype = task.get("type", "sql")
    r = {"task_id": task["id"], "task_name": name, "name": name, "task_type": ttype, "type": ttype, "status": status,
         "started_at": started or _now(), "finished_at": _now(), "duration_sec": duration, "output_log": message, "output": message}
    r.update(extra)
    return r


# ---------------------------------------------------------------- active runs (cancel), state

_active: Dict[str, Dict[str, Any]] = {}
_active_lock = threading.Lock()


def _trigger_detail(ctx: Dict[str, Any]) -> Optional[str]:
    """What started a run beyond its trigger: the job chain of an event trigger, and the person a shared job was started by."""
    detail = {"depth": ctx["depth"], "chain": ctx["chain"]} if ctx.get("depth") else {}
    if ctx.get("started_by"):
        detail["started_by"] = str(ctx["started_by"])
    return json.dumps(detail) if detail else None


def graph_snapshot(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The task graph as it was when a run started (a job can be edited later): id, name, type, depends_on, position."""
    return [{"id": t["id"], "name": t.get("name", t["id"]), "type": t.get("type", "sql"), "depends_on": list(t.get("depends_on") or []),
             **({"position": t["position"]} if t.get("position") else {})} for t in job.get("tasks", [])]


def _save_progress(run_id: str, task_runs: List[Dict[str, Any]], current: Optional[Dict[str, Any]] = None, running: Optional[List[Dict[str, Any]]] = None) -> None:
    """Writes the finished tasks (and whichever ones are running right now -- one at a time for a sequential run via `current`, or several at once
    for a parallel one via `running`) into the run row, so a live view sees a run advance instead of only its end."""
    summary = [{"id": tr["task_id"], "name": tr["task_name"], "type": tr["task_type"], "status": tr["status"], "duration_sec": tr["duration_sec"],
                "attempts": tr.get("attempt_count", 1)} for tr in task_runs]
    for c in ([current] if current else []) + (running or []):
        summary.append({"id": c["id"], "name": c.get("name", c["id"]), "type": c.get("type", "sql"), "status": "RUNNING",
                        "started_at": _now(), "duration_sec": 0, "attempts": 0})
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as sconn:
            sconn.execute("UPDATE job_runs SET tasks_summary = ?, tasks_detail = ? WHERE run_id = ? AND status = 'RUNNING'", (json.dumps(summary), json.dumps(task_runs), run_id))
    except Exception as exc:
        logger.warning(f"could not save the progress of {run_id}: {exc}")


def running_count(job_id: str) -> int:
    with _active_lock:
        return sum(1 for a in _active.values() if a["job_id"] == job_id)


def _interrupt(conn) -> None:
    try:
        getattr(conn, "con", conn).interrupt()
    except Exception:
        pass


def cancel_run(run_id: str) -> bool:
    """Asks a running run to stop: no further task or retry starts, and every currently-running SQL statement is interrupted (one connection for a
    sequential run, or however many parallel tasks are in flight for a parallel one -- see _active[run_id]['conns']). False if it is not running."""
    with _active_lock:
        a = _active.get(run_id)
        conns = set(a["conns"]) if a else set()
    if not a:
        return False
    a["cancel"].set()
    for c in conns:
        _interrupt(c)
    return True


def _state_get(key: str) -> Optional[str]:
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as c:
            r = c.execute("SELECT value FROM workflow_state WHERE key = ?", (key,)).fetchone()
            return r[0] if r else None
    except Exception:
        return None


def _state_set(key: str, value: str) -> None:
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as c:
            c.execute("INSERT INTO workflow_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    except Exception as exc:
        logger.warning(f"could not save workflow state {key}: {exc}")


def mark_orphaned_runs() -> int:
    """Runs left RUNNING by a process that died: they are not running any more. Called once when the scheduler starts."""
    with _active_lock:
        live = set(_active)
    try:
        with sqlite3.connect(DB_PATH, timeout=10.0) as c:
            rows = [r[0] for r in c.execute("SELECT run_id FROM job_runs WHERE status = 'RUNNING'") if r[0] not in live]
            for rid in rows:
                c.execute("UPDATE job_runs SET status = 'FAILED', finished_at = ? WHERE run_id = ?", (_now(), rid))
            return len(rows)
    except Exception:
        return 0


# ---------------------------------------------------------------- one attempt, with retries

def _run_attempt(task: Dict[str, Any], conn, principal, timeout: int) -> Dict[str, Any]:
    task["_timeout"] = timeout or 0                        # a step that can stop itself (quality) does so before it is abandoned
    if not timeout:
        return execute_task(task, conn, principal=principal)
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(execute_task, task, conn, principal)
    try:
        return fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        _interrupt(conn)                                    # a SQL statement stops; anything else is abandoned and its result ignored
        ex.shutdown(wait=False)
        return _task_result(task, "FAILED", f"Timed out after {timeout}s.", duration=float(timeout), timed_out=True)
    finally:
        ex.shutdown(wait=False)


def _execute_with_retries(task: Dict[str, Any], conn, principal, cancel: threading.Event, deadline: Optional[float]) -> Dict[str, Any]:
    retries = int(task.get("retries") or 0)
    delay = int(task.get("retry_delay_seconds") if task.get("retry_delay_seconds") is not None else 30)
    backoff = float(task.get("retry_backoff") or 2)
    attempts: List[Dict[str, Any]] = []
    res: Dict[str, Any] = {}
    for n in range(1, retries + 2):
        timeout = int(task.get("timeout_seconds") or 0)
        if deadline is not None:                            # the job's own timeout also bounds every attempt
            left = math.ceil(deadline - time.time())
            if left <= 0:
                res = _task_result(task, "FAILED", "The job timed out before this task could run.", timed_out=True)
                break
            timeout = min(timeout, left) if timeout else left
        res = _run_attempt(task, conn, principal, timeout)
        attempts.append({"attempt": n, "status": res["status"], "started_at": res.get("started_at"), "duration_sec": res.get("duration_sec"),
                         "error": (res.get("output_log") or "")[:300] if res["status"] != "SUCCESS" else None})
        if res["status"] == "SUCCESS" or cancel.is_set() or n > retries:
            break
        wait = min(3600.0, delay * (backoff ** (n - 1)))
        logger.info(f"Task {task['id']} attempt {n} failed; retrying in {wait:.0f}s")
        end = time.time() + wait
        while time.time() < end and not cancel.is_set():
            time.sleep(min(0.5, max(0.0, end - time.time())))
        if cancel.is_set():
            break
    res["attempts"] = attempts
    res["attempt_count"] = len(attempts)
    return res


# ---------------------------------------------------------------- notifications

def _notify(job: Dict[str, Any], run: Dict[str, Any]) -> List[Dict[str, Any]]:
    event = {"SUCCESS": "success", "CANCELLED": "cancelled"}.get(run["status"], "failure")
    sent: List[Dict[str, Any]] = []
    rules = [n for n in job.get("notifications") or [] if event in n.get("on", [])]
    if not rules:
        return sent
    if not _owner_may_notify(job):
        from web import deliveries
        deliveries.record_refused(rules, {"source": "job", "source_id": job.get("id", ""), "owner": job.get("owner") or ""})
        return [{"channel": r["channel"], "target": r.get("target", ""), "ok": False,
                 "error": "Not sent: only a job whose owner is an administrator or power user sends messages."} for r in rules]
    bad = [t for t in run["task_runs"] if t["status"] == "FAILED"]
    lines = [f"Job '{job['name']}' finished {run['status']} in {run['duration_sec']}s (run {run['run_id']}, trigger {run['trigger']})."]
    for t in bad[:5]:
        lines.append(f"- {t['task_name']}: {(t.get('output_log') or '')[:300].strip().splitlines()[-1] if (t.get('output_log') or '').strip() else 'failed'}")
    text = "\n".join(lines)
    title = f"Job {job['name']}: {run['status']}"
    delivery = {"source": "job", "source_id": job.get("id", ""), "owner": job.get("owner") or ""}
    for rule in rules:
        entry = {"channel": rule["channel"], "target": rule.get("target", ""), "ok": False, "error": None}
        try:
            if rule["channel"] == "email":
                from web import email_reports
                res = email_reports.send_email([a.strip() for a in rule["target"].split(",") if a.strip()], title,
                                               "<pre style='font-family:monospace'>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</pre>", text,
                                               delivery=delivery)
            elif rule["channel"] == "slack":
                from web import slack_integration
                res = slack_integration.send_notification(text, webhook_id=rule["target"] or None, title=title,
                                                          color="#36a64f" if event == "success" else "#d9534f", delivery=delivery)
            else:
                from web import webhook_alerts
                res = webhook_alerts.send_webhook(rule["target"], title, text, data={"job_id": job["id"], "run_id": run["run_id"], "status": run["status"]},
                                                  severity="info" if event == "success" else "error", delivery=delivery)
            entry["ok"] = bool((res or {}).get("success"))
            entry["error"] = None if entry["ok"] else str((res or {}).get("error") or "not delivered")[:200]
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        sent.append(entry)
    return sent


# ---------------------------------------------------------------- the run

def _run_one_parallel_task(raw: Dict[str, Any], run_params: Dict[str, str], run_id: str, principal, cancel: threading.Event,
                           deadline: Optional[float], base_ok: Dict[str, Dict[str, Any]], repair_of: Optional[str],
                           deps_results: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """One task of a parallel run (see _run_tasks_parallel), on its own fresh connection -- concurrent tasks never share a DuckDB
    connection, unlike the sequential branch of run_pipeline, which this otherwise mirrors task by task."""
    task = substitute_params(raw, run_params)
    deps = raw.get("depends_on") or []
    if cancel.is_set():
        return _task_result(task, "CANCELLED", "The run was cancelled before this task started.")
    if deadline is not None and time.time() >= deadline:
        return _task_result(task, "SKIPPED", "The job timed out before this task started.", _job_timeout=True)
    if raw["id"] in base_ok:
        res = dict(base_ok[raw["id"]])
        res.update(reused_from=repair_of, output_log=f"Reused from run {repair_of} (it had succeeded): {res.get('output_log', '')[:200]}")
        res["output"] = res["output_log"]
        return res
    if not should_run(raw.get("run_if", "all_success"), [deps_results[d]["status"] for d in deps if d in deps_results]):
        dep_desc = ", ".join(f"{d}={deps_results[d]['status']}" for d in deps if d in deps_results)
        return _task_result(task, "SKIPPED", f"Skipped: run_if '{raw.get('run_if', 'all_success')}' is not met ({dep_desc}).")
    conn = None
    try:
        import duckrun
        conn = duckrun.connect(WAREHOUSE_DIR, read_only=False)
        with _active_lock:
            a = _active.get(run_id)
            if a is not None:
                a["conns"].add(conn)
        res = _execute_with_retries(task, conn, principal, cancel, deadline)
        if cancel.is_set() and res["status"] != "SUCCESS":
            res["status"] = "CANCELLED"
        if res.get("timed_out") and deadline is not None and time.time() >= deadline - 1:
            res["_job_timeout"] = True
        return res
    finally:
        if conn is not None:
            with _active_lock:
                a = _active.get(run_id)
                if a is not None:
                    a["conns"].discard(conn)
            try:
                conn.close()
            except Exception:
                pass


def _run_tasks_parallel(job: Dict[str, Any], tasks: List[Dict[str, Any]], run_params: Dict[str, str], run_id: str, principal,
                        cancel: threading.Event, deadline: Optional[float], base_ok: Dict[str, Dict[str, Any]],
                        repair_of: Optional[str]) -> Any:
    """Runs `tasks` respecting depends_on: any task whose dependencies are all resolved is dispatched at once, bounded by
    job['max_parallel_tasks']. validate_job already refused to save this job if two tasks that could ever be dispatched together this
    way (no dependency path between them, in either direction) write to the same table, so this never has to reason about that itself
    -- it only has to schedule. Returns (results_by_task_id, task_runs_in_completion_order)."""
    task_map = {t["id"]: t for t in tasks}
    remaining_deps = {t["id"]: set(t.get("depends_on") or []) for t in tasks}
    dependents: Dict[str, List[str]] = {t["id"]: [] for t in tasks}
    for t in tasks:
        for d in t.get("depends_on") or []:
            dependents.setdefault(d, []).append(t["id"])
    results: Dict[str, Dict[str, Any]] = {}
    task_runs: List[Dict[str, Any]] = []
    running: Dict[str, Dict[str, Any]] = {}
    max_workers = max(1, int(job.get("max_parallel_tasks") or 4))
    pending: Dict[concurrent.futures.Future, str] = {}

    def submit(pool, tid):
        raw = task_map[tid]
        deps_results = {d: results[d] for d in (raw.get("depends_on") or []) if d in results}
        running[tid] = raw
        _save_progress(run_id, task_runs, running=list(running.values()))
        fut = pool.submit(_run_one_parallel_task, raw, run_params, run_id, principal, cancel, deadline, base_ok, repair_of, deps_results)
        pending[fut] = tid

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"job-{job['id']}") as pool:
        for tid, deps in remaining_deps.items():
            if not deps:
                submit(pool, tid)
        while pending:
            done, _ = concurrent.futures.wait(list(pending), return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                tid = pending.pop(fut)
                res = fut.result()
                running.pop(tid, None)
                results[tid] = res
                task_runs.append(res)
                _save_progress(run_id, task_runs, running=list(running.values()))
                for child in dependents.get(tid, []):
                    remaining_deps[child].discard(tid)
                    if not remaining_deps[child] and child not in results and all(pending.get(f) != child for f in pending):
                        submit(pool, child)
    return results, task_runs


def run_pipeline(job_id: str, trigger: str = "MANUAL", conn=None, principal=None, params: Optional[Dict[str, Any]] = None,
                 run_id: Optional[str] = None, repair_of: Optional[str] = None, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    job = copy.deepcopy(get_job(job_id))                 # a copy: load_jobs can hand out DEFAULT_JOBS itself
    for _t in (job or {}).get("tasks") or []:
        _t["_job_id"] = job_id                           # a quality step records its run as this job's (not saved: a run never saves the job)
    if not job:
        raise ValueError(f"Job {job_id} not found")
    principal = principal or job_principal(job)
    ctx = ctx or {"depth": 0, "chain": [job_id]}
    run_id = run_id or f"run_{uuid.uuid4().hex[:8]}"
    started_at = _now()
    base = None
    if repair_of:
        base = get_run_detail(repair_of)
        if not base or base["job_id"] != job_id or base["status"] not in ("FAILED", "CANCELLED", "TIMEOUT"):
            raise ValueError("Only a failed or cancelled run of this job can be repaired.")
        params = json.loads(base.get("run_params") or "{}")
    run_params = resolve_run_params(job, params)

    if running_count(job_id) >= int(job.get("max_concurrent_runs") or 1):
        with sqlite3.connect(DB_PATH) as sconn:
            sconn.execute("INSERT INTO job_runs (run_id, job_id, job_name, trigger, status, started_at, finished_at, duration_sec, tasks_summary, tasks_detail, run_params, trigger_detail) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (run_id, job["id"], job["name"], trigger.upper(), "SKIPPED", started_at, started_at, 0.0, "[]", "[]",
                                                             json.dumps(run_params), "skipped: the maximum number of concurrent runs is already running"))
        return {"run_id": run_id, "job_id": job["id"], "job_name": job["name"], "trigger": trigger.upper(), "status": "SKIPPED", "started_at": started_at,
                "finished_at": started_at, "duration_sec": 0.0, "task_runs": [], "message": "Skipped: the maximum number of concurrent runs is already running."}

    if conn is None:
        import duckrun
        conn = duckrun.connect(WAREHOUSE_DIR, read_only=False)
    cancel = threading.Event()
    with _active_lock:
        # `conns`: every connection a running SQL statement could be on right now, for cancel_run to interrupt. A sequential run has
        # exactly one (the shared `conn`); a parallel run starts with none and each task adds/removes its own as it runs (see
        # _run_one_parallel_task) -- `conn` itself is never used to execute a task in that mode, only kept for introspection.
        _active[run_id] = {"job_id": job_id, "cancel": cancel, "conn": conn, "conns": (set() if job.get("parallel") else {conn}), "started_at": started_at}
    start_time = time.perf_counter()
    with sqlite3.connect(DB_PATH) as sconn:
        sconn.execute("""
            INSERT INTO job_runs (run_id, job_id, job_name, trigger, status, started_at, finished_at, duration_sec, tasks_summary, tasks_detail,
                                  run_params, parent_run_id, trigger_detail, graph)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (run_id, job["id"], job["name"], trigger.upper(), "RUNNING", started_at, None, 0.0, "[]", "[]", json.dumps(run_params), repair_of,
              _trigger_detail(ctx), json.dumps(graph_snapshot(job))))
    deadline = time.time() + int(job["timeout_seconds"]) if job.get("timeout_seconds") else None
    results: Dict[str, Dict[str, Any]] = {}
    task_runs: List[Dict[str, Any]] = []
    job_timed_out = False
    base_ok = {t["task_id"]: t for t in (base or {}).get("tasks_detail", []) if t.get("status") == "SUCCESS"}
    try:
        if job.get("parallel"):
            results, task_runs = _run_tasks_parallel(job, job.get("tasks", []), run_params, run_id, principal, cancel, deadline, base_ok, repair_of)
            job_timed_out = any(r.get("_job_timeout") for r in task_runs)
        else:
            for raw in topological_sort_tasks(job.get("tasks", [])):
                task = substitute_params(raw, run_params)
                deps = raw.get("depends_on") or []
                if cancel.is_set():
                    res = _task_result(task, "CANCELLED", "The run was cancelled before this task started.")
                elif deadline is not None and time.time() >= deadline:
                    job_timed_out = True
                    res = _task_result(task, "SKIPPED", "The job timed out before this task started.")
                elif raw["id"] in base_ok:
                    res = dict(base_ok[raw["id"]])
                    res.update(reused_from=repair_of, output_log=f"Reused from run {repair_of} (it had succeeded): {res.get('output_log', '')[:200]}")
                    res["output"] = res["output_log"]
                elif not should_run(raw.get("run_if", "all_success"), [results[d]["status"] for d in deps if d in results]):
                    dep_desc = ", ".join(f"{d}={results[d]['status']}" for d in deps if d in results)
                    res = _task_result(task, "SKIPPED", f"Skipped: run_if '{raw.get('run_if', 'all_success')}' is not met ({dep_desc}).")
                else:
                    _save_progress(run_id, task_runs, task)
                    res = _execute_with_retries(task, conn, principal, cancel, deadline)
                    if cancel.is_set() and res["status"] != "SUCCESS":
                        res["status"] = "CANCELLED"
                    if res.get("timed_out") and deadline is not None and time.time() >= deadline - 1:
                        job_timed_out = True
                results[raw["id"]] = res
                task_runs.append(res)
                _save_progress(run_id, task_runs)
    except Exception as exc:                                    # an engine error must not leave the run RUNNING forever
        logger.error(f"Run {run_id} of {job_id} failed in the engine: {exc}", exc_info=True)
        task_runs.append(_task_result({"id": "_engine", "name": "Engine"}, "FAILED", f"Internal error: {exc}"))
    finally:
        with _active_lock:
            _active.pop(run_id, None)

    if cancel.is_set():
        overall = "CANCELLED"
    elif job_timed_out:
        overall = "TIMEOUT"
    elif any(t["status"] == "FAILED" for t in task_runs):
        overall = "FAILED"
    else:
        overall = "SUCCESS"
    finished_at = _now()
    duration = round(time.perf_counter() - start_time, 2)
    summary = [{"id": tr["task_id"], "name": tr["task_name"], "type": tr["task_type"], "status": tr["status"], "duration_sec": tr["duration_sec"],
                "attempts": tr.get("attempt_count", 1)} for tr in task_runs]
    result = {"run_id": run_id, "job_id": job["id"], "job_name": job["name"], "trigger": trigger.upper(), "status": overall, "started_at": started_at,
              "finished_at": finished_at, "duration_sec": duration, "task_runs": task_runs, "parameters": run_params}
    notes = []
    try:
        notes = _notify(job, result)
    except Exception as exc:
        logger.warning(f"notifications of {run_id} failed: {exc}")
    with sqlite3.connect(DB_PATH) as sconn:
        sconn.execute("UPDATE job_runs SET status = ?, finished_at = ?, duration_sec = ?, tasks_summary = ?, tasks_detail = ?, notifications = ? WHERE run_id = ?",
                      (overall, finished_at, duration, json.dumps(summary), json.dumps(task_runs), json.dumps(notes), run_id))
    result["notifications"] = notes
    try:
        _baseline_table_triggers(job)                 # this run's own writes must not fire its own table triggers
        fire_event({"type": "job", "job_id": job_id, "status": overall}, ctx)
    except Exception as exc:
        logger.warning(f"post-run triggers of {run_id} failed: {exc}")
    return result


def start_run_in_background(job_id: str, trigger: str = "MANUAL", params: Optional[Dict[str, Any]] = None, repair_of: Optional[str] = None,
                            ctx: Optional[Dict[str, Any]] = None) -> str:
    """Starts a run on its own thread and returns its run id at once (the run row exists as soon as it starts; poll get_run_detail)."""
    job = get_job(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found")
    if not repair_of:
        resolve_run_params(job, params)                     # refuse bad parameters before starting anything
    run_id = f"run_{uuid.uuid4().hex[:8]}"

    def target():
        try:
            run_pipeline(job_id, trigger=trigger, params=params, run_id=run_id, repair_of=repair_of, ctx=ctx)
        except Exception as exc:
            logger.error(f"Background run {run_id} of {job_id} failed: {exc}")
    threading.Thread(target=target, name=f"job-{job_id}", daemon=True).start()
    end = time.time() + 5                                   # the caller may look the run up at once: wait until its row exists
    while time.time() < end and not get_run_detail(run_id):
        time.sleep(0.05)
    return run_id


# ---------------------------------------------------------------- triggers

def _table_dir(table: str) -> Optional[str]:
    parts = table.split(".")
    if len(parts) == 3:
        cand = os.path.join(WAREHOUSE_DIR, "catalogs", parts[0], parts[1], parts[2])
        return cand if os.path.isdir(cand) else (os.path.join(WAREHOUSE_DIR, parts[1], parts[2]) if parts[0] == "warehouse" else None)
    path = resolve_table_path(table)
    return path if os.path.isdir(path) else None


def _table_version(table: str) -> Optional[int]:
    d = _table_dir(table)
    if not d:
        return None
    log = os.path.join(d, "_delta_log")
    try:
        nums = [int(f.split(".")[0]) for f in os.listdir(log) if f.endswith(".json") and f.split(".")[0].isdigit()]
    except OSError:
        return None
    return max(nums) if nums else None


def _baseline_table_triggers(job: Dict[str, Any]) -> None:
    for tr in job.get("triggers") or []:
        if tr.get("type") == "table":
            v = _table_version(tr["table"])
            if v is not None:
                _state_set(f"table:{job['id']}:{tr['table']}", str(v))


def check_table_triggers() -> List[str]:
    """Fires the jobs whose watched Delta table has a new version since the last look. The first look only records the version."""
    fired = []
    for job in load_jobs():
        if not job.get("enabled", False):
            continue
        for tr in job.get("triggers") or []:
            if tr.get("type") != "table":
                continue
            v = _table_version(tr["table"])
            if v is None:
                continue
            key = f"table:{job['id']}:{tr['table']}"
            last = _state_get(key)
            _state_set(key, str(v))
            if last is not None and int(last) != v:
                fire_event({"type": "table", "table": tr["table"], "version": v}, only_job=job["id"])
                fired.append(job["id"])
    return fired


def fire_event(event: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None, only_job: Optional[str] = None) -> List[str]:
    """Starts every enabled job with a matching trigger, each on its own thread. Chains are bounded (depth and no job twice in a chain)."""
    ctx = ctx or {"depth": 0, "chain": []}
    started = []
    for job in load_jobs():
        if not job.get("enabled", False) or (only_job and job["id"] != only_job):
            continue
        for tr in job.get("triggers") or []:
            hit = False
            if event["type"] == "job" and tr["type"] == "job" and tr["job_id"] == event["job_id"]:
                hit = tr["on"] == "completion" or (tr["on"] == "success" and event["status"] == "SUCCESS") or (
                    tr["on"] == "failure" and event["status"] in ("FAILED", "TIMEOUT"))
            elif event["type"] == "autoloader" and tr["type"] == "autoloader" and tr["pipeline_id"] == event["pipeline_id"]:
                hit = event.get("files", 0) >= tr.get("min_files", 1)
            elif event["type"] == "table" and tr["type"] == "table" and tr["table"] == event["table"]:
                hit = True
            if not hit:
                continue
            if event["type"] == "job" and not may_follow(job, event["job_id"]):
                logger.warning(f"Not starting job {job['id']}: its owner may not see job {event['job_id']}.")
                continue
            if ctx["depth"] + 1 > MAX_CHAIN_DEPTH or job["id"] in ctx["chain"]:
                logger.warning(f"Not starting job {job['id']} from {event}: the trigger chain would loop or is too deep ({ctx['chain']}).")
                continue
            try:
                start_run_in_background(job["id"], trigger=f"EVENT:{event['type']}", ctx={"depth": ctx["depth"] + 1, "chain": ctx["chain"] + [job["id"]]})
                started.append(job["id"])
            except Exception as exc:
                logger.warning(f"Could not start job {job['id']} from {event}: {exc}")
            break
    return started


# ---------------------------------------------------------------- history

def get_job_runs(job_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    init_runs_db()
    with sqlite3.connect(DB_PATH) as sconn:
        sconn.row_factory = sqlite3.Row
        cols = "run_id, job_id, job_name, trigger, status, started_at, finished_at, duration_sec, tasks_summary, parent_run_id"
        if job_id:
            cursor = sconn.execute(f"SELECT {cols} FROM job_runs WHERE job_id = ? ORDER BY started_at DESC, rowid DESC LIMIT ?", (job_id, limit))
        else:
            cursor = sconn.execute(f"SELECT {cols} FROM job_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,))
        runs = []
        for r in cursor.fetchall():
            d = dict(r)
            try:
                d["tasks_summary"] = json.loads(d.get("tasks_summary") or "[]")
            except Exception:
                d["tasks_summary"] = []
            runs.append(d)
        return runs


def recent_runs_by_job(limit: int = 10) -> Dict[str, List[Dict[str, Any]]]:
    """The last `limit` runs of every job, oldest first (one query): what the workflows table draws its sparklines from."""
    init_runs_db()
    out: Dict[str, List[Dict[str, Any]]] = {}
    with sqlite3.connect(DB_PATH) as sconn:
        sconn.row_factory = sqlite3.Row
        rows = sconn.execute(
            "SELECT run_id, job_id, status, trigger, started_at, duration_sec FROM ("
            " SELECT run_id, job_id, status, trigger, started_at, duration_sec, rowid AS rid, ROW_NUMBER() OVER (PARTITION BY job_id ORDER BY started_at DESC, rowid DESC) AS rn FROM job_runs"
            ") WHERE rn <= ? ORDER BY job_id, started_at ASC, rid ASC", (int(limit),)).fetchall()
    for r in rows:
        out.setdefault(r["job_id"], []).append(dict(r))
    return out


def next_run_at(job: Dict[str, Any], now: Optional[datetime.datetime] = None) -> Optional[str]:
    """When the cron schedule fires next (server local time, like the scheduler), or None: no schedule, a paused job or no croniter."""
    cron = (job.get("schedule_cron") or "").strip()
    if not cron or not croniter or not job.get("enabled", False):
        return None
    try:
        return croniter(cron, now or datetime.datetime.now()).get_next(datetime.datetime).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return None


def get_run_detail(run_id: str) -> Optional[Dict[str, Any]]:
    init_runs_db()
    with sqlite3.connect(DB_PATH) as sconn:
        sconn.row_factory = sqlite3.Row
        row = sconn.execute("SELECT * FROM job_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        for key, default in (("tasks_summary", []), ("tasks_detail", []), ("notifications", []), ("graph", [])):
            try:
                d[key] = json.loads(d.get(key) or json.dumps(default))
            except Exception:
                d[key] = default
        d["running"] = d["run_id"] in _active
        return d


# ---------------------------------------------------------------- scheduler

async def _run_job_async(job_id: str, trigger: str):
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, run_pipeline, job_id, trigger)
    except Exception as e:
        logger.error(f"Background execution of job {job_id} failed: {e}")


_last_cron_check: Dict[str, datetime.datetime] = {}


def _cron_due(job: Dict[str, Any], now: datetime.datetime) -> bool:
    """Whether a cron tick has passed since the last look. Without catch_up a tick missed while the studio was down is skipped;
    with it the last look is remembered across restarts and a missed tick runs once."""
    cron_expr = (job.get("schedule_cron") or "").strip()
    if not cron_expr or not croniter:
        return False
    job_id = job["id"]
    last = _last_cron_check.get(job_id)
    if last is None:
        saved = _state_get(f"cron:{job_id}") if job.get("catch_up") else None
        try:
            last = datetime.datetime.fromisoformat(saved) if saved else now
        except ValueError:
            last = now
        _last_cron_check[job_id] = last
    next_time = croniter(cron_expr, last).get_next(datetime.datetime)
    if now >= next_time:
        _last_cron_check[job_id] = now
        _state_set(f"cron:{job_id}", now.isoformat())
        return True
    if job.get("catch_up") and _state_get(f"cron:{job_id}") is None:
        _state_set(f"cron:{job_id}", last.isoformat())
    return False


async def cron_scheduler_loop():
    logger.info("Starting localspark workflow scheduler loop...")
    orphaned = await asyncio.to_thread(mark_orphaned_runs)
    if orphaned:
        logger.warning(f"Marked {orphaned} run(s) left RUNNING by a previous process as FAILED.")
    while True:
        try:
            now = datetime.datetime.now()
            for job in load_jobs():
                if not job.get("enabled", False):
                    continue
                try:
                    if _cron_due(job, now):
                        logger.info(f"Cron triggering scheduled job: {job['name']} ({job['id']})")
                        asyncio.create_task(_run_job_async(job["id"], trigger="CRON"))
                except Exception as e:
                    logger.warning(f"Error evaluating the schedule of job {job['id']}: {e}")
            await asyncio.to_thread(check_table_triggers)
            from web import remote_logs, scan_pins
            await asyncio.to_thread(scan_pins.prune)
            await asyncio.to_thread(remote_logs.prune)
            from web import app_forms
            await asyncio.to_thread(app_forms.prune)
            from web import deliveries
            await asyncio.to_thread(deliveries.prune)
            from web import llm_gateway
            await asyncio.to_thread(llm_gateway.prune)
        except Exception as e:
            logger.error(f"Error in scheduler loop: {e}")

        await asyncio.sleep(15)
