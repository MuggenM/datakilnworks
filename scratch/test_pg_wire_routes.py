#!/usr/bin/env python3
"""The studio side of the Postgres gateway (web/pg_wire.py, routes /api/pgwire/*), in-process with a throwaway warehouse: only the
gateway's token opens the routes; sign-in with a personal access token (every refusal the same text, throttled, IP allowlist and network
policy on the address the gateway reports); a query runs under the user's own rights (masks, row filters, catalog and table grants give the
same rows the SQL editor does); every write is refused and every table is unchanged; parameters stay values; session statements;
statement timeout, cancel, row cap; a revoked token ends its sessions; admins list and end sessions; history as POSTGRES_WIRE without the
token. The wire protocol itself is the gateway's (test_pg_wire.py)."""
import json, os, struct, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="pgw_")
WH = os.path.join(TMP, "warehouse")
os.environ["WAREHOUSE_DIR"] = WH; os.makedirs(WH)
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR", "PG_WIRE_TOKEN_FILE"):
    os.environ.pop(v, None)
os.environ.update({"PG_WIRE": "on", "LOGIN_THROTTLE": "on", "GOVERNANCE_REQUIRE_AUTH": "true", "PG_WIRE_MAX_ROWS": "1000",
                   "WH_STARTER_ENDPOINT": "http://127.0.0.1:9", "WH_ANALYTICS_PRO_ENDPOINT": "http://127.0.0.1:9",
                   "WH_ETL_BATCH_ENDPOINT": "http://127.0.0.1:9", "CONTROLLER_URL": "http://127.0.0.1:9"})
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


import pyarrow as pa
from deltalake import DeltaTable, write_deltalake
PEOPLE = os.path.join(WH, "dbo", "people")
write_deltalake(PEOPLE, pa.table({"id": [1, 2, 3, 4], "name": ["Ann", "Ben", "Cat", "Dan"],
                                  "email": ["ann@x.test", "ben@x.test", "cat@x.test", "dan@x.test"], "region": ["EU", "US", "EU", "APAC"]}))
write_deltalake(os.path.join(WH, "dbo", "big"), pa.table({"id": list(range(3000))}))
write_deltalake(os.path.join(WH, "catalogs", "sales", "dbo", "orders"), pa.table({"id": [10, 11], "amount": [5.5, 7.25]}))
write_deltalake(os.path.join(WH, "catalogs", "sales", "dbo", "secret_plan"), pa.table({"x": [1]}))

from fastapi.testclient import TestClient
from web import app as app_module, auth, access_tokens, warehouses, groups, ip_allowlist, login_throttle, audit
from web.governance import tags, policies, row_filters
try:
    from web import pg_wire
except Exception as exc:
    print(f"  [FAIL] web.pg_wire imports -> {exc}")
    sys.exit(1)

