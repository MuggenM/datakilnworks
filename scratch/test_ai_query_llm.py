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


SECTIONS = {"settings": section_settings}
for name, fn in SECTIONS.items():
    if len(sys.argv) > 1 and name not in sys.argv[1:]: continue
    fn()
print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
sys.exit(1 if FAIL else 0)
