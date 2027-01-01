#!/usr/bin/env python3
"""One gateway for all LLM use (docs/superpowers/specs/2027-01-01-llm-gateway-design.md): every LLM call, on the checked route
(web/ai_llm.py), the direct route (web/genie.py call_*) and for embeddings, passes web/llm_gateway.guard, which checks the role's limits
(providers, feature models, calls per minute for interactive features, tokens per day) and records one row in .metadata/llm_usage.db
without any prompt, answer, address or error text. Throwaway warehouse, in-process fake LLM servers.
    python scratch/test_llm_gateway.py"""
import datetime, json, os, sqlite3, sys, tempfile, threading, time
TMP = tempfile.mkdtemp(prefix="llmgw_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9", RESULT_CACHE="off",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "LLM_USAGE_DAYS", "OPENAI_API_KEY", "GEMINI_API_KEY",
          "ANTHROPIC_API_KEY", "OLLAMA_HOST", "LMSTUDIO_HOST", "LM_STUDIO_HOST"):
    os.environ.pop(v, None)
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)


def rows():
    c = sqlite3.connect(os.path.join(WH, ".metadata", "llm_usage.db"))
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute("SELECT * FROM llm_calls ORDER BY rowid")]
    finally:
        c.close()


def clear():
    c = sqlite3.connect(os.path.join(WH, ".metadata", "llm_usage.db"))
    c.execute("DELETE FROM llm_calls"); c.commit(); c.close()


U = {"username": "ursula", "role": "user"}
P = {"username": "pete", "role": "power_user"}
A = {"username": "admin", "role": "admin"}

print("1. the gateway: limits and the record", flush=True)
from web import llm_gateway as gw, llm_settings
gw.init_llm_usage_db()
check("fresh limits are the defaults", gw.limits() == gw.DEFAULT_LIMITS, gw.limits())
check("defaults: user without the cloud providers (local kept for embeddings)", gw.DEFAULT_LIMITS["roles"]["user"] ==
      {"calls_per_minute": 20, "tokens_per_day": 200000, "providers": ["local", "ollama", "lmstudio"]})
check("defaults: power user 60 / 2,000,000 / all", gw.DEFAULT_LIMITS["roles"]["power_user"]["calls_per_minute"] == 60
      and gw.DEFAULT_LIMITS["roles"]["power_user"]["tokens_per_day"] == 2000000
      and set(gw.DEFAULT_LIMITS["roles"]["power_user"]["providers"]) == set(gw.PROVIDERS))
for bad, why in (({"roles": {"user": {"calls_per_minute": -1}}}, "negative"), ({"roles": {"boss": {}}}, "unknown role"),
                 ({"roles": {"user": {"providers": ["skynet"]}}}, "unknown provider"), ({"feature_models": {"chess": ["a"]}}, "unknown feature")):
    try:
        gw.clean_limits(bad); check(f"clean_limits refuses {why}", False)
    except ValueError:
        check(f"clean_limits refuses {why}", True)


def set_limits(**roles_over):
    lim = json.loads(json.dumps(gw.DEFAULT_LIMITS))
    fm = roles_over.pop("feature_models", None)
    for role, over in roles_over.items():
        lim["roles"][role].update(over)
    if fm is not None:
        lim["feature_models"].update(fm)
    llm_settings.save_llm_config({"llm_limits": lim}, updated_by="test")


def refused(user, feature, provider, model):
    try:
        with gw.guard(user, feature, provider, model) as t:
            t.usage(1, 1, 0, 0)
        return None
    except gw.LlmLimitError as e:
        return e


e = refused(U, "copilot", "openai", "m")
check("a plain user may not use a cloud provider, with the exact message", e is not None and e.reason == "provider"
      and str(e) == "Your role may not use openai; an administrator can allow it in Platform Settings > AI.", e)
