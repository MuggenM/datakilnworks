#!/usr/bin/env python3
"""Text AI functions (web/ai_sql.py, design docs/superpowers/specs/2026-12-24-text-ai-functions-design.md): ai_classify(text, labels),
ai_summarize, ai_translate, ai_analyze_sentiment, ai_extract through the ai_query path (admins and power users, the SQL editor, the
local server, allowed models), the optional settings struct {'model', 'max_calls'}, the ceilings, the time limit growing with
max_calls, answers checked (never a guess). Throwaway warehouse; an in-process fake OpenAI-compatible server on 127.0.0.1.
  CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh ai_text_functions"""
import json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="aitext_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "OPENAI_API_KEY", "AI_QUERY_MAX_CALLS",
          "AI_QUERY_TIMEOUT", "AI_QUERY_MAX_CALLS_CEILING", "AI_QUERY_TIMEOUT_CEILING"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


class Fake:
    """An OpenAI-compatible server. `reply(body) -> str` decides the answer; `sleep` seconds before answering."""
    def __init__(self):
        self.requests, self.sleep = [], 0.0
        self.reply = lambda body: "x"
        fake = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def handle(self):
                try: super().handle()
                except (BrokenPipeError, ConnectionResetError): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.requests.append(body)
                if fake.sleep: time.sleep(fake.sleep)
                out = json.dumps({"choices": [{"message": {"role": "assistant", "content": fake.reply(body)}}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out)))
                self.end_headers(); self.wfile.write(out)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def system_of(body): return next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
def user_of(body): return body["messages"][-1]["content"]

FAKE = Fake()
from web import llm_settings as ls, ai_sql, ai_llm
ls.save_llm_config({"local_openai_base_url": FAKE.url, "local_openai_api_key": "__CLEAR__", "ai_query_models": ["small-model", "big-model"]})

print("1. parsing, settings and limits")
D = ai_sql.detect_llm_use
for q in ("SELECT ai_classify(t, ['a', 'b']) FROM x", "SELECT ai_summarize(t) FROM x", "SELECT AI_TRANSLATE(t, 'de') FROM x",
          "SELECT ai_analyze_sentiment(t) FROM x", "SELECT ai_extract(t, ['name']) FROM x", "WITH c AS (SELECT ai_summarize(t) s FROM x) SELECT * FROM c"):
    check(f"uses the LLM: {q[:55]}", D(q) is True)
check("ai_classify(model, features) is not an LLM call", D("SELECT ai_classify('employee_turnover_predictor', {'tenure_years': 1})") is False)
check("unparsable SQL naming a text function counts as LLM use", D("SELECT ai_summarize(t FROM") is True)
P = ai_sql.llm_problem
for q, frag in (("SELECT ai_classify(t, [t]) FROM x", "literal"), ("SELECT ai_classify(t, ['a']) FROM x", "2"),
                ("SELECT ai_classify(t, ['a', 'A']) FROM x", "different"), ("SELECT ai_summarize(t, 2) FROM x", "max_words"),
                ("SELECT ai_summarize(t, {'colour': 'red'}) FROM x", "colour"), ("SELECT ai_summarize(t, {'max_calls': 0}) FROM x", "max_calls"),
                ("SELECT ai_summarize(t, {'max_calls': 5000}) FROM x", "1000"), ("SELECT ai_summarize(t, {'model': 'nope'}) FROM x", "not allowed"),
                ("SELECT ai_translate(t, 'de; drop table') FROM x", "language"), ("SELECT ai_translate(t) FROM x", "language"),
                ("SELECT ai_extract(t, ['na-me!']) FROM x", "field"), ("SELECT ai_extract(t, []) FROM x", "field"),
                ("SELECT ai_analyze_sentiment(t, 'x') FROM x", "settings"), ("SELECT ai_summarize(t, 20, {'max_calls': 5}, 1) FROM x", "argument"),
                ("CREATE VIEW v AS SELECT ai_summarize(t) FROM x", "view"),
                ("SELECT ai_query('small-model', t, {'max_calls': 5000}) FROM x", "1000")):
    e = P(q)
    check(f"refused before anything runs: {q[:60]}", e is not None and frag.lower() in e.lower(), e)
