"""
Multi-User Role-Based Access Control (RBAC) & Authentication Engine for Localspark.
Provides PBKDF2-HMAC-SHA256 password hashing, PyJWT token generation/verification,
SQLite persistence for users and settings, and FastAPI authentication dependencies.
"""

import os
import sqlite3
import datetime
import time
import hashlib
import secrets
import logging
from typing import Dict, Any, List, Optional
from datetime import timedelta

import jwt
from fastapi import Request, HTTPException, Depends, status

from web.secrets_store import connect_sqlite, load_or_create_secret, secret_path, studio_data_readonly

logger = logging.getLogger("localspark.auth")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
# The accounts database: DKW_ACCOUNTS_DIR, else with the keys (DKW_SECRETS_DIR, web/secrets_store.py), else .metadata as before.
AUTH_DB_FILE = secret_path("auth.db")

_STUDIO_KEY: Optional[str] = None


def _studio_key() -> str:
    """The studio's session signing key (jwt_secret), loaded on first use: the supplier portal's process never loads it (it signs and
    checks with its own key, web/portal_state.py) and is not given the volume it is in. The previous hard-coded default key lived in
    the public repository, so anyone could forge an admin token."""
    global _STUDIO_KEY
    if _STUDIO_KEY is None:
        _STUDIO_KEY = os.getenv("JWT_SECRET_KEY") or load_or_create_secret("jwt_secret")
    return _STUDIO_KEY


def __getattr__(name: str):
    if name == "JWT_SECRET_KEY":          # `from web.auth import JWT_SECRET_KEY` (apps, mfa, oidc) still works, lazily
        return _studio_key()
    raise AttributeError(name)


def signing_key(surface: str = "studio") -> str:
    """The key a surface's session tokens are signed and checked with: the studio's jwt_secret, or the portal's own key."""
    if surface == "portal":
        from web import portal_state
        return portal_state.signing_key()
    return _studio_key()


JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours

COOKIE_NAME = "localspark_session"


