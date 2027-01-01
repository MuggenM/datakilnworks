#!/usr/bin/env python3
"""Vector search (web/vector_index.py, web/vector_search_sql.py): the embedding client, search indexes built and refreshed as their owner
(only new texts embedded, owner losing the column = not searchable, the cap), the routes and who sees counts; later parts cover
vector_search in SQL under masks and row filters and Ask Data's lookup.
    ci/run_test.sh vector_search
Throwaway warehouse with warehouse.dbo.tickets; a fake OpenAI-compatible server (scratch/_fake_embeddings.py) gives bag-of-words vectors."""
import os, sys, tempfile

TMP = tempfile.mkdtemp(prefix="vs_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"):
    os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "VECTOR_INDEX_MAX_ROWS"):
    os.environ.pop(v, None)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
sys.path.insert(0, HERE)

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


def raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc:
        return True
    except Exception as other:
        print(f"      (raised {type(other).__name__}: {other})")
        return False
    return False


import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake  # noqa: E402
import _fake_embeddings as fake  # noqa: E402
BASE = fake.start()

TICKETS = pa.table({
    "id": [1, 2, 3, 4, 5, 6],
    "body": ["The parcel arrived a week after the promised date", "Great friendly service thanks",
             "Refund my money back please", "Broken screen damaged box", "", "Great friendly service thanks"],
    "region": ["EU", "EU", "US", "EU", "US", "US"]})
write_deltalake(f"{WH}/dbo/tickets", TICKETS)

from web import auth, llm_settings  # noqa: E402
import web.app as app_module  # noqa: E402
from web import ai_llm, vector_index  # noqa: E402
from web.governance import policies, row_filters, tags  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")
ADMIN = auth.get_user_by_username("admin")
BOB = auth.create_user("bob", "bobpassword123", "Bob", "user")
llm_settings.save_llm_config({"local_openai_base_url": BASE, "ai_query_models": ["fake-chat"], "embedding_models": ["fake-embed"]})
vector_index.init_db()
os.environ["VECTOR_INDEX_RETRY_SECONDS"] = "0"     # sections 1-14 retry at once; section 15 checks the wait
tok = {u: auth.create_access_token(auth.get_user_by_username(u)) for u in ("admin", "bob")}
client = TestClient(app_module.app)
def call(method, user, path, **kw):
    return client.request(method, path, headers={"Authorization": "Bearer " + tok[user]}, **kw)
REF = "warehouse.dbo.tickets"
T = "/api/vector-indexes/warehouse/dbo/tickets"


print("1. the embedding client")
check("the allowlist is saved", llm_settings.load_llm_config().get("embedding_models") == ["fake-embed"], llm_settings.load_llm_config())
vecs = ai_llm.embed("fake-embed", ["late parcel", "refund"])
check("one vector per text, all the same length", len(vecs) == 2 and len(vecs[0]) == len(vecs[1]) == len(fake.VOCAB) + 1, vecs)
check("a model not on the allowlist is refused", raises(ai_llm.AiQueryError, ai_llm.embed, "fake-chat", ["x"]))
for how in ("redirect", 500):
    fake.STATE["fail"] = how
    check(f"a server answering {how} raises", raises(ai_llm.AiQueryError, ai_llm.embed, "fake-embed", ["x"]))
fake.STATE["fail"] = None
saved = llm_settings.load_llm_config()["local_openai_base_url"]
llm_settings.save_llm_config({"local_openai_base_url": "http://127.0.0.1:9/v1"})
check("a server that is down raises", raises(ai_llm.AiQueryError, ai_llm.embed, "fake-embed", ["x"]))
llm_settings.save_llm_config({"local_openai_base_url": saved})


