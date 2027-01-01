#!/usr/bin/env python3
"""The model catalogue (docs/superpowers/specs/2027-01-01-model-catalogue-design.md): LLM servers with the models an administrator
ticked, aliases <PREFIX>_<model id>, one name resolves to one server, roles, the upgrade from the old single local server, the
adapters per server type, loading on demand with the busy warning, and every feature calling a model by its alias.
Throwaway warehouse, fake LLM servers in this process (scratch/_fake_llm_servers.py).
    python scratch/test_llm_catalogue.py"""
import json, os, sys, tempfile
TMP = tempfile.mkdtemp(prefix="llmcat_")
WH = os.path.join(TMP, "warehouse")
for d in ("dbo", ".metadata"): os.makedirs(os.path.join(WH, d))
os.environ.update(WAREHOUSE_DIR=WH, INIT_ADMIN_USERNAME="admin", LOGIN_THROTTLE="off", CONTROLLER_URL="http://127.0.0.1:9", RESULT_CACHE="off",
                  WH_STARTER_ENDPOINT="http://127.0.0.1:9", WH_ANALYTICS_PRO_ENDPOINT="http://127.0.0.1:9", WH_ETL_BATCH_ENDPOINT="http://127.0.0.1:9",
                  INIT_ADMIN_PASSWORD_HASH="pbkdf2_sha256$100000$d08ef6c2826b1edc9dc90b321eea092d$e5fe10db63818165f3fef39c3d8bfb37a2ad54a29c96b4de42ca5605f964d73d")
for v in ("GOVERNANCE_REQUIRE_AUTH", "JWT_SECRET_KEY", "DKW_SECRETS_DIR", "OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY",
          "OLLAMA_HOST", "LMSTUDIO_HOST", "LM_STUDIO_HOST", "LLM_LOAD_TIMEOUT"):
    os.environ.pop(v, None)
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FAIL = []
def check(n, c, d=""):
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f" -> {str(d)[:400]}" if d != "" and not c else ""), flush=True)
    if not c: FAIL.append(n)
def raises(fn, exc=Exception):
    try:
        fn()
    except exc as e:
        return str(e) or e.__class__.__name__
    return None

from web import llm_settings
ADMIN = {"username": "admin", "role": "admin"}
POWER = {"username": "pete", "role": "power_user"}
PLAIN = {"username": "ursula", "role": "user"}

print("1. catalogue: servers, ticks, aliases, resolution, roles, upgrade")
from web import llm_catalogue as cat
check("an alias is prefix + _ + model id", cat.alias_of({"prefix": "LM"}, "google/gemma-4-12b") == "LM_google/gemma-4-12b")
check("the default prefixes", cat.DEFAULT_PREFIX["lmstudio"] == "LM" and cat.DEFAULT_PREFIX["lemonade"] == "LEM" and cat.DEFAULT_PREFIX["unsloth"] == "UNS"
      and cat.DEFAULT_PREFIX["ollama"] == "OLL" and cat.DEFAULT_PREFIX["openai"] == "OAI")

def srv(name, typ, address, models, prefix=None, machine="", key=None):
    s = {"name": name, "type": typ, "address": address, "machine": machine, "models": models}
    if prefix is not None: s["prefix"] = prefix
    if key is not None: s["api_key"] = key
    return s
M = lambda i, kind="chat", ticked=True: {"id": i, "kind": kind, "ticked": ticked}

err = raises(lambda: llm_settings.save_llm_config({"llm_servers": [
    srv("Lemonade", "lemonade", "http://127.0.0.1:8893/api/v1", [M("Qwen")], prefix="X"),
    srv("Unsloth", "unsloth", "http://127.0.0.1:8895/v1", [M("Qwen")], prefix="X")]}), ValueError)
check("two ticked models with the same alias are refused, naming both servers", err and "Lemonade" in err and "Unsloth" in err and "X_Qwen" in err, err)
err = raises(lambda: llm_settings.save_llm_config({"llm_servers": [srv("L", "lemonade", "http://127.0.0.1:8893/api/v1", [M("Qwen")], prefix="lm")]}), ValueError)
check("a prefix that is not A-Z (1-8) is refused", err and "prefix" in err, err)
err = raises(lambda: llm_settings.save_llm_config({"llm_servers": [srv("L", "lemonade", "http://example.com/v1", [M("Qwen")])]}), ValueError)
check("an address by name is refused with the address rule's reason", err and "IP address" in err, err)
err = raises(lambda: llm_settings.save_llm_config({"llm_servers": [srv("L", "nonsense", "http://127.0.0.1:1/v1", [])]}), ValueError)
check("an unknown type is refused", err and "type" in err, err)

