#!/usr/bin/env python3
"""The Postgres gateway (pg_gateway/) end to end, in the image: a throwaway studio in this process (uvicorn thread) and the gateway as a
subprocess (scratch/_pg_serve.py), driven by psycopg 3, pg8000 and a raw protocol client over TLS.
pip extras: psycopg[binary] pg8000. psql and pgjdbc: scratch/test_pg_clients.py (host).

Covers: TLS required (a plain startup is refused before any password is asked, on the bytes; GSSENCRequest -> N; direct TLS needs ALPN
postgresql), sign-in (token, wrong / other user's token, the account password, default database, unknown database, throttling, PG_WIRE
off, the address allowlist), read-only statements refused with the tables unchanged, parity with the SQL editor (mask, row filter,
catalog without a grant, table grant), listings, the extended protocol (Describe statement / portal, text and binary parameters and
results, portal suspension, a second statement while a portal is suspended, Close, errors until Sync), limits (oversized message,
connections per address, slow reader, query timeout, cancel, row cap, idle end), history, and that the token appears in no log or error."""
import datetime, decimal, hashlib, json, os, socket, ssl, struct, sys, threading, time, uuid
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _pg_serve
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


info = _pg_serve.setup_studio()
os.environ["LOGIN_THROTTLE"] = "on"
HOST = _pg_serve.own_address()
TOK = info["tokens"]
import psycopg, pg8000.native
proc, PORT, TLS, LOG = _pg_serve.start_gateway(info)
procs = [proc]


def connect(user="alice", token=None, dbname="warehouse", port=None, **kw):
    args = dict(host=HOST, port=port or PORT, user=user, password=token if token is not None else TOK[user], sslmode="require",
                connect_timeout=10, autocommit=True)
    if dbname is not None:
        args["dbname"] = dbname
    args.update(kw)
    return psycopg.connect(**args)


def fails(fn):
    try:
        fn()
        return None
    except Exception as exc:
        return exc


# ------------------------------------------------------------------ a raw protocol client

def msg(t: bytes, body: bytes = b"") -> bytes:
    return t + struct.pack(">i", len(body) + 4) + body


def cstr(s: str) -> bytes:
    return s.encode() + b"\0"


class Raw:
    def __init__(self, port=None, tls=True):
        self.s = socket.create_connection((HOST, port or PORT), 10)
        if tls:
            self.s.sendall(struct.pack(">ii", 8, 80877103))
            assert self.s.recv(1) == b"S"
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            self.s = ctx.wrap_socket(self.s)

    def startup(self, user="alice", token=None, db="warehouse"):
        body = struct.pack(">i", 196608) + cstr("user") + cstr(user) + cstr("database") + cstr(db) + b"\0"
        self.s.sendall(struct.pack(">i", len(body) + 4) + body)
        t, b = self.read()
        assert (t, b) == ("R", struct.pack(">i", 3)), (t, b)
        self.s.sendall(msg(b"p", cstr(token or TOK[user])))
        return self.until("Z")

    def read(self):
        head = self._exact(5)
        t, n = head[:1].decode(), struct.unpack(">i", head[1:])[0]
        return t, self._exact(n - 4)

    def _exact(self, n):
        out = b""
        while len(out) < n:
            chunk = self.s.recv(n - len(out))
            if not chunk:
                raise ConnectionError("closed")
            out += chunk
        return out

    def until(self, kind="Z"):
        got = []
        while True:
            t, b = self.read()
            got.append((t, b))
            if t == kind:
                return got

    def collect(self):
        """Every message until the gateway closes the connection."""
        got = []
        try:
            while True:
                got.append(self.read())
        except (ConnectionError, OSError):
            return got

    def send(self, *msgs):
        self.s.sendall(b"".join(msgs))

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def parse(name, sql, oids=()):
    return msg(b"P", cstr(name) + cstr(sql) + struct.pack(">h", len(oids)) + b"".join(struct.pack(">i", o) for o in oids))


