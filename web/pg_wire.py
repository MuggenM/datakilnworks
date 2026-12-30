"""The studio side of the Postgres gateway (design docs/superpowers/specs/2026-12-15-postgres-gateway-design.md, part 3).

The gateway container (`pg_gateway/`) holds no data, keys or accounts: it speaks the Postgres protocol and calls these routes with its own
token (`TOKEN_HEADER`, file `token_path()`, compared in constant time). Nothing else accepts that token, and a personal access token is
accepted only inside `/api/pgwire/login`.

- `admit`: may this client address connect at all (the IP allowlist, judged on the address the gateway reports).
- `login`: a personal access token (web/access_tokens.py) for the startup user; throttled with the web sign-in's counters; the network
  policy of the account; a catalog the user may read. Every refusal of the credential has the same text; the cause goes to the audit.
- `query`: the token, account and network checks again, then parameters bound as literals, the read-only rule (web/pg_readonly.py),
  `enforce_sql_permissions` (READ), `govern_sql` (without COPY), a timeout and cancel, and the result as framed Arrow batches, capped.
- `cancel` (the session's cancel key), `close`.

A session is in memory here: its own duckrun connection opened read-only, with only the catalogs the user may read (fully or through
table / schema grants) attached read-only and the masks installed. One statement runs at a time per session, always in a worker thread.

Answer frames of `query`: one byte kind + 4-byte big-endian length + payload. `S` = an Arrow IPC stream holding only the schema (the
columns, sent first), `B` = an Arrow IPC stream with one batch, `C` = JSON {tag, rows, status, parameter?} (done), `E` = JSON {sqlstate,
message, fatal} (failed; `fatal` = the session has ended, the gateway closes the connection)."""
import datetime
import decimal
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import struct
import threading
import time
import uuid
from typing import Any, Dict, Iterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from web import pg_readonly

logger = logging.getLogger("localspark.pg_wire")
router = APIRouter()

TOKEN_HEADER = "X-PG-Gateway-Token"
PG_GATEWAY_GID = 29996              # = kernel_isolation.PG_GATEWAY_UID: the gateway container runs as 29996:29996
SERVER_VERSION = "16.0 (Data Kiln Works)"
MEDIA_TYPE = "application/x-dkw-pgwire"
CLIENT = "POSTGRES_WIRE"
_REFUSED = 'password authentication failed for user "{user}"'

# Reported to the client at start (ParameterStatus) and answered by SHOW; lower-case name -> (wire name, default).
REPORTED = {
    "server_version": ("server_version", SERVER_VERSION), "server_encoding": ("server_encoding", "UTF8"),
    "client_encoding": ("client_encoding", "UTF8"), "datestyle": ("DateStyle", "ISO, MDY"), "timezone": ("TimeZone", "UTC"),
    "integer_datetimes": ("integer_datetimes", "on"), "standard_conforming_strings": ("standard_conforming_strings", "on"),
    "application_name": ("application_name", ""), "is_superuser": ("is_superuser", "off"), "intervalstyle": ("IntervalStyle", "postgres"),
}
_SHOW_ONLY = {"extra_float_digits": "1", "search_path": '"$user", public', "statement_timeout": "0",
              "transaction_isolation": "read committed", "transaction_read_only": "on", "default_transaction_read_only": "on",
              "max_identifier_length": "63", "max_index_keys": "32"}


def enabled() -> bool:
    return (os.getenv("PG_WIRE", "off") or "off").strip().lower() in ("on", "true", "1", "yes")


def _num(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v >= 0 else default
    except ValueError:
        return default


# ------------------------------------------------------------------ the gateway's token

_TOKEN_CACHE: Dict[str, Any] = {"sig": None, "value": None}
_TOKEN_LOCK = threading.Lock()


def token_path() -> str:
    explicit = os.getenv("PG_WIRE_TOKEN_FILE", "").strip()
    if explicit:
        return explicit
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "pg_gateway_token")


def gateway_token() -> str:
    """The token the gateway must send; made once (O_EXCL), 0640, group = the gateway's when the studio runs as root."""
    path = token_path()
    with _TOKEN_LOCK:
        try:
            st = os.stat(path)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if _TOKEN_CACHE["sig"] == sig and _TOKEN_CACHE["value"]:
                return _TOKEN_CACHE["value"]
        except FileNotFoundError:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            value = secrets.token_urlsafe(32)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(value)
                if os.geteuid() == 0:
                    os.chown(path, 0, PG_GATEWAY_GID)
                    os.chmod(path, 0o640)
            except FileExistsError:
                pass
            st = os.stat(path)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            value = f.read().strip()
        if len(value) < 32:
            raise RuntimeError("the Postgres gateway token file is damaged")
        _TOKEN_CACHE.update(sig=sig, value=value)
        return value


