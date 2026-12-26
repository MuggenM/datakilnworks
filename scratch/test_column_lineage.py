#!/usr/bin/env python3
"""Column lineage (design docs/superpowers/specs/2026-12-26-column-lineage-design.md): the column links of a statement that writes a
table, stored with its table links; the read route with its visibility rules, upkeep, back-fill and dbt.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh column_lineage
Throwaway warehouse, in-process API."""
import os, sqlite3, sys, tempfile

TMP = tempfile.mkdtemp(prefix="collin_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake  # noqa: E402
write_deltalake(f"{WH}/dbo/src", pa.table({"x": [1], "y": [2]}))
write_deltalake(f"{WH}/dbo/s2", pa.table({"k": [1], "v": [3]}))
write_deltalake(f"{WH}/dbo/tgt", pa.table({"p": [0], "q": [0]}))
write_deltalake(f"{WH}/dbo/MixT", pa.table({"CustomerID": [1], "Amount": [2]}))
# a lineage.db from before column lineage
old = sqlite3.connect(f"{WH}/.metadata/lineage.db")
old.execute("CREATE TABLE lineage_edges (id TEXT PRIMARY KEY, source_id TEXT NOT NULL, target_id TEXT NOT NULL, edge_type TEXT NOT NULL, "
            "query_text TEXT, job_id TEXT, last_executed_at TEXT NOT NULL, UNIQUE(source_id, target_id, edge_type))")
old.commit(); old.close()

from web import lineage  # noqa: E402

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)

T = lambda t, c="warehouse", s="dbo": lineage.make_table_id(c, s, t)


def links(sql, cols=lineage.local_columns):
    out = lineage.column_links(sql, "warehouse", "dbo", cols)
    return None if out is None else set(out)


def col_rows(where="1=1", args=()):
    with lineage.get_db_connection() as c:
        return {tuple(r) for r in c.execute(f"SELECT edge_id, source_id, source_column, target_id, target_column FROM lineage_column_edges WHERE {where}", args)}


def traced(src, tgt):
    with lineage.get_db_connection() as c:
        r = c.execute("SELECT columns_traced FROM lineage_edges WHERE source_id = ? AND target_id = ? AND edge_type = 'TRANSFORMS_TO'", (src, tgt)).fetchone()
    return None if r is None else r[0]


def section_statements():
    print("1. column links of a statement")
    with lineage.get_db_connection() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(lineage_edges)")}
        tbls = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    check("old_db: an older lineage.db gets columns_traced and the column table", "columns_traced" in cols and "lineage_column_edges" in tbls, (cols, tbls))
    got = links("CREATE TABLE dbo.o AS SELECT x AS a, y FROM dbo.src")
    check("plain_ctas", got == {(T("src"), "x", T("o"), "a"), (T("src"), "y", T("o"), "y")}, got)
    got = links("CREATE TABLE dbo.e AS SELECT x + y AS t FROM dbo.src")
    check("expression: t from x and y", got == {(T("src"), "x", T("e"), "t"), (T("src"), "y", T("e"), "t")}, got)
    got = links("CREATE TABLE dbo.j AS SELECT s.x, b.v FROM dbo.src s JOIN dbo.s2 b ON s.x = b.k")
    check("join: the key is not a source", got == {(T("src"), "x", T("j"), "x"), (T("s2"), "v", T("j"), "v")}, got)
    got = links("CREATE TABLE dbo.st AS SELECT * FROM dbo.src")
    check("star: each column from its namesake", got == {(T("src"), "x", T("st"), "x"), (T("src"), "y", T("st"), "y")}, got)
    got = links("CREATE TABLE dbo.st AS SELECT * FROM dbo.src", cols=lambda c, s, t: None)
    check("star without known columns: not traced", got is None, got)
    got = links("INSERT INTO dbo.tgt SELECT y, x FROM dbo.src")
    check("insert_by_position", got == {(T("src"), "y", T("tgt"), "p"), (T("src"), "x", T("tgt"), "q")}, got)
    got = links("INSERT INTO dbo.tgt (q, p) SELECT y, x FROM dbo.src")
    check("insert with a column list", got == {(T("src"), "y", T("tgt"), "q"), (T("src"), "x", T("tgt"), "p")}, got)
    got = links("CREATE TABLE dbo.c AS WITH a AS (SELECT x AS y2 FROM dbo.src) SELECT y2 AS z FROM a")
    check("cte_chain", got == {(T("src"), "x", T("c"), "z")}, got)
    got = links("CREATE TABLE dbo.l AS SELECT 1 AS one, count(*) AS n FROM dbo.src")
    check("literal_and_count: traced, no links", got == set(), got)
    got = links("CREATE TABLE dbo.u AS SELECT FROM WHERE")
    check("unparsable: not traced", got is None, got)

    print("2. recorded with the table links")
    lineage.record_query_lineage("CREATE TABLE dbo.o AS SELECT x AS a FROM dbo.src", user="admin")
    eid = f"{T('src')}->{T('o')}:TRANSFORMS_TO"
    check("recorded: one column row on the table link", col_rows("target_id = ?", (T("o"),)) == {(eid, T("src"), "x", T("o"), "a")}, col_rows())
    check("...the link is traced", traced(T("src"), T("o")) == 1, traced(T("src"), T("o")))
    lineage.record_query_lineage("CREATE OR REPLACE TABLE dbo.o AS SELECT y AS a FROM dbo.src", user="admin")
    check("...a newer statement replaces it", col_rows("target_id = ?", (T("o"),)) == {(eid, T("src"), "y", T("o"), "a")}, col_rows())
    lineage.record_query_lineage("CREATE TABLE dbo.w AS SELECT * FROM dbo.nosuch", user="admin")
    check("...an untraceable statement leaves no rows, the link says not traced",
          not col_rows("target_id = ?", (T("w"),)) and traced(T("nosuch"), T("w")) == 0, (col_rows(), traced(T("nosuch"), T("w"))))


