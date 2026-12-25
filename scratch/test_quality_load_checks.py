#!/usr/bin/env python3
"""Quality checks while loading (design docs/superpowers/specs/2026-12-25-quality-checks-while-loading-design.md): a row-level rule's
`on_load` setting (off / warn / skip / stop), its per-row expression, a batch checked against the rules, and a real file ingestion
pipeline that warns, rejects rows into <target>_rejected (with the target's tags) or stops the load.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh quality_load_checks
Throwaway warehouse."""
import datetime, json, os, sqlite3, sys, tempfile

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


def section_batch():
    print("2. checking one batch")
    from web import quality_load as ql
    R = lambda rid, kind, col, params, act: {"id": rid, "kind": kind, "column": col, "params": params, "on_load": act,
                                             "text": quality.describe_rule({"kind": kind, "column": col, "params": params})}
    warn = R("w", "range", "amount", {"min": 0, "max": None}, "warn")
    skip = R("s", "not_null", "name", {"max_pct": 0}, "skip")
    stop = R("x", "custom", None, {"condition": "qty < 100"}, "stop")
    def batch(rows):
        return pa.RecordBatch.from_pylist(rows, schema=pa.schema([("order_id", pa.int64()), ("name", pa.string()),
                                                                 ("amount", pa.float64()), ("qty", pa.int64())]))
    rows = [{"order_id": 1, "name": "a", "amount": 1.0, "qty": 1}, {"order_id": 2, "name": None, "amount": 2.0, "qty": 1},
            {"order_id": 3, "name": "c", "amount": -5.0, "qty": 1}, {"order_id": 4, "name": None, "amount": -1.0, "qty": 2},
            {"order_id": 5, "name": "e", "amount": 3.0, "qty": 3}]
    bc = ql.BatchCheck([warn, skip, stop])
    good, bad = bc.check(batch(rows))
    check("good rows: those failing nothing or only a warn rule", good.column("order_id").to_pylist() == [1, 3, 5], good and good.to_pylist())
    check("rejected rows: those failing a skip rule", bad.column("order_id").to_pylist() == [2, 4], bad and bad.to_pylist())
    fr = bad.column("_failed_rules").to_pylist()
    check("...each names the rules it failed", "name is never empty" in fr[0] and "amount at least 0" in fr[1] and "name is never empty" in fr[1], fr)
    check("...the rejected rows keep every column", bad.schema.names == ["order_id", "name", "amount", "qty", "_failed_rules"], bad.schema.names)
    check("rows warned: failing only warn rules", bc.rows_warned == 1 and bc.rows_skipped == 2, (bc.rows_warned, bc.rows_skipped))
    good, bad = bc.check(batch([{"order_id": 6, "name": None, "amount": 1.0, "qty": 1}]))
    res = {r["rule_id"]: r for r in bc.results()}
    check("results count over both batches", res["s"]["value"] == 3 and res["s"]["status"] == "FAIL" and res["w"]["value"] == 2
          and res["x"]["status"] == "PASS" and res["x"]["value"] == 0, res)
    e = raises(ql.LoadStopped, bc.check, batch([{"order_id": 7, "name": "g", "amount": 1.0, "qty": 100}]))
    check("a stop rule failing stops the load, naming the rule", bool(e) and "qty < 100" in str(e), e)
    check("...without the row's values", "100" not in str(e).replace("qty < 100", ""), e)

    price = R("p", "range", "price", {"min": 0, "max": None}, "stop")
    e = raises(ql.LoadStopped, ql.BatchCheck([price]).check, batch(rows))
    check("missing_column_stop: stops, naming the rule and the column", bool(e) and "price" in str(e), e)
    bc = ql.BatchCheck([dict(price, on_load="warn")])
    good, bad = bc.check(batch(rows))
    r = bc.results()[0]
    check("missing_column_warn: every row lands, reported as ERROR", good.num_rows == 5 and bad is None and r["status"] == "ERROR"
          and "price" in (r["message"] or ""), (good.num_rows, bad, r))
    bad_cast = R("c", "custom", None, {"condition": "CAST(name AS INTEGER) > 0"}, "skip")
    bc = ql.BatchCheck([bad_cast])
    good, bad = bc.check(batch(rows))
    r = bc.results()[0]
    check("custom_error_counts_failed: every row rejected, ERROR", good is None and bad.num_rows == 5 and r["status"] == "ERROR", (good, bad, r))
    check("...the message has no value from the data", "'a'" not in (r["message"] or "") and "e" != r["message"], r["message"])
    bc = ql.BatchCheck([warn])
    good, bad = bc.check(batch(rows[:1]))
    check("a clean batch: all good, nothing rejected", good.num_rows == 1 and bad is None and bc.results()[0]["status"] == "PASS")