llm_settings.save_llm_config({"llm_servers": [
    srv("Lemonade", "lemonade", "http://127.0.0.1:8893/api/v1", [M("Qwen"), M("Nemo", ticked=False), M("nomic", "embedding")], machine="ai", key="lemkey"),
    srv("LM Studio", "lmstudio", "http://127.0.0.1:8894/v1", [M("google/gemma-4-12b"), M("deepseek", ticked=False)], machine="ws")]})
e = cat.resolve("LEM_Qwen")
check("an alias resolves to its server and model id", e.server["type"] == "lemonade" and e.model_id == "Qwen" and e.alias == "LEM_Qwen" and e.kind == "chat", e)
check("an alias with a slash resolves (Review Focus 4)", cat.resolve("LM_google/gemma-4-12b").model_id == "google/gemma-4-12b")
check("an unticked model does not resolve", raises(lambda: cat.resolve("LEM_Nemo"), cat.UnknownModel) == "model 'LEM_Nemo' is not offered")
check("an unknown name does not resolve", raises(lambda: cat.resolve("nope"), cat.UnknownModel) == "model 'nope' is not offered")
check("an embedding model resolves only as an embedding", cat.resolve("LEM_nomic", "embedding").model_id == "nomic"
      and raises(lambda: cat.resolve("LEM_nomic"), cat.UnknownModel) is not None)
ids = lambda u, k="chat": sorted(x.alias for x in cat.offered(u, k))
check("a plain user is offered the LM Studio model, not Lemonade's", ids(PLAIN) == ["LM_google/gemma-4-12b"], ids(PLAIN))
check("a power user is offered both", ids(POWER) == ["LEM_Qwen", "LM_google/gemma-4-12b"], ids(POWER))
check("embedding models are offered separately", ids(POWER, "embedding") == ["LEM_nomic"], ids(POWER, "embedding"))
from web import llm_gateway
lim = llm_gateway.limits(); lim["roles"]["user"]["providers"] = ["local", "ollama"]
llm_settings.save_llm_config({"llm_limits": lim})
check("with the gateway's user providers without lmstudio, a plain user is offered nothing", ids(PLAIN) == [], ids(PLAIN))
llm_settings.save_llm_config({"llm_limits": llm_gateway.DEFAULT_LIMITS})
check("provider kinds for the gateway", cat.provider_kind({"type": "lemonade"}) == "local" and cat.provider_kind({"type": "unsloth"}) == "local"
      and cat.provider_kind({"type": "openai"}) == "local" and cat.provider_kind({"type": "lmstudio"}) == "lmstudio"
      and cat.provider_kind({"type": "ollama"}) == "ollama" and cat.provider_kind({"type": "cloud_gemini"}) == "gemini")

masked = json.dumps(llm_settings.get_masked_llm_config()); pub = json.dumps(cat.public_servers(llm_settings.load_llm_config()))
check("neither the masked config nor the public servers carry an address or a key",
      "127.0.0.1:8893" not in masked and "lemkey" not in masked and "127.0.0.1:8893" not in pub and "lemkey" not in pub, (masked[:200], pub[:300]))
check("...the public servers say a key is set", json.loads(pub)[0].get("has_key") is True, pub[:300])
cur = [dict(s) for s in llm_settings.load_llm_config()["llm_servers"]]
for s in cur: s.pop("api_key", None)
llm_settings.save_llm_config({"llm_servers": cur})
check("a save that omits the key keeps it", llm_settings.load_llm_config()["llm_servers"][0].get("api_key") == "lemkey")
cur[0]["api_key"] = ""; llm_settings.save_llm_config({"llm_servers": cur})
check("an empty key clears it", not llm_settings.load_llm_config()["llm_servers"][0].get("api_key"))
check("a server gets an id from its name", [s["id"] for s in llm_settings.load_llm_config()["llm_servers"]] == ["lemonade", "lm_studio"])

print("   upgrade from the old single local server (Review Focus 5)")
with open(llm_settings.LLM_CONFIG_FILE, "w") as f:
    json.dump({"local_openai_base_url": "http://127.0.0.1:8893/api/v1", "local_openai_api_key": "oldkey",
               "ai_query_models": ["Qwen"], "embedding_models": ["nomic"]}, f)