def section_route():
    print("3. the column route, visibility, upkeep")
    from fastapi.testclient import TestClient
    from web import auth, warehouses
    import web.app as app_module
    auth.create_user("alice", "userpass1234", "Alice", role="user")
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    warehouses.create_catalog("Secret", "secret", "", None, False, "admin")
    os.makedirs(f"{WH}/catalogs/secret/dbo", exist_ok=True)
    write_deltalake(f"{WH}/catalogs/secret/dbo/hidden", pa.table({"h": [1]}))

    def client(name):
        c = TestClient(app_module.app, client=("203.0.113.7", 50000))
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
        return c
    A, AL = client("admin"), client("alice")

    def sql(q):
        r = A.post("/api/sql/execute", json={"query": q, "catalog": "warehouse"})
        assert r.status_code == 200 and r.json().get("success") is not False, (q, r.text[:300])

    def cols(c, ref):
        r = c.get(f"/api/lineage/columns/{ref.replace('.', '/')}")
        return r.status_code, (r.json() if r.status_code == 200 else {}), r.text

    def entries(body, col, key):
        return [(e["table"], e["column"], e["steps"]) for c in body.get("columns", []) if c["name"] == col for e in c[key]]

    sql("CREATE TABLE dbo.r1 AS SELECT x AS a FROM dbo.src")
    sql("CREATE TABLE dbo.r2 AS SELECT a AS b FROM dbo.r1")
    st, body, _ = cols(A, "warehouse.dbo.r2")
    got = entries(body, "b", "comes_from")
    check("route_basics: b comes from r1.a (1 step) and src.x (2 steps)",
          st == 200 and ("warehouse.dbo.r1", "a", 1) in got and ("warehouse.dbo.src", "x", 2) in got, (st, body))
    st, body, _ = cols(A, "warehouse.dbo.src")
    got = entries(body, "x", "used_by")
    check("...src.x is used by r1.a and r2.b", ("warehouse.dbo.r1", "a", 1) in got and ("warehouse.dbo.r2", "b", 2) in got, got)
    check("...traced", body.get("traced") is True, body.get("traced"))

    sql("INSERT INTO dbo.r1 SELECT a + 1 AS a FROM dbo.r1")
    st, body, _ = cols(A, "warehouse.dbo.r1")
    got = entries(body, "a", "comes_from")
    check("cycle: a table written from itself answers, each column once", st == 200 and len(got) == len(set((t, c) for t, c, _s in got)), (st, got))

    lineage.record_query_lineage("CREATE TABLE dbo.mix AS SELECT h AS m FROM secret.dbo.hidden", user="admin")
    st, body, raw = cols(AL, "warehouse.dbo.mix")
    check("hidden_link: alice sees column m without its hidden source", st == 200 and entries(body, "m", "comes_from") == [] and "hidden" not in raw, (st, raw[:300]))
    st, body, raw = cols(A, "warehouse.dbo.mix")
    check("...admin sees it", ("secret.dbo.hidden", "h", 1) in entries(body, "m", "comes_from"), raw[:300])
    st, _b, _r = cols(AL, "secret.dbo.hidden")
    check("unreadable_table: 404", st == 404, st)

    lineage.record_query_lineage("CREATE TABLE dbo.nt AS SELECT * FROM dbo.gone", user="admin")
    st, body, _ = cols(A, "warehouse.dbo.nt")
    check("not_traced: traced is false", st == 200 and body.get("traced") is False, (st, body))

    lineage.upsert_node("volume:warehouse.raw.v", "v", "VOLUME")
    lineage.upsert_edge("volume:warehouse.raw.v", T("r1"), edge_type="AUTOLOADED_TO", job_id="pipe_x")
    st, body, _ = cols(A, "warehouse.dbo.r1")
    check("pipeline: loaded_by names the pipeline's link", any(x.get("kind") == "pipeline" for x in body.get("loaded_by", [])), body.get("loaded_by"))

    sql("DROP TABLE dbo.r1")
    left = col_rows("source_id = ? OR target_id = ?", (T("r1"), T("r1")))
    check("purge: dropping r1 removes its column links both ways", not left, left)


