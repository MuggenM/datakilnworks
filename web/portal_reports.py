"""
Reports on the supplier portal's audit trail (proposals/supplier-portal.md §10), for admins and the approver team, built only from
`portal_audit` and `portal_datasets`:

* audiences: per audience, what it currently receives (published releases), since when, approved by whom under which GDPR reference;
* a dataset: its full event history, and every approval with the profile it covered and the diff to the approval before;
* downloads: exports per audience, dataset and format in a period.

Each report also exports as CSV (`?format=csv`), with formula-like cells escaped like the portal's own downloads.
"""

import csv
import io
from typing import Any, Dict, List, Optional

from web import portal_store


def _group_name(gid: str) -> str:
    from web import groups
    g = groups.get_group(gid) if gid else None
    return (g or {}).get("name") or gid or ""


def audiences() -> List[Dict[str, Any]]:
    from web import groups
    out = []
    for g in groups.list_groups():
        if g.get("kind") != "audience":
            continue
        rows = []
        for d in portal_store.list_datasets(g["id"]):
            if d["state"] != "published":
                continue
            pub = [a for a in portal_store.audit_rows(dataset=d["id"], events=["published"])]
            rows.append({"id": d["id"], "name": d["name"], "state": d["state"], "since": pub[-1]["ts"] if pub else None,
                         "approved_by": d.get("decided_by"), "approved_at": d.get("decided_at"), "gdpr_ref": d.get("gdpr_ref"),
                         "downloadable": d["downloadable"], "schedule": d["schedule"]})
        out.append({"id": g["id"], "name": g["name"], "description": g.get("description") or "", "datasets": rows})
    return out


def dataset_report(dataset_id: str) -> Dict[str, Any]:
    from web import portal_release
    d = portal_store.get_dataset(dataset_id)
    if not d:
        raise LookupError("Dataset not found.")
    history, approvals, prev = [], [], None
    for a in portal_store.audit_rows(dataset=dataset_id):
        detail = dict(a["detail"] or {})
        profile = detail.pop("profile", None)
        history.append({"ts": a["ts"], "actor": a["actor_name"], "event": a["event"], "profile_hash": a["profile_hash"], "gdpr_ref": a["gdpr_ref"],
                        "outcome": a["outcome"], "detail": detail or None})
        if a["event"] == "approved":
            approvals.append({"ts": a["ts"], "approved_by": a["actor_name"], "gdpr_ref": a["gdpr_ref"], "profile_hash": a["profile_hash"], "profile": profile,
                              "diff": portal_release.profile_diff(prev, profile) if prev and profile else []})
            prev = profile or prev
    return {"dataset": {k: d[k] for k in ("id", "name", "state", "audience_group_id", "schedule", "downloadable", "created_by", "created_at")},
            "audience": _group_name(d["audience_group_id"]), "history": history, "approvals": approvals}


def downloads(frm: Optional[int] = None, to: Optional[int] = None, audience: Optional[str] = None) -> Dict[str, Any]:
    names = {d["id"]: d["name"] for d in portal_store.list_datasets()}
    events, totals = [], {}
    for a in portal_store.audit_rows(audience=audience, events=["export"]):
        if (frm and a["ts"] < frm) or (to and a["ts"] > to):
            continue
        det = a["detail"] or {}
        events.append({"ts": a["ts"], "user": a["actor_name"], "audience": a["audience"], "dataset": a["dataset"], "format": det.get("format"), "rows": det.get("rows")})
        key = (a["audience"], a["dataset"], det.get("format"))
        t = totals.setdefault(key, {"audience": a["audience"], "audience_name": _group_name(a["audience"]), "dataset": a["dataset"],
                                    "dataset_name": names.get(a["dataset"], a["dataset"]), "format": det.get("format"), "downloads": 0, "rows": 0})
        t["downloads"] += 1
        t["rows"] += int(det.get("rows") or 0)
    return {"from": frm, "to": to, "audience": audience, "totals": sorted(totals.values(), key=lambda t: (t["audience_name"], t["dataset_name"], str(t["format"]))),
            "events": events}


def to_csv(header: List[str], rows: List[List[Any]]) -> bytes:
    from web.portal_apps import escape_cell
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([escape_cell(h) for h in header])
    for r in rows:
        w.writerow([escape_cell("" if v is None else v) for v in r])
    return buf.getvalue().encode("utf-8")


def iso_utc(ts):
    """An audit time (epoch seconds) as ISO 8601 UTC for the CSV exports, e.g. 2026-11-30T17:18:43Z; None stays empty."""
    if ts is None or ts == "":
        return None
    import datetime
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def audiences_csv() -> bytes:
    rows = [[a["name"], d["name"], d["state"], iso_utc(d["since"]), d["approved_by"], d["gdpr_ref"]] for a in audiences() for d in a["datasets"]]
    return to_csv(["audience", "dataset", "state", "since", "approved_by", "gdpr_ref"], rows)


def dataset_csv(dataset_id: str) -> bytes:
    r = dataset_report(dataset_id)
    return to_csv(["ts", "actor", "event", "profile_hash", "gdpr_ref", "outcome"],
                  [[iso_utc(h["ts"]), h["actor"], h["event"], h["profile_hash"], h["gdpr_ref"], h["outcome"]] for h in r["history"]])


def downloads_csv(frm=None, to=None, audience=None) -> bytes:
    r = downloads(frm, to, audience)
    return to_csv(["audience", "dataset", "format", "downloads", "rows"],
                  [[t["audience_name"], t["dataset_name"], t["format"], t["downloads"], t["rows"]] for t in r["totals"]])
