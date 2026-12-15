#!/usr/bin/env python3
"""The per-user catalogue of the Postgres gateway (web/pg_catalog.py) through /api/pgwire/query, in-process with a throwaway warehouse:
every statement real clients send (scratch/fixtures/pg_clients.json: psql 13-17, psycopg 3, pg8000, pgjdbc 42.7.15; recorded by
scratch/pg_record_clients.py) runs; listings show exactly the tables, columns and catalogs the user may read; a name the user may not read
appears in no answer or error; a listing mixed with a lakehouse table is refused; the catalogue follows a new grant; listings stay out of
the query history."""
import json, os, re, struct, sys, tempfile
TMP = tempfile.mkdtemp(prefix="pgc_")
WH = os.path.join(TMP, "warehouse")
os.environ["WAREHOUSE_DIR"] = WH; os.makedirs(WH)
os.environ["INIT_ADMIN_USERNAME"] = "admin"
os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d"
for v in ("JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR", "PG_WIRE_TOKEN_FILE"):
    os.environ.pop(v, None)
os.environ.update({"PG_WIRE": "on", "LOGIN_THROTTLE": "off", "GOVERNANCE_REQUIRE_AUTH": "true",
                   "WH_STARTER_ENDPOINT": "http://127.0.0.1:9", "WH_ANALYTICS_PRO_ENDPOINT": "http://127.0.0.1:9",
                   "WH_ETL_BATCH_ENDPOINT": "http://127.0.0.1:9", "CONTROLLER_URL": "http://127.0.0.1:9"})
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(os.path.join(WH, "dbo", "people"), pa.table({"id": [1, 2], "name": ["Ann", "Ben"], "email": ["a@x.test", "b@x.test"]}))
write_deltalake(os.path.join(WH, "dbo", "big"), pa.table({"id": [1]}))
write_deltalake(os.path.join(WH, "catalogs", "sales", "dbo", "orders"), pa.table({"id": [10], "amount": [5.5]}))
write_deltalake(os.path.join(WH, "catalogs", "sales", "dbo", "secret_plan"), pa.table({"hidden_col": [1]}))

import sqlite3
from fastapi.testclient import TestClient
from web import app as app_module, auth, access_tokens, warehouses, groups, secrets_store
from web.governance import tags, policies
from web import pg_wire

db = sqlite3.connect(secrets_store.secret_path("auth.db")); db.execute("UPDATE users SET must_change_password = 0"); db.commit(); db.close()
alice = auth.create_user("alice", "alicepassword1", "Alice", role="user")
bob = auth.create_user("bob", "bobpassword12", "Bob", role="user")
warehouses.create_catalog("Sales", "sales")
groups.grant("table", "sales.dbo.orders", "user:bob", "SELECT", "admin")
"pii" in [t["tag_key"] for t in tags.list_definitions()] or tags.create_definition("pii", "personal")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="people", column_name="id", tag_key="pii", tag_value="email")
policies.create_policy({"name": "Redact ids", "tag_key": "pii", "mask_type": "redact", "except_roles": ["admin"]}, "admin")
tok_alice, _ = access_tokens.create(alice, "t", 30)
tok_bob, _ = access_tokens.create(bob, "t", 30)
cl = TestClient(app_module.app, client=("172.30.0.5", 40000))
H = {pg_wire.TOKEN_HEADER: pg_wire.gateway_token()}


def frames(body):
    out, i = [], 0
    while i < len(body):
        kind, n = body[i:i + 1].decode(), struct.unpack(">I", body[i + 1:i + 5])[0]
        p = body[i + 5:i + 5 + n]; i += 5 + n
        out.append((kind, pa.ipc.open_stream(p).read_all() if kind in "SB" else json.loads(p)))
    return out


def login(user, token, catalog=""):
    r = cl.post("/api/pgwire/login", headers=H, json={"user": user, "token": token, "catalog": catalog, "address": "198.51.100.9"}).json()
    assert r.get("ok"), r
    return r["session"]


