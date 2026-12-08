#!/usr/bin/env python3
"""Lineage shows SQL only to who may see it at its source: an editor query like the query history (its author, admins, power users), a
saved query and a dashboard (name, SQL and links) like themselves. Links between readable tables stay for everyone. Also: the text, its
author and its job are replaced together, and an older lineage.db is upgraded. Throwaway warehouse, in-process API."""
import json, os, sqlite3, sys, tempfile
TMP = tempfile.mkdtemp(prefix="linacc_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"): os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake
for t in ("src", "src2"): write_deltalake(f"{WH}/dbo/{t}", pa.table({"x": [1]}))
# a lineage.db from before this rule, with an editor query in it
old = sqlite3.connect(f"{WH}/.metadata/lineage.db")
old.execute("CREATE TABLE lineage_edges (id TEXT PRIMARY KEY, source_id TEXT NOT NULL, target_id TEXT NOT NULL, edge_type TEXT NOT NULL, query_text TEXT, job_id TEXT, last_executed_at TEXT NOT NULL, UNIQUE(source_id, target_id, edge_type))")
old.execute("INSERT INTO lineage_edges VALUES ('e', 'table:warehouse.dbo.src', 'table:warehouse.dbo.oldout', 'TRANSFORMS_TO', 'SELECT ''OLDTEXT''', NULL, 'x')")
old.commit(); old.close()

from fastapi.testclient import TestClient
from web import auth, experiments, lineage
import web.app as app_module
experiments.init_experiments_db()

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
WHO = {n: client(n) for n in ("admin", "alice", "bob", "paula")}
def glob(c): return c.get("/api/lineage/global").text
def table(c, t="src"): return c.get(f"/api/lineage/table/dbo/{t}").text
def sees(word, view=glob): return {n for n, c in WHO.items() if word in view(c)}

print("an older lineage.db")
lineage.upsert_node("table:warehouse.dbo.src", "src", "TABLE"); lineage.upsert_node("table:warehouse.dbo.oldout", "oldout", "TABLE")
lineage.upsert_node("table:warehouse.dbo.src2", "src2", "TABLE")
check("its link stays for everyone", sees("oldout") == set(WHO), sees("oldout"))
check("its text, whose author is unknown, is for admins and power users", sees("OLDTEXT") == {"admin", "paula"}, sees("OLDTEXT"))

print("an editor query")
r = WHO["alice"].post("/api/sql/execute", json={"query": "CREATE TABLE dbo.ed_out AS SELECT x, 'EDITORSQL' AS s FROM dbo.src", "catalog": "warehouse"})
if "ed_out" not in glob(WHO["admin"]):
    print("  (the route recorded nothing:", r.status_code, r.text[:200], ")")
check("the editor route records the link", "ed_out" in glob(WHO["admin"]))
for label, view in (("global", glob), ("table", table), ("target table", lambda c: table(c, "ed_out"))):
    check(f"{label}: its text is for its author, admins and power users", sees("EDITORSQL", view) == {"alice", "admin", "paula"}, sees("EDITORSQL", view))
    check(f"{label}: the link stays for everyone", sees("ed_out", view) == set(WHO), sees("ed_out", view))
check("nobody but admins and power users learns the author of a link", "recorded_by" not in glob(WHO["bob"]))

print("a file only somebody else's editor query names")
def record(sql, user):
    try: lineage.record_query_lineage(sql, client="SQL_EDITOR", user=user)
    except TypeError: lineage.record_query_lineage(sql, client="SQL_EDITOR")      # the old code
record("CREATE TABLE dbo.f_out AS SELECT * FROM sniff_csv('/landing/only_alice.csv')", "alice")
check("the link was recorded", "only_alice" in glob(WHO["admin"]))
check("the file is hidden with the text", sees("only_alice") == {"alice", "admin", "paula"}, sees("only_alice"))

print("text, author and job go together")
for jid, owner in (("bobjob", "bob"), ("alicejob", "alice")):
    r = WHO[owner].post("/api/jobs", json={"id": jid, "name": jid, "enabled": False, "schedule_cron": "", "tasks": [
        {"id": "t", "name": "t", "type": "sql", "depends_on": [], "parameters": {"query": "SELECT 1"}}]})
E = ("table:warehouse.dbo.src", "table:warehouse.dbo.src2")
lineage.upsert_edge(*E, query_text="SELECT 'JOBSQL'", job_id="bobjob")
check("a job's text is for its owner and admins", sees("JOBSQL") == {"bob", "admin"}, sees("JOBSQL"))
record("INSERT INTO dbo.src2 SELECT x AS OVERWRITE1 FROM dbo.src", "alice")
check("an editor query over it is not shown as the job's", sees("OVERWRITE1") == {"alice", "admin", "paula"}, sees("OVERWRITE1"))
lineage.upsert_edge(*E, query_text="SELECT 'JOBSQL2'", job_id="bobjob")
check("nor a job's over it as the author's", sees("JOBSQL2") == {"bob", "admin"}, sees("JOBSQL2"))
lineage.upsert_edge(*E)
check("a link seen again without a text keeps all three", sees("JOBSQL2") == {"bob", "admin"}, sees("JOBSQL2"))