old = cat.servers()
local = [s for s in old if s["name"] == "Local server"]
check("the old server becomes 'Local server', type openai, its models ticked", len(local) == 1 and local[0]["type"] == "openai"
      and {(m["id"], m["kind"], m["ticked"]) for m in local[0]["models"]} == {("Qwen", "chat", True), ("nomic", "embedding", True)}, old)
check("...its alias is OAI_Qwen, and the bare id still resolves", cat.resolve("Qwen").alias == "OAI_Qwen" and cat.resolve("OAI_Qwen").model_id == "Qwen")
check("...the bare embedding id resolves too", cat.resolve("nomic", "embedding").model_id == "nomic")
check("Ollama and LM Studio come from their hosts with nothing ticked",
      all(not any(m["ticked"] for m in s["models"]) for s in old if s["type"] in ("ollama", "lmstudio")) and {"ollama", "lmstudio"} <= {s["type"] for s in old}, old)
new = [dict(s) for s in old]
new.append(srv("Unsloth", "unsloth", "http://127.0.0.1:8895/v1", [M("Qwen")]))
llm_settings.save_llm_config({"llm_servers": new})
check("after saving once, the old key is kept", [s for s in llm_settings.load_llm_config()["llm_servers"] if s["name"] == "Local server"][0].get("api_key") == "oldkey")
check("a bare id ticked on two servers no longer resolves", raises(lambda: cat.resolve("Qwen"), cat.UnknownModel) is not None)
check("...but each alias still does", cat.resolve("OAI_Qwen").server["name"] == "Local server" and cat.resolve("UNS_Qwen").server["name"] == "Unsloth")
check("a bare id that was never on the old lists does not resolve", raises(lambda: cat.resolve("google/gemma-4-12b"), cat.UnknownModel) is not None)

print("2. adapters per server type")
from _fake_llm_servers import FakeServer
from web import llm_adapters as ad
F = {
    "lemonade": FakeServer("lemonade", 18893, models=[("Qwen", "chat"), ("Nemo", "chat"), ("nomic", "embedding")], loaded={"Qwen", "nomic"}, pinned={"nomic"}).start(),
    "unsloth": FakeServer("unsloth", 18895, models=[("UQ", "chat"), ("UR", "chat")], loaded={"UQ"}, key="k").start(),
    "lmstudio": FakeServer("lmstudio", 18894, models=[("google/gemma-4-12b", "chat"), ("emb", "embedding")], loaded={"google/gemma-4-12b"}).start(),
    "ollama": FakeServer("ollama", 18896, models=[("qwen2.5-coder:latest", "chat"), ("llama3.2:3b", "chat")], loaded={"llama3.2:3b"}).start(),
    "openai": FakeServer("openai", 18897, models=[("plain-model", "chat")]).start(),
}
ADDR = {"lemonade": "http://127.0.0.1:18893/api/v1", "unsloth": "http://127.0.0.1:18895/v1", "lmstudio": "http://127.0.0.1:18894/v1",
        "ollama": "http://127.0.0.1:18896/v1", "openai": "http://127.0.0.1:18897/v1"}
def S(t, key="", machine=""):
    return {"id": t, "name": {"lemonade": "Lemonade", "unsloth": "Unsloth", "lmstudio": "LM Studio", "ollama": "Ollama", "openai": "Plain"}[t],
            "type": t, "address": ADDR[t], "api_key": key, "machine": machine, "prefix": cat.DEFAULT_PREFIX[t], "models": []}
got = ad.adapter(S("lemonade")).models()
check("Lemonade lists its models with kinds and loaded / pinned state",
      {(m["id"], m["kind"], m["loaded"], m["pinned"]) for m in got} == {("Qwen", "chat", True, False), ("Nemo", "chat", False, False), ("nomic", "embedding", True, True)}, got)