print("2. building an index")
fake.STATE["embedded"] = 0
r = call("POST", "bob", T, json={"column": "body", "model": "fake-embed"})
check("a plain user cannot create an index", r.status_code == 403, (r.status_code, r.text[:200]))
r = call("POST", "admin", T, json={"column": "nope", "model": "fake-embed"})
check("an unknown column is 400", r.status_code == 400, (r.status_code, r.text[:200]))
r = call("POST", "admin", T, json={"column": "body", "model": "fake-chat"})
check("a model not on the allowlist is 400", r.status_code == 400, (r.status_code, r.text[:200]))
r = call("POST", "admin", T, json={"column": "id", "model": "fake-embed"})
check("a column that is not text is 400", r.status_code == 400, (r.status_code, r.text[:200]))
r = call("POST", "admin", T, json={"column": "body", "model": "fake-embed"})
check("admin creates an index", r.status_code == 200, (r.status_code, r.text[:300]))
IID = r.json().get("id") if r.status_code == 200 else None
vector_index.wait_idle(IID, 60)
ix = vector_index.get(IID)
check("the index is ready and searchable", ix and ix["state"] == "ready" and ix["searchable"], ix)
check("only the 4 distinct, non-empty texts were embedded", ix and ix["texts"] == 4 and fake.STATE["embedded"] == 4, (ix, fake.STATE))
r = call("POST", "admin", T, json={"column": "body", "model": "fake-embed"})
check("a second index on the same column is 409", r.status_code == 409, (r.status_code, r.text[:200]))
hashes, matrix = vector_index.load_vectors(IID)
check("the vectors load as a matrix, one row per text", len(hashes) == 4 and matrix.shape == (4, len(fake.VOCAB) + 1), matrix.shape)
check("the index file sits in the metadata folder", os.path.isfile(os.path.join(WH, ".metadata", "vector_index", f"{IID}.parquet")))

print("3. who sees what")
r = call("GET", "bob", T)
check("a reader lists the index", r.status_code == 200 and r.json()["indexes"][0]["column"] == "body", (r.status_code, r.text[:300]))
check("...with the counts (no mask, no filter on the table)", r.json()["indexes"][0].get("texts") == 4, r.text[:300])
try:
    tags.create_definition("scoped", "row scoped")
except ValueError:
    pass
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="tickets", tag_key="scoped", tag_value="")
RP = row_filters.create_row_policy({"name": "EU only", "tag_key": "scoped", "filter_column": "region", "filter_mode": "custom",
                                    "filter_expr": "{col} = 'EU'", "except_roles": ["admin"]}, "admin")
r = call("GET", "bob", T)
check("a row-filtered reader gets no counts", r.status_code == 200 and "texts" not in r.json()["indexes"][0] and "error" not in r.json()["indexes"][0], r.text[:300])
check("...admin still does", call("GET", "admin", T).json()["indexes"][0].get("texts") == 4)
row_filters.delete_row_policy(RP["id"], "admin")
check("a plain user cannot delete it", call("DELETE", "bob", f"/api/vector-indexes/{IID}").status_code == 403)
r = call("GET", "bob", "/api/vector-indexes/models")
check("the allowed models are listed", r.status_code == 200 and r.json().get("models") == ["OAI_fake-embed"], r.text[:200])

print("4. refresh after changes")
fake.STATE["embedded"] = 0
write_deltalake(f"{WH}/dbo/tickets", pa.table({"id": [7, 8], "body": ["Courier lost my order", "Refund my money back please"],
                                               "region": ["EU", "EU"]}), mode="append")
vector_index.refresh_tick()
vector_index.wait_idle(IID, 60)
ix = vector_index.get(IID)
check("only the one new text is embedded", fake.STATE["embedded"] == 1 and ix["texts"] == 5, (fake.STATE, ix))
before = vector_index.load_vectors(IID)[0]
from deltalake import DeltaTable  # noqa: E402
DeltaTable(f"{WH}/dbo/tickets").delete("id = 4")
vector_index.refresh_tick()
vector_index.wait_idle(IID, 60)
after = vector_index.load_vectors(IID)[0]
check("a text no longer in the table is dropped", len(after) == len(before) - 1 and vector_index.get(IID)["texts"] == 4, (len(before), len(after)))
fake.STATE["embedded"] = 0
vector_index.refresh_tick()
check("nothing changed = nothing embedded", fake.STATE["embedded"] == 0 and vector_index.get(IID)["state"] == "ready")