print("saved queries")
def save(name, text): return WHO["alice"].post("/api/queries", json={"name": name, "query_text": text}).json()
q = save("SAVEDNAME", "SELECT x AS SAVEDSQL FROM dbo.src"); qid = q.get("id") or (q.get("query") or {}).get("id")
WHO["admin"].post("/api/lineage/refresh")
check("the refresh found it", "SAVEDSQL" in glob(WHO["admin"]), q)
for word in ("SAVEDNAME", "SAVEDSQL", f"query:{qid}"):
    for label, view in (("global", glob), ("table", table)):
        check(f"{label}: {word[:9]} is for its owner and admins", sees(word, view) == {"alice", "admin"}, sees(word, view))
check("refresh: the same", "SAVEDNAME" not in WHO["bob"].post("/api/lineage/refresh").text)
codes = lambda node: {n: c.get(f"/api/lineage/node/{node}/impact").status_code for n, c in WHO.items()}
check("impact of the query: 404 for the others", codes(f"query:{qid}") == {"admin": 200, "alice": 200, "bob": 404, "paula": 404}, codes(f"query:{qid}"))
imp = WHO["bob"].get("/api/lineage/node/table:warehouse.dbo.src/impact").json()
check("impact of its table: the counts are of what is shown", imp["summary"]["queries"] == sum(n["node_type"] == "QUERY" for n in imp["impacted_nodes"])
      and "SAVEDNAME" not in json.dumps(imp), imp["summary"])
from web import groups
bob_id = auth.get_user_by_username("bob")["id"]
groups.grant("saved_query", qid, f"user:{bob_id}", "VIEW", "admin")
check("shared with bob, bob sees it", sees("SAVEDSQL") == {"alice", "admin", "bob"}, sees("SAVEDSQL"))
WHO["alice"].delete(f"/api/queries/{qid}")
check("deleted, only an admin still sees the old link until the next refresh", sees("SAVEDSQL") <= {"admin"}, sees("SAVEDSQL"))

print("dashboards")
r = WHO["alice"].post("/api/dashboards", json={"name": "DASHNAME", "description": "DASHDESC"}).json()
did = r.get("id") or (r.get("dashboard") or {}).get("id")
WHO["alice"].post(f"/api/dashboards/{did}/widgets", json={"title": "w", "type": "table", "query": "SELECT x AS DASHSQL FROM dbo.src"})
WHO["admin"].post("/api/lineage/refresh")
check("the refresh found it", "DASHSQL" in glob(WHO["admin"]), r)
level = {n for n, c in WHO.items() if c.get(f"/api/dashboards/{did}").status_code == 200}
check("bob may not open it", "bob" not in level and "alice" in level, level)
for word in ("DASHNAME", "DASHDESC", "DASHSQL"):
    for label, view in (("global", glob), ("table", table)):
        if word == "DASHDESC" and label == "table" and word not in view(WHO["admin"]): continue
        check(f"{label}: {word} is for who may open the dashboard", sees(word, view) == level, (sees(word, view), level))
check("impact of the dashboard too", {n for n, s in codes(f"dashboard:{did}").items() if s == 200} == level, codes(f"dashboard:{did}"))
from web import dashboards
dashboards.save_dashboards_store([d for d in dashboards.load_dashboards_store() if d["id"] != did])
check("a deleted one is for admins until the next refresh", sees("DASHSQL") <= {"admin"}, sees("DASHSQL"))

print("descriptions that are no user's SQL stay")
lineage.upsert_node("model:m1", "m1", "MODEL")
lineage.upsert_edge("table:warehouse.dbo.src", "model:m1", edge_type="TRAINED_ON", query_text="Trained on dbo.src")
check("a model's link keeps its description for everyone", sees("Trained on dbo.src") == set(WHO), sees("Trained on dbo.src"))

print("a table in another catalog is that catalog's")
os.makedirs(f"{WH}/catalogs/private/dbo", exist_ok=True)
for t in ("hidden_in", "hidden_out"): write_deltalake(f"{WH}/catalogs/private/dbo/{t}", pa.table({"x": [1]}))
WHO["admin"].post("/api/catalogs", json={"name": "Private", "id": "private"})
P = lineage.parse_sql_lineage
check("the catalog is kept when it is written out", P('CREATE TABLE private.dbo.b AS SELECT * FROM "private"."dbo"."a" JOIN dbo.c USING (x)')[:2] == ("private.dbo.b", {"private.dbo.a", "dbo.c"}),
      P('CREATE TABLE private.dbo.b AS SELECT * FROM "private"."dbo"."a" JOIN dbo.c USING (x)'))