def get_db_connection() -> sqlite3.Connection:
    """Returns a SQLite connection to the auth database (read-only in the supplier portal's process: DKW_STUDIO_DATA_READONLY)."""
    if not studio_data_readonly():
        os.makedirs(os.path.dirname(AUTH_DB_FILE), exist_ok=True)
    conn = connect_sqlite(AUTH_DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def _init_admin_from_env() -> "tuple[str, str, str]":
    """
    Reads the bootstrap admin from INIT_ADMIN_USERNAME / INIT_ADMIN_PASSWORD_HASH / INIT_ADMIN_DISPLAY_NAME.
    Raises SystemExit(1) (logged, not a traceback) if the studio is starting with no accounts at all and no
    admin is configured -- a fresh deployment with nobody able to log in is a misconfiguration, not something to
    paper over with a hardcoded default password. Generate the hash with:
        docker compose exec datakilnworks-studio python -m web.auth hash-password
    """
    import re
    username = (os.getenv("INIT_ADMIN_USERNAME") or "admin").strip().lower()
    pw_hash = (os.getenv("INIT_ADMIN_PASSWORD_HASH") or "").strip()
    display_name = (os.getenv("INIT_ADMIN_DISPLAY_NAME") or "Administrator").strip()
    if not pw_hash:
        logger.critical(
            "No admin account exists yet and INIT_ADMIN_PASSWORD_HASH is not set. Generate one with "
            "`docker compose exec datakilnworks-studio python -m web.auth hash-password`, then set "
            "INIT_ADMIN_USERNAME (default 'admin') and INIT_ADMIN_PASSWORD_HASH in the environment (e.g. .env) "
            "and restart. Refusing to start with no way to log in."
        )
        raise SystemExit(1)
    if not re.fullmatch(r"pbkdf2_sha256\$\d+\$[0-9a-f]+\$[0-9a-f]+", pw_hash):
        logger.critical(
            "INIT_ADMIN_PASSWORD_HASH is not a hash this build recognises (expected the output of "
            "`python -m web.auth hash-password`). Refusing to store it as-is: if this is meant to be the plain "
            "password rather than its hash, every login would then compare against it in the clear."
        )
        raise SystemExit(1)
    if not username or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", username):
        logger.critical(f"INIT_ADMIN_USERNAME '{username}' is not a usable username.")
        raise SystemExit(1)
    return username, pw_hash, display_name or "Administrator"


# Every role an account can have. `external` = a supplier's account: it signs in to the supplier portal (web/portal.py) only, and the
# studio refuses its sessions (session_user's surface). `release_approver` = a member of the approver team who reviews portal
# releases in the studio and reaches nothing else there (the approver gate in app.py). Switching an account to or from `external`
# is refused: an internal account with grants must never become an outside one, nor the reverse.
ROLES = ("admin", "power_user", "user", "release_approver", "external")
INTERNAL_ROLES = tuple(r for r in ROLES if r != "external")
SURFACES = ("studio", "portal")
_ROLE_CHECK = "CHECK(role IN (" + ", ".join(f"'{r}'" for r in ROLES) + "))"


def _migrate_role_check(conn) -> None:
    """An auth.db made before the portal roles existed has CHECK(role IN ('admin', 'power_user', 'user')) on users. SQLite cannot
    alter a CHECK, so the table is rebuilt from its own stored DDL with only that list replaced (every column, as later ALTERs left
    it), the rows copied, the table's indexes recreated, inside one savepoint, and checked with PRAGMA integrity_check."""
    import re as _re
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
    if "'external'" in ddl:
        return
    new_ddl, n = _re.subn(r"CHECK\s*\(\s*role\s+IN\s*\([^)]*\)\s*\)", _ROLE_CHECK, ddl, count=1)
    if n != 1:
        raise RuntimeError("auth.db: the users table has no recognisable role CHECK; refusing to rebuild it")
    new_ddl = _re.sub(r"^\s*CREATE TABLE\s+(IF NOT EXISTS\s+)?\"?users\"?", "CREATE TABLE users_new", new_ddl, count=1)
    indexes = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='users' AND sql IS NOT NULL")]
    before = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.execute("SAVEPOINT dkw_role_check")
    try:
        conn.execute(new_ddl)
        conn.execute("INSERT INTO users_new SELECT * FROM users")
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        for sql in indexes:
            conn.execute(sql)
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
        after = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if ok != "ok" or after != before:
            raise RuntimeError(f"auth.db: role CHECK migration failed its check ({ok}, {before} -> {after} rows)")
    except Exception:
        conn.execute("ROLLBACK TO dkw_role_check")
        conn.execute("RELEASE dkw_role_check")
        raise
    conn.execute("RELEASE dkw_role_check")
    logger.info(f"auth.db: users.role now admits {', '.join(ROLES)} ({before} accounts kept)")


def init_auth_db():
    """Initializes auth.db tables and seeds default users if empty."""
    os.makedirs(METADATA_DIR, exist_ok=True)
    conn = get_db_connection()
    try:
        with conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'power_user', 'user', 'release_approver', 'external')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login_at TEXT
            );
            """)

            # Columns added after the first release: `auth_source` ('local' = password kept in this database; anything else is
            # an external identity provider that owns the password) and `password_changed_at` (epoch seconds; sessions issued
            # before it are no longer accepted).
            existing = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "auth_source" not in existing:
                conn.execute("ALTER TABLE users ADD COLUMN auth_source TEXT NOT NULL DEFAULT 'local'")
            if "password_changed_at" not in existing:
                conn.execute("ALTER TABLE users ADD COLUMN password_changed_at INTEGER")
            # `deleted_at` (nullable): soft-deleted, distinct from `is_active`. A deactivated user (is_active=0,
            # deleted_at NULL) stays in the list, greyed out -- an admin paused them, or LDAP sync no longer found
            # their directory entry. A deleted user (deleted_at set) is hidden from the list by default and always
            # implicitly inactive; `list_users(include_deleted=True)` or the UI's "Show deleted users" reveals them.
            # Two-factor (TOTP) state, owned by web/mfa.py. Never returned by the user getters below.
            for col, ddl in (("totp_secret", "TEXT"), ("totp_pending", "TEXT"), ("totp_enabled", "INTEGER NOT NULL DEFAULT 0"),
                             ("totp_last_step", "INTEGER NOT NULL DEFAULT 0"), ("totp_backup", "TEXT"),
                             ("totp_failures", "INTEGER NOT NULL DEFAULT 0"), ("totp_locked_until", "INTEGER NOT NULL DEFAULT 0")):
                if col not in existing:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            # Organisation-wide MFA policy (web/mfa_policy.py): when the account enrolled, an administrator's exemption (with reason) and an extended deadline.
            for col, ddl in (("totp_enrolled_at", "INTEGER"), ("mfa_exempt", "INTEGER NOT NULL DEFAULT 0"), ("mfa_exempt_reason", "TEXT"), ("mfa_deadline_override", "INTEGER")):
                if col not in existing:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            # SCIM 2.0 provisioning (web/scim.py): only accounts SCIM created (scim_managed = 1) are visible to and changeable by a SCIM client.
            for col, ddl in (("scim_managed", "INTEGER NOT NULL DEFAULT 0"), ("scim_external_id", "TEXT"), ("scim_extra", "TEXT"), ("scim_modified_at", "TEXT")):
                if col not in existing:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            if "deleted_at" not in existing:
                conn.execute("ALTER TABLE users ADD COLUMN deleted_at TEXT")
            # WebAuthn passkeys / security keys (web/webauthn_auth.py): the public key of each credential, and the single-use challenges of sign-ins in progress.
            conn.execute("""CREATE TABLE IF NOT EXISTS webauthn_credentials (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, public_key TEXT NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0,
                name TEXT NOT NULL, transports TEXT, device_type TEXT, backed_up INTEGER NOT NULL DEFAULT 0, uv INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, last_used_at INTEGER)""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_webauthn_user ON webauthn_credentials(user_id)")
            if "passwordless" not in existing:                     # passkey-only account: no usable password (web/webauthn_auth.py enrolment links)
                conn.execute("ALTER TABLE users ADD COLUMN passwordless INTEGER NOT NULL DEFAULT 0")
            conn.execute("""CREATE TABLE IF NOT EXISTS webauthn_enrollments (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL, created_by TEXT, created_at INTEGER NOT NULL, used_at INTEGER)""")
            for col, ddl in (("aaguid", "TEXT"), ("attestation_fmt", "TEXT"), ("attested", "INTEGER NOT NULL DEFAULT 0")):        # authenticator model / attestation (webauthn_policy)
                if col not in {r[1] for r in conn.execute("PRAGMA table_info(webauthn_credentials)").fetchall()}:
                    conn.execute(f"ALTER TABLE webauthn_credentials ADD COLUMN {col} {ddl}")
            conn.execute("""CREATE TABLE IF NOT EXISTS webauthn_policy (id INTEGER PRIMARY KEY CHECK (id = 1), mode TEXT NOT NULL DEFAULT 'none', allowed TEXT NOT NULL DEFAULT '[]',
                roots_pem TEXT NOT NULL DEFAULT '', updated_by TEXT, updated_at INTEGER)""")
            if "hardware_roles" not in {r[1] for r in conn.execute("PRAGMA table_info(webauthn_policy)").fetchall()}:
                # Per-role requirement (web/webauthn_auth.py): a role in this list may only register a passkey / security key whose
                # attestation chain verifies (a real hardware authenticator), never a synced passkey -- for example, requiring
                # administrators to use hardware security keys even while the organisation-wide attestation mode stays lenient.
                conn.execute("ALTER TABLE webauthn_policy ADD COLUMN hardware_roles TEXT NOT NULL DEFAULT '[]'")
            conn.execute("INSERT OR IGNORE INTO webauthn_policy (id, mode, allowed, roots_pem) VALUES (1, 'none', '[]', '')")
            conn.execute("""CREATE TABLE IF NOT EXISTS webauthn_challenges (id TEXT PRIMARY KEY, challenge TEXT NOT NULL, purpose TEXT NOT NULL, user_id TEXT, expires INTEGER NOT NULL)""")
            ch_cols = {r[1] for r in conn.execute("PRAGMA table_info(webauthn_challenges)").fetchall()}
            for col, ddl in (("surface", "TEXT NOT NULL DEFAULT 'studio'"), ("client", "TEXT")):      # web/webauthn_auth.py: budgets per surface / address
                if col not in ch_cols:
                    conn.execute(f"ALTER TABLE webauthn_challenges ADD COLUMN {col} {ddl}")
            # `must_change_password`: set when a password was provided by someone other than the account holder
            # (the INIT_ADMIN_* bootstrap, or an admin's reset) rather than chosen by them -- cleared the moment
            # they successfully change it themselves (see reset_user_password).
            if "must_change_password" not in existing:
                conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
            # Supplier accounts (role external, web/portal_admin.py): when the account expires (epoch seconds; renewing moves it) and
            # when the lifecycle loop noted the expiry (sessions revoked, audited once).
            for col, ddl in (("expires_at", "INTEGER"), ("expiry_noted_at", "INTEGER")):
                if col not in existing:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            _migrate_role_check(conn)              # after every ALTER above: the rebuild copies the table as they left it

            conn.execute("""
            CREATE TABLE IF NOT EXISTS catalog_permissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                catalog_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                permission TEXT NOT NULL CHECK(permission IN ('READ', 'WRITE', 'ADMIN')),
                granted_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(catalog_id, user_id)
            );
            """)
            if "expires_at" not in {r[1] for r in conn.execute("PRAGMA table_info(catalog_permissions)")}:
                conn.execute("ALTER TABLE catalog_permissions ADD COLUMN expires_at TEXT")      # web/grant_expiry.py

            # Server-side sessions (web/sessions.py): every session token names a row, so signing out really ends it.
            from web import sessions as _sessions
            _sessions.init_sessions_table(conn)
            from web import access_tokens as _access_tokens
            _access_tokens.init_table(conn)

            conn.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_by TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)

            now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            # Bootstrap the first admin from INIT_ADMIN_* environment variables. Only ever considered when the
            # users table is genuinely empty (bootstrap-only: once any account exists, these variables are never
            # consulted again, so they can be removed from the environment after the first start without effect,
            # and an admin who changes their password will never have it silently reverted on the next restart).
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM users")
            count = cur.fetchone()[0]

            if count == 0:
                username, pw_hash, display_name = _init_admin_from_env()
                user_id = f"u_{username}_{secrets.token_hex(4)}"
                cur.execute("""
                    INSERT INTO users (id, username, password_hash, display_name, role, is_active, created_at, must_change_password)
                    VALUES (?, ?, ?, ?, 'admin', 1, ?, 1)
                """, (user_id, username, pw_hash, display_name, now_str))
                logger.info(f"Bootstrapped admin account '{username}' from INIT_ADMIN_* environment variables "
                           "(must_change_password set: it will be required to change it on first login).")

            # Seed initial default settings
            conn.execute("""
                INSERT OR IGNORE INTO app_settings (key, value_json, updated_by, updated_at)
                VALUES 
                    ('workspace_name', '"Localspark Lakehouse Studio"', 'admin', ?),
                    ('allow_guest_mode', 'false', 'admin', ?),
                    ('default_warehouse', '"wh_starter"', 'admin', ?),
                    ('session_timeout_minutes', '1440', 'admin', ?)
                """, (now_str, now_str, now_str, now_str))
            logger.info("Successfully initialized and seeded auth.db")
    finally:
        conn.close()