def bind(portal, stmt, values=(), formats=(), result_formats=()):
    body = cstr(portal) + cstr(stmt) + struct.pack(">h", len(formats)) + b"".join(struct.pack(">h", f) for f in formats)
    body += struct.pack(">h", len(values))
    for v in values:
        body += struct.pack(">i", -1) if v is None else struct.pack(">i", len(v)) + v
    return msg(b"B", body + struct.pack(">h", len(result_formats)) + b"".join(struct.pack(">h", f) for f in result_formats))


def execute(portal, max_rows=0):
    return msg(b"E", cstr(portal) + struct.pack(">i", max_rows))


def describe(kind, name):
    return msg(b"D", kind + cstr(name))


SYNC = msg(b"S")


def datarows(got):
    out = []
    for t, b in got:
        if t == "D":
            n, i, row = struct.unpack(">h", b[:2])[0], 2, []
            for _ in range(n):
                ln = struct.unpack(">i", b[i:i + 4])[0]
                i += 4
                row.append(None if ln < 0 else b[i:i + ln])
                i += max(ln, 0)
            out.append(row)
    return out


def err(got):
    for t, b in got:
        if t == "E":
            fields = {p[:1]: p[1:] for p in b.split(b"\0") if p}
            return {"code": fields.get(b"C", b"").decode(), "message": fields.get(b"M", b"").decode(), "severity": fields.get(b"S", b"").decode()}
    return None