check("...and what is loaded", {(m["id"], m["kind"], m["pinned"]) for m in ad.adapter(S("lemonade")).loaded()} == {("Qwen", "chat", False), ("nomic", "embedding", True)})
a = ad.adapter(S("lemonade")); F["lemonade"].clear(); a.unload("Qwen"); a.load("Nemo", 10)
check("Lemonade unload then load send exactly those requests", F["lemonade"].paths("POST") == [("POST", "/api/v1/unload", {"model_name": "Qwen"}), ("POST", "/api/v1/load", {"model_name": "Nemo"})], F["lemonade"].paths())
check("...and can unload", a.can_unload is True)
u = ad.adapter(S("unsloth", key="k"))
check("Unsloth lists its models with the key", [m["id"] for m in u.models()] == ["UQ", "UR"] and [m["id"] for m in u.loaded()] == ["UQ"])
F["unsloth"].clear(); u.unload("UQ"); u.load("UR", 10)
check("Unsloth unload / load: model_path, require_idle, Bearer key",
      [(m, p, b) for m, p, b, _ in F["unsloth"].requests if m == "POST"] == [("POST", "/api/inference/unload", {"model_path": "UQ"}), ("POST", "/api/inference/load", {"model_path": "UR", "require_idle": True})]
      and all(h == "Bearer k" for _, _, _, h in F["unsloth"].requests), F["unsloth"].requests)
err = raises(lambda: ad.adapter(S("unsloth", key="wrong")).models(), ad.AdapterError)
check("a refused key: 'Unsloth: the server refused the key'", err == "Unsloth: the server refused the key", err)
l = ad.adapter(S("lmstudio"))
check("LM Studio lists models and kinds, loaded state, cannot unload",
      {(m["id"], m["kind"], m["loaded"]) for m in l.models()} == {("google/gemma-4-12b", "chat", True), ("emb", "embedding", False)} and l.can_unload is False)
o = ad.adapter(S("ollama")); F["ollama"].clear(); o.unload("llama3.2:3b")
check("Ollama lists, tells what is loaded, unloads with keep_alive 0",
      [m["id"] for m in o.models()] == ["qwen2.5-coder:latest", "llama3.2:3b"] and [m["id"] for m in ad.adapter(S("ollama")).loaded()] == []
      and ("POST", "/api/generate", {"model": "llama3.2:3b", "keep_alive": 0}) in F["ollama"].paths("POST"), F["ollama"].paths())
check("...and loads on demand (load sends nothing)", (o.load("qwen2.5-coder:latest", 10) is None) and not [r for r in F["ollama"].paths("POST") if r[2].get("model") == "qwen2.5-coder:latest"])
p = ad.adapter(S("openai"))
check("a plain OpenAI-compatible server lists models, knows nothing loaded, cannot unload", [m["id"] for m in p.models()] == ["plain-model"] and p.loaded() == [] and p.can_unload is False)
cloud = ad.adapter({"id": "cloud_openai", "name": "OpenAI", "type": "cloud_openai", "address": "", "api_key": "", "machine": "", "prefix": "OAI", "models": []})
check("a cloud entry lists its fixed models", [m["id"] for m in cloud.models()] == cat.CLOUD_MODELS["cloud_openai"] and cloud.loaded() == [])
F["lemonade"].stop()
err = raises(lambda: ad.adapter(S("lemonade")).models(), ad.AdapterError)
check("a server that does not answer: 'Lemonade: not reachable' (Review Focus 1)", err == "Lemonade: not reachable", err)
err = raises(lambda: ad.adapter(S("lemonade")).load("Qwen", 2), ad.AdapterError)
check("...for a load too, and never with the address", err and "127.0.0.1" not in err, err)
F["lemonade"] = FakeServer("lemonade", 18893, models=[("Qwen", "chat"), ("Nemo", "chat"), ("nomic", "embedding")], loaded={"Qwen", "nomic"}, pinned={"nomic"}).start()

print("3. loading on demand, the busy warning")
import threading, time
for f in F.values(): f.stop()
LEM = FakeServer("lemonade", 18903, models=[("A", "chat"), ("B", "chat"), ("P", "chat"), ("nomic", "embedding")], loaded={"A", "nomic"}, pinned={"nomic"}).start()
UNS = FakeServer("unsloth", 18905, models=[("C", "chat")], loaded={"C"}).start()
LMS = FakeServer("lmstudio", 18904, models=[("x", "chat")]).start()
def setup(fallback="LM_x", lms_ticked=True):
    llm_settings.save_llm_config({"fallback_model": fallback, "llm_servers": [
        srv("Lemonade", "lemonade", "http://127.0.0.1:18903/api/v1", [M("A"), M("B"), M("P"), M("nomic", "embedding")], machine="ai"),
        srv("Unsloth", "unsloth", "http://127.0.0.1:18905/v1", [M("C")], machine="ai"),
        srv("LM Studio", "lmstudio", "http://127.0.0.1:18904/v1", [M("x", ticked=lms_ticked)], machine="ws")]})
