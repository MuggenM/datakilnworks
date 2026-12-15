"""Data Kiln Works Postgres gateway: speaks the Postgres protocol (3.0) to psql, Python drivers, JDBC and DBeaver, and runs every statement
through the studio's /api/pgwire/* routes (web/pg_wire.py), which hold the session, the rules and the data.

This process holds nothing: no warehouse, no keys, no accounts. It knows the gateway token (to call the studio) and, per connection, the
studio's session id and cancel key. Design: docs/superpowers/specs/2026-12-15-postgres-gateway-design.md.

Every connection: counted (PG_WIRE_MAX_CONNECTIONS in total, 10 per address), admitted by the studio (address rules) before anything is
read, TLS before any credential (SSLRequest or direct TLS with ALPN postgresql; anything else gets "requires encryption"), a startup
message and a cleartext password (the access token) inside TLS, checked by the studio. Then simple and extended query, each statement
forwarded to the studio, results streamed back. Limits: 1 MB per message, 256 KB of SQL, 100 statements and 100 portals, an idle client
and a client that does not read are disconnected."""
import asyncio
import collections
import datetime
import hashlib
import ipaddress
import json
import logging
import os
import signal
import ssl
import struct
import sys
import time
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # started with python -I: only this folder, never the working dir

import httpx           # noqa: E402
import pyarrow as pa   # noqa: E402

import wire            # noqa: E402
from wire import ProtocolError, cstr, error, msg  # noqa: E402

LOG = logging.getLogger("localspark.pg_gateway")

SSL_REQUEST, GSS_REQUEST, CANCEL_REQUEST, PROTOCOL_3 = 80877103, 80877104, 80877102, 196608
TOKEN_HEADER = "X-PG-Gateway-Token"
PER_ADDRESS = 10
FIRST_TIMEOUT = 10.0
STARTUP_MAX = 10 * 1024
PASSWORD_TIMEOUT = 30.0
PASSWORD_MAX = 1024
MSG_MAX = 1024 * 1024
SQL_MAX = 256 * 1024
MAX_STATEMENTS = 100
MAX_PORTALS = 100
HELD_MAX = 16 * 1024 * 1024        # what one session's prepared statements and portals may hold (query texts, Bind messages)


