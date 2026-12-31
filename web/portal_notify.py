"""
Signpost notifications of the supplier portal (proposals/supplier-portal.md §8). Email, Slack and Teams are third-party services, so
a message carries ONLY: the event, the release (dataset) name, the audience name, the preparer, and a link to the review page in the
studio. Never a profile, a column name, data, the source SQL or the GDPR reference. The link grants nothing by itself: the approver
signs in to the studio and sees the profile there. A lost or failed message never changes a state; each delivery is audited
(`notification_sent` / `notification_failed` with the error class only).

One channel per approver team (`portal_channels`): `email` (a shared mailbox, through web/email_reports.py's SMTP settings), `slack`
(an incoming-webhook id of web/slack_integration.py), `teams` or `webhook` (a webhook id of web/webhook_alerts.py; Teams in its
existing MessageCard format). Decisions (approved / rejected) go to the preparer's own address when the channel is email and the
preparer has one; otherwise to the team channel.
"""

import html
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from web import portal_store

logger = logging.getLogger("localspark.portal_notify")

KINDS = ("email", "slack", "teams", "webhook")
EVENTS = {
    "submitted": "Submitted for review",
    "reminder": "Reminder: still waiting for review",
    "approved": "Approved",
    "rejected": "Rejected",
    "needs_reapproval": "Needs re-approval (the data profile changed)",
    "withdrawn": "Withdrawn",
}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def studio_url() -> str:
    return (os.getenv("STUDIO_PUBLIC_URL") or "http://localhost:8891").strip().rstrip("/")


def _init() -> None:
    portal_store.init_portal_db()
    c = portal_store._conn()
    try:
        with c:
            c.execute("""CREATE TABLE IF NOT EXISTS portal_channels (team_group_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
                         enabled INTEGER NOT NULL DEFAULT 1, updated_by TEXT, updated_at INTEGER)""")
    finally:
        c.close()


def get_channel() -> Optional[Dict[str, Any]]:
    from web import groups
    team = groups.approver_team_id()
    if not team:
        return None
    _init()
    c = portal_store._conn()
    try:
        r = c.execute("SELECT * FROM portal_channels WHERE team_group_id = ?", (team,)).fetchone()
        return {**dict(r), "enabled": bool(r["enabled"])} if r else None
    finally:
        c.close()