def section_backfill_and_dbt():
    print("4. back-fill and dbt")
    from web import experiments
    experiments.init_experiments_db()                     # the scan reads the experiments store
    eid = f"{T('src')}->{T('bf')}:TRANSFORMS_TO"
    write_deltalake(f"{WH}/dbo/bf", pa.table({"w": [2]}))   # the scan drops the links of a table that does not exist
    with lineage.get_db_connection() as c:
        c.execute("PRAGMA user_version = 0")
        c.execute("INSERT INTO lineage_edges (id, source_id, target_id, edge_type, query_text, last_executed_at) VALUES (?, ?, ?, 'TRANSFORMS_TO', ?, 'x')",
                  (eid, T("src"), T("bf"), "CREATE TABLE dbo.bf AS SELECT y AS w FROM dbo.src"))
    lineage.scan_and_sync_all_assets()
    check("backfill: an old link with a statement gets its column links", (eid, T("src"), "y", T("bf"), "w") in col_rows(), col_rows("target_id = ?", (T("bf"),)))
    with lineage.get_db_connection() as c:
        uv = c.execute("PRAGMA user_version").fetchone()[0]
    check("...once (user_version 1)", uv == 1, uv)

    m = "table:dbt_analytics.main.m"
    lineage.upsert_node(m, "m", "TABLE", catalog="dbt_analytics", schema_name="main")
    lineage.upsert_edge(T("src"), m, edge_type="TRANSFORMS_TO", query_text="dbt source: src")
    lineage.record_dbt_columns(m, {"c": [("warehouse", "dbo", "src", "x")], "d": None})
    rows = col_rows("target_id = ?", (m,))
    check("dbt: c from src.x, nothing for d", {(r[2], r[4]) for r in rows} == {("x", "c")}, rows)
    check("...the model's links are not traced (a column could not be)", traced(T("src"), m) == 0, traced(T("src"), m))


def section_review_fixes():
    print("5. final review fixes")
    got = links("CREATE TABLE dbo.mout AS SELECT CustomerID, Amount AS Total FROM dbo.MixT")
    check("mixed case: names as they are in the tables", got == {(T("MixT"), "CustomerID", T("mout"), "CustomerID"), (T("MixT"), "Amount", T("mout"), "Total")}, got)
    lineage.record_query_lineage("CREATE TABLE dbo.mout AS SELECT CustomerID, Amount AS Total FROM dbo.MixT", user="admin")
    rows = {(r[1], r[2], r[4]) for r in col_rows("target_id = ?", (T("mout"),))}
    check("...and recorded on the table link", rows == {(T("MixT"), "CustomerID", "CustomerID"), (T("MixT"), "Amount", "Total")}, rows)
    got = links("INSERT INTO dbo.tgt BY NAME SELECT y AS q, x AS p FROM dbo.src")
    check("INSERT BY NAME maps by name", got == {(T("src"), "y", T("tgt"), "q"), (T("src"), "x", T("tgt"), "p")}, got)
    got = links("INSERT INTO dbo.tgt BY NAME SELECT y AS nosuch FROM dbo.src")
    check("...a name the target lacks: not traced", got is None, got)

    import asyncio
    import web.app as app_module
    from fastapi.testclient import TestClient
    from web import auth
    seen = []
    real = lineage.record_query_lineage

    def probe(*a, **k):
        try:
            asyncio.get_running_loop()
            seen.append("loop")
        except RuntimeError:
            seen.append("thread")
        return real(*a, **k)
    lineage.record_query_lineage = probe
    try:
        c = TestClient(app_module.app, client=("203.0.113.7", 50000))
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
        c.post("/api/sql/execute", json={"query": "CREATE TABLE dbo.loopt AS SELECT x FROM dbo.src", "catalog": "warehouse"})
    finally:
        lineage.record_query_lineage = real
    check("the editor records lineage off the event loop", seen and "loop" not in seen, seen)

    from web import dbt_governance
    models = {"m1": ("main", "m1")}
    got = dbt_governance._direct_sources("b", "SELECT a AS b FROM m1", models)
    check("dbt: a model's column comes from the earlier model it reads", got == [("dbt_analytics", "main", "m1", "a")], got)
    got = dbt_governance._direct_sources("a", "SELECT x AS a FROM warehouse.dbo.src", models)
    check("...or from a warehouse table", got == [("warehouse", "dbo", "src", "x")], got)


SECTIONS = [("statements", section_statements), ("route", section_route), ("backfill", section_backfill_and_dbt), ("review", section_review_fixes)]

if __name__ == "__main__":
    for name, fn in SECTIONS:
        try:
            fn()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            check(f"section {name} ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
