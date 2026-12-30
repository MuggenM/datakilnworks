#!/usr/bin/env python3
"""Result cache of the SQL editor (docs/superpowers/specs/2026-12-30-sql-result-cache-design.md): a repeated read-only query is answered
from the cache only while every table it reads is unchanged, never under other masks or row filters, never past a permission refusal;
volatile functions, file scans, information_schema and errors are never cached; the warehouse switch, RESULT_CACHE=off, the size and age
limits, Run again, history and the admin routes. Throwaway warehouse, in-process API."""
import json, os, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="rcache_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata", "volumes"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "RESULT_CACHE", "RESULT_CACHE_MAX_MB",
          "RESULT_CACHE_ENTRY_MAX_MB", "RESULT_CACHE_HOURS"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
def sql(c, q, use_cache=None, **extra):
    body = {"query": q, **extra}
    if use_cache is not None:
        body["use_cache"] = use_cache
    r = c.post("/api/sql/execute", json=body)
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    d["_ok"] = r.status_code == 200 and d.get("success") is not False and not d.get("error")
    return d
def rows(d): return d.get("rows") or []
CACHE = os.path.join(WH, ".metadata", "result_cache")
def entries(): return len([f for f in os.listdir(CACHE) if f.endswith(".json.gz")]) if os.path.isdir(CACHE) else 0

