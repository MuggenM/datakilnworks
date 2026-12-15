"""Personal access tokens: the only credential the Postgres gateway accepts (design docs/superpowers/specs/2026-12-15-postgres-gateway-design.md).

A token is `dkw_pat_` + 43 random characters, shown once; only its SHA-256 is stored (table `access_tokens` in auth.db) with a short hint.
It can only be made from a signed-in studio session after re-authentication, so it carries the second factor of that sign-in. It is a key
to the Postgres gateway ONLY: no HTTP route accepts it as a bearer token (`auth.session_user` never looks here).

`authenticate()` is the one check, run at sign-in AND at every query: not revoked or expired, the account active, not deleted, not expired,
of a role that may have tokens, without a forced password change, not overdue on two-factor, and the gateway on. Admin password reset,
MFA reset, deactivation, deletion and a change to a role without tokens revoke them (`revoke_all`, called by web/auth.py and the MFA reset
route after their own transaction)."""
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.access_tokens")

PREFIX = "dkw_pat_"
TOKEN_ROLES = ("admin", "power_user", "user")
SCOPE = "sql_read"
MAX_LIVE = 10
DEFAULT_DAYS = 90
NAME_MAX = 100
TOUCH_EVERY = 60
_TOKEN_RX = re.compile(r"dkw_pat_[A-Za-z0-9_-]{43}")
_DUMMY = hashlib.sha256(b"dkw-no-token").hexdigest()