def gateway_request_ok(headers) -> bool:
    sent = headers.get(TOKEN_HEADER) or ""
    if not sent or not enabled():
        return False
    try:
        return hmac.compare_digest(sent.encode(), gateway_token().encode())
    except Exception:
        return False


def _gate(request: Request) -> None:
    if not enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    if not gateway_request_ok(request.headers):
        raise HTTPException(status_code=401, detail="This route is for the Postgres gateway only.")


# ------------------------------------------------------------------ addresses

def _client_ip(address: Any) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(str(address or "").strip()))
    except ValueError:
        return None


def _address_allowed(address: Optional[str]) -> bool:
    """The IP allowlist on the address the gateway reports, as for a browser: same rules, modes and activity feed."""
    from web import ip_allowlist
    try:
        cfg = ip_allowlist.get_config()
        if cfg["mode"] == "off":
            return True
        client = ip_allowlist.resolve_client(address, {}, cfg)
        ok, _why = ip_allowlist.decide(client, cfg, "/pgwire")
        if ok:
            return True
        verdict = "block" if cfg["mode"] == "enforce" else "would_block"
        ip_allowlist.record(verdict, client, "PG", "/pgwire")
        return verdict != "block"
    except Exception as exc:                          # like the middleware: a bug here must not lock everybody out
        logger.error(f"IP allowlist check for the Postgres gateway failed, allowing: {exc}")
        return True


def _network_allowed(user: Dict[str, Any], address: Optional[str]) -> bool:
    from web import ip_allowlist
    ok, policy, client = ip_allowlist.check_user_network(user, address, {})
    if not ok and policy:
        ip_allowlist.record("block", client, "PG", "/pgwire", source="network_policy",
                            principal=f"{policy.get('principal_type')}:{policy.get('principal_id')}")
    return ok


def _audit(actor: str, action: str, detail: Dict[str, Any]) -> None:
    from web import mfa_policy
    mfa_policy._audit(actor, action, "pgwire", detail)


# ------------------------------------------------------------------ sessions

class Session:
    def __init__(self, user: Dict[str, Any], token_id: str, catalog: str, address: str, app: str):
        self.sid = secrets.token_urlsafe(32)
        self.pub = secrets.token_hex(8)
        self.cancel_pid = secrets.randbelow(2 ** 31 - 2) + 1
        self.cancel_secret = secrets.randbelow(2 ** 31 - 1)
        self.user_id, self.username, self.token_id = user["id"], user["username"], token_id
        self.catalog, self.address, self.app = catalog, address, app[:64]
        self.created = self.last_used = time.time()
        self.last_query: Optional[float] = None
        self.conn = None
        self.raw = None
        self.lock = threading.Lock()
        self.running = None
        self.cancel_reason: Optional[str] = None
        self.ended: Optional[str] = None
        self.in_tx = False
        self.settings: Dict[str, str] = {"application_name": self.app}
        self.catalogue = None

    def reported(self) -> Dict[str, str]:
        """Every parameter SHOW and pg_settings answer, with this session's values."""
        out = {k: v for k, (_wire, v) in REPORTED.items()}
        out.update(_SHOW_ONLY)
        out.update(self.settings)
        return out

    def view(self) -> Dict[str, Any]:
        from web import access_tokens
        return {"id": self.pub, "user": self.username, "catalog": self.catalog, "address": access_tokens._mask(self.address),
                "client": self.settings.get("application_name", ""), "since": int(self.created),
                "last_query": int(self.last_query) if self.last_query else None, "busy": self.lock.locked()}


_SESSIONS: Dict[str, Session] = {}
_SLOCK = threading.Lock()


def _close_conn(s: Session) -> None:
    try:
        if s.conn is not None:
            s.conn.close()
    except Exception:
        pass
    s.conn = s.raw = None
    cat, s.catalogue = s.catalogue, None
    if cat is not None:
        try:
            cat.con.close()
        except Exception:
            pass


def _end(s: Session, reason: str) -> None:
    with _SLOCK:
        _SESSIONS.pop(s.sid, None)
    if s.ended:
        return
    s.ended = reason
    cur = s.running
    if cur is not None:
        s.cancel_reason = "ended"
        try:
            cur.interrupt()
        except Exception:
            pass
    if s.lock.acquire(blocking=False):
        try:
            _close_conn(s)
        finally:
            s.lock.release()


