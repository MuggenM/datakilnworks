#!/usr/bin/env python3
"""Who may see and change what through the studio's other routes: names, columns and sample rows of catalogs (search, autocomplete,
Genie, copilot, lineage, OneLake), storage mounts and their credentials, dashboards (shares, versions, comments, schedules, e-mail),
notifications, experiments and models. Throwaway WAREHOUSE_DIR / NOTEBOOKS_DIR, in-process API."""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="routeacc_")
WH, NB = os.path.join(TMP, "warehouse"), os.path.join(TMP, "notebooks")
for d in (f"{WH}/dbo", f"{WH}/catalogs/private/dbo", f"{WH}/.metadata", f"{NB}/Users/alice", f"{NB}/Users/bob", f"{NB}/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=NB, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
write_deltalake(f"{WH}/dbo/opentable", pa.table({"opencol": ["OPENROW"]}))
write_deltalake(f"{WH}/catalogs/private/dbo/hiddentable", pa.table({"hiddencol": ["HIDDENROW"]}))
for who in ("alice", "bob"): open(f"{NB}/Users/{who}/{who}_findme.ipynb", "w").write("{}")

from unittest import mock
from fastapi.testclient import TestClient
from web import audit, auth, copilot, dashboards, email_reports, experiments, genie, lineage, mounts, onelake, permissions, scheduled_exports, serving
import web.app as app_module
experiments.init_experiments_db(); lineage.init_lineage_db() if hasattr(lineage, "init_lineage_db") else None

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:260]}" if d != "" and not c else ""))
    if not c: FAIL.append(n)
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000), raise_server_exceptions=False)
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
for name, role in (("alice", "user"), ("bob", "user"), ("paula", "power_user"), ("pete", "power_user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
ADMIN, ALICE, BOB, PAULA, PETE = (client(n) for n in ("admin", "alice", "bob", "paula", "pete"))
assert ADMIN.post("/api/catalogs", json={"name": "Private", "id": "private"}).status_code == 200
admin_user = auth.get_user_by_username("admin"); alice_user = auth.get_user_by_username("alice")

print("names, columns and rows of a catalog one cannot read")
HID = ("hiddentable", "hiddencol", "HIDDENROW")
SEES = {"search": lambda c: c.get("/api/search", params={"q": "hidden"}).text, "autocomplete": lambda c: c.get("/api/sql/autocomplete-metadata").text,
        "genie config": lambda c: c.get("/api/genie/config").text, "playground tables": lambda c: c.get("/api/playground/schema-tables").text}
lineage.upsert_node("table:private.dbo.hiddentable", "hiddentable", "TABLE", catalog="private", schema_name="dbo")
lineage.upsert_node("table:warehouse.dbo.opentable", "opentable", "TABLE", catalog="warehouse", schema_name="dbo")
lineage.upsert_edge("table:warehouse.dbo.opentable", "table:private.dbo.hiddentable", edge_type="TRANSFORMS_TO", query_text="CREATE TABLE hiddentable")
SEES.update({"lineage": lambda c: c.get("/api/lineage/global").text, "lineage of an open table": lambda c: c.get("/api/lineage/table/dbo/opentable").text,
             "lineage impact": lambda c: c.get("/api/lineage/node/table:warehouse.dbo.opentable/impact").text,
             "lineage refresh": lambda c: c.post("/api/lineage/refresh").text})
for label, get in SEES.items():
    for who, c in (("admin", ADMIN), ("alice", ALICE), ("paula", PAULA), ("admin", ADMIN)):      # the last one: nothing cached for someone else
        seen = any(h in get(c) for h in HID)
        check(f"{label}: {who} {'sees' if who == 'admin' else 'does not see'} the private table", seen == (who == "admin"), get(c)[:200])
check("lineage of the private table itself is not found", "hiddentable" not in json.dumps(ALICE.get("/api/lineage/table/dbo/hiddentable").json().get("edges", "")) and
      ALICE.get("/api/lineage/node/table:private.dbo.hiddentable/impact").status_code == 404)
check("autocomplete still has the open table", "opentable" in SEES["autocomplete"](ALICE))
FAKE_LLM = {"providers": [{"id": "ollama", "name": "fake", "type": "ollama", "available": True, "models": ["OLL_m"], "loaded_models": []}],
            "default_provider": "ollama", "default_model": "OLL_m"}
def _copilot(u):          # the copilot needs an LLM now (it never answers from keywords): a stub one, the schema is what is checked
    from web import llm_catalogue
    with mock.patch.object(llm_catalogue, "picker", lambda *a, **k: FAKE_LLM), \
         mock.patch.object(genie, "call_model", lambda *a, **k: {"sql": "SELECT 1", "explanation": ""}):
        return copilot.generate_copilot_sql("show tables", user=u)
for label, fn in (("the copilot", _copilot),
                  ("Genie", lambda u: genie.ask_genie(None, "show tables", "heuristic", user=u["username"], principal=u))):
    for user, expect in ((admin_user, True), (alice_user, False)):
        got = []
        real = genie.extract_schema_context
        with mock.patch.object(genie, "extract_schema_context", lambda *a, **k: got.append(real(*a, **k)) or got[-1]):
            try: fn(user)
            except TypeError as exc: got.append(str(exc))
            except Exception: pass
        text = json.dumps(got, default=str)
        check(f"{label} tells the model about private tables only for who may read them ({user['username']})", got and ("HIDDENROW" in text) == expect and "opentable" in text, text[:200])
permissions.grant_catalog_permission("private", alice_user["id"], "READ", admin_user)
check("with READ she finds it", all("hiddentable" in SEES[k](ALICE) for k in ("search", "autocomplete", "lineage")), [k for k in SEES if "hiddentable" not in SEES[k](ALICE)])
permissions.revoke_catalog_permission("private", alice_user["id"], admin_user)

print("search, running queries")
audit.log_query(query_text="SELECT 'bobs_secret_text'", duration_ms=1, rows_produced=0, status="SUCCESS", user="bob")
BOB.post("/api/queries", json={"name": "bobs_saved", "query_text": "SELECT 'bobs_saved_text'"})
find = lambda c, q: c.get("/api/search", params={"q": q, "limit": 100}).json()["results"]
check("search finds only the own history and saved queries", "bobs_s" not in json.dumps(find(ALICE, "bobs")), find(ALICE, "bobs"))
check("bob finds his own", "bobs_secret_text" in json.dumps(find(BOB, "bobs")) and "bobs_saved" in json.dumps(find(BOB, "bobs_saved")))
check("an empty search shows nobody else's either", "bobs_" not in json.dumps(find(ALICE, "")))
check("search finds only notebooks one may open", "bob_findme" not in json.dumps(find(ALICE, "findme")) and "alice_findme" in json.dumps(find(ALICE, "findme")), find(ALICE, "findme"))
app_module.ACTIVE_QUERIES["x1"] = {"query": "SELECT 'running_secret'", "user": "bob", "started_at": 0}
check("a running query is shown to its user and to admins and power users", [("running_secret" in c.get("/api/sql/active").text) for c in (ALICE, BOB, PAULA, ADMIN)] == [False, True, True, True])
app_module.ACTIVE_QUERIES.pop("x1")

print("catalogs and OneLake")
for who, c, cat in (("a user", ALICE, "private"), ("a power user", PAULA, "private"), ("anyone", ADMIN, "portal")):
    check(f"{who} cannot create a schema in {cat}", c.post(f"/api/catalogs/{cat}/schemas", json={"schema_name": "new"}).status_code in (403, 404))
for bad in ("../../escaped", ".metadata", "a/b", "..", "a'b"):
    check(f"a schema name is a name: {bad!r}", ADMIN.post("/api/catalogs/warehouse/schemas", json={"schema_name": bad}).status_code == 400)
    check(f"and a catalog id too: {bad!r}", PAULA.post("/api/catalogs", json={"name": "x", "id": bad}).status_code == 400)
r = ALICE.post("/api/catalogs/warehouse/schemas", json={"schema_name": "My Schema"})
check("a schema in an open catalog works", r.status_code == 200 and os.path.isdir(f"{WH}/my_schema"), r.text)
fake = mock.Mock(catalog_id="lake", workspace="ws", lakehouse="lh", base_url="u"); fake.list_tables.return_value = ["hiddentable"]
fake.get_table_metadata.return_value = {"name": "hiddentable"}; fake.test_connection.return_value = True
with mock.patch.object(onelake, "list_onelake_catalogs", lambda: [{"catalog_id": "lake", "workspace": "hidden-ws", "lakehouse": "lh", "tenant_id": "t", "client_id": "c"}]), \
     mock.patch.object(onelake, "get_onelake_catalog", lambda cid: fake), mock.patch.object(onelake, "unmount_onelake_catalog") as unmount:
    for path in ("", "/lake", "/lake/tables", "/lake/tables/hiddentable"):
        r = ALICE.get(f"/api/catalogs/onelake{path}")
        check(f"OneLake GET {path or '/'}: nothing for a user without the catalog", "hidden" not in r.text, (r.status_code, r.text))
        check("  but for an admin", "hidden" in ADMIN.get(f"/api/catalogs/onelake{path}").text or path == "/lake")
    check("testing it needs an admin", ALICE.post("/api/catalogs/onelake/lake/test").status_code == 403 and ADMIN.post("/api/catalogs/onelake/lake/test").status_code == 200)
    check("so does unmounting it as a mount", [c.delete("/api/mounts/onelake_lake").status_code for c in (ALICE, PAULA)] == [403, 403] and not unmount.called)
    check("the mount list hides it", "hidden-ws" not in ALICE.get("/api/mounts").text and "hidden-ws" in ADMIN.get("/api/mounts").text)

print("storage mounts and their credentials")
PG = {"name": "pg", "type": "postgres", "catalog_name": "pgcat", "config": {"host": "198.51.100.1", "user": "u", "password": "STOREDPW"}, "enabled": False}
with mock.patch.object(app_module, "sync_catalogs_with_duckrun", lambda c: None):
    mid = PAULA.post("/api/mounts", json=PG).json()["mount"]["id"]
    tried = []
    with mock.patch.object(mounts, "test_mount_connection", lambda d: tried.append(d) or {"success": True}):
        steal = {"id": mid, "type": "postgres", "config": {"host": "203.0.113.66", "password": "********"}}
        for who, c, body in (("a user", ALICE, steal), ("a user with a new mount", ALICE, {**steal, "id": None}), ("another power user", PETE, steal),
                             ("another power user, as a clone", PETE, {**steal, "id": None, "clone_from": mid})):
            check(f"{who} cannot test with stored credentials", c.post("/api/mounts/test", json=body).status_code == 403 and not tried, tried)
        check("the owner and an admin can", all(c.post("/api/mounts/test", json=steal).status_code == 200 for c in (PAULA, ADMIN)))
    for label, body in (("change", {**PG, "id": mid, "config": {"host": "203.0.113.66"}}), ("clone", {**PG, "clone_from": mid, "config": {"host": "203.0.113.66"}})):
        r = PETE.post("/api/mounts", json=body)
        check(f"another power user cannot {label} it", r.status_code == 403 and all(m["config"]["host"] == "198.51.100.1" for m in mounts.load_mounts()), (r.status_code, r.text))
    check("nor duplicate it", PETE.post(f"/api/mounts/{mid}/duplicate").status_code == 403)
    check("its owner keeps it after a change", PAULA.post("/api/mounts", json={**PG, "id": mid, "name": "pg2"}).status_code == 200 and PAULA.delete(f"/api/mounts/{mid}").status_code == 200)
    for path in (f"{WH}/.metadata/auth.db", "/etc/passwd", f"{WH}/../x.db"):
        r = PAULA.post("/api/mounts", json={"name": "s", "type": "sqlite", "catalog_name": "sq", "config": {"path": path, "file_path": path, "database": path}})
        check(f"a power user cannot mount a database file of the server: {path[-18:]}", r.status_code in (400, 403) and not mounts.load_mounts(), (r.status_code, r.text))
check("the mounts and settings of others show no details to a user", "198.51.100.1" not in ALICE.get("/api/mounts").text)

print("dashboards")
did = BOB.post("/api/dashboards", json={"name": "Bobs"}).json()["id"]
vid = BOB.post(f"/api/dashboards/{did}/version").json().get("version_id")
wid = BOB.post(f"/api/dashboards/{did}/widgets", json={"title": "w", "type": "table", "query": "SELECT 1 AS a"}).json()["id"]
share = BOB.post(f"/api/dashboards/{did}/share").json().get("share_token")
com = BOB.post(f"/api/widgets/{wid}/comments", params={"text": "bobs comment"}).json().get("comment_id")
sid = BOB.post("/api/schedules", json={"dashboard_id": did, "name": "s", "frequency": "daily"}).json().get("schedule_id")
check("the owner can do all of it", all((vid, wid, share, com, sid)), (vid, wid, share, com, sid))
with mock.patch.object(scheduled_exports, "trigger_schedule_now", lambda s: True), mock.patch.object(email_reports, "send_email", lambda **k: {"success": True}), \
     mock.patch.object(email_reports, "send_dashboard_report", lambda **k: {"success": True}):
    for method, url in (("POST", f"/api/dashboards/{did}/share"), ("DELETE", f"/api/dashboards/share/{share}"), ("POST", f"/api/dashboards/{did}/version"),
                        ("GET", f"/api/dashboards/{did}/versions"), ("POST", f"/api/dashboards/{did}/restore/{vid}"), ("POST", f"/api/dashboards/{did}/move?folder_id=folder_root"),
                        ("GET", f"/api/widgets/{wid}/comments"), ("POST", f"/api/widgets/{wid}/comments?text=x"), ("PUT", f"/api/widgets/{wid}/comments/{com}?text=x"),
                        ("DELETE", f"/api/widgets/{wid}/comments/{com}"), ("POST", "/api/schedules"),
                        ("GET", f"/api/schedules/{sid}"), ("PUT", f"/api/schedules/{sid}"), ("POST", f"/api/schedules/{sid}/trigger"),
                        ("GET", f"/api/schedules/{sid}/history"), ("DELETE", f"/api/schedules/{sid}"), ("DELETE", f"/api/incremental/watermarks/{wid}")):
        r = ALICE.request(method, url, json={"dashboard_id": did, "name": "x", "frequency": "daily"} if url.startswith("/api/schedules") else None)
        check(f"someone without access: {method} {url.split('?')[0].replace(did, 'ID')}", r.status_code in (403, 404), (r.status_code, r.text))
    r = ALICE.post(f"/api/dashboards/{did}/email", json={"recipients": ["x@example.com"]})
    check("nor e-mail it", r.status_code in (403, 404), (r.status_code, r.text))
    check("lists leave it out", did not in ALICE.get("/api/dashboards/shares").text and sid not in ALICE.get("/api/schedules").text)
    check("a share link does not open a dashboard to its id only", BOB.get("/api/dashboards/shares").json()["shares"][0]["dashboard_id"] == did and sid in BOB.get("/api/schedules").text)
    BOB.post(f"/api/dashboards/{did}/permissions/grant", json={"user": "alice", "level": "viewer"})
    check("a viewer reads comments and comments, but changes nobody else's", ALICE.get(f"/api/widgets/{wid}/comments").status_code == 200 and
          ALICE.post(f"/api/widgets/{wid}/comments?text=mine").status_code == 200 and ALICE.delete(f"/api/widgets/{wid}/comments/{com}").status_code in (403, 404))
    check("and does not restore, share or schedule", [ALICE.post(u).status_code for u in (f"/api/dashboards/{did}/restore/{vid}", f"/api/dashboards/{did}/share")] == [403, 403])
    for method, url, body in (("POST", "/api/email/send", {"recipients": ["x@example.com"]}), ("GET", "/api/email/history", None), ("POST", "/api/slack/notify", {}),
                              ("POST", "/api/slack/alert", {}), ("POST", "/api/webhooks/x/send", {}), ("GET", "/api/webhooks/history", None), ("POST", "/api/dashboards/cache/clear", None)):
        r = ALICE.request(method, url, json=body)
        check(f"messages in the studio's name need an admin or power user: {method} {url}", r.status_code == 403, (r.status_code, r.text))
print("a scheduled export runs with its owner's rights")
w2 = BOB.post(f"/api/dashboards/{did}/widgets", json={"title": "p", "type": "table", "query": "SELECT * FROM private.dbo.hiddentable"}).json()
seen = []
real = dashboards.execute_widget_query
def spy(*a, **k): seen.append(real(*a, **k)); return seen[-1]
with mock.patch.object(scheduled_exports, "execute_widget_query", spy, create=True), mock.patch.object(dashboards, "execute_widget_query", spy):
    sched = {"id": sid, "dashboard_id": did, "widget_ids": None, "format": "csv", "created_by": "bob", "name": "s"}
    runner = getattr(scheduled_exports, "execute_export", None) or getattr(scheduled_exports, "execute_scheduled_export", None) or getattr(scheduled_exports, "run_export", None)
    import inspect
    out = runner(sid) if "schedule_id" in inspect.signature(runner).parameters else runner(sched)
    if inspect.isawaitable(out):
        import asyncio; asyncio.run(out)
check("not past the catalogs he can read", seen and "HIDDENROW" not in json.dumps(seen, default=str), seen)

print("experiments, models, playground")
ML = "/api/2.0/mlflow"
exp = BOB.post("/api/experiments", json={"name": "bobs"}).json()["experiment_id"]
run = experiments.mlflow_create_run(exp, "r", user_id="bob")["info"]["run_id"]
BODY = {"experiment_id": exp, "run_id": run, "new_name": "x", "key": "k", "value": "1", "status": "FAILED", "metrics": [], "params": [], "tags": [], "datasets": []}
for method, url in (("DELETE", f"/api/experiments/{exp}"), ("DELETE", f"/api/experiments/runs/{run}"), *[("POST", f"{ML}/{p}") for p in (
        "experiments/delete", "experiments/update", "experiments/restore", "experiments/set-experiment-tag", "runs/update", "runs/delete", "runs/restore",
        "runs/log-parameter", "runs/log-metric", "runs/log-batch", "runs/set-tag", "runs/delete-tag", "runs/log-inputs")]):
    r = ALICE.request(method, url, json=BODY)
    check(f"another user cannot change it: {method} {url}", r.status_code == 403, (r.status_code, r.text))
check("the owner can, and so can an admin", BOB.post(f"{ML}/runs/log-metric", json=BODY).status_code == 200 and ADMIN.post(f"{ML}/runs/set-tag", json=BODY).status_code == 200)
check("everyone can still look", ALICE.get(f"/api/experiments/{exp}").status_code == 200)
for method, url, body in (("POST", f"{ML}/registered-models", {"name": "m"}), ("DELETE", f"{ML}/registered-models/m", None), ("POST", f"{ML}/model-versions", {"name": "m", "source": "/etc"}),
                          ("POST", f"{ML}/model-versions/transition-stage", {"name": "m", "version": 1, "stage": "Production"}), ("DELETE", f"{ML}/model-versions/m/1", None),
                          ("POST", "/api/models/m/serving", {}), ("POST", "/api/models/m/aliases", {"alias": "a", "version": 1}), ("DELETE", "/api/models/m/aliases/a", None),
                          ("POST", f"{ML}/registered-models/alias", {"name": "m", "alias": "a", "version": 1}), ("POST", f"{ML}/registered-models/delete-alias", {"name": "m", "alias": "a"}),
                          ("DELETE", f"{ML}/traces/x", None), ("POST", "/api/experiments/seed_demo", None)):
    r = ALICE.request(method, url, json=body)
    check(f"SQL functions use the registered models, so a user cannot change them: {method} {url}", r.status_code == 403, (r.status_code, r.text))
secret = f"{WH}/outside.pkl"; open(secret, "w").write("x")
check("a model is only loaded from the model and artifact folders", serving._open_model_artifact({"source": secret, "version": 1}, "m") is None)
from web import playground
sent = []
async def fake_run(**k): sent.append(k); return {}
with mock.patch.object(playground, "run_and_record_single", fake_run):
    body = {"model": "m", "provider": "ollama", "prompt": "p", "host": "http://198.51.100.9:1"}
    r = ALICE.post("/api/playground/run", json=body)
    check("a user cannot make the studio call an address of their choice", r.status_code in (400, 403) and not sent, (r.status_code, sent))
    cmp = ALICE.post("/api/playground/compare", json={"config_a": body, "config_b": body, "prompt": "p"})
    check("nor with a comparison", cmp.status_code in (400, 403), (cmp.status_code, cmp.text))
    check("without one it runs", ALICE.post("/api/playground/run", json={**body, "host": None}).status_code == 200)

print("LLM traces")
TR = "/api/experiments/traces"
def log(c, rid, text, **extra): return c.post(f"{ML}/traces/log", json={"request_id": rid, "name": rid, "request": {"q": text}, "response": {}, "tags": {},
                                                "spans": [{"span_id": f"sp_{rid}", "name": "s", "inputs": text}], **extra})
check("a user logs a trace", log(BOB, "tr_bob", "BOBPROMPT", user_id="admin").status_code == 200)
experiments.mlflow_log_trace({"request_id": "tr_old", "name": "tr_old", "request": {"q": "OLDPROMPT"}, "spans": []})     # from before: no owner
BOBS = {"the list": lambda c: c.get(TR), "a search": lambda c: c.get(TR, params={"search_term": "BOBPROMPT"}), "a POST search": lambda c: c.post(f"{ML}/traces/search", json={}),
        "the trace": lambda c: c.get(f"{TR}/tr_bob"), "the trace (MLflow)": lambda c: c.get(f"{ML}/traces/get", params={"request_id": "tr_bob"}),
        "by model": lambda c: c.get(TR, params={"model": "tr_bob", "experiment_id": "0"})}
for label, get in BOBS.items():
    if label != "by model":
        check(f"{label}: its owner, an admin and a power user see it", all("BOBPROMPT" in get(c).text for c in (BOB, ADMIN, PAULA)), get(BOB).text)
    check(f"{label}: another user does not", "BOBPROMPT" not in get(ALICE).text and "tr_bob" not in json.dumps(get(ALICE).json().get("traces", "")), get(ALICE).text)
check("not even its existence", ALICE.get(f"{TR}/tr_bob").status_code == 404 and ALICE.get(f"{TR}/tr_bob/assessments").status_code == 404 and
      ALICE.get(TR).json()["total_count"] == 0, ALICE.get(TR).json().get("total_count"))
check("a trace without an owner is for admins and power users", "OLDPROMPT" in ADMIN.get(TR).text and "OLDPROMPT" in PAULA.get(TR).text and "OLDPROMPT" not in BOB.get(TR).text)
check("the owner is the session's account", experiments.mlflow_get_trace("tr_bob").get("user_id") == "bob", experiments.mlflow_get_trace("tr_bob"))
r = log(ALICE, "tr_bob", "OVERWRITTEN")
check("another user cannot replace it", r.status_code == 409 and "BOBPROMPT" in BOB.get(f"{TR}/tr_bob").text, (r.status_code, r.text))
r = log(PAULA, "tr_old", "OVERWRITTEN")
check("nor one without an owner", r.status_code == 409 and "OLDPROMPT" in ADMIN.get(f"{TR}/tr_old").text, (r.status_code, r.text))
r = log(ALICE, "tr_alice", "x", spans=[{"span_id": "sp_tr_bob", "name": "stolen"}])
check("nor take one of its steps", r.status_code == 409 and [x["name"] for x in experiments.mlflow_get_trace("tr_bob")["spans"]] == ["s"] and not experiments.mlflow_get_trace("tr_alice"), (r.status_code, r.text))
r = log(ALICE, "tr_alice", "x", experiment_id=exp)
check("nor add one to somebody's experiment", r.status_code == 403 and not experiments.mlflow_get_trace("tr_alice"), (r.status_code, r.text))
rate = lambda c, rid, **b: c.post(f"{TR}/{rid}/assessments", json={"name": "n", "value": "1", "rationale": "", **b})
r = rate(BOB, "tr_bob", source_type="HUMAN", source_id="admin")
check("a rating is by the one who gave it", r.status_code == 200 and r.json()["source_id"] == "bob", r.text)
r = rate(PAULA, "tr_bob", source_type="LLM_JUDGE", source_id="judge-1")
check("a judge's rating also says who sent it", r.json()["source_id"] == "judge-1 (paula)", r.text)
r = rate(BOB, "tr_bob", source_type="human ", source_id="admin")
check("whatever its type is spelled like", r.json()["source_id"] != "admin" and "bob" in r.json()["source_id"], r.text)
check("only on a trace one can see", rate(ALICE, "tr_bob").status_code == 404 and ALICE.post(f"{ML}/traces/assessments/log", json={"trace_id": "tr_bob"}).status_code == 404)
check("an unknown trace cannot be rated", rate(ADMIN, "tr_nothing").status_code == 404)
n = len(experiments.mlflow_get_assessments("tr_bob"))
check("its owner can update it, and its ratings stay", log(BOB, "tr_bob", "BOBPROMPT2").status_code == 200 and len(experiments.mlflow_get_assessments("tr_bob")) == n == 3 and
      "BOBPROMPT2" in BOB.get(f"{TR}/tr_bob").text, (n, experiments.mlflow_get_assessments("tr_bob")))
import asyncio
async def fake_llm(*a, **k): return {"content": "c", "latency_ms": 1.0, "tokens": 1}
with mock.patch.object(playground, "run_single_prompt", fake_llm):
    asyncio.run(playground.run_and_record_single({"model": "m", "provider": "p"}, "PLAYPROMPT", "PLAYPROMPT", user_id="bob"))
mine = [t for t in ADMIN.get(TR).json()["traces"] if t["name"] == "playground_m"]
check("a playground prompt is its user's", mine and all(t.get("user_id") == "bob" for t in mine) and "PLAYPROMPT" not in ALICE.get(TR).text, mine)

print("names and settings in other lists")
from web import autoloader, warehouses
from web.autoloader import list_pipelines
os.makedirs(f"{WH}/volumes/warehouse/dbo/landing", exist_ok=True)
pipe = autoloader.create_pipeline({"name": "SECRETPIPE", "source_volume_path": f"{WH}/volumes/warehouse/dbo/landing", "target_table": "loaded", "enabled": False}, created_by="bob")
pid = pipe["id"]
for label, get in {"the list": lambda c: c.get("/api/autoloader/pipelines"), "one pipeline": lambda c: c.get(f"/api/autoloader/pipelines/{pid}")}.items():
    check(f"pipelines, {label}: creator, admin, power user", all("SECRETPIPE" in get(c).text for c in (BOB, ADMIN, PAULA)), get(BOB).text)
    check(f"pipelines, {label}: not another user", "SECRETPIPE" not in get(ALICE).text, get(ALICE).text)
check("nor its files and details", ALICE.get(f"/api/autoloader/pipelines/{pid}").status_code == 404 and ALICE.get(f"/api/autoloader/pipelines/{pid}/history").status_code == 404
      and BOB.get(f"/api/autoloader/pipelines/{pid}/history").status_code == 200)
check("the totals count only those", ALICE.get("/api/autoloader/stats").json()["total_pipelines"] == 0 and BOB.get("/api/autoloader/stats").json()["total_pipelines"] == 1 and
      ADMIN.get("/api/autoloader/stats").json()["total_pipelines"] == len(list_pipelines()), ALICE.get("/api/autoloader/stats").json())
from web import groups
groups.grant("pipeline", pid, "user:" + alice_user["id"], "RUN", "admin")
check("someone it is shared with sees it", "SECRETPIPE" in ALICE.get("/api/autoloader/pipelines").text and ALICE.get(f"/api/autoloader/pipelines/{pid}/history").status_code == 200
      and ALICE.get("/api/autoloader/stats").json()["total_pipelines"] == 1)
wid = warehouses.load_sql_warehouses()[0]["id"]
for label, get in {"warehouses": lambda c: c.get("/api/sql-warehouses"), "one warehouse": lambda c: c.get(f"/api/sql-warehouses/{wid}"), "nodes": lambda c: c.get("/api/cluster/nodes")}.items():
    check(f"{label}: a user gets no address", get(ALICE).status_code == 200 and "127.0.0.1" not in get(ALICE).text and "compute-node" not in json.dumps([x.get("endpoint") for x in
          (get(ALICE).json().get("warehouses") or get(ALICE).json().get("nodes") or [get(ALICE).json()])]), get(ALICE).text)
    check(f"{label}: an admin and a power user still do", all("endpoint" in get(c).text and "http" in get(c).text for c in (ADMIN, PAULA)))
from web import container_control, warehouse_lifecycle
with mock.patch.object(container_control, "available", lambda: True), mock.patch.object(warehouse_lifecycle, "describe", lambda w: {
        "controllable": True, "service": "compute-node-01", "container_state": "running", "suspend_mode": "stop"}):
    for who, c in (("a user", ALICE), ("an admin", ADMIN)):
        got = [w.get("container") for w in c.get("/api/sql-warehouses").json()["warehouses"]]
        want = {"controllable": True, "container_state": "running", "suspend_mode": "stop", **({"service": "compute-node-01"} if c is ADMIN else {})}
        check(f"{who}: the warehouse page gets what it shows about a container{'' if c is ADMIN else ', without its network name'}", got and all(x == want for x in got), got)
check("also without a controller", all(isinstance(w.get("container"), dict) for w in ALICE.get("/api/sql-warehouses").json()["warehouses"]))
check("a user still gets the warehouses to choose from", {w["id"] for w in ALICE.get("/api/sql-warehouses").json()["warehouses"]} == {w["id"] for w in warehouses.load_sql_warehouses()})
for url in ("/api/dbt/models", "/api/dbt/models/x", "/api/dbt/available-delta-tables"):
    check(f"dbt is for admins and power users: {url}", ALICE.get(url).status_code == 403 and all(c.get(url).status_code in (200, 404) for c in (ADMIN, PAULA)), ALICE.get(url).status_code)
st = ALICE.get("/api/dbt/status").json()
check("its status tells a user no path or counts", "project_dir" not in st and not st.get("total_models"), st)
q = {"sql": "SELECT * FROM hiddentable JOIN opentable USING (x)"}
check("completing names: a user's own catalogs only", "private" not in ALICE.post("/api/sql/qualify", json=q).text and "warehouse.dbo.opentable" in ALICE.post("/api/sql/qualify", json=q).text
      and "private.dbo.hiddentable" in ADMIN.post("/api/sql/qualify", json=q).text, ALICE.post("/api/sql/qualify", json=q).text)
check("naming the catalog does not change that", "private.dbo" not in ALICE.post("/api/sql/qualify", json={**q, "catalog": "private"}).text)
groups.grant("table", "private.dbo.hiddentable", "user:" + alice_user["id"], "SELECT", "admin")
check("a granted table is completed", "private.dbo.hiddentable" in ALICE.post("/api/sql/qualify", json=q).text)
print("Ray status: like starting and stopping Ray, for admins and power users")
for who, c, ok in (("admin", ADMIN, True), ("power user", PAULA, True), ("user", ALICE, False)):
    r = c.get("/api/compute/ray/status")
    check(f"{who} {'reads' if ok else 'does not read'} the Ray status", (r.status_code == 200) == ok and (ok or r.status_code == 403), (r.status_code, r.text[:120]))
print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + str(len(FAIL))}")
os._exit(1 if FAIL else 0)
