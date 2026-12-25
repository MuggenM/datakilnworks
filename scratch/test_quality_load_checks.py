#!/usr/bin/env python3
"""Quality checks while loading (design docs/superpowers/specs/2026-12-25-quality-checks-while-loading-design.md): a row-level rule's
`on_load` setting (off / warn / skip / stop), its per-row expression, a batch checked against the rules, and a real file ingestion
pipeline that warns, rejects rows into <target>_rejected (with the target's tags) or stops the load.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh quality_load_checks
Throwaway warehouse."""
import datetime, json, os, sys, tempfile

TMP = tempfile.mkdtemp(prefix="qcl_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


def raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc as e:
        return str(e) or True
    except Exception as other:
        print(f"      (raised {type(other).__name__}: {other})")
        return False
    return False


import duckdb  # noqa: E402
import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake, DeltaTable  # noqa: E402
write_deltalake(f"{WH}/dbo/orders", pa.table({"order_id": [1], "name": ["seed"], "amount": [1.0], "qty": [1], "email": ["a@x"]}))

from web import auth  # noqa: E402
import web.app as app_module  # noqa: E402,F401
from web import quality  # noqa: E402
from web.quality import QualityError  # noqa: E402
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
ADMIN = auth.get_user_by_username("admin")
quality.init_quality_db()
REF = "warehouse.dbo.orders"
COLS = {"order_id": "BIGINT", "name": "VARCHAR", "amount": "DOUBLE", "qty": "BIGINT", "email": "VARCHAR"}


def clear_rules():
    for r in quality.list_rules(REF):
        quality.delete_rule(r["id"], ADMIN)


def section_rules():
    print("1. the when-loading setting and per-row expressions")
    r = quality.clean_rule({"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "skip"}, COLS)
    check("clean_rule keeps on_load", r.get("on_load") == "skip", r)
    r = quality.clean_rule({"kind": "range", "column": "amount", "params": {"min": 0}}, COLS)
    check("on_load is off by default", r.get("on_load") == "off", r)
    check("an unknown action is refused", raises(QualityError, quality.clean_rule,
          {"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "later"}, COLS))
    for kind, params, col in (("row_count", {"min": 1}, None), ("unique", {}, "order_id"), ("freshness", {"max_hours": 2}, None)):
        e = raises(QualityError, quality.clean_rule, {"kind": kind, "column": col, "params": params, "on_load": "stop"}, COLS)
        check(f"{kind} cannot check while loading", bool(e), e)
    e = raises(QualityError, quality.clean_rule, {"kind": "not_null", "column": "name", "params": {"max_pct": 5}, "on_load": "warn"}, COLS)
    check("a percentage rule cannot check single rows", bool(e) and "percentage" in str(e), e)
    check("...an off percentage rule is fine", quality.clean_rule({"kind": "not_null", "column": "name", "params": {"max_pct": 5}}, COLS)["on_load"] == "off")

    clear_rules()
    added = quality.add_rule(REF, {"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "skip"}, ADMIN)
    check("add_rule stores on_load", quality.list_rules(REF)[0].get("on_load") == "skip", quality.list_rules(REF))
    check("load_rules lists it", [x["id"] for x in quality.load_rules(REF)] == [added["id"]], quality.load_rules(REF))
    quality.update_rule(added["id"], {"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "off"}, ADMIN)
    check("update_rule to off: no load rules", quality.load_rules(REF) == [], quality.load_rules(REF))

    con = duckdb.connect()
    con.execute("CREATE TABLE b AS SELECT * FROM (VALUES (1, 'a', 1.0), (2, 'b', -1.0), (3, NULL, NULL)) t(order_id, name, amount)")
    types = {"order_id": "INTEGER", "name": "VARCHAR", "amount": "DOUBLE"}
    def failing(rule):
        e = quality.row_fails_sql(rule, types)
        return [r[0] for r in con.execute(f"SELECT order_id FROM b WHERE {e} ORDER BY order_id").fetchall()]
    check("range min 0 fails only the negative row", failing({"kind": "range", "column": "amount", "params": {"min": 0, "max": None}}) == [2])
    check("not_null fails only the empty row", failing({"kind": "not_null", "column": "name", "params": {"max_pct": 0}}) == [3])
    check("accepted_values on text fails the other value", failing({"kind": "accepted_values", "column": "name", "params": {"values": ["a", "c"]}}) == [2])
    check("accepted_values on a number column: '1' accepts 1.0",
          failing({"kind": "accepted_values", "column": "amount", "params": {"values": ["1"]}}) == [2])
    check("custom fails where the condition is false or empty", failing({"kind": "custom", "column": None, "params": {"condition": "amount > 0"}}) == [2, 3])
    check("a column name is quoted", '"amount"' in quality.row_fails_sql({"kind": "range", "column": "amount", "params": {"min": 0}}, types))

    clear_rules()
    rid = quality.add_rule(REF, {"kind": "range", "column": "amount", "params": {"min": 0}, "on_load": "warn"}, ADMIN)["id"]
    with quality._conn() as c:
        state = c.execute("SELECT state FROM quality_tables WHERE ref = ?", (REF,)).fetchone()[0]
        n0 = c.execute("SELECT count(*) FROM quality_runs WHERE ref = ?", (REF,)).fetchone()[0]
    check("all passing: no load run", quality.record_load_run(REF, "p1", [{"rule_id": rid, "status": "PASS", "value": 0, "message": None}]) is None)
    run = quality.record_load_run(REF, "p1", [{"rule_id": rid, "status": "FAIL", "value": 2, "message": None}])
    with quality._conn() as c:
        row = c.execute("SELECT triggered_by FROM quality_runs WHERE id = ?", (run,)).fetchone()
        n1 = c.execute("SELECT count(*) FROM quality_runs WHERE ref = ?", (REF,)).fetchone()[0]
        state2 = c.execute("SELECT state FROM quality_tables WHERE ref = ?", (REF,)).fetchone()[0]
    check("a failing rule: one load run marked load:p1", row and row[0] == "load:p1" and n1 == n0 + 1, (row, n0, n1))
    check("...and the table's state is unchanged", state2 == state, (state, state2))


SECTIONS = [("rules", section_rules)]
for name, fn in SECTIONS:
    if len(sys.argv) > 1 and name not in sys.argv[1:]:
        continue
    fn()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