def section_pipeline():
    print("3. in a file ingestion pipeline")
    from web import autoloader, volumes
    from web.governance import tags
    autoloader.init_autoloader_db()
    T = "lt"
    write_deltalake(f"{WH}/dbo/{T}", pa.table({"order_id": [0], "name": ["seed"], "amount": [1.0], "qty": [1], "email": ["s@x"]}))
    ref = f"warehouse.dbo.{T}"
    for key in ("pii", "klass"):
        try:
            tags.create_definition(key)
        except ValueError:
            pass                                        # pii is one of the default definitions
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name=T, column_name="email", tag_key="pii", tag_value="email")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name=T, tag_key="klass", tag_value="x")
    volumes.create_volume("warehouse", "raw", "qv")
    vol_dir = volumes.resolve_volume_posix_path("/Volumes/warehouse/raw/qv")
    pipe = autoloader.create_pipeline({"name": "qload", "source_volume_path": "/Volumes/warehouse/raw/qv", "file_pattern": "*",
                                       "target_table": T, "ingest_mode": "append", "schema_evolution": "addNewColumns"})
    HEAD = "order_id,name,amount,qty,email\n"
    def drop(name, body):
        with open(os.path.join(vol_dir, name), "w") as f:
            f.write(HEAD + body)
    def ids(table=T):
        path = f"{WH}/dbo/{table}"
        return sorted(DeltaTable(path).to_pyarrow_table().column("order_id").to_pylist()) if os.path.isdir(path + "/_delta_log") else []
    def hist(name):
        return next((h for h in autoloader.get_pipeline_history(pipe["id"]) if h["file_path"].endswith(name)), {})
    def load_runs():
        with quality._conn() as c:
            return c.execute("SELECT count(*) FROM quality_runs WHERE ref = ? AND triggered_by = 'load:qload'", (ref,)).fetchone()[0]
    rid = quality.add_rule(ref, {"kind": "not_null", "column": "name", "params": {"max_pct": 0}, "on_load": "skip"}, ADMIN)["id"]
    def set_action(act):
        quality.update_rule(rid, {"kind": "not_null", "column": "name", "params": {"max_pct": 0}, "on_load": act}, ADMIN)

    drop("f1.csv", "1,a,1.0,1,a@x\n2,,2.0,1,b@x\n3,c,3.0,1,c@x\n4,d,4.0,1,d@x\n")
    autoloader.run_pipeline_cycle(pipe["id"])
    check("skip: the good rows land", ids() == [0, 1, 3, 4], ids())
    rej = DeltaTable(f"{WH}/dbo/{T}_rejected").to_pyarrow_table().to_pylist() if os.path.isdir(f"{WH}/dbo/{T}_rejected") else []
    check("skip: the bad row is in lt_rejected (values as text)", [r["order_id"] for r in rej] == ["2"], rej)
    check("...with its file, the rules it failed and when", rej and rej[0]["_source_file"].endswith("f1.csv") and "name is never empty" in rej[0]["_failed_rules"]
          and rej[0]["_loaded_at"] and rej[0]["_source_hash"], rej)
    h = hist("f1.csv")
    check("skip: the history counts 3 loaded, 1 skipped", h.get("rows_ingested") == 3 and h.get("rows_skipped") == 1 and h.get("status") == "SUCCESS", h)
    check("skip: one load run", load_runs() == 1, load_runs())
    got = {(a["column_name"], a["tag_key"], a["tag_value"]) for a in tags.list_assignments(catalog="warehouse", limit=5000)
           if a["schema_name"] == "dbo" and a["table_name"] == f"{T}_rejected"}
    check("rejected_tags_before_write: the rejected table has the target's tags", ("email", "pii", "email") in got and ("", "klass", "x") in got, got)

    autoloader.reset_pipeline_checkpoints(pipe["id"])
    autoloader.run_pipeline_cycle(pipe["id"])
    rej = DeltaTable(f"{WH}/dbo/{T}_rejected").to_pyarrow_table().column("order_id").to_pylist()
    check("reload_no_duplicate_rejects: loading the file again keeps one rejected row", rej == ["2"], rej)
    base = ids()

    set_action("warn")
    drop("f2.csv", "5,e,1.0,1,e@x\n6,,1.0,1,f@x\n")
    autoloader.run_pipeline_cycle(pipe["id"])
    check("warn: every row lands", ids() == sorted(base + [5, 6]), ids())
    check("warn: the history counts 1 warned", hist("f2.csv").get("rows_warned") == 1 and hist("f2.csv").get("rows_skipped") == 0, hist("f2.csv"))
    base = ids()

    set_action("stop")
    runs = load_runs()
    drop("f3.csv", "7,g,1.0,1,g@x\n8,,1.0,1,h@x\n")
    autoloader.run_pipeline_cycle(pipe["id"])
    h = hist("f3.csv")
    check("stop: nothing of the file lands", ids() == base, ids())
    check("stop: the file is quarantined naming the rule", h.get("status") == "QUARANTINED" and "name is never empty" in (h.get("error_message") or ""), h)
    check("stop: a load run is recorded", load_runs() == runs + 1, load_runs())
    res = autoloader.run_pipeline_cycle(pipe["id"])
    check("stop: the next cycle does not retry it", ids() == base and res.get("files_ingested") == 0 and "files_ingested" in res
          and hist("f3.csv").get("ingested_at") == h.get("ingested_at") and load_runs() == runs + 1, (res, hist("f3.csv")))

    set_action("off")
    runs = load_runs()
    drop("f4.csv", "9,,1.0,1,i@x\n")
    autoloader.run_pipeline_cycle(pipe["id"])
    check("off_means_unchecked: the bad row lands", 9 in ids() and load_runs() == runs, (ids(), load_runs()))

    set_action("warn")
    runs = load_runs()
    drop("f5.csv", "10,j,1.0,1,j@x\n")
    autoloader.run_pipeline_cycle(pipe["id"])
    check("a clean file: no load run", 10 in ids() and load_runs() == runs, (ids(), load_runs()))
    staging = f"{WH}/.metadata/autoloader_staging/{pipe['id']}"
    check("no staging file is left behind", not os.path.isdir(staging) or not os.listdir(staging), os.listdir(staging) if os.path.isdir(staging) else "")