def _num(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v > 0 else default
    except ValueError:
        return default


def enabled() -> bool:
    return (os.getenv("PG_WIRE", "off") or "off").strip().lower() in ("on", "true", "1", "yes")


def mask(ip: str) -> str:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "?"
    if a.version == 4:
        return ".".join(ip.split(".")[:3]) + ".x"
    return ":".join(a.exploded.split(":")[:3]) + "::x"


def peer_ip(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername") or ("?",)
    ip = str(peer[0])
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6 and a.ipv4_mapped:
            return str(a.ipv4_mapped)
    except ValueError:
        pass
    return ip


# ------------------------------------------------------------------ TLS

def tls_files() -> tuple:
    cert, key = os.getenv("PG_WIRE_TLS_CERT", ""), os.getenv("PG_WIRE_TLS_KEY", "")
    if cert and key:
        return cert, key
    folder = os.getenv("PG_WIRE_TLS_DIR", "/var/lib/dkw-pg-tls")
    cert, key = os.path.join(folder, "server.crt"), os.path.join(folder, "server.key")
    if not (os.path.exists(cert) and os.path.exists(key)):
        make_self_signed(folder, cert, key)
    return cert, key


def make_self_signed(folder: str, cert_path: str, key_path: str) -> None:
    """A self-signed certificate on first start; clients pin it with sslmode=verify-ca (the studio shows its fingerprint)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP384R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Data Kiln Works Postgres gateway")])
    names = [n.strip() for n in os.getenv("PG_WIRE_TLS_NAMES", "localhost").split(",") if n.strip()]
    sans: List[x509.GeneralName] = []
    for n in names:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            sans.append(x509.DNSName(n))
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA384()))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for path, data, mode in ((key_path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                          serialization.NoEncryption()), 0o600),
                             (cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644)):
        tmp = f"{path}.tmp-{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    LOG.info("made a self-signed TLS certificate for the Postgres gateway")


def tls_context() -> ssl.SSLContext:
    cert, key = tls_files()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # TLS 1.3 only by default (every client this serves has it); PG_WIRE_TLS_MIN_VERSION=1.2 for an older client.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2 if os.getenv("PG_WIRE_TLS_MIN_VERSION", "1.3").strip() == "1.2" else ssl.TLSVersion.TLSv1_3
    ctx.options |= ssl.OP_NO_COMPRESSION | getattr(ssl, "OP_NO_RENEGOTIATION", 0)
    ctx.load_cert_chain(cert, key)
    ctx.set_alpn_protocols(["postgresql"])
    with open(cert, "rb") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read().decode())
    CERT_INFO["fingerprint"] = hashlib.sha256(der).hexdigest()
    CERT_INFO["names"] = cert_names(der)
    LOG.info(f"Postgres gateway certificate SHA-256 {CERT_INFO['fingerprint']}")
    return ctx


CERT_INFO: Dict[str, Any] = {}


def cert_names(der: bytes) -> List[str]:
    """The DNS names and addresses of the certificate (what clients may put in host= with sslmode=verify-full)."""
    from cryptography import x509
    try:
        san = x509.load_der_x509_certificate(der).extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except Exception:
        return []
    return [str(n) for n in san.get_values_for_type(x509.DNSName)] + [str(a) for a in san.get_values_for_type(x509.IPAddress)]


async def announce(studio: "Studio", port: int, stop: asyncio.Event) -> None:
    """Tells the studio this gateway's certificate fingerprint, names and port (shown to users as connection details): at start, then every
    10 minutes; every 30 s until the studio first answers."""
    while not stop.is_set():
        ok = (await studio.call("/api/pgwire/hello", {"fingerprint": CERT_INFO.get("fingerprint"), "tls_names": CERT_INFO.get("names", []),
                                                       "port": port})).get("ok")
        try:
            await asyncio.wait_for(stop.wait(), 600 if ok else 30)
        except asyncio.TimeoutError:
            pass


class Closed(Exception):
    pass


class Conn:
    """A client connection, plain until start_tls; TLS runs through memory BIOs so that bytes already read (a direct TLS hello) can be
    handed to it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, send_timeout: float):
        self.r, self.w, self.send_timeout = reader, writer, send_timeout
        self.tls: Optional[ssl.SSLObject] = None
        self.inc = self.out = None
        self.buf = bytearray()
        writer.transport.set_write_buffer_limits(high=256 * 1024)

    async def start_tls(self, ctx: ssl.SSLContext, initial: bytes = b"") -> None:
        self.inc, self.out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ctx.wrap_bio(self.inc, self.out, server_side=True)
        if initial:
            self.inc.write(initial)
        while True:
            try:
                self.tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                await self._send_out()
                data = await self.r.read(65536)
                if not data:
                    raise Closed()
                self.inc.write(data)
        await self._send_out()

    async def _send_out(self) -> None:
        data = self.out.read() if self.out else b""
        if data:
            self.w.write(data)
            await self.drain()

    async def readexactly(self, n: int) -> bytes:
        if self.tls is None:
            try:
                return await self.r.readexactly(n)
            except (asyncio.IncompleteReadError, ConnectionError):
                raise Closed()
        while len(self.buf) < n:
            try:
                chunk = self.tls.read(65536)
                if not chunk:
                    raise Closed()
                self.buf += chunk
            except ssl.SSLWantReadError:
                await self._send_out()
                data = await self.r.read(65536)
                if not data:
                    raise Closed()
                self.inc.write(data)
            except ssl.SSLError:
                raise Closed()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def write(self, data: bytes) -> None:
        if self.tls is not None:
            self.tls.write(data)
            data = self.out.read()
        if data:
            self.w.write(data)

    async def drain(self) -> None:
        try:
            await asyncio.wait_for(self.w.drain(), self.send_timeout)
        except asyncio.TimeoutError:
            raise Closed("the client does not read")
        except ConnectionError:
            raise Closed()

    def close(self) -> None:
        try:
            self.w.close()
        except Exception:
            pass


# ------------------------------------------------------------------ the studio

class Studio:
    def __init__(self) -> None:
        self.url = os.getenv("PG_WIRE_STUDIO_URL", "http://datakilnworks-studio:8000").rstrip("/")
        self.token_file = os.getenv("PG_WIRE_TOKEN_FILE", "/run/dkw-pg-token/token")
        self._token, self._sig = "", None
        self.http = httpx.AsyncClient(base_url=self.url, timeout=httpx.Timeout(30.0), trust_env=False, follow_redirects=False,
                                      limits=httpx.Limits(max_connections=400, max_keepalive_connections=50))

    def headers(self) -> Dict[str, str]:
        try:
            st = os.stat(self.token_file)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
            if sig != self._sig:
                with open(self.token_file) as f:
                    self._token, self._sig = f.read().strip(), sig
        except OSError:
            self._token = ""
        return {TOKEN_HEADER: self._token}

    async def call(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = await self.http.post(path, json=body, headers=self.headers())
        except httpx.HTTPError as exc:
            LOG.warning(f"the studio is not reachable: {type(exc).__name__}")
            return {"ok": False, "unreachable": True}
        if r.status_code != 200:
            return {"ok": False, "status": r.status_code}
        try:
            return r.json()
        except ValueError:
            return {"ok": False}


class Result:
    """One statement's answer from the studio: frames P (parameter count), S (Arrow schema), B (Arrow batch), C (done), E (error)."""

    def __init__(self, studio: Studio, body: Dict[str, Any]):
        self.studio, self.body = studio, body
        self.resp = None
        self.it = None
        self.schema: Optional[pa.Schema] = None
        self.cols: Optional[List[wire.Column]] = None
        self.nparams: Optional[int] = None
        self.done: Optional[Dict[str, Any]] = None
        self.error: Optional[Dict[str, Any]] = None
        self.batches: collections.deque = collections.deque()
        self.offset = 0
        self.buffered = 0
        self.finished = False
        self.discard = False

    async def open(self) -> None:
        try:
            req = self.studio.http.build_request("POST", "/api/pgwire/query", json=self.body, headers=self.studio.headers(),
                                                 timeout=httpx.Timeout(30.0, read=None))
            self.resp = await self.studio.http.send(req, stream=True)
        except httpx.HTTPError:
            self._fail("08006", "the studio is not reachable", True)
            return
        if self.resp.status_code != 200:
            await self.resp.aclose()
            self._fail("08006", "the studio refused the request", True)
            return
        self.it = self._frames()

    def _fail(self, sqlstate: str, message: str, fatal: bool) -> None:
        self.error = {"sqlstate": sqlstate, "message": message, "fatal": fatal}
        self.finished = True

    async def _frames(self):
        buf = bytearray()
        async for chunk in self.resp.aiter_raw():
            buf += chunk
            while len(buf) >= 5:
                n = struct.unpack_from(">I", buf, 1)[0]
                if len(buf) < 5 + n:
                    break
                kind, payload = chr(buf[0]), bytes(buf[5:5 + n])
                del buf[:5 + n]
                yield kind, payload

    async def pump(self) -> None:
        """Reads one frame."""
        if self.finished:
            return
        try:
            frame = await self.it.__anext__()
        except StopAsyncIteration:
            frame = None
        except httpx.HTTPError:
            frame = None
        if frame is None:
            if not self.finished:
                self._fail("08006", "the studio ended the answer early", True)
            await self.aclose()
            return
        kind, payload = frame
        if kind == "P":
            self.nparams = int(json.loads(payload).get("params") or 0)
        elif kind == "S":
            self.schema = pa.ipc.open_stream(payload).schema
            self.cols = [wire.column_type(f) for f in self.schema]
        elif kind == "B":
            if not self.discard:
                for b in pa.ipc.open_stream(payload):
                    if b.num_rows:
                        self.batches.append(b)
                        self.buffered += b.nbytes
        elif kind == "C":
            self.done = json.loads(payload)
            self.finished = True
            await self.aclose()
        elif kind == "E":
            self.error = json.loads(payload)
            self.finished = True
            await self.aclose()

    async def head(self) -> None:
        while self.schema is None and not self.finished:
            await self.pump()

    async def chunk(self, want: int):
        """(batch, start, stop) of at most `want` rows (0 = the rest of one batch), or None when no row is left."""
        while not self.batches and not self.finished:
            await self.pump()
        if not self.batches:
            return None
        b = self.batches[0]
        start = self.offset
        stop = b.num_rows if not want else min(b.num_rows, start + want)
        if stop >= b.num_rows:
            self.batches.popleft()
            self.offset = 0
            self.buffered -= b.nbytes
        else:
            self.offset = stop
        return b, start, stop

    async def more(self) -> bool:
        while not self.batches and not self.finished:
            await self.pump()
        return bool(self.batches)

    async def finish(self, cap: int, cancel) -> None:
        """Reads the rest into memory (a suspended portal, before the next statement); above `cap` bytes the query is cancelled and the
        portal answers an error instead."""
        while not self.finished:
            await self.pump()
            if not self.discard and self.buffered > cap:
                self.discard = True
                self.batches.clear()
                self.buffered = 0
                await cancel()
        if self.discard:
            self.error = {"sqlstate": "54000", "message": "the rest of this portal was too large to keep while another statement ran; "
                                                          "fetch a portal to its end before the next statement", "fatal": False}
            self.done = None

    async def aclose(self) -> None:
        if self.resp is not None:
            try:
                await self.resp.aclose()
            except Exception:
                pass


# ------------------------------------------------------------------ one connection

class Statement:
    def __init__(self, sql: str, oids: List[int]):
        self.sql, self.oids = sql, oids
        self.described = None          # (nparams, cols or None)
        self.size = 0                  # bytes of its Parse message (HELD_MAX)


class Portal:
    def __init__(self, stmt: Statement, params: List[Dict[str, Any]], formats: List[int]):
        self.stmt, self.params, self.format_codes = stmt, params, formats
        self.size = 0                  # bytes of its Bind message (HELD_MAX)
        self.result: Optional[Result] = None
        self.formats: Optional[List[int]] = None
        self.suspended = False
        self.complete = False


class Server:
    def __init__(self) -> None:
        self.studio = Studio()
        self.ctx = tls_context()
        self.max_connections = int(_num("PG_WIRE_MAX_CONNECTIONS", 50))
        self.idle = _num("PG_WIRE_IDLE_MINUTES", 30) * 60
        self.send_timeout = _num("PG_WIRE_SEND_TIMEOUT", 60)
        # One budget for every parked portal of the whole gateway (not per portal: a client could otherwise park 100 portals of the cap
        # each, and 50 connections more, past the container's memory limit).
        self.portal_buffer = int(_num("PG_WIRE_PORTAL_BUFFER_MB", 256) * 1024 * 1024)
        self.sessions: set = set()
        self.total = 0
        self.by_address: Dict[str, int] = collections.Counter()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = peer_ip(writer)
        if not enabled() or self.total >= self.max_connections or self.by_address[ip] >= PER_ADDRESS:
            writer.close()
            if enabled():
                LOG.info(f"connection from {mask(ip)} refused: too many connections")
            return
        self.total += 1
        self.by_address[ip] += 1
        conn = Conn(reader, writer, self.send_timeout)
        session = Session(self, conn, ip)
        self.sessions.add(session)
        try:
            await session.run()
        except (Closed, ConnectionError, asyncio.TimeoutError, ssl.SSLError):
            pass                                                     # the client went away, was too slow, or spoke no TLS
        except Exception as exc:                                     # never a traceback to the client
            LOG.error(f"Postgres gateway connection failed: {type(exc).__name__}: {exc}")
        finally:
            self.sessions.discard(session)
            await session.end()
            conn.close()
            self.total -= 1
            self.by_address[ip] -= 1
            if self.by_address[ip] <= 0:
                del self.by_address[ip]


class Session:
    def __init__(self, server: Server, conn: Conn, ip: str):
        self.server, self.conn, self.ip, self.studio = server, conn, ip, server.studio
        self.sid: Optional[str] = None
        self.cancel_key = (0, 0)
        self.status = "I"
        self.statements: Dict[str, Statement] = {}
        self.portals: Dict[str, Portal] = {}
        self.skip_to_sync = False

    # ---------------------------------------------------------- start-up

    async def _packet(self, limit: int) -> bytes:
        n = struct.unpack(">i", await self.conn.readexactly(4))[0]
        if n < 8 or n > limit:
            raise Closed()
        return await self.conn.readexactly(n - 4)

    async def run(self) -> None:
        admitted = await self.studio.call("/api/pgwire/admit", {"address": self.ip})
        if not admitted.get("ok"):
            LOG.info(f"connection from {mask(self.ip)} refused by the studio's address rules")
            return
        first = await asyncio.wait_for(self.conn.readexactly(1), FIRST_TIMEOUT)
        if first == b"\x16":                                         # a TLS hello: direct TLS (libpq 17 sslnegotiation=direct)
            await asyncio.wait_for(self.conn.start_tls(self.server.ctx, first), FIRST_TIMEOUT)
            if self.conn.tls.selected_alpn_protocol() != "postgresql":
                return
        else:
            rest = await asyncio.wait_for(self.conn.readexactly(3), FIRST_TIMEOUT)
            n = struct.unpack(">i", first + rest)[0]
            if n < 8 or n > STARTUP_MAX:
                return
            body = await asyncio.wait_for(self.conn.readexactly(n - 4), FIRST_TIMEOUT)
            code = struct.unpack(">i", body[:4])[0]
            if code == GSS_REQUEST:
                self.conn.write(b"N")
                await self.conn.drain()
                body = await asyncio.wait_for(self._packet(STARTUP_MAX), FIRST_TIMEOUT)
                code = struct.unpack(">i", body[:4])[0]
            if code == CANCEL_REQUEST and len(body) == 12:
                await self._cancel_request(body)
                return
            if code != SSL_REQUEST:
                self.conn.write(error("28000", "this server requires encryption (sslmode=require)", fatal=True))
                await self.conn.drain()
                return
            self.conn.write(b"S")
            await self.conn.drain()
            await asyncio.wait_for(self.conn.start_tls(self.server.ctx), FIRST_TIMEOUT)
        body = await asyncio.wait_for(self._packet(STARTUP_MAX), FIRST_TIMEOUT)
        code = struct.unpack(">i", body[:4])[0]
        if code == CANCEL_REQUEST and len(body) == 12:
            await self._cancel_request(body)
            return
        if code >> 16 != 3:
            self.conn.write(error("0A000", "unsupported frontend protocol; this server speaks protocol 3.0", fatal=True))
            await self.conn.drain()
            return
        params: Dict[str, str] = {}
        parts = body[4:].split(b"\0")
        for i in range(0, len(parts) - 1, 2):
            if not parts[i]:
                break
            params[parts[i].decode("utf-8", "replace")] = parts[i + 1].decode("utf-8", "replace")
        if code & 0xFFFF:                                           # protocol 3.x, x > 0: answer that we speak 3.0
            extra = [k for k in params if k.startswith("_pq_.")]
            self.conn.write(msg(b"v", struct.pack(">ii", PROTOCOL_3, len(extra)) + b"".join(cstr(k) for k in extra)))
        if params.get("replication", "false").lower() not in ("false", "off", "0", "no"):
            self.conn.write(error("0A000", "replication connections are not supported", fatal=True))
            await self.conn.drain()
            return
        user = params.get("user", "")
        if not user:
            self.conn.write(error("28000", "no user name was given", fatal=True))
            await self.conn.drain()
            return
        self.conn.write(msg(b"R", struct.pack(">i", 3)))            # AuthenticationCleartextPassword, inside TLS
        await self.conn.drain()
        kind = await asyncio.wait_for(self.conn.readexactly(1), PASSWORD_TIMEOUT)
        if kind != b"p":
            return
        token = (await asyncio.wait_for(self._packet(PASSWORD_MAX), PASSWORD_TIMEOUT)).rstrip(b"\0").decode("utf-8", "replace")
        answer = await self.studio.call("/api/pgwire/login", {"user": user, "token": token, "catalog": params.get("database", ""),
                                                              "application_name": params.get("application_name", ""), "address": self.ip})
        token = ""
        if not answer.get("ok"):
            if answer.get("unreachable") or answer.get("status"):
                self.conn.write(error("08006", "the server is not available", fatal=True))
            else:
                self.conn.write(error(str(answer.get("sqlstate") or "28P01"), str(answer.get("message") or "authentication failed"), fatal=True))
            await self.conn.drain()
            LOG.info(f"sign-in refused from {mask(self.ip)}")
            return
        self.sid = answer["session"]
        self.cancel_key = (int(answer["cancel_pid"]), int(answer["cancel_secret"]))
        out = [msg(b"R", struct.pack(">i", 0))]
        for k, v in (answer.get("parameters") or {}).items():
            out.append(wire.parameter_status(str(k), str(v)))
        out.append(msg(b"K", struct.pack(">ii", *self.cancel_key)))
        out.append(wire.ready("I"))
        self.conn.write(b"".join(out))
        await self.conn.drain()
        await self.serve()

    async def _cancel_request(self, body: bytes) -> None:
        pid, secret = struct.unpack(">ii", body[4:12])
        answer = await self.studio.call("/api/pgwire/cancel", {"pid": pid, "secret": secret})
        LOG.info(f"cancel request from {mask(self.ip)}: {'accepted' if answer.get('ok') else 'no such session'}")

    async def _cancel_own(self) -> None:
        pid, secret = self.cancel_key
        await self.studio.call("/api/pgwire/cancel", {"pid": pid, "secret": secret})

    # ---------------------------------------------------------- the session

    async def serve(self) -> None:
        handlers = {b"Q": self.simple, b"P": self.parse, b"B": self.bind, b"D": self.describe, b"E": self.execute,
                    b"S": self.sync, b"H": self.flush, b"C": self.close_message}
        while True:
            try:
                kind = await asyncio.wait_for(self.conn.readexactly(1), self.server.idle)
            except asyncio.TimeoutError:
                self.conn.write(error("57P05", "terminating connection due to idle timeout", fatal=True))
                await self.conn.drain()
                return
            n = struct.unpack(">i", await asyncio.wait_for(self.conn.readexactly(4), 30))[0]
            if n < 4:
                raise Closed()
            if n - 4 > MSG_MAX:
                self.conn.write(error("54000", "message too large (more than 1 MB)", fatal=True))
                await self.conn.drain()
                await self._discard(min(n - 4, 4 * MSG_MAX), 2.0)   # closing with unread input would reset the error away
                return
            body = await asyncio.wait_for(self.conn.readexactly(n - 4), 60)
            if kind == b"X":
                return
            if self.skip_to_sync and kind != b"S":
                continue
            handler = handlers.get(kind)
            try:
                if handler is None:
                    raise ProtocolError("0A000" if kind in (b"F", b"d", b"c", b"f") else "08P01",
                                        "this message is not supported by this server" if kind in (b"F", b"d", b"c", b"f")
                                        else "unknown message type")
                if await handler(body) is False:
                    return
            except ProtocolError as exc:
                await self.fail({"sqlstate": exc.sqlstate, "message": str(exc)}, simple=kind in (b"Q", b"F"))
            except (ValueError, struct.error, UnicodeDecodeError):
                self.conn.write(error("08P01", "malformed message", fatal=True))
                await self.conn.drain()
                return

    async def _discard(self, limit: int, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        try:
            while limit > 0 and time.monotonic() < deadline:
                n = min(limit, 65536)
                await asyncio.wait_for(self.conn.readexactly(n), max(0.05, deadline - time.monotonic()))
                limit -= n
        except (asyncio.TimeoutError, Closed):
            pass

    async def fail(self, err: Dict[str, Any], simple: bool = False) -> None:
        fatal = bool(err.get("fatal"))
        self.conn.write(error(str(err.get("sqlstate") or "XX000"), str(err.get("message") or "error"), fatal=fatal))
        if fatal:
            await self.conn.drain()
            raise Closed()
        if self.status in ("T", "E"):
            self.status = "E"
        if simple:
            self.conn.write(wire.ready(self.status))
        else:
            self.skip_to_sync = True
        await self.conn.drain()

    async def park(self, keep: Optional[Portal] = None) -> None:
        """Before a new statement: a portal whose answer is still streaming is read to its end into memory (the studio runs one
        statement per session at a time), within what is left of the gateway's one budget for parked portals."""
        for p in list(self.portals.values()):
            if p is not keep and p.result is not None and not p.result.finished:
                used = sum(q.result.buffered for s in self.server.sessions for q in s.portals.values()
                           if q.result is not None and q.result is not p.result)
                await p.result.finish(max(0, self.server.portal_buffer - used), self._cancel_own)

    async def drop_portal(self, p: Portal) -> None:
        if p.result is not None and not p.result.finished:
            await self._cancel_own()
            p.result.discard = True
            p.result.batches.clear()
            while not p.result.finished:
                await p.result.pump()

    async def start(self, p: Portal) -> Result:
        if p.result is None:
            await self.park(keep=p)
            p.result = Result(self.studio, {"session": self.sid, "sql": p.stmt.sql, "params": p.params, "describe": False})
            await p.result.open()
            await p.result.head()
            if p.result.cols is not None:
                p.formats = wire.result_formats(p.format_codes, len(p.result.cols))
        return p.result

    async def send_rows(self, res: Result, cols, formats, limit: int) -> int:
        sent = 0
        while not limit or sent < limit:
            c = await res.chunk(limit - sent if limit else 0)
            if c is None:
                break
            batch, start, stop = c
            self.conn.write(b"".join(wire.data_rows(cols, formats, batch, start, stop)))
            sent += stop - start
            await self.conn.drain()
        return sent

    def _finish_tag(self, res: Result, rows: int, resumed: bool) -> None:
        done = res.done or {}
        tag = done.get("tag") or ""
        if resumed and tag.startswith("SELECT"):
            tag = f"SELECT {rows}"
        if tag:
            self.conn.write(wire.command_complete(tag))
        for k, v in (done.get("parameter") or {}).items():
            self.conn.write(wire.parameter_status(str(k), str(v)))
        if done.get("status") in ("I", "T"):
            self.status = done["status"]

    # ---------------------------------------------------------- simple query

    async def simple(self, body: bytes) -> None:
        sql = body.rstrip(b"\0").decode("utf-8")
        if len(body) > SQL_MAX:
            raise ProtocolError("54000", "query text too long (more than 256 KB)")
        unnamed = self.portals.pop("", None)
        if unnamed:
            await self.drop_portal(unnamed)
        self.statements.pop("", None)
        if not sql.strip(" \t\r\n;"):
            self.conn.write(msg(b"I") + wire.ready(self.status))
            await self.conn.drain()
            return
        await self.park()
        res = Result(self.studio, {"session": self.sid, "sql": sql, "params": [], "describe": False})
        await res.open()
        await res.head()
        if res.cols is not None:
            formats = [0] * len(res.cols)
            self.conn.write(wire.row_description(res.cols, formats))
            rows = await self.send_rows(res, res.cols, formats, 0)
        else:
            rows = 0
        if res.error:
            await self.fail(res.error, simple=True)
            return
        self._finish_tag(res, rows, False)
        self.conn.write(wire.ready(self.status))
        await self.conn.drain()

    # ---------------------------------------------------------- extended query

    async def parse(self, body: bytes) -> None:
        r = wire.Reader(body)
        name, sql = r.cstr(), r.cstr()
        oids = [r.int32() for _ in range(r.int16())]
        if len(sql.encode("utf-8")) > SQL_MAX:
            raise ProtocolError("54000", "query text too long (more than 256 KB)")
        if name and name in self.statements:
            raise ProtocolError("42P05", f'prepared statement "{name[:63]}" already exists')
        if name and len(self.statements) >= MAX_STATEMENTS:
            raise ProtocolError("54000", f"too many prepared statements (at most {MAX_STATEMENTS})")
        self._check_held(len(body), replacing=self.statements.get(name))
        self.statements[name] = Statement(sql, oids)
        self.statements[name].size = len(body)
        self.conn.write(msg(b"1"))

    def _check_held(self, size: int, replacing: Any = None) -> None:
        held = sum(x.size for x in (*self.statements.values(), *self.portals.values()) if x is not replacing)
        if held + size > HELD_MAX:
            raise ProtocolError("54000", "open prepared statements and portals hold too much (more than 16 MB): close some first")

    async def bind(self, body: bytes) -> None:
        r = wire.Reader(body)
        portal, name = r.cstr(), r.cstr()
        stmt = self.statements.get(name)
        if stmt is None:
            raise ProtocolError("26000", f'prepared statement "{name[:63]}" does not exist')
        fcodes = [r.int16() for _ in range(r.int16())]
        values = []
        for _ in range(r.int16()):
            n = r.int32()
            values.append(None if n < 0 else r.bytes(n))
        rcodes = [r.int16() for _ in range(r.int16())]
        if len(fcodes) not in (0, 1, len(values)):
            raise ProtocolError("08P01", "the Bind message has a wrong number of parameter formats")
        params = []
        for i, v in enumerate(values):
            fmt = fcodes[i] if len(fcodes) == len(values) and len(fcodes) > 1 else (fcodes[0] if fcodes else 0)
            oid = stmt.oids[i] if i < len(stmt.oids) else 0
            params.append(wire.param(oid, fmt, v))
        if any(c not in (0, 1) for c in rcodes):
            raise ProtocolError("08P01", "unknown result format")
        if portal and portal in self.portals:
            raise ProtocolError("42P03", f'portal "{portal[:63]}" already exists')
        if portal and len(self.portals) >= MAX_PORTALS:
            raise ProtocolError("54000", f"too many portals (at most {MAX_PORTALS})")
        self._check_held(len(body), replacing=self.portals.get(portal))
        old = self.portals.pop(portal, None)
        if old:
            await self.drop_portal(old)
        self.portals[portal] = Portal(stmt, params, rcodes)
        self.portals[portal].size = len(body)
        self.conn.write(msg(b"2"))

    async def describe(self, body: bytes) -> None:
        r = wire.Reader(body)
        kind, name = r.byte(), r.cstr()
        if kind == b"S":
            stmt = self.statements.get(name)
            if stmt is None:
                raise ProtocolError("26000", f'prepared statement "{name[:63]}" does not exist')
            if stmt.described is None:
                await self.park()
                res = Result(self.studio, {"session": self.sid, "sql": stmt.sql, "params": [], "describe": True})
                await res.open()
                while not res.finished:
                    await res.pump()
                if res.error:
                    await self.fail(res.error)
                    return
                stmt.described = (res.nparams or 0, res.cols)
            n, cols = stmt.described
            oids = [(stmt.oids[i] if i < len(stmt.oids) and stmt.oids[i] else wire.OID["text"]) for i in range(n)]
            self.conn.write(msg(b"t", struct.pack(">h", n) + b"".join(struct.pack(">i", o) for o in oids)))
            self.conn.write(wire.row_description(cols, [0] * len(cols)) if cols is not None else msg(b"n"))
            return
        if kind == b"P":
            p = self.portals.get(name)
            if p is None:
                raise ProtocolError("34000", f'portal "{name[:63]}" does not exist')
            res = await self.start(p)
            if res.error and res.cols is None:
                await self.fail(res.error)
                return
            self.conn.write(wire.row_description(res.cols, p.formats) if res.cols is not None else msg(b"n"))
            return
        raise ProtocolError("08P01", "Describe needs S or P")

    async def execute(self, body: bytes) -> None:
        r = wire.Reader(body)
        name, limit = r.cstr(), r.int32()
        p = self.portals.get(name)
        if p is None:
            raise ProtocolError("34000", f'portal "{name[:63]}" does not exist')
        if p.complete:
            self.conn.write(wire.command_complete("SELECT 0"))
            return
        res = await self.start(p)
        resumed = p.suspended
        rows = await self.send_rows(res, res.cols, p.formats, max(limit, 0)) if res.cols is not None else 0
        if limit > 0 and rows >= limit and await res.more():
            p.suspended = True
            self.conn.write(msg(b"s"))
            return
        p.complete = True
        if res.error:
            await self.fail(res.error)
            return
        self._finish_tag(res, rows, resumed)

    async def sync(self, body: bytes) -> None:
        self.skip_to_sync = False
        if self.status == "I":                                       # the implicit transaction ends: so do its portals
            for name in list(self.portals):
                await self.drop_portal(self.portals.pop(name))
        self.conn.write(wire.ready(self.status))
        await self.conn.drain()

    async def flush(self, body: bytes) -> None:
        await self.conn.drain()

    async def close_message(self, body: bytes) -> None:
        r = wire.Reader(body)
        kind, name = r.byte(), r.cstr()
        if kind == b"S":
            self.statements.pop(name, None)
        elif kind == b"P":
            p = self.portals.pop(name, None)
            if p:
                await self.drop_portal(p)
        else:
            raise ProtocolError("08P01", "Close needs S or P")
        self.conn.write(msg(b"3"))

    async def end(self) -> None:
        for p in self.portals.values():
            if p.result is not None:
                await p.result.aclose()
        if self.sid:
            await self.studio.call("/api/pgwire/close", {"session": self.sid})
            self.sid = None


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)       # one line per studio call otherwise
    server = Server()
    host = os.getenv("PG_WIRE_LISTEN", "0.0.0.0")
    port = int(os.getenv("PG_WIRE_LISTEN_PORT", "5433"))
    srv = await asyncio.start_server(server.handle, host, port, limit=MSG_MAX + 1024)
    LOG.info(f"Postgres gateway listening on port {port} ({'on' if enabled() else 'off: every connection is refused'})")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    if enabled():
        asyncio.create_task(announce(server.studio, port, stop))
    async with srv:
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
