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


SECTIONS = [("statements", section_statements)]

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
