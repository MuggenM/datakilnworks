"""
Building the supplier portal's copies (proposals/supplier-portal.md §6, §7): a dataset's `source_sql` is run AS THE AUDIENCE, never
as the job's owner and never exempt, so the audience's grants, row filters (incl. attribute mode with the group's values) and masks
decide the content. The result is profiled (columns, types, the tags the copy gets, the masks and row filters that applied, ...) and
compared with the approved profile; only an unchanged profile is written, as a new Delta version of the copy, vacuumed at once with
zero retention so no earlier version stays readable.

* `audience_principal(gid)` / `audience_user(gid)`: the synthetic identity of an audience (role `external`, member of the audience
  group only, no user id). `groups.group_ids_for` honours `_audience_group`; such a dict never comes from an HTTP request.
* `compute()` writes nothing. `write_copy()` writes the copy and its tags. `run_task()` is the `materialize` job task: it decides by
  the release state, records a `portal_builds` row and an audit row either way.
* Each dataset owns one managed job `portal_<dataset id>` (owner `system`, `managed_by: "portal"`) on the dataset's schedule; the
  jobs API refuses to change or delete it (app.py).
"""

import hashlib
import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import pyarrow as pa

from web import portal_store

logger = logging.getLogger("localspark.portal_build")

AUDIENCE_PREFIX = "\0audience:"


def audience_principal(gid: str):
    from web.governance.policies import Principal
    return Principal(username=AUDIENCE_PREFIX + gid, role="external", user_id="", groups=frozenset({gid}))


def audience_user(gid: str) -> Dict[str, Any]:
    return {"id": "", "username": AUDIENCE_PREFIX + gid, "role": "external", "_audience_group": gid}


@dataclass
class BuildResult:
    table: Optional[pa.Table]
    rows: int
    profile: Dict[str, Any] = field(default_factory=dict)
    profile_hash: str = ""
    gov_version: int = 0
    state_hash: str = ""
    error: Optional[str] = None
    tags: Dict[str, Dict[str, str]] = field(default_factory=dict)


# ---------------------------------------------------------------- hashes

def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def profile_hash(profile: Dict[str, Any]) -> str:
    """sha256 of the canonical profile WITHOUT the row count: a changed number of rows is not drift."""
    return _sha({k: v for k, v in profile.items() if k != "rows"})


def source_hash(dataset: Dict[str, Any]) -> str:
    return hashlib.sha256(dataset["source_sql"].encode()).hexdigest()


def audience_state_hash(gid: str) -> str:
    """Everything outside the policies that decides what the audience may read: its table/schema grants, catalog permissions and the
    principal attributes of its group. A change here makes a copy stale even though the governance version did not move."""
    from web import auth
    from web.governance import store
    c = auth.get_db_connection()
    try:
        grants = [tuple(r) for r in c.execute("""SELECT resource_type, resource_id, permission FROM resource_grants
                                                 WHERE principal_type = 'group' AND principal_id = ? ORDER BY 1, 2, 3""", (gid,))]
        cats = [tuple(r) for r in c.execute("SELECT catalog_id, permission FROM catalog_permissions WHERE user_id = ? ORDER BY 1, 2", (f"group:{gid}",))]
    finally:
        c.close()
    g = store.get_db()
    try:
        attrs = [tuple(r) for r in g.execute("""SELECT attribute_key, attribute_value FROM principal_attributes
                                               WHERE principal_type = 'group' AND principal_value = ? ORDER BY 1, 2""", (gid,))]
    finally:
        g.close()
    return _sha({"grants": grants, "catalogs": cats, "attributes": attrs})


# ---------------------------------------------------------------- tags of the copy

def copy_tags(dataset: Dict[str, Any], raw_con) -> Dict[str, Dict[str, str]]:
    """{copy column: {tag: value}}: every effective tag of every source column an output column is derived from (a classification
    stays visible on the copy, also for a masked or computed column). Table-level tags of the sources are NOT carried over: a row
    filter bound to one would apply to the copy on a column the copy may not have, and the copy is already filtered for its audience."""
    import sqlglot
    from web.governance import enforce, propagate, tags
    from web.governance.policies import Principal
    stmt = sqlglot.parse_one(dataset["source_sql"], read="duckdb")
    ctx = enforce._Ctx(raw_con, Principal.system(), False, False, False, "warehouse", "main")
    plan = propagate._projection_plan(stmt, ctx)
    out: Dict[str, Dict[str, str]] = {}
    for col in dataset["columns"]:
        sources, _direct = plan.get(col) or next((v for k, v in plan.items() if k.lower() == col.lower()), ([], False))
        merged: Dict[str, str] = {}
        for ident, src_col in sources:
            eff = tags.effective_tags(ident[0], ident[1], ident[2], [src_col]).get(src_col, {})
            for key, v in eff.items():
                if v.get("level") == "column":
                    merged.setdefault(key, v["value"])
        out[col] = dict(sorted(merged.items()))
    return out


