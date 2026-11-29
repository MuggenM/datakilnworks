"""
The release flow of the supplier portal (proposals/supplier-portal.md §7), the four-eyes rule enforced on the server:

    draft --submit--> pending_review --approve--> approved --first successful build--> published
      ^                    | reject (reason)                                         | profile drift on a rebuild
      +------- edit -------+                                                         v
                                                                         needs_reapproval --approve--> (approved) -> published
    published / approved / needs_reapproval --withdraw (reason)--> withdrawn (copy dropped)

* `submit` freezes the profile of a dry build AS THE AUDIENCE (web/portal_build.compute) and its hash.
* `approve` / `reject`: a member of the approver team at the moment of the decision (`portal_admin.in_approver_team`), never the
  preparer (`submitted_by`); the GDPR reference is required (1-200 characters), a rejection needs a reason. Every transition is ONE
  conditional UPDATE on the expected state: of two decisions at the same moment the second changes nothing and is a conflict (409).
* An approval covers exactly the frozen profile hash; any edit returns the release to draft (portal_store.update_dataset).
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from web import portal_store

logger = logging.getLogger("localspark.portal_release")

MAX_GDPR_REF = 200
MAX_REASON = 500


class ReleaseConflict(Exception):
    """The release is not in a state that allows this (it changed meanwhile, or someone else decided first): HTTP 409."""


class ReleaseForbidden(Exception):
    """This person may not make this decision (not in the approver team, or the preparer): HTTP 403."""


def _get(dataset_id: str) -> Dict[str, Any]:
    d = portal_store.get_dataset(dataset_id)
    if not d:
        raise LookupError("Dataset not found.")
    return d


def _transition(dataset_id: str, from_states: tuple, sets: Dict[str, Any]) -> None:
    cols = ", ".join(f"{k} = ?" for k in sets)
    c = portal_store._conn()
    try:
        with c:
            n = c.execute(f"UPDATE portal_datasets SET {cols}, updated_at = ? WHERE id = ? AND state IN ({','.join('?' * len(from_states))})",
                          (*sets.values(), int(time.time()), dataset_id, *from_states)).rowcount
    finally:
        c.close()
    if n != 1:
        raise ReleaseConflict("The release changed meanwhile (or someone else decided first). Reload and look again.")


def _fresh_conn():
    import duckrun
    return duckrun.connect(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), read_only=False)


def _team_member(actor: Dict[str, Any]) -> None:
    from web import portal_admin
    if not portal_admin.in_approver_team(actor):
        raise ReleaseForbidden("Only members of the approver team decide on releases.")


def _text(value: Optional[str], what: str, limit: int) -> str:
    v = (value or "").strip()
    if not v:
        raise ValueError(f"{what} is required.")
    if len(v) > limit:
        raise ValueError(f"{what} is limited to {limit} characters.")
    return v


# ---------------------------------------------------------------- transitions

def submit(dataset_id: str, actor: Dict[str, Any]) -> Dict[str, Any]:
    """draft -> pending_review, with the frozen profile of a dry build as the audience (nothing is written)."""
    from web import portal_build
    d = _get(dataset_id)
    if d["state"] != "draft":
        raise ReleaseConflict(f"Only a draft can be submitted (this release is {d['state']}).")
    result = portal_build.compute(d, _fresh_conn())
    if result.error:
        raise ValueError(f"The dry build failed, so there is nothing to review: {result.error}")
    _transition(dataset_id, ("draft",), {"state": "pending_review", "pending_profile": json.dumps(result.profile),
                                         "pending_hash": result.profile_hash, "submitted_by": actor.get("username"), "submitted_at": int(time.time()),
                                         "reminded_at": None})
    portal_store.audit(actor, "submitted", audience=d["audience_group_id"], dataset=dataset_id, profile_hash=result.profile_hash)
    _notify("submitted", dataset_id, actor)
    return _get(dataset_id)


def _decision_checks(d: Dict[str, Any], actor: Dict[str, Any]) -> None:
    _team_member(actor)
    if d.get("submitted_by") and d["submitted_by"] == actor.get("username"):
        raise ReleaseForbidden("You prepared this release; another member of the approver team must decide on it.")


def approve(dataset_id: str, actor: Dict[str, Any], gdpr_ref: str) -> Dict[str, Any]:
    """pending_review / needs_reapproval -> approved: the frozen profile becomes the approved one, and the build starts."""
    from web import portal_build, workflow
    ref = _text(gdpr_ref, "The GDPR reference", MAX_GDPR_REF)
    d = _get(dataset_id)
    _decision_checks(d, actor)
    if d["state"] not in ("pending_review", "needs_reapproval") or not d.get("pending_hash"):
        raise ReleaseConflict(f"This release is {d['state']}; there is nothing to approve.")
    _transition(dataset_id, ("pending_review", "needs_reapproval"),
                {"state": "approved", "approved_profile": json.dumps(d["pending_profile"]), "approved_hash": d["pending_hash"],
                 "pending_profile": None, "pending_hash": None, "decided_by": actor.get("username"), "decided_at": int(time.time()), "gdpr_ref": ref})
    # The approved profile itself goes into the audit row (columns, types, tags, masks: no data), so the reports can show what each
    # approval covered and how it differs from the one before.
    portal_store.audit(actor, "approved", audience=d["audience_group_id"], dataset=dataset_id, profile_hash=d["pending_hash"], gdpr_ref=ref,
                       detail={"profile": d["pending_profile"]})
    _notify("approved", dataset_id, actor)
    ds = _get(dataset_id)
    portal_build.sync_job(ds)
    try:
        workflow.start_run_in_background(portal_build.job_id_for(dataset_id), trigger="PORTAL_APPROVED")
    except Exception as exc:
        logger.warning(f"could not start the build of {dataset_id} after approval (the watcher will): {exc}")
    return ds


def reject(dataset_id: str, actor: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """pending_review / needs_reapproval -> draft. A rejected re-approval also drops the copy (the earlier approval no longer
    covers what the data looks like now)."""
    from web import portal_build
    why = _text(reason, "A reason", MAX_REASON)
    d = _get(dataset_id)
    _decision_checks(d, actor)
    if d["state"] not in ("pending_review", "needs_reapproval"):
        raise ReleaseConflict(f"This release is {d['state']}; there is nothing to reject.")
    with portal_build.COPY_LOCK:
        _transition(dataset_id, ("pending_review", "needs_reapproval"),
                    {"state": "draft", "pending_profile": None, "pending_hash": None, "decided_by": actor.get("username"), "decided_at": int(time.time())})
        portal_store.audit(actor, "rejected", audience=d["audience_group_id"], dataset=dataset_id, profile_hash=d.get("pending_hash"), detail={"reason": why})
        if d["state"] == "needs_reapproval":
            portal_build.drop_copy(d, actor, why, event="copy_dropped")
    _notify("rejected", dataset_id, actor)
    return _get(dataset_id)


def withdraw(dataset_id: str, actor: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """published / approved / needs_reapproval -> withdrawn: the copy is dropped at once and the managed job removed."""
    from web import portal_build
    why = _text(reason, "A reason", MAX_REASON)
    d = _get(dataset_id)
    if actor.get("role") != "admin":
        _team_member(actor)
    if d["state"] not in ("published", "approved", "needs_reapproval"):
        raise ReleaseConflict(f"This release is {d['state']}; only a released dataset can be withdrawn.")
    with portal_build.COPY_LOCK:                                # no build writes between the two, or after them
        _transition(dataset_id, ("published", "approved", "needs_reapproval"), {"state": "withdrawn"})
        portal_build.drop_copy(d, actor, why)
    portal_build.delete_job(dataset_id)
    _notify("withdrawn", dataset_id, actor)
    return _get(dataset_id)


def needs_reapproval(dataset: Dict[str, Any], result) -> None:
    """Called by a build whose profile differs from the approved one: nothing is published, the release waits for the team."""
    try:
        _transition(dataset["id"], ("published", "approved"), {"state": "needs_reapproval", "pending_profile": json.dumps(result.profile),
                                                               "pending_hash": result.profile_hash})
    except ReleaseConflict:
        return
    portal_store.audit("system", "needs_reapproval", audience=dataset["audience_group_id"], dataset=dataset["id"], profile_hash=result.profile_hash,
                       detail={"diff": profile_diff(dataset.get("approved_profile") or {}, result.profile)})
    _notify("needs_reapproval", dataset["id"], "system")


def _notify(event: str, dataset_id: str, actor: Any) -> None:
    """Signpost notification to the approver team / preparer (web/portal_notify.py), on its own thread. Never changes a state."""
    try:
        from web import portal_notify
        portal_notify.notify_async(event, dataset_id, actor)
    except Exception as exc:
        logger.warning(f"portal notification {event} for {dataset_id} failed: {exc}")


# ---------------------------------------------------------------- profile diff

def profile_diff(old: Dict[str, Any], new: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What changed between two profiles, as entries {kind, column, before, after}. The row count is not compared."""
    out: List[Dict[str, Any]] = []
    oc = {c["name"]: c["type"] for c in (old or {}).get("columns") or []}
    nc = {c["name"]: c["type"] for c in (new or {}).get("columns") or []}
    for name in nc:
        if name not in oc:
            out.append({"kind": "column_added", "column": name, "before": None, "after": nc[name]})
        elif oc[name] != nc[name]:
            out.append({"kind": "type_changed", "column": name, "before": oc[name], "after": nc[name]})
    for name in oc:
        if name not in nc:
            out.append({"kind": "column_removed", "column": name, "before": oc[name], "after": None})
    ot, nt = (old or {}).get("tags") or {}, (new or {}).get("tags") or {}
    for col in sorted(set(ot) | set(nt)):
        a, b = ot.get(col) or {}, nt.get(col) or {}
        for key in sorted(set(a) | set(b)):
            if key not in a:
                out.append({"kind": "tag_added", "column": col, "before": None, "after": f"{key}={b[key]}"})
            elif key not in b:
                out.append({"kind": "tag_removed", "column": col, "before": f"{key}={a[key]}", "after": None})
            elif a[key] != b[key]:
                out.append({"kind": "tag_removed", "column": col, "before": f"{key}={a[key]}", "after": None})
                out.append({"kind": "tag_added", "column": col, "before": None, "after": f"{key}={b[key]}"})
    om = {(m["table"], m["column"]): m for m in (old or {}).get("masks") or []}
    nm = {(m["table"], m["column"]): m for m in (new or {}).get("masks") or []}
    for k in nm:
        if k not in om:
            out.append({"kind": "mask_added", "column": k[1], "before": None, "after": f"{nm[k]['mask']} ({nm[k]['policy']})"})
        elif (om[k]["mask"], om[k]["policy"]) != (nm[k]["mask"], nm[k]["policy"]):
            out.append({"kind": "mask_removed", "column": k[1], "before": f"{om[k]['mask']} ({om[k]['policy']})", "after": None})
            out.append({"kind": "mask_added", "column": k[1], "before": None, "after": f"{nm[k]['mask']} ({nm[k]['policy']})"})
    for k in om:
        if k not in nm:
            out.append({"kind": "mask_removed", "column": k[1], "before": f"{om[k]['mask']} ({om[k]['policy']})", "after": None})
    if ((old or {}).get("row_filters") or []) != ((new or {}).get("row_filters") or []):
        out.append({"kind": "filter_changed", "column": None, "before": (old or {}).get("row_filters"), "after": (new or {}).get("row_filters")})
    for key in ("downloadable", "audience", "schedule", "source_sql_sha256"):
        if (old or {}).get(key) != (new or {}).get(key):
            out.append({"kind": "setting_changed", "column": key, "before": (old or {}).get(key), "after": (new or {}).get(key)})
    return out


# ---------------------------------------------------------------- the review (approver team)

def review_list() -> List[Dict[str, Any]]:
    from web import groups
    out = []
    for d in portal_store.list_datasets():
        if d["state"] in ("pending_review", "needs_reapproval"):
            g = groups.get_group(d["audience_group_id"]) or {}
            out.append({"id": d["id"], "name": d["name"], "state": d["state"], "audience": g.get("name"), "audience_id": d["audience_group_id"],
                        "submitted_by": d["submitted_by"], "submitted_at": d["submitted_at"]})
    return out


def review_detail(dataset_id: str) -> Dict[str, Any]:
    from web import groups
    d = _get(dataset_id)
    g = groups.get_group(d["audience_group_id"]) or {}
    profile = d.get("pending_profile") or d.get("approved_profile")
    return {"dataset": {k: d[k] for k in ("id", "name", "state", "source_sql", "columns", "row_cap", "schedule", "downloadable",
                                          "submitted_by", "submitted_at", "decided_by", "decided_at", "gdpr_ref")},
            "audience": g.get("name"), "profile": profile, "approved_profile": d.get("approved_profile"),
            "diff": profile_diff(d["approved_profile"], d["pending_profile"]) if d.get("approved_profile") and d.get("pending_profile") else []}