setup()
for f in (LEM, UNS, LMS): f.clear()
with cat.using(cat.resolve("LEM_B"), POWER) as secs:
    pass
check("loading B unloads A on Lemonade and C on Unsloth (same machine), then loads B",
      LEM.paths("POST") == [("POST", "/api/v1/unload", {"model_name": "A"}), ("POST", "/api/v1/load", {"model_name": "B"})]
      and UNS.paths("POST") == [("POST", "/api/inference/unload", {"model_path": "C"})], (LEM.paths("POST"), UNS.paths("POST")))
check("...the pinned embedding model is never unloaded", "nomic" in LEM.loaded)
check("...and the seconds spent loading are given", isinstance(secs, float) and secs >= 0, secs)
for f in (LEM, UNS, LMS): f.clear()
with cat.using(cat.resolve("LEM_B"), POWER) as secs:
    pass
check("a model that is loaded: no load, no unload, no seconds", LEM.paths("POST") == [] and UNS.paths("POST") == [] and secs is None, (LEM.paths(), secs))

print("   two calls, two models, one machine (Review Focus 2)")
hold = threading.Event(); inside = threading.Event(); out = {}
def first():
    with cat.using(cat.resolve("LEM_B"), POWER):
        inside.set(); hold.wait(10)
t = threading.Thread(target=first); t.start(); inside.wait(10)
for f in (LEM, UNS): f.clear()
err = raises(lambda: cat.using(cat.resolve("LEM_A"), POWER).__enter__(), cat.ModelBusy)
check("the second call gets the busy warning naming the free fallback",
      err == "The ai machine is busy answering with LEM_B; LEM_A would have to be loaded there first. Try again in a few minutes, or use LM_x, which is free.", err)
check("...and nothing was unloaded while the first call runs", LEM.paths("POST") == [] and UNS.paths("POST") == [] and "B" in LEM.loaded)
with cat.using(cat.resolve("LEM_B"), POWER) as secs:
    same = secs
check("a second call for the running model goes straight through", same is None)
setup(fallback="", lms_ticked=False)
err = raises(lambda: cat.using(cat.resolve("LEM_A"), POWER).__enter__(), cat.ModelBusy)
check("no free alternative: ask an administrator",
      err == "The ai machine is busy answering with LEM_B; LEM_A would have to be loaded there first. Try again in a few minutes, or ask an administrator to make this model available on LM Studio.", err)
hold.set(); t.join(10); setup()
with cat.using(cat.resolve("LEM_A"), POWER):
    pass
check("after the first call ended, the swap happens", "A" in LEM.loaded and "B" not in LEM.loaded)

print("   a pinned chat model, a failing load, a server that loads by itself")
LEM.loaded = {"P", "nomic"}; LEM.pinned = {"P", "nomic"}; LEM.clear()
err = raises(lambda: cat.using(cat.resolve("LEM_B"), POWER).__enter__(), cat.ModelPinned)
check("a pinned chat model in the way: the pinned error", err == "LEM_B cannot be loaded: the server keeps P pinned. An administrator has to unload it on the server.", err)
check("...and nothing was unloaded", ("POST", "/api/v1/unload", {"model_name": "P"}) not in LEM.paths("POST"))
LEM.loaded = {"A", "nomic"}; LEM.pinned = {"nomic"}; LEM.fail_load = True; LEM.clear()
err = raises(lambda: cat.using(cat.resolve("LEM_B"), POWER).__enter__(), Exception)
check("a failing load is an AdapterError in plain words (Review Focus 3)", err == "Lemonade: the server answered HTTP 500", err)
LEM.fail_load = False
with cat.using(cat.resolve("LEM_B"), POWER):
    pass
check("...the lock is free again: the next call loads", LEM.paths("POST").count(("POST", "/api/v1/load", {"model_name": "B"})) == 2 and "B" in LEM.loaded, LEM.paths("POST"))
LMS.clear()
with cat.using(cat.resolve("LM_x"), POWER) as secs:
    pass
check("LM Studio (loads by itself, cannot unload): no request at all", LMS.paths() == [] and secs is None, LMS.paths())

print("\n" + ("ALL TESTS PASSED" if not FAIL else f"FAILED ({len(FAIL)}): {FAIL}"), flush=True)
os._exit(1 if FAIL else 0)
