#!/usr/bin/env python3
"""Sharing a job (docs/superpowers/specs/2026-12-30-share-a-job-design.md): the owner or an admin gives users or groups View or Run.
View = the job, its graph and its runs' statuses, never task logs, error texts or notification targets; Run = also start (as the
OWNER), cancel and repair, with logs and errors; editing, deleting and sharing stay with the owner and admins. Throwaway warehouse,
in-process API."""
import json, os, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="jobshare_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient
from web import auth, groups, lineage, workflow
import web.app as app_module

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c

try:
    for name, role in (("paula", "power_user"), ("vera", "user"), ("ron", "user"), ("gina", "user"), ("olga", "user"), ("pete", "power_user")):
        auth.create_user(name, "userpass1234", name.title(), role=role)
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    ADMIN, PAULA, VERA, RON, GINA, OLGA, PETE = (client(n) for n in ("admin", "paula", "vera", "ron", "gina", "olga", "pete"))
    uid = {n: auth.get_user_by_username(n)["id"] for n in ("vera", "ron", "gina", "olga")}

    JOB = {"id": "pjob", "name": "Nightly load", "description": "", "enabled": False, "schedule_cron": "",
           "notifications": [{"on": ["failure"], "channel": "email", "target": "team-secret@example.com"}],
           "tasks": [{"id": "t1", "name": "load", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 'VISIBLESQL' AS s"}},
                     {"id": "t2", "name": "check", "type": "sql", "depends_on": ["t1"], "parameters": {"query": "SELECT CAST(s AS INTEGER) FROM (SELECT 'LEAK' || 'VALUE' AS s)"}}]}
    r = PAULA.post("/api/jobs", json=JOB)
    check("a power user saves a job with a notification", r.status_code == 200, r.text)
    r = PAULA.post("/api/jobs/pjob/run", json={"wait": True})
    rid = (r.json() or {}).get("run_id")
    check("the owner's run fails at the second task (a value in its error)", r.status_code == 200 and r.json().get("status") == "FAILED"
          and "LEAKVALUE" in json.dumps(workflow.get_run_detail(rid)), r.text[:300])

    print("sharing")
    r = VERA.post("/api/grants/job/pjob", json={"principal": f"user:{uid['vera']}", "permission": "RUN"})
    check("someone without a grant cannot share it", r.status_code == 403, r.status_code)
    r = PAULA.post("/api/grants/job/pjob", json={"principal": f"user:{uid['vera']}", "permission": "VIEW"})
    check("the owner shares View with vera", r.status_code == 200, r.text)
    r = PAULA.post("/api/grants/job/pjob", json={"principal": f"user:{uid['ron']}", "permission": "RUN"})
    check("the owner shares Run with ron", r.status_code == 200, r.text)
    gid = groups.create_group("operators", "", "admin")["id"]
    groups.add_members(gid, [uid["gina"]], "admin")
    r = ADMIN.post("/api/grants/job/pjob", json={"principal": f"group:{gid}", "permission": "RUN"})
    check("an admin shares Run with a group", r.status_code == 200, r.text)
    r = PAULA.post("/api/grants/job/pjob", json={"principal": f"user:{uid['vera']}", "permission": "MANAGE"})
    check("there is no Manage level", r.status_code == 400, r.text)
    r = PAULA.get("/api/grants/job/pjob")
    check("the owner sees who it is shared with", r.status_code == 200 and len(r.json().get("grants", [])) == 3, r.text)
    check("a grantee does not", RON.get("/api/grants/job/pjob").status_code == 403)
    r = RON.post("/api/grants/job/pjob", json={"principal": f"user:{uid['olga']}", "permission": "VIEW"})
    check("a Run grantee cannot share it further", r.status_code == 403, r.status_code)

    print("View: vera")
    jobs = {j["id"]: j for j in VERA.get("/api/jobs").json()["jobs"]}
    check("the job is in vera's list, marked with its access and owner", "pjob" in jobs and jobs["pjob"].get("access") == "view"
          and jobs["pjob"].get("run_as") == "paula", jobs.get("pjob", {}).get("access"))
    r = VERA.get("/api/jobs/pjob")
    body = r.text
    check("vera reads the job and its SQL", r.status_code == 200 and "VISIBLESQL" in body and r.json()["job"].get("access") == "view", r.status_code)
    check("...without the notification targets", "team-secret@example.com" not in body and not r.json()["job"].get("notifications"), body[:300])
    check("...without task logs or errors in its runs", "LEAKVALUE" not in body, body[:300])
    r = VERA.get(f"/api/jobs/runs/{rid}")
    run = r.json()
    check("vera reads a run: statuses and times", r.status_code == 200 and run.get("status") == "FAILED"
          and {t.get("status") for t in run.get("tasks_summary", [])} >= {"SUCCESS", "FAILED"}, run.get("tasks_summary"))
    texts = [(k, t.get(k)) for t in run.get("tasks_detail", []) + run.get("tasks_summary", []) for k in ("output", "output_log", "error") if t.get(k)]
    at = r.text.find("LEAKVALUE")
    check("...no log text, no error text, no notification targets", at < 0 and "team-secret" not in r.text and not texts,
          (r.text[max(0, at - 200):at + 40] if at >= 0 else "", texts[:3]))
    check("...and the run says why", run.get("access") == "view", run.get("access"))
    r = VERA.get("/api/jobs/pjob/runs")
    check("vera lists the runs, cut down the same way", r.status_code == 200 and r.json()["runs"] and "LEAKVALUE" not in r.text, r.text[:300])
    before = len(workflow.get_job_runs("pjob", 100))
    for label, resp in (("start it", VERA.post("/api/jobs/pjob/run", json={"wait": True})),
                        ("start it in the background", VERA.post("/api/jobs/pjob/run", json={"wait": False})),
                        ("repair a run", VERA.post(f"/api/jobs/runs/{rid}/repair")),
                        ("cancel a run", VERA.post(f"/api/jobs/runs/{rid}/cancel")),
                        ("change it", VERA.post("/api/jobs", json={**JOB, "notifications": []})),
                        ("delete it", VERA.delete("/api/jobs/pjob"))):
        check(f"vera cannot {label} (403)", resp.status_code == 403, (resp.status_code, resp.text[:200]))
    time.sleep(0.5)
    check("vera started nothing and changed nothing", len(workflow.get_job_runs("pjob", 100)) == before
          and workflow.get_job("pjob")["notifications"] and workflow.get_job("pjob")["created_by"] == "paula")

    print("Run: ron, and gina through her group")
    for who, c in (("ron", RON), ("gina", GINA)):
        r = c.get(f"/api/jobs/runs/{rid}")
        check(f"{who} reads a run with its logs and errors", r.status_code == 200 and "LEAKVALUE" in r.text and r.json().get("access") == "run", r.text[:200])
        check(f"...still no notification targets", "team-secret" not in r.text and "team-secret" not in c.get("/api/jobs/pjob").text)
    r = RON.post("/api/jobs/pjob/run", json={"wait": True})
    rid2 = (r.json() or {}).get("run_id")
    check("ron starts it", r.status_code == 200 and r.json().get("status") == "FAILED", r.text[:300])
    d = workflow.get_run_detail(rid2) or {}
    check("...it ran as the owner, and the run records who started it",
          json.loads(d.get("trigger_detail") or "{}").get("started_by") == "ron" if isinstance(d.get("trigger_detail"), str) else (d.get("trigger_detail") or {}).get("started_by") == "ron",
          d.get("trigger_detail"))
    r = RON.post(f"/api/jobs/runs/{rid2}/repair")
    check("ron repairs a failed run", r.status_code == 200, r.text[:200])
    time.sleep(2)
    r = GINA.post("/api/jobs/pjob/run", json={"wait": False})
    check("gina starts it in the background", r.status_code == 200, r.text[:200])
    for who, c in (("ron", RON), ("gina", GINA)):
        for label, resp in (("change it", c.post("/api/jobs", json={**JOB, "name": "renamed"})), ("delete it", c.delete("/api/jobs/pjob"))):
            check(f"{who} cannot {label} (403)", resp.status_code == 403, (resp.status_code, resp.text[:200]))
    check("the job is unchanged", workflow.get_job("pjob")["name"] == "Nightly load")
    try:
        from web.governance import store as gstore
        con = gstore.get_db(); rows = con.execute("SELECT action, actor FROM governance_audit WHERE action = 'JOB_RUN_SHARED'").fetchall(); con.close()
        check("a grantee's start is audited JOB_RUN_SHARED", any(r[1] == "ron" for r in rows), rows)
    except Exception as exc:
        check("a grantee's start is audited JOB_RUN_SHARED", False, exc)

    print("nobody else")
    for who, c in (("a user without a grant", OLGA), ("a power user without a grant", PETE)):
        check(f"{who} does not see it", "pjob" not in {j["id"] for j in c.get("/api/jobs").json()["jobs"]}
              and c.get("/api/jobs/pjob").status_code == 404 and c.get(f"/api/jobs/runs/{rid}").status_code == 404
              and c.post("/api/jobs/pjob/run", json={"wait": False}).status_code == 404)

    print("owner and admin unchanged")
    for who, c in (("the owner", PAULA), ("an admin", ADMIN)):
        r = c.get("/api/jobs/pjob")
        check(f"{who} sees everything", r.status_code == 200 and "team-secret@example.com" in r.text and r.json()["job"].get("access") == "manage", r.text[:200])
    r = PAULA.post("/api/jobs", json={**JOB, "name": "Nightly load 2"})
    check("the owner still edits it", r.status_code == 200 and r.json()["name"] == "Nightly load 2", r.text[:200])

    print("search, lineage, triggers")
    try:
        from web import search
        r = VERA.get("/api/search", params={"q": "Nightly"})
        check("search finds it for a View grantee", r.status_code == 200 and "pjob" in r.text, r.text[:300])
        r = OLGA.get("/api/search", params={"q": "Nightly"})
        check("...not for someone else", r.status_code == 200 and "pjob" not in r.text, r.text[:300])
    except Exception as exc:
        check("search", False, exc)
    VJOB = {"id": "vfollow", "name": "follower", "enabled": True, "schedule_cron": "", "triggers": [{"type": "job", "job_id": "pjob", "on": "success"}],
            "tasks": [{"id": "a", "name": "a", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1"}}]}
    r = VERA.post("/api/jobs", json=VJOB)
    check("a View grantee's job may start after the shared job", r.status_code == 200, r.text[:200])
    r = OLGA.post("/api/jobs", json={**VJOB, "id": "ofollow"})
    check("...someone else's may not", r.status_code == 400, r.text[:200])

    print("expiry, revoke, external accounts, managed jobs, deletion")
    r = PAULA.post("/api/grants/job/pjob", json={"principal": f"user:{uid['olga']}", "permission": "VIEW", "expires_at": "2000-01-01"})
    check("a grant cannot end in the past", r.status_code == 400, r.text[:200])
    r = PAULA.delete("/api/grants/job/pjob", params={"principal": f"user:{uid['vera']}"})
    check("the owner revokes vera's grant", r.status_code == 200, r.text[:200])
    check("...and vera no longer sees it", VERA.get("/api/jobs/pjob").status_code == 404)
    auth.create_user("supplier1", "userpass1234", "Supplier", role="external")
    sup = auth.get_user_by_username("supplier1")["id"]
    r = PAULA.post("/api/grants/job/pjob", json={"principal": f"user:{sup}", "permission": "VIEW"})
    check("a supplier account cannot be given a job", r.status_code == 400, r.text[:200])
    r = ADMIN.post("/api/grants/job/nosuchjob", json={"principal": f"user:{uid['olga']}", "permission": "VIEW"})
    check("an unknown job cannot be shared", r.status_code in (403, 404), r.status_code)
    mj = {"id": "managedjob", "name": "m", "enabled": False, "schedule_cron": "", "managed_by": "mview", "created_by": "system",
          "tasks": [{"id": "a", "name": "a", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1"}}]}
    jobs_all = workflow.load_jobs(); jobs_all.append(mj); workflow.save_jobs(jobs_all)
    r = ADMIN.post("/api/grants/job/managedjob", json={"principal": f"user:{uid['olga']}", "permission": "VIEW"})
    check("a managed job (portal build, self-refreshing view) takes no grants", r.status_code in (400, 403), r.text[:200])
    r = PAULA.delete("/api/jobs/pjob")
    check("the owner deletes the job", r.status_code == 200, r.text[:200])
    check("...and its grants are gone", not [g for g in groups.list_grants("job", "pjob")] if hasattr(groups, "list_grants") else
          groups.permission_of(auth.get_user_by_username("ron"), "job", "pjob") is None)
    r = PAULA.post("/api/jobs", json=JOB)
    check("the owner cannot reuse the id (its runs are left; as before)", r.status_code == 409, r.text[:200])
    r = ADMIN.post("/api/jobs", json=JOB)
    check("a new job with the same id (by an admin) gives ron nothing", r.status_code == 200 and RON.get("/api/jobs/pjob").status_code == 404, r.text[:200])
except BaseException:
    import traceback
    traceback.print_exc()
    FAIL.append("the test raised")

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