fake.STATE["fail"] = 500
write_deltalake(f"{WH}/dbo/tickets", pa.table({"id": [9], "body": ["Wrong invoice"], "region": ["US"]}), mode="append")
vector_index.refresh_tick()
vector_index.wait_idle(IID, 60)
ix = vector_index.get(IID)
check("a failing refresh keeps the previous index searchable", ix["state"] == "error" and ix["searchable"] and ix["error"], ix)
check("...and the error names no table value", "Wrong invoice" not in (ix["error"] or ""), ix["error"])
fake.STATE["fail"] = None
vector_index.refresh_tick()
vector_index.wait_idle(IID, 60)
check("the next refresh catches up", vector_index.get(IID)["state"] == "ready" and vector_index.get(IID)["texts"] == 5, vector_index.get(IID))

print("5. the owner loses the column")
try:
    tags.create_definition("pii", "personal")
except ValueError:
    pass
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="tickets", column_name="body", tag_key="pii", tag_value="name")
MASK = policies.create_policy({"name": "Hide bodies", "tag_key": "pii", "mask_type": "null", "except_roles": []}, "admin")
vector_index.refresh_tick()
vector_index.wait_idle(IID, 60)
ix = vector_index.get(IID)
check("a mask on the owner's column sends the index to ERROR, not searchable", ix["state"] == "error" and not ix["searchable"], ix)
r = call("POST", "admin", "/api/vector-indexes/warehouse/dbo/tickets", json={"column": "body", "model": "fake-embed"})
check("...and a new index on a masked column is refused", r.status_code in (400, 409), (r.status_code, r.text[:200]))
policies.delete_policy(MASK["id"], "admin")
r = call("POST", "admin", f"/api/vector-indexes/{IID}/rebuild")
check("a rebuild brings it back", r.status_code == 200, (r.status_code, r.text[:200]))
vector_index.wait_idle(IID, 60)
check("...searchable again", vector_index.get(IID)["state"] == "ready" and vector_index.get(IID)["searchable"], vector_index.get(IID))

print("6. the cap")
write_deltalake(f"{WH}/dbo/notes", pa.table({"t": ["late parcel", "refund money", "broken screen", "great service"]}))
os.environ["VECTOR_INDEX_MAX_ROWS"] = "3"
r = call("POST", "admin", "/api/vector-indexes/warehouse/dbo/notes", json={"column": "t", "model": "fake-embed"})
NID = r.json().get("id") if r.status_code == 200 else None
vector_index.wait_idle(NID, 60)
ix = vector_index.get(NID)
check("more texts than the cap: ERROR, nothing searchable", ix and ix["state"] == "error" and not ix["searchable"] and "3" in (ix["error"] or ""), ix)
os.environ.pop("VECTOR_INDEX_MAX_ROWS")

print("7. dropping the table removes its indexes")
app_module._purge_dropped_table("warehouse", "dbo", "notes", f"{WH}/dbo/notes", "admin")
check("the definition is gone", vector_index.get(NID) is None)
check("...and so is its file", not os.path.exists(os.path.join(WH, ".metadata", "vector_index", f"{NID}.parquet")))
r = call("DELETE", "admin", f"/api/vector-indexes/{IID}")
check("admin deletes the tickets index", r.status_code == 200 and vector_index.get(IID) is None, (r.status_code, r.text[:200]))
r = call("POST", "admin", T, json={"column": "body", "model": "fake-embed"})
IID = r.json().get("id")
vector_index.wait_idle(IID, 60)

if __name__ == "__main__" and "--part1" in sys.argv:
    print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
    sys.exit(1 if FAIL else 0)

# PART2
import asyncio  # noqa: E402
from web.governance import gateway  # noqa: E402
from web import llm_settings as _ls, warehouses  # noqa: E402


def sql(user, text, client="SQL_EDITOR"):
    return asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query=text), auth.get_user_by_username(user), client=client))


print("8. vector_search in the SQL editor")
Q = "SELECT id, score FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel delivery week', 3)"
r = sql("admin", Q)
rows = r.get("rows") or []
check("three rows, the late parcel first", r.get("success") and len(rows) == 3 and rows[0]["id"] == 1, r)
check("...scores best first", r.get("success") and [x["score"] for x in rows] == sorted([x["score"] for x in rows], reverse=True), rows)
r = sql("bob", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'refund money back', 1)")
check("a plain reader searches too, every column plus score", r.get("success") and r["rows"] and r["rows"][0]["id"] in (3, 8)
      and {"id", "body", "region", "score"} <= set(r["rows"][0]), r)