def hash_password(password: str) -> str:
    """Hashes a password using PBKDF2-HMAC-SHA256 with 100,000 iterations and a 16-byte random salt."""
    salt = secrets.token_hex(16)
    pw_hash = hashlib.pbkdf2_hmac(
        'sha256',
        password.encode('utf-8'),
        salt.encode('utf-8'),
        100000
    ).hex()
    return f"pbkdf2_sha256$100000${salt}${pw_hash}"


def verify_password(password: str, hashed: str) -> bool:
    """Verifies a plain password against the stored PBKDF2 hash."""
    try:
        parts = hashed.split('$')
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = parts[2]
        expected_hash = parts[3]

        candidate_hash = hashlib.pbkdf2_hmac(
            'sha256',
            password.encode('utf-8'),
            salt.encode('utf-8'),
            iterations
        ).hex()

        return secrets.compare_digest(candidate_hash, expected_hash)
    except Exception as e:
        logger.warning(f"Error verifying password: {e}")
        return False


def role_idle_seconds(role: Optional[str]) -> int:
    """The idle limit a new session of this role gets: supplier accounts PORTAL_IDLE_MINUTES (default 30), others none (only
    SESSION_IDLE_MINUTES, if set)."""
    if role != "external":
        return 0
    try:
        return max(0, int(float(os.getenv("PORTAL_IDLE_MINUTES", "30") or 30) * 60))
    except ValueError:
        return 1800


