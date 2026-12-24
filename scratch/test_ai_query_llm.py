#!/usr/bin/env python3
"""ai_query with a local OpenAI-compatible LLM server: only a private / NetBird / loopback address, only allowed models, only for admins
and power users, within limits per statement. Throwaway warehouse; an in-process fake OpenAI-compatible server on 127.0.0.1.

Sections: settings (web/llm_settings.py), call (web/ai_llm.py), sql (execute_sql)."""
import json, os, stat, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp(prefix="aiq_")
WH = os.path.join(TMP, "warehouse")
for d in (f"{WH}/dbo", f"{WH}/.metadata", f"{TMP}/nb/Shared"): os.makedirs(d)
os.environ.update(WAREHOUSE_DIR=WH, NOTEBOOKS_DIR=f"{TMP}/nb", INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_ENDPOINT="http://127.0.0.1:9", WH_ETL_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "GOVERNANCE_ENFORCEMENT", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "OPENAI_API_KEY", "AI_QUERY_MAX_CALLS", "AI_QUERY_TIMEOUT"):
    os.environ.pop(v, None)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:300]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


# --- a fake OpenAI-compatible server ------------------------------------------------------------------------------------------------
class Fake:
    """Records every request. mode: echo (answer "ECHO:" + prompt), sleep:<s>, redirect:<url>, nochoices, nullcontent, huge, status:<n>."""
    def __init__(self):
        self.requests, self.mode = [], "echo"
        fake = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def handle(self):
                try: super().handle()
                except (BrokenPipeError, ConnectionResetError): pass          # a client that stopped waiting (cancel, timeout)
            def _send(self, code, obj=None, headers=None, raw=None):
                body = raw if raw is not None else json.dumps(obj).encode()
                self.send_response(code)
                for k, v in (headers or {}).items(): self.send_header(k, v)
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers()
                self.wfile.write(body)
            def do_GET(self):
                fake.requests.append(("GET", self.path, dict(self.headers), None))
                if self.path.endswith("/models"): self._send(200, {"data": [{"id": "small-model"}, {"id": "big-model"}]})
                else: self._send(404, {})
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.requests.append(("POST", self.path, dict(self.headers), body))
                mode = fake.mode
                if mode.startswith("sleep:"): time.sleep(float(mode.split(":")[1])); mode = "echo"
                if mode.startswith("redirect:"): return self._send(302, {}, {"Location": mode.split(":", 1)[1]})
                if mode.startswith("status:"): return self._send(int(mode.split(":")[1]), {"error": "x"})
                if mode == "nochoices": return self._send(200, {"id": "x"})
                if mode == "nullcontent": return self._send(200, {"choices": [{"message": {"role": "assistant", "content": None}}]})
                if mode == "huge": return self._send(200, {"choices": [{"message": {"content": "x" * 40000}}]})
                prompt = body["messages"][-1]["content"]
                self._send(200, {"choices": [{"message": {"role": "assistant", "content": "ECHO:" + prompt}}]})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def posts(self): return [r for r in self.requests if r[0] == "POST"]


NODE = Fake(); NODE.mode = "status:500"          # stands in for the warehouse's compute node: records what reaches it
os.environ["WH_STARTER_ENDPOINT"] = f"http://127.0.0.1:{NODE.server.server_port}"


