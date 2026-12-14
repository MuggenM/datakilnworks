"""
The supplier portal's own store: everything the portal process WRITES (design
docs/superpowers/specs/2026-12-07-portal-own-session-store-design.md).

`DKW_PORTAL_STATE_DIR` (compose: volume `dkw-portal-state`, mounted read-write in the portal, the studio and the init container;
unset = `$WAREHOUSE_DIR/.metadata`, the old place, for tests and plain runs) holds:
  portal_jwt_secret   the key supplier session tokens are signed with (web/auth.py); the studio's jwt_secret never reaches the portal
  portal_auth.db      sessions of supplier accounts (same table as web/sessions.py), sign-in challenges of the portal surface and
                      the suppliers' passkeys (same tables as web/webauthn_auth.py), `enrollment_claims` (an enrolment link a supplier
                      used: the link itself stays in the studio's auth.db) and `outbox`

The portal reads what the studio publishes (web/portal_publish.py), never its databases. What it has to tell the studio goes to the outbox: its audit events
(`portal_store.audit` with an `external` actor), PASSKEY_ENROLL_USED and the supplier's sign-in time. `ingest()` (the studio's
portal_watch_tick every 15 s, and the portal reports before they read) moves them into portal_audit / governance_audit /
users.last_login_at, keeping each event's own time. `migrate()` (init step and studio start) moves supplier passkeys and session rows
an older version kept in auth.db into this store, and copies `governance_salt` (hash masks must give the studio's values) into
`shared/`, which the portal uses as its DKW_COMPUTE_SECRETS_DIR: the portal is never given the compute keys themselves
(`compute_token` runs SQL on a compute node, which can write the warehouse and the studio's code).

Which store a row belongs to is decided by the data, never by the process: sessions and passkeys of `external` accounts and challenges
of the `portal` surface are here, everything else in auth.db. So the studio (which reads and writes both) ends supplier sessions with the
same calls as before, and a test can run both apps in one process.
"""

import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("localspark.portal_state")

KEY_FILE = "portal_jwt_secret"
DB_FILE = "portal_auth.db"
_ready: set = set()
_ready_lock = threading.Lock()
_ingest_lock = threading.Lock()


# The portal runs as its own user (kernel_isolation.PORTAL_UID), the studio and the init container as root. The store stays ROOT's and is
# shared with the portal's group, so a portal of the previous version (root without capabilities) can still read it after a rollback. The
# folder is sticky: the portal makes and removes SQLite's journals there, but cannot replace root's files with links the studio would follow.
DIR_MODE, DB_MODE, KEY_MODE, SHARED_DIR_MODE = 0o3770, 0o660, 0o640, 0o750


def _share(path: str, mode: int) -> None:
    """Gives a file or folder of a separate store to the portal's group (root only; OSError for a link)."""
    if (os.getenv("DKW_PORTAL_STATE_DIR") or "").strip() and os.geteuid() == 0:
        from web.kernel_isolation import share_with_portal
        share_with_portal(path, mode)


def _refuse_link(path: str) -> str:
    if os.path.islink(path):
        raise RuntimeError(f"{path} is a link: refused")
    return path


def state_dir() -> str:
    d = (os.getenv("DKW_PORTAL_STATE_DIR") or "").strip() or os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata")
    if not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
        _share(d, DIR_MODE)
    return d


def db_path() -> str:
    return _refuse_link(os.path.join(state_dir(), DB_FILE))


def signing_key() -> str:
    """The portal's session signing key, created once (O_EXCL, racing processes agree), readable by root and the portal's group only."""
    path = _refuse_link(os.path.join(state_dir(), KEY_FILE))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
        _share(path, KEY_MODE)
    except FileExistsError:
        pass
    for _ in range(50):
        with open(path, "r") as f:
            value = f.read().strip()
        if value:
            return value
        time.sleep(0.02)
    raise RuntimeError(f"{path} is empty")


def _init(c: sqlite3.Connection) -> None:
    from web import sessions
    with c:
        sessions.init_sessions_table(c)
        c.execute("""CREATE TABLE IF NOT EXISTS webauthn_credentials (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, public_key TEXT NOT NULL,
            sign_count INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, transports TEXT, device_type TEXT, backed_up INTEGER NOT NULL DEFAULT 0,
            uv INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, last_used_at INTEGER, aaguid TEXT, attestation_fmt TEXT,
            attested INTEGER NOT NULL DEFAULT 0)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_webauthn_user ON webauthn_credentials(user_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS webauthn_challenges (id TEXT PRIMARY KEY, challenge TEXT NOT NULL, purpose TEXT NOT NULL,
            user_id TEXT, expires INTEGER NOT NULL, surface TEXT NOT NULL DEFAULT 'portal', client TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS enrollment_claims (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, claimed_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT NOT NULL,
            payload TEXT NOT NULL)""")


