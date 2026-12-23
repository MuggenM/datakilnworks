"""Grants that expire (web/grant_expiry.py): an until date on catalog grants (`catalog_permissions`) and on table / schema /
resource grants (`resource_grants`). A grant past its date gives nothing at once (every check and listing ignores it), the
expiry tick deletes it and audits GRANT_EXPIRED, SQL `GRANT ... UNTIL '<date>'`, SHOW GRANTS shows the date, the REST routes take
`expires_at`. Throwaway WAREHOUSE_DIR.
  CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh grant_expiry"""
import datetime, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="grantexp_"); os.environ["WAREHOUSE_DIR"] = TMP
os.environ["INIT_ADMIN_USERNAME"] = "admin"; os.environ["INIT_ADMIN_PASSWORD_HASH"] = "pbkdf2_sha256$100000$" + "0" * 32 + "$" + "0" * 64
sys.path.insert(0, "/workspace")
import pandas as pd
from deltalake import write_deltalake
from web import auth, groups, permissions, sql_grants as sg, table_access, warehouses, grant_expiry
FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d and not c else ""), flush=True)
    if not c: FAIL.append(n)
def err(fn, *a, **kw):
    try: fn(*a, **kw); return None
    except Exception as e: return f"{type(e).__name__}: {getattr(e, 'detail', None) or e}"

for t in ("orders", "customers"):
    write_deltalake(f"{TMP}/catalogs/sales/dbo/{t}", pd.DataFrame({"id": [1], "email": ["ada@example.com"]}))
warehouses.create_catalog("Sales", "sales", "", None, False, "admin")
ADMIN = auth.get_user_by_username("admin")
alice = auth.create_user("alice", "alicepass123", "Alice", "user"); bob = auth.create_user("bob", "bobpass1234", "Bob", "user")
G = groups.create_group("Analysts", "", "admin"); groups.add_members(G["id"], [bob["id"]], "admin")
U = lambda u: {"id": u["id"], "username": u["username"], "role": u["role"]}
A, B, ADM = U(alice), U(bob), U(ADMIN)
c = auth.get_db_connection(); c.execute("UPDATE users SET must_change_password = 0"); c.commit(); c.close()
def expire(table, **where):
    """Moves a grant's date into the past, as if it had run out."""
    c = auth.get_db_connection()
    cond = " AND ".join(f"{k} = ?" for k in where)
    n = c.execute(f"UPDATE {table} SET expires_at = '2000-01-01 00:00:00' WHERE {cond}", tuple(where.values())).rowcount
    c.commit(); c.close()
    return n
