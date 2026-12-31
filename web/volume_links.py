"""Temporary download links for volume files (docs/superpowers/specs/2026-12-31-volume-download-links-design.md).

A link is `<studio>/files/<token>`: a random token whose SHA-256 is the key of a row in `.metadata/volume_links.db`. It downloads one
file for anyone who has it, until it expires, is revoked or has no uses left; every use checks again that the creator could still
download the file (the routes in web/app.py) and that it is still the same file (inode, size, modification time). The token itself is
never stored, logged or listed."""
import datetime
import hashlib
import os
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    id TEXT PRIMARY KEY,
    token_sha256 TEXT NOT NULL UNIQUE,
    creator TEXT NOT NULL,
    catalog TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    volume TEXT NOT NULL,
    path TEXT NOT NULL,
    inode INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    max_uses INTEGER NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_links_creator ON links(creator);
"""
DEAD = "This link does not work: it expired, was revoked, or the file changed."
_LOCK = threading.Lock()


class LinkError(ValueError):
    """A refused creation: the text is safe to show the creator."""


class LinkLimit(LinkError):
    """Too many live links."""


# ---------------------------------------------------------------- settings (read per call)

def enabled() -> bool:
    return os.getenv("VOLUME_LINKS", "on").strip().lower() not in ("off", "false", "0", "no")


def roles() -> set:
    raw = os.getenv("VOLUME_LINK_ROLES", "admin,power_user")
    return {r.strip() for r in raw.split(",") if r.strip()} - {"external", "release_approver"}


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def max_hours() -> int:
    return _int_env("VOLUME_LINK_MAX_HOURS", 24, 1, 168)


def max_uses() -> int:
    return _int_env("VOLUME_LINK_MAX_USES", 100, 1, 100000)


def max_per_user() -> int:
    return _int_env("VOLUME_LINK_MAX_PER_USER", 20, 1, 1000)


# ---------------------------------------------------------------- store

def _db_path() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "volume_links.db")


def _conn() -> sqlite3.Connection:
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    return c


def init_volume_links_db() -> None:
    _conn().close()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(t: datetime.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- who may

def may_create(user: Dict[str, Any]) -> Optional[str]:
    """None when `user` may make links, else the reason (role, or a masking / row filter policy applies to them)."""
    if not enabled():
        return "Download links are switched off on this studio."
    if (user or {}).get("role") not in roles():
        return "Your role may not create download links."
    try:
        from web.governance import gateway
        if gateway.is_subject(user):
            return "A masking policy or row filter applies to you, so you cannot create download links (a file would bypass it)."
    except Exception:
        return "Download links cannot be checked against the masking policies right now."
    return None


# ---------------------------------------------------------------- create, list, revoke

def create(user: Dict[str, Any], catalog: str, schema: str, volume: str, path: str, st: os.stat_result, hours: Any) -> Dict[str, Any]:
    """A new link to the file whose stat is `st` (the caller opened it through the volume's checked chain). Returns the token ONCE."""
    try:
        hours = int(hours)
    except (TypeError, ValueError):
        raise LinkError("The lifetime must be a whole number of hours.")
    if not 1 <= hours <= max_hours():
        raise LinkError(f"The lifetime must be between 1 and {max_hours()} hours.")
    token = secrets.token_urlsafe(32)
    lid = "vl_" + uuid.uuid4().hex[:12]
    now = _now()
    expires = now + datetime.timedelta(hours=hours)
    with _LOCK:
        c = _conn()
        try:
            live = c.execute("SELECT count(*) FROM links WHERE creator = ? AND revoked_at IS NULL AND expires_at > ? AND uses < max_uses",
                             (user["username"], _iso(now))).fetchone()[0]
            if live >= max_per_user():
                raise LinkLimit(f"You have {live} live download links, the most allowed: revoke one first.")
            c.execute("INSERT INTO links (id, token_sha256, creator, catalog, schema_name, volume, path, inode, size, mtime_ns, created_at,"
                      " expires_at, max_uses) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (lid, hash_token(token), user["username"], catalog, schema, volume, path, st.st_ino, st.st_size, st.st_mtime_ns,
                       _iso(now), _iso(expires), max_uses()))
            c.commit()
        finally:
            c.close()
    return {"id": lid, "token": token, "expires_at": _iso(expires), "max_uses": max_uses()}


FILE_GONE = "file changed or gone"


def _file_is_there(r: sqlite3.Row) -> bool:
    """The link's file still exists and is the one linked (same inode, size, modification time), read through the volume's
    checked directory chain like a download."""
    try:
        from web.volumes import open_volume_file
        fd, _name, _size = open_volume_file(r["catalog"], r["schema_name"], r["volume"], r["path"])
    except Exception:
        return False
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    return (st.st_ino, st.st_size, st.st_mtime_ns) == (r["inode"], r["size"], r["mtime_ns"])