check("also when the statement cannot be parsed", P("CREATE TABLE private.dbo.b AS FROM private.dbo.a SELECT !! x")[0] == "private.dbo.b", P("CREATE TABLE private.dbo.b AS FROM private.dbo.a SELECT !! x"))
lineage.record_query_lineage("INSERT INTO private.dbo.hidden_out SELECT * FROM private.dbo.hidden_in", user="admin")
lineage.record_query_lineage("INSERT INTO dbo.open_out SELECT * FROM private.dbo.hidden_in", user="admin")
lineage.record_query_lineage("INSERT INTO hidden_out SELECT * FROM dbo.hidden_in", user="admin", catalog="private")
ids = {n["id"] for n in WHO["admin"].get("/api/lineage/global").json()["nodes"]}
check("it is recorded there, not in the default catalog", {"table:private.dbo.hidden_in", "table:private.dbo.hidden_out"} <= ids and
      not {i for i in ids if i.startswith("table:warehouse.") and "hidden" in i}, sorted(i for i in ids if "hidden" in i))
check("so its name is only for who may read it", sees("hidden_") == {"admin"}, sees("hidden_"))
from web import workflow
workflow.save_jobs(workflow.load_jobs() + [{"id": "jobcat", "name": "jobcat", "owner": "alice", "tasks": [{"id": "t", "name": "t", "type": "sql", "depends_on": [],
                   "parameters": {"query": "CREATE OR REPLACE TABLE dbo.jobout AS SELECT * FROM private.dbo.hidden_in"}}]}])
lineage.scan_and_sync_all_assets()
ids = {n["id"] for n in WHO["admin"].get("/api/lineage/global").json()["nodes"]}
check("the scanner does the same for jobs", "table:private.dbo.hidden_in" in ids and "table:warehouse.dbo.hidden_in" not in ids and sees("hidden_") == {"admin"}, sees("hidden_"))

print("files")
for fn in ("read_csv", "read_csv_auto", "read_parquet", "read_json", "read_json_auto", "parquet_scan"):
    got = P(f"CREATE TABLE dbo.f AS SELECT * FROM {fn}('/data/in/file_{fn}.x')")[2]
    check(f"{fn} is found", got == {f"file_{fn}.x"}, got)
got = P("CREATE TABLE dbo.f AS SELECT * FROM read_parquet(['/a/one.parquet', '/a/two.parquet'], union_by_name = true)")[2]
check("each file of a list, and no option", got == {"one.parquet", "two.parquet"}, got)
got = P("CREATE TABLE dbo.f AS SELECT * FROM '/a/bare.parquet'")
check("a path used as a table is a file, not a table", got[1] == set() and got[2] == {"bare.parquet"}, got)
got = P("CREATE TABLE dbo.f AS SELECT * FROM read_csv('/a/x.csv', delim = ';', header = true)")[2]
check("the options of read_csv are no files", got == {"x.csv"}, got)

print("the counts are of what is shown")
lineage.record_query_lineage("INSERT INTO private.dbo.hidden_out SELECT * FROM dbo.src2", user="admin")
lineage.record_query_lineage("INSERT INTO dbo.src2 SELECT * FROM private.dbo.hidden_in", user="admin")
for who in ("admin", "bob", "paula"):
    g = WHO[who].get("/api/lineage/table/dbo/src2").json()
    up = {e["source_id"] for e in g["edges"] if e["target_id"] == g["focus_table_id"]}; down = {e["target_id"] for e in g["edges"] if e["source_id"] == g["focus_table_id"]}
    check(f"{who}: inputs and targets", (g["upstream_count"], g["downstream_count"]) == ((1, 1) if who == "admin" else (0, 0)) == (len(up), len(down)), (g["upstream_count"], g["downstream_count"], up, down))