class TokenError(ValueError):
    """A request to make or change a token that is refused (status code for the route)."""
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class TokenRefused(Exception):
    """The token cannot be used. `reason` is a class for the audit (invalid, revoked, expired, account, mfa, disabled), never shown
    to the client, which always gets the same refusal."""
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def init_table(conn: sqlite3.Connection) -> None:
    """Called from auth.init_auth_db inside its transaction."""
    conn.execute("""CREATE TABLE IF NOT EXISTS access_tokens (
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, hint TEXT NOT NULL,
        scope TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, last_used_at INTEGER, last_used_address TEXT,
        revoked_at INTEGER, revoked_reason TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_access_tokens_user ON access_tokens(user_id)")


def max_days() -> int:
    try:
        return max(1, min(3650, int(os.getenv("PG_WIRE_TOKEN_MAX_DAYS", "365") or 365)))
    except ValueError:
        return 365


def gateway_enabled() -> bool:
    return (os.getenv("PG_WIRE") or "").strip().lower() in ("1", "true", "yes", "on")


def _conn() -> sqlite3.Connection:
    from web import auth
    return auth.get_db_connection()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _audit(actor: str, action: str, target: str, detail: Dict[str, Any]) -> None:
    from web import mfa_policy
    mfa_policy._audit(actor, action, target, detail)


def _view(r: sqlite3.Row) -> Dict[str, Any]:
    now = int(time.time())
    state = "revoked" if r["revoked_at"] else ("expired" if r["expires_at"] <= now else "active")
    return {"id": r["id"], "name": r["name"], "hint": r["hint"], "scope": r["scope"], "created_at": r["created_at"],
            "expires_at": r["expires_at"], "last_used_at": r["last_used_at"], "last_used_address": r["last_used_address"],
            "revoked_at": r["revoked_at"], "revoked_reason": r["revoked_reason"], "state": state}


def may_have_tokens(user: Dict[str, Any]) -> bool:
    return (user or {}).get("role") in TOKEN_ROLES


def create(user: Dict[str, Any], name: str, days: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
    """(token, view) for `user`, who has just re-authenticated (the route checks that). The token is never stored."""
    if not may_have_tokens(user):
        raise TokenError(403, "Your role cannot have access tokens.")
    name = (name or "").strip()
    if not name or len(name) > NAME_MAX or any(ord(ch) < 32 for ch in name):
        raise TokenError(400, f"Give the token a name of 1 to {NAME_MAX} characters.")
    days = DEFAULT_DAYS if days is None else days
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= max_days():
        raise TokenError(400, f"The expiry must be 1 to {max_days()} days.")
    token = PREFIX + secrets.token_urlsafe(32)
    now = int(time.time())
    row_id = "pat_" + secrets.token_hex(8)
    conn = _conn()
    try:
        with conn:
            live = conn.execute("SELECT COUNT(*) FROM access_tokens WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?",
                                (user["id"], now)).fetchone()[0]
            if live >= MAX_LIVE:
                raise TokenError(409, f"You have {MAX_LIVE} active tokens: revoke one first.")
            conn.execute("""INSERT INTO access_tokens (id, user_id, name, token_hash, hint, scope, created_at, expires_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                         (row_id, user["id"], name, _hash(token), token[len(PREFIX):len(PREFIX) + 4], SCOPE, now, now + days * 86400))
        row = conn.execute("SELECT * FROM access_tokens WHERE id = ?", (row_id,)).fetchone()
    finally:
        conn.close()
    _audit(user["username"], "TOKEN_CREATE", f"user:{user['username']}", {"token_id": row_id, "name": name, "days": days})
    return token, _view(row)


def list_for(user_id: str) -> List[Dict[str, Any]]:
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM access_tokens WHERE user_id = ? ORDER BY created_at DESC", (user_id,)).fetchall()
    finally:
        conn.close()
    return [_view(r) for r in rows]


def revoke(token_id: str, user_id: str, reason: str, actor: str) -> bool:
    """Revokes one token of `user_id` (a token of someone else is not found)."""
    conn = _conn()
    try:
        with conn:
            n = conn.execute("UPDATE access_tokens SET revoked_at = ?, revoked_reason = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                             (int(time.time()), reason[:200], token_id, user_id)).rowcount
    finally:
        conn.close()
    if n:
        _audit(actor, "TOKEN_REVOKE", f"user_id:{user_id}", {"token_id": token_id, "reason": reason[:200]})
        _end_sessions(token_id=token_id)
    return bool(n)


def _end_sessions(token_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
    """Open Postgres sessions of a revoked token end at once (not only at their next query). Never raises."""
    try:
        from web import pg_wire
        if token_id:
            pg_wire.end_for_token(token_id)
        if user_id:
            pg_wire.end_for_user(user_id)
    except Exception as exc:
        logger.warning("could not end the Postgres sessions of a revoked token: %s", exc)


def revoke_all(user_id: str, reason: str, actor: str = "system") -> int:
    """Revokes every live token of a user. Called after the caller's own transaction has committed (a second connection inside it
    would wait on its write lock). Never raises: a failure is logged, the account change itself stands."""
    try:
        conn = _conn()
        try:
            with conn:
                n = conn.execute("UPDATE access_tokens SET revoked_at = ?, revoked_reason = ? WHERE user_id = ? AND revoked_at IS NULL",
                                 (int(time.time()), reason[:200], user_id)).rowcount
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:            # an auth.db from before this table: nothing to revoke
        if "no such table" not in str(exc):
            logger.error("could not revoke the access tokens of %s: %s", user_id, exc)
        return 0
    if n:
        _audit(actor, "TOKEN_REVOKE", f"user_id:{user_id}", {"count": n, "reason": reason[:200]})
    _end_sessions(user_id=user_id)
    return n


def _mask(address: Optional[str]) -> str:
    """An address shortened to its /24 (IPv4) or /48 (IPv6) network: enough to recognise, not to identify."""
    import ipaddress
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return ""
    net = ipaddress.ip_network(f"{ip}/{24 if ip.version == 4 else 48}", strict=False)
    return str(net)


def authenticate(token: str, address: Optional[str] = None) -> Dict[str, Any]:
    """The live user behind a token, or TokenRefused. Always hashes and looks up, also for a malformed value and with the gateway off,
    so the time taken says nothing about why."""
    token = token if isinstance(token, str) else ""
    well_formed = bool(_TOKEN_RX.fullmatch(token))
    digest = _hash(token) if well_formed else _DUMMY
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM access_tokens WHERE token_hash = ?", (digest,)).fetchone()
        user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone() if row else None
    finally:
        conn.close()
    if not well_formed or not row or not hmac.compare_digest(row["token_hash"], digest):
        raise TokenRefused("invalid")
    return _live(row, user, address)


def check_live(token_id: str, address: Optional[str] = None) -> Dict[str, Any]:
    """The same checks for a token already signed in with (the gateway's session keeps only the token's id): at every query."""
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM access_tokens WHERE id = ?", (token_id or "",)).fetchone()
        user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone() if row else None
    finally:
        conn.close()
    if not row:
        raise TokenRefused("invalid")
    return _live(row, user, address)


def _live(row: sqlite3.Row, user: Optional[sqlite3.Row], address: Optional[str]) -> Dict[str, Any]:
    if row["revoked_at"]:
        raise TokenRefused("revoked")
    now = int(time.time())
    if row["expires_at"] <= now:
        raise TokenRefused("expired")
    if not gateway_enabled():
        raise TokenRefused("disabled")
    from web import auth, mfa_policy
    u = dict(user) if user else None
    if (not u or u.get("is_active", 1) != 1 or u.get("deleted_at") or u.get("must_change_password")
            or not may_have_tokens(u) or auth.account_expired(u)):
        raise TokenRefused("account")
    if mfa_policy.status_for_user_id(u["id"]).get("state") == "overdue":
        raise TokenRefused("mfa")
    if not row["last_used_at"] or now - row["last_used_at"] >= TOUCH_EVERY:
        conn = _conn()
        try:
            with conn:
                conn.execute("UPDATE access_tokens SET last_used_at = ?, last_used_address = ? WHERE id = ?",
                             (now, _mask(address), row["id"]))
        finally:
            conn.close()
    public = auth.get_user_by_id(u["id"]) or {}
    return dict(public, token_id=row["id"])