def conn() -> sqlite3.Connection:
    """A connection to portal_auth.db (schema made once per path and process)."""
    path = db_path()
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    if path not in _ready:
        with _ready_lock:
            if path not in _ready:
                _init(c)
                try:
                    os.chmod(path, 0o600)                  # not the portal's to change in its own container: already 0660, see _share
                except OSError:
                    pass
                _share(path, DB_MODE)
                _ready.add(path)
    return c


def count_credentials(user_id: str) -> int:
    c = conn()
    try:
        return c.execute("SELECT COUNT(*) FROM webauthn_credentials WHERE user_id = ?", (user_id,)).fetchone()[0]
    finally:
        c.close()


# ---------------------------------------------------------------- outbox (portal -> studio)

KINDS = ("audit", "governance", "login")


def outbox_add(kind: str, payload: Dict[str, Any], ts: Optional[int] = None) -> None:
    assert kind in KINDS
    c = conn()
    try:
        with c:
            c.execute("INSERT INTO outbox (ts, kind, payload) VALUES (?,?,?)", (int(ts or time.time()), kind, json.dumps(payload, default=str)))
    finally:
        c.close()


def ingest(limit: int = 5000) -> int:
    """STUDIO side: moves the outbox into the studio's records and returns how many events it moved. governance_audit and
    users.last_login_at are written first, then portal_audit and the outbox deletion in ONE transaction (portal.db with this store
    attached): a crash in between can repeat a governance_audit row, never lose a portal_audit row or write one twice."""
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():
        return 0
    with _ingest_lock:
        c = conn()
        try:
            batch = c.execute("SELECT id, ts, kind, payload FROM outbox ORDER BY id LIMIT ?", (limit,)).fetchall()
        finally:
            c.close()
        if not batch:
            return 0
        events = [(r["id"], r["ts"], r["kind"], json.loads(r["payload"])) for r in batch]
        last = events[-1][0]
        _governance_rows(events)
        _logins(events)
        from web import portal_store
        portal_store.init_portal_db()
        pc = sqlite3.connect(portal_store.db_path(), timeout=30)
        try:
            pc.execute("ATTACH DATABASE ? AS ob", (db_path(),))
            with pc:
                for _, ts, kind, p in events:
                    if kind == "audit":
                        pc.execute("""INSERT INTO portal_audit (ts, actor_id, actor_name, event, audience, dataset, profile_hash, gdpr_ref, outcome, detail)
                                      VALUES (?,?,?,?,?,?,?,?,?,?)""",
                                   (ts, p.get("actor_id") or "", p.get("actor_name") or "", p["event"], p.get("audience"), p.get("dataset"),
                                    p.get("profile_hash"), p.get("gdpr_ref"), p.get("outcome") or "ok", p.get("detail")))
                pc.execute("DELETE FROM ob.outbox WHERE id <= ?", (last,))
        finally:
            pc.close()
        return len(events)


def _iso(ts: int) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")     # governance store.utcnow's format


def _governance_rows(events) -> None:
    rows = []
    for _, ts, kind, p in events:
        if kind == "audit":
            rows.append((ts, p.get("actor_name") or "system", f"PORTAL_{p['event'].upper()}", p.get("subject") or f"portal:{p.get('dataset') or p.get('audience') or ''}",
                         {k: v for k, v in (("audience", p.get("audience")), ("dataset", p.get("dataset")), ("outcome", p.get("outcome") or "ok")) if v}))
        elif kind == "governance":
            rows.append((ts, p.get("actor") or "system", p["action"], p.get("object"), p.get("detail") or {}))
    if not rows:
        return
    try:
        from web.governance import store
        store.init_governance_db()
        g = store.get_db()
        try:
            for ts, actor, action, obj, detail in rows:
                store.write_audit(g, actor, action, obj, detail, ts=_iso(ts))
            g.commit()
        finally:
            g.close()
    except Exception as exc:
        logger.warning(f"could not mirror portal events into governance_audit: {exc}")