def section_review():
    print("4. the final review's findings")
    from web import autoloader, volumes
    from web.governance import tags, store
    autoloader.init_autoloader_db()
    HEAD = "order_id,name,amount,qty,email\n"
    def setup(table, vol, mode="append", seed=True):
        if seed:
            write_deltalake(f"{WH}/dbo/{table}", pa.table({"order_id": [0], "name": ["seed"], "amount": [1.0], "qty": [1], "email": ["s@x"]}))
        volumes.create_volume("warehouse", "raw", vol)
        d = volumes.resolve_volume_posix_path(f"/Volumes/warehouse/raw/{vol}")
        p = autoloader.create_pipeline({"name": f"p_{vol}", "source_volume_path": f"/Volumes/warehouse/raw/{vol}", "file_pattern": "*",
                                        "target_table": table, "ingest_mode": mode, "schema_evolution": "addNewColumns"})
        return p, d
    def drop(d, name, text):
        with open(os.path.join(d, name), "w") as f:
            f.write(text)
    def ids(table):
        return sorted(DeltaTable(f"{WH}/dbo/{table}").to_pyarrow_table().column("order_id").to_pylist())
    def rejected(table):
        path = f"{WH}/dbo/{table}_rejected"
        return DeltaTable(path).to_pyarrow_table().to_pylist() if os.path.isdir(path + "/_delta_log") else []
    def hist(p, name):
        return next((h for h in autoloader.get_pipeline_history(p["id"]) if h["file_path"].endswith(name)), {})
    def rule(table, kind="not_null", column="name", params=None, act="skip"):
        return quality.add_rule(f"warehouse.dbo.{table}", {"kind": kind, "column": column, "params": params or {"max_pct": 0}, "on_load": act}, ADMIN)
    def rej_tags(table):
        with store.get_db() as c:
            return {(r[0], r[1], r[2]) for r in c.execute("SELECT column_name, tag_key, tag_value FROM object_tags WHERE catalog = 'warehouse' "
                                                          "AND schema_name = 'dbo' AND table_name = ?", (f"{table}_rejected",))}

    # 1. a catalog with more than 5,000 tags: the target's own tags are still found
    p, d = setup("t1", "rv1")
    with store.get_db() as c:
        c.executemany("INSERT INTO object_tags (catalog, schema_name, table_name, column_name, tag_key, tag_value, created_by, created_at) "
                      "VALUES ('warehouse', 'aaa', ?, 'x', 'klass', 'y', 'test', '2026-01-01')", [(f"t{i}",) for i in range(5001)])
        c.commit()
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="t1", column_name="email", tag_key="pii", tag_value="email")
    rule("t1")
    drop(d, "a.csv", HEAD + "1,,1.0,1,a@x\n2,b,1.0,1,b@x\n")
    autoloader.run_pipeline_cycle(p["id"])
    check("tags_past_5000: the rejected table still gets the target's column tag", ("email", "pii", "email") in rej_tags("t1"), rej_tags("t1"))

    # 2. a tag added to the target later reaches the rejected table at the next checked file
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="t1", column_name="name", tag_key="pii", tag_value="name")
    drop(d, "b.csv", HEAD + "3,c,1.0,1,c@x\n")
    autoloader.run_pipeline_cycle(p["id"])
    check("later_tags: a tag added to the target reaches the rejected table at the next file", ("name", "pii", "name") in rej_tags("t1"), rej_tags("t1"))

    # 3. stop on a remote source whose rule text looks like a network error: quarantined, not retried forever
    class FakeRemote:
        def __init__(self, path):
            self.size, self.rel_key, self.url, self.bucket = os.path.getsize(path), os.path.basename(path), path, "b"
    quarantined = []
    class FakeModule:
        @staticmethod
        def fingerprint(r): return "fp-" + r.rel_key
        @staticmethod
        def configure_duckdb(duck, conn, bucket=None): pass
        @staticmethod
        def quarantine(pipeline, r): quarantined.append(r.rel_key)
    autoloader.REMOTE_SOURCE_MAP["fake"] = FakeModule
    write_deltalake(f"{WH}/dbo/t3", pa.table({"order_id": [0], "connection_id": [1]}))
    quality.add_rule("warehouse.dbo.t3", {"kind": "custom", "params": {"condition": "connection_id < 100"}, "on_load": "stop"}, ADMIN)
    p3 = autoloader.create_pipeline({"name": "p_remote", "source_volume_path": "/Volumes/warehouse/raw/rv1", "file_pattern": "*",
                                     "target_table": "t3", "ingest_mode": "append", "schema_evolution": "addNewColumns"})
    src = os.path.join(TMP, "remote.csv")
    with open(src, "w") as f:
        f.write("order_id,connection_id\n1,500\n")
    res = autoloader.process_single_file(autoloader.get_pipeline(p3["id"]), src, TMP, remote=FakeRemote(src), remote_conn={}, remote_kind="fake")
    check("remote_stop: a stopped remote file is quarantined, not FAILED", res.get("status") == "QUARANTINED" and quarantined == ["remote.csv"], (res, quarantined))

    # 4. a file whose columns differ from the rejected table keeps its rejected rows
    drop(d, "c.csv", "order_id,name,amount,qty,email,extra\n4,,abc,1,d@x,z\n")
    autoloader.run_pipeline_cycle(p["id"])
    h = hist(p, "c.csv")
    got = [r["order_id"] for r in rejected("t1")]
    check("schema_change: the rejected row of a file with other columns is kept", h.get("status") == "SUCCESS" and not h.get("error_message")
          and len(got) == 2, (h, got))

    # 5. overwrite mode: a file whose rows are all rejected does not empty the table
    p5, d5 = setup("t5", "rv5", mode="overwrite")
    rule("t5")
    drop(d5, "a.csv", HEAD + "1,a,1.0,1,a@x\n2,b,1.0,1,b@x\n")
    autoloader.run_pipeline_cycle(p5["id"])
    before = ids("t5")
    drop(d5, "b.csv", HEAD + "3,,1.0,1,c@x\n")
    autoloader.run_pipeline_cycle(p5["id"])
    h = hist(p5, "b.csv")
    check("overwrite_all_rejected: the table is not emptied, the file is stopped", ids("t5") == before == [1, 2] and h.get("status") == "QUARANTINED",
          (before, ids("t5"), h))

    # 6. many load runs do not hide a rule's scheduled status, and are capped on their own
    write_deltalake(f"{WH}/dbo/t6", pa.table({"order_id": [1, 2], "name": ["a", None], "amount": [1.0, 2.0], "qty": [1, 1], "email": ["a", "b"]}))
    r6 = rule("t6", act="warn")
    quality.run_table("warehouse.dbo.t6", ADMIN, "test")
    for _ in range(130):
        quality.record_load_run("warehouse.dbo.t6", "p6", [{"rule_id": r6["id"], "status": "FAIL", "value": 1, "message": None}])
    v = quality.view("warehouse.dbo.t6", ADMIN)
    last = v["rules"][0]["last"]
    check("many_load_runs: the rule's status is still its scheduled run", last is not None and last["status"] == "FAIL" and not last.get("load"), last)
    with quality._conn() as c:
        loads = c.execute("SELECT count(*) FROM quality_runs WHERE ref = 'warehouse.dbo.t6' AND triggered_by LIKE 'load:%'").fetchone()[0]
        sched = c.execute("SELECT count(*) FROM quality_runs WHERE ref = 'warehouse.dbo.t6' AND triggered_by NOT LIKE 'load:%'").fetchone()[0]
    check("...load runs are capped on their own (100), the scheduled run stays", loads == quality.MAX_LOAD_RUNS == 100 and sched == 1, (loads, sched))

    # 7. a quality.db without the quality tables (another module opened the file first): files still load, no rules
    empty = os.path.join(TMP, "empty_quality.db")
    sqlite3.connect(empty).close()
    real = quality._db_path
    quality._db_path = lambda: empty
    try:
        check("empty_db: no rules when the database has no tables", quality.load_rules("warehouse.dbo.t1") == [])
        p7, d7 = setup("t7", "rv7")
        drop(d7, "a.csv", HEAD + "1,,1.0,1,a@x\n")
        autoloader.run_pipeline_cycle(p7["id"])
        check("...and a file still loads", hist(p7, "a.csv").get("status") == "SUCCESS" and ids("t7") == [0, 1], (hist(p7, "a.csv"), ids("t7")))
    finally:
        quality._db_path = real


