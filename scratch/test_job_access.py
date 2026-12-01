#!/usr/bin/env python3
"""A job belongs to its owner: only the owner and admins see, start, change, cancel or repair it and read its runs. A job without an
owner, and the runs of a deleted job, are for admins. Also through search, lineage, triggers and a reused id. Throwaway warehouse,
in-process API."""
import json, os, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="jobacc_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/opentable", pa.table({"x": [1]}))

from fastapi.testclient import TestClient
from web import auth, lineage, workflow
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
for name, role in (("alice", "user"), ("bob", "user"), ("paula", "power_user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, BOB, PAULA = (client(n) for n in ("admin", "alice", "bob", "paula"))
OTHERS = (("another user", BOB), ("a power user", PAULA))

def job(jid, query="SELECT 'SECRETSQL' AS s", **kw):
    return {"id": jid, "name": f"name_{jid}", "description": "", "enabled": False, "schedule_cron": "",
            "tasks": [{"id": "t1", "name": "t1", "type": "sql", "depends_on": [], "parameters": {"query": query}}], **kw}
def run(c, jid): return c.post(f"/api/jobs/{jid}/run", json={"wait": True, "parameters": {}})
def ids(c): return {j["id"] for j in c.get("/api/jobs").json()["jobs"]}

print("the owner and an admin")
r = ALICE.post("/api/jobs", json=job("alicejob"))
check("a user saves a job and owns it", r.status_code == 200 and r.json()["created_by"] == "alice", r.text)
r = run(ALICE, "alicejob"); rid = r.json().get("run_id")
check("the owner starts it", r.status_code == 200 and r.json()["status"] == "SUCCESS", r.text)
for who, c in (("the owner", ALICE), ("an admin", ADMIN)):
    check(f"{who} sees the job, its runs and a run", "alicejob" in ids(c) and c.get("/api/jobs/alicejob").status_code == 200
          and len(c.get("/api/jobs/alicejob/runs").json()["runs"]) >= 1 and c.get(f"/api/jobs/runs/{rid}").status_code == 200)
r = run(ADMIN, "alicejob")
check("an admin starts it", r.status_code == 200 and r.json()["status"] == "SUCCESS", r.text)
r = ADMIN.post("/api/jobs", json=job("alicejob"))
check("an admin's edit keeps the owner", r.status_code == 200 and r.json()["created_by"] == "alice", r.text)

print("nobody else")
for who, c in OTHERS:
    before = len(workflow.get_job_runs("alicejob", 100))
    check(f"{who} does not see it in the list", "alicejob" not in c.get("/api/jobs").text)
    calls = {"read it": c.get("/api/jobs/alicejob"), "list its runs": c.get("/api/jobs/alicejob/runs"), "read a run": c.get(f"/api/jobs/runs/{rid}"),
             "start it": run(c, "alicejob"), "start it in the background": c.post("/api/jobs/alicejob/run", json={"wait": False}),
             "cancel a run": c.post(f"/api/jobs/runs/{rid}/cancel"), "repair a run": c.post(f"/api/jobs/runs/{rid}/repair"),
             "change it": c.post("/api/jobs", json=job("alicejob", "SELECT 2")), "delete it": c.delete("/api/jobs/alicejob")}
    for label, r in calls.items():
        check(f"{who} cannot {label}: 404 without details", r.status_code == 404 and "SECRETSQL" not in r.text and "name_alicejob" not in r.text, (r.status_code, r.text))
    time.sleep(0.5)
    check(f"{who} started nothing", len(workflow.get_job_runs("alicejob", 100)) == before)
    check("an unknown job looks the same", c.get("/api/jobs/nosuch").json() == c.get("/api/jobs/alicejob").json()
          and c.get("/api/jobs/nosuch/runs").status_code == c.get("/api/jobs/alicejob/runs").status_code
          and c.get("/api/jobs/runs/nosuch").json() == c.get(f"/api/jobs/runs/{rid}").json())
check("the job is unchanged", "SECRETSQL" in json.dumps(workflow.get_job("alicejob")))

print("jobs without an owner, the portal's jobs")
workflow.create_or_update_job(job("ownerless"))
workflow.create_or_update_job(job("portal_x", created_by="system", managed_by="portal"))
sample = workflow.DEFAULT_JOBS[0]["id"]
for jid in ("ownerless", sample, "portal_x"):
    check(f"{jid}: an admin sees it", jid in ids(ADMIN))
    for who, c in (("a user", ALICE), *OTHERS):
        check(f"{jid}: {who} neither sees, starts, takes over nor deletes it", jid not in ids(c) and [c.get(f"/api/jobs/{jid}").status_code, run(c, jid).status_code,
              c.post("/api/jobs", json=job(jid)).status_code, c.delete(f"/api/jobs/{jid}").status_code] == [404] * 4)
check("they are still there, without a new owner", not workflow.get_job("ownerless").get("created_by") and workflow.get_job("portal_x")["created_by"] == "system")
check("the portal's job is still only changed by its dataset", ADMIN.post("/api/jobs", json=job("portal_x")).status_code == 409)

print("search and lineage")
ALICE.post("/api/jobs", json=job("linjob", "CREATE TABLE dbo.lin_out AS SELECT x AS SECRETSQL FROM dbo.opentable"))
find = lambda c, q: json.dumps([x for x in c.get("/api/search", params={"q": q, "limit": 100}).json()["results"] if x["category"] == "jobs"])
VIEWS = {"refresh": lambda c: c.post("/api/lineage/refresh").text, "global": lambda c: c.get("/api/lineage/global").text,
         "table": lambda c: c.get("/api/lineage/table/dbo/opentable").text, "target table": lambda c: c.get("/api/lineage/table/dbo/lin_out").text}
for who, c, sees in (("the owner", ALICE, True), ("an admin", ADMIN, True), ("another user", BOB, False), ("a power user", PAULA, False), ("the owner again", ALICE, True)):
    check(f"search: {who} {'finds' if sees else 'does not find'} the job", ("linjob" in find(c, "name_linjob")) == sees, find(c, "name_linjob"))
    check(f"an empty search: the same for {who}", ("linjob" in find(c, "")) == sees or sees)
    for label, get in VIEWS.items():
        text = get(c)
        check(f"lineage {label}: {who} {'sees' if sees else 'does not see'} the job and its SQL",
              (("linjob" in text) and ("SECRETSQL" in text or label == "table" and "linjob" in text)) if sees else ("linjob" not in text and "SECRETSQL" not in text), text[:200])
    impact = c.get("/api/lineage/node/job:linjob/impact")
    check(f"lineage impact: {who}", impact.status_code == (200 if sees else 404), (impact.status_code, impact.text))
# after the refreshes: those rebuild the volumes
lineage.upsert_node("volume:v1", "v1", "VOLUME")
lineage.upsert_edge("volume:v1", "table:warehouse.dbo.opentable", edge_type="AUTOLOADED_TO", job_id="pipe_1")
for who, c in (("an admin", ADMIN), ("another user", BOB)):
    text = VIEWS["global"](c)
    check(f"tables and pipelines stay in the lineage for {who}", "lin_out" in text and "pipe_1" in text, ("lin_out" in text, "pipe_1" in text))
lineage.upsert_node("file:/landing/only_alice.csv", "/landing/only_alice.csv", "FILE")
lineage.upsert_edge("file:/landing/only_alice.csv", "table:warehouse.dbo.lin_out", edge_type="INGESTS_TO", query_text="SECRETSQL", job_id="linjob")
check("a file only somebody else's job reads is hidden with it", ["only_alice" in VIEWS["global"](c) for c in (ALICE, ADMIN, BOB, PAULA)] == [True, True, False, False])

print("a trigger follows only a job its owner may see")
def after(up): return [{"type": "job", "job_id": up, "on": "completion"}]
for who, c in OTHERS:
    r1, r2 = (c.post("/api/jobs", json=job(f"follow_{up}", triggers=after(up))) for up in ("alicejob", "nosuch"))
    check(f"{who} cannot follow someone else's job, and an unknown one looks the same", r1.status_code == r2.status_code == 400
          and r1.text.replace("alicejob", "") == r2.text.replace("nosuch", ""), (r1.text, r2.text))
check("the owner can", ALICE.post("/api/jobs", json=job("alice_follow", triggers=after("alicejob"), enabled=True)).status_code == 200)
check("an admin can", ADMIN.post("/api/jobs", json=job("admin_follow", triggers=after("alicejob"), enabled=True)).status_code == 200)
BOB.post("/api/jobs", json=job("bobjob"))
r = ADMIN.post("/api/jobs", json=job("bobjob", triggers=after("alicejob")))
check("an admin cannot make bob's job follow it either: it runs as bob", r.status_code == 400, r.text)
workflow.create_or_update_job(job("bob_old", created_by="bob", triggers=after("alicejob"), enabled=True))        # saved before this rule
started = set(workflow.fire_event({"type": "job", "job_id": "alicejob", "status": "SUCCESS"}))
check("only those two start after it, an older trigger of someone else does not", started == {"alice_follow", "admin_follow"}, started)

print("a deleted job")
check("the owner deletes the job", ALICE.delete("/api/jobs/alicejob").status_code == 200)
check("its runs are for admins", [c.get(f"/api/jobs/runs/{rid}").status_code for c in (ALICE, BOB, PAULA, ADMIN)] == [404, 404, 404, 200]
      and [c.get("/api/jobs/alicejob/runs").status_code for c in (BOB, PAULA, ADMIN)] == [404, 404, 200])
check("nobody else cancels or repairs them", [BOB.post(f"/api/jobs/runs/{rid}/{a}").status_code for a in ("cancel", "repair")] == [404, 404])
r = BOB.post("/api/jobs", json=job("alicejob", "SELECT 1"))
check("its id cannot be reused to read them", r.status_code == 409 and workflow.get_job("alicejob") is None, (r.status_code, r.text))
check("a new id is fine", BOB.post("/api/jobs", json=job("bobnew", "SELECT 1")).status_code == 200 and run(BOB, "bobnew").status_code == 200)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