print("a refresh keeps what it cannot find again")
write_deltalake(f"{WH}/dbo/keep_out", pa.table({"x": [1]})); write_deltalake(f"{WH}/dbo/gone_out", pa.table({"x": [1]}))
lineage.record_query_lineage("CREATE TABLE dbo.keep_out AS SELECT x, 'KEEPSQL' FROM dbo.src", user="alice")
lineage.record_query_lineage("CREATE TABLE dbo.keep_out AS SELECT x FROM read_csv('/in/keepfile.csv')", user="alice")
lineage.record_query_lineage("INSERT INTO DBO.Keep_Out SELECT * FROM dbo.SRC2", user="alice")
lineage.record_query_lineage("CREATE TABLE dbo.gone_out AS SELECT x, 'GONESQL' FROM dbo.src", user="alice")
lineage.upsert_node("volume:v", "landing", "VOLUME"); lineage.upsert_edge("volume:v", "table:warehouse.dbo.keep_out", edge_type="AUTOLOADED_TO", job_id="pipe_1")
lineage.upsert_node("kafka:t", "topic", "TOPIC"); lineage.upsert_edge("kafka:t", "table:warehouse.dbo.keep_out", edge_type="STREAMED_TO", job_id="str_1")
lineage.upsert_edge("table:warehouse.dbo.src", "table:warehouse.dbo.keep_out", edge_type="MAINTAINS", job_id="deleted_job")
import shutil; shutil.rmtree(f"{WH}/dbo/gone_out")
for n in (1, 2):
    WHO["bob"].post("/api/lineage/refresh")
    edges = {(e["source_id"], e["target_id"], e["edge_type"]) for e in WHO["admin"].get("/api/lineage/global").json()["edges"]}
    K = "table:warehouse.dbo.keep_out"
    check(f"refresh {n}: the link of an editor query, with its text's rule", ("table:warehouse.dbo.src", K, "TRANSFORMS_TO") in edges and sees("KEEPSQL") == {"alice", "admin", "paula"}, (edges, sees("KEEPSQL")))
    check(f"refresh {n}: also with other capitals", ("table:warehouse.dbo.SRC2", "table:warehouse.DBO.Keep_Out", "TRANSFORMS_TO") in edges, edges)
    check(f"refresh {n}: the file it read", ("file:keepfile.csv", K, "INGESTS_TO") in edges, edges)
    check(f"refresh {n}: what Auto Loader and a stream loaded", ("volume:v", K, "AUTOLOADED_TO") in edges and ("kafka:t", K, "STREAMED_TO") in edges, edges)
    check(f"refresh {n}: not the link of a table that is gone, nor of a deleted job", "GONESQL" not in glob(WHO["admin"]) and not any("gone_out" in x for e in edges for x in e)
          and ("table:warehouse.dbo.src", K, "MAINTAINS") not in edges, edges)
from unittest import mock
with mock.patch("web.warehouses.scan_all_catalogs_and_tables", side_effect=RuntimeError("disk")):
    lineage.scan_and_sync_all_assets()
check("a scan that fails loses no link", sees("KEEPSQL") == {"alice", "admin", "paula"}, sees("KEEPSQL"))

print("names after USE land in the catalog / schema USE chose")
with mock.patch("web.permissions.get_all_catalog_ids", return_value={"warehouse", "sales"}):
    def ids(sql, catalog=None):
        lineage.record_query_lineage(sql, user="admin", catalog=catalog)
        with lineage.get_db_connection() as c:
            return {(e["source_id"], e["target_id"]) for e in c.execute("SELECT source_id, target_id FROM lineage_edges WHERE query_text = ?", (sql,)).fetchall()}
    q = "USE sales; INSERT INTO use_out SELECT * FROM use_src"
    check("USE <catalog>: both names in that catalog", ids(q) == {("table:sales.dbo.use_src", "table:sales.dbo.use_out")}, ids(q))
    q = "USE sales.hr; CREATE TABLE use_out2 AS SELECT * FROM dbo.use_src"
    check("USE <catalog>.<schema>: a one-part name in that schema, a two-part one in that catalog",
          ids(q) == {("table:sales.dbo.use_src", "table:sales.hr.use_out2")}, ids(q))
    q = "USE hr; INSERT INTO use_out3 SELECT * FROM use_src"
    check("USE <schema>: the chosen catalog, that schema", ids(q, catalog="sales") == {("table:sales.hr.use_src", "table:sales.hr.use_out3")}, ids(q, catalog="sales"))
    q = "INSERT INTO a_out SELECT * FROM a_src; USE sales; INSERT INTO b_out SELECT * FROM b_src"
    check("each statement with the USE before it", ids(q) == {("table:warehouse.dbo.a_src", "table:warehouse.dbo.a_out"),
                                                             ("table:sales.dbo.b_src", "table:sales.dbo.b_out")}, ids(q))
    q = "USE sales; INSERT INTO warehouse.dbo.c_out SELECT * FROM c_src"
    check("a written-out catalog wins over USE", ids(q) == {("table:sales.dbo.c_src", "table:warehouse.dbo.c_out")}, ids(q))
    q = "INSERT INTO d_out SELECT * FROM d_src"
    check("without USE nothing changes", ids(q, catalog="sales") == {("table:sales.dbo.d_src", "table:sales.dbo.d_out")}, ids(q, catalog="sales"))

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