try:
    print("the gateway announces its certificate to the studio")
    der = ssl.PEM_cert_to_DER_cert(open(os.path.join(TLS, "server.crt")).read())
    from web import pg_wire as _pw
    deadline = time.time() + 20
    while time.time() < deadline and not _pw._GATEWAY.get("fingerprint"):
        time.sleep(0.2)
    check("the studio knows the gateway's fingerprint and names", _pw._GATEWAY.get("fingerprint") == hashlib.sha256(der).hexdigest()
          and _pw._GATEWAY.get("tls_names") == ["localhost"] and _pw._GATEWAY.get("port") == PORT, _pw._GATEWAY)

    print("TLS is required, before anything else")
    s = socket.create_connection((HOST, PORT), 10)
    body = struct.pack(">i", 196608) + cstr("user") + cstr("alice") + b"\0"
    s.sendall(struct.pack(">i", len(body) + 4) + body)
    data = b""
    try:
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    except OSError:
        pass
    check("a plain StartupMessage gets an error, never a password request", data[:1] == b"E" and b"R\x00\x00\x00\x08" not in data
          and b"requires encryption" in data, data[:200])
    e = fails(lambda: connect(sslmode="disable"))
    check("psycopg with sslmode=disable: refused with the reason", e is not None and "requires encryption" in str(e), e)
    s = socket.create_connection((HOST, PORT), 10)
    s.sendall(struct.pack(">ii", 8, 80877104))
    check("GSSENCRequest gets N", s.recv(1) == b"N")
    s.sendall(struct.pack(">ii", 8, 80877103))
    check("then SSLRequest still works", s.recv(1) == b"S")
    s.close()
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.set_alpn_protocols(["http/1.1"])
    s2 = socket.create_connection((HOST, PORT), 10)
    ctx2 = ssl.create_default_context()
    ctx2.check_hostname, ctx2.verify_mode = False, ssl.CERT_NONE
    ctx2.set_alpn_protocols(["postgresql"])
    t = ctx2.wrap_socket(s2)
    check("direct TLS with ALPN postgresql: handshake accepted", t.selected_alpn_protocol() == "postgresql", t.selected_alpn_protocol())
    t.close()
    try:
        bad = ctx.wrap_socket(socket.create_connection((HOST, PORT), 10))
        body = struct.pack(">i", 196608) + cstr("user") + cstr("alice") + b"\0"
        bad.sendall(struct.pack(">i", len(body) + 4) + body)
        got = bad.recv(100)
    except (OSError, ssl.SSLError):
        got = b""
    check("direct TLS without ALPN postgresql: closed, no password request", not got.startswith(b"R"), got)
    with open(os.path.join(TLS, "server.crt")) as f:
        pem = f.read()
    check("a self-signed certificate was made on first start", "BEGIN CERTIFICATE" in pem)
    key_mode = os.stat(os.path.join(TLS, "server.key")).st_mode & 0o777
    check("its key is readable by its owner only", key_mode == 0o600, oct(key_mode))
    with connect(sslmode="verify-ca", sslrootcert=os.path.join(TLS, "server.crt")) as c:
        check("sslmode=verify-ca with the certificate pinned", c.execute("SELECT 1").fetchone() == (1,))
    if psycopg.pq.version() >= 170000:
        with connect(sslnegotiation="direct") as c:
            check("libpq 17 direct TLS (sslnegotiation=direct)", c.execute("SELECT 2").fetchone() == (2,))
    else:
        print(f"  [INFO] libpq {psycopg.pq.version()} has no direct TLS; skipped")

    print("sign-in")
    with connect() as c:
        r = c.execute("SELECT current_user, current_database()").fetchone()
        check("psycopg: a token signs alice in", r == ("alice", "warehouse"), r)
        check("server_version is reported", c.info.parameter_status("server_version") == "16.0 (Data Kiln Works)")
        got = fails(lambda: c.execute("SHOW transaction_read_only").fetchone()) or c.execute("SHOW transaction_read_only").fetchone()
        check("the session is read-only for clients that ask", got == ("on",), got)
    insecure = ssl.create_default_context()
    insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
    c = pg8000.native.Connection("alice", host=HOST, port=PORT, password=TOK["alice"], database="warehouse", ssl_context=insecure)
    check("pg8000: signs in and queries", c.run("SELECT name FROM people ORDER BY id") == [["Ann"], ["Cas"]], c.run("SELECT name FROM people ORDER BY id"))
    check("pg8000: a parameter", c.run("SELECT name FROM people WHERE id = :i", i=3) == [["Cas"]])
    c.close()
    with connect(dbname=None) as c:
        check("no database given (libpq sends the user name): the default catalog", c.execute("SELECT current_database()").fetchone() == ("warehouse",))
    with connect("bob", dbname="sales") as c:
        check("bob in sales: his granted table", c.execute("SELECT id FROM orders ORDER BY id").fetchall() == [(10,), (11,)])
    for name, kw in (("wrong token", {"token": "dkw_pat_" + "x" * 40}), ("bob's token for alice", {"token": TOK["bob"]}),
                     ("the account password", {"token": "alicepassword123"})):
        e = fails(lambda: connect(**kw))
        check(f"refused: {name}", e is not None and 'password authentication failed for user "alice"' in str(e), e)
    e = fails(lambda: connect(dbname="sales"))
    check("alice in sales (no grant): database does not exist", e is not None and 'database "sales" does not exist' in str(e), e)
    for _ in range(6):
        fails(lambda: connect("carol", token="dkw_pat_" + "y" * 40))
    e = fails(lambda: connect("carol"))
    check("throttled after repeated failures, even with the right token", e is not None and "too many failed sign-ins" in str(e), e)
    os.environ["PG_WIRE"] = "off"
    e = fails(lambda: connect())
    check("PG_WIRE off in the studio: every connection refused", e is not None, e)
    os.environ["PG_WIRE"] = "on"
    from web import ip_allowlist
    ip_allowlist.set_config("enforce", [{"cidr": "198.51.100.0/28", "label": "elsewhere"}], [], "admin", "127.0.0.1", {})
    e = fails(lambda: connect())
    check("the address allowlist: refused", e is not None, e)
    ip_allowlist.set_config("off", [], [], "admin", "127.0.0.1", {})
    with connect() as c:
        check("allowlist off again: signs in", c.execute("SELECT 1").fetchone() == (1,))

    print("read-only")
    with connect() as c:
        before = c.execute("SELECT count(*) FROM big").fetchone()[0]
        for sql in ("INSERT INTO big VALUES (1, 'x')", "UPDATE big SET label = 'x'", "DELETE FROM big", "DROP TABLE big",
                    "CREATE TABLE t AS SELECT 1", "ALTER TABLE big ADD COLUMN y INT", "COPY big TO '/tmp/x.csv'",
                    "COPY big FROM '/etc/passwd'", "ATTACH '/tmp/x.db' AS x", "INSTALL httpfs", "LOAD httpfs",
                    "EXPORT DATABASE '/tmp/x'", "PRAGMA enable_profiling", "CALL dbgen(sf=0.01)", "SET memory_limit = '64GB'",
                    "CREATE SECRET s (TYPE s3)", "SELECT 1; DROP TABLE big", "WITH x AS (DELETE FROM big RETURNING *) SELECT * FROM x",
                    "SELECT * INTO newt FROM big", "MERGE INTO big USING big b2 ON true WHEN MATCHED THEN DELETE",
                    "SELECT * FROM read_text('/etc/passwd')", "CREATE VIEW v AS SELECT 1", "VACUUM", "CHECKPOINT"):
            e = fails(lambda: c.execute(sql))
            check(f"refused: {sql}", e is not None, "accepted")
        e = fails(lambda: c.execute("SELECT name FROM people WHERE name = %s", ["'); DROP TABLE big; --"]))
        check("a bind value carrying SQL is only a value", e is None)
        check("every table unchanged", c.execute("SELECT count(*) FROM big").fetchone()[0] == before == 3000)

    print("parity with the SQL editor")
    from fastapi.testclient import TestClient
    from web import app as app_module, auth
    editor = TestClient(app_module.app)
    for user, sql in (("alice", "SELECT id, name, email, region FROM people ORDER BY id"), ("bob", "SELECT id, name, email FROM people ORDER BY id"),
                      ("bob", "SELECT id, amount FROM sales.dbo.orders ORDER BY id")):
        bearer = auth.create_access_token(info["users"][user])
        ed = editor.post("/api/sql/execute", json={"query": sql}, headers={"Authorization": f"Bearer {bearer}"}).json()
        ed_rows = [tuple(r[c["name"]] for c in ed["columns"]) for r in ed.get("rows", [])]
        with connect(user) as c:
            wire = [tuple(float(v) if isinstance(v, decimal.Decimal) else v for v in r) for r in c.execute(sql).fetchall()]
        check(f"{user}: {sql}", wire == ed_rows and wire, (wire, ed_rows))
    with connect() as c:
        rows = c.execute("SELECT email FROM people").fetchall()
        check("alice: the masked column is masked", rows and all("@" not in (r[0] or "") for r in rows), rows)
        e = fails(lambda: c.execute("SELECT * FROM sales.dbo.orders"))
        check("alice: a catalog without a grant is refused", e is not None, e)

    print("listings")
    with connect("bob", dbname="sales") as c:
        tabs = [r[0] for r in c.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall()]
        check("information_schema.tables: only orders", tabs == ["orders"], tabs)
        rel = [r[0] for r in c.execute("SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                                      "WHERE n.nspname = 'dbo' AND c.relkind = 'r'").fetchall()]
        check("pg_class: only orders", rel == ["orders"], rel)
        e = fails(lambda: c.execute("SELECT * FROM secret_plan"))
        check("an unreadable table: refused without its columns", e is not None and "hidden_col" not in str(e), e)

    print("extended protocol and types")
    with connect() as c:
        vals = [7, -3, 2 ** 40, 1.5, decimal.Decimal("-12.3400"), "it's", True, None, datetime.date(2024, 2, 29),
                datetime.datetime(2024, 1, 2, 3, 4, 5, 678000), datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc),
                uuid.UUID("12345678-1234-5678-1234-567812345678"), b"\x00\xff"]
        sql = "SELECT " + ", ".join(["%s"] * len(vals))
        for binary in (False, True):
            got = c.cursor(binary=binary).execute(sql, vals).fetchone()
            want = list(vals)
            want[11] = str(vals[11]) if isinstance(got[11], str) else vals[11]
            check(f"psycopg {'binary' if binary else 'text'} parameters and results round-trip", list(got) == want, list(zip(got, want)))
        got = c.execute("SELECT %s::DATE, %s::TIMESTAMP, %s, %s", ("2024-02-29 +00", "2024-02-29 10:00:00+01", "2024-02-29 +00", "x 2024-02-29 +00")).fetchone()
        check("untyped text in pgjdbc's date form (setDate) is a date; other text stays text",
              got == (datetime.date(2024, 2, 29), datetime.datetime(2024, 2, 29, 10, 0), datetime.date(2024, 2, 29), "x 2024-02-29 +00"), got)
        got = c.execute("SELECT 1::SMALLINT, 2::INTEGER, 3::BIGINT, 1.25::REAL, 2.5::DOUBLE, 12.345::DECIMAL(10,3), 'x'::VARCHAR, "
                        "DATE '2020-01-01', TIMESTAMP '2020-01-01 10:00:00', TIME '10:11:12', INTERVAL 3 DAY, [1, 2, NULL], "
                        "['a', 'b,c'], {'k': 1}, true").fetchone()
        check("result types", got[:3] == (1, 2, 3) and got[3] == 1.25 and got[5] == decimal.Decimal("12.345") and got[7] == datetime.date(2020, 1, 1)
              and got[9] == datetime.time(10, 11, 12) and got[10] == datetime.timedelta(days=3) and got[11] == [1, 2, None]
              and got[12] == ["a", "b,c"] and got[14] is True, got)
        for i in range(6):                                       # psycopg prepares after 5 runs (Parse named + Describe)
            r = c.execute("SELECT name FROM people WHERE id = %s", [3]).fetchone()
        check("a prepared statement after repeated runs", r == ("Cas",), r)
    r = Raw()
    r.startup()
    r.send(parse("s1", "SELECT id, label FROM big WHERE id < $1 ORDER BY id", [23]), describe(b"S", "s1"), SYNC)
    got = r.until()
    kinds = [t for t, _ in got]
    pdesc = next(b for t, b in got if t == "t")
    check("Describe statement: ParseComplete, ParameterDescription (int4), RowDescription", kinds[:3] == ["1", "t", "T"]
          and struct.unpack(">hi", pdesc) == (1, 23), kinds)
    r.send(msg(b"Q", cstr("BEGIN")))
    r.until()
    r.send(bind("p1", "s1", [struct.pack(">i", 10)], [1], [1, 0]), describe(b"P", "p1"), execute("p1", 3), SYNC)
    got = r.until()
    rows = datarows(got)
    check("binary int4 parameter, binary result for id, portal suspended after 3 rows",
          [struct.unpack(">q", x[0])[0] for x in rows] == [0, 1, 2] and "s" in [t for t, _ in got] and rows[0][1] == b"row 0", got[-4:])
    r.send(msg(b"Q", cstr("SELECT count(*) FROM people")))
    got = r.until()
    check("another statement while a portal is suspended", datarows(got) == [[b"2"]] and not err(got), got)
    r.send(execute("p1", 0), SYNC)
    got = r.until()
    rows = datarows(got)
    check("the suspended portal continues where it stopped", [struct.unpack(">q", x[0])[0] for x in rows] == list(range(3, 10))
          and any(t == "C" for t, _ in got), got[-3:])
    r.send(msg(b"C", b"S" + cstr("s1")), msg(b"C", b"P" + cstr("p1")), SYNC)
    check("Close statement and portal", [t for t, _ in r.until()] == ["3", "3", "Z"])
    r.send(parse("", "SELECT * FROM nonexistent_table"), bind("", ""), execute(""), parse("", "SELECT 1"), bind("", ""), execute(""), SYNC)
    got = r.until()
    check("after an error everything up to Sync is skipped", err(got) and [t for t, _ in got].count("C") == 0 and got[-1][0] == "Z", got)
    r.send(msg(b"Q", cstr("BEGIN")))
    r.until()
    r.send(parse("sh", "SELECT length($1)"), SYNC)
    r.until()
    held = []
    for i in range(17):
        r.send(bind(f"h{i}", "sh", [b"x" * 1_000_000]), SYNC)
        held.append(err(r.until()))
    check("what open portals hold is capped per session (16 MB): the 17th 1 MB Bind is refused", held[:16] == [None] * 16
          and (held[16] or {}).get("code") == "54000", [h and h.get("code") for h in held])
    r.send(msg(b"Q", cstr("ROLLBACK")))
    r.until()
    r.send(bind("h_again", "sh", [b"x" * 100_000]), execute("h_again"), SYNC)     # (the studio takes at most 256 KB of bound SQL)
    got = r.until()
    check("...and the room is free again once the portals are gone", datarows(got) == [[b"100000"]] and not err(got), got[-3:])
    r.send(msg(b"Q", cstr("COMMIT")))
    r.until()
    r.send(msg(b"Q", cstr("")))
    check("an empty query", [t for t, _ in r.until()] == ["I", "Z"])
    r.send(msg(b"F", b"\0" * 10))
    got = r.until()
    check("a function call: refused", err(got) is not None, got)
    r.close()

    print("limits")
    r = Raw()
    r.startup()
    r.send(msg(b"Q", b"SELECT '" + b"x" * (2 * 1024 * 1024) + b"'\0"))
    got = r.collect()
    check("a message over 1 MB: a fatal error, then the connection is closed", (err(got) or {}).get("code") == "54000"
          and (err(got) or {}).get("severity") == "FATAL" and got[-1][0] == "E", got)
    socks = []
    for _ in range(12):
        try:
            socks.append(Raw())
        except Exception:
            socks.append(None)
    alive = sum(1 for x in socks if x is not None)
    check("at most 10 connections per address", alive == 10, alive)
    for x in socks:
        if x:
            x.close()
    time.sleep(0.5)
    with connect() as c:
        def slow():
            try:
                c.execute("SELECT count(*) FROM range(100000000) a, range(100000) b").fetchone()
                return None
            except Exception as exc:
                return exc
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("e", slow()))
        th.start()
        time.sleep(1.5)
        c.cancel_safe()            # never the blocking cancel(): it holds the GIL, and this test's studio runs in this process
        th.join(30)
        check("cancel inside TLS (libpq 17): the running query stops with 57014", isinstance(out.get("e"), psycopg.errors.QueryCanceled), out)
        check("the connection still works after a cancel", c.execute("SELECT 1").fetchone() == (1,))
    r = Raw()
    got = r.startup()
    key = next(b for t, b in got if t == "K")
    r.send(msg(b"Q", cstr("SELECT count(*) FROM range(100000000) a, range(100000) b")))
    time.sleep(1.5)
    k = socket.create_connection((HOST, PORT), 10)
    k.sendall(struct.pack(">ii", 16, 80877102) + key)
    k.recv(1)
    k.close()
    got = r.until()
    check("a plain CancelRequest with the key from BackendKeyData", (err(got) or {}).get("code") == "57014", got[-2:])
    k = socket.create_connection((HOST, PORT), 10)
    k.sendall(struct.pack(">ii", 16, 80877102) + key[:4] + struct.pack(">i", 12345))
    k.recv(1)
    k.close()
    r.send(msg(b"Q", cstr("SELECT 5")))
    check("a CancelRequest with a wrong key changes nothing", datarows(r.until()) == [[b"5"]])
    r.close()
    os.environ["PG_WIRE_QUERY_TIMEOUT"] = "2"
    with connect() as c:
        e = fails(lambda: c.execute("SELECT count(*) FROM range(100000000) a, range(100000) b").fetchone())
        check("the query timeout", isinstance(e, psycopg.errors.QueryCanceled) and "timeout" in str(e), e)
    os.environ.pop("PG_WIRE_QUERY_TIMEOUT")
    os.environ["PG_WIRE_MAX_ROWS"] = "100"
    with connect() as c:
        e = fails(lambda: c.execute("SELECT * FROM big").fetchall())
        check("the row cap", e is not None and "PG_WIRE_MAX_ROWS" in str(e), e)
    os.environ.pop("PG_WIRE_MAX_ROWS")
    proc2, port2, _, log2 = _pg_serve.start_gateway(info, PG_WIRE_IDLE_MINUTES="0.05", PG_WIRE_SEND_TIMEOUT="3")
    procs.append(proc2)
    c = connect(port=port2)
    time.sleep(6)
    e = fails(lambda: c.execute("SELECT 1"))
    check("an idle connection is closed after PG_WIRE_IDLE_MINUTES", e is not None, e)
    r = Raw(port=port2)
    r.startup()
    r.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    r.send(msg(b"Q", cstr("SELECT b.label || a.label FROM big a, big b LIMIT 2000000")))
    t0 = time.time()
    closed = False
    time.sleep(8)
    try:
        r.s.settimeout(5)
        while True:
            if not r.s.recv(65536):
                closed = True
                break
    except (OSError, ssl.SSLError):
        closed = True
    check("a client that does not read is disconnected", closed)
    with connect(port=port2) as c2:
        check("the gateway still serves others", c2.execute("SELECT 1").fetchone() == (1,))

    print("parked portals share one memory budget (PG_WIRE_PORTAL_BUFFER_MB) for the whole gateway")
    proc3, port3, _, log3 = _pg_serve.start_gateway(info, PG_WIRE_PORTAL_BUFFER_MB="1")
    procs.append(proc3)
    big = "SELECT repeat('x', 1000) AS pad FROM range(700)"           # about 0.7 MB as Arrow
    r = Raw(port=port3)
    r.startup()
    r.send(msg(b"Q", cstr("BEGIN")))
    r.until()
    r.send(parse("", big), bind("a", ""), execute("a", 1), SYNC)
    r.until()
    r.send(parse("", big), bind("b", ""), execute("b", 1), SYNC)    # starting b parks a: 0.7 MB of the 1 MB
    got_b = r.until()
    r.send(msg(b"Q", cstr("SELECT 1")))                             # parks b: only 0.3 MB left
    got_q = r.until()
    r.send(execute("a", 0), SYNC)
    got_a = r.until()
    r.send(execute("b", 0), SYNC)
    got_b2 = r.until()
    check("the first parked portal keeps its rows", len(datarows(got_a)) == 699 and not err(got_a) and datarows(got_q) == [[b"1"]],
          (len(datarows(got_a)), err(got_a), datarows(got_q)))
    check("a second one over the shared budget answers 54000 instead", (err(got_b2) or {}).get("code") == "54000", (err(got_b2), len(datarows(got_b2))))
    r.close()

    print("sessions, history, secrets")
    from web import pg_wire
    with connect() as c:
        c.execute("SELECT name FROM people WHERE id = 1").fetchall()
        n_open = len(pg_wire._SESSIONS)
    time.sleep(0.5)
    check("closing the connection ends the studio session", len(pg_wire._SESSIONS) < n_open, (len(pg_wire._SESSIONS), n_open))
    import sqlite3
    hist = sqlite3.connect(os.path.join(info["wh"], ".metadata", "history.db"))
    texts = [r[0] for r in hist.execute("SELECT query_text FROM query_history WHERE client = 'POSTGRES_WIRE'").fetchall()]
    check("user queries are in the history", any("FROM people WHERE id = 1" in t for t in texts), texts[-5:])
    every = "\n".join(texts) + open(LOG, errors="replace").read() + open(log2, errors="replace").read()
    check("no token in the history or the gateway's log", not any(t in every for t in TOK.values()))
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
finally:
    for p in procs:
        p.terminate()
    for path in (LOG, globals().get("log2"), globals().get("log3")):
        try:
            lines = [ln for ln in open(path, errors="replace").read().splitlines() if "httpx" not in ln]
            print(f"--- gateway log {os.path.basename(path)} ---\n" + "\n".join(lines[-60:]))
        except Exception:
            pass
print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL[:20])}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