def _apply_copy_tags(dataset: Dict[str, Any], wanted: Dict[str, Dict[str, str]]) -> None:
    """Sets the copy's propagated column tags to `wanted`, touching only what differs (every set_tag bumps the governance version, and
    an unchanged rebuild must not make every other copy stale)."""
    from web.governance import tags
    slug = portal_store.audience_slug(dataset["audience_group_id"])
    have: Dict[tuple, str] = {}
    for a in tags.list_assignments(catalog=portal_store.CATALOG_ID, limit=100000):
        if a.get("schema_name") == slug and a.get("table_name") == dataset["name"] and a.get("column_name") and a.get("source") == "propagated":
            have[(a["column_name"], a["tag_key"])] = a.get("tag_value") or ""
    want = {(c.lower(), k): v for c, kv in wanted.items() for k, v in kv.items()}
    for (col, key), value in want.items():
        if have.get((col, key)) != value:
            tags.set_tag(catalog=portal_store.CATALOG_ID, schema_name=slug, table_name=dataset["name"], column_name=col,
                         tag_key=key, tag_value=value, actor="portal-build", source="propagated")
    for (col, key) in have:
        if (col, key) not in want:
            tags.unset_tag(catalog=portal_store.CATALOG_ID, schema_name=slug, table_name=dataset["name"], column_name=col,
                           tag_key=key, actor="portal-build")


# ---------------------------------------------------------------- compute / write

def _raw(conn):
    return getattr(conn, "con", conn)


def _denied_tables(dataset: Dict[str, Any], user: Dict[str, Any]) -> List[str]:
    import sqlglot
    from sqlglot import exp
    from web import table_access
    out = []
    stmt = sqlglot.parse_one(dataset["source_sql"], read="duckdb")
    ctes = {c.alias_or_name.lower() for c in stmt.find_all(exp.CTE)}
    for t in stmt.find_all(exp.Table):
        if not t.name or (not t.db and t.name.lower() in ctes):
            continue
        cat, sch = (t.catalog or "warehouse").lower(), (t.db or "main").lower()
        name = f"{cat}.{sch}.{t.name.lower()}"
        if name not in out and not table_access.can_access_table(user, cat, sch, t.name.lower(), "READ"):
            out.append(name)
    return out


