#!/usr/bin/env python3
"""Access rules of table details / preview / restore / diff / version preview, query history entries and their profiles, and experiment creation, against a
throwaway WAREHOUSE_DIR with real Delta tables. Restore needs WRITE on the table and stays inside its catalog; a history entry follows
the rule of the history list (a `user` sees their own); opening a profile never runs a statement that changes data, checks the catalogs
of whoever asks, and is stored only for the entry's own user; names always come from the session, never from the request."""
import os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="histacc_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", "catalogs/private/dbo", "catalogs/mine/dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "IP_ALLOWLIST_OVERRIDE", "TRUSTED_PROXIES", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import DeltaTable, write_deltalake
def table(path):
    """A Delta table with two versions (0: one row, 1: two rows)."""
    write_deltalake(path, pa.table({"v": ["SECRET-OLD"]})); write_deltalake(path, pa.table({"v": ["SECRET-NEW"]}), mode="append")
    return path
PUBLIC, PRIVATE, GRANTED = table(f"{WH}/dbo/people"), table(f"{WH}/catalogs/private/dbo/t"), table(f"{WH}/catalogs/private/dbo/granted")
OUTSIDE, HIDDEN = table(f"{TMP}/outside"), table(f"{WH}/.metadata/hidden")
table(f"{WH}/catalogs/mine/dbo/own"); ONLY_DEFAULT = table(f"{WH}/dbo/only_default")
version = lambda p: DeltaTable(p).version()