check("good calls have no problem", P("SELECT ai_classify(t, ['a', 'b'], {'model': 'big-model', 'max_calls': 300}), ai_summarize(t, 20), "
                                      "ai_translate(t, 'pt-BR'), ai_extract(t, ['name', 'due date']), ai_query('small-model', t, {'max_calls': 7}) FROM x") is None,
      P("SELECT ai_classify(t, ['a', 'b'], {'model': 'big-model', 'max_calls': 300}) FROM x"))
M = ai_sql.statement_max_calls
check("max_calls: 100 by default", M("SELECT ai_summarize(t) FROM x") == 100)
check("max_calls: the highest named in the statement", M("SELECT ai_summarize(t, {'max_calls': 300}), ai_query('small-model', t, {'max_calls': 700}) FROM x") == 700)
check("the reserved name is refused in a user's text", ai_sql.mentions_reserved("SELECT AI_TEXT_LLM('t', 'ai_summarize', 'x', '{}')"))
b = ai_llm.new_budget(); check("budget: 100 calls, 300 s (3 s a call: a 35B model needs ~1.4 s)", b.max_calls == 100 and 298 <= b.seconds <= 300, (b.max_calls, b.seconds))
b = ai_llm.new_budget(150); check("budget: 150 calls get 450 s", 448 <= b.seconds <= 450, b.seconds)
b = ai_llm.new_budget(500); check("budget: 500 calls get 1500 s", b.max_calls == 500 and 1498 <= b.seconds <= 1500, b.seconds)
b = ai_llm.new_budget(1000); check("budget: never more than the 1800 s ceiling", 1798 <= b.seconds <= 1800, b.seconds)
b = ai_llm.new_budget(20); check("budget: fewer calls keep at least 300 s", 298 <= b.seconds <= 300, b.seconds)
os.environ["AI_QUERY_MAX_CALLS_CEILING"] = "50"
check("the ceiling is the operator's setting", "50" in (P("SELECT ai_summarize(t, {'max_calls': 51}) FROM x") or ""))
os.environ.pop("AI_QUERY_MAX_CALLS_CEILING")

print("2. in the SQL editor")
import pyarrow as pa
from deltalake import write_deltalake
from fastapi.testclient import TestClient
from web import auth, serving
from web.governance import tags, policies
import web.app as app_module
write_deltalake(f"{WH}/dbo/tickets", pa.table({"id": [1, 2, 3], "txt": ["The parcel never came", None, "Thanks, all good"],
                                                 "secret": ["TOPSECRET"] * 3}))