def _state(r: sqlite3.Row, check_file: bool = False) -> str:
    if r["revoked_at"]:
        return "revoked"
    if r["expires_at"] <= _iso(_now()):
        return "expired"
    if r["uses"] >= r["max_uses"]:
        return "used up"
    if check_file and not _file_is_there(r):
        return FILE_GONE
    return "live"


def _public(r: sqlite3.Row, check_file: bool = False) -> Dict[str, Any]:
    return {"id": r["id"], "creator": r["creator"], "catalog": r["catalog"], "schema": r["schema_name"], "volume": r["volume"],
            "path": r["path"], "created_at": r["created_at"], "expires_at": r["expires_at"], "uses": r["uses"],
            "max_uses": r["max_uses"], "revoked_at": r["revoked_at"], "revoked_by": r["revoked_by"], "state": _state(r, check_file)}


def list_for(user: Dict[str, Any], all_users: bool = False) -> List[Dict[str, Any]]:
    c = _conn()
    try:
        if all_users and user.get("role") == "admin":
            rows = c.execute("SELECT * FROM links ORDER BY created_at DESC, rowid DESC LIMIT 1000").fetchall()
        else:
            rows = c.execute("SELECT * FROM links WHERE creator = ? ORDER BY created_at DESC, rowid DESC LIMIT 1000", (user["username"],)).fetchall()
        return [_public(r, check_file=True) for r in rows]
    finally:
        c.close()


def revoke(user: Dict[str, Any], link_id: str) -> Optional[Dict[str, Any]]:
    """The link after revoking it, or None when it does not exist or is someone else's (and the caller is no admin)."""
    with _LOCK:
        c = _conn()
        try:
            r = c.execute("SELECT * FROM links WHERE id = ?", (link_id,)).fetchone()
            if r is None or (r["creator"] != user.get("username") and user.get("role") != "admin"):
                return None
            if not r["revoked_at"]:
                c.execute("UPDATE links SET revoked_at = ?, revoked_by = ? WHERE id = ?", (_iso(_now()), user.get("username"), link_id))
                c.commit()
            return _public(c.execute("SELECT * FROM links WHERE id = ?", (link_id,)).fetchone())
        finally:
            c.close()


# ---------------------------------------------------------------- use

def find(token: str) -> Optional[Dict[str, Any]]:
    """The live link for `token` (not revoked, not expired, uses left), or None. Counts nothing: `count_use` does, once the
    download is about to be served, so a refused download never spends a use."""
    if not enabled() or not token or len(token) > 200:
        return None
    c = _conn()
    try:
        r = c.execute("SELECT * FROM links WHERE token_sha256 = ? AND revoked_at IS NULL AND expires_at > ? AND uses < max_uses",
                      (hash_token(token), _iso(_now()))).fetchone()
        return {**_public(r), "inode": r["inode"], "size": r["size"], "mtime_ns": r["mtime_ns"]} if r else None
    finally:
        c.close()


def count_use(link_id: str) -> Optional[int]:
    """Counts one use when the link is still live at this moment (expiry, revoke and the limit checked in the same statement);
    returns the use number, or None when it no longer is (revoked or used up meanwhile)."""
    with _LOCK:
        c = _conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE links SET uses = uses + 1 WHERE id = ? AND revoked_at IS NULL AND expires_at > ? AND uses < max_uses",
                            (link_id, _iso(_now())))
            if cur.rowcount != 1:
                c.rollback()
                return None
            n = c.execute("SELECT uses FROM links WHERE id = ?", (link_id,)).fetchone()[0]
            c.commit()
            return n
        finally:
            c.close()


def same_file(link: Dict[str, Any], st: os.stat_result) -> bool:
    return (st.st_ino, st.st_size, st.st_mtime_ns) == (link["inode"], link["size"], link["mtime_ns"])


# ---------------------------------------------------------------- guessing

MISS_LIMIT, MISS_WINDOW = 30, 600
_MISSES: Dict[str, List[float]] = {}
_MISS_LOCK = threading.Lock()


def blocked(address: str) -> bool:
    now = time.monotonic()
    with _MISS_LOCK:
        hits = [t for t in _MISSES.get(address, []) if now - t < MISS_WINDOW]
        _MISSES[address] = hits
        return len(hits) >= MISS_LIMIT


def missed(address: str) -> None:
    with _MISS_LOCK:
        _MISSES.setdefault(address, []).append(time.monotonic())
        if len(_MISSES) > 10000:                       # a flood of addresses: forget the oldest half
            for k in list(_MISSES)[:5000]:
                _MISSES.pop(k, None)