from fastapi.testclient import TestClient
from web import audit, auth, groups, permissions
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:350]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
for name, role in (("alice", "user"), ("bob", "user"), ("all", "user"), ("paula", "power_user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, BOB, ALL, PAULA = (client(n) for n in ("admin", "alice", "bob", "all", "paula"))
for cid in ("private", "mine"):
    assert ADMIN.post("/api/catalogs", json={"name": cid.title(), "id": cid}).status_code == 200
def restore(c, schema, tbl, catalog="warehouse", v=0, **kw):
    return c.post(f"/api/table/{schema}/{tbl}/restore", json={"target_version": v, "catalog": catalog}, **kw)

print("restoring a table")
for c, who in ((BOB, "a user"), (PAULA, "a power user")):
    r = restore(c, "dbo", "t", "private")
    check(f"{who} without access to the catalog is refused", r.status_code == 403 and version(PRIVATE) == 1, (r.status_code, r.text, version(PRIVATE)))
groups.grant("table", "private.dbo.granted", "user:bob", "SELECT", "admin")
check("SELECT on the table is not enough", restore(BOB, "dbo", "granted", "private").status_code == 403 and version(GRANTED) == 1, version(GRANTED))
groups.grant("table", "private.dbo.granted", "user:bob", "MODIFY", "admin")
r = restore(BOB, "dbo", "granted", "private")
check("MODIFY on the table is", r.status_code == 200 and version(GRANTED) == 2, r.text)
permissions.grant_catalog_permission("mine", auth.get_user_by_username("bob")["id"], "WRITE", auth.get_user_by_username("admin"))
for label, (schema, tbl, cat, path) in {
        "outside the warehouse": ("%2e%2e", "outside", "warehouse", OUTSIDE), "in a hidden folder": (".metadata", "hidden", "warehouse", HIDDEN)}.items():
    before = version(path)
    r = restore(BOB, schema, tbl, cat)
    check(f"a table {label} cannot be restored", r.status_code in (400, 404) and version(path) == before, (r.status_code, r.text, version(path)))
    for kind, url in (("diff", f"/api/table/{schema}/{tbl}/diff?v1=0&v2=1"), ("preview", f"/api/table/{schema}/{tbl}/version/0/preview")):
        r = BOB.get(url)
        check(f"nor read with the version {kind}", r.status_code in (400, 404) and "SECRET" not in r.text, (r.status_code, r.text))
os.symlink(PRIVATE, f"{WH}/dbo/linked"); before = version(PRIVATE)
r = restore(BOB, "dbo", "linked")
check("a link to a table elsewhere is not followed", r.status_code == 404 and version(PRIVATE) == before, (r.status_code, r.text))
r = BOB.get("/api/table/dbo/linked/version/0/preview")
check("nor read through", r.status_code == 404 and "SECRET" not in r.text, (r.status_code, r.text))
r = restore(BOB, "dbo", "only_default", "mine")
check("a table missing in the named catalog is not replaced by one of the default catalog", r.status_code == 404 and version(ONLY_DEFAULT) == 1, (r.status_code, r.text))
check("an unknown catalog is refused", restore(ADMIN, "dbo", "only_default", "nope").status_code == 404 and version(ONLY_DEFAULT) == 1, version(ONLY_DEFAULT))
check("the portal catalog is refused, for an admin too", restore(ADMIN, "dbo", "only_default", "portal").status_code == 403 and version(ONLY_DEFAULT) == 1)
check("a catalog the user may write to works", restore(BOB, "dbo", "own", "mine").status_code == 200)
r = restore(BOB, "dbo", "people", headers={"X-User": "admin"})
check("the default catalog stays open to internal users (they may change its tables)", r.status_code == 200 and version(PUBLIC) == 2, r.text)
row = next(x for x in audit.get_query_history(search="RESTORE TABLE people")["history"])
check("the history names who really restored it", row["user"] == "bob", row["user"])
r = restore(ADMIN, "dbo", "t", "private")
check("an admin restores any other table", r.status_code == 200 and version(PRIVATE) == 2, r.text)
check("diff and preview still work", BOB.get("/api/table/dbo/people/diff?v1=0&v2=1").status_code == 200
      and BOB.get("/api/table/dbo/people/version/1/preview").status_code == 200)
real = app_module.get_catalog
app_module.get_catalog = lambda cid: {**real(cid), "read_only": True} if cid == "mine" else real(cid)
check("a read-only catalog is refused", restore(ADMIN, "dbo", "own", "mine", v=1).status_code == 403)
app_module.get_catalog = real

print("table details and preview")
for label, url in (("details", "/api/table/dbo/t"), ("preview", "/api/table/dbo/t/preview")):
    r = BOB.get(url)
    check(f"{label}: without a catalog in the request, a table in a catalog bob cannot read is 404", r.status_code == 404 and "SECRET" not in r.text, (r.status_code, r.text))
    r = BOB.get(url.replace("dbo/t", "dbo/granted"))
    check(f"{label}: one he has a grant on is found", r.status_code == 200, (r.status_code, r.text))
    check(f"{label}: an admin finds it", ADMIN.get(url).status_code == 200)
    check(f"{label}: a table of the default catalog opens with and without its name", all(BOB.get(url.replace("dbo/t", "dbo/people") + q).status_code == 200 for q in ("", "?catalog=warehouse")))
    for what, names in (("outside the warehouse", "%2e%2e/outside"), ("in a hidden folder", ".metadata/hidden"), ("with a quote in its name", "dbo/a%27b"), ("that is a link", "dbo/linked")):
        for q in ("", "?catalog=warehouse"):
            r = BOB.get(url.replace("dbo/t", names) + q)
            check(f"{label}: a table {what} is refused ({q or 'no catalog'})", r.status_code in (400, 404) and "SECRET" not in r.text, (r.status_code, r.text))

print("history entries")
def entry(user, sql="SELECT 1 AS v", **kw): return audit.log_query(query_text=sql, duration_ms=1, user=user, **kw)
secret = entry("admin", "SELECT 'SECRET-LITERAL'", profile_json='{"plan": "SECRET-PLAN"}')
own = entry("bob")
for c, who in ((BOB, "another user"), (ALL, "a user called `all`")):
    for url in (f"/api/history/{secret}", f"/api/history/{secret}/profile"):
        r = c.get(url)
        check(f"{who}: {url.rsplit('/', 1)[-1] if url.endswith('profile') else 'entry'} of an admin is 404, like an unknown one",
              r.status_code == 404 and r.text == c.get(url.replace(secret, "q_nope")).text and "SECRET" not in r.text, (r.status_code, r.text))
    check(f"{who}: it is not in the list", "SECRET" not in c.get("/api/history?limit=100").text and "SECRET" not in c.get("/api/history?limit=100&user=admin").text)
check("their own entry opens", BOB.get(f"/api/history/{own}").status_code == 200)
check("power users and admins open every entry, as in the list", all(x.get(f"/api/history/{own}").status_code == 200 for x in (PAULA, ADMIN))
      and PAULA.get(f"/api/history/{secret}").status_code == 200)

print("profiles")
stored = lambda q: audit.get_query_by_id(q)["profile_json"]
check("a stored profile is for its own user", "SECRET-PLAN" in ADMIN.get(f"/api/history/{secret}/profile").text)
r = PAULA.get(f"/api/history/{secret}/profile")
check("someone else gets one made with their own rights, the stored one stays", "SECRET-PLAN" not in r.text and r.json().get("profile") and "SECRET-PLAN" in stored(secret), r.text)
r = BOB.get(f"/api/history/{own}/profile")
check("one's own query is profiled and the profile kept", r.json().get("success") and stored(own), r.text)
foreign = entry("bob")
r = ADMIN.get(f"/api/history/{foreign}/profile")
check("a profile made with an admin's rights is not kept for the user", r.json().get("success") and not stored(foreign), (r.text[:100], stored(foreign)))
for who, c in (("bob", BOB), ("paula", PAULA)):
    q = entry(who, "SELECT count(*) AS n FROM private.dbo.t")
    r = c.get(f"/api/history/{q}/profile")
    check(f"a query on a catalog {who} cannot read is not run", r.json().get("success") is False and "Access denied" in str(r.json().get("error")) and not stored(q), r.text)
out = os.path.join(TMP, "written.csv")
for label, sql in (("a COPY", f"COPY (SELECT 1 AS v) TO '{out}'"), ("a second statement", f"SELECT 1; COPY (SELECT 1 AS v) TO '{out}'")):
    for who, c in (("their author", BOB), ("an admin", ADMIN)):
        if os.path.exists(out): os.remove(out)
        r = c.get(f"/api/history/{entry('bob', sql)}/profile")
        check(f"{label} in an entry is not run again when {who} opens the profile", r.json().get("success") is False and not os.path.exists(out), (r.text[:200], os.path.exists(out)))

print("names come from the session")
from web import experiments
experiments.init_experiments_db()
r = BOB.post("/api/history/log", json={"query_text": "SELECT 'FORGED'", "duration_ms": 1, "user": "admin"}, headers={"X-User": "admin"})
rec = audit.get_query_by_id(r.json()["query_id"])
check("a logged query belongs to whoever logged it", rec["user"] == "bob", rec["user"])
for label, url in (("/api/experiments", "/api/experiments"), ("the MLflow route", "/api/2.0/mlflow/experiments/create")):
    r = BOB.post(url, json={"name": f"exp of bob {label}", "user_id": "admin"}, headers={"X-User": "admin"})
    exp = next((e for e in BOB.get("/api/experiments").json()["experiments"] if e["name"] == f"exp of bob {label}"), {})
    check(f"{label}: an experiment belongs to its creator", r.status_code == 200 and exp.get("user_id") == "bob", (r.text, exp))
r = BOB.post("/api/2.0/mlflow/runs/create", json={"experiment_id": exp.get("experiment_id"), "user_id": "admin"}, headers={"X-User": "admin"})
exp_db = experiments.get_exp_db
with exp_db() as c: users = [x[0] for x in c.execute("SELECT user_id FROM runs WHERE experiment_id = ?", (exp.get("experiment_id"),))]
check("a run belongs to its creator", users == ["bob"], (r.text[:200], users))

print("a table in an S3 mount is opened with that mount's own credentials")
from unittest import mock
from web import mounts, time_travel
S3 = [{"id": f"m_{n}", "name": n, "type": "s3", "catalog_name": n, "enabled": True, "read_only": False,
       "config": {"endpoint": f"http://{n}.invalid", "bucket": b, "key_id": f"key-{n}", "secret": f"secret-{n}"}}
      for n, b in (("first", "shared"), ("second", "shared"), ("third", "other"))]
opened = []
def fake_table(uri, version=None, storage_options=None):
    opened.append((uri, (storage_options or {}).get("AWS_ACCESS_KEY_ID"), (storage_options or {}).get("AWS_ENDPOINT_URL")))
    raise RuntimeError("opened")
with mock.patch.object(mounts, "load_mounts", lambda: S3), mock.patch.object(time_travel, "DeltaTable", fake_table):
    for cat, bucket in (("second", "shared"), ("third", "other"), ("first", "shared")):
        for what, call in {"a preview": lambda: ADMIN.get("/api/table/dbo/t/version/0/preview", params={"catalog": cat}),
                           "a comparison": lambda: ADMIN.get("/api/table/dbo/t/diff", params={"v1": 0, "v2": 1, "catalog": cat}),
                           "a restore": lambda: ADMIN.post("/api/table/dbo/t/restore", json={"target_version": 0, "catalog": cat})}.items():
            opened.clear(); r = call()
            check(f"{what} in catalog '{cat}'", opened == [(f"s3://{bucket}/dbo/t", f"key-{cat}", f"http://{cat}.invalid")], (r.status_code, r.text[:120], opened))
    opened.clear()
    try: time_travel.get_delta_table("s3://elsewhere/dbo/t", catalog="first")
    except Exception: pass
    check("another bucket is not opened with them", opened == [], opened)

print(f"\n{len(FAIL)} FAILED: {FAIL}" if FAIL else "\nAll checks passed.")
sys.stdout.flush()
os._exit(1 if FAIL else 0)