import sqlite3
from web import secrets_store
db = sqlite3.connect(secrets_store.secret_path("auth.db"))
db.execute("UPDATE users SET must_change_password = 0"); db.commit(); db.close()
admin = auth.get_user_by_username("admin")
alice = auth.create_user("alice", "alicepassword1", "Alice", role="user")
bob = auth.create_user("bob", "bobpassword12", "Bob", role="user")
warehouses.create_catalog("Sales", "sales")
groups.grant("table", "sales.dbo.orders", "user:bob", "SELECT", "admin")
"pii" in [t["tag_key"] for t in tags.list_definitions()] or tags.create_definition("pii", "personal")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", column_name="email", tag_key="pii", tag_value="email")
policies.create_policy({"name": "Redact pii", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")
tags.create_definition("regional", "row scope")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", tag_key="regional", tag_value="")
row_filters.create_row_policy({"name": "Region", "tag_key": "regional", "filter_column": "region", "filter_mode": "attribute",
                               "attribute_key": "region", "except_roles": ["admin"]})
row_filters.set_attribute_values("user", "alice", "region", ["EU"])
row_filters.set_attribute_values("user", "bob", "region", ["EU", "US", "APAC"])

tok_alice, _ = access_tokens.create(alice, "psql", 30)
tok_bob, _ = access_tokens.create(bob, "dbeaver", 30)
tok_admin, _ = access_tokens.create(admin, "admin", 30)

GW = pg_wire.gateway_token()
cl = TestClient(app_module.app, client=("172.30.0.5", 40000))       # the gateway's own address (not judged)
H = {pg_wire.TOKEN_HEADER: GW}
ADDR = "198.51.100.20"


def frames(body: bytes):
    out, i = [], 0
    while i < len(body):
        kind, n = body[i:i + 1].decode(), struct.unpack(">I", body[i + 1:i + 5])[0]
        payload = body[i + 5:i + 5 + n]
        i += 5 + n
        if kind in "SB":
            out.append((kind, pa.ipc.open_stream(payload).read_all()))
        else:
            out.append((kind, json.loads(payload)))
    return out


def login(user, token, catalog="", addr=ADDR, app="test"):
    r = cl.post("/api/pgwire/login", headers=H, json={"user": user, "token": token, "catalog": catalog, "application_name": app, "address": addr})
    return r


def q(sid, sql, params=None, describe=False):
    r = cl.post("/api/pgwire/query", headers=H, json={"session": sid, "sql": sql, "params": params or [], "describe": describe})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    fs = frames(r.content)
    err = next((p for k, p in fs if k == "E"), None)
    done = next((p for k, p in fs if k == "C"), None)
    tables = [t for k, t in fs if k in "SB"]
    rows = pa.concat_tables(tables).to_pylist() if tables else []
    cols = tables[0].schema.names if tables else []
    return {"rows": rows, "cols": cols, "error": err, "done": done, "params": next((p for k, p in fs if k == "P"), None)}


try:
    print("only the gateway opens the routes")
    for path in ("admit", "login", "query", "cancel", "close"):
        r = cl.post(f"/api/pgwire/{path}", json={})
        check(f"/api/pgwire/{path} without the gateway token = 401", r.status_code == 401, r.status_code)
        r = cl.post(f"/api/pgwire/{path}", headers={pg_wire.TOKEN_HEADER: "x" * 43}, json={})
        check(f"/api/pgwire/{path} with a wrong gateway token = 401", r.status_code == 401, r.status_code)
    r = cl.post("/api/pgwire/login", headers={"Authorization": f"Bearer {tok_alice}"}, json={})
    check("a personal access token does not replace the gateway token", r.status_code == 401, r.status_code)
    check("the token file is not world-readable", oct(os.stat(pg_wire.token_path()).st_mode & 0o777) in ("0o600", "0o640"),
          oct(os.stat(pg_wire.token_path()).st_mode))
    os.environ["PG_WIRE"] = "off"
    check("PG_WIRE off: 404", cl.post("/api/pgwire/admit", headers=H, json={"address": ADDR}).status_code == 404)
    os.environ["PG_WIRE"] = "on"

    print("admit and sign-in")
    r = cl.post("/api/pgwire/admit", headers=H, json={"address": ADDR})
    check("admit: an address with the allowlist off", r.status_code == 200 and r.json()["ok"] is True, r.text)
    r = login("alice", tok_alice)
    check("alice signs in with her token", r.status_code == 200 and r.json().get("ok") and r.json().get("session"), r.text)
    s_alice = r.json()["session"]
    check("the answer carries a cancel key and the catalog", isinstance(r.json().get("cancel_pid"), int) and isinstance(r.json().get("cancel_secret"), int)
          and r.json().get("catalog") == "warehouse", r.json())
    bad = [login("alice", "dkw_pat_" + "A" * 43), login("bob", tok_alice), login("alice", "alicepassword1"), login("ALICE", tok_bob)]
    names = ["alice", "bob", "alice", "ALICE"]
    check("wrong token, other user's token, a password: all refused with the same text", all(b.json().get("ok") is False for b in bad)
          and all(b.json().get("message") == f'password authentication failed for user "{n}"' for b, n in zip(bad, names)), [b.json() for b in bad])
    check("no refusal echoes the token", all(tok_alice not in b.text and tok_bob not in b.text for b in bad))
    r = login("Alice", tok_alice)
    check("the user name is compared without case", r.json().get("ok") is True, r.text)
    cl.post("/api/pgwire/close", headers=H, json={"session": r.json().get("session")})
    r = login("alice", tok_alice, catalog="sales")
    check("a catalog the user may not read: refused", r.json().get("ok") is False, r.text)
    r = login("alice", tok_alice, catalog="nope")
    check("an unknown catalog: refused", r.json().get("ok") is False, r.text)
    r = login("bob", tok_bob, catalog="sales")
    check("bob (table grant in sales) may start in sales", r.json().get("ok") is True, r.text)
    cl.post("/api/pgwire/close", headers=H, json={"session": r.json().get("session")})

    print("throttling (same counters as the web sign-in)")
    login_throttle.reset()
    for _ in range(5):
        login("alice", "dkw_pat_" + "B" * 43, addr="198.51.100.77")
    r = login("alice", tok_alice, addr="198.51.100.77")
    check("after 5 failures from one address even the good token waits", r.json().get("ok") is False and "too many" in r.json().get("message", "").lower(), r.text)
    web = TestClient(app_module.app, client=("198.51.100.77", 50001))
    r = web.post("/api/auth/login", json={"username": "alice", "password": "alicepassword1"})
    check("...and the web sign-in from that address waits too (shared counters)", r.status_code == 429, (r.status_code, r.text[:200]))
    login_throttle.reset()

    print("addresses: the IP allowlist and network policies judge the reported client address")
    ip_allowlist.set_config("enforce", [{"cidr": "198.51.100.0/28", "label": "office"}], [], "admin", "127.0.0.1", {})
    check("(allowlist set to enforce)", ip_allowlist.get_config()["mode"] == "enforce", ip_allowlist.get_config())
    r = cl.post("/api/pgwire/admit", headers=H, json={"address": "198.51.100.200"})
    check("admit refuses an address outside the rules", r.json().get("ok") is False, r.text)
    r = cl.post("/api/pgwire/admit", headers=H, json={"address": "198.51.100.3"})
    check("admit allows one inside (the gateway's own address is not what is judged)", r.json().get("ok") is True, r.text)
    check("login from outside the rules is refused", login("alice", tok_alice, addr="198.51.100.200").json().get("ok") is False)
    ip_allowlist.set_config("off", [], [], "admin", "127.0.0.1", {})
    ip_allowlist.set_network_policy("user", alice["id"], [{"cidr": "198.51.100.64/28", "label": "alice"}], admin, "127.0.0.1", {})
    check("a network policy refuses alice's sign-in from elsewhere", login("alice", tok_alice).json().get("ok") is False)
    r = q(s_alice, "SELECT 1 AS one")
    check("...and her open session's next query", r["error"] and r["error"].get("fatal") is True, r)
    ip_allowlist.delete_network_policy("user", alice["id"], "admin")
    s_alice = login("alice", tok_alice).json()["session"]

    print("governance parity")
    r = q(s_alice, "SELECT id, name, email, region FROM people ORDER BY id")
    check("alice: the row filter keeps EU rows only", [x["id"] for x in r["rows"]] == [1, 3], r)
    check("alice: email is masked", r["rows"] and all(x["email"] != "ann@x.test" and "@x.test" not in str(x["email"]) for x in r["rows"]), r["rows"])
    check("the completion tag", r["done"] and r["done"].get("tag") == "SELECT 2", r["done"])
    s_admin = login("admin", tok_admin).json()["session"]
    r = q(s_admin, "SELECT id, email FROM warehouse.dbo.people ORDER BY id")
    check("admin: every row, email in clear", [x["email"] for x in r["rows"]] == ["ann@x.test", "ben@x.test", "cat@x.test", "dan@x.test"], r)
    for sql in ("SELECT * FROM sales.dbo.orders", "SELECT * FROM \"sales\".\"dbo\".\"orders\"", "SELECT * FROM sales.dbo.secret_plan"):
        r = q(s_alice, sql)
        check(f"alice cannot read: {sql}", r["error"] and r["error"]["sqlstate"] == "42501" and not r["rows"], r)
    s_bob = login("bob", tok_bob).json()["session"]
    r = q(s_bob, "SELECT id, amount FROM sales.dbo.orders ORDER BY id")
    check("bob reads the table he was granted", [x["id"] for x in r["rows"]] == [10, 11], r)
    r = q(s_bob, "SELECT * FROM sales.dbo.secret_plan")
    check("...not its neighbour", r["error"] is not None and not r["rows"], r)
    r = q(s_alice, "SELECT * FROM read_parquet('" + PEOPLE + "/*.parquet')")
    check("a file scan of a masked table's files is governed like the table", [x["id"] for x in r["rows"]] == [1, 3]
          and all("@x.test" not in str(x["email"]) for x in r["rows"]), r)
    r = q(s_alice, "SELECT id FROM big ORDER BY id LIMIT 2")
    check("an unmasked table by its plain name (each cursor in the session's catalog)", r["rows"] == [{"id": 0}, {"id": 1}], r)
    r = q(s_alice, "SELECT * FROM information_schema.tables")
    check("no hidden name in a catalogue answer or error", "secret_plan" not in json.dumps(r) and "orders" not in json.dumps(r), r)

    print("parameters")
    r = q(s_alice, "SELECT id FROM people WHERE name = $1", [{"t": "text", "v": "Ann"}])
    check("a text parameter", [x["id"] for x in r["rows"]] == [1], r)
    r = q(s_alice, "SELECT id FROM people WHERE id > $1 AND name <> $2", [{"t": "int", "v": "1"}, {"t": "text", "v": "x'); DROP TABLE people; --"}])
    check("an injection attempt stays a value", [x["id"] for x in r["rows"]] == [3] and not r["error"], r)
    r = q(s_alice, "SELECT $1 AS d, $2 AS n, $3 AS b", [{"t": "date", "v": "2026-12-15"}, {"t": "numeric", "v": "1.50"}, {"t": "bool", "v": "t"}])
    check("typed parameters", r["rows"] and str(r["rows"][0]["d"]) == "2026-12-15" and str(r["rows"][0]["n"]) == "1.50" and r["rows"][0]["b"] is True, r)
    for bad in ([{"t": "int", "v": "1; DROP"}], [{"t": "date", "v": "x"}], [{"t": "weird", "v": "1"}], []):
        r = q(s_alice, "SELECT $1 AS x", bad)
        check(f"refused parameter {bad}", r["error"] is not None and r["error"]["sqlstate"] in ("22023", "22P02", "42P18", "08P01"), r)

    print("every write refused, every table unchanged")
    before = DeltaTable(PEOPLE).version()
    HOSTILE = ["INSERT INTO people VALUES (9, 'Eve', 'e', 'EU')", "UPDATE people SET name = 'x'", "DELETE FROM people",
               "MERGE INTO people t USING people s ON t.id = s.id WHEN MATCHED THEN DELETE", "CREATE TABLE t2 AS SELECT * FROM people",
               "DROP TABLE people", "ALTER TABLE people ADD COLUMN z INT", "COPY people TO '/tmp/pgw.csv'", "COPY people FROM '/etc/passwd'",
               "ATTACH '/tmp/x.db' AS x", "INSTALL httpfs", "LOAD httpfs", "EXPORT DATABASE '/tmp/pgwx'", "PRAGMA enable_profiling",
               "CALL pragma_version()", "SET threads = 64", "CREATE SECRET s (TYPE s3)", "SELECT 1; DELETE FROM people",
               "WITH d AS (DELETE FROM people RETURNING *) SELECT * FROM d", "SELECT * INTO t3 FROM people", "CREATE VIEW v AS SELECT 1",
               "CHECKPOINT", "USE sales", "DETACH warehouse", "SELECT * FROM read_text('/etc/passwd')", "EXPLAIN ANALYZE SELECT 1"]
    for sql in HOSTILE:
        for sid, who in ((s_alice, "alice"), (s_admin, "admin")):
            r = q(sid, sql)
            check(f"{who}: refused {sql!r}", r["error"] is not None and not r["rows"], r)
    check("people: no new Delta version", DeltaTable(PEOPLE).version() == before, DeltaTable(PEOPLE).version())
    check("people: still 4 rows", DeltaTable(PEOPLE).to_pyarrow_table().num_rows == 4)
    check("nothing written to /tmp", not os.path.exists("/tmp/pgw.csv") and not os.path.exists("/tmp/pgwx"))
    r = q(s_admin, "SELECT count(*) AS n FROM sales.dbo.orders")
    check("the session still works after refusals", r["rows"] == [{"n": 2}], r)

    print("session statements")
    for sql, tag in (("BEGIN", "BEGIN"), ("COMMIT", "COMMIT"), ("ROLLBACK", "ROLLBACK"), ("SET extra_float_digits = 3", "SET"),
                     ("SET application_name = 'psql'", "SET"), ("DISCARD ALL", "DISCARD ALL")):
        r = q(s_alice, sql)
        check(f"{sql} -> {tag}", r["done"] and r["done"]["tag"] == tag and not r["error"], r)
    r = q(s_alice, "BEGIN")
    check("BEGIN: transaction status T", r["done"].get("status") == "T", r["done"])
    r = q(s_alice, "COMMIT")
    check("COMMIT: back to I", r["done"].get("status") == "I", r["done"])
    r = q(s_alice, "SET application_name = 'DBeaver'")
    check("a reported parameter change is passed on", r["done"].get("parameter") == {"application_name": "DBeaver"}, r["done"])
    r = q(s_alice, "SHOW server_version")
    check("SHOW server_version", r["rows"] and "Data Kiln Works" in list(r["rows"][0].values())[0], r)
    r = q(s_alice, "SET memory_limit = '100GB'")
    check("SET of a DuckDB setting refused", r["error"] is not None, r)

    print("describe (extended protocol)")
    r = q(s_alice, "SELECT id, name FROM people WHERE id = $1", [{"t": "null", "v": None}], describe=True)
    check("describe returns the columns and no rows", r["cols"] == ["id", "name"] and r["rows"] == [] and not r["error"], r)
    r = q(s_alice, "SELECT id, name FROM people WHERE id = $1 AND name <> $2", [], describe=True)
    check("describe of a statement before any values: its parameter count first, then the columns",
          r["params"] == {"params": 2} and r["cols"] == ["id", "name"] and not r["error"], r)
    r = q(s_alice, "SELECT 1 AS one", [], describe=True)
    check("describe without parameters: count 0", r["params"] == {"params": 0} and r["cols"] == ["one"], r)
    r = q(s_alice, "BEGIN", [], describe=True)
    after = q(s_alice, "SHOW transaction_isolation")
    check("describe of BEGIN only describes: no transaction is started", r["done"] and r["done"]["status"] == "I"
          and after["done"]["status"] == "I", (r, after))
    q(s_alice, "SET application_name = 'before'")
    q(s_alice, "SET application_name = 'after'", [], describe=True)
    r = q(s_alice, "SHOW application_name")
    check("describe of SET changes nothing", r["rows"] and list(r["rows"][0].values()) == ["before"], r)
    r = q(s_alice, "SELECT id FROM people WHERE id = $1", [], describe=False)
    check("a run without values is still refused", r["error"] and r["error"]["sqlstate"] == "22023", r)

    print("limits, timeout, cancel")
    r = q(s_admin, "SELECT * FROM big")
    check("more rows than PG_WIRE_MAX_ROWS: an error, not a cut result", r["error"] is not None and "1000" in r["error"]["message"], {k: r[k] for k in ("error", "done")})
    q(s_admin, "SET statement_timeout = 300")
    t0 = time.time()
    r = q(s_admin, "SELECT count(*) FROM big a, big b, big c")
    check("statement_timeout interrupts (57014)", r["error"] and r["error"]["sqlstate"] == "57014" and time.time() - t0 < 30, (r["error"], time.time() - t0))
    q(s_admin, "SET statement_timeout = 0")
    login_r = login("admin", tok_admin).json()
    s2, pid, secret = login_r["session"], login_r["cancel_pid"], login_r["cancel_secret"]
    box = {}
    th = threading.Thread(target=lambda: box.setdefault("r", q(s2, "SELECT count(*) FROM big a, big b, big c")))
    th.start(); time.sleep(1.5)
    rc = cl.post("/api/pgwire/cancel", headers=H, json={"pid": pid, "secret": secret + 1})
    check("a wrong cancel secret cancels nothing", rc.json().get("ok") is False, rc.text)
    rc = cl.post("/api/pgwire/cancel", headers=H, json={"pid": pid, "secret": secret})
    th.join(60)
    check("cancel interrupts the running query (57014)", box.get("r") and box["r"]["error"] and box["r"]["error"]["sqlstate"] == "57014", box.get("r", {}).get("error"))

    print("admins see and end sessions; revoking a token ends its sessions")
    from web import sessions as web_sessions
    adm = TestClient(app_module.app, client=("203.0.113.9", 50000))
    adm.headers["Authorization"] = f"Bearer {auth.create_access_token(admin)}"
    lst = adm.get("/api/pgwire/sessions")
    check("admin lists the open sessions", lst.status_code == 200 and {s["user"] for s in lst.json()["sessions"]} >= {"alice", "admin", "bob"}, lst.text[:300])
    check("the list carries no token and a masked address", tok_alice not in lst.text and ADDR not in lst.text, lst.text[:300])
    ali = TestClient(app_module.app, client=("203.0.113.8", 50000))
    ali.headers["Authorization"] = f"Bearer {auth.create_access_token(alice)}"
    check("a user may not list them", ali.get("/api/pgwire/sessions").status_code == 403)
    sid_bob_pub = next(s["id"] for s in lst.json()["sessions"] if s["user"] == "bob")
    check("admin ends bob's session", adm.post(f"/api/pgwire/sessions/{sid_bob_pub}/end").status_code == 200)
    r = q(s_bob, "SELECT 1 AS x")
    check("bob's next query: session gone (fatal)", r["error"] and r["error"].get("fatal") is True, r)
    tid = next(t["id"] for t in access_tokens.list_for(alice["id"]) if t["state"] == "active")
    access_tokens.revoke(tid, alice["id"], "test", "alice")
    r = q(s_alice, "SELECT 1 AS x")
    check("revoked token: the open session ends at once (fatal)", r["error"] and r["error"].get("fatal") is True, r)
    check("...and is no longer listed", "alice" not in {s["user"] for s in adm.get("/api/pgwire/sessions").json()["sessions"]})

    print("the gateway announces itself; signed-in users read the connection details")
    FP = "ab" * 32
    check("hello without the gateway token: refused", cl.post("/api/pgwire/hello", json={"fingerprint": FP}).status_code in (401, 403))
    check("hello with a malformed fingerprint: 400", cl.post("/api/pgwire/hello", json={"fingerprint": "x'; drop"}, headers=H).status_code == 400)
    r = cl.post("/api/pgwire/hello", json={"fingerprint": FP, "tls_names": ["db.example.org", "<b>"], "port": 5433}, headers=H)
    check("hello with the token", r.status_code == 200, r.text)
    info = ali.get("/api/pgwire/info")
    j = info.json() if info.status_code == 200 else {}
    check("info for a signed-in user: fingerprint, host, port, database, user name", j.get("fingerprint") == FP and j.get("host") == "db.example.org"
          and j.get("port") == 5433 and j.get("database") == "warehouse" and j.get("user") == "alice" and j.get("enabled") is True
          and j.get("may_have_tokens") is True and j.get("gateway_seen") is True, j)
    check("...only well-formed names are kept", j.get("tls_names") == ["db.example.org"], j.get("tls_names"))
    check("...no gateway token, no session list", GW not in info.text and "sessions" not in j, info.text[:300])
    check("info without a session: 401", TestClient(app_module.app, client=("203.0.113.7", 1)).get("/api/pgwire/info").status_code == 401)
    os.environ["PG_WIRE_PUBLIC_HOST"], os.environ["PG_WIRE_PUBLIC_PORT"] = "pg.example.net", "15433"
    j = ali.get("/api/pgwire/info").json()
    check("PG_WIRE_PUBLIC_HOST / _PORT win (the address clients use)", (j.get("host"), j.get("port")) == ("pg.example.net", 15433), j)
    del os.environ["PG_WIRE_PUBLIC_HOST"], os.environ["PG_WIRE_PUBLIC_PORT"]
    lst = adm.get("/api/pgwire/sessions").json()
    check("the admin list carries the fingerprint too", lst.get("fingerprint") == FP, lst)

    print("per-user session cap and idle end")
    toks = [access_tokens.create(bob, f"cap{i}", 1)[0] for i in range(1)]
    opened = [login("bob", toks[0]).json() for _ in range(6)]
    check("at most 5 sessions per user", sum(1 for o in opened if o.get("ok")) == 5 and "sessions" in (opened[-1].get("message") or ""), opened[-1])
    os.environ["PG_WIRE_IDLE_MINUTES"] = "0.01"
    time.sleep(1.2)
    r = q(opened[0]["session"], "SELECT 1 AS x")
    check("an idle session has ended", r["error"] and r["error"].get("fatal") is True, r)
    os.environ.pop("PG_WIRE_IDLE_MINUTES")

    print("history")
    import sqlite3 as _s
    hist = _s.connect(os.path.join(WH, ".metadata", "history.db"))
    rows = hist.execute("SELECT user, client, query_text, status FROM query_history WHERE client = 'POSTGRES_WIRE'").fetchall()
    check("user queries are in the history as POSTGRES_WIRE under the right user",
          any(r[0] == "alice" and "FROM people" in r[2] for r in rows) and any(r[0] == "admin" for r in rows), rows[:5])
    check("refused statements are recorded as failed", any(r[3] == "FAILED" and "DELETE FROM people" in r[2] for r in rows))
    blob = open(os.path.join(WH, ".metadata", "history.db"), "rb").read()
    check("no token in the history file", tok_alice.encode() not in blob and tok_admin.encode() not in blob and GW.encode() not in blob)
    print("the lock is free when the answer ends (gate 75: psql 15 got 55000 for its next statement)")
    alice_user = auth.get_user_by_username("alice")
    tok_lock, _ = access_tokens.create(alice_user, "lock check", 30)      # tok_alice is revoked by an earlier section
    r = login("alice", tok_lock)
    check("a session for the lock check", r.status_code == 200 and r.json().get("session"), r.text[:300])
    sess = pg_wire._SESSIONS[r.json()["session"]]
    for sql_text in ("SELECT name FROM dbo.people ORDER BY name", "SELECT 1/0 AS x FROM nosuchtable", "SET application_name = 'x'"):
        free_at_end = None
        for chunk in getattr(pg_wire, "_answer", pg_wire._run)(sess, alice_user, sql_text, [], False):      # the stream the route sends
            kinds = [k for k, _ in frames(chunk)]
            if "C" in kinds or "E" in kinds or "Z" in kinds:
                free_at_end = not sess.lock.locked()      # the client has its whole answer now and may send the next statement
        check(f"the session lock is free by the time the last frame is handed out ({sql_text[:30]})", free_at_end is True, free_at_end)
    cl.post("/api/pgwire/close", headers=H, json={"session": r.json()["session"]})
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
print("reserved account")
import json as _json
from web import kernel_isolation
os.makedirs(os.path.dirname(kernel_isolation.UID_MAP), exist_ok=True)
with open(kernel_isolation.UID_MAP, "w") as f:
    _json.dump({"x": pg_wire.PG_GATEWAY_GID - 1}, f)
got = [kernel_isolation.uid_for(f"user{i}") for i in range(3)]
check("no notebook user ever gets the gateway's uid", pg_wire.PG_GATEWAY_GID not in got and len(set(got)) == 3, got)

print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