def set_channel(kind: str, target: str, enabled: bool, actor: Any) -> Dict[str, Any]:
    from web import groups
    team = groups.approver_team_id()
    if not team:
        raise ValueError("Set the approver team first.")
    kind = (kind or "").strip().lower()
    target = (target or "").strip()
    if kind not in KINDS:
        raise ValueError(f"The channel must be one of {', '.join(KINDS)}.")
    if kind == "email" and not _EMAIL.match(target):
        raise ValueError("An email channel needs the team's mailbox address.")
    if kind != "email" and not re.match(r"^[A-Za-z0-9_\-]{1,64}$", target):
        raise ValueError("Name the webhook (its id in the Slack / webhook settings).")
    _init()
    c = portal_store._conn()
    try:
        with c:
            c.execute("""INSERT INTO portal_channels (team_group_id, kind, target, enabled, updated_by, updated_at) VALUES (?,?,?,?,?,?)
                         ON CONFLICT(team_group_id) DO UPDATE SET kind = excluded.kind, target = excluded.target, enabled = excluded.enabled,
                         updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                      (team, kind, target, int(bool(enabled)), actor.get("username") if isinstance(actor, dict) else str(actor), int(time.time())))
    finally:
        c.close()
    portal_store.audit(actor, "channel_set", detail={"kind": kind, "enabled": bool(enabled)})
    return get_channel()


# ---------------------------------------------------------------- the message

def signpost(event: str, dataset: Dict[str, Any], actor_name: str) -> Dict[str, str]:
    """Exactly what a message may say. `actor_name` is unused on purpose: the preparer named is the one who submitted."""
    from web import groups
    g = groups.get_group(dataset["audience_group_id"]) or {}
    return {"event": event, "release": dataset["name"], "audience": g.get("name") or "", "preparer": dataset.get("submitted_by") or dataset.get("created_by") or "",
            "link": f"{studio_url()}/?portal_review={dataset['id']}"}


def _render(sp: Dict[str, str]) -> Tuple[str, str, str]:
    what = EVENTS.get(sp["event"], sp["event"])
    subject = f"[Data Kiln Works supplier portal] {what}: {sp['release']}"
    text = (f"{what}\nRelease: {sp['release']}\nAudience: {sp['audience']}\nPrepared by: {sp['preparer']}\n"
            f"Review it in the studio (sign in first): {sp['link']}\n")
    body = "".join(f"<p>{html.escape(line)}</p>" for line in text.strip().split("\n"))
    return subject, text, body


def _preparer_email(dataset: Dict[str, Any]) -> Optional[str]:
    import json
    from web import auth
    name = dataset.get("submitted_by") or dataset.get("created_by")
    u = auth.get_user_by_username(name) if name else None
    if not u:
        return None
    try:
        extra = json.loads(u.get("scim_extra") or "{}")
    except ValueError:
        extra = {}
    for cand in (extra.get("email"), u.get("username")):
        if cand and _EMAIL.match(str(cand)):
            return str(cand)
    return None


def _deliver(kind: str, target: str, subject: str, text: str, body_html: str, release_id: str = "") -> None:
    """Raises on failure (an answer with success False counts as a failure). Recorded in the delivery history without an owner, so
    only admins see it (web/deliveries.py)."""
    delivery = {"source": "portal", "source_id": release_id, "owner": ""}
    if kind == "email":
        from web import email_reports
        out = email_reports.send_email([target], subject, body_html, text, delivery=delivery)
    elif kind == "slack":
        from web import slack_integration
        out = slack_integration.send_notification(text, webhook_id=target, title=subject, delivery=delivery)
    else:
        from web import webhook_alerts
        out = webhook_alerts.send_webhook(target, subject, text, delivery=delivery)
    if isinstance(out, dict) and out.get("success") is False:
        raise RuntimeError("DeliveryFailed")


def notify(event: str, dataset: Dict[str, Any], actor: Any) -> Dict[str, int]:
    """Sends the signpost for `event` to the team channel and/or the preparer. Returns {"sent": n, "failed": m}. Never raises."""
    out = {"sent": 0, "failed": 0}
    ch = get_channel()
    if not ch or not ch["enabled"]:
        return out
    subject, text, body_html = _render(signpost(event, dataset, ""))
    targets: List[Tuple[str, str]] = []
    if event in ("approved", "rejected"):
        mail = _preparer_email(dataset) if ch["kind"] == "email" else None
        targets.append(("email", mail) if mail else (ch["kind"], ch["target"]))
    else:
        targets.append((ch["kind"], ch["target"]))
        if event == "withdrawn" and ch["kind"] == "email":
            mail = _preparer_email(dataset)
            if mail and mail != ch["target"]:
                targets.append(("email", mail))
    for kind, target in targets:
        try:
            _deliver(kind, target, subject, text, body_html, str(dataset.get("id") or ""))
            out["sent"] += 1
            portal_store.audit("system", "notification_sent", audience=dataset["audience_group_id"], dataset=dataset["id"],
                               detail={"event": event, "channel": kind})
        except Exception as exc:
            out["failed"] += 1
            portal_store.audit("system", "notification_failed", audience=dataset["audience_group_id"], dataset=dataset["id"], outcome="failed",
                               detail={"event": event, "channel": kind, "error": type(exc).__name__ if str(exc) != "DeliveryFailed" else "DeliveryFailed"})
    return out


def notify_async(event: str, dataset_id: str, actor: Any) -> None:
    """For the release flow: deliveries run on their own thread, so a slow mail server never delays a decision."""
    import threading

    def run():
        d = portal_store.get_dataset(dataset_id)
        if d:
            try:
                notify(event, d, actor)
            except Exception as exc:
                logger.warning(f"portal notification {event} for {dataset_id} failed: {exc}")
    threading.Thread(target=run, name=f"portal-notify-{event}", daemon=True).start()


# ---------------------------------------------------------------- reminders

def reminder_days() -> float:
    try:
        return float(os.getenv("PORTAL_REMINDER_DAYS", "3") or 3)
    except ValueError:
        return 3.0


def send_reminders() -> List[str]:
    """One reminder per release pending longer than PORTAL_REMINDER_DAYS, at most one a day (`reminded_at`)."""
    _init()
    now = int(time.time())
    due = now - int(reminder_days() * 86400)
    out = []
    for d in portal_store.list_datasets():
        if d["state"] != "pending_review" or not d.get("submitted_at") or d["submitted_at"] > due:
            continue
        if d.get("reminded_at") and now - int(d["reminded_at"]) < 86400:
            continue
        c = portal_store._conn()
        try:
            with c:
                n = c.execute("UPDATE portal_datasets SET reminded_at = ? WHERE id = ? AND (reminded_at IS NULL OR reminded_at <= ?)",
                              (now, d["id"], now - 86400)).rowcount
        finally:
            c.close()
        if n:
            notify("reminder", d, "system")
            out.append(d["id"])
    return out