def _logins(events) -> None:
    latest: Dict[str, int] = {}
    for _, ts, kind, p in events:
        if kind == "login" and p.get("user_id"):
            latest[p["user_id"]] = max(ts, latest.get(p["user_id"], 0))
    if not latest:
        return
    import datetime
    from web import auth
    try:
        c = auth.get_db_connection()
        try:
            with c:
                for uid, ts in latest.items():
                    c.execute("UPDATE users SET last_login_at = ? WHERE id = ?",
                              (datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), uid))
        finally:
            c.close()
    except sqlite3.Error as exc:
        logger.warning(f"could not record portal sign-in times: {exc}")


# ---------------------------------------------------------------- upgrade (studio side)

SHARED_DIR = "shared"
SHARED_SECRETS = ("governance_salt",)


def share_secrets() -> list:
    """STUDIO side: copies the few compute-shared values the portal needs (governance_salt) into `<state dir>/shared/` (for the
    portal's group only, atomic replace, only when different). Only when the studio has both DKW_COMPUTE_SECRETS_DIR and DKW_PORTAL_STATE_DIR: otherwise the portal
    reads them where they are (.metadata, read-only). Returns the names copied."""
    if not (os.getenv("DKW_COMPUTE_SECRETS_DIR") or "").strip() or not (os.getenv("DKW_PORTAL_STATE_DIR") or "").strip():
        return []
    from web.secrets_store import load_or_create_secret
    target = os.path.join(state_dir(), SHARED_DIR)
    os.makedirs(_refuse_link(target), mode=0o700, exist_ok=True)
    _share(target, SHARED_DIR_MODE)
    copied = []
    for name in SHARED_SECRETS:
        value = load_or_create_secret(name)
        dst = os.path.join(target, name)
        if os.path.isfile(dst) and not os.path.islink(dst):
            with open(dst) as f:
                same = f.read().strip() == value
            if same:
                _share(dst, KEY_MODE)
                continue
        tmp = f"{dst}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
        _share(tmp, KEY_MODE)
        os.replace(tmp, dst)
        copied.append(name)
    return copied


def migrate() -> Dict[str, int]:
    """Moves what an older version kept in auth.db for supplier accounts: their passkeys (copied, then removed from auth.db) and their
    session rows (removed: those tokens were signed with the studio key, which the portal no longer accepts), and shares
    governance_salt with the portal (share_secrets). Idempotent."""
    from web import auth
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():
        return {"passkeys": 0, "sessions": 0}
    share_secrets()
    signing_key()
    conn().close()
    for path, mode in ((state_dir(), DIR_MODE), (db_path(), DB_MODE), (os.path.join(state_dir(), KEY_FILE), KEY_MODE)):
        _share(path, mode)                                 # a store made by an older version was root's alone
    a = auth.get_db_connection()
    p = conn()
    try:
        ext = [r[0] for r in a.execute("SELECT id FROM users WHERE role = 'external'").fetchall()]
        if not ext:
            return {"passkeys": 0, "sessions": 0}
        marks = ",".join("?" * len(ext))
        creds = [dict(r) for r in a.execute(f"SELECT * FROM webauthn_credentials WHERE user_id IN ({marks})", ext).fetchall()]
        cols = {r[1] for r in p.execute("PRAGMA table_info(webauthn_credentials)").fetchall()}
        with p:
            for cr in creds:
                keep = {k: v for k, v in cr.items() if k in cols}
                p.execute(f"INSERT OR IGNORE INTO webauthn_credentials ({','.join(keep)}) VALUES ({','.join('?' * len(keep))})", list(keep.values()))
        moved_ids = {r[0] for r in p.execute(f"SELECT id FROM webauthn_credentials WHERE user_id IN ({marks})", ext).fetchall()}
        with a:
            n_cred = 0
            for cr in creds:
                if cr["id"] in moved_ids:
                    n_cred += a.execute("DELETE FROM webauthn_credentials WHERE id = ?", (cr["id"],)).rowcount
            n_sess = a.execute(f"DELETE FROM sessions WHERE user_id IN ({marks})", ext).rowcount
        if n_cred or n_sess:
            logger.info(f"portal store: moved {n_cred} supplier passkey(s) out of auth.db, removed {n_sess} supplier session row(s)")
        return {"passkeys": n_cred, "sessions": n_sess}
    finally:
        a.close()
        p.close()