def section_settings():
    print("== settings", flush=True)
    from web import llm_settings as ls
    for url in ("http://192.168.7.20:8080/api/v1", "http://100.70.1.2:8000/v1", "http://127.0.0.1:1234/v1", "http://10.1.2.3/v1", "http://[fc00::1]:8000/v1",
                "https://172.20.0.5/v1/"):
        try: got = ls.check_local_base_url(url); ok = not got.endswith("/")
        except ValueError as e: ok, got = False, str(e)
        check(f"accepted: {url}", ok, got)
    for url in ("http://example.com/v1", "http://8.8.8.8/v1", "ftp://10.0.0.1", "http://user:pw@10.0.0.1/", "http://[::ffff:8.8.8.8]/",
                "http://3232235530/v1", "http://localhost:8000/v1", "http://10.0.0.1/v1?x=1", "http://0.0.0.0/v1", "http://169.254.169.254/v1", ""):
        try: ls.check_local_base_url(url); refused = False
        except ValueError: refused = True
        check(f"refused: {url!r}", refused)

    fake = Fake()
    try:
        ls.save_llm_config({"local_openai_base_url": "http://8.8.8.8/v1"}); saved_public = True
    except ValueError:
        saved_public = False
    check("save refuses a public address", not saved_public)
    out = ls.save_llm_config({"local_openai_base_url": fake.url + "/", "local_openai_api_key": "sk-local-123456789", "ai_query_models": ["small-model", " big-model "]})
    check("the key comes back masked", out.get("local_openai_api_key_set") is True and "123456789" not in json.dumps(out), out)
    check("the URL is stored without the trailing /", out.get("local_openai_base_url") == fake.url, out.get("local_openai_base_url"))
    check("the allowed models are stored, trimmed", out.get("ai_query_models") == ["small-model", "big-model"], out.get("ai_query_models"))
    ls.save_llm_config({"local_openai_api_key": out["local_openai_api_key_masked"]})
    check("a masked value keeps the stored key", ls.load_llm_config().get("local_openai_api_key") == "sk-local-123456789")
    check("the file is 0600", stat.S_IMODE(os.stat(ls.LLM_CONFIG_FILE).st_mode) == 0o600, oct(os.stat(ls.LLM_CONFIG_FILE).st_mode))
    for bad in (["x" * 201], ["a\nb"], [f"m{i}" for i in range(21)], "small-model", [""]):
        try: ls.save_llm_config({"ai_query_models": bad}); refused = False
        except ValueError: refused = True
        check(f"bad model list refused: {str(bad)[:30]}", refused)
    r = ls.test_llm_connection(provider="local_openai")
    check("Test lists the server's models", r.get("success") and r.get("models") == ["small-model", "big-model"], r)
    check("Test sent the key", any(h.get("Authorization") == "Bearer sk-local-123456789" for m, p, h, b in fake.requests if m == "GET"), fake.requests[-1:])
    r = ls.test_llm_connection(provider="local_openai", host="http://8.8.8.8/v1")
    check("Test refuses a public address", r.get("success") is False, r)
    ls.save_llm_config({"local_openai_api_key": "__CLEAR__"})
    check("__CLEAR__ clears the key", ls.load_llm_config().get("local_openai_api_key") == "")

    from fastapi.testclient import TestClient
    from web import auth
    import web.app as app_module
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    C = TestClient(app_module.app, client=("203.0.113.7", 50000))
    C.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username("admin")))
    r = C.post("/api/settings/llm", json={"local_openai_base_url": fake.url, "ai_query_models": ["small-model"]})
    check("the settings route stores the new fields", r.status_code == 200 and r.json()["config"].get("ai_query_models") == ["small-model"], (r.status_code, r.text))
    r = C.post("/api/settings/llm", json={"local_openai_base_url": "http://example.com/v1"})
    check("the settings route refuses a public address", r.status_code == 400, (r.status_code, r.text))
    r = C.post("/api/settings/llm/test", json={"provider": "local_openai"})
    check("the test route lists the models", r.status_code == 200 and r.json().get("models") == ["small-model", "big-model"], r.text)
    fake.server.shutdown()