now = datetime.datetime.now(datetime.timezone.utc)
FUT = (now + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
Y = str(now.year + 2)     # a year inside the 10-year cap

print("1. the until date")
ce = grant_expiry.clean_expiry
check("nothing = no date", ce(None) is None and ce("") is None and ce("  ") is None)
check("a date is valid through that day (UTC)", ce(Y + "-01-31") == Y + "-02-01 00:00:00", ce(Y + "-01-31") if not err(ce, Y + "-01-31") else err(ce, Y + "-01-31"))
check("a time in UTC", ce(Y + "-01-31T12:30:00Z") == Y + "-01-31 12:30:00" and ce(Y + "-01-31 12:30") == Y + "-01-31 12:30:00")
check("an offset is turned into UTC", ce(Y + "-01-31T12:30:00+02:00") == Y + "-01-31 10:30:00")
for bad, frag in (("2001-01-01", "past"), ("tomorrow", "date"), (Y + "-13-40", "date"), ("9999-01-01", "years"), (Y + "-01-31'; DROP", "date")):
    e = err(ce, bad)
    check(f"refused: {bad!r}", e is not None and frag in e.lower(), e)

print("2. catalog grants")
permissions.grant_catalog_permission("sales", "alice", "READ", ADM, expires_at=FUT)
check("a dated grant works before its date", permissions.can_user_access_catalog(A, "sales", "READ"))
row = [p for p in permissions.list_catalog_permissions("sales")["permissions"] if p["username"] == "alice"]
check("the list shows the date", row and row[0].get("expires_at", "").startswith((now + datetime.timedelta(days=31)).strftime("%Y-%m-%d")), row)
check("expired: access ends at once, before the tick", expire("catalog_permissions", catalog_id="sales", user_id=alice["id"]) == 1
      and not permissions.can_user_access_catalog(A, "sales", "READ"))
check("...and the list no longer shows it", not [p for p in permissions.list_catalog_permissions("sales")["permissions"] if p["username"] == "alice"])
permissions.grant_catalog_permission("sales", "alice", "READ", ADM)
check("granting again without a date makes it permanent", permissions.can_user_access_catalog(A, "sales", "READ")
      and [p for p in permissions.list_catalog_permissions("sales")["permissions"] if p["username"] == "alice"][0].get("expires_at") is None)
permissions.revoke_catalog_permission("sales", "alice", ADM)
check("a catalog grant with a bad date is refused", "400" in (err(permissions.grant_catalog_permission, "sales", "alice", "READ", ADM, expires_at="2001-01-01") or "") or
      "past" in (err(permissions.grant_catalog_permission, "sales", "alice", "READ", ADM, expires_at="2001-01-01") or "").lower())

print("3. table, schema and group grants")
groups.grant("table", "sales.dbo.orders", f"user:{alice['id']}", "SELECT", "admin", expires_at=FUT)
groups.grant("schema", "sales.dbo", f"group:{G['id']}", "SELECT", "admin", expires_at=FUT)
check("dated table and group grants work", table_access.can_access_table(A, "sales", "dbo", "orders") and table_access.can_access_table(B, "sales", "dbo", "customers"))
check("list_grants shows the date", (groups.list_grants("table", "sales.dbo.orders") or [{}])[0].get("expires_at", "").startswith("20"))
expire("resource_grants", resource_type="table", principal_id=alice["id"])
expire("resource_grants", resource_type="schema", principal_id=G["id"])
check("expired table grant gives nothing", not table_access.can_access_table(A, "sales", "dbo", "orders")
      and groups.permission_of(A, "table", "sales.dbo.orders") is None and "sales.dbo.orders" not in groups.granted_map(A, "table")
      and "sales.dbo.orders" not in groups.granted_ids(A, "table", "SELECT"))
check("expired group grant gives nothing", not table_access.can_access_table(B, "sales", "dbo", "customers"))
check("expired grants are not listed", not groups.list_grants("table", "sales.dbo.orders") and not groups.list_grants_prefix(("schema",), "sales."))
pg = err(groups.grant, "schema", "portal.acme", f"group:{G['id']}", "SELECT", "admin", expires_at=FUT)
check("a portal grant cannot expire (the portal manages its own)", pg is not None and "portal" in pg.lower(), pg)

print("4. the expiry tick")
groups.grant("table", "sales.dbo.customers", f"user:{alice['id']}", "SELECT", "admin", expires_at=FUT)     # live: stays
permissions.grant_catalog_permission("sales", "bob", "READ", ADM, expires_at=FUT); expire("catalog_permissions", catalog_id="sales", user_id=bob["id"])
n = grant_expiry.tick()
c = auth.get_db_connection()
left = c.execute("SELECT COUNT(*) FROM resource_grants WHERE expires_at <= strftime('%Y-%m-%d %H:%M:%S','now')").fetchone()[0] + \
       c.execute("SELECT COUNT(*) FROM catalog_permissions WHERE expires_at <= strftime('%Y-%m-%d %H:%M:%S','now')").fetchone()[0]
live = c.execute("SELECT COUNT(*) FROM resource_grants WHERE resource_id = 'sales.dbo.customers'").fetchone()[0]
c.close()
check("the tick deletes every expired grant and keeps the live one", n == 3 and left == 0 and live == 1, (n, left, live))
from web.governance import store
g = store.get_db(); audit = g.execute("SELECT actor, object, detail FROM governance_audit WHERE action = 'GRANT_EXPIRED'").fetchall(); g.close()
check("each is audited GRANT_EXPIRED by the system", len(audit) == 3 and all(a[0] == "system" for a in audit)
      and any("sales.dbo.orders" in a[1] for a in audit) and any(a[1] == "catalog:sales" for a in audit), audit)
check("a second tick finds nothing", grant_expiry.tick() == 0)

print("5. SQL")
def run(q, u=ADM): return sg.run(sg.parse(q), q, u)
r = run(f"GRANT SELECT ON TABLE sales.dbo.orders TO alice UNTIL '{FUT}'")
check("GRANT ... UNTIL sets the date", "until" in r["message"].lower() and table_access.can_access_table(A, "sales", "dbo", "orders")
      and groups.list_grants("table", "sales.dbo.orders")[0]["expires_at"], r)
rows = run("SHOW GRANTS ON TABLE sales.dbo.orders")["rows"]
check("SHOW GRANTS has an expires_at column", sg.COLUMNS[-1] == "expires_at" and any(x[0] == "alice" and x[-1] for x in rows), rows)
run("GRANT SELECT ON TABLE sales.dbo.orders TO alice")
check("GRANT again without UNTIL makes it permanent", groups.list_grants("table", "sales.dbo.orders")[0]["expires_at"] is None)
run(f"GRANT MODIFY ON TABLE sales.dbo.orders TO alice WITH GRANT OPTION UNTIL {FUT}")
run("REVOKE MODIFY ON TABLE sales.dbo.orders FROM alice")
gr = groups.list_grants("table", "sales.dbo.orders")[0]
check("WITH GRANT OPTION UNTIL parses; a partial REVOKE keeps the date", gr["permission"] == "SELECT" and gr["expires_at"], gr)
run(f"GRANT SELECT ON TABLE sales.dbo.customers TO bob UNTIL '{FUT}' WITH GRANT OPTION")
check("UNTIL before WITH GRANT OPTION too", [x for x in groups.list_grants("table", "sales.dbo.customers") if x["name"] == "bob"][0]["grantable"])
run(f"GRANT SELECT ON CATALOG sales TO GROUP Analysts UNTIL '{FUT}'")
check("a catalog GRANT ... UNTIL", permissions.can_user_access_catalog(B, "sales", "READ")
      and [p for p in permissions.list_catalog_permissions("sales")["permissions"] if p["principal_type"] == "group"][0]["expires_at"])
already = run("GRANT SELECT ON CATALOG sales TO GROUP Analysts UNTIL '" + Y + "-06-30'")
check("a new date on a grant already held is applied", [p for p in permissions.list_catalog_permissions("sales")["permissions"]
      if p["principal_type"] == "group"][0]["expires_at"] == Y + "-07-01 00:00:00", already)
for q, frag in ((f"GRANT SELECT (email) ON TABLE sales.dbo.orders TO alice UNTIL '{FUT}'", "column"),
                (f"REVOKE SELECT ON TABLE sales.dbo.orders FROM alice UNTIL '{FUT}'", "until"),
                ("GRANT SELECT ON TABLE sales.dbo.orders TO alice UNTIL '2001-01-01'", "past"),
                ("GRANT SELECT ON TABLE sales.dbo.orders TO alice UNTIL", "date")):
    e = err(run, q)
    check(f"refused: {q[:70]}", e is not None and frag in e.lower(), e)

print("6. REST")
from fastapi.testclient import TestClient
from web.app import app
cl = TestClient(app); H = {"Authorization": f"Bearer {auth.create_access_token(ADMIN)}"}
r = cl.post("/api/catalogs/sales/permissions", headers=H, json={"username": "alice", "permission": "READ", "expires_at": FUT})
lst = cl.get("/api/catalogs/sales/permissions", headers=H).json()["permissions"]
check("the catalog route takes expires_at and lists it", r.status_code == 200 and [p for p in lst if p["username"] == "alice"][0]["expires_at"], (r.status_code, r.text[:200]))
r = cl.post("/api/catalogs/sales/permissions", headers=H, json={"username": "alice", "permission": "READ", "expires_at": "garbage"})
check("...a bad date is 400", r.status_code == 400, (r.status_code, r.text[:200]))
r = cl.post("/api/grants/table/sales.dbo.customers", headers=H, json={"principal": f"user:{alice['id']}", "permission": "SELECT", "expires_at": FUT})
gl = cl.get("/api/grants/table/sales.dbo.customers", headers=H).json()["grants"]
check("the grants route takes expires_at and lists it", r.status_code == 200 and [x for x in gl if x["name"] == "alice"][0]["expires_at"], (r.status_code, r.text[:200]))
r = cl.post("/api/grants/table/sales.dbo.customers", headers=H, json={"principal": f"user:{alice['id']}", "permission": "SELECT", "expires_at": "2001-01-01"})
check("...a past date is 400", r.status_code == 400, (r.status_code, r.text[:200]))

print("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}")
os._exit(1 if FAIL else 0)
