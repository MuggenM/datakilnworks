#!/usr/bin/env python3
"""App forms that write records (design docs/superpowers/specs/2026-12-28-app-forms-design.md): the definition stored on a Form /
Editable table block, value parsing, the writer, rights and governance, the routes and the app rules. Throwaway WAREHOUSE_DIR,
real Delta tables, TestClient.
    CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh app_forms"""
import datetime, decimal, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="appforms_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata", "finance"):
    os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import pyarrow as pa
from deltalake import write_deltalake, DeltaTable

BUDGET = f"{WH}/finance/budget"
write_deltalake(BUDGET, pa.table({
    "line_id": pa.array([1, 2], pa.int64()),
    "cost_center": pa.array(["CC10", "CC20"]),
    "amount": pa.array([decimal.Decimal("10.50"), decimal.Decimal("20.00")], pa.decimal128(12, 2)),
    "booked_on": pa.array([datetime.date(2026, 1, 5), datetime.date(2026, 2, 1)]),
    "approved": pa.array([False, True]),
    "reason": pa.array(["a", "b"]),
    "submitted_by": pa.array(["seed", "seed"]),
    "submitted_at": pa.array([datetime.datetime(2026, 1, 1), datetime.datetime(2026, 1, 1)], pa.timestamp("us", tz="UTC")),
    "tags": pa.array([["x"], ["y"]]),
    "status": pa.array(["pending", "pending"]),
}))
STRICT = f"{WH}/finance/strict"
write_deltalake(STRICT, pa.table({"id": pa.array([1], pa.int64()), "name": pa.array(["n"])},
                                 schema=pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("name", pa.string())])))

FAIL = []


def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""))
    if not c:
        FAIL.append(n)


def refused(fn, *a, **k):
    from web import app_forms
    try:
        fn(*a, **k)
        return False
    except app_forms.FormError:
        return True


def form(**over):
    f = {"target": "warehouse.finance.budget", "mode": "insert",
         "fields": [{"column": "cost_center", "label": "Cost center", "type": "select", "options": ["CC10", "CC20"], "required": True},
                    {"column": "amount", "label": "Amount", "type": "number", "min": -1000000, "max": 1000000, "required": True},
                    {"column": "reason", "label": "Reason", "type": "text", "max_length": 500}],
         "fixed": {"submitted_by": "$user", "submitted_at": "$now"}}
    f.update(over)
    return {"id": "w_form1", "type": "form", "title": "Add", "form": f}