check("...and the refusal is recorded", rows()[-1]["outcome"] == "refused" and rows()[-1]["reason"] == "provider", rows()[-1:])
check("LlmLimitError is a RuntimeError (callers show str(e))", issubclass(gw.LlmLimitError, RuntimeError))
clear()
set_limits(feature_models={"copilot": ["good"]})
e = refused(U, "copilot", "ollama", "bad")
check("a model not on the feature's list is refused", e is not None and e.reason == "model" and str(e) == "The model bad is not allowed for copilot.", e)
check("...a listed one passes", refused(U, "copilot", "ollama", "good") is None)
clear()
set_limits(user={"calls_per_minute": 3})
got = [refused(U, "copilot", "ollama", "m") for _ in range(4)]
check("rate: 3 interactive calls pass, the 4th is refused", got[:3] == [None] * 3 and got[3] is not None and got[3].reason == "rate"
      and str(got[3]) == "You have reached 3 AI requests a minute; try again in a minute.", got)
check("...sql calls are not counted per minute", all(refused(U, "sql", "ollama", "m") is None for _ in range(10)))
clear()
set_limits(user={"tokens_per_day": 100})
with gw.guard(U, "sql", "ollama", "m") as t:
    t.usage(60, 50, 0, 0)
e = refused(U, "sql", "ollama", "m")
check("tokens: 110 used of 100, the next call is refused with the exact message", e is not None and e.reason == "tokens"
      and str(e) == "You have used your 100 tokens for today; this resets at midnight (server time).", e)
check("tokens_today counts them", gw.tokens_today("ursula") >= 110, gw.tokens_today("ursula"))
clear()
with gw.guard(U, "sql", "ollama", "m") as t:
    t.usage(None, None, 400, 0)
check("unreported tokens are estimated as characters / 4 and marked", rows()[-1]["tokens_in"] == 100 and rows()[-1]["estimated"] == 1, rows()[-1:])
check("...and count toward the day", refused(U, "sql", "ollama", "m") is not None)
clear()
set_limits()
check("0 = no limit: an admin's 300 interactive calls pass", all(refused(A, "copilot", "openai", "m") is None for _ in range(300)))
clear()
try:
    with gw.guard(P, "copilot", "ollama", "m"):
        raise RuntimeError("secret text 123 from http://10.9.8.7:1234")
except RuntimeError:
    pass
r = rows()[-1]
check("an error inside the guard is recorded with its class only", r["outcome"] == "error" and r["reason"] == "RuntimeError", r)
check("...no row holds any text of it", not any("secret" in json.dumps(x) or "10.9.8.7" in json.dumps(x) for x in rows()))
check("a row has user, role, feature, provider, model, seconds", r["user"] == "pete" and r["role"] == "power_user" and r["feature"] == "copilot"
      and r["provider"] == "ollama" and r["model"] == "m" and r["seconds"] is not None, r)
clear()
set_limits()


def worker():
    for _ in range(10):
        with gw.guard(P, "sql", "local", "m") as t:
            t.usage(1, 1, 0, 0)
threads = [threading.Thread(target=worker) for _ in range(20)]
[t.start() for t in threads]; [t.join() for t in threads]
check("20 threads x 10 calls: 200 rows, none lost", len(rows()) == 200, len(rows()))
clear()
with gw.guard(U, "copilot", "ollama", "m") as t: t.usage(5, 5, 0, 0)
with gw.guard(P, "copilot", "ollama", "m") as t: t.usage(7, 7, 0, 0)
mine = gw.usage("ursula", 7)
check("usage(user) holds only that user's rows", {x["user"] for x in mine["rows"]} == {"ursula"} and mine["totals"]["calls"] == 1, mine)
check("usage(None) holds everyone", {x["user"] for x in gw.usage(None, 7)["rows"]} == {"ursula", "pete"})
c = sqlite3.connect(os.path.join(WH, ".metadata", "llm_usage.db"))
old = (datetime.datetime.now() - datetime.timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S")
c.execute("INSERT INTO llm_calls (at, user, role, feature, provider, model, tokens_in, tokens_out, estimated, seconds, outcome, reason) "
          "VALUES (?, 'old', 'user', 'sql', 'local', 'm', 1, 1, 0, 0.1, 'ok', '')", (old,)); c.commit(); c.close()
gone = gw.prune()
check("prune removes rows older than 90 days, keeps today's", gone == 1 and len(rows()) == 2, (gone, len(rows())))
real = gw._db_path
gw._db_path = lambda: TMP            # a directory: the store cannot be opened
e = refused(U, "copilot", "ollama", "m")
gw._db_path = real
check("a store that cannot be opened refuses (fail closed)", e is not None and e.reason == "store", e)

print("2. the local server route (ai_llm)", flush=True)
import http.server, socketserver
SEEN = {"n": 0}
class Fake(http.server.BaseHTTPRequestHandler):
    usage = True
    status = 200
    def log_message(self, *a): pass
    def do_POST(self):
        SEEN["n"] += 1
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.status != 200:
            self.send_response(self.status); self.end_headers(); return
        if self.path.endswith("/embeddings"):
            out = {"data": [{"index": i, "embedding": [0.1, 0.2, 0.3]} for i, _ in enumerate(body.get("input") or [])]}
            if self.usage: out["usage"] = {"prompt_tokens": 9, "total_tokens": 9}
        else:
            out = {"choices": [{"message": {"content": "hello from the model"}}]}
            if self.usage: out["usage"] = {"prompt_tokens": 11, "completion_tokens": 4}
        data = json.dumps(out).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)