serving.init_serving_db()
for name, role in (("paula", "power_user"), ("alice", "user")):
    auth.create_user(name, "userpass1234", name.title(), role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
def client(name):
    c = TestClient(app_module.app, client=("203.0.113.7", 50000))
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
ADMIN, PAULA, ALICE = client("admin"), client("paula"), client("alice")
def sql(c, q, **kw): return c.post("/api/sql/execute", json=dict({"query": q}, **kw)).json()
def col(r, k="v"): return [row[k] for row in (r.get("rows") or [])]

FAKE.reply = lambda b: "Complaint." if "parcel" in user_of(b) else '"praise"'
n = len(FAKE.requests)
r = sql(ADMIN, "SELECT id, ai_classify(txt, ['complaint', 'question', 'Praise']) AS v FROM dbo.tickets ORDER BY id")
check("ai_classify: the label as written in the list", r.get("success") and col(r) == ["complaint", None, "Praise"], r)
check("...a NULL text makes no call", len(FAKE.requests) - n == 2 and r.get("llm_calls") == 2, (len(FAKE.requests) - n, r.get("llm_calls")))
req = FAKE.requests[-1]
check("...the labels are in the instructions, the text is the user's message", "complaint" in system_of(req) and "question" in system_of(req)
      and user_of(req) == "Thanks, all good" and req["model"] == "small-model", req)
check("...the default model is the first allowed one", req["model"] == "small-model")
FAKE.reply = lambda b: "spam"
r = sql(ADMIN, "SELECT ai_classify(txt, ['complaint', 'question']) AS v FROM dbo.tickets")
check("ai_classify: an answer that is no label fails the query", not r.get("success") and "ai_classify" in (r.get("error") or "")
      and "label" in (r.get("error") or ""), r)
FAKE.reply = lambda b: "<think>the user is happy</think>\nPositive"
r = sql(ADMIN, "SELECT ai_analyze_sentiment(txt) AS v FROM dbo.tickets WHERE id = 3")
check("ai_analyze_sentiment: one of four words; a thinking block is dropped", r.get("success") and col(r) == ["positive"], r)
FAKE.reply = lambda b: "great"
r = sql(ADMIN, "SELECT ai_analyze_sentiment(txt) AS v FROM dbo.tickets WHERE id = 1")
check("...anything else fails", not r.get("success") and "ai_analyze_sentiment" in (r.get("error") or ""), r)
FAKE.reply = lambda b: '```json\n{"name": "Ada", "due date": null}\n```'
r = sql(ADMIN, "SELECT ai_extract(txt, ['name', 'due date']) AS v FROM dbo.tickets WHERE id = 1")
check("ai_extract: a JSON object with exactly the fields", r.get("success") and json.loads(col(r)[0]) == {"name": "Ada", "due date": None}, r)
for bad in ('{"name": "Ada"}', '{"name": "Ada", "due date": null, "extra": 1}', "Ada, tomorrow", '{"name": {"first": "Ada"}, "due date": null}'):
    FAKE.reply = lambda b, bad=bad: bad
    r = sql(ADMIN, f"SELECT ai_extract(txt || '{len(bad)}', ['name', 'due date']) AS v FROM dbo.tickets WHERE id = 1")
    check(f"ai_extract refuses {bad[:40]!r}", not r.get("success") and "ai_extract" in (r.get("error") or ""), r)
FAKE.reply = lambda b: "Parcel missing."
r = sql(ADMIN, "SELECT ai_summarize(txt, 5) AS v FROM dbo.tickets WHERE id = 1")
check("ai_summarize: the summary; the word limit is in the instructions", r.get("success") and col(r) == ["Parcel missing."]
      and "5 words" in system_of(FAKE.requests[-1]), (r, system_of(FAKE.requests[-1])))
FAKE.reply = lambda b: " ".join(["word"] * 11)
r = sql(ADMIN, "SELECT ai_summarize(txt || '!', 5) AS v FROM dbo.tickets WHERE id = 1")
check("...more than twice the words fails", not r.get("success") and "ai_summarize" in (r.get("error") or ""), r)
FAKE.reply = lambda b: "Das Paket kam nie an"
r = sql(ADMIN, "SELECT ai_translate(txt, 'German') AS v FROM dbo.tickets WHERE id = 1")
check("ai_translate: the translation; the language is in the instructions", r.get("success") and col(r) == ["Das Paket kam nie an"]
      and "German" in system_of(FAKE.requests[-1]), r)
FAKE.reply = lambda b: "   "
r = sql(ADMIN, "SELECT ai_translate(txt, 'de') AS v FROM dbo.tickets WHERE id = 1")
check("...an empty answer fails", not r.get("success") and "ai_translate" in (r.get("error") or ""), r)
FAKE.reply = lambda b: "ok"
r = sql(ADMIN, "SELECT ai_summarize(txt, {'model': 'big-model'}) AS v FROM dbo.tickets WHERE id = 3")
check("settings: another allowed model", r.get("success") and FAKE.requests[-1]["model"] == "big-model", FAKE.requests[-1].get("model"))
r = sql(ADMIN, "SELECT ai_query('small-model', txt, {'max_calls': 5}) AS v FROM dbo.tickets WHERE id = 3")
check("ai_query takes the settings too", r.get("success") and col(r) == ["ok"], r)

print("3. the per-query limit")
os.environ["AI_QUERY_MAX_CALLS"] = "1"
r = sql(ADMIN, "SELECT ai_summarize(txt || 'L') AS v FROM dbo.tickets")
check("over the default limit: the query fails and says how to raise it", not r.get("success") and "limited to 1" in (r.get("error") or "")
      and "max_calls" in (r.get("error") or ""), r)
r = sql(ADMIN, "SELECT ai_summarize(txt || 'L', {'max_calls': 2}) AS v FROM dbo.tickets")
check("max_calls raises it for that query", r.get("success") and len(r["rows"]) == 3, r)
os.environ.pop("AI_QUERY_MAX_CALLS")
os.environ["AI_QUERY_MAX_CALLS_CEILING"] = "5"
n = len(FAKE.requests)
r = sql(ADMIN, "SELECT ai_summarize(txt || 'C', {'max_calls': 6}) AS v FROM dbo.tickets")
check("above the ceiling: refused with the ceiling, nothing sent", not r.get("success") and "5" in (r.get("error") or "") and len(FAKE.requests) == n, r)
os.environ.pop("AI_QUERY_MAX_CALLS_CEILING")
os.environ["AI_QUERY_TIMEOUT"] = "2"; FAKE.sleep = 3
r = sql(ADMIN, "SELECT ai_summarize(txt || 'T') AS v FROM dbo.tickets WHERE id = 1")
err = r.get("error") or ""
check("the time limit: 2 s for 100 calls", not r.get("success") and "took longer than 2 s" in err, r)
check("...the message names the AI calls, not ai_query", "AI calls of this query" in err and not err.startswith("ai_query"), err)
check("...says how far it got and how long a call took", "1 model call" in err and " s each" in err, err)
check("...and what to do", "fewer rows" in err and "AI_QUERY_TIMEOUT" in err and "2 s per 100 calls" in err, err)
r = sql(ADMIN, "SELECT ai_summarize(txt || 'T2', {'max_calls': 300}) AS v FROM dbo.tickets WHERE id = 1")
check("...grows with max_calls (6 s for 300)", r.get("success") and col(r) == ["ok"], r)
FAKE.sleep = 0; os.environ.pop("AI_QUERY_TIMEOUT")

print("4. who and what")
n = len(FAKE.requests)
r = sql(ALICE, "SELECT ai_summarize(txt) AS v FROM dbo.tickets")
check("a plain user is refused, nothing sent", not r.get("success") and "administrators and power users" in (r.get("error") or "") and len(FAKE.requests) == n, r)
FAKE.reply = lambda b: "positive"
r = sql(PAULA, "SELECT ai_analyze_sentiment(txt) AS v FROM dbo.tickets WHERE id = 3")
check("a power user may", r.get("success") and col(r) == ["positive"], r)
r = sql(ALICE, "SELECT ai_classify('employee_turnover_predictor', {'tenure_years': 0.5, 'salary': 40000, 'satisfaction_score': 0.2, 'overtime_hours': 20}) AS v")
check("ai_classify(model, features) still works for anyone", r.get("success") and r["rows"], r)
r = sql(ADMIN, "SELECT ai_text_llm('x', 'ai_summarize', 'hello', '{}') AS v")
check("the reserved function is refused for an admin too", not r.get("success") and "reserved" in (r.get("error") or ""), r)
import asyncio
r = asyncio.run(app_module.run_sql_as(app_module.QueryRequest(query="SELECT ai_summarize(txt) AS v FROM dbo.tickets"),
                                      auth.get_user_by_username("admin"), client="NOTEBOOK_SANDBOX"))
check("only in the SQL editor", not r.get("success") and "SQL editor" in (r.get("error") or ""), r)
tags.create_definition("aitx")
tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="tickets", column_name="secret", tag_key="aitx", tag_value="s")
policies.create_policy({"name": "aitx mask", "tag_key": "aitx", "tag_value": "s", "mask_type": "redact"})
FAKE.reply = lambda b: "neutral"; n = len(FAKE.requests)
r = sql(PAULA, "SELECT ai_analyze_sentiment(secret) AS v FROM dbo.tickets")
sent = [user_of(b) for b in FAKE.requests[n:]]
check("a masked column reaches the model masked", r.get("success") and sent and all("TOPSECRET" not in s for s in sent), (r, sent))
check("the budgets are released", ai_sql._BUDGETS == {}, ai_sql._BUDGETS)

FAKE.server.shutdown()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