def main():
    from web import app_forms as af

    print("1. the definition")
    c = af.clean_form(form(), None)
    check("a valid insert form is kept", c["mode"] == "insert" and [x["column"] for x in c["fields"]] == ["cost_center", "amount", "reason"], c)
    check("...labels and limits kept", c["fields"][1]["min"] == -1000000 and c["fields"][2]["max_length"] == 500, c["fields"])
    check("a column in another case is stored as the table spells it",
          af.clean_form(form(fields=[{"column": "COST_CENTER", "type": "text"}], fixed={}), None)["fields"][0]["column"] == "cost_center")
    check("an unknown column is refused", refused(af.clean_form, form(fields=[{"column": "nope", "type": "text"}]), None))
    check("a text field on a number column is refused", refused(af.clean_form, form(fields=[{"column": "line_id", "type": "text"}]), None))
    check("a field on a list column is refused", refused(af.clean_form, form(fields=[{"column": "tags", "type": "text"}]), None))
    check("a date field on a date column is fine", af.clean_form(form(fields=[{"column": "booked_on", "type": "date"}], fixed={}), None))
    check("a boolean field on a text column is refused", refused(af.clean_form, form(fields=[{"column": "reason", "type": "boolean"}]), None))
    check("a column twice is refused", refused(af.clean_form, form(fixed={"reason": "$user"}), None))
    check("a NOT NULL column left out of an insert form is refused",
          refused(af.clean_form, form(target="warehouse.finance.strict", fields=[{"column": "name", "type": "text"}], fixed={}), None))
    check("...covered by a required field it is fine",
          af.clean_form(form(target="warehouse.finance.strict", fields=[{"column": "id", "type": "integer", "required": True},
                                                                         {"column": "name", "type": "text"}], fixed={}), None))
    check("an update form needs a key", refused(af.clean_form, form(mode="update"), None))
    check("a key column cannot also be a field", refused(af.clean_form, form(mode="update", key=["line_id"],
          fields=[{"column": "line_id", "type": "integer"}], fixed={}), None))
    check("an update form with a key is fine", af.clean_form(form(mode="update", key=["line_id"], fixed={}), None)["key"] == ["line_id"])
    check("a delete form needs allow_delete", refused(af.clean_form, form(mode="delete", key=["line_id"], fields=[], fixed={}), None))
    check("...with it, it is fine", af.clean_form(form(mode="delete", key=["line_id"], fields=[], fixed={}, allow_delete=True), None)["mode"] == "delete")
    check("an unknown mode is refused", refused(af.clean_form, form(mode="replace"), None))
    check("51 fields are refused", refused(af.clean_form, form(fields=[{"column": "reason", "type": "text"}] * 51), None))
    check("201 options are refused", refused(af.clean_form, form(fields=[{"column": "reason", "type": "select",
                                                                          "options": [str(i) for i in range(201)]}]), None))
    check("a fixed value with an unknown variable is refused", refused(af.clean_form, form(fixed={"submitted_by": "$bogus"}), None))
    check("a literal fixed value that does not fit the column is refused", refused(af.clean_form, form(fixed={"approved": "maybe"}), None))
    check("the portal catalog is refused", refused(af.clean_form, form(target="portal.x.y"), None))
    check("a missing table is refused", refused(af.clean_form, form(target="warehouse.finance.nope"), None))
    check("a reserved schema is refused", refused(af.clean_form, form(target="warehouse.volumes.x"), None))
    check("a two-part target is refused", refused(af.clean_form, form(target="finance.budget"), None))
    check("own_rows_column must exist", refused(af.clean_form, form(mode="update", key=["line_id"], own_rows_column="nope", fixed={}), None))
    e = af.clean_editable({"id": "w_tab", "type": "editable_table", "title": "Lines", "query": "SELECT * FROM warehouse.finance.budget",
                           "edit_form": "w_up", "delete_form": "w_del"}, {"w_up": "update", "w_del": "delete"})
    check("an editable table names its edit and delete forms", e["edit_form"] == "w_up" and e["delete_form"] == "w_del", e)
    check("an editable table cannot edit with an insert form",
          refused(af.clean_editable, {"id": "w_tab", "type": "editable_table", "query": "SELECT 1", "edit_form": "w_ins"}, {"w_ins": "insert"}))
    check("...or name a form that is not there",
          refused(af.clean_editable, {"id": "w_tab", "type": "editable_table", "query": "SELECT 1", "edit_form": "w_x"}, {}))
    check("...or delete with an update form",
          refused(af.clean_editable, {"id": "w_tab", "type": "editable_table", "query": "SELECT 1", "edit_form": "w_up", "delete_form": "w_up"},
                  {"w_up": "update"}))

    print("2. values and literals")
    text = {"column": "reason", "type": "text", "max_length": 500}
    for raw in ("'); DROP TABLE finance.budget; --", "naïve ☕ 名前", "$user", ":other"):
        check(f"text {raw[:20]!r} is kept exactly", af.parse_value(text, "string", raw) == raw)
    check("text over its max_length is refused", refused(af.parse_value, text, "string", "x" * 501))
    check("text over 10,000 is refused even without a limit", refused(af.parse_value, {"column": "r", "type": "text", "max_length": 20000}, "string", "x" * 10001))
    check("a NUL in text is refused", refused(af.parse_value, text, "string", "a\x00b"))
    num = {"column": "amount", "type": "number", "min": -10, "max": 10}
    check("'12abc' is no number", refused(af.parse_value, num, "decimal(12,2)", "12abc"))
    check("NaN and infinity are refused", refused(af.parse_value, num, "double", "nan") and refused(af.parse_value, num, "double", "inf"))
    check("a number above max is refused", refused(af.parse_value, num, "double", 11))
    check("'2.5' for a decimal column is Decimal('2.5')", af.parse_value(num, "decimal(12,2)", "2.5") == decimal.Decimal("2.5"))
    check("too many decimals for the column are refused", refused(af.parse_value, num, "decimal(12,2)", "2.555"))
    i = {"column": "line_id", "type": "integer"}
    check("'7' for an integer column is 7", af.parse_value(i, "long", "7") == 7)
    check("'7.5' is no integer", refused(af.parse_value, i, "long", "7.5"))
    check("an integer beyond the column's range is refused", refused(af.parse_value, i, "integer", 2 ** 31))
    check("a boolean True / 'true'", af.parse_value({"column": "approved", "type": "boolean"}, "boolean", "true") is True
          and af.parse_value({"column": "approved", "type": "boolean"}, "boolean", False) is False)
    check("'yes' is no boolean", refused(af.parse_value, {"column": "approved", "type": "boolean"}, "boolean", "yes"))
    check("a date", af.parse_value({"column": "booked_on", "type": "date"}, "date", "2026-03-01") == datetime.date(2026, 3, 1))
    check("'2026-13-01' is no date", refused(af.parse_value, {"column": "booked_on", "type": "date"}, "date", "2026-13-01"))
    sel = {"column": "cost_center", "type": "select", "options": ["CC10", "CC20"]}
    check("a select value outside the options is refused", refused(af.parse_value, sel, "string", "CC99"))
    check("a select value inside them is kept", af.parse_value(sel, "string", "CC20") == "CC20")
    check("a missing required value is refused", refused(af.parse_value, {"column": "reason", "type": "text", "required": True}, "string", ""))
    check("an empty optional value is None", af.parse_value(text, "string", "") is None)
    check("a list for a text field is refused", refused(af.parse_value, text, "string", ["a"]))
    check("a string literal doubles its quotes", af.literal("string", "it's") == "'it''s'")
    check("a date literal is cast", af.literal("date", datetime.date(2026, 3, 1)) == "CAST('2026-03-01' AS DATE)")
    check("a decimal literal", af.literal("decimal(12,2)", decimal.Decimal("2.50")) == "arrow_cast('2.50', 'Decimal128(12, 2)')", af.literal("decimal(12,2)", decimal.Decimal("2.50")))
    check("a boolean literal", af.literal("boolean", True) == "true")
    check("NULL", af.literal("string", None) == "NULL")
    check("an identifier is double-quoted", af.ident('we"ird') == '"we""ird"')
    check("a timestamp literal is UTC ISO text", af.literal("timestamp", datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc))
          == "'2026-03-01T12:00:00Z'")

    writer()


def rows(path=None):
    return sorted(DeltaTable(path or BUDGET).to_pyarrow_table().to_pylist(), key=lambda r: (r.get("line_id") or 0, str(r.get("reason"))))


def audit(action):
    import json, sqlite3
    c = sqlite3.connect(os.path.join(WH, ".metadata", "governance.db"))
    try:
        return [json.loads(r[0] or "{}") for r in c.execute("SELECT detail FROM governance_audit WHERE action = ?", (action,))]
    finally:
        c.close()