def section_editor_sees_new_tables():
    print("5. tables a pipeline creates are visible in the SQL editor at once (shared connection opened BEFORE the load)")
    from fastapi.testclient import TestClient
    from web import autoloader, volumes
    autoloader.init_autoloader_db()
    client = TestClient(app_module.app)
    H = {"Authorization": "Bearer " + auth.create_access_token(ADMIN)}

    def sql(q):
        r = client.post("/api/sql/execute", json={"query": q}, headers=H)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return r.status_code, body

    st, body = sql("SELECT count(*) AS n FROM warehouse.dbo.orders")
    check("(the editor's shared connection is open before the load)", st == 200 and body.get("success") is not False, (st, body))
    volumes.create_volume("warehouse", "raw", "ev")
    d = volumes.resolve_volume_posix_path("/Volumes/warehouse/raw/ev")
    p = autoloader.create_pipeline({"name": "p_ev", "source_volume_path": "/Volumes/warehouse/raw/ev", "file_pattern": "*",
                                    "target_table": "ev_new", "ingest_mode": "append", "schema_evolution": "addNewColumns"})
    with open(os.path.join(d, "a.csv"), "w") as f:
        f.write("order_id,name\n1,a\n2,b\n")
    autoloader.run_pipeline_cycle(p["id"])                       # the first load creates the target table
    st, body = sql("SELECT count(*) AS n FROM warehouse.dbo.ev_new")
    rows = body.get("rows") or []
    check("a target table made by a pipeline's first load is found by the editor", st == 200 and rows and list(rows[0].values())[0] == 2, (st, body))
    quality.add_rule("warehouse.dbo.ev_new", {"kind": "not_null", "column": "name", "params": {"max_pct": 0}, "on_load": "skip"}, ADMIN)
    with open(os.path.join(d, "b.csv"), "w") as f:
        f.write("order_id,name\n3,\n4,d\n")
    autoloader.run_pipeline_cycle(p["id"])                       # creates ev_new_rejected
    st, body = sql("SELECT order_id FROM warehouse.dbo.ev_new_rejected")
    rows = body.get("rows") or []
    check("the _rejected table made by a load is found by the editor", st == 200 and [str(list(r.values())[0]) for r in rows] == ["3"], (st, body))


SECTIONS = [("rules", section_rules), ("batch", section_batch), ("pipeline", section_pipeline), ("review", section_review),
            ("editor", section_editor_sees_new_tables)]
for name, fn in SECTIONS:
    if len(sys.argv) > 1 and name not in sys.argv[1:]:
        continue
    fn()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