def section_call():
    print("== call", flush=True)
    from web import llm_settings as ls, ai_llm
    fake = Fake(); other = Fake()
    ls.save_llm_config({"local_openai_base_url": fake.url, "local_openai_api_key": "__CLEAR__", "ai_query_models": ["small-model"]})
    def B(calls=100, secs=30): return ai_llm.Budget(calls, time.monotonic() + secs)
    def err(fn):
        try: fn(); return None
        except ai_llm.AiQueryError as e: return str(e)

    b = B()
    check("answers: the model's text comes back", ai_llm.chat("small-model", "hello", b) == "ECHO:hello")
    req = fake.posts()[-1]
    check("answers: an OpenAI chat request", req[1] == "/v1/chat/completions" and req[3]["model"] == "small-model" and req[3]["messages"] == [{"role": "user", "content": "hello"}]
          and req[3].get("stream") is False, req)
    n = len(fake.posts()); ai_llm.chat("small-model", "hello", b)
    check("cache: the same text twice is one request", len(fake.posts()) == n and b.calls == 1, (len(fake.posts()), n, b.calls))
    b = B(calls=2)
    ai_llm.chat("small-model", "a", b); ai_llm.chat("small-model", "b", b)
    e = err(lambda: ai_llm.chat("small-model", "c", b))
    check("max_calls: the third distinct call fails", (e or "").startswith("ai_query is limited to 2 model calls per query") and "max_calls" in e, e)
    b = ai_llm.Budget(100, time.monotonic() - 1)
    e = err(lambda: ai_llm.chat("small-model", "late", b))
    check("deadline: past it, no call", e is not None and "took longer than" in e, e)
    e = err(lambda: ai_llm.chat("big-model", "x", B()))
    check("not_allowed: a model not in the list", e == "model 'big-model' is not allowed for ai_query", e)
    n = len(other.posts())
    fake.mode = "redirect:" + other.url + "/chat/completions"
    e = err(lambda: ai_llm.chat("small-model", "r", B()))
    check("redirect_not_followed: an error", e is not None and "redirect" in e, e)
    check("redirect_not_followed: the other server got nothing", len(other.posts()) == n)
    for mode in ("nochoices", "nullcontent"):
        fake.mode = mode
        e = err(lambda: ai_llm.chat("small-model", "o" + mode, B()))
        check(f"odd_answers: {mode}", e == "the model gave no answer", e)
    fake.mode = "huge"
    e = err(lambda: ai_llm.chat("small-model", "big answer", B()))
    check("too_long_answer: over 32 KB is an error", e is not None and "32 KB" in e, e)
    fake.mode = "status:500"
    e = err(lambda: ai_llm.chat("small-model", "s500", B()))
    check("an HTTP error says so", e is not None and "500" in e, e)
    fake.mode = "echo"
    n = len(fake.posts()); b = B()
    check("null_and_empty: NULL gives NULL without a call", ai_llm.chat("small-model", None, b) is None and len(fake.posts()) == n and b.calls == 0)
    check("null_and_empty: an empty text is asked", ai_llm.chat("small-model", "", b) == "ECHO:" and len(fake.posts()) == n + 1)
    ai_llm.chat("small-model", "y" * 9000, B())
    check("the input is cut at 8,000 characters", len(fake.posts()[-1][3]["messages"][0]["content"]) == 8000)
    ls.save_llm_config({"local_openai_api_key": "sk-local-abc"})
    ai_llm.chat("small-model", "with key", B())
    check("the key is sent as a Bearer token", fake.posts()[-1][2].get("Authorization") == "Bearer sk-local-abc", fake.posts()[-1][2])
    b = B(); b.cancelled = True
    e = err(lambda: ai_llm.chat("small-model", "cancelled", b))
    check("a cancelled budget makes no call", e is not None and "cancelled" in e, e)
    fake.mode = "sleep:5"
    t = time.time(); e = err(lambda: ai_llm.chat("small-model", "slow", ai_llm.Budget(100, time.monotonic() + 2)))
    check("a call never outlives the deadline", e is not None and time.time() - t < 4.5, (e, time.time() - t))
    fake.mode = "echo"

    n_other = len(other.requests)
    os.environ.update(HTTP_PROXY=other.url.rsplit("/v1", 1)[0], HTTPS_PROXY=other.url.rsplit("/v1", 1)[0], NO_PROXY="")
    got = ai_llm.chat("small-model", "via proxy?", B())
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"): os.environ.pop(v, None)
    check("a proxy in the environment is not used (values go only to the configured address)", got == "ECHO:via proxy?" and len(other.requests) == n_other,
          (got, other.requests[n_other:]))

    port = fake.server.server_port
    fake.server.shutdown(); fake.server.server_close()
    e = err(lambda: ai_llm.chat("small-model", "unreachable", B()))
    check("unreachable: a closed port", e == "the LLM server is not reachable", e)
    os.environ["OPENAI_API_KEY"] = "sk-cloud-should-never-be-used"
    ls.save_llm_config({"local_openai_base_url": ""})
    n = len(other.requests)
    e = err(lambda: ai_llm.chat("small-model", "cloud?", B()))
    check("no_cloud_keys: no local server = an error, nothing sent", e == "no local LLM server is configured" and len(other.requests) == n, e)
    os.environ.pop("OPENAI_API_KEY", None)
    other.server.shutdown()