def writer():
    import uuid
    from web.governance import store
    store.init_governance_db()
    from web import app_forms as af, auth
    admin = auth.get_user_by_username("admin")
    dash = {"id": "dash_forms", "pages": [{"id": "p1", "title": "P1"}]}

    def w(**over):
        x = form(**over)
        x["form"] = af.clean_form(x, None)
        return x

    def go(widget, body, user=admin, dry_run=False):
        b = {"request_id": str(uuid.uuid4())}
        b.update(body)
        try:
            return af.submit(dash, widget, user, b, dry_run=dry_run)
        except af.FormError as exc:
            return {"error": str(exc), "status": exc.status}

    print("3. the writer")
    ins = w(fields=[{"column": "line_id", "type": "integer", "required": True},
                    {"column": "cost_center", "type": "select", "options": ["CC10", "CC20"], "required": True},
                    {"column": "amount", "type": "number"}, {"column": "reason", "type": "text"}])
    v0 = DeltaTable(BUDGET).version()
    marker = "unique-reason-" + uuid.uuid4().hex[:6]
    rid = str(uuid.uuid4())
    r = go(ins, {"request_id": rid, "values": {"line_id": "3", "cost_center": "CC20", "amount": "7.25", "reason": marker}})
    new = [x for x in rows() if x["line_id"] == 3]
    check("insert adds one row", r.get("success") and r.get("rows") == 1 and len(new) == 1, (r, new))
    check("...with the typed values", new and new[0]["amount"] == decimal.Decimal("7.25") and new[0]["reason"] == marker, new)
    check("...and the fixed columns filled by the server", new and new[0]["submitted_by"] == "admin" and new[0]["submitted_at"] is not None, new)
    check("...columns not in the form are empty", new and new[0]["approved"] is None and new[0]["tags"] is None, new)
    h = DeltaTable(BUDGET).history(1)[0]
    check("the commit carries app, form, user and request", h.get("dkw.app") == "dash_forms" and h.get("dkw.form") == "w_form1"
          and h.get("dkw.user") == "admin" and h.get("dkw.request") == rid, h)
    v1 = DeltaTable(BUDGET).version()
    r2 = go(ins, {"request_id": rid, "values": {"line_id": "3", "cost_center": "CC20", "amount": "7.25", "reason": marker}})
    check("the same request id again writes nothing and gives the same answer", DeltaTable(BUDGET).version() == v1 and r2 == r and v1 == v0 + 1, (r2, r))
    check("a bad request id is refused", go(ins, {"request_id": "x", "values": {"line_id": "4", "cost_center": "CC10"}}).get("status") == 400)
    check("a client value for a fixed column is refused", "filled in" in (go(ins, {"values": {"line_id": "4", "cost_center": "CC10",
          "submitted_by": "mallory"}}).get("error") or ""))
    check("an unknown field is refused", go(ins, {"values": {"line_id": "4", "cost_center": "CC10", "nope": 1}}).get("status") == 400)
    check("a select value outside the options is refused, nothing written",
          go(ins, {"values": {"line_id": "4", "cost_center": "CC99"}}).get("status") == 400 and DeltaTable(BUDGET).version() == v1)
    hostile = "'); DROP TABLE finance.budget; --"
    r = go(ins, {"values": {"line_id": "5", "cost_center": "CC10", "reason": hostile}})
    check("a hostile text is stored exactly as typed", r.get("success") and any(x["reason"] == hostile for x in rows()), r)
    r = go(ins, {"values": {"line_id": "6", "cost_center": "CC10"}}, dry_run=True)
    check("a dry run writes nothing", r.get("dry_run") and r.get("rows") == 1 and not any(x["line_id"] == 6 for x in rows()), r)

    up = w(mode="update", key=["line_id"], fields=[{"column": "reason", "type": "text"}, {"column": "approved", "type": "boolean"}], fixed={})
    r = go(up, {"key": {"line_id": 1}, "values": {"reason": "changed", "approved": True}, "before": {"reason": "a", "approved": False}})
    one = [x for x in rows() if x["line_id"] == 1][0]
    check("update changes the row by its key", r.get("success") and r.get("rows") == 1 and one["reason"] == "changed" and one["approved"] is True, (r, one))
    v = DeltaTable(BUDGET).version()
    r = go(up, {"key": {"line_id": 1}, "values": {"reason": "again"}, "before": {"reason": "a", "approved": False}})
    check("a stale before is a conflict and changes nothing", r.get("status") == 409 and DeltaTable(BUDGET).version() == v
          and [x for x in rows() if x["line_id"] == 1][0]["reason"] == "changed", r)
    check("update without before (not from its table) is refused", go(up, {"key": {"line_id": 1}, "values": {"reason": "x"}}).get("status") == 400)
    check("a missing row is a conflict", go(up, {"key": {"line_id": 99}, "values": {"reason": "x"}, "before": {"reason": "a", "approved": None}}).get("status") == 409)
    check("a key typed as text is parsed for the integer column", go(up, {"key": {"line_id": "1"}, "values": {"reason": "typed"},
          "before": {"reason": "changed", "approved": True}}).get("success"))
    check("a key that is not a number is refused", go(up, {"key": {"line_id": "one"}, "values": {"reason": "x"}, "before": {}}).get("status") == 400)
    write_deltalake(BUDGET, pa.table({"line_id": pa.array([2], pa.int64()), "reason": pa.array(["dup"])}), mode="append", schema_mode="merge")
    v = DeltaTable(BUDGET).version()
    r = go(up, {"key": {"line_id": 2}, "values": {"reason": "x"}, "before": {"reason": "b", "approved": True}})
    check("a key that matches several rows is refused, nothing written", r.get("status") == 400 and "several" in (r.get("error") or "")
          and DeltaTable(BUDGET).version() == v, r)

    ups = w(mode="upsert", key=["line_id"], fields=[{"column": "reason", "type": "text"}], fixed={"submitted_by": "$user"})
    r = go(ups, {"key": {"line_id": 7}, "values": {"reason": "first"}})
    check("upsert of a new key inserts", r.get("success") and [x["reason"] for x in rows() if x["line_id"] == 7] == ["first"], r)
    r = go(ups, {"key": {"line_id": 7}, "values": {"reason": "second"}})
    check("upsert of an existing key updates", r.get("success") and [x["reason"] for x in rows() if x["line_id"] == 7] == ["second"], r)
    r = go(ups, {"key": {"line_id": 7}, "values": {"reason": "third"}, "before": {"reason": "first"}})
    check("upsert from its table with a stale before is a conflict", r.get("status") == 409
          and [x["reason"] for x in rows() if x["line_id"] == 7] == ["second"], r)

    dl = w(mode="delete", key=["line_id"], fields=[], fixed={}, allow_delete=True)
    r = go(dl, {"key": {"line_id": 7}, "before": {}})
    check("delete removes the row", r.get("success") and r.get("rows") == 1 and not any(x["line_id"] == 7 for x in rows()), r)
    check("deleting it again is a conflict", go(dl, {"key": {"line_id": 7}, "before": {}}).get("status") == 409)

    own = w(mode="update", key=["line_id"], fields=[{"column": "reason", "type": "text"}], fixed={}, own_rows_column="submitted_by")
    r = go(own, {"key": {"line_id": 1}, "values": {"reason": "mine?"}, "before": {"reason": "typed"}})
    check("own rows only: a row submitted by someone else is refused", r.get("status") == 403, r)
    r = go(own, {"key": {"line_id": 3}, "values": {"reason": "mine"}, "before": {"reason": marker}})
    check("...the viewer's own row is changed", r.get("success"), r)

    write_deltalake(f"{WH}/finance/gone", pa.table({"a": pa.array([1], pa.int64()), "b": pa.array(["x"])}))
    g = form(target="warehouse.finance.gone", fields=[{"column": "b", "type": "text"}], fixed={})
    g["form"] = af.clean_form(g, None)
    import shutil
    shutil.rmtree(f"{WH}/finance/gone")
    write_deltalake(f"{WH}/finance/gone", pa.table({"a": pa.array([1], pa.int64())}))
    check("a table recreated without the form's column is refused cleanly", "no longer fits" in (go(g, {"values": {"b": "y"}}).get("error") or ""))

    a = audit("APP_WRITE")
    check("each write is audited", len(a) >= 6 and all(x.get("app") == "dash_forms" for x in a), len(a))
    check("...without the values", not any(marker in json_dump(x) or hostile in json_dump(x) for x in a))
    check("refusals are audited too, without values", audit("APP_WRITE_REFUSED") and not any("CC99" in json_dump(x) for x in audit("APP_WRITE_REFUSED")))
    check("dry runs are audited", audit("APP_WRITE_DRY_RUN"))

    rights()