def account_expired(user: Optional[Dict[str, Any]]) -> bool:
    """A supplier account past its `expires_at` (12 months after the invitation or the last renewal): sign-in refused, sessions end.
    The account itself is kept for the audit trail. Internal accounts never expire this way."""
    if not user or user.get("role") != "external":
        return False
    exp = user.get("expires_at")
    return bool(exp) and int(exp) <= int(time.time())


def create_access_token(user: Dict[str, Any], expires_delta: Optional[timedelta] = None, extra_claims: Optional[Dict[str, Any]] = None,
                        request: Optional[Request] = None, method: str = "") -> str:
    """Starts a server-side session (web/sessions.py) and returns the signed JWT that names it (`sid`), carrying sub, username,
    display_name and role. `extra_claims` (for example a SAML session's name_id/session_index, so Single Logout can later name the
    session the IdP itself issued) is merged in first, so it can never override the fixed identity/expiry/session claims below.
    `request` (address, user agent) and `method` (password, oidc, saml, ...) are only recorded for the account holder's session list."""
    from web import sessions
    now = datetime.datetime.now(datetime.timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    extra = dict(extra_claims or {})
    surface = "portal" if user.get("role") == "external" else "studio"       # a supplier's session: the portal's store and key
    sid = sessions.create(user["id"], int(expire.timestamp()), method=method, meta=sessions.client_meta(request),
                          saml_name_id=str(extra.get("saml_name_id") or ""), saml_session_index=str(extra.get("saml_session_index") or ""),
                          idle_limit=role_idle_seconds(user.get("role")), store=surface)
    to_encode = extra
    to_encode.update({
        "sub": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "sid": sid,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp())
    })

    return jwt.encode(to_encode, signing_key(surface), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str, surface: str = "studio") -> Optional[Dict[str, Any]]:
    """Decodes and validates a JWT token of that surface (its own key), returning payload dict or None if invalid/expired."""
    try:
        payload = jwt.decode(token, signing_key(surface), algorithms=[JWT_ALGORITHM])
        if "purpose" in payload:
            return None           # single-purpose tokens (MFA step, OIDC state) are never sessions, whatever they are signed with
        return payload
    except Exception:
        return None


def session_user(token: Optional[str], surface: str = "studio") -> Optional[Dict[str, Any]]:
    """The live user behind a session token, or None. The ONE check every caller uses (get_current_user and the gate middlewares
    in app.py): valid signature and expiry, not a single-purpose token, a live server-side session (web/sessions.py) that belongs to
    the token's subject, an active and not deleted account, and not issued before the account's last password change. A token
    without a `sid` (minted before server-side sessions existed) is refused: signing in again issues one.
    `surface`: the studio (default) never accepts an `external` account, the supplier portal accepts nothing else, so each process
    only ever serves its own kind of account and every existing caller is closed to suppliers without being touched."""
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}")
    if not token:
        return None
    payload = decode_access_token(token, surface)
    if not payload or "sub" not in payload or not payload.get("sid"):
        return None
    from web import sessions
    if not sessions.validate(payload["sid"], payload["sub"], store=surface):
        return None
    user = get_user_by_id(payload["sub"])
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at"):
        return None
    changed = user.get("password_changed_at")
    if changed and int(payload.get("iat", 0)) < int(changed):
        return None
    if (user.get("role") == "external") != (surface == "portal"):
        return None
    if account_expired(user):
        return None
    return user


def current_session_id(request: Request) -> Optional[str]:
    """Public id of the session the request is made with (cookie or bearer), or None."""
    token = request.cookies.get(COOKIE_NAME)
    header = request.headers.get("Authorization") or ""
    if not token and header.startswith("Bearer "):
        token = header[7:].strip()
    payload = decode_access_token(token) if token else None
    if not payload or not payload.get("sid"):
        return None
    from web import sessions
    return sessions.public_id_of(payload["sid"])


def end_session(token: Optional[str], reason: str = "signed out", surface: str = "studio") -> bool:
    """Revokes the server-side session behind a token of that surface (logout). Signature-checked, expiry ignored: an expired token is
    harmless anyway."""
    if not token:
        return False
    try:
        payload = jwt.decode(token, signing_key(surface), algorithms=[JWT_ALGORITHM], options={"verify_exp": False})
    except Exception:
        return False
    if "purpose" in payload or not payload.get("sid"):
        return False
    from web import sessions
    return sessions.revoke_secret(payload["sid"], reason, store=surface)