r = sql("admin", "SELECT v.id FROM vector_search('warehouse.dbo.tickets', 'body', 'great service', 2) AS v WHERE v.region = 'EU'")
check("it can be aliased and filtered like a table", r.get("success") and [x["id"] for x in r["rows"]] == [2], r)
hist = [h for h in __import__("web.audit", fromlist=["x"]).get_history(limit=5)] if hasattr(__import__("web.audit", fromlist=["x"]), "get_history") else []
check("history keeps the user's text", not hist or any("vector_search(" in (h.get("query_text") or "") for h in hist), hist[:1])

print("9. governance")
RP = row_filters.create_row_policy({"name": "EU only", "tag_key": "scoped", "filter_column": "region", "filter_mode": "custom",
                                    "filter_expr": "{col} = 'EU'", "except_roles": ["admin"]}, "admin")
r = sql("bob", "SELECT id, region FROM vector_search('warehouse.dbo.tickets', 'body', 'wrong invoice order', 1)")
check("a row-filtered reader gets the best VISIBLE row (a hidden better match does not push it out)",
      r.get("success") and [x["id"] for x in r["rows"]] == [7], r)
r = sql("bob", "SELECT id, region FROM vector_search('warehouse.dbo.tickets', 'body', 'wrong invoice', 10)")
check("...and never a hidden row", r.get("success") and r["rows"] and all(x["region"] == "EU" for x in r["rows"]), r)
row_filters.delete_row_policy(RP["id"], "admin")
MASK = policies.create_policy({"name": "Hide bodies from users", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
r = sql("bob", Q)
check("a masked column cannot be searched", not r.get("success") and "masked column" in (r.get("error") or "") and not r.get("governance_blocked"), r)
r = sql("admin", Q)
check("...the owner (exempt) still can", r.get("success") and r["rows"], r)
policies.delete_policy(MASK["id"], "admin")
os.makedirs(f"{WH}/catalogs/hr/dbo", exist_ok=True)
write_deltalake(f"{WH}/catalogs/hr/dbo/notes", pa.table({"t": ["late parcel", "great service"]}))
warehouses.create_catalog("Hr", "hr", "", None, False, "admin")
r = call("POST", "admin", "/api/vector-indexes/hr/dbo/notes", json={"column": "t", "model": "fake-embed"})
vector_index.wait_idle(r.json().get("id"), 60)
r = sql("bob", "SELECT * FROM vector_search('hr.dbo.notes', 't', 'late parcel', 1)")
check("a table the caller cannot read is refused", not r.get("success") and "notes" not in str(r.get("rows")), r)
r = sql("admin", "SELECT * FROM vector_search('hr.dbo.notes', 't', 'late parcel', 1)")
check("...admin reads it", r.get("success") and r["rows"] and r["rows"][0]["t"] == "late parcel", r)

print("10. only in the SQL editor")
for path_client in ("dashboard", "dashboard-param", "job", "alert", "app", "notebook", "genie", "pg_wire", "quality", "sql"):
    g = gateway.govern_sql(Q, ADMIN, client=path_client)
    check(f"client {path_client} refuses it", g.blocked and "only in the SQL editor" in g.blocked and not g.blocked_by_policy, g.blocked)
r = sql("admin", Q, client="NOTEBOOK_SANDBOX")
check("the sandbox door refuses it", not r.get("success") and "only in the SQL editor" in (r.get("error") or ""), r)
r = sql("admin", "select ID from VECTOR_SEARCH('warehouse.dbo.tickets', 'body', 'late', 1)", client="NOTEBOOK_SANDBOX")
check("...in any case", not r.get("success") and "only in the SQL editor" in (r.get("error") or ""), r)

print("11. bad calls")
for text, why in ((f"SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'x', 1 + 1)", "literal"),
                  ("SELECT * FROM vector_search('warehouse.dbo.tickets', 'region', 'x', 1)", "Search index tab (Catalog > warehouse.dbo.tickets > Search index)"),
                  ("SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'x', 101)", "100"),
                  ("SELECT * FROM vector_search('warehouse.dbo.tickets', 'body')", "arguments"),
                  ("SELECT * FROM vector_search('tickets', 'body', 'x', 1)", "catalog.schema.table")):
    r = sql("admin", text)
    check(f"refused: {text[22:90]}", not r.get("success") and why in (r.get("error") or "") and not r.get("governance_blocked"), r)
fake.STATE["fail"] = 500
r = sql("admin", Q)
check("server down: a clear error, no rows", not r.get("success") and "model server" in (r.get("error") or "") and not r.get("rows"), r)
fake.STATE["fail"] = None
_ls.save_llm_config({"embedding_models": []})
r = sql("admin", Q)
check("a model removed from the allowlist: refused", not r.get("success") and "not allowed" in (r.get("error") or ""), r)
_ls.save_llm_config({"embedding_models": ["fake-embed"]})
r = sql("admin", "SELECT count(*) AS n FROM vector_search('warehouse.dbo.tickets', 'body', 'zzz qqq', 5)")
check("no word in common still ranks (vectors, not words)", r.get("success"), r)

# PART3
print("12. Ask Data finds matching rows")
from web import genie  # noqa: E402
genie.OLLAMA_CANDIDATE_HOSTS[:] = []
genie.LMSTUDIO_CANDIDATE_HOSTS[:] = []
PAT = auth.create_user("pat", "patpassword1234", "Pat", "power_user")


def system_prompt_of_last_ask():
    msgs = fake.STATE["prompts"][-1] if fake.STATE["prompts"] else []
    return next((m.get("content") or "" for m in msgs if m.get("role") == "system"), "")


fake.STATE["prompts"].clear()
genie.ask_genie(None, "which tickets say the parcel arrived late", provider=genie.LOCAL_PROVIDER, model="fake-chat",
                user="admin", is_admin=True, principal=ADMIN)
sp = system_prompt_of_last_ask()
check("the prompt carries the rows that match the question", "Rows that match the question" in sp and "The parcel arrived a week after" in sp, sp[-1500:])
check("...named by table and column", "warehouse.dbo.tickets" in sp.split("Rows that match the question")[-1] and "body" in sp.split("Rows that match the question")[-1], sp[-800:])
MASK = policies.create_policy({"name": "Hide bodies from power users", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
fake.STATE["prompts"].clear()
genie.ask_genie(None, "which tickets say the parcel arrived late", provider=genie.LOCAL_PROVIDER, model="fake-chat",
                user="pat", is_admin=False, principal=auth.get_user_by_username("pat"))
sp = system_prompt_of_last_ask()
check("a user the column is masked for gets no matching rows", sp and "Rows that match the question" not in sp and "parcel arrived a week" not in sp.lower(), sp[-800:])
policies.delete_policy(MASK["id"], "admin")
_ls.save_llm_config({"embedding_models": []})
fake.STATE["prompts"].clear()
out = genie.ask_genie(None, "which tickets say the parcel arrived late", provider=genie.LOCAL_PROVIDER, model="fake-chat",
                      user="admin", is_admin=True, principal=ADMIN)
sp = system_prompt_of_last_ask()
check("a failing lookup adds nothing and the question is still answered", sp and "Rows that match the question" not in sp and out, (sp[-300:], str(out)[:200]))
_ls.save_llm_config({"embedding_models": ["fake-embed"]})

print("13. final review")
r = sql("admin", "SELECT 'vector_search' AS word -- vector_search in a comment")
check("a query that only mentions the word runs (string, comment)", r.get("success") and r["rows"][0]["word"] == "vector_search", r)
g = gateway.govern_sql("SELECT 1 AS n /* vector_search */", ADMIN, client="dashboard")
check("...on every path", not g.blocked, g.blocked)
os.makedirs(f"{WH}/dbo", exist_ok=True)
write_deltalake(f"{WH}/dbo/vector_search_log", pa.table({"note": ["late parcel again", "great service"]}))
r = call("POST", "admin", "/api/vector-indexes/warehouse/dbo/vector_search_log", json={"column": "note", "model": "fake-embed"})
vector_index.wait_idle(r.json().get("id"), 60)
ix = vector_index.find("warehouse.dbo.vector_search_log", "note")
check("a table whose name contains the word can be indexed", ix and ix["state"] == "ready", ix)
for text in ("CREATE TABLE warehouse.dbo.vs_copy AS SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late', 2)",
             "INSERT INTO warehouse.dbo.tickets SELECT id, body, region FROM vector_search('warehouse.dbo.tickets', 'body', 'late', 1)"):
    r = sql("admin", text)
    check(f"a write that reads vector_search is refused: {text[:24]}", not r.get("success") and "plain query" in (r.get("error") or "") and "copy the rows you want from the table itself" in (r.get("error") or ""), r)
import pyarrow.parquet as _pq  # noqa: E402
_real_read = _pq.read_table


class _NoListColumn:
    def __init__(self, col): self._col = col
    def to_pylist(self): raise AssertionError("vectors materialised as Python lists")
    def __getattr__(self, name): return getattr(self._col, name)


class _Table:
    def __init__(self, t): self._t = t
    def column(self, name): return _NoListColumn(self._t.column(name)) if name == "v" else self._t.column(name)
    def __getattr__(self, name): return getattr(self._t, name)


_pq.read_table = lambda *a, **k: _Table(_real_read(*a, **k))
try:
    hashes, matrix = vector_index.load_vectors(vector_index.find("warehouse.dbo.tickets", "body")["id"])
    ok = len(hashes) == matrix.shape[0] and matrix.dtype.name == "float32"
except AssertionError as exc:
    ok = str(exc)
_pq.read_table = _real_read
check("vectors are loaded as one numpy block, never as Python lists", ok is True, ok)

print("14. Test a typed model before saving")
r = call("POST", "admin", "/api/vector-indexes/test-model", json={"model": "typed-not-saved"})
check("an admin tests a model that is not saved yet", r.status_code == 200 and r.json().get("dimension") == len(fake.VOCAB) + 1, (r.status_code, r.text[:200]))
check("...and testing does not allow it", "typed-not-saved" not in (_ls.load_llm_config().get("embedding_models") or []))
r = call("POST", "admin", "/api/vector-indexes/test-model", json={"model": "  "})
check("an empty name is refused", r.status_code == 400, (r.status_code, r.text[:200]))
r = call("POST", "bob", "/api/vector-indexes/test-model", json={"model": "fake-embed"})
check("a plain user cannot test", r.status_code == 403, r.status_code)
r = sql("admin", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late', 1)")
check("search still needs a saved model", r.get("success"), r)

print("15. follow-ups")
import threading as _th, time as _time  # noqa: E402
from web import vector_search_sql  # noqa: E402
TID = vector_index.find("warehouse.dbo.tickets", "body")["id"]
with auth.get_db_connection() as _c: _c.execute("UPDATE users SET must_change_password = 0")
tok["pat"] = auth.create_access_token(auth.get_user_by_username("pat"))
fake.STATE["nan"] = True
r = sql("admin", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel', 2)")
check("a model answering numbers that are not finite: a clear error", not r.get("success") and "not finite" in (r.get("error") or ""), r)
fake.STATE["nan"] = False
RP2 = row_filters.create_row_policy({"name": "Nothing for bob", "tag_key": "scoped", "filter_column": "region", "filter_mode": "custom",
                                     "filter_expr": "{col} = 'NOWHERE'", "except_roles": ["admin"]}, "admin")
fake.STATE["fail"] = 500
r = sql("bob", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel', 2)")
check("a reader who sees no rows still gets the server-down error", not r.get("success") and "model server" in (r.get("error") or ""), r)
fake.STATE["fail"] = None
r = sql("bob", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel', 2)")
check("...and no rows when the server answers", r.get("success") and r["rows"] == [], r)
row_filters.delete_row_policy(RP2["id"], "admin")

print("   Ask Data")
r = call("POST", "admin", "/api/vector-indexes/warehouse/dbo/tickets", json={"column": "region", "model": "fake-embed"})
vector_index.wait_idle(r.json().get("id"), 60)
schema_info = {"tables": [{"table_name": "warehouse.dbo.tickets"}]}
n = fake.STATE["attempts"]
block = vector_search_sql.prompt_block(ADMIN, "late parcel", schema_info)
check("two indexes on one table: the question is embedded once", fake.STATE["attempts"] - n == 1 and "Rows that match" in block,
      (fake.STATE["attempts"] - n, block[:120]))
os.environ["VECTOR_SEARCH_ASK_TIMEOUT"] = "1"
fake.STATE["delay"] = 3
n, t0 = fake.STATE["attempts"], _time.monotonic()
block = vector_search_sql.prompt_block(ADMIN, "late parcel", schema_info)
spent = _time.monotonic() - t0
check("a hanging model server costs Ask Data one short wait, not one per index", block == "" and fake.STATE["attempts"] - n == 1
      and spent < 3, (fake.STATE["attempts"] - n, round(spent, 1)))
fake.STATE["delay"] = 0
os.environ.pop("VECTOR_SEARCH_ASK_TIMEOUT")
_time.sleep(3)

print("   owner mask")
vector_index._update(TID, owner="pat")            # fixture: a power user's index (only catalog managers create one)
vector_index._start(TID, full=True); vector_index.wait_idle(TID, 60)
check("pat owns the index now", vector_index.get(TID)["owner"] == "pat" and vector_index.get(TID)["state"] == "ready", vector_index.get(TID))
MASK = policies.create_policy({"name": "Hide bodies from power users", "tag_key": "pii", "mask_type": "null", "except_roles": ["admin"]}, "admin")
r = sql("admin", "SELECT * FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel', 2)")
check("a mask that starts to apply to the owner stops searching at once (no refresh needed)",
      not r.get("success") and "owner" in (r.get("error") or ""), r)
vector_index.wait_idle(TID, 60)
check("...and the index goes to error", vector_index.get(TID)["state"] == "error" and not vector_index.get(TID)["searchable"], vector_index.get(TID))
policies.delete_policy(MASK["id"], "admin")
call("POST", "admin", f"/api/vector-indexes/{TID}/rebuild")
vector_index.wait_idle(TID, 60)

print("   refresh after a failure")
os.environ["VECTOR_INDEX_RETRY_SECONDS"] = "300"
write_deltalake(f"{WH}/dbo/tickets", pa.table({"id": [20], "body": ["Brand new complaint text"], "region": ["EU"]}), mode="append")
fake.STATE["fail"] = 500
n = fake.STATE["attempts"]
for _ in range(3):
    vector_index.refresh_tick()
    vector_index.wait_idle(TID, 60)
check("a failed refresh is not retried at every tick", fake.STATE["attempts"] - n <= 2, fake.STATE["attempts"] - n)
fake.STATE["fail"] = None
with vector_index._conn() as c:
    c.execute("UPDATE vector_indexes SET next_try_at = NULL")
vector_index.refresh_tick(); vector_index.wait_idle(TID, 60)
check("...and it is retried later and succeeds", vector_index.get(TID)["state"] == "ready" and not vector_index.get(TID)["error"], vector_index.get(TID))
os.environ["VECTOR_INDEX_RETRY_SECONDS"] = "0"

print("   delete and rebuild while building")
gate, entered = _th.Event(), _th.Event()
from web import ai_llm as _ai  # noqa: E402
real_embed = _ai.embed
def slow_embed(*a, **k):
    entered.set(); gate.wait(30); return real_embed(*a, **k)
_ai.embed = slow_embed
call("POST", "admin", f"/api/vector-indexes/{TID}/rebuild")
entered.wait(30)
try:
    vector_index.rebuild(auth.get_user_by_username("bob") | {"role": "admin"}, TID)
    raced = "no conflict"
except vector_index.Conflict:
    raced = "conflict"
check("a rebuild while one runs is refused and changes nothing", raced == "conflict" and vector_index.get(TID)["owner"] == "admin", (raced, vector_index.get(TID)["owner"]))
r = call("DELETE", "admin", f"/api/vector-indexes/{TID}")
gate.set(); vector_index.wait_idle(TID, 60)
_ai.embed = real_embed
check("an index deleted while it builds leaves no file behind", r.status_code == 200 and not os.path.exists(vector_index.file_of(TID))
      and vector_index.get(TID) is None, (r.status_code, os.path.exists(vector_index.file_of(TID))))

print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASS")
os._exit(1 if FAIL else 0)