def rights():
    import uuid
    from web import app_forms as af, auth, groups, warehouses
    from web.governance import policies, row_filters, tags
    print("4. rights and governance")
    os.makedirs(f"{WH}/catalogs/sales/dbo", exist_ok=True)
    write_deltalake(f"{WH}/catalogs/sales/dbo/orders", pa.table({
        "id": pa.array([1, 2], pa.int64()), "region": pa.array(["EU", "US"]), "note": pa.array(["n1", "n2"]),
        "secret": pa.array(["s1", "s2"])}))
    warehouses.create_catalog("Sales", "sales")
    users = {}
    for u in ("carol", "dave", "erin", "frank"):
        auth.create_user(u, "userpass1234", u.title(), role="user")
        users[u] = auth.get_user_by_username(u)
    dash = {"id": "dash_sales", "pages": [{"id": "p1", "title": "P1"}]}

    def w(**over):
        f = {"target": "sales.dbo.orders", "mode": "insert", "fields": [{"column": "id", "type": "integer", "required": True},
             {"column": "region", "type": "text"}, {"column": "note", "type": "text"}], "fixed": {}}
        f.update(over)
        x = {"id": "w_s", "type": "form", "form": f}
        x["form"] = af.clean_form(x, None)
        return x

    def go(widget, user, body):
        b = {"request_id": str(uuid.uuid4())}
        b.update(body)
        try:
            return af.submit(dash, widget, user, b)
        except af.FormError as exc:
            return {"error": str(exc), "status": exc.status}

    ins = w()
    nid = iter(range(100, 1000))
    r = go(ins, users["carol"], {"values": {"id": next(nid), "region": "EU"}})
    check("a viewer without rights on the table is refused (403)", r.get("status") == 403, r)
    groups.grant("table", "sales.dbo.orders", f"user:{users['carol']['id']}", "MODIFY", "admin")
    check("a table MODIFY grant lets the viewer write", go(ins, users["carol"], {"values": {"id": next(nid), "region": "EU"}}).get("success"))
    groups.grant("table", "sales.dbo.orders", f"user:{users['dave']['id']}", "SELECT", "admin")
    check("a SELECT-only grant is refused", go(ins, users["dave"], {"values": {"id": next(nid), "region": "EU"}}).get("status") == 403)
    groups.grant("schema", "sales.dbo", f"user:{users['erin']['id']}", "MODIFY", "admin")
    check("a schema MODIFY grant lets the viewer write", go(ins, users["erin"], {"values": {"id": next(nid), "region": "EU"}}).get("success"))
    g = groups.create_group("writers", "", "admin")
    groups.add_members(g["id"], [users["frank"]["id"]], "admin")
    groups.grant("table", "sales.dbo.orders", f"group:{g['id']}", "MODIFY", "admin")
    check("a group MODIFY grant lets a member write", go(ins, users["frank"], {"values": {"id": next(nid), "region": "EU"}}).get("success"))

    tags.set_tag(catalog="sales", schema_name="dbo", table_name="orders", column_name="secret", tag_key="pii", tag_value="name")
    mask = policies.create_policy({"name": "Hide secrets", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
    sec = w(fields=[{"column": "id", "type": "integer", "required": True}, {"column": "secret", "type": "text"}])
    r = go(sec, users["carol"], {"values": {"id": next(nid), "secret": "x"}})
    check("a field on a masked column is refused", r.get("status") == 403 and "masked" in (r.get("error") or ""), r)
    r = go(ins, users["carol"], {"values": {"id": next(nid), "region": "EU"}})
    check("a viewer with masked columns is refused by default", r.get("status") == 403 and "limited" in (r.get("error") or ""), r)
    check("...an exempt viewer (admin) still writes", go(ins, auth.get_user_by_username("admin"), {"values": {"id": next(nid), "region": "US"}}).get("success"))
    policies.delete_policy(mask["id"], "admin")

    try:
        tags.create_definition("scoped", "row scoped")
    except ValueError:
        pass
    tags.set_tag(catalog="sales", schema_name="dbo", table_name="orders", tag_key="scoped", tag_value="")
    rp = row_filters.create_row_policy({"name": "EU only", "tag_key": "scoped", "filter_column": "region", "filter_mode": "custom",
                                        "filter_expr": "{col} = 'EU'", "except_roles": ["admin"]}, "admin")
    r = go(ins, users["carol"], {"values": {"id": next(nid), "region": "EU"}})
    check("a row-filtered viewer is refused by default", r.get("status") == 403, r)
    open_ins = w(allow_subject_writes=True)
    check("with allow_subject_writes: an insert inside the filter works", go(open_ins, users["carol"], {"values": {"id": next(nid), "region": "EU"}}).get("success"))
    r = go(open_ins, users["carol"], {"values": {"id": next(nid), "region": "US"}})
    check("...an insert outside it is refused", r.get("status") == 403 and "outside" in (r.get("error") or ""), r)
    up = w(mode="update", key=["id"], fields=[{"column": "region", "type": "text"}, {"column": "note", "type": "text"}], allow_subject_writes=True)
    r = go(up, users["carol"], {"key": {"id": 2}, "values": {"region": "US", "note": "x"}, "before": {"region": "US", "note": "n2"}})
    check("...an update of a row the viewer cannot see is refused", r.get("status") == 403
          and [x["note"] for x in DeltaTable(f"{WH}/catalogs/sales/dbo/orders").to_pyarrow_table().to_pylist() if x["id"] == 2] == ["n2"], r)
    r = go(up, users["carol"], {"key": {"id": 1}, "values": {"region": "EU", "note": "seen"}, "before": {"region": "EU", "note": "n1"}})
    check("...an update of a visible row inside the filter works", r.get("success"), r)
    r = go(up, users["carol"], {"key": {"id": 1}, "values": {"region": "US", "note": "moved"}, "before": {"region": "EU", "note": "seen"}})
    check("...a change that moves the row outside the filter is refused", r.get("status") == 403 and "outside" in (r.get("error") or "")
          and [x["region"] for x in DeltaTable(f"{WH}/catalogs/sales/dbo/orders").to_pyarrow_table().to_pylist() if x["id"] == 1] == ["EU"], r)
    dl = w(mode="delete", key=["id"], fields=[], allow_delete=True, allow_subject_writes=True)
    check("...deleting a row the viewer cannot see is refused", go(dl, users["carol"], {"key": {"id": 2}, "before": {}}).get("status") == 403)
    row_filters.delete_row_policy(rp["id"], "admin")

    routes(users)


def routes(users):
    import json, uuid
    from fastapi.testclient import TestClient
    from web import auth, groups
    import web.app as app_module
    print("5. routes and app rules")
    with auth.get_db_connection() as c:
        c.execute("UPDATE users SET must_change_password = 0")
    tok = lambda u: {"Authorization": "Bearer " + auth.create_access_token(auth.get_user_by_username(u))}
    C = TestClient(app_module.app, client=("203.0.113.9", 50000))
    C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
    U = TestClient(app_module.app, client=("203.0.113.10", 50000))      # no cookie: the bearer token decides who calls
    plain = C.post("/api/dashboards", json={"name": "Plain", "description": ""}).json()
    pid = (plain.get("dashboard") or plain)["id"]
    fdef = {"target": "warehouse.finance.budget", "mode": "insert",
            "fields": [{"column": "line_id", "type": "integer", "required": True}, {"column": "reason", "type": "text"}],
            "fixed": {"submitted_by": "$user"}}
    r = C.post(f"/api/dashboards/{pid}/widgets", json={"title": "F", "type": "form", "query": "", "form": fdef})
    check("a form on a dashboard without pages is refused", r.status_code == 400 and "page" in r.text, (r.status_code, r.text[:200]))
    app = C.post("/api/dashboard-apps", json={"name": "Budget app"}).json()
    aid = (app.get("dashboard") or app)["id"]
    r = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Add line", "type": "form", "query": "", "form": fdef})
    check("a form on an app page is saved", r.status_code == 200 and r.json().get("form", {}).get("mode") == "insert", (r.status_code, r.text[:300]))
    fid = r.json().get("id")
    r = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Bad", "type": "form", "query": "", "form": dict(fdef, target="warehouse.finance.nope")})
    check("a form on a missing table is refused", r.status_code == 400, (r.status_code, r.text[:200]))
    from web.dashboard_permissions import grant_permission
    grant_permission(aid, user="dave", level="editor", granted_by="admin")
    grant_permission(aid, user="carol", level="viewer", granted_by="admin")
    grant_permission(aid, user="erin", level="viewer", granted_by="admin")
    sales = dict(fdef, target="sales.dbo.orders", fields=[{"column": "id", "type": "integer", "required": True}], fixed={})
    r = U.put(f"/api/dashboards/{aid}/widgets/{fid}", headers=tok("dave"), json={"title": "Renamed"})
    check("an editor can change other parts of a form they could not have made", r.status_code == 200, (r.status_code, r.text[:200]))
    r = U.post(f"/api/dashboards/{aid}/widgets", headers=tok("dave"), json={"title": "Sales", "type": "form", "query": "", "form": sales})
    check("an author without WRITE on the target cannot add a form for it", r.status_code == 403, (r.status_code, r.text[:200]))
    r = U.put(f"/api/dashboards/{aid}/widgets/{fid}", headers=tok("dave"), json={"form": dict(fdef, allow_subject_writes=True)})
    check("a non-admin cannot switch on writes from limited access", r.status_code == 403, (r.status_code, r.text[:200]))
    r = C.put(f"/api/dashboards/{aid}/widgets/{fid}", json={"form": dict(fdef, allow_subject_writes=True)})
    check("...an admin can", r.status_code == 200 and r.json()["form"]["allow_subject_writes"] is True, (r.status_code, r.text[:200]))
    r = U.put(f"/api/dashboards/{aid}/widgets/{fid}", headers=tok("dave"), json={"title": "Renamed again"})
    check("...and it survives an editor's later save", r.status_code == 200 and r.json()["form"]["allow_subject_writes"] is True, r.text[:200])
    r = C.put(f"/api/dashboards/{aid}/widgets/{fid}", json={"form": fdef})

    upd = {"target": "warehouse.finance.budget", "mode": "update", "key": ["line_id"], "fields": [{"column": "reason", "type": "text"}]}
    ru = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Edit line", "type": "form", "query": "", "form": upd})
    uid_ = ru.json().get("id")
    rt = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Lines", "type": "editable_table",
                "query": "SELECT line_id, reason FROM warehouse.finance.budget", "edit_form": uid_})
    check("an editable table naming its update form is saved", rt.status_code == 200 and rt.json().get("edit_form") == uid_, (rt.status_code, rt.text[:300]))
    tid = rt.json().get("id")
    r = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Bad table", "type": "editable_table", "query": "SELECT 1", "edit_form": fid})
    check("...one that edits with an insert form is refused", r.status_code == 400, (r.status_code, r.text[:200]))
    r = C.delete(f"/api/dashboards/{aid}/widgets/{uid_}")
    check("a form that an editable table uses cannot be deleted", r.status_code == 409, (r.status_code, r.text[:200]))
    r = C.put(f"/api/dashboards/{aid}/spec", json={"pages": []})
    check("removing the app's pages is refused while it has forms", r.status_code == 400, (r.status_code, r.text[:200]))

    g = U.get(f"/api/dashboard-apps/{aid}/forms/{fid}", headers=tok("carol"))
    gj = g.json()
    check("the form's description for a viewer has the fields, not the fixed columns", g.status_code == 200
          and [f["column"] for f in gj.get("fields", [])] == ["line_id", "reason"] and "fixed" not in gj and "submitted_by" not in g.text, g.text[:300])
    check("...a viewer who may write the default catalog can submit", gj.get("can_submit") is True, gj)
    gs = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Sales", "type": "form", "query": "", "form": sales}).json()
    g2 = U.get(f"/api/dashboard-apps/{aid}/forms/{gs['id']}", headers=tok("dave")).json()
    check("...one without WRITE gets the reason", g2.get("can_submit") is False and "may not write" in (g2.get("reason") or ""), g2)
    check("the description of a form on an app the caller cannot see is 404",
          U.get(f"/api/dashboard-apps/{aid}/forms/{fid}", headers=tok("frank")).status_code == 404)

    def sub(u, body, wid=None, **kw):
        return U.post(f"/api/dashboard-apps/{aid}/forms/{wid or fid}/submit", headers=tok(u), json=body, **kw)
    r = sub("carol", {"request_id": str(uuid.uuid4()), "values": {"line_id": 500, "reason": "via route"}})
    check("a viewer submits through the route", r.status_code == 200 and r.json().get("rows") == 1, (r.status_code, r.text[:200]))
    r = sub("dave", {"request_id": str(uuid.uuid4()), "values": {"id": 501}}, wid=gs["id"])
    check("...a form on a table the viewer may not write is 403", r.status_code == 403, (r.status_code, r.text[:200]))
    r = U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit?dry_run=1", headers=tok("carol"),
               json={"request_id": str(uuid.uuid4()), "values": {"line_id": 502}})
    check("Test as me (dry run) writes nothing", r.status_code == 200 and r.json().get("dry_run")
          and not any(x["line_id"] == 502 for x in rows()), r.text[:200])
    r = U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers=dict(tok("carol"), **{"Content-Type": "text/plain"}),
               content=json.dumps({"request_id": str(uuid.uuid4()), "values": {"line_id": 503}}))
    check("a body that is not JSON is 415", r.status_code == 415, (r.status_code, r.text[:200]))
    r = U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers=dict(tok("carol"), **{"Content-Type": "application/json"}),
               content=json.dumps({"request_id": str(uuid.uuid4()), "values": {"line_id": 504, "reason": "x" * 300000}}))
    check("a body over 256 KB is 413", r.status_code == 413, (r.status_code, r.text[:200]))
    r = C.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers={"Origin": "https://evil.example"},
               json={"request_id": str(uuid.uuid4()), "values": {"line_id": 505}})
    check("a cross-site POST with the session cookie is refused", r.status_code == 403 and not any(x["line_id"] == 505 for x in rows()),
          (r.status_code, r.text[:200]))
    r = U.post(f"/api/dashboard-apps/{pid}/forms/{fid}/submit", headers=tok("carol"), json={"request_id": str(uuid.uuid4()), "values": {}})
    check("submitting to a form of another dashboard is 404", r.status_code == 404, (r.status_code, r.text[:200]))

    from web import dashboards as dmod
    dmod.cache_result("k-budget", {"rows": []}, query="SELECT * FROM warehouse.finance.budget")
    dmod.cache_result("k-other", {"rows": []}, query="SELECT * FROM warehouse.finance.other_budget_table")
    sub("carol", {"request_id": str(uuid.uuid4()), "values": {"line_id": 506}})
    check("a write drops cached results that read the table", dmod.get_cached_result("k-budget") is None, list(dmod.QUERY_CACHE)[:5])
    check("...and keeps the others", dmod.get_cached_result("k-other") is not None)
    rt2 = C.get(f"/api/dashboards/{aid}").json()
    tab = next((w for w in rt2.get("widgets", []) if w["id"] == tid), {})
    check("an editable table gets its rows", tab.get("result", {}).get("rows") is not None, str(tab)[:300])
    check("...and is never served from the cache", C.get(f"/api/dashboards/{aid}").json() and
          not next((w for w in C.get(f"/api/dashboards/{aid}").json()["widgets"] if w["id"] == tid), {}).get("result", {}).get("from_cache"))

    lim_ok = True
    for i in range(31):
        r = sub("erin", {"request_id": str(uuid.uuid4()), "values": {"line_id": 700 + i}}, wid=None)
        if i < 30 and r.status_code != 200:
            lim_ok = False
    check("the 31st submit in a minute is 429", lim_ok and r.status_code == 429, (r.status_code, r.text[:200]))

    cl = U.post(f"/api/dashboard-apps/{aid}/clone", headers=tok("dave"), json={"name": "Dave's copy"})
    cj = cl.json()
    new = (cj.get("dashboard") or cj)
    kinds = [w["type"] for w in new.get("widgets", [])]
    check("a clone leaves out the forms the cloner cannot write, and says so", cl.status_code == 200 and "Sales" in (cj.get("left_out") or [])
          and kinds.count("form") == 2, (cl.status_code, cj.get("left_out"), kinds))

    from web.portal_apps import validate_portal_app
    try:
        validate_portal_app(next(d for d in dmod.load_dashboards_store() if d["id"] == aid))
        check("an app with a form cannot be released on the portal", False)
    except ValueError:
        check("an app with a form cannot be released on the portal", True)

    print("6. review findings")
    from web import app_forms as af
    import inspect
    upd_date = {"target": "warehouse.finance.budget", "mode": "update", "key": ["line_id"], "fields": [{"column": "booked_on", "type": "date"}]}
    wd = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Edit date", "type": "form", "query": "", "form": upd_date}).json()
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"line_id": 1}, "before": {"booked_on": "2026-01-05T00:00:00"},
                      "values": {"booked_on": "2026-01-06"}}, wid=wd["id"])
    check("a date from a table row (midnight datetime text) is accepted in before", r.status_code == 200, (r.status_code, r.text[:200]))
    key_date = {"target": "warehouse.finance.budget", "mode": "update", "key": ["booked_on"], "fields": [{"column": "status", "type": "text"}]}
    wk = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "By date", "type": "form", "query": "", "form": key_date}).json()
    cur = next(x for x in rows() if x["line_id"] == 2)
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"booked_on": "2026-02-01T00:00:00"}, "before": {"status": cur["status"]},
                      "values": {"status": "checked"}}, wid=wk["id"])
    check("...and as a key", r.status_code == 200 and next(x for x in rows() if x["line_id"] == 2)["status"] == "checked", (r.status_code, r.text[:200]))
    check("a date with a time of day is still refused",
          refused(af.parse_value, {"column": "booked_on", "type": "date"}, "date", "2026-02-01T10:00:00"))

    store = dmod.load_dashboards_store()
    for d in store:
        if d["id"] == aid:
            d["portal"] = {"audiences": ["g_nobody"]}
    dmod.save_dashboards_store(store)
    r = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Late form", "type": "form", "query": "", "form": fdef})
    check("adding a form to an app released on the portal is refused", r.status_code == 400 and "supplier portal" in r.text, (r.status_code, r.text[:200]))
    store = dmod.load_dashboards_store()
    for d in store:
        d.pop("portal", None) if d["id"] == aid else None
    dmod.save_dashboards_store(store)

    C.put(f"/api/dashboards/{aid}/widgets/{fid}", json={"form": dict(fdef, allow_subject_writes=True)})
    moved = {"target": "warehouse.finance.strict", "mode": "insert", "fields": [{"column": "id", "type": "integer", "required": True}],
             "fixed": {}, "allow_subject_writes": True}
    r = U.put(f"/api/dashboards/{aid}/widgets/{fid}", headers=tok("dave"), json={"form": moved})
    check("a non-admin cannot move an admin's limited-access setting to another table", r.status_code == 403, (r.status_code, r.text[:200]))
    C.put(f"/api/dashboards/{aid}/widgets/{fid}", json={"form": fdef})

    from web import init as winit, workflow
    check("the request store is set up by the init container", "web.app_forms:init_db" in str(winit._database_steps()))
    check("...and pruned by the scheduler", "app_forms" in inspect.getsource(workflow.cron_scheduler_loop))
    import sqlite3
    with sqlite3.connect(af._db_path()) as c:
        c.execute("INSERT INTO form_requests VALUES ('d', 'w', 'u', 'r', '{}', 1)")
    check("...which drops old request ids", af.prune() >= 1)

    NOTES = f"{WH}/finance/notes"
    write_deltalake(NOTES, pa.table({"id": pa.array([1, 2], pa.int64()), "seen": pa.array([datetime.datetime(2026, 12, 28, 10, 0, 7, 123456), None], pa.timestamp("us")),
                                     "memo": pa.array(["a", None])}))
    nf = {"target": "warehouse.finance.notes", "mode": "update", "key": ["id"], "fields": [{"column": "seen", "type": "datetime"}, {"column": "memo", "type": "text"}]}
    wn = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Notes", "type": "form", "query": "", "form": nf}).json()
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"id": 1}, "before": {"seen": "2026-12-28T10:00:07.123456", "memo": "a"},
                      "values": {"seen": "2026-12-28T10:00:07.123456", "memo": "b"}}, wid=wn["id"])
    got = {x["id"]: x for x in DeltaTable(NOTES).to_pyarrow_table().to_pylist()}
    check("a row of a table with a timestamp without zone can be edited", r.status_code == 200 and got[1]["memo"] == "b"
          and got[1]["seen"] == datetime.datetime(2026, 12, 28, 10, 0, 7, 123456), (r.status_code, r.text[:200], got.get(1)))
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"id": 2}, "before": {"seen": None, "memo": None},
                      "values": {"seen": None, "memo": "c"}}, wid=wn["id"])
    check("...and one whose values are empty", r.status_code == 200 and DeltaTable(NOTES).to_pyarrow_table().to_pylist()[1]["memo"] in ("c", "b"),
          (r.status_code, r.text[:200]))
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"id": 2}, "before": {"seen": "2026-01-01T00:00:00", "memo": "c"},
                      "values": {"seen": None, "memo": "d"}}, wid=wn["id"])
    check("...a wrong 'before' for an empty timestamp is still a conflict", r.status_code == 409, (r.status_code, r.text[:200]))

    os.symlink(BUDGET, f"{WH}/finance/linked")
    check("a target whose folder is a link is refused", refused(af.clean_form, form(target="warehouse.finance.linked", fixed={}), None))

    print("6b. the table list of the form dialog")
    r = U.get("/api/dashboard-apps/form-targets?q=budg", headers=tok("carol"))
    names = [t["name"] for t in r.json().get("tables", [])] if r.status_code == 200 else []
    check("typing lists the tables a user may write", r.status_code == 200 and "warehouse.finance.budget" in names, (r.status_code, r.text[:200]))
    check("...only those matching", all("budg" in n for n in names), names)
    r = U.get("/api/dashboard-apps/form-targets?q=orders", headers=tok("dave"))
    check("...never a table the user may only read or not see", r.status_code == 200 and "sales.dbo.orders" not in str(r.json()), r.text[:200])
    r = C.get("/api/dashboard-apps/form-targets?q=orders")
    check("...an admin gets it", r.status_code == 200 and "sales.dbo.orders" in [t["name"] for t in r.json().get("tables", [])], r.text[:300])
    check("...without signing in it is 401", TestClient(app_module.app).get("/api/dashboard-apps/form-targets?q=b").status_code == 401)

    print("7. follow-ups")
    import asyncio, threading, time as _time
    from fastapi import HTTPException
    from web import dashboard_apps as dapps

    class _Req:                       # a request whose body comes in pieces, without a Content-Length
        def __init__(self, n):
            self.pulled, self.n, self.headers = 0, n, {}
        async def stream(self):
            for _ in range(self.n):
                self.pulled += 1
                yield b"x" * 65536
    req = _Req(200)
    try:
        asyncio.run(dapps.read_form_body(req))
        check("a body without a length over the limit is refused", False)
    except HTTPException as e:
        check("a body without a length over the limit is refused", e.status_code == 413, e.status_code)
    except Exception as e:
        check("a body without a length over the limit is refused", False, repr(e))
    check("...after reading only a little more than the limit", 1 <= req.pulled <= 6, req.pulled)
    r = U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers=dict(tok("carol"), **{"Content-Type": "application/json"}),
               content=(b"x" * 65536 for _ in range(10)))
    check("...also through the route", r.status_code == 413, (r.status_code, r.text[:200]))

    def refusals(status):
        return [x for x in audit("APP_WRITE_REFUSED") if x.get("status") == status and x.get("form") == fid]
    n415, n413 = len(refusals(415)), len(refusals(413))
    U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers=dict(tok("carol"), **{"Content-Type": "text/plain"}), content="{}")
    U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit", headers=dict(tok("carol"), **{"Content-Type": "application/json"}),
           content=json.dumps({"request_id": str(uuid.uuid4()), "values": {"line_id": 1, "reason": "x" * 300000}}))
    check("a 415 and a 413 are audited", len(refusals(415)) == n415 + 1 and len(refusals(413)) == n413 + 1,
          (len(refusals(415)), len(refusals(413))))
    check("...and the earlier 429 too", len(refusals(429)) >= 1, [x.get("status") for x in audit("APP_WRITE_REFUSED")][-5:])

    U5 = TestClient(app_module.app, client=("203.0.113.11", 50000), raise_server_exceptions=False)   # a server error is an answer here
    def sub5(u, body, wid=None):
        return U5.post(f"/api/dashboard-apps/{aid}/forms/{wid or fid}/submit", headers=tok(u), json=body)
    orig_submit = af._submit
    af._submit = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom with a secret value"))
    try:
        r = sub5("carol", {"request_id": str(uuid.uuid4()), "values": {"line_id": 801}})
    finally:
        af._submit = orig_submit
    failed = [x for x in audit("APP_WRITE_FAILED") if x.get("form") == fid]
    check("an unexpected failure answers plainly", r.status_code == 500 and "could not be written" in r.text and "secret" not in r.text,
          (r.status_code, r.text[:200]))
    check("...and is audited with its class only", failed and failed[-1].get("error") == "RuntimeError" and "secret" not in json.dumps(failed),
          failed[-1:])

    orig_store = af._store_answer
    calls = {"n": 0}
    def broken_store(*a, **k):
        calls["n"] += 1
        raise OSError("disk full")
    af._store_answer = broken_store
    rid = str(uuid.uuid4())
    try:
        r1 = sub5("carol", {"request_id": rid, "values": {"line_id": 802, "reason": "once"}})
        r2 = sub5("carol", {"request_id": rid, "values": {"line_id": 802, "reason": "once"}})
    finally:
        af._store_answer = orig_store
    check("a write whose answer could not be stored still answers success", r1.status_code == 200 and calls["n"] >= 1, (r1.status_code, r1.text[:200]))
    check("...and a retry with the same request writes nothing more", r2.status_code == 200 and sum(1 for x in rows() if x["line_id"] == 802) == 1,
          (r2.status_code, r2.text[:200], sum(1 for x in rows() if x["line_id"] == 802)))

    S2 = f"{WH}/finance/strict2"
    write_deltalake(S2, pa.table({"id": pa.array([1], pa.int64()), "name": pa.array(["n"]), "note": pa.array(["x"])},
                                 schema=pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("name", pa.string(), nullable=False),
                                                   pa.field("note", pa.string())])))
    us = {"target": "warehouse.finance.strict2", "mode": "update", "key": ["id"],
          "fields": [{"column": "name", "label": "Name", "type": "text"}, {"column": "note", "type": "text"}]}
    ws = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Strict", "type": "form", "query": "", "form": us}).json()
    info = U.get(f"/api/dashboard-apps/{aid}/forms/{ws['id']}", headers=tok("carol")).json()
    check("a field on a column that cannot be empty is shown as required", next((f for f in info.get("fields", []) if f["column"] == "name"), {}).get("required") is True,
          info.get("fields"))
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"id": 1}, "before": {"name": "n", "note": "x"}, "values": {"name": "", "note": "y"}},
            wid=ws["id"])
    check("...emptying it says which field", r.status_code == 400 and "Name is required" in r.text, (r.status_code, r.text[:200]))

    EX = f"{WH}/finance/exact"
    big = 2 ** 53 + 1
    write_deltalake(EX, pa.table({"id": pa.array([big], pa.int64()), "amt": pa.array([decimal.Decimal("12345678901234.5678")], pa.decimal128(20, 4)),
                                  "x": pa.array([float("nan")], pa.float64()), "y": pa.array([float("inf")], pa.float64()), "label": pa.array(["old"])}))
    from web import table_changes
    table_changes.mark()          # a table written outside SQL: the shared connection registers it at its next hand-out
    ue = {"target": "warehouse.finance.exact", "mode": "update", "key": ["id"],
          "fields": [{"column": "amt", "type": "number"}, {"column": "x", "type": "number"}, {"column": "y", "type": "number"},
                     {"column": "label", "type": "text"}]}
    we = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Exact edit", "type": "form", "query": "", "form": ue}).json()
    te = C.post(f"/api/dashboards/{aid}/widgets", json={"title": "Exact", "type": "editable_table",
                "query": "SELECT id, amt, x, y, label FROM warehouse.finance.exact", "edit_form": we["id"]}).json()
    raw = C.get(f"/api/dashboards/{aid}").text
    tab = next(w for w in json.loads(raw)["widgets"] if w["id"] == te["id"])
    row = ((tab.get("result") or {}).get("rows") or [{}])[0]
    if not row:
        print("  [FAIL] | the exact table's result: " + json.dumps(tab.get("result"))[:600])
    check("a number a browser cannot hold exactly comes as text", row.get("id") == str(big), row)
    check("...a decimal keeps every digit", row.get("amt") == "12345678901234.5678", row)
    check("...NaN and infinity come as text, not as empty", row.get("x") == "NaN" and row.get("y") == "Infinity", row)
    before = {k: row.get(k) for k in ("amt", "x", "y", "label")}
    r = sub("carol", {"request_id": str(uuid.uuid4()), "key": {"id": row.get("id")}, "before": before, "values": dict(before, label="new")},
            wid=we["id"])
    got = DeltaTable(EX).to_pyarrow_table().to_pylist()[0]
    check("...and an edit sent back with those values is no false conflict", r.status_code == 200 and got["label"] == "new"
          and got["amt"] == decimal.Decimal("12345678901234.5678") and got["x"] != got["x"] and got["y"] == float("inf"), (r.status_code, r.text[:200], got))

    ok = True
    for i in range(31):
        r = U.post(f"/api/dashboard-apps/{aid}/forms/{fid}/submit?dry_run=1", headers=tok("erin"),
                   json={"request_id": str(uuid.uuid4()), "values": {"line_id": 900 + i}})
        if i < 30 and r.status_code != 200:
            ok = False
    check("the 31st Test as me in a minute is 429", ok and r.status_code == 429, (r.status_code, r.text[:200]))

    up = {"target": "warehouse.finance.budget", "mode": "upsert", "key": ["line_id"], "fields": [{"column": "reason", "type": "text"}]}
    wa = {"id": "w_up_a", "type": "form", "form": up}
    wb = {"id": "w_up_b", "type": "form", "form": up}
    admin_user = auth.get_user_by_username("admin")
    orig_count = af._count
    def slow_count(*a, **k):
        n = orig_count(*a, **k)
        _time.sleep(0.6)
        return n
    af._count = slow_count
    answers = []
    def run(w, text):
        try:
            answers.append(af.submit({"id": aid}, w, admin_user, {"request_id": str(uuid.uuid4()), "key": {"line_id": 950}, "values": {"reason": text}}))
        except Exception as e:
            answers.append(e)
    try:
        ts = [threading.Thread(target=run, args=(wa, "a")), threading.Thread(target=run, args=(wb, "b"))]
        for t in ts: t.start()
        for t in ts: t.join()
    finally:
        af._count = orig_count
    n950 = sum(1 for x in rows() if x["line_id"] == 950)
    check("two forms writing the same new key at once make one row", n950 == 1 and all(isinstance(x, dict) for x in answers), (n950, answers))


def json_dump(x):
    import json
    return json.dumps(x)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