def revoke_user_sessions(user_id: str, reason: str, except_id: Optional[str] = None) -> int:
    from web import sessions
    return sessions.revoke_all(user_id, reason, except_id=except_id)


# ==============================================================================
# USER CRUD OPERATIONS
# ==============================================================================

_MFA_SECRET_COLUMNS = ("totp_secret", "totp_pending", "totp_last_step", "totp_backup", "totp_failures", "totp_locked_until", "totp_enrolled_at")


def _portal_passkeys(u: Dict[str, Any]) -> int:
    """A supplier's passkeys are in the portal's store (web/portal_state.py), not in auth.db."""
    if u.get("role") != "external":
        return 0
    try:
        from web import portal_state
        return portal_state.count_credentials(u["id"])
    except Exception as exc:
        logger.warning(f"could not count the portal passkeys of {u.get('username')!r}: {exc}")
        return 0


def _public_user(u: Dict[str, Any]) -> Dict[str, Any]:
    """A user row without credentials: no password hash and none of the TOTP secret material (the getters feed
    /api/auth/me and friends). Exposes only whether MFA is on."""
    u.pop("password_hash", None)
    for col in _MFA_SECRET_COLUMNS:
        u.pop(col, None)
    u["passwordless"] = bool(u.get("passwordless"))
    passkeys = int(u.pop("webauthn_count", 0) or 0) + _portal_passkeys(u)
    u["mfa_enabled"] = bool(u.pop("totp_enabled", 0)) or passkeys > 0          # any second factor: an authenticator app or a passkey / security key
    u["passkey_count"] = passkeys
    return u


def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    """Fetches user record by ID."""
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT *, (SELECT COUNT(*) FROM webauthn_credentials w WHERE w.user_id = users.id) AS webauthn_count FROM users WHERE id = ?", (user_id,)).fetchone()
        if row:
            return _public_user(dict(row))
        return None
    finally:
        conn.close()


def get_user_by_username(username: str, include_password_hash: bool = False) -> Optional[Dict[str, Any]]:
    """Fetches user record by username."""
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT *, (SELECT COUNT(*) FROM webauthn_credentials w WHERE w.user_id = users.id) AS webauthn_count FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
        if row:
            u = _public_user(dict(row))
            if include_password_hash:
                u["password_hash"] = row["password_hash"]
            return u
        return None
    finally:
        conn.close()


def list_users(include_deleted: bool = False) -> List[Dict[str, Any]]:
    """Returns all registered users (excluding password hashes). Soft-deleted ones are omitted unless asked for."""
    conn = get_db_connection()
    try:
        where = "" if include_deleted else "WHERE deleted_at IS NULL"
        rows = conn.execute(
            f"SELECT id, username, display_name, role, is_active, created_at, last_login_at, auth_source, deleted_at, "
            f"must_change_password, totp_enabled, mfa_exempt, mfa_exempt_reason, mfa_deadline_override, scim_managed, passwordless, "
            f"(SELECT COUNT(*) FROM webauthn_credentials w WHERE w.user_id = users.id) AS webauthn_count FROM users {where} ORDER BY created_at ASC").fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["passwordless"] = bool(d.get("passwordless"))
            passkeys = int(d.pop("webauthn_count", 0) or 0) + _portal_passkeys(d)
            d["mfa_enabled"] = bool(d.pop("totp_enabled", 0)) or passkeys > 0
            d["passkey_count"] = passkeys
            d["full_name"] = d.get("display_name") or d["username"]
            d["email"] = f"{d['username']}@localspark.lakehouse"
            result.append(d)
        return result
    finally:
        conn.close()


def create_user(username: str, password: str, display_name: str, role: str = "user") -> Dict[str, Any]:
    """Creates a new user record in auth.db."""
    clean_username = username.strip().lower()
    if not clean_username:
        raise ValueError("Username cannot be empty")
    if role not in ROLES:
        raise ValueError(f"Invalid role '{role}'. Allowed roles: {', '.join(ROLES)}")
    if len(password) < 4:
        raise ValueError("Password must be at least 4 characters long")

    conn = get_db_connection()
    try:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (clean_username,)).fetchone()
        if existing:
            raise ValueError(f"Username '{clean_username}' is already taken.")

        user_id = f"u_{clean_username}_{secrets.token_hex(4)}"
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        pw_hash = hash_password(password)

        with conn:
            conn.execute("""
            INSERT INTO users (id, username, password_hash, display_name, role, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """, (user_id, clean_username, pw_hash, display_name.strip() or clean_username, role, now_str))

        return {
            "id": user_id,
            "username": clean_username,
            "display_name": display_name.strip() or clean_username,
            "role": role,
            "is_active": 1,
            "created_at": now_str
        }
    finally:
        conn.close()