def profile_of(dataset: Dict[str, Any], table: pa.Table, rewrite, tags_map: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    from web.governance import gateway
    return {
        "columns": [{"name": f.name, "type": str(f.type)} for f in table.schema],
        "tags": {c: tags_map.get(c, {}) for c in dataset["columns"]},
        "masks": sorted(gateway.masked_columns_payload(rewrite), key=lambda m: (m["table"], m["column"])),
        "row_filters": sorted(gateway.row_filter_payload(rewrite), key=lambda r: (r["table"], r["column"])),
        "rows": table.num_rows,
        "downloadable": bool(dataset["downloadable"]),
        "audience": dataset["audience_group_id"],
        "schedule": dataset["schedule"],
        "source_sql_sha256": source_hash(dataset),
    }


def compute(dataset: Dict[str, Any], conn) -> BuildResult:
    """Runs the dataset's source SQL as its audience and profiles the result. Writes nothing."""
    from fastapi import HTTPException
    from web import permissions, warehouses
    from web.governance import gateway, store
    gid = dataset["audience_group_id"]
    gov_version = store.source_rules_version()             # read BEFORE governing: a change during the build makes it stale, never missed
    state = audience_state_hash(gid)
    user, principal = audience_user(gid), audience_principal(gid)
    try:
        warehouses.sync_catalogs_with_duckrun(conn)
    except Exception as exc:
        logger.debug(f"catalog sync before a portal build: {exc}")
    denied = _denied_tables(dataset, user)
    if denied:
        return BuildResult(None, 0, gov_version=gov_version, state_hash=state,
                           error=f"The audience may not read {', '.join(denied)}: grant it SELECT on that table (or its schema) first.")
    try:
        permissions.enforce_sql_permissions(dataset["source_sql"], user, action="READ")
    except HTTPException as exc:
        return BuildResult(None, 0, gov_version=gov_version, state_hash=state, error=str(exc.detail))
    raw = _raw(conn)
    gateway.ensure_masks(conn)
    rewrite = gateway.govern_sql(dataset["source_sql"], principal, client="portal_build", con=raw.cursor())
    if rewrite.blocked:
        return BuildResult(None, 0, gov_version=gov_version, state_hash=state, error=f"Blocked by governance: {rewrite.blocked}")
    cap = int(dataset["row_cap"])
    try:
        table = raw.sql(f"SELECT * FROM ({rewrite.sql}) AS _portal_src LIMIT {cap + 1}").to_arrow_table()
    except Exception as exc:
        return BuildResult(None, 0, gov_version=gov_version, state_hash=state, error=f"The source SQL failed: {str(exc)[:300]}")
    if table.num_rows > cap:
        return BuildResult(None, table.num_rows, gov_version=gov_version, state_hash=state,
                           error=f"The result has more than {cap:,} rows (the dataset's row cap); nothing was written.")
    table = table.rename_columns(list(dataset["columns"]))
    try:
        tmap = copy_tags(dataset, raw)
    except Exception as exc:
        return BuildResult(None, 0, gov_version=gov_version, state_hash=state, error=f"Could not trace the copy's tags: {str(exc)[:200]}")
    prof = profile_of(dataset, table, rewrite, tmap)
    return BuildResult(table, table.num_rows, prof, profile_hash(prof), gov_version, state, None, tmap)


def write_copy(dataset: Dict[str, Any], result: BuildResult) -> int:
    """Writes the result as a new version of the copy (overwrite), vacuums every older file at once, sets the copy's tags. Returns the
    Delta version."""
    from deltalake import DeltaTable, write_deltalake
    loc = portal_store.copy_location(dataset)
    os.makedirs(os.path.dirname(loc), exist_ok=True)
    write_deltalake(loc, result.table, mode="overwrite", schema_mode="overwrite",
                    configuration={"delta.dataSkippingNumIndexedCols": "0"})        # no column statistics: old values stay out of the log
    dt = DeltaTable(loc)
    dt.vacuum(retention_hours=0, enforce_retention_duration=False, dry_run=False)
    _apply_copy_tags(dataset, result.tags)
    return DeltaTable(loc).version()


# Held while a copy is written and while a release is withdrawn or rejected together with dropping its copy (all in the studio process).
# A copy's folder is named after the dataset, and a withdrawn name can be used again: without this a build that was already running
# wrote the withdrawn data back, or over the copy of the dataset that has the name now.
COPY_LOCK = threading.RLock()


def drop_copy_files(dataset: Dict[str, Any]) -> None:
    loc = portal_store.copy_location(dataset)
    if os.path.isdir(loc) and not os.path.islink(loc):
        shutil.rmtree(loc)


# ---------------------------------------------------------------- the job task

def _record(dataset_id: str, started: int, status: str, result: Optional[BuildResult], delta_version: Optional[int] = None,
            error: Optional[str] = None, source: Optional[str] = None) -> None:
    portal_store.init_portal_db()
    c = portal_store._conn()
    try:
        with c:
            c.execute("""INSERT INTO portal_builds (dataset_id, started_at, finished_at, status, rows, delta_version, gov_version, state_hash,
                         source_hash, profile_hash, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                      (dataset_id, started, int(time.time()), status, result.rows if result else None, delta_version,
                       result.gov_version if result else None, result.state_hash if result else None, source,
                       result.profile_hash if result else None, error))
    finally:
        c.close()


def _set_state(dataset_id: str, from_state: str, to_state: str) -> bool:
    c = portal_store._conn()
    try:
        with c:
            return c.execute("UPDATE portal_datasets SET state = ?, updated_at = ? WHERE id = ? AND state = ?",
                             (to_state, int(time.time()), dataset_id, from_state)).rowcount == 1
    finally:
        c.close()


def run_task(dataset_id: str, conn) -> Dict[str, Any]:
    """The `materialize` task: build the copy of an approved or published dataset when its profile is the approved one."""
    started = int(time.time())
    ds = portal_store.get_dataset(dataset_id)
    if not ds:
        return {"status": "failed", "error": "The dataset no longer exists."}
    aud = ds["audience_group_id"]
    if ds["state"] not in ("approved", "published"):
        _record(dataset_id, started, "blocked", None, error=f"state {ds['state']}")
        portal_store.audit("system", "build_blocked", audience=aud, dataset=dataset_id, outcome="blocked", detail={"reason": f"state {ds['state']}"})
        return {"status": "blocked", "reason": f"The release is {ds['state']}, not approved."}
    result = compute(ds, conn)
    if result.error:
        _record(dataset_id, started, "failed", result, error=result.error, source=source_hash(ds))
        portal_store.audit("system", "build_failed", audience=aud, dataset=dataset_id, outcome="failed", detail={"error": result.error[:300]})
        return {"status": "failed", "error": result.error}
    if result.profile_hash != ds.get("approved_hash"):
        # Drift: a new column type, a tag added, a mask gone, ... The approval does not cover this: nothing is published, the previous
        # copy stays blocked (the state is no longer published) and the approver team sees the difference.
        _record(dataset_id, started, "blocked", result, error="profile drift", source=source_hash(ds))
        portal_store.audit("system", "build_blocked", audience=aud, dataset=dataset_id, profile_hash=result.profile_hash, outcome="blocked",
                           detail={"reason": "the profile differs from the approved one"})
        from web import portal_release
        portal_release.needs_reapproval(ds, result)
        return {"status": "blocked", "reason": "The data profile differs from the approved one; it waits for re-approval."}
    with COPY_LOCK:
        now = portal_store.get_dataset(dataset_id)               # withdrawn, rejected or edited while this build was computing?
        if not now or now["state"] not in ("approved", "published") or now.get("approved_hash") != result.profile_hash \
                or (now["name"], source_hash(now)) != (ds["name"], source_hash(ds)):
            why = "the release changed during the build"
            _record(dataset_id, started, "blocked", result, error=why, source=source_hash(ds))
            portal_store.audit("system", "build_blocked", audience=aud, dataset=dataset_id, outcome="blocked", detail={"reason": why})
            return {"status": "blocked", "reason": "The release changed while its copy was being built; nothing was written."}
        try:
            version = write_copy(ds, result)
        except Exception as exc:
            _record(dataset_id, started, "failed", result, error=str(exc)[:300], source=source_hash(ds))
            portal_store.audit("system", "build_failed", audience=aud, dataset=dataset_id, outcome="failed", detail={"error": str(exc)[:300]})
            return {"status": "failed", "error": f"Writing the copy failed: {str(exc)[:300]}"}
        _record(dataset_id, started, "ok", result, delta_version=version, source=source_hash(ds))
    portal_store.audit("system", "build_ok", audience=aud, dataset=dataset_id, profile_hash=result.profile_hash, detail={"rows": result.rows, "version": version})
    if ds["state"] == "approved" and _set_state(dataset_id, "approved", "published"):
        portal_store.audit("system", "published", audience=aud, dataset=dataset_id, profile_hash=result.profile_hash)
    return {"status": "ok", "rows": result.rows, "delta_version": version}


# ---------------------------------------------------------------- the managed job

def job_id_for(dataset_id: str) -> str:
    return f"portal_{dataset_id}"


def sync_job(dataset: Dict[str, Any]) -> Dict[str, Any]:
    """Creates or updates the dataset's managed job (owner system, on the dataset's schedule, one materialize task)."""
    from web import workflow
    jid = job_id_for(dataset["id"])
    job = {"id": jid, "name": f"Portal copy: {dataset['name']}", "created_by": "system", "managed_by": "portal",
           "schedule_cron": dataset["schedule"], "enabled": True, "max_concurrent_runs": 1,
           "tasks": [{"id": "build", "name": "Build the copy", "type": "materialize", "parameters": {"dataset_id": dataset["id"]}}]}
    existing = workflow.get_job(jid)
    if existing and existing.get("created_at"):
        job["created_at"] = existing["created_at"]
    return workflow.create_or_update_job(job)


def delete_job(dataset_id: str) -> None:
    from web import workflow
    workflow.delete_job(job_id_for(dataset_id))


# ---------------------------------------------------------------- staleness, blocking, withdrawal (§6: rule changes win over the schedule)

def _builds(dataset_id: str, ok_only: bool) -> Optional[Dict[str, Any]]:
    portal_store.init_portal_db()
    c = portal_store._conn()
    try:
        q = "SELECT * FROM portal_builds WHERE dataset_id = ?" + (" AND status = 'ok'" if ok_only else "") + " ORDER BY id DESC LIMIT 1"
        r = c.execute(q, (dataset_id,)).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def _current_key(dataset: Dict[str, Any]) -> tuple:
    from web.governance import store
    return (store.source_rules_version(), audience_state_hash(dataset["audience_group_id"]), source_hash(dataset))


def copy_state(dataset: Dict[str, Any]) -> str:
    """"ok" (the copy was built under the rules in force now), "stale" (a policy, a grant, a group attribute or the source changed
    since: never served, a rebuild is queued) or "missing" (never built, or dropped)."""
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():                                  # the portal's process: the studio decided this when it published
        from web import portal_publish
        return portal_publish.published_copy_state(dataset)
    if dataset.get("state") == "withdrawn":                     # its name, and so its folder, may be another dataset's now
        return "missing"
    last = _builds(dataset["id"], ok_only=True)
    try:
        loc = portal_store.copy_location(dataset)
    except LookupError:
        return "missing"
    if not last or not os.path.isdir(os.path.join(loc, "_delta_log")):
        return "missing"
    if (last["gov_version"], last["state_hash"], last["source_hash"]) != _current_key(dataset):
        return "stale"
    return "ok"


def drop_copy(dataset: Dict[str, Any], actor: Any, reason: str, event: str = "withdrawn") -> None:
    """Removes the copy at once: its files (no version of it stays on disk) and its tags. Audited with the reason."""
    from web.governance import tags
    drop_copy_files(dataset)
    slug = portal_store.audience_slug(dataset["audience_group_id"])
    if slug:
        try:
            tags.drop_object(portal_store.CATALOG_ID, slug, dataset["name"], actor="portal-build")
        except Exception as exc:
            logger.warning(f"tags of the dropped copy {dataset['id']} not removed: {exc}")
    portal_store.audit(actor, event, audience=dataset["audience_group_id"], dataset=dataset["id"], detail={"reason": reason})


def portal_watch_tick() -> List[str]:
    """Queues a rebuild of every approved/published dataset whose copy is stale (or not built yet), unless its job is running or the
    last attempt was made under exactly these rules and failed or was blocked (a failing rebuild is not retried every tick).
    Returns the dataset ids it started."""
    from web import workflow
    try:
        from web import portal_state
        portal_state.ingest()                               # the supplier portal's audit events and sign-in times (its outbox)
    except Exception as exc:
        logger.warning(f"portal outbox not moved in: {exc}")
    try:
        from web import portal_notify
        portal_notify.send_reminders()                      # releases pending longer than PORTAL_REMINDER_DAYS: once a day
    except Exception as exc:
        logger.warning(f"portal review reminders failed: {exc}")
    started = []
    for ds in portal_store.list_datasets():
        if ds["state"] not in ("approved", "published"):
            continue
        st = copy_state(ds)
        if st == "ok":
            continue
        jid = job_id_for(ds["id"])
        if not workflow.get_job(jid) or workflow.running_count(jid):
            continue
        last = _builds(ds["id"], ok_only=False)
        if last and last["status"] in ("failed", "blocked") and (last["gov_version"], last["state_hash"], last["source_hash"]) == _current_key(ds):
            continue
        try:
            workflow.start_run_in_background(jid, trigger="PORTAL_STALE")
            started.append(ds["id"])
        except Exception as exc:
            logger.warning(f"could not queue the rebuild of portal dataset {ds['id']}: {exc}")
    return started


async def portal_watch_loop(interval_seconds: int = 15):
    """Started in app.py's startup_event: stale copies are rebuilt within seconds of a rule change, not at the next schedule."""
    import asyncio
    while True:
        try:
            await asyncio.to_thread(portal_watch_tick)
        except Exception as exc:
            logger.warning(f"portal watch tick failed: {exc}")
        await asyncio.sleep(interval_seconds)
