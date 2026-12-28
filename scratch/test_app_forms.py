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
    check("a decimal literal", af.literal("decimal(12,2)", decimal.Decimal("2.50")) == "CAST('2.50' AS DECIMAL(12,2))", af.literal("decimal(12,2)", decimal.Decimal("2.50")))
    check("a boolean literal", af.literal("boolean", True) == "true")
    check("NULL", af.literal("string", None) == "NULL")
    check("an identifier is double-quoted", af.ident('we"ird') == '"we""ird"')


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("the test ran", False, exc)
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)
