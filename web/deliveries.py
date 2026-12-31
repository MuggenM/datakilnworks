"""One delivery history for all channels (docs/superpowers/specs/2026-12-31-delivery-history-design.md).

Every send attempt of `email_reports.send_email`, `slack_integration.send_notification` and `webhook_alerts.send_webhook` is one row in
`.metadata/deliveries.db`: time, channel, target (addresses or a webhook's NAME), source, source id, owner, outcome and, for a failure,
a reason from a fixed list. Never the message, the subject or the other server's answer. The caller says what the message is for with
`delivery={"source", "source_id", "owner"}`; owners see their own entries, admins all."""
import datetime
import logging
import os
import smtplib
import socket
import sqlite3
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger("localspark.deliveries")
_LOCK = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    channel TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'unknown',
    source_id TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_deliveries_at ON deliveries(at);
CREATE INDEX IF NOT EXISTS idx_deliveries_owner ON deliveries(owner, at);
"""
CHANNELS = ("email", "slack", "teams", "webhook")
SOURCES = ("alert", "quality", "job", "export", "dashboard_email", "portal", "manual", "unknown")
NOT_CONFIGURED = "not configured"
REFUSED = "refused by policy"


def _db_path() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "deliveries.db")


def _conn() -> sqlite3.Connection:
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    return c


def init_deliveries_db() -> None:
    _conn().close()


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reason_of(exc: BaseException) -> str:
    """A failure's reason from the fixed list: never the exception's text (it can quote an address, a server's answer or data)."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "sign-in refused"
    if isinstance(exc, (TimeoutError, socket.timeout)) or type(exc).__name__ in ("Timeout", "ReadTimeout", "ConnectTimeout"):
        return "timed out"
    if isinstance(exc, (ConnectionError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, socket.gaierror)) \
            or type(exc).__name__ == "ConnectionError":
        return "connection failed"
    return f"failed ({type(exc).__name__})"


def http_reason(status: int) -> str:
    return f"HTTP {int(status)}"


def record(channel: str, target: str, delivery: Optional[Dict[str, Any]], ok: bool, reason: str = "") -> None:
    """One entry. Never raises: recording must not change what the send answers."""
    try:
        d = delivery if isinstance(delivery, dict) else {}
        source = str(d.get("source") or "unknown")
        if source not in SOURCES:
            source = "unknown"
        row = (_now(), channel if channel in CHANNELS else "webhook", str(target or "")[:500], source,
               str(d.get("source_id") or "")[:200], str(d.get("owner") or "")[:200], "sent" if ok else "failed",
               "" if ok else str(reason or "failed")[:100])
        with _LOCK:
            c = _conn()
            try:
                c.execute("INSERT INTO deliveries (at, channel, target, source, source_id, owner, outcome, reason) VALUES (?,?,?,?,?,?,?,?)", row)
                c.commit()
            finally:
                c.close()
    except Exception:
        logger.exception("delivery history: an entry could not be recorded")


def list_for(user: Dict[str, Any], channel: Optional[str] = None, source: Optional[str] = None, source_id: Optional[str] = None,
             outcome: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    """Newest first. Admins see every entry; everyone else only entries they own."""
    where, args = [], []
    if (user or {}).get("role") != "admin":
        name = (user or {}).get("username") or ""
        if not name:
            return []
        where.append("owner = ?"); args.append(name)
    for col, val in (("channel", channel), ("source", source), ("source_id", source_id), ("outcome", outcome)):
        if val:
            where.append(f"{col} = ?"); args.append(val)
    limit = max(1, min(500, int(limit or 200)))
    c = _conn()
    try:
        sql = "SELECT * FROM deliveries" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]
    finally:
        c.close()


def days() -> int:
    try:
        return max(1, min(3650, int(os.getenv("DELIVERY_HISTORY_DAYS", "30"))))
    except ValueError:
        return 30


def prune() -> int:
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days())).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _LOCK:
        c = _conn()
        try:
            n = c.execute("DELETE FROM deliveries WHERE at < ?", (cut,)).rowcount
            c.commit()
            return n
        finally:
            c.close()


def _rule_target(channel: str, target: str):
    """(channel, target as recorded) of a notification rule: a webhook's NAME and its type (teams / webhook), never its URL."""
    try:
        if channel == "slack":
            from web import slack_integration
            w = slack_integration.get_webhook(target) if target else None
            return "slack", (w or {}).get("name") or target or "(default)"
        if channel not in ("email",):
            from web import webhook_alerts
            w = webhook_alerts.get_webhook(target)
            return ("teams" if (w or {}).get("type") == "teams" else "webhook"), (w or {}).get("name") or target
    except Exception:
        pass
    return ("email" if channel == "email" else "webhook"), target


def record_refused(rules: List[Dict[str, Any]], delivery: Dict[str, Any]) -> None:
    """One `refused by policy` entry per rule of a message that was not sent because its owner's role may not send messages."""
    for rule in rules or []:
        ch, tgt = _rule_target(str(rule.get("channel") or ""), str(rule.get("target") or ""))
        record(ch, tgt, delivery, False, REFUSED)