try:
    for name in ("bob", "carol", "dave"):
        auth.create_user(name, "userpass1234", name.title(), role="user")
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    ADMIN, BOB, CAROL, DAVE = (client(n) for n in ("admin", "bob", "carol", "dave"))
    for q in ("CREATE TABLE warehouse.dbo.people AS SELECT * FROM (VALUES (1, 'Ann', 'S1'), (2, 'Bo', 'S2')) v(id, name, secret)",):
        d = sql(ADMIN, q); check("setup: " + q[:50], d["_ok"], d.get("error"))

    print("a repeated query")
    Q = "SELECT id, name FROM warehouse.dbo.people ORDER BY id"
    a = sql(ADMIN, Q)
    check("the first run is not from the cache", a["_ok"] and not a.get("from_cache") and len(rows(a)) == 2, a)
    b = sql(ADMIN, Q)
    check("the second run is, with the same rows", b["_ok"] and b.get("from_cache") is True and rows(b) == rows(a), b)
    check("...and says how old it is", isinstance(b.get("cache_age_s"), (int, float)) and b["cache_age_s"] >= 0, b.get("cache_age_s"))
    h = ADMIN.get("/api/history", params={"limit": 5}).text
    check("history records the cached run (executed by the result cache)", "Result cache" in h, h[:300])
    c2 = sql(ADMIN, Q, use_cache=False)
    check("Run again (use_cache false) runs it again", c2["_ok"] and not c2.get("from_cache"), c2)
    d = sql(ADMIN, "SELECT id, name FROM people ORDER BY id")
    d2 = sql(ADMIN, "SELECT id, name FROM people ORDER BY id")
    check("an unqualified name is cached too (editor catalog, dbo)", d["_ok"] and d2.get("from_cache") is True, d2)

    print("a write changes the answer")
    w = sql(ADMIN, "INSERT INTO warehouse.dbo.people VALUES (3, 'Cy', 'S3')")
    check("insert a row", w["_ok"], w.get("error"))
    e = sql(ADMIN, Q)
    check("the next run is not from the cache and has the new row", e["_ok"] and not e.get("from_cache") and len(rows(e)) == 3, e)
    e2 = sql(ADMIN, "SELECT id, name FROM people ORDER BY id")
    check("...also for the unqualified spelling", e2["_ok"] and not e2.get("from_cache") and len(rows(e2)) == 3, e2)
    for q in ("DROP TABLE warehouse.dbo.people",
              "CREATE TABLE warehouse.dbo.people AS SELECT * FROM (VALUES (1, 'Ann', 'S1'), (2, 'Bo', 'S2'), (3, 'Cy', 'S3')) v(id, name, secret)"):
        x = sql(ADMIN, q); check("setup: " + q[:40], x["_ok"], x.get("error"))
    f = sql(ADMIN, Q)
    check("a table dropped and made again (same rows) is not answered from the old entry", f["_ok"] and not f.get("from_cache"), f)

    print("never cached")
    for q in ("SELECT now() AS t", "SELECT random() AS r", "SELECT id, current_timestamp FROM warehouse.dbo.people",
              "SELECT uuid() AS u", "SELECT * FROM warehouse.dbo.people USING SAMPLE 1",
              "SELECT table_name FROM information_schema.tables", "SELECT * FROM range(3)",
              f"SELECT * FROM delta_scan('{WH}/dbo/people')", "SELECT * FROM warehouse.dbo.people VERSION AS OF 0",
              "SELECT nosuchcolumn FROM warehouse.dbo.people", "SELECT 1 AS one"):
        x1, x2 = sql(ADMIN, q), sql(ADMIN, q)
        check(f"not from the cache: {q[:60]}", not x2.get("from_cache"), (x2.get("from_cache"), x2.get("error")))

    print("masks and permissions")
    g = sql(ADMIN, "GRANT SELECT (secret) ON TABLE warehouse.dbo.people TO carol")
    check("setup: secret masked for everyone but carol and admins", g["_ok"], g.get("error"))
    QS = "SELECT id, secret FROM warehouse.dbo.people ORDER BY id"
    a1, a2 = sql(ADMIN, QS), sql(ADMIN, QS)
    check("admin: real values, then from the cache", a1["_ok"] and rows(a1)[0]["secret"] == "S1" and a2.get("from_cache") is True, (rows(a1)[:1], a2.get("from_cache")))
    b1 = sql(BOB, QS)
    check("bob (masked) does not get the admin's entry", b1["_ok"] and not b1.get("from_cache") and all(r["secret"] in (None, "") for r in rows(b1)), (b1.get("from_cache"), rows(b1)[:2]))
    d1 = sql(DAVE, QS)
    check("dave (masked the same way) gets bob's entry, still masked", d1["_ok"] and d1.get("from_cache") is True and all(r["secret"] in (None, "") for r in rows(d1)), (d1.get("from_cache"), rows(d1)[:2]))
    c1 = sql(CAROL, QS)
    check("carol (granted) sees the real values", c1["_ok"] and rows(c1)[0]["secret"] == "S1", rows(c1)[:1])
    r = ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"})
    check("setup: a catalog bob may not read", r.status_code == 200, r.text[:200])
    x = sql(ADMIN, "CREATE TABLE private.dbo.money AS SELECT 42 AS amount")
    QP = "SELECT amount FROM private.dbo.money"
    p1, p2 = sql(ADMIN, QP), sql(ADMIN, QP)
    check("admin caches a query on it", p2.get("from_cache") is True, p2)
    pb = sql(BOB, QP)
    check("bob is refused, the cached rows never reach him", not pb["_ok"] and "42" not in json.dumps(rows(pb)) and not pb.get("from_cache"), pb)

    print("the warehouse switch and RESULT_CACHE=off")
    r = ADMIN.put("/api/sql-warehouses/wh_starter", json={"result_cache": False})
    check("an admin turns the cache off for the warehouse", r.status_code == 200, r.text[:200])
    o1, o2 = sql(ADMIN, Q), sql(ADMIN, Q)
    check("...then nothing comes from the cache", o1["_ok"] and not o2.get("from_cache"), o2.get("from_cache"))
    r = ADMIN.get("/api/sql-warehouses")
    whs = r.json() if r.status_code == 200 else []
    whs = whs.get("warehouses", whs) if isinstance(whs, dict) else whs
    check("the warehouse list shows the switch", any(w.get("id") == "wh_starter" and w.get("result_cache") is False for w in whs), r.text[:200])
    r = ADMIN.put("/api/sql-warehouses/wh_starter", json={"result_cache": "no"})
    check("a switch value that is not true / false is refused (400)", r.status_code == 400, r.status_code)
    r = BOB.put("/api/sql-warehouses/wh_starter", json={"result_cache": True})
    check("a plain user cannot change it", r.status_code == 403, r.status_code)
    ADMIN.put("/api/sql-warehouses/wh_starter", json={"result_cache": True})
    sql(ADMIN, Q)
    check("on again: cached", sql(ADMIN, Q).get("from_cache") is True)
    os.environ["RESULT_CACHE"] = "off"
    check("RESULT_CACHE=off: nothing from the cache", not sql(ADMIN, Q).get("from_cache"))
    os.environ.pop("RESULT_CACHE")

    print("limits")
    os.environ["RESULT_CACHE_ENTRY_MAX_MB"] = "0.0001"
    big = "SELECT id, name, repeat(name, 200) AS pad FROM warehouse.dbo.people"
    sql(ADMIN, big)
    check("a result above the entry limit is not stored", not sql(ADMIN, big).get("from_cache"))
    os.environ.pop("RESULT_CACHE_ENTRY_MAX_MB")
    os.environ["RESULT_CACHE_HOURS"] = "0.0003"            # about one second
    sql(ADMIN, "SELECT id FROM warehouse.dbo.people ORDER BY id DESC"); time.sleep(2)
    check("an entry older than RESULT_CACHE_HOURS is not used", not sql(ADMIN, "SELECT id FROM warehouse.dbo.people ORDER BY id DESC").get("from_cache"))
    os.environ.pop("RESULT_CACHE_HOURS")
    os.environ["RESULT_CACHE_MAX_MB"] = "0.002"
    for i in range(6):
        sql(ADMIN, f"SELECT id, name, {i} AS n FROM warehouse.dbo.people")
    size = sum(os.path.getsize(os.path.join(CACHE, f)) for f in os.listdir(CACHE))
    check("the cache stays under RESULT_CACHE_MAX_MB (oldest first)", size <= 0.002 * 1024 * 1024 + 4096, size)
    check("...and the newest entry is still there", sql(ADMIN, "SELECT id, name, 5 AS n FROM warehouse.dbo.people").get("from_cache") is True)
    os.environ.pop("RESULT_CACHE_MAX_MB")

    print("admin routes")
    r = ADMIN.get("/api/sql/result-cache")
    check("an admin sees the cache's size", r.status_code == 200 and r.json().get("entries", 0) >= 1 and "max_mb" in r.json(), r.text[:200])
    check("a user does not", BOB.get("/api/sql/result-cache").status_code == 403 and BOB.post("/api/sql/result-cache/clear").status_code == 403)
    r = ADMIN.post("/api/sql/result-cache/clear")
    check("an admin clears it", r.status_code == 200 and entries() == 0, (r.text[:200], entries()))
    check("...then a repeat is not from the cache", not sql(ADMIN, Q).get("from_cache"))
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