def end_for_token(token_id: str, reason: str = "token revoked") -> int:
    with _SLOCK:
        todo = [s for s in _SESSIONS.values() if s.token_id == token_id]
    for s in todo:
        _end(s, reason)
    return len(todo)


def end_for_user(user_id: str, reason: str = "account changed") -> int:
    with _SLOCK:
        todo = [s for s in _SESSIONS.values() if s.user_id == user_id]
    for s in todo:
        _end(s, reason)
    return len(todo)


def sweep() -> int:
    idle = _num("PG_WIRE_IDLE_MINUTES", 30) * 60
    now = time.time()
    with _SLOCK:
        todo = [s for s in _SESSIONS.values() if idle and not s.lock.locked() and now - s.last_used > idle]
    for s in todo:
        _end(s, "idle")
    return len(todo)


async def sweep_loop() -> None:
    import asyncio
    while True:
        await asyncio.sleep(30)
        try:
            if _SESSIONS:
                await asyncio.to_thread(sweep)
        except Exception as exc:
            logger.warning(f"Postgres gateway session sweep failed: {exc}")


def _readable_catalogs(user: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """{catalog id: {'path': ..} or {'mount': ..}} the user may read fully or through a table / schema grant."""
    from web import permissions, table_access, warehouses
    granted = set(table_access.granted_scope(user))
    out: Dict[str, Dict[str, Any]] = {}
    for cat in warehouses.load_catalogs():
        cid = cat["id"]
        if cid == "warehouse" or cid in granted or permissions.can_user_access_catalog(user, cid, "READ"):
            out[cid] = {"path": cat.get("path")}
    try:
        from web import mounts
        for m in mounts.load_mounts():
            cid = m.get("catalog_name")
            if cid and m.get("enabled", True) and cid not in out and (cid in granted or permissions.can_user_access_catalog(user, cid, "READ")):
                out[cid] = {"mount": m}
    except Exception as exc:
        logger.warning(f"Postgres gateway: could not read the mounts: {exc}")
    if not permissions.can_user_access_catalog(user, "warehouse", "READ") and "warehouse" not in granted:
        out.pop("warehouse", None)
    return out


def _use(cur, catalog: str) -> None:
    """Unqualified and two-part names resolve in the catalog's dbo schema, like the SQL editor. Needed on EVERY cursor: a DuckDB cursor
    starts in the database's default schema, not in the one its parent connection chose."""
    try:
        cur.execute(f'USE "{catalog}".dbo')
    except Exception:
        cur.execute(f'USE "{catalog}"')


def _open(s: Session, user: Dict[str, Any], cats: Dict[str, Dict[str, Any]]) -> None:
    import duckrun
    from web.governance import gateway
    wh = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
    conn = duckrun.connect(wh, read_only=True, name="warehouse")
    try:
        for cid, how in cats.items():
            if cid == "warehouse":
                continue
            try:
                if how.get("mount"):
                    from web import mounts
                    mounts.attach_mount_to_duckdb(conn, dict(how["mount"], read_only=True))
                elif how.get("path"):
                    conn.attach(how["path"], name=cid, read_only=True)
            except Exception as exc:
                logger.warning(f"Postgres gateway: catalog '{cid}' not attached for {user['username']}: {exc}")
        gateway.ensure_masks(conn)
        raw = getattr(conn, "con", conn)
        raw.execute(f"SET threads = {int(_num('PG_WIRE_QUERY_THREADS', 4)) or 4}")
        mem = (os.getenv("PG_WIRE_QUERY_MEMORY", "1GB") or "1GB").strip()
        if not re.fullmatch(r"\d{1,6}(\.\d+)?\s*(KB|MB|GB|TB|KiB|MiB|GiB|TiB)", mem):
            mem = "1GB"
        raw.execute(f"SET memory_limit = '{mem}'")
        s.conn, s.raw = conn, raw
        _use(raw, s.catalog)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise


# ------------------------------------------------------------------ routes: admit, login, cancel, close

def _payload(raw: Any) -> Dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


@router.post("/api/pgwire/admit")
async def admit(request: Request):
    _gate(request)
    body = _payload(await request.json())
    ip = _client_ip(body.get("address"))
    import asyncio
    ok = ip is not None and await asyncio.to_thread(_address_allowed, ip)
    return {"ok": bool(ok)}


@router.post("/api/pgwire/login")
def login(request: Request, body: Dict[str, Any]):
    _gate(request)
    sweep()
    body = _payload(body)
    who = str(body.get("user") or "")[:128]
    token = str(body.get("token") or "")[:512]
    ip = _client_ip(body.get("address"))
    refused = {"ok": False, "sqlstate": "28P01", "message": _REFUSED.format(user=who.replace('"', ""))}

    def refuse(reason: str, token_id: Optional[str] = None, count: bool = True):
        from web import login_throttle
        if count and ip:
            login_throttle.record_failure(who.lower(), ip)
        _audit(who or "?", "PG_LOGIN_REFUSED", {"reason": reason, "address": _mask(ip), "token_id": token_id})
        return refused

    if ip is None or not _address_allowed(ip):
        return refuse("address", count=False)
    from web import access_tokens, login_throttle, permissions
    wait = login_throttle.retry_after(who.lower(), ip)
    if wait:
        _audit(who or "?", "PG_LOGIN_REFUSED", {"reason": "throttled", "address": _mask(ip)})
        return {"ok": False, "sqlstate": "28000", "message": f"too many failed sign-ins; try again in {int(wait)} seconds"}
    try:
        user = access_tokens.authenticate(token, ip)
    except access_tokens.TokenRefused as exc:
        return refuse(f"token {exc.reason}")
    if (user.get("username") or "").lower() != who.lower():
        return refuse("user mismatch", user.get("token_id"))
    if not _network_allowed(user, ip):
        return refuse("network policy", user.get("token_id"), count=False)
    login_throttle.record_success(who.lower(), ip)
    catalog = (str(body.get("catalog") or "").strip().lower() or "warehouse")
    cats = _readable_catalogs(user)
    if catalog not in cats and catalog == who.lower():          # libpq sends the user name as database when none is given
        catalog = "warehouse"
    if not re.fullmatch(r"[a-z0-9_]{1,64}", catalog) or catalog not in cats:
        _audit(user["username"], "PG_LOGIN_REFUSED", {"reason": "catalog", "address": _mask(ip), "token_id": user["token_id"]})
        return {"ok": False, "sqlstate": "3D000", "message": f'database "{catalog[:64]}" does not exist'}
    cap = int(_num("PG_WIRE_SESSIONS_PER_USER", 5)) or 5
    with _SLOCK:
        open_now = sum(1 for s in _SESSIONS.values() if s.user_id == user["id"])
    if open_now >= cap:
        _audit(user["username"], "PG_LOGIN_REFUSED", {"reason": "sessions", "address": _mask(ip), "token_id": user["token_id"]})
        return {"ok": False, "sqlstate": "53300", "message": f"too many open sessions for this user ({cap})"}
    s = Session(user, user["token_id"], catalog, ip, str(body.get("application_name") or ""))
    try:
        _open(s, user, cats)
    except Exception as exc:
        logger.error(f"Postgres gateway: could not open a session for {user['username']}: {exc}")
        return {"ok": False, "sqlstate": "XX000", "message": "could not open a session"}
    with _SLOCK:
        _SESSIONS[s.sid] = s
    _audit(user["username"], "PG_LOGIN", {"address": _mask(ip), "token_id": user["token_id"], "catalog": catalog,
                                          "client": s.app, "session": s.pub})
    params = {wire: (s.app if key == "application_name" else default) for key, (wire, default) in REPORTED.items()}
    return {"ok": True, "session": s.sid, "cancel_pid": s.cancel_pid, "cancel_secret": s.cancel_secret, "user": user["username"],
            "catalog": catalog, "parameters": params}


def _mask(ip: Optional[str]) -> Optional[str]:
    from web import access_tokens
    return access_tokens._mask(ip) if ip else None


@router.post("/api/pgwire/cancel")
def cancel(request: Request, body: Dict[str, Any]):
    _gate(request)
    body = _payload(body)
    try:
        pid, secret = int(body.get("pid")), int(body.get("secret"))
    except (TypeError, ValueError):
        return {"ok": False}
    with _SLOCK:
        s = next((x for x in _SESSIONS.values() if x.cancel_pid == pid), None)
    if s is None or not hmac.compare_digest(str(s.cancel_secret), str(secret)):
        return {"ok": False}
    cur = s.running
    if cur is not None:
        s.cancel_reason = "cancel"
        try:
            cur.interrupt()
        except Exception:
            pass
    return {"ok": True}


@router.post("/api/pgwire/close")
def close(request: Request, body: Dict[str, Any]):
    _gate(request)
    s = _SESSIONS.get(str(_payload(body).get("session") or ""))
    if s:
        _end(s, "closed")
    return {"ok": True}


# ------------------------------------------------------------------ admin

from web.auth import require_role as _require_role   # noqa: E402  (no cycle: web.auth never imports this module)


# What the gateway last said about itself (POST /api/pgwire/hello, at its start and every 10 minutes): its certificate's SHA-256, the names
# in it and its port, for the connection details users see. In memory: a restarted studio knows it again within 10 minutes.
_GATEWAY: Dict[str, Any] = {}
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|[0-9a-fA-F:.]{2,45}")


@router.post("/api/pgwire/hello")
def hello(request: Request, body: Dict[str, Any]):
    _gate(request)
    fp = str(body.get("fingerprint") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", fp):
        raise HTTPException(status_code=400, detail="fingerprint: 64 hex digits")
    names = [n for n in (body.get("tls_names") or [])[:20] if isinstance(n, str) and _HOST_RE.fullmatch(n)]
    port = body.get("port")
    _GATEWAY.update(fingerprint=fp, tls_names=names, port=port if isinstance(port, int) and 0 < port < 65536 else 5433, at=time.time())
    return {"ok": True}


def _gateway_view() -> Dict[str, Any]:
    seen = bool(_GATEWAY) and time.time() - _GATEWAY.get("at", 0) < 1800
    return {"enabled": enabled(), "gateway_seen": seen, "fingerprint": _GATEWAY.get("fingerprint") if seen else None,
            "tls_names": list(_GATEWAY.get("tls_names") or []) if seen else []}


@router.get("/api/pgwire/info")
async def info(request: Request):
    """Connection details for the signed-in user (Access tokens dialog): never a token, never other sessions."""
    from web import access_tokens
    from web.auth import get_current_user
    user = await get_current_user(request)
    out = _gateway_view()
    names = [n for n in out["tls_names"] if n != "localhost"] or out["tls_names"]
    host = (os.getenv("PG_WIRE_PUBLIC_HOST") or "").strip() or (names[0] if names else (request.url.hostname or "localhost"))
    try:
        port = int(os.getenv("PG_WIRE_PUBLIC_PORT") or 0) or int(_GATEWAY.get("port") or 5433)
    except ValueError:
        port = 5433
    out.update(host=host, port=port, database="warehouse", user=user["username"], may_have_tokens=access_tokens.may_have_tokens(user))
    return out


@router.get("/api/pgwire/sessions")
def list_sessions(_: Dict[str, Any] = Depends(_require_role(["admin"]))):
    sweep()
    with _SLOCK:
        views = [s.view() for s in _SESSIONS.values()]
    return {**_gateway_view(), "sessions": sorted(views, key=lambda v: v["since"])}


@router.post("/api/pgwire/sessions/{pub}/end")
def end_session(pub: str, current: Dict[str, Any] = Depends(_require_role(["admin"]))):
    with _SLOCK:
        s = next((x for x in _SESSIONS.values() if x.pub == pub), None)
    if s is None:
        raise HTTPException(status_code=404, detail="No such session.")
    _end(s, "ended by an administrator")
    _audit(current["username"], "PG_SESSION_END", {"session": pub, "user": s.username})
    return {"ok": True}


# ------------------------------------------------------------------ query

def _frame(kind: str, payload: bytes) -> bytes:
    return kind.encode() + struct.pack(">I", len(payload)) + payload


def _jframe(kind: str, obj: Dict[str, Any]) -> bytes:
    return _frame(kind, json.dumps(obj, default=str).encode())


def _error(sqlstate: str, message: str, fatal: bool = False) -> bytes:
    return _jframe("E", {"sqlstate": sqlstate, "message": message[:2000], "fatal": fatal})


def _ipc(schema, batches=()) -> bytes:
    import pyarrow as pa
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, schema) as w:
        for b in batches:
            w.write_batch(b)
    return sink.getvalue().to_pybytes()


_INT = re.compile(r"[+-]?\d{1,20}")
_FLOAT = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?|[+-]?(Infinity|NaN)")
_NUMERIC = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


class _ParamError(ValueError):
    def __init__(self, sqlstate: str, message: str):
        super().__init__(message)
        self.sqlstate = sqlstate


def _value(p: Any) -> Any:
    """One parameter as the gateway sends it ({t: type, v: text}) -> a Python value of that type (refused when it is not one)."""
    if not isinstance(p, dict):
        raise _ParamError("08P01", "malformed parameter")
    t, v = p.get("t"), p.get("v")
    if t == "null" or v is None:
        return None
    if not isinstance(v, str) or len(v) > 1_000_000:
        raise _ParamError("08P01", "malformed parameter")
    try:
        if t == "text":
            return v
        if t == "int":
            if not _INT.fullmatch(v):
                raise ValueError
            return int(v)
        if t == "float":
            if not _FLOAT.fullmatch(v):
                raise ValueError
            return float(v)
        if t == "numeric":
            if not _NUMERIC.fullmatch(v):
                raise ValueError
            return decimal.Decimal(v)
        if t == "bool":
            low = v.strip().lower()
            if low in ("t", "true", "1", "on", "yes", "y"):
                return True
            if low in ("f", "false", "0", "off", "no", "n"):
                return False
            raise ValueError
        if t == "date":
            return datetime.date.fromisoformat(v)
        if t == "time":
            return datetime.time.fromisoformat(v)
        if t in ("timestamp", "timestamptz"):
            d = datetime.datetime.fromisoformat(v.replace(" ", "T", 1))
            if t == "timestamptz" and d.tzinfo is None:
                d = d.replace(tzinfo=datetime.timezone.utc)
            return d
        if t == "uuid":
            return uuid.UUID(v)
        if t == "bytea":
            return bytes.fromhex(v)
    except (ValueError, decimal.InvalidOperation):
        raise _ParamError("22P02", f"invalid input for a parameter of type {t}")
    raise _ParamError("42P18", f"parameters of type {str(t)[:32]} are not supported")


def _engine_state(text: str) -> str:
    low = text.lower()
    if "catalog error" in low:
        return "42P01"
    if "binder error" in low:
        return "42703"
    if "parser error" in low:
        return "42601"
    if "conversion error" in low or "invalid input" in low:
        return "22P02"
    if "out of memory" in low:
        return "53200"
    return "XX000"


def _engine_text(exc: Exception) -> str:
    from web import scan_pins
    text = scan_pins.public_text(str(exc))
    return re.sub(r"(?is)\s*did you mean.*$", "", text).strip()      # a suggestion could name a table the user may not read


def _timeout_seconds(s: Session) -> float:
    limit = _num("PG_WIRE_QUERY_TIMEOUT", 300) or 300
    raw = (s.settings.get("statement_timeout") or "0").strip().lower()
    m = re.fullmatch(r"(\d+)(ms|s|min)?", raw)
    if m and int(m.group(1)) > 0:
        n = int(m.group(1)) / {"ms": 1000, None: 1000, "s": 1, "min": 1 / 60}[m.group(2)]
        limit = min(limit, n)
    return limit


def _status(s: Session) -> str:
    return "T" if s.in_tx else "I"


def _session_answer(s: Session, act: Dict[str, str]) -> Iterator[bytes]:
    a = act["action"]
    if a == "show":
        import pyarrow as pa
        name = act["name"]
        value = s.settings.get(name) if name in s.settings else (REPORTED[name][1] if name in REPORTED else _SHOW_ONLY.get(name, ""))
        table = pa.table({name: pa.array([value], pa.string())})
        yield _frame("S", _ipc(table.schema))
        yield _frame("B", _ipc(table.schema, table.to_batches()))
        yield _jframe("C", {"tag": "SHOW", "rows": 1, "status": _status(s)})
        return
    done: Dict[str, Any] = {"rows": 0}
    if a == "begin":
        s.in_tx, done["tag"] = True, "BEGIN"
    elif a in ("commit", "rollback"):
        s.in_tx, done["tag"] = False, a.upper()
    elif a == "discard":
        s.settings = {"application_name": s.settings.get("application_name", "")}
        s.in_tx, done["tag"] = False, "DISCARD ALL"
    elif a == "deallocate":
        done["tag"] = "DEALLOCATE"
    elif a == "set":
        s.settings[act["name"]] = act["value"]
        done["tag"] = "SET"
        if act["name"] in REPORTED:
            done["parameter"] = {REPORTED[act["name"]][0]: act["value"]}
    else:
        done["tag"] = "SET"
    done["status"] = _status(s)
    yield _jframe("C", done)


def _log(s: Session, sql: str, started: float, rows: int, status: str, error: Optional[str], masked: int = 0) -> None:
    from web import audit
    try:
        audit.log_query(sql, (time.time() - started) * 1000, rows_produced=rows, status=status, error_message=error, client=CLIENT,
                        user=s.username, catalog=s.catalog, executed_by="pg-gateway", masked_columns=masked)
    except Exception as exc:
        logger.warning(f"Postgres gateway: could not record the query: {exc}")


def _answer(s: Session, user: Dict[str, Any], sql_text: str, params: List[Any], describe: bool) -> Iterator[bytes]:
    """The stream the query route sends: `_run`'s frames, with the LAST one held back until `_run` has finished. `_run` releases the
    session lock in its `finally`, which only runs when the generator is pulled once more after its last frame: the gateway could hand
    the client its complete answer before that, the client sent its next statement at once and found the lock still taken (55000
    "another statement is still running", psql 15 in gate 75). One frame is buffered; frames are capped like everything else."""
    held, have = b"", False
    for chunk in _run(s, user, sql_text, params, describe):
        if have:
            yield held
        held, have = chunk, True
    if have:
        yield held


def _run(s: Session, user: Dict[str, Any], sql_text: str, params: List[Any], describe: bool) -> Iterator[bytes]:
    if not s.lock.acquire(blocking=False):
        yield _error("55000", "another statement is still running in this session")
        return
    started = time.time()
    s.cancel_reason = None
    try:
        if s.ended or s.raw is None:
            yield _error("57P01", "terminating connection: the session has ended", fatal=True)
            return
        s.last_used = s.last_query = started
        try:
            sql = pg_readonly.bind(sql_text, [_value(p) for p in params])
            st = pg_readonly.classify(sql)
        except (pg_readonly.ReadOnlyError, _ParamError) as exc:
            if not isinstance(exc, _ParamError):
                _log(s, sql_text, started, 0, "FAILED", str(exc))
            yield _error(exc.sqlstate, str(exc))
            return
        if st.kind == "session":
            act = st.session or {}
            if describe and act.get("action") != "show":         # Describe only describes: a session statement has no columns
                yield _jframe("C", {"tag": "", "rows": 0, "status": _status(s)})
                return
            yield from _session_answer(s, act)
            return
        if st.kind == "explain":
            yield _error("0A000", "EXPLAIN is not available through this connection")
            return
        from web import pg_catalog
        where = "catalogue" if st.kind in ("show", "describe") else pg_catalog.classify(sql)
        if where == "mixed":
            yield _error("0A000", "a query cannot combine the catalogue (pg_catalog, information_schema) with lakehouse tables")
            return
        if where == "catalogue":
            yield from _catalogue(s, user, sql, st.kind, describe)
            return
        from web import permissions
        from web.governance import gateway
        try:
            permissions.enforce_sql_permissions(sql, user, action="READ", default_catalog=s.catalog)
        except HTTPException as exc:
            _log(s, sql, started, 0, "FAILED", str(exc.detail))
            yield _error("42501", str(exc.detail))
            return
        cur = s.raw.cursor()
        try:
            _use(cur, s.catalog)
            result = gateway.govern_sql(sql, user, catalog=s.catalog, client=CLIENT, con=cur)
            if result.blocked:
                _log(s, sql, started, 0, "FAILED", result.blocked)
                yield _error("42501", result.blocked)
                return
            run_sql = result.sql
            if describe:
                run_sql = f"SELECT * FROM ({run_sql.strip().rstrip(';')}) AS _dkw_describe LIMIT 0"
            yield from _execute(s, cur, sql, run_sql, started, len(result.masked))
        finally:
            try:
                cur.close()
            except Exception:
                pass
    except Exception as exc:                                       # never a traceback to the client
        logger.error(f"Postgres gateway query failed: {exc}", exc_info=True)
        yield _error("XX000", "internal error")
    finally:
        s.running = None
        s.last_used = time.time()
        if s.ended:
            _close_conn(s)
        s.lock.release()


def _catalogue(s: Session, user: Dict[str, Any], sql: str, kind: str, describe: bool) -> Iterator[bytes]:
    """A listing, answered only from the session's catalogue connection (web/pg_catalog.py): empty copies of exactly the tables the
    user may read. Not written to the query history (listings would fill it)."""
    from web import pg_catalog
    try:
        cat = pg_catalog.for_session(s, user, list(_readable_catalogs(user)))
        con = pg_catalog.run(cat, sql, user["username"], describe=describe, native=kind in ("show", "describe"))
        reader = con.to_arrow_reader(10_000)
    except Exception as exc:
        text = re.sub(r"(?is)\s*did you mean.*$", "", str(exc)).strip()
        yield _error(_engine_state(text), f"this catalogue query is not supported: {text[:500]}")
        return
    yield _frame("S", _ipc(reader.schema))
    rows = 0
    for batch in reader:
        rows += batch.num_rows
        if batch.num_rows:
            yield _frame("B", _ipc(reader.schema, [batch]))
    yield _jframe("C", {"tag": "SHOW" if kind == "show" else f"SELECT {rows}", "rows": rows, "status": _status(s)})


def _execute(s: Session, cur, sql: str, run_sql: str, started: float, masked: int) -> Iterator[bytes]:
    max_rows = int(_num("PG_WIRE_MAX_ROWS", 1_000_000)) or 1_000_000
    max_bytes = int(_num("PG_WIRE_MAX_RESULT_MB", 1024) * 1024 * 1024) or 1024 ** 3
    timer = threading.Timer(_timeout_seconds(s), lambda: (setattr(s, "cancel_reason", s.cancel_reason or "timeout"), cur.interrupt()))
    timer.daemon = True
    s.running = cur
    rows = size = 0
    timer.start()
    try:
        try:
            cur.execute(run_sql)
            reader = cur.to_arrow_reader(10_000)
            yield _frame("S", _ipc(reader.schema))
            for batch in reader:
                rows += batch.num_rows
                size += batch.nbytes
                if rows > max_rows:
                    raise _ParamError("54000", f"the result has more than {max_rows} rows (PG_WIRE_MAX_ROWS); add a LIMIT or a filter")
                if size > max_bytes:
                    raise _ParamError("54000", f"the result is larger than {max_bytes // (1024 * 1024)} MB (PG_WIRE_MAX_RESULT_MB)")
                if batch.num_rows:
                    yield _frame("B", _ipc(reader.schema, [batch]))
        except _ParamError as exc:
            _log(s, sql, started, rows, "FAILED", str(exc), masked)
            yield _error(exc.sqlstate, str(exc))
            return
        except Exception as exc:
            reason = s.cancel_reason
            if reason or "interrupt" in str(exc).lower():
                fatal = reason == "ended"
                text = {"timeout": "canceling statement due to statement timeout",
                        "ended": "terminating connection: the session has ended"}.get(reason or "", "canceling statement due to user request")
                _log(s, sql, started, rows, "FAILED", text, masked)
                yield _error("57P01" if fatal else "57014", text, fatal=fatal)
                return
            text = _engine_text(exc)
            _log(s, sql, started, rows, "FAILED", text, masked)
            yield _error(_engine_state(text), text)
            return
        _log(s, sql, started, rows, "SUCCESS", None, masked)
        yield _jframe("C", {"tag": f"SELECT {rows}", "rows": rows, "status": _status(s)})
    finally:
        timer.cancel()
        s.running = None


@router.post("/api/pgwire/query")
def query(request: Request, body: Dict[str, Any]):
    _gate(request)
    sweep()
    body = _payload(body)
    sql = body.get("sql")
    params = body.get("params") or []
    s = _SESSIONS.get(str(body.get("session") or ""))
    if s is None:
        return StreamingResponse(iter([_error("57P01", "terminating connection: the session has ended", fatal=True)]), media_type=MEDIA_TYPE)
    if not isinstance(sql, str) or len(sql) > pg_readonly.MAX_SQL or not isinstance(params, list) or len(params) > 10_000:
        return StreamingResponse(iter([_error("54000", "query or parameter list too large")]), media_type=MEDIA_TYPE)
    from web import access_tokens
    try:
        user = access_tokens.check_live(s.token_id, s.address)
    except access_tokens.TokenRefused as exc:
        _end(s, f"token {exc.reason}")
        _audit(s.username, "PG_SESSION_END", {"session": s.pub, "reason": f"token {exc.reason}"})
        return StreamingResponse(iter([_error("28000", "the access token of this session is no longer valid", fatal=True)]), media_type=MEDIA_TYPE)
    if not _address_allowed(s.address) or not _network_allowed(user, s.address):
        _end(s, "address")
        _audit(s.username, "PG_SESSION_END", {"session": s.pub, "reason": "address"})
        return StreamingResponse(iter([_error("28000", "connections from this address are not allowed", fatal=True)]), media_type=MEDIA_TYPE)
    describe = bool(body.get("describe"))
    if describe and not params:
        # Describe of a prepared statement (Parse + Describe 'S'): no values yet. Its parameters are bound as NULL for the empty
        # run, and the answer starts with their count, which the gateway sends as ParameterDescription.
        try:
            n = max(pg_readonly.placeholders(sql), default=0)
        except Exception:
            n = 0
        if n > 10_000:
            return StreamingResponse(iter([_error("54000", "query or parameter list too large")]), media_type=MEDIA_TYPE)
        params = [{"t": "null", "v": None}] * n
        head = _jframe("P", {"params": n})

        def answer():
            yield head
            yield from _answer(s, user, sql, params, True)
        return StreamingResponse(answer(), media_type=MEDIA_TYPE)
    return StreamingResponse(_answer(s, user, sql, params, describe), media_type=MEDIA_TYPE)