def q(sid, sql, params=None):
    r = cl.post("/api/pgwire/query", headers=H, json={"session": sid, "sql": sql, "params": params or []})
    fs = frames(r.content)
    tables = [t for k, t in fs if k in "SB"]
    return {"rows": [tuple(x.values()) for x in pa.concat_tables(tables).to_pylist()] if tables else [],
            "error": next((p for k, p in fs if k == "E"), None), "raw": r.content}


def params_of(rec):
    out = []
    for m in re.finditer(r"\$(\d+) = (NULL|'((?:[^']|'')*)')", rec.get("params", "")):
        out.append({"t": "null", "v": None} if m.group(2) == "NULL" else {"t": "text", "v": m.group(3).replace("''", "'")})
    return out


try:
    s_alice = login("alice", tok_alice)
    s_bob_sales = login("bob", tok_bob, "sales")
    s_bob = login("bob", tok_bob)

    print("every recorded client statement runs, and leaks nothing")
    fixtures = json.load(open(os.path.join(HERE, "fixtures", "pg_clients.json")))
    seen = set()
    for rec in fixtures:
        if rec["sql"] in seen:
            continue
        seen.add(rec["sql"])
        for who, sid in (("alice", s_alice), ("bob@sales", s_bob_sales)):
            r = q(sid, rec["sql"], params_of(rec))
            short = rec["sql"].replace("\n", " ")[:70]
            from web import pg_catalog
            if not (who == "bob@sales" and pg_catalog.classify(rec["sql"]) == "data"):     # dbo.people is not in sales
                check(f"{who} {rec['client']}: {short}", r["error"] is None, r["error"])
            check(f"{who} {rec['client']}: no hidden name", b"secret_plan" not in r["raw"] and b"hidden_col" not in r["raw"]
                  and (who != "alice" or b"sales" not in r["raw"]), short)

    print("listings show exactly what the user may read")
    dt = next(r["sql"] for r in fixtures if r["client"] == "psql16" and "relkind IN ('r','p','')" in r["sql"])
    r = q(s_alice, dt)
    check("psql \\dt as alice: big and people", sorted((x[0], x[1]) for x in r["rows"]) == [("dbo", "big"), ("dbo", "people")], r["rows"])
    r = q(s_bob_sales, dt)
    check("psql \\dt as bob in sales: only orders", [(x[0], x[1]) for x in r["rows"]] == [("dbo", "orders")], r["rows"])
    l = next(r["sql"] for r in fixtures if r["client"] == "psql16" and "d.datname" in r["sql"])
    check("psql \\l as alice: only warehouse", [x[0] for x in q(s_alice, l)["rows"]] == ["warehouse"], q(s_alice, l)["rows"])
    check("psql \\l as bob: warehouse and sales", sorted(x[0] for x in q(s_bob, l)["rows"]) == ["sales", "warehouse"])
    cols = ("SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON a.attrelid = c.oid WHERE c.relname = 'people' AND a.attnum > 0 ORDER BY a.attnum")
    r = q(s_alice, cols)
    check("columns of a readable table", [x[0] for x in r["rows"]] == ["id", "name", "email"], r["rows"])
    r = q(s_bob_sales, "SELECT table_name FROM information_schema.tables ORDER BY 1")
    check("information_schema.tables: only orders, none of this module's own views", [x[0] for x in r["rows"]] == ["orders"], r["rows"])
    r = q(s_bob_sales, "SELECT column_name FROM information_schema.columns WHERE table_name = 'secret_plan'")
    check("information_schema.columns of an unreadable table: nothing", r["rows"] == [] and r["error"] is None, r)
    r = q(s_bob_sales, "SELECT relname FROM pg_catalog.pg_class WHERE relname = 'secret_plan'")
    check("pg_class has no row for it", r["rows"] == [] and r["error"] is None, r)
    r = q(s_bob_sales, "SHOW TABLES")
    check("SHOW TABLES as bob in sales", [x[0] for x in r["rows"]] == ["orders"], r)
    r = q(s_bob_sales, "SHOW ALL TABLES")
    check("SHOW ALL TABLES as bob in sales", [x[2] for x in r["rows"]] == ["orders"], r)
    r = q(s_bob_sales, "DESCRIBE orders")
    check("DESCRIBE orders", [x[0] for x in r["rows"]] == ["id", "amount"], r)
    r = q(s_bob_sales, "DESCRIBE secret_plan")
    check("DESCRIBE of an unreadable table: an error that does not show its columns", r["error"] is not None and b"hidden_col" not in r["raw"], r["error"])
    r = q(s_bob_sales, "SHOW DATABASES")
    check("other SHOW forms: refused, not run", r["error"] is not None, r)
    r = q(s_alice, "SELECT rolname FROM pg_catalog.pg_roles")
    check("pg_roles: only the session's user", r["rows"] == [("alice",)], r["rows"])
    r = q(s_alice, "SELECT name FROM pg_catalog.pg_settings")
    names = {x[0] for x in r["rows"]}
    check("pg_settings: the reported parameters, no engine settings", "server_version" in names and not names & {"memory_limit", "temp_directory", "home_directory", "extension_directory"}, names)
    r = q(s_alice, "SELECT setting FROM pg_catalog.pg_settings WHERE name='max_index_keys'")
    check("pg_settings: max_index_keys (pgjdbc's getImportedKeys needs it)", r["rows"] == [("32",)], r)
    r = q(s_alice, "SELECT version(), current_database(), current_schema(), session_user")
    check("version, database, schema, user", r["rows"] and r["rows"][0][0].startswith("PostgreSQL 16") and r["rows"][0][1:] == ("warehouse", "dbo", "alice"), r["rows"])

    print("nothing but the catalogue through the catalogue")
    for sql in ("SELECT relname FROM pg_catalog.pg_class, read_text('/etc/passwd')", "SELECT getenv('HOME'), relname FROM pg_catalog.pg_class",
                "SELECT * FROM duckdb_settings()", "SELECT * FROM pg_catalog.pg_class, duckdb_databases()",
                "SELECT relname FROM pg_catalog.pg_class, read_csv('/etc/hosts')", "SELECT * FROM duckdb_secrets()"):
        r = q(s_alice, sql)
        check(f"refused: {sql}", r["error"] is not None and not r["rows"] and b"root:" not in r["raw"], r["error"])
    r = q(s_alice, "SELECT current_setting('server_version'), current_setting('memory_limit')")
    check("current_setting answers the reported parameters only", r["rows"] and r["rows"][0][0].startswith("16") and r["rows"][0][1] is None, r)

    print("mixing, grants, history")
    r = q(s_alice, "SELECT * FROM people, pg_catalog.pg_class")
    check("a listing mixed with a lakehouse table is refused", r["error"] is not None and not r["rows"], r["error"])
    r = q(s_alice, "SELECT id FROM people ORDER BY name")
    check("a plain query still takes the governed path (masked)", r["rows"] and r["rows"][0][0] not in (1, "1"), r)
    groups.grant("table", "sales.dbo.orders", "user:alice", "SELECT", "admin")
    s_alice_sales = login("alice", tok_alice, "sales")
    check("alice granted orders: \\dt shows orders", [(x[0], x[1]) for x in q(s_alice_sales, dt)["rows"]] == [("dbo", "orders")])
    groups.grant("table", "sales.dbo.secret_plan", "user:alice", "SELECT", "admin")
    check("a new grant shows in the same session", sorted(x[1] for x in q(s_alice_sales, dt)["rows"]) == ["orders", "secret_plan"])
    hist = sqlite3.connect(os.path.join(WH, ".metadata", "history.db"))
    texts = [r[0] for r in hist.execute("SELECT query_text FROM query_history WHERE client = 'POSTGRES_WIRE'").fetchall()]
    check("listings are not in the history; the plain query is", not any("pg_catalog" in t or "information_schema" in t for t in texts)
          and any("FROM people ORDER BY name" in t for t in texts), texts[:5])
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test crashed")
print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL[:20])}")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