def update_user(user_id: str, display_name: Optional[str] = None, role: Optional[str] = None,
                is_active: Optional[bool] = None, auth_source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Updates user display_name, role, active status, or auth_source."""
    conn = get_db_connection()
    try:
        existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not existing:
            return None

        fields = []
        params = []
        if display_name is not None:
            fields.append("display_name = ?")
            params.append(display_name.strip())
        if role is not None:
            if role not in ROLES:
                raise ValueError(f"Invalid role '{role}'")
            if role != existing["role"] and "external" in (role, existing["role"]):
                raise ValueError("An account cannot be switched to or from the external (supplier) role.")
            fields.append("role = ?")
            params.append(role)
        if is_active is not None:
            fields.append("is_active = ?")
            params.append(1 if is_active else 0)
        if auth_source is not None:
            fields.append("auth_source = ?")
            params.append(auth_source)

        if not fields:
            return get_user_by_id(user_id)

        params.append(user_id)
        with conn:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", params)
        if is_active is False:
            revoke_user_sessions(user_id, "account deactivated")
        from web import access_tokens
        if is_active is False:
            access_tokens.revoke_all(user_id, "account deactivated")
        elif role is not None and role != existing["role"] and role not in access_tokens.TOKEN_ROLES:
            access_tokens.revoke_all(user_id, f"role changed to {role}")

        return get_user_by_id(user_id)
    finally:
        conn.close()


def create_passwordless_user(username: str, display_name: str, role: str = "user") -> Dict[str, Any]:
    """A local account WITHOUT a usable password: it signs in with passkeys only. The hash is random and nobody knows it; the account gets in through an
    enrolment link (web/webauthn_auth.py) that lets its owner register the first passkey."""
    clean_username = username.strip().lower()
    if not clean_username or not all(ch.isalnum() or ch in "._-@" for ch in clean_username):
        raise ValueError("A username has letters, digits and . _ - @ only.")
    if role not in ROLES:
        raise ValueError(f"Invalid role '{role}'. Allowed roles: {', '.join(ROLES)}")
    conn = get_db_connection()
    try:
        if conn.execute("SELECT id FROM users WHERE username = ?", (clean_username,)).fetchone():
            raise ValueError(f"Username '{clean_username}' is already taken.")
        user_id = f"u_{clean_username}_{secrets.token_hex(4)}"
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with conn:
            conn.execute("INSERT INTO users (id, username, password_hash, display_name, role, is_active, created_at, must_change_password, passwordless) VALUES (?, ?, ?, ?, ?, 1, ?, 0, 1)",
                         (user_id, clean_username, hash_password(secrets.token_hex(32)), (display_name or "").strip() or clean_username, role, now_str))
    finally:
        conn.close()
    return get_user_by_id(user_id)


def set_passwordless(user_id: str, on: bool) -> bool:
    """Turns an account passkey-only (the password becomes unusable) or, with `on` False, only flags it as having a password again (reset_user_password does that too).
    Works for a local OR an LDAP-provisioned account: an LDAP account already has an unusable local hash (upsert_external_user), so overwriting it
    with a fresh random one changes nothing about how it authenticates today, but the `passwordless` flag itself makes `/api/auth/login` refuse it
    before it ever reaches the LDAP bind (see login_endpoint), so its directory password stops being a way in at all -- the account signs in with
    a passkey only, exactly like a local passkey-only account. Never for OIDC/SAML: those providers own the whole sign-in exchange already."""
    conn = get_db_connection()
    try:
        with conn:
            if not on:
                return conn.execute("UPDATE users SET passwordless = 0 WHERE id = ?", (user_id,)).rowcount > 0
            done = conn.execute("UPDATE users SET passwordless = 1, password_hash = ?, password_changed_at = ?, must_change_password = 0 WHERE id = ? AND COALESCE(auth_source, 'local') IN ('local', 'ldap')",
                                (hash_password(secrets.token_hex(32)), int(time.time()), user_id)).rowcount > 0
    finally:
        conn.close()
    if done:                                      # after the commit: revoking opens its own connection (inside the transaction it would wait on our own lock)
        revoke_user_sessions(user_id, "password removed")
    return done


def upsert_external_user(username: str, display_name: str, role: str, auth_source: str) -> Dict[str, Any]:
    """
    Creates or updates the local record of an account whose password lives with an external identity provider
    (LDAP, and later OIDC/SAML): a random, never-communicated password hash, so `verify_password` can never
    succeed against it and this account can only sign in through that provider's own auth path. Existing
    `local` accounts are never touched here -- callers must refuse the login before reaching this function.
    """
    clean_username = username.strip().lower()
    if not clean_username:
        raise ValueError("Username cannot be empty")
    if role not in ("admin", "power_user", "user"):
        role = "user"
    conn = get_db_connection()
    try:
        existing = conn.execute("SELECT * FROM users WHERE username = ?", (clean_username,)).fetchone()
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            if (existing["auth_source"] or "local") == "local":
                raise ValueError(f"'{clean_username}' is a local account; it cannot be taken over by {auth_source}.")
            if existing["deleted_at"]:
                # An admin's deletion is a deliberate decision; directory activity (a login, a sync) must never
                # silently undo it. An admin has to restore_user() the account first.
                raise ValueError(f"'{clean_username}' was deleted; an administrator must restore it before it can sign in again.")
            if existing["scim_managed"]:
                # SCIM is authoritative for its accounts: a sign-in through the identity provider must not change their role or name
                # (or reactivate a deactivated one; the login modules refuse inactive accounts before they get here).
                return get_user_by_id(existing["id"])
            with conn:
                conn.execute("UPDATE users SET display_name = ?, role = ?, is_active = 1, auth_source = ? WHERE id = ?",
                            (display_name.strip() or clean_username, role, auth_source, existing["id"]))
            return get_user_by_id(existing["id"])
        user_id = f"u_{clean_username}_{secrets.token_hex(4)}"
        unusable_hash = hash_password(secrets.token_hex(32))          # a password nobody knows and this module never checks
        with conn:
            conn.execute("""
                INSERT INTO users (id, username, password_hash, display_name, role, is_active, created_at, auth_source)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """, (user_id, clean_username, unusable_hash, display_name.strip() or clean_username, role, now_str, auth_source))
        return get_user_by_id(user_id)
    finally:
        conn.close()


def reset_user_password(user_id: str, new_password: str, chosen_by_self: bool = False) -> bool:
    """
    Updates the password hash for the specified user. `chosen_by_self` distinguishes who picked the password:
    False (the default: an admin's reset) sets `must_change_password`, since the account holder didn't choose it
    themselves; True (only change_own_password should pass this) clears it, since they just did.
    """
    if len(new_password) < 4:
        raise ValueError("Password must be at least 4 characters long")
    conn = get_db_connection()
    try:
        pw_hash = hash_password(new_password)
        with conn:
            res = conn.execute(
                "UPDATE users SET password_hash = ?, password_changed_at = ?, must_change_password = ?, passwordless = 0 WHERE id = ?",
                (pw_hash, int(time.time()), 0 if chosen_by_self else 1, user_id))
            changed = res.rowcount > 0
    finally:
        conn.close()
    if changed:                                   # every earlier session ends (the caller issues a fresh one after a self-service change)
        revoke_user_sessions(user_id, "password changed" if chosen_by_self else "password reset")
        if not chosen_by_self:                    # an admin's reset (a possible compromise): the access tokens go too
            from web import access_tokens
            access_tokens.revoke_all(user_id, "password reset by an administrator")
    return changed


MIN_SELF_PASSWORD_LENGTH = 6


def _passwordless_row(user_id: str) -> bool:
    conn = get_db_connection()
    try:
        r = conn.execute("SELECT passwordless FROM users WHERE id = ?", (user_id,)).fetchone()
        return bool(r and r["passwordless"])
    finally:
        conn.close()


def change_own_password(user_id: str, current_password: str, new_password: str) -> None:
    """
    Lets a user change their own password. Only for accounts whose password lives in this database, and only with the
    current password (a stolen session alone is not enough). Sessions issued before the change stop working.
    Raises PermissionError (wrong current password / not a local account) or ValueError (unacceptable new password).
    """
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT password_hash, auth_source, is_active FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    if not row or row["is_active"] != 1:
        raise PermissionError("Account not found or deactivated.")
    if (row["auth_source"] or "local") != "local":
        raise PermissionError("This account signs in through an external identity provider; change the password there.")
    if _passwordless_row(user_id):
        raise PermissionError("This account has no password: it signs in with passkeys. Ask an administrator if you need a password.")
    if not verify_password(current_password, row["password_hash"]):
        raise PermissionError("The current password is incorrect.")
    if len(new_password) < MIN_SELF_PASSWORD_LENGTH:
        raise ValueError(f"The new password must be at least {MIN_SELF_PASSWORD_LENGTH} characters long.")
    if new_password == current_password:
        raise ValueError("The new password must differ from the current one.")
    reset_user_password(user_id, new_password, chosen_by_self=True)


def delete_user(user_id: str) -> bool:
    """
    Soft-deletes a user: deactivated and hidden from the list by default (distinct from a plain deactivation, which
    stays visible, greyed out). Reversible with `restore_user`. Prevents deleting the primary admin.
    """
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT username, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return False
        if row["username"] == "admin":
            raise ValueError("The primary 'admin' account cannot be deactivated or deleted.")

        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with conn:
            conn.execute("UPDATE users SET is_active = 0, deleted_at = ? WHERE id = ?", (now_str, user_id))
    finally:
        conn.close()
    revoke_user_sessions(user_id, "account deleted")
    from web import access_tokens
    access_tokens.revoke_all(user_id, "account deleted")
    return True


def restore_user(user_id: str) -> bool:
    """Undoes `delete_user`: clears deleted_at and reactivates the account."""
    conn = get_db_connection()
    try:
        if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
            return False
        with conn:
            conn.execute("UPDATE users SET is_active = 1, deleted_at = NULL WHERE id = ?", (user_id,))
            return True
    finally:
        conn.close()


def record_user_login(user_id: str):
    """Records the timestamp of a successful user login."""
    conn = get_db_connection()
    try:
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with conn:
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_str, user_id))
    finally:
        conn.close()


# ==============================================================================
# FASTAPI DEPENDENCIES & AUTH MIDDLEWARE HELPERS
# ==============================================================================

async def get_current_user(request: Request) -> Dict[str, Any]:
    """
    FastAPI dependency to extract and authenticate the current user.
    Checks:
      1. Cookie: localspark_session
      2. Authorization: Bearer <token>
      3. X-User header (fallback for backward compatibility/CLI, validates against users table)
    """
    token = request.cookies.get(COOKIE_NAME)

    auth_header = request.headers.get("Authorization")
    if not token and auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()

    if token:
        user = session_user(token)
        if user:
            return user

    # A notebook kernel's own token (web/kernel_api_token.py): only on the MLflow routes, as its owner's live account.
    if auth_header and auth_header.startswith("Bearer "):
        from web import kernel_api_token
        user = kernel_api_token.user_for(auth_header[7:].strip(), request.url.path)
        if user:
            return user

    # Fallback to X-User header if supplied. It carries no credential, so it is disabled once auth is required.
    x_user = request.headers.get("X-User")
    if x_user and not governance_require_auth():
        user = get_user_by_username(x_user)
        if user and user.get("is_active", 1) == 1:
            return user

    # Guest mode (app setting `allow_guest_mode`, admin-settable) hands the admin account to every caller without credentials,
    # so, like the credential-less admin above, it only exists in the explicit single-user mode (GOVERNANCE_REQUIRE_AUTH=false).
    if governance_require_auth():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please log in.",
            headers={"WWW-Authenticate": "Bearer"}
        )
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT value_json FROM app_settings WHERE key = 'allow_guest_mode'").fetchone()
        if row and row[0] == "true":
            # Return guest admin user
            admin_u = get_user_by_username("admin")
            if admin_u:
                return admin_u
    finally:
        conn.close()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Please log in.",
        headers={"WWW-Authenticate": "Bearer"}
    )


def governance_require_auth() -> bool:
    """True (the default) unless GOVERNANCE_REQUIRE_AUTH is explicitly false/0/no/off. When true, a request without credentials is the
    least-privilege `anonymous` user, the credential-less `X-User` header and guest mode are ignored. Off is the old single-user mode
    in which such a request runs as the local admin: anyone who can reach the port is admin, so only for a laptop-only install."""
    return os.getenv("GOVERNANCE_REQUIRE_AUTH", "true").strip().lower() not in ("0", "false", "no", "off")


LOCAL_ADMIN = {"role": "admin", "username": "admin", "id": "u_admin_01"}
ANONYMOUS = {"role": "user", "username": "anonymous", "id": "anonymous"}


def _presented_credentials(request: Request) -> bool:
    """True when the request tried to authenticate (cookie, bearer token or X-User), valid or not."""
    if request.cookies.get(COOKIE_NAME):
        return True
    header = request.headers.get("Authorization") or ""
    if header.startswith("Bearer ") and header[7:].strip():
        return True
    return bool(request.headers.get("X-User")) and not governance_require_auth()


async def resolve_principal(request: Request) -> Dict[str, Any]:
    """
    Single source of truth for "who is calling" in endpoints that tolerate anonymous access.

    - Valid credentials -> that user.
    - Credentials presented but invalid/expired/unknown/inactive -> 401. NEVER admin.
    - No credentials at all -> the least-privilege `anonymous` user (default), or the local admin in the explicit
      single-user mode (GOVERNANCE_REQUIRE_AUTH=false).
    - Unexpected errors propagate (500) instead of silently granting admin.
    """
    try:
        return dict(await get_current_user(request))
    except HTTPException as exc:
        if exc.status_code != status.HTTP_401_UNAUTHORIZED or _presented_credentials(request):
            raise
        return dict(ANONYMOUS if governance_require_auth() else LOCAL_ADMIN)


def require_role(allowed_roles: List[str]):
    """FastAPI dependency factory enforcing that the authenticated user holds one of allowed_roles."""
    async def role_checker(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        user_role = current_user.get("role", "user")
        if user_role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: role '{user_role}' does not have required permissions ({', '.join(allowed_roles)})."
            )
        return current_user
    return role_checker


def _cli() -> None:
    """`python -m web.auth hash-password`: prints a PBKDF2 hash for INIT_ADMIN_PASSWORD_HASH without ever writing
    the plaintext to a file or the database. Deliberately does not import/touch the rest of the app or open
    auth.db, so it works before any bootstrap configuration exists yet (the exact situation it's for)."""
    import getpass
    import sys
    if len(sys.argv) < 2 or sys.argv[1] != "hash-password":
        print("Usage: python -m web.auth hash-password", file=sys.stderr)
        raise SystemExit(2)
    if sys.stdin.isatty():
        pw = getpass.getpass("New admin password: ")
        confirm = None if len(pw) < 8 else getpass.getpass("Confirm: ")
    else:
        # No terminal (`docker exec` without -it, or a pipe): read the password from the first line of stdin, e.g.
        #   printf '%s\n' "$PW" | docker exec -i <container> python -m web.auth hash-password
        pw = sys.stdin.readline().rstrip("\r\n")
        confirm = pw
    if len(pw) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        raise SystemExit(1)
    if confirm != pw:
        print("Passwords did not match.", file=sys.stderr)
        raise SystemExit(1)
    print("\nPaste this line into .env (the single quotes matter: Docker Compose would otherwise treat each $ in the hash as a variable):\n")
    print(f"INIT_ADMIN_PASSWORD_HASH='{hash_password(pw)}'")


if __name__ == "__main__":
    _cli()
else:
    # Auto-initialize database tables on module load (skipped for `python -m web.auth hash-password`, above:
    # that must work before any bootstrap configuration exists, so it never touches auth.db at all). Never in the supplier portal's
    # process (DKW_STUDIO_DATA_READONLY): it only reads the accounts, the studio and the init container own their schema.
    if not studio_data_readonly():
        init_auth_db()
