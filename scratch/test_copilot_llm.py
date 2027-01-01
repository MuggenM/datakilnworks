#!/usr/bin/env python3
"""The SQL copilot uses the ai_query server (local OpenAI-compatible LLM, allowed models only) for admins and power users, and
never invents a query (hand test J2: without an LLM it answered `SELECT * FROM <first table> LIMIT 25` from a keyword engine
that named dev-only demo tables, and rewrote an LLM's `FROM customers` to the demo table `dim_customers`).
    ci/run_test.sh copilot_llm
Throwaway warehouse with a Delta table `orders`; an in-process fake OpenAI-compatible server on 127.0.0.1."""
import json, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="copl_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  OLLAMA_HOST="http://127.0.0.1:9", LMSTUDIO_HOST="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


class Fake:
    """An OpenAI-compatible server: answers `content` (a list = one item per call, in order) or HTTP `status`, records every POST body."""
    def __init__(self):
        self.posts, self.content, self.status = [], "", 200
        fake = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                body = json.dumps({"data": [{"id": "small-model"}, {"id": "big-model"}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_POST(self):
                fake.posts.append((self.path, json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")))
                content = fake.content.pop(0) if isinstance(fake.content, list) else fake.content
                body = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]} if fake.status == 200 else {"error": "x"}).encode()
                self.send_response(fake.status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


import pyarrow as pa  # noqa: E402
from deltalake import write_deltalake  # noqa: E402
write_deltalake(f"{WH}/dbo/orders", pa.table({"order_id": [1, 2, 3], "amount": [9.5, 3.0, 7.25]}))

from fastapi.testclient import TestClient  # noqa: E402
from web import auth, llm_settings  # noqa: E402
import web.app as app_module  # noqa: E402
from web import genie  # noqa: E402
genie.OLLAMA_CANDIDATE_HOSTS[:] = []          # never a real Ollama / LM Studio of the machine the test runs on
genie.LMSTUDIO_CANDIDATE_HOSTS[:] = []

auth.create_user("pat", "userpass1234", "Pat", role="power_user")
auth.create_user("uma", "userpass1234", "Uma", role="user")
with auth.get_db_connection() as c:
    c.execute("UPDATE users SET must_change_password = 0")


def client(name):
    cl = TestClient(app_module.app, client=("203.0.113.7", 50000))
    cl.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return cl


ADMIN, POWER, USER = client("admin"), client("pat"), client("uma")
fake = Fake()
gen = lambda cl, **kw: cl.post("/api/sql/copilot/generate", json={"prompt": "count the rows of the table orders", **kw}).json()

print("no LLM at all")
r = gen(ADMIN)
check("without an LLM the copilot says so", r.get("success") is False and "No LLM" in (r.get("error") or ""), r)
check("...and invents no query", not r.get("sql"), r)
prov = ADMIN.get("/api/sql/copilot/providers").json()
check("...and lists no keyword engine", not any(p.get("id") == "heuristic" for p in prov.get("providers", [])) and prov.get("default_provider") in (None, ""), prov)

llm_settings.save_llm_config({"local_openai_base_url": fake.url, "ai_query_models": ["small-model", "big-model"]})

print("providers")
prov = ADMIN.get("/api/sql/copilot/providers").json()
local = [p for p in prov.get("providers", []) if p.get("id") == "local"]
check("an admin sees the ai_query server with its allowed models", local and local[0].get("models") == ["small-model", "big-model"], prov)
check("...as the default", prov.get("default_provider") == "local" and prov.get("default_model") == "small-model", prov)
check("...and its address is not sent to the browser", fake.url not in json.dumps(prov), prov)
check("a power user sees it too", any(p.get("id") == "local" for p in POWER.get("/api/sql/copilot/providers").json().get("providers", [])))
check("a plain user does not", not any(p.get("id") == "local" for p in USER.get("/api/sql/copilot/providers").json().get("providers", [])))

print("generating")
fake.content = json.dumps({"sql": "SELECT count(*) AS n FROM customers", "explanation": "Counts rows.", "tables_used": ["customers"]})
r = gen(ADMIN)
check("the admin gets the model's SQL unchanged (no rewrite to demo tables)", r.get("success") is True and r.get("sql") == "SELECT count(*) AS n FROM customers", r)
check("...from the local server", r.get("provider") == "local" and r.get("model") == "small-model", r)
path, body = fake.posts[-1] if fake.posts else ("", {})
check("...the request went to the configured server with the allowed model", path == "/v1/chat/completions" and body.get("model") == "small-model", (path, body.get("model")))
msgs = body.get("messages") or [{}]
check("...the schema (table orders, its columns) is in the system prompt", msgs[0].get("role") == "system" and "orders" in msgs[0].get("content", "") and "amount" in msgs[0].get("content", ""), msgs[0].get("content", "")[:300])
check("...the table is named in full, catalog and schema included (a bare name made models think there was no warehouse catalog)",
      "Table: warehouse.dbo.orders (" in msgs[0].get("content", ""), msgs[0].get("content", "")[:300])
check("...and Ask Data's table list names it in full too", any(t.get("name") == "warehouse.dbo.orders" for t in ADMIN.get("/api/genie/config").json().get("tables", [])),
      ADMIN.get("/api/genie/config").json().get("tables"))
sp = msgs[0].get("content", "")
check("...it says where DuckDB lists the tables (information_schema.tables with table_catalog / table_schema / table_name; duckdb_tables() "
      "shows no lakehouse table, they are views) and that row counts need COUNT(*)",
      all(w in sp for w in ("information_schema.tables", "table_catalog", "table_schema", "table_name", "VIEW", "COUNT(*)")) and "duckdb_tables" not in sp, sp[-700:])
check("...and how DuckDB computes time spans and periods (epoch / date_diff, never SQLite's strftime('%s'); a year as >= start and < next start)",
      all(w in sp for w in ("epoch(b - a) / 3600", "date_diff('hour', a, b)", "never strftime('%s'", "< '2026-01-01'")), sp[-900:])
check("...no demo table is named in the prompt", "silver_employees" not in json.dumps(body) and "nyse_tickers" not in json.dumps(body))
check("...the question is the user's message", msgs[-1].get("role") == "user" and "count the rows of the table orders" in msgs[-1].get("content", ""), msgs[-1])
fake.content = "Here you go:\n```sql\nSELECT count(*) FROM orders\n```"
r = gen(POWER, provider="local", model="big-model")
check("a power user gets SQL from a fenced code block", r.get("success") is True and r.get("sql") == "SELECT count(*) FROM orders" and fake.posts[-1][1].get("model") == "big-model", r)
fake.content = "I cannot help with that."
r = gen(ADMIN, provider="local")
check("an answer without SQL is an error, not a guess", r.get("success") is False and not r.get("sql"), r)

print("refusals")
n = len(fake.posts)
r = gen(ADMIN, provider="local", model="not-allowed")
check("a model that is not allowed is refused", r.get("success") is False and "not allowed" in (r.get("error") or ""), r)
r = gen(USER, provider="local", model="small-model")
check("a plain user cannot use the ai_query server", r.get("success") is False and "administrators and power users" in (r.get("error") or ""), r)
r = gen(USER)
check("...nor by default", r.get("success") is False and not r.get("sql"), r)
check("...and nothing reached the server", len(fake.posts) == n, len(fake.posts) - n)
r = gen(ADMIN, provider="heuristic")
check("the keyword engine is gone", r.get("success") is False and not r.get("sql"), r)
fake.status = 500
r = gen(ADMIN)
check("a failing server is an error, never a fallback query", r.get("success") is False and not r.get("sql") and "500" in (r.get("error") or ""), r)

print("Ask Data never invents a query either")
from unittest import mock  # noqa: E402
ask = lambda cl=ADMIN, **kw: cl.post("/api/genie/ask", json={"prompt": "show the top 5 earners by salary", **kw}).json()
def no_sql(r):
    m = r.get("assistant_message") or {}
    return not m.get("sql") and not (m.get("query_result") or {}).get("success")
cfg = ADMIN.get("/api/genie/config").json()
check("Ask Data lists no rule-based engine", not any(p.get("id") == "heuristic" for p in cfg.get("providers", [])) and cfg.get("default_provider") != "heuristic", cfg)
r = ask(USER)
check("without a model Ask Data answers with no SQL (a plain user: the local server is not theirs)", no_sql(r), r)
check("...and says that no model is available", "No language model" in (r.get("assistant_message") or {}).get("content", ""), r)
r = ask(USER, provider="heuristic")
check("asking for the old rule-based engine gives no SQL either", no_sql(r), r)
FAKE = {"providers": [{"id": "ollama", "name": "fake", "available": True, "models": ["m"]}], "default_provider": "ollama", "default_model": "m",
        "ollama_host": "http://127.0.0.1:9", "ollama_models": ["m"]}
def boom(*a, **k): raise RuntimeError("connection refused by the fake model")
with mock.patch.object(genie, "get_available_providers", lambda: FAKE), mock.patch.object(genie, "call_ollama", boom):
    r = ask(provider="ollama", model="m")
check("a failing model gives no SQL, never a fallback query", no_sql(r), r)
check("...and names the model's error", "connection refused by the fake model" in (r.get("assistant_message") or {}).get("content", ""), r)
with mock.patch.object(genie, "get_available_providers", lambda: FAKE), \
     mock.patch.object(genie, "call_ollama", lambda *a, **k: {"sql": "SELECT count(*) AS n FROM warehouse.dbo.orders", "explanation": "Counts orders."}):
    r = ask(provider="ollama", model="m")
m = r.get("assistant_message") or {}
seen_msgs = []
def record(host, model, msgs, **kw):
    seen_msgs.append(msgs)
    return {"sql": "SELECT 1 AS x", "explanation": "one"}
with mock.patch.object(genie, "get_available_providers", lambda: FAKE), mock.patch.object(genie, "call_ollama", record):
    ask(provider="ollama", model="m")
gp = (seen_msgs[0][0].get("content", "") if seen_msgs else "")
check("Ask Data's instructions point catalogue questions at information_schema.tables and row counts at COUNT(*), like the copilot's",
      all(w in gp for w in ("information_schema.tables", "table_catalog", "table_schema", "table_name", "VIEW")) and "COUNT(*) per table" in gp, gp[-900:])
check("...and the same time-span and period rule as the copilot", all(w in gp for w in ("epoch(b - a) / 3600", "date_diff('hour', a, b)", "never strftime('%s'", "< '2026-01-01'")), gp[-900:])
check("...ask for full catalog.schema.table names and no longer show a bare table name as the example",
      "catalog.schema.table" in gp and "SELECT * FROM silver_employees" not in gp and "Table: warehouse.dbo.orders (" in gp, gp[-900:])
check("a model that answers still gets its SQL run", m.get("sql") == "SELECT count(*) AS n FROM warehouse.dbo.orders" and (m.get("query_result") or {}).get("success"), r)

print("Ask Data on the local server (ai_query), like the copilot")
fake.status, n = 200, len(fake.posts)
cfg = ADMIN.get("/api/genie/config").json()
local = [p for p in cfg.get("providers", []) if p.get("id") == "local"]
check("an admin's Ask Data offers the ai_query server with its allowed models", local and local[0].get("models") == ["small-model", "big-model"], cfg.get("providers"))
check("...as the default", cfg.get("default_provider") == "local" and cfg.get("default_model") == "small-model", (cfg.get("default_provider"), cfg.get("default_model")))
check("...without sending its address to the browser", fake.url not in json.dumps(cfg) and "127.0.0.1:%d" % fake.server.server_port not in json.dumps(cfg))
check("a power user's offers it too", any(p.get("id") == "local" for p in POWER.get("/api/genie/config").json().get("providers", [])))
check("a plain user's does not", not any(p.get("id") == "local" for p in USER.get("/api/genie/config").json().get("providers", [])))
fake.content = json.dumps({"sql": "SELECT count(*) AS n FROM warehouse.dbo.orders", "explanation": "Counts orders.", "suggested_visualization": "table"})
r = ask(prompt="how many orders are there")
m = r.get("assistant_message") or {}
check("an admin's question is answered by the local server by default", m.get("provider") == "local" and m.get("model") == "small-model", (m.get("provider"), m.get("model")))
check("...its SQL is run", m.get("sql") == "SELECT count(*) AS n FROM warehouse.dbo.orders" and (m.get("query_result") or {}).get("success"), m)
path, body = fake.posts[-1] if len(fake.posts) > n else ("", {})
msgs = body.get("messages") or [{}]
check("...the call went to the configured server with the allowed model", path == "/v1/chat/completions" and body.get("model") == "small-model", (path, body.get("model")))
check("...with Ask Data's instructions as the system message", msgs[0].get("role") == "system" and "information_schema.tables" in msgs[0].get("content", "")
      and "Table: warehouse.dbo.orders (" in msgs[0].get("content", ""), msgs[0].get("content", "")[:300])
check("...and the question as the last message", msgs[-1] == {"role": "user", "content": "how many orders are there"}, msgs[-1])
fake.content = json.dumps({"sql": "SELECT sum(amount) AS total FROM warehouse.dbo.orders", "explanation": "Sums them."})
r2 = ask(prompt="and what is their total amount", chat_id=r.get("chat_id"), provider="local", model="big-model")
msgs = (fake.posts[-1][1].get("messages") or []) if fake.posts else []
check("a follow-up in the same chat sends the earlier turn too (question, then the answer's SQL), then the new question",
      [x.get("role") for x in msgs] == ["system", "user", "assistant", "user"] and msgs[1].get("content") == "how many orders are there"
      and "SELECT count(*) AS n FROM warehouse.dbo.orders" in msgs[2].get("content", "") and msgs[3].get("content") == "and what is their total amount",
      [(x.get("role"), x.get("content", "")[:60]) for x in msgs])
check("...with the model chosen", fake.posts[-1][1].get("model") == "big-model" and (r2.get("assistant_message") or {}).get("model") == "big-model", fake.posts[-1][1].get("model"))
n = len(fake.posts)
fake.content = [json.dumps({"sql": "SELECT count(*) FROM warehouse.dbo.no_such_table", "explanation": "x"}),
                json.dumps({"sql": "SELECT count(*) AS n FROM warehouse.dbo.orders", "explanation": "Counts orders."})]
m = ask(prompt="how many orders").get("assistant_message") or {}
check("a query that fails is sent back to the local server once to be fixed", len(fake.posts) - n == 2 and "no_such_table" in json.dumps(fake.posts[-1][1].get("messages", [])[-1]), len(fake.posts) - n)
check("...and the fixed query is run", m.get("sql") == "SELECT count(*) AS n FROM warehouse.dbo.orders" and (m.get("query_result") or {}).get("success") and "Auto-corrected" in m.get("content", ""), m)
n = len(fake.posts)
fake.content = json.dumps({"sql": "SELECT 1", "explanation": "x"})
m = ask(USER, provider="local", model="small-model").get("assistant_message") or {}
check("a plain user cannot use the local server from Ask Data", not m.get("sql") and "administrators and power users" in m.get("content", ""), m)
check("...and nothing reached the server", len(fake.posts) == n, len(fake.posts) - n)
fake.content = "I would rather not."
m = ask().get("assistant_message") or {}
check("an answer without SQL from the local server gives no SQL", not m.get("sql") and not (m.get("query_result") or {}).get("success"), m)
fake.status = 500
m = ask().get("assistant_message") or {}
check("a failing local server gives no SQL and says why", not m.get("sql") and "could not answer (local)" in m.get("content", ""), m)
fake.status = 200

print("slow thinking models (hand test N36: a reasoning model at 6 tokens/s hit the 60 s timeout and the 512-token limit)")
import time as _time  # noqa: E402
class Slow:
    """Answers each POST after `delay` s with `reply` (an LM Studio / Ollama body), records every body."""
    def __init__(self):
        self.posts, self.delay, self.reply = [], 0, {}
        me = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                me.posts.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))
                _time.sleep(me.delay)
                body = json.dumps(me.reply).encode()
                try:
                    self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                except OSError:
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
slow = Slow()
MSGS = [{"role": "user", "content": "count the orders"}]
ANSWER = {"choices": [{"message": {"role": "assistant", "content": '{"sql": "SELECT 1", "explanation": "one"}'}, "finish_reason": "stop"}]}
slow.reply = ANSWER
genie.call_lmstudio(slow.url, "m", MSGS)
check("LM Studio may write 4096 tokens by default (thinking + answer)", slow.posts[-1].get("max_tokens") == 4096, slow.posts[-1])
check("the default wait for a model is 300 s", genie.llm_timeout() == 300, genie.llm_timeout())
os.environ.update(LLM_MAX_TOKENS="1000", LLM_TIMEOUT_SECONDS="1")
genie.call_lmstudio(slow.url, "m", MSGS)
check("LLM_MAX_TOKENS sets the limit", slow.posts[-1].get("max_tokens") == 1000, slow.posts[-1])
slow.delay = 2
try:
    genie.call_lmstudio(slow.url, "m", MSGS); err = ""
except Exception as e:
    err = str(e)
check("LLM_TIMEOUT_SECONDS sets the wait", "timed out" in err.lower(), err)
slow.delay = 0
os.environ.pop("LLM_TIMEOUT_SECONDS"); os.environ.pop("LLM_MAX_TOKENS")
slow.reply = {"choices": [{"message": {"role": "assistant", "content": "", "reasoning_content": "The user wants to count..."}, "finish_reason": "length"}]}
try:
    genie.call_lmstudio(slow.url, "m", MSGS); err = ""
except Exception as e:
    err = str(e)
check("a model that ran out of tokens while thinking says so", "token" in err and "thinking" in err and "LLM_MAX_TOKENS" in err, err)
slow.reply = {"message": {"role": "assistant", "content": ""}, "done_reason": "length"}
try:
    genie.call_ollama(slow.url, "m", MSGS); err = ""
except Exception as e:
    err = str(e)
check("...for Ollama too", "token" in err and "LLM_MAX_TOKENS" in err, err)
slow.reply = {"message": {"role": "assistant", "content": '{"sql": "SELECT 1"}'}, "done_reason": "stop"}
genie.call_ollama(slow.url, "m", MSGS)
check("Ollama may write 4096 tokens by default", (slow.posts[-1].get("options") or {}).get("num_predict") == 4096, slow.posts[-1])

print()
print("FAILED: " + ", ".join(FAIL) if FAIL else "ALL PASSED")
os._exit(1 if FAIL else 0)
