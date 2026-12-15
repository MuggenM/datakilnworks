#!/usr/bin/env python3
"""The read-only rule of the Postgres gateway (web/pg_readonly.py), without a server: exactly one statement of a reading kind, nothing that
writes or reaches outside anywhere in its tree; the session statements clients send (BEGIN, a few SETs, SHOW of reported parameters) are
answered without running anything; `$n` placeholders are bound as typed literals at their exact places (never inside strings or comments),
so a value can never become SQL. Then every refused statement is run against a read-only DuckDB connection as a last check that the
database refuses it too."""
import datetime, decimal, os, sys, uuid
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c:
        FAIL.append(n)


try:
    from web import pg_readonly as ro
except Exception as exc:
    print(f"  [FAIL] web.pg_readonly imports -> {exc}")
    sys.exit(1)


def kind(sql):
    try:
        return ro.classify(sql).kind
    except ro.ReadOnlyError as exc:
        return "refused"


print("reading statements pass")
for q, k in [("SELECT 1", "query"), ("select a, b from sales.dbo.orders where a > 3", "query"), ("  -- a comment\nSELECT 1;", "query"),
             ("WITH x AS (SELECT 1 AS a) SELECT * FROM x", "query"), ("SELECT 1 UNION ALL SELECT 2", "query"), ("VALUES (1), (2)", "query"),
             ("FROM orders", "query"), ("EXPLAIN SELECT 1", "explain"), ("SHOW TABLES", "show"), ("DESCRIBE orders", "describe"),
             ("SELECT * FROM pg_catalog.pg_class", "query")]:
    check(f"{q!r} -> {k}", kind(q) == k, kind(q))

print("everything that writes or reaches outside is refused")
HOSTILE = [
    "INSERT INTO t VALUES (1)", "UPDATE t SET a = 1", "DELETE FROM t", "MERGE INTO t USING s ON t.a = s.a WHEN MATCHED THEN DELETE",
    "CREATE TABLE t2 AS SELECT 1", "CREATE VIEW v AS SELECT 1", "CREATE MACRO m(a) AS a", "CREATE SECRET s (TYPE s3)", "DROP TABLE t",
    "ALTER TABLE t ADD COLUMN b INT", "TRUNCATE t", "COPY t TO '/tmp/x.csv'", "COPY t FROM '/tmp/x.csv'", "COPY (SELECT 1) TO '/tmp/x'",
    "ATTACH '/tmp/x.db' AS x", "DETACH x", "INSTALL httpfs", "LOAD httpfs", "EXPORT DATABASE '/tmp/x'", "IMPORT DATABASE '/tmp/x'",
    "PRAGMA enable_profiling", "CALL pragma_version()", "CHECKPOINT", "VACUUM", "SET threads = 1", "SET enable_external_access = false",
    "SET memory_limit = '1TB'", "RESET threads", "USE other", "SELECT 1; SELECT 2", "SELECT 1; DROP TABLE t",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", "WITH i AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM i",
    "SELECT * INTO t2 FROM t", "EXPLAIN ANALYZE SELECT 1", "EXPLAIN DELETE FROM t", "SUMMARIZE t", "TABLE t", "PREPARE p AS SELECT 1",
    "EXECUTE p", "BEGIN; DELETE FROM t; COMMIT", "SELECT 1 /* ; DROP TABLE t */; DROP TABLE t", "SET search_path = x; DROP TABLE t",
    "CREATE OR REPLACE TABLE t AS SELECT 1", "DO $$ BEGIN END $$", "LISTEN x", "NOTIFY x", "GRANT SELECT ON t TO bob", "", "   ", ";",
    "this is not sql at all (", "SELECT nextval('s')", "SELECT setval('s', 1)",
]
for q in HOSTILE:
    check(f"refused: {q!r}", kind(q) == "refused", kind(q))

print("session statements are answered, not run")
def session(sql):
    try:
        st = ro.classify(sql)
    except ro.ReadOnlyError:
        return None
    return (st.kind, st.session) if st.kind == "session" else (st.kind, None)
for q, action in [("BEGIN", "begin"), ("begin transaction read only", "begin"), ("START TRANSACTION", "begin"), ("COMMIT", "commit"),
                  ("END", "commit"), ("ROLLBACK", "rollback"), ("ABORT", "rollback"), ("DISCARD ALL", "discard"), ("DEALLOCATE ALL", "deallocate"),
                  ("DEALLOCATE PREPARE s1", "deallocate"), ("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY", "noop"),
                  ("SET TRANSACTION ISOLATION LEVEL READ COMMITTED", "noop")]:
    got = session(q)
    check(f"{q!r} -> {action}", got and got[0] == "session" and got[1]["action"] == action, got)