class TS(socketserver.ThreadingTCPServer):
    daemon_threads = True; allow_reuse_address = True
srv = TS(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
llm_settings.save_llm_config({"local_openai_base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1",
                              "ai_query_models": ["qwen"], "embedding_models": ["embed"]}, updated_by="test")
from web import ai_llm
clear()
set_limits()
ans = ai_llm.chat("qwen", "hi", ai_llm.new_budget(), user=P, feature="copilot")
r = rows()[-1] if rows() else {}
check("chat answers and records one ok row, provider local, feature copilot", ans == "hello from the model" and r.get("outcome") == "ok"
      and r.get("provider") == "local" and r.get("feature") == "copilot" and r.get("user") == "pete", r)
check("...with the reported tokens, not estimated", r.get("tokens_in") == 11 and r.get("tokens_out") == 4 and r.get("estimated") == 0, r)
Fake.usage = False
ai_llm.chat("qwen", "x" * 400, ai_llm.new_budget(), user=P, feature="copilot")
r = rows()[-1]
check("a server without usage: tokens estimated from characters and marked", r["estimated"] == 1 and r["tokens_in"] >= 100
      and r["tokens_out"] == len("hello from the model") // 4, r)
Fake.usage = True
ai_llm.embed("embed", ["a", "b"], user=P)
r = rows()[-1]
check("embed records feature vector_search with usage.prompt_tokens", r["feature"] == "vector_search" and r["tokens_in"] == 9 and r["provider"] == "local", r)
clear()
set_limits(power_user={"tokens_per_day": 20})
b = ai_llm.new_budget(10)
b.user, b.feature = P, "sql"
got = []
for i in range(3):
    try:
        got.append(ai_llm.chat("qwen", f"row {i}", b))
    except ai_llm.AiQueryError as e:
        got.append(e)
check("an ai_query budget: the 3rd call stops with the tokens message once the day is used up",
      got[:2] == ["hello from the model"] * 2 and isinstance(got[2], ai_llm.AiQueryError)
      and "You have used your 20 tokens for today" in str(got[2]), got)
check("...the two answered calls stay recorded, feature sql", [x["outcome"] for x in rows()] == ["ok", "ok", "refused"]
      and all(x["feature"] == "sql" for x in rows()), rows())
clear()
set_limits()
Fake.status = 500
try:
    ai_llm.chat("qwen", "hi", ai_llm.new_budget(), user=P, feature="copilot")
except ai_llm.AiQueryError:
    pass
Fake.status = 200
r = rows()[-1]
check("an HTTP 500 is recorded as an error by class", r["outcome"] == "error" and r["reason"] == "AiQueryError", r)
clear()

print("3. the direct route (Ollama, LM Studio, OpenAI, Gemini, Anthropic)", flush=True)
import re, types
from web import genie
POSTS = []
class Resp:
    def __init__(self, data): self.status_code, self._d, self.text = 200, data, json.dumps(data)
    def json(self): return self._d
ANSWERS = {
    "ollama": {"message": {"content": '{"sql": "SELECT 1"}'}, "done_reason": "stop", "prompt_eval_count": 21, "eval_count": 8},
    "lmstudio": {"choices": [{"message": {"content": '{"sql": "SELECT 1"}'}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 13, "completion_tokens": 5}},
    "openai": {"choices": [{"message": {"content": '{"sql": "SELECT 1"}'}}], "usage": {"prompt_tokens": 30, "completion_tokens": 6}},
    "gemini": {"candidates": [{"content": {"parts": [{"text": '{"sql": "SELECT 1"}'}]}}], "usageMetadata": {"promptTokenCount": 17, "candidatesTokenCount": 3}},
    "anthropic": {"content": [{"type": "text", "text": '{"sql": "SELECT 1"}'}], "usage": {"input_tokens": 19, "output_tokens": 7}},
}
def fake_post(url, **kw):
    POSTS.append(url)
    kind = ("ollama" if "/api/chat" in url else "lmstudio" if ":1234" in url else "openai" if "openai.com" in url
            else "gemini" if "googleapis" in url else "anthropic")
    return Resp(ANSWERS[kind])
real_requests = genie.requests
genie.requests = types.SimpleNamespace(post=fake_post, exceptions=real_requests.exceptions, get=real_requests.get)
llm_settings.save_llm_config({"openai_api_key": "k1-test", "gemini_api_key": "k2-test", "anthropic_api_key": "k3-test"}, updated_by="test")   # synced into the environment
MSG = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
clear(); set_limits()
genie.call_ollama("http://127.0.0.1:11434", "llama", MSG, user=U, feature="copilot")
r = rows()[-1]
check("call_ollama: one ok row, provider ollama, prompt_eval_count / eval_count", r["provider"] == "ollama" and r["outcome"] == "ok"
      and r["tokens_in"] == 21 and r["tokens_out"] == 8 and r["estimated"] == 0 and r["user"] == "ursula", r)
genie.call_lmstudio("http://127.0.0.1:1234", "m", MSG, user=U, feature="ask_data")
check("call_lmstudio: usage tokens", rows()[-1]["tokens_in"] == 13 and rows()[-1]["provider"] == "lmstudio" and rows()[-1]["feature"] == "ask_data", rows()[-1])
for fn, prov, tin, tout in ((genie.call_openai, "openai", 30, 6), (genie.call_gemini, "gemini", 17, 3), (genie.call_anthropic, "anthropic", 19, 7)):
    fn("m", MSG, user=P, feature="copilot")
    r = rows()[-1]
    check(f"{prov}: the provider's token fields are read", r["provider"] == prov and r["tokens_in"] == tin and r["tokens_out"] == tout, r)
POSTS.clear()
for fn, prov in ((genie.call_openai, "openai"), (genie.call_gemini, "gemini"), (genie.call_anthropic, "anthropic")):
    try:
        fn("m", MSG, user=U, feature="copilot"); got = None
    except gw.LlmLimitError as e:
        got = e
    check(f"a plain user is refused {prov} with the provider message", got is not None and got.reason == "provider", got)
check("...and nothing was sent to any cloud service", POSTS == [], POSTS)
from web import copilot
POSTS.clear()
res = copilot.generate_copilot_sql("count the rows", model="OAI_gpt-4o-mini", user=U)
check("the copilot as a plain user with an OpenAI model: no SQL, not offered to the role (the catalogue applies the gateway's providers), nothing sent",
      not res.get("success") and "'OAI_gpt-4o-mini' is not available" in str(res.get("error")) and POSTS == [], (res, POSTS))
genie.requests = real_requests

# the scan: every LLM call in web/ names its feature, and no LLM request bypasses ai_llm / genie
FN = re.compile(r"\b(call_ollama|call_lmstudio|call_openai|call_gemini|call_anthropic|call_local|ai_llm\.chat|ai_llm\.embed)\(")
bad = []
for name in sorted(os.listdir(os.path.join(ROOT, "web"))):
    if not name.endswith(".py"): continue
    text = open(os.path.join(ROOT, "web", name), encoding="utf-8").read()
    for m in FN.finditer(text):
        line = text[:m.start()].count("\n") + 1
        start = text.rfind("\n", 0, m.start()) + 1
        if text[start:m.start()].lstrip().startswith("def "): continue
        depth, i = 0, m.end() - 1          # the call's argument text up to its closing parenthesis
        while i < len(text):
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            if depth == 0: break
            i += 1
        args = text[m.end():i]
        ok = "feature=" in args or (m.group(1) == "ai_llm.chat" and name == "ai_sql.py")   # ai_query / text functions: the statement's budget carries both
        if not ok: bad.append(f"{name}:{line} {m.group(1)}")
    for m in re.finditer(r"requests\.post\(|session\.post\(", text):
        if name in ("ai_llm.py", "genie.py"): continue
        line_text = text[text.rfind("\n", 0, m.start()) + 1: text.find("\n", m.end())]
        if re.search(r"chat/completions|/api/chat|/v1/messages|generateContent|/embeddings", line_text):
            bad.append(f"{name}: an LLM request outside ai_llm / genie: {line_text.strip()[:80]}")
check("scan: every LLM call in web/ passes feature= (or runs on an ai_query budget)", not bad, bad)

print("4. routes", flush=True)
from fastapi.testclient import TestClient
from web import auth
import web.app as app_module
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
for name, role in (("ursula", "user"), ("pete", "power_user")):
    auth.create_user(name, name + "pass12345", name, role=role)
with auth.get_db_connection() as c: c.execute("UPDATE users SET must_change_password = 0")
def client(name):
    c = TestClient(app_module.app)
    c.cookies.set(auth.COOKIE_NAME, auth.create_access_token(auth.get_user_by_username(name)))
    return c
clear(); set_limits()
with gw.guard(auth.get_user_by_username("ursula"), "copilot", "ollama", "m") as t: t.usage(5, 5, 0, 0)
with gw.guard(auth.get_user_by_username("pete"), "copilot", "ollama", "m") as t: t.usage(7, 7, 0, 0)
cu, cp, ca = client("ursula"), client("pete"), client("admin")
r = cu.get("/api/llm/usage?days=7")
check("a plain user's usage holds only their own rows", r.status_code == 200 and {x["user"] for x in r.json()["rows"]} == {"ursula"}, r.text[:300])
check("...with today's tokens and their daily limit", r.json().get("today", {}).get("tokens") == 10 and r.json()["today"].get("limit") == 200000, r.json().get("today"))
check("all=1 as a plain user is 403", cu.get("/api/llm/usage?days=7&all=1").status_code == 403)
r = ca.get("/api/llm/usage?days=30&all=1")
check("all=1 as admin has both users", r.status_code == 200 and {x["user"] for x in r.json()["rows"]} == {"ursula", "pete"}, r.text[:300])
check("days must be 1, 7 or 30", cu.get("/api/llm/usage?days=2").status_code in (400, 422))
check("limits: GET as a power user is 403", cp.get("/api/llm/limits").status_code == 403)
r = ca.get("/api/llm/limits")
check("limits: GET as admin has the limits, features and providers", r.status_code == 200 and r.json()["limits"]["roles"]["user"]["calls_per_minute"] == 20
      and "copilot" in r.json()["features"] and "openai" in r.json()["providers"], r.text[:300])
new = r.json()["limits"]; new["roles"]["user"]["calls_per_minute"] = 7
check("limits: PUT as a power user is 403", cp.put("/api/llm/limits", json=new).status_code == 403)
bad = json.loads(json.dumps(new)); bad["roles"]["user"]["tokens_per_day"] = -5
r = ca.put("/api/llm/limits", json=bad)
check("limits: a negative value is 400 with the reason", r.status_code == 400 and "tokens_per_day" in r.text, r.text[:200])
r = ca.put("/api/llm/limits", json=new)
check("limits: PUT as admin saves", r.status_code == 200 and ca.get("/api/llm/limits").json()["limits"]["roles"]["user"]["calls_per_minute"] == 7, r.text[:200])
from web.governance import store as gstore
check("...audited LLM_LIMITS_SAVE", any(x.get("action") == "LLM_LIMITS_SAVE" for x in gstore.list_audit(action="LLM_LIMITS_SAVE")))
check("the settings answer never carries the limits' key names as secrets (llm config masked view unchanged)",
      "llm_limits" not in json.dumps(llm_settings.get_masked_llm_config()))
check("usage needs a session", TestClient(app_module.app).get("/api/llm/usage?days=1").status_code == 401)

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