def section_sql():
    print("== sql", flush=True)
    import pyarrow as pa
    from deltalake import write_deltalake
    from fastapi.testclient import TestClient
    from web import auth, ai_sql, llm_settings as ls, serving
    from web.governance import tags, policies
    import web.app as app_module
    write_deltalake(f"{WH}/dbo/notes", pa.table({"txt": ["a", "b", "c"], "secret": ["TOPSECRET"] * 3}))
    serving.init_serving_db()
    fake = Fake()
    ls.save_llm_config({"local_openai_base_url": fake.url, "local_openai_api_key": "__CLEAR__", "ai_query_models": ["small-model"]})
    for name, role in (("paula", "power_user"), ("alice", "user")):
        if not auth.get_user_by_username(name): auth.create_user(name, "userpass1234", name.title(), role=role)
    with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
    def client(name):
        c = TestClient(app_module.app, client=("203.0.113.7", 50000))
        c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
        return c
    ADMIN, PAULA, ALICE = client("admin"), client("paula"), client("alice")
    def sql(c, q, **kw): return c.post("/api/sql/execute", json=dict({"query": q}, **kw)).json()

    Q = "SELECT txt, ai_query('small-model', txt) AS ans FROM dbo.notes ORDER BY txt"
    n = len(NODE.posts())
    r = sql(ADMIN, Q)
    check("admin_gets_answers: one answer per row", r.get("success") and [row["ans"] for row in r["rows"]] == ["ECHO:a", "ECHO:b", "ECHO:c"], r)
    check("admin_gets_answers: the answer counts the calls", r.get("llm_calls") == 3, r.get("llm_calls"))
    check("not_on_compute_node: the node got nothing", len(NODE.posts()) == n, NODE.posts()[n:])
    check("no token or reserved name in the answer", "ai_query_llm" not in json.dumps(r), r)
    r2 = sql(ADMIN, "SELECT 1 AS one")
    check("(a query without ai_query still goes to the node first)", len(NODE.posts()) > n, len(NODE.posts()))
    r = sql(PAULA, Q)
    check("power_user_too", r.get("success") and len(r["rows"]) == 3, r)

    n = len(fake.posts())
    r = sql(ALICE, Q)
    check("plain_user_refused: an error", not r.get("success") and "administrators and power users" in (r.get("error") or ""), r)
    check("plain_user_refused: nothing reached the server", len(fake.posts()) == n)
    r = sql(ALICE, "SELECT ai_query('employee_turnover_predictor', {'tenure_years': 0.5, 'salary': 40000, 'satisfaction_score': 0.2, 'overtime_hours': 20}) AS v")
    check("plain_user_registered_model_ok", r.get("success") and str(r["rows"][0]["v"]).startswith("DEMO"), r)
    for q in ('SELECT "AI_QUERY"(\'small-model\', txt) FROM dbo.notes', "WITH c AS (SELECT Ai_Query('small-model', txt) a FROM dbo.notes) SELECT * FROM c",
              "SELECT * FROM (SELECT ai_query(txt, 'x') AS z FROM dbo.notes)"):
        r = sql(ALICE, q)
        check(f"plain user refused, also for: {q[:45]}", not r.get("success") and len(fake.posts()) == n, r)

    tags.create_definition("aiq")
    tags.set_tag(catalog="warehouse", schema_name="dbo", table_name="notes", column_name="secret", tag_key="aiq", tag_value="s")
    policies.create_policy({"name": "aiq mask", "tag_key": "aiq", "tag_value": "s", "mask_type": "redact"})
    n = len(fake.posts())
    r = sql(PAULA, "SELECT ai_query('small-model', secret) AS v FROM dbo.notes LIMIT 1")
    sent = [b["messages"][0]["content"] for m, p, h, b in fake.posts()[n:]]
    check("masked_value_sent_masked: the server got the mask", r.get("success") and sent and all("TOPSECRET" not in x for x in sent), (r, sent))
    for pol in policies.list_policies(): policies.delete_policy(pol["id"])

    for q, want in (("SELECT AI_QUERY('m', x) FROM t", True), ('SELECT "ai_query"(\'m\', x) FROM t', True),
                    ("WITH c AS (SELECT ai_query('m', 'x') a) SELECT * FROM c", True), ("SELECT * FROM (SELECT ai_query(col, 'x') FROM t)", True),
                    ("SELECT ai_query('m', 'x' FROM", True), ("SELECT 'ai_query' AS s", False), ("SELECT 1", False),
                    ("SELECT ai_query('employee_turnover_predictor', 'x')", False)):
        check(f"detect_variants: {q[:50]!r} -> {want}", ai_sql.detect_llm_use(q) is want, ai_sql.detect_llm_use(q))

    n = len(fake.posts())
    for q in ("SELECT ai_query_llm('x', 'small-model', 't')", 'SELECT "AI_QUERY_LLM"(\'x\', \'small-model\', \'t\')'):
        r = sql(ADMIN, q)
        check(f"reserved_name: refused for admin too ({q[:30]})", not r.get("success") and "reserved" in (r.get("error") or ""), r)
    check("reserved_name: nothing reached the server", len(fake.posts()) == n)
    r = sql(ADMIN, "CREATE VIEW llmview AS SELECT ai_query('small-model', txt) AS a FROM dbo.notes")
    check("an LLM call is not stored in a view", not r.get("success") and "view" in (r.get("error") or "").lower(), r)
    r = sql(ADMIN, "SELECT ai_query('big-model', txt) FROM dbo.notes")
    check("a model that is not allowed fails the query", not r.get("success") and "not allowed" in (r.get("error") or ""), r)

    serving.create_model_version("small-model", stage="Production")          # a registered model with an allowed LLM's name
    r = sql(ADMIN, "SELECT ai_query('small-model', txt) AS ans FROM dbo.notes ORDER BY txt")
    check("an allowed LLM name stays the LLM, even when a model of that name is registered",
          r.get("success") and [row["ans"] for row in r["rows"]] == ["ECHO:a", "ECHO:b", "ECHO:c"], r)

    os.environ["AI_QUERY_MAX_CALLS"] = "2"
    r = sql(ADMIN, "SELECT ai_query('small-model', txt || 'L') AS v FROM dbo.notes")
    check("limit_fails_query: an error, no partial rows", not r.get("success") and "limited to 2" in (r.get("error") or "") and not r.get("rows"), r)
    os.environ.pop("AI_QUERY_MAX_CALLS")

    fake.mode = "sleep:30"
    os.environ["AI_QUERY_TIMEOUT"] = "3"
    t = time.time(); r = sql(ADMIN, "SELECT ai_query('small-model', txt || 'T') AS v FROM dbo.notes")
    check("timeout_interrupts: an error within 10 s", not r.get("success") and "took longer than 3 s" in (r.get("error") or "") and time.time() - t < 10,
          (r, time.time() - t))
    os.environ.pop("AI_QUERY_TIMEOUT")

    box = {}
    th = threading.Thread(target=lambda: box.setdefault("r", sql(ADMIN, "SELECT ai_query('small-model', txt || 'C') AS v FROM dbo.notes", execution_id="exec_llm_cancel")))
    t = time.time(); th.start(); time.sleep(2)
    cr = ADMIN.post("/api/sql/cancel/exec_llm_cancel").json()
    th.join(15)
    r = box.get("r") or {}
    check("cancel: the query stops", cr.get("success") and r.get("cancelled") is True and time.time() - t < 10, (cr, r, time.time() - t))
    fake.mode = "echo"
    check("the budgets are released", ai_sql._BUDGETS == {}, ai_sql._BUDGETS)
    fake.server.shutdown()


SECTIONS = {"settings": section_settings, "call": section_call, "sql": section_sql}
for name, fn in SECTIONS.items():
    if len(sys.argv) > 1 and name not in sys.argv[1:]: continue
    fn()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)          # Ray (started by the studio for its warehouse) would otherwise decide the exit code