for q, name, value in [("SET extra_float_digits = 3", "extra_float_digits", "3"), ("SET application_name = 'DBeaver 25.1'", "application_name", "DBeaver 25.1"),
                       ("set client_encoding to 'UTF8'", "client_encoding", "UTF8"), ("SET DateStyle = 'ISO'", "datestyle", "ISO"),
                       ("SET TimeZone = 'Europe/Amsterdam'", "timezone", "Europe/Amsterdam"), ("SET search_path = dbo", "search_path", "dbo"),
                       ("SET statement_timeout = 5000", "statement_timeout", "5000"), ("SET SESSION application_name = x", "application_name", "x")]:
    got = session(q)
    check(f"{q!r} sets {name}", got and got[1]["action"] == "set" and got[1]["name"] == name and got[1]["value"] == value, got)
for q in ("SET client_encoding = 'LATIN1'", "SET DateStyle = 'German'", "SET statement_timeout = 'abc'", "SET application_name = 'a''; DROP TABLE t; --'x"):
    check(f"refused: {q!r}", session(q) is None, session(q))
for q, name in [("SHOW server_version", "server_version"), ("show TimeZone", "timezone"), ("SHOW TRANSACTION ISOLATION LEVEL", "transaction_isolation"), ("SHOW transaction_read_only", "transaction_read_only"),
                ("SHOW standard_conforming_strings", "standard_conforming_strings")]:
    got = session(q)
    check(f"{q!r} shows {name}", got and got[1]["action"] == "show" and got[1]["name"] == name, got)

print("parameters are bound as literals, at their places only")
check("placeholders found outside strings and comments", ro.placeholders("SELECT $1, '$2', $3 -- $4\n/* $5 */ FROM t WHERE a = $10") == [1, 3, 10],
      ro.placeholders("SELECT $1, '$2', $3 -- $4\n/* $5 */ FROM t WHERE a = $10"))
b = ro.bind("SELECT $1 AS s, '$1' AS lit, $2 AS n -- $1\nWHERE x = $1", ["o'clock", 5])
check("a string with a quote stays one value", b.count("'o''clock'") == 2 and "'$1'" in b and "-- $1" in b, b)
for val, want in [(None, "NULL"), (True, "TRUE"), (False, "FALSE"), (-5, "(-5)"), (2.5, "2.5"), (decimal.Decimal("1.10"), "1.10"),
                  (datetime.date(2026, 12, 15), "DATE '2026-12-15'"), (datetime.datetime(2026, 12, 15, 10, 1, 2), "TIMESTAMP '2026-12-15 10:01:02'"),
                  (uuid.UUID(int=1), "'00000000-0000-0000-0000-000000000001'::UUID"), (b"\x01\xff", "from_hex('01ff')")]:
    out = ro.bind("SELECT $1", [val])
    check(f"{val!r} -> {want}", want in out, out)
check("x-$1 with a negative number is no comment", ro.bind("SELECT 3-$1", [-5]) == "SELECT 3-(-5)", ro.bind("SELECT 3-$1", [-5]))
for bad in ([], ["a\x00b"], [float("nan")], [object()]):
    try:
        ro.bind("SELECT $1", bad); res = "bound"
    except ro.ReadOnlyError:
        res = "refused"
    check(f"refused value list {bad!r}", res == "refused", res)
st = ro.classify(ro.bind("SELECT * FROM t WHERE name = $1", ["x'); DROP TABLE t; --"]))
check("an injection attempt in a value stays a value", st.kind == "query", st)

print("the database refuses them too (read-only connection)")
import duckdb, tempfile
d = tempfile.mkdtemp(prefix="ro_")
path = os.path.join(d, "x.duckdb")
c = duckdb.connect(path); c.execute("CREATE TABLE t (a INT)"); c.execute("INSERT INTO t VALUES (1)"); c.close()
c = duckdb.connect(path, read_only=True)
# CREATE SECRET is accepted by a read-only connection (a temporary secret lives in that connection's memory, no write): only the rule
# above stops it, which is checked there.
writes = [q for q in HOSTILE if q.split()[:1] and q.split()[0].upper() in ("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE")
          and not q.upper().startswith("CREATE SECRET")]
check("CREATE SECRET is refused by the rule (the database would accept it)", kind("CREATE SECRET s (TYPE s3)") == "refused"
      and kind("CREATE TEMPORARY SECRET s (TYPE s3)") == "refused")
passed = []
for q in writes:
    try:
        c.execute(q); passed.append(q)
    except Exception:
        pass
check("a read-only DuckDB connection refuses every write of the list", not passed, passed)
check("and the table is unchanged", c.execute("SELECT count(*), sum(a) FROM t").fetchall() == [(1, 1)])
print(f"\n{'ALL PASSED' if not FAIL else str(len(FAIL)) + ' FAILED: ' + '; '.join(FAIL)}")
sys.exit(1 if FAIL else 0)
