# Model catalogue Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The administrator ticks the offered models per LLM server (any number of servers); users pick a model by alias; the studio finds its server, loads it on demand (unloading what shares the machine) and warns when that machine is busy.

**Architecture:** A new `web/llm_catalogue.py` owns the server list (`llm_config.json` key `llm_servers`), aliases, name resolution, roles and the per-machine load lock; `web/llm_adapters.py` holds one small adapter per server type (list, loaded, load, unload). Every local server is called through `ai_llm.chat` / `ai_llm.embed` with the OpenAI protocol (Ollama, LM Studio, Lemonade and Unsloth all serve `/v1/chat/completions`); the cloud providers keep `genie.call_openai|gemini|anthropic`. The pickers keep their shape: one "provider" entry per server, its aliases as the models.

**Tech Stack:** Python 3.14, FastAPI, requests (session `trust_env=False`, `allow_redirects=False`), Alpine.js in `web/templates/index.html`, Playwright for the browser test.

**Spec:** `docs/superpowers/specs/2027-01-01-model-catalogue-design.md`

## Global Constraints

- Server types: `lemonade`, `unsloth`, `lmstudio`, `ollama`, `openai` (plain OpenAI-compatible), and the fixed cloud entries `cloud_openai`, `cloud_gemini`, `cloud_anthropic`.
- Default prefixes: LM (lmstudio), LEM (lemonade), UNS (unsloth), OLL (ollama), OAI (openai and cloud_openai), GEM, ANT; a prefix matches `^[A-Z]{1,8}$`.
- Alias = `<PREFIX>_<model id>`; aliases are unique over all servers (save refuses a duplicate, naming both servers).
- Addresses of the non-cloud servers pass `llm_settings.check_local_base_url` (literal private / NetBird / loopback IP), checked again on every call; no proxy, no redirect. Addresses and keys never reach the browser, a prompt or a log line.
- Chat models of `lemonade`, `unsloth` and `openai` servers: admins and power users only (`genie.LLM_ROLES`); `lmstudio` and `ollama`: every role; then the gateway's providers per role with provider kind `local` (lemonade, unsloth, openai), `lmstudio`, `ollama`, `openai` / `gemini` / `anthropic` (cloud).
- The studio never unloads an embedding model for a chat model, never a pinned model, and never while one of its own calls runs on that machine.
- `LLM_LOAD_TIMEOUT` default 600 s.
- Warning texts, exactly (the alternative clause is one of the two):
  - `The AI server is busy answering with {loaded}; {wanted} would have to be loaded there first. Try again in a few minutes, or use {free}, which is free.` (several free: `use A, B or C, which are free`)
  - `... Try again in a few minutes, or ask an administrator to make this model available on LM Studio.`
  - `{wanted} cannot be loaded: the server keeps {pinned} pinned. An administrator has to unload it on the server.`
  - `{machine}` in "The AI server" is the server's machine label: `The {machine} machine is busy answering ...`; without a label, `The server {name} is busy answering ...`.
- Bare model ids in `ai_query_models` / `embedding_models` before the upgrade keep resolving while ticked on exactly one server.
- No "Databricks" in anything shown; dates shown in ISO form.

## Review Focus

1. A server that does not answer (down, wrong key) while the settings or a picker loads: the list shows the server as not reachable with its ticked models still listed (and saved), never a 500, never an empty settings page.
2. Two studio calls for two different models on one machine at the same moment: exactly one loads, the other gets the busy warning; no unload while the first is answering.
3. A load that fails halfway (the server refuses or times out): the lock is released, the next call can try again, the error names the server and model in plain words.
4. An alias containing `/` or `:` (`LM_google/gemma-4-12b`, `OLL_qwen2.5-coder:latest`) in `ai_query('...')`, in the gateway's feature model lists and in a vector index definition.
5. The upgrade on a studio with the old keys only: Lemonade's old models keep working by bare name in SQL and in existing vector indexes; nothing is lost when the administrator saves the new settings once.

Each line has its test in the task that owns the code (marked "Review Focus n").

---

### Task 1: Catalogue store, aliases, resolution, upgrade

**Files:**
- Create: `web/llm_catalogue.py`
- Modify: `web/llm_settings.py` (save/mask `llm_servers`, `default_model`, `fallback_model`)
- Test: `scratch/test_llm_catalogue.py` (section 1)

**Interfaces:**
- Produces:
  - `TYPES = ("lemonade","unsloth","lmstudio","ollama","openai","cloud_openai","cloud_gemini","cloud_anthropic")`, `DEFAULT_PREFIX: dict`, `CLOUD_MODELS: dict` (the lists now hard-coded in `genie.get_available_providers`).
  - `clean_servers(payload: list, old: list) -> list` (ValueError with the reason): each server `{"id": slug, "name", "type", "address", "api_key" (kept from `old` when omitted, "" clears), "machine", "prefix", "models": [{"id", "kind": "chat"|"embedding", "ticked": bool}]}`; id = `[a-z0-9_]{1,32}`, generated from the name when missing.
  - `servers() -> list` (from config; when `llm_servers` is absent, built from the old keys by `_from_old(cfg)`: Ollama + LM Studio from their hosts with nothing ticked, the local server as type `openai` named "Local server" with `ai_query_models` ticked chat and `embedding_models` ticked embedding, cloud entries for the set keys).
  - `@dataclass Entry: server: dict, model_id: str, alias: str, kind: str`.
  - `alias_of(server, model_id) -> str`; `resolve(name: str, kind: str = "chat") -> Entry` (raises `UnknownModel(ValueError)` "model '{name}' is not offered"; a bare id resolves only when it is a legacy id ticked on exactly one server).
  - `offered(user: dict|None, kind: str = "chat") -> list[Entry]` (ticked, role rule, gateway providers per role).
  - `provider_kind(server) -> str` (the gateway's provider names).
  - `public_servers(cfg) -> list` (no address, no key: `{"id","name","type","machine","prefix","has_key","models"}`).

- [ ] **Step 1: Write the failing tests** (`scratch/test_llm_catalogue.py`, throwaway warehouse, `llm_settings.save_llm_config`):
  - `check("an alias is prefix + _ + model id", alias_of({"prefix": "LM"}, "google/gemma-4-12b") == "LM_google/gemma-4-12b")`
  - save two servers ticking the same alias → ValueError naming both server names; prefix `"lm"` → ValueError; address `http://example.com/v1` → the `check_local_base_url` message.
  - `resolve("LEM_Qwen")` → Entry with server type lemonade, model_id "Qwen"; `resolve("nope")` → UnknownModel.
  - upgrade (Review Focus 5): config with only `local_openai_base_url`, `ai_query_models=["Qwen"]`, `embedding_models=["nomic"]` → `servers()` has a server "Local server" type openai with both ticked; `resolve("Qwen").alias == "OAI_Qwen"`, `resolve("nomic", "embedding").model_id == "nomic"`; after ticking "Qwen" on a second server too, `resolve("Qwen")` raises UnknownModel.
  - `offered(plain_user)` holds the ticked LM Studio model but not the Lemonade one; `offered(power_user)` both; with the gateway's `user` providers without `lmstudio`, a plain user gets neither.
  - `get_masked_llm_config()` and `public_servers` contain no address and no key; a PUT that omits `api_key` keeps it.
- [ ] **Step 2: Run, expect FAIL** — `DOCKER_NETWORK=datakilnworks_default CI_MOUNT_SOURCES=1 timeout 600 ci/run_test.sh llm_catalogue` → `ModuleNotFoundError: web.llm_catalogue`.
- [ ] **Step 3: Implement** `web/llm_catalogue.py` and the `llm_settings` keys (`save_llm_config` runs `clean_servers` for `llm_servers`; `default_model` / `fallback_model` must resolve or be "").
- [ ] **Step 4: Run, expect PASS**; also `ci/run_test.sh llm_gateway` and `copilot_llm` still pass.
- [ ] **Step 5: Commit** `feat(llm): the model catalogue (servers, ticks, aliases, resolution)`.

### Task 2: Server adapters

**Files:**
- Create: `web/llm_adapters.py`
- Create: `scratch/_fake_llm_servers.py` (one threaded HTTP server per type on a given port, recording every request: path, JSON body, Authorization header; chat answers `{"choices":[{"message":{"content": <scripted>}}],"usage":{...}}`; settable `loaded`, `pinned`, `busy`, `delay`, `fail_load`)
- Test: `scratch/test_llm_catalogue.py` (section 2)

**Interfaces:**
- Consumes: `Entry`, server dicts (Task 1).
- Produces: `adapter(server) -> Adapter` with
  - `models() -> list[{"id","kind","loaded": bool,"pinned": bool}]`
  - `loaded() -> list[{"id","kind","pinned": bool,"busy": bool}]`
  - `can_unload: bool`; `load(model_id, timeout)`; `unload(model_id)`; all raising `AdapterError(RuntimeError)` with "<server name>: <plain reason>" (never the address).
  - Endpoints (root = address without a trailing `/v1`; Lemonade uses its address as given, e.g. `.../api/v1`):
    - lemonade: models `GET {base}/models?show_all=true`, loaded `GET {base}/health` (`all_models_loaded[].model_name|type|pinned|is_busy`; `type` embedding → kind embedding), `POST {base}/load {"model_name"}`, `POST {base}/unload {"model_name"}`.
    - unsloth: Bearer key; models `GET {base}/models`, loaded `GET {root}/api/inference/loaded-models`, `POST {root}/api/inference/load {"model_path", "require_idle": true}`, `POST {root}/api/inference/unload {"model_path"}`.
    - lmstudio: `GET {root}/api/v0/models` (`state == "loaded"`, `type == "embeddings"` → embedding); loads on demand; `can_unload = False`.
    - ollama: `GET {root}/api/tags`, loaded `GET {root}/api/ps`, unload `POST {root}/api/generate {"model", "keep_alive": 0}`; loads on demand.
    - openai: `GET {base}/models`; `can_unload = False`; loaded = [] (unknown).
    - cloud: models = `CLOUD_MODELS[type]`, nothing loaded, no load.
  - Every request: `requests.Session` with `trust_env=False`, `allow_redirects=False`, timeout 10 s (load: the given timeout), answer capped at 2 MB.
- The gateway's LLM-request scan (`scratch/test_llm_gateway.py`) matches only chat / embedding endpoints, so the adapters' list / load / unload requests need no exemption; the adapters never post to `chat/completions` or `/embeddings`.

- [ ] **Step 1: Write the failing tests**: for each of lemonade, unsloth, lmstudio, ollama, openai against the fake: `models()` ids and kinds, `loaded()`, and for lemonade / unsloth / ollama that `unload("A")` then `load("B")` send exactly the recorded requests above (unsloth with `Authorization: Bearer k`); a fake answering 401 → AdapterError "Lemonade: the server refused the key"; a server that does not answer → "…: not reachable" (Review Focus 1: no exception other than AdapterError).
- [ ] **Step 2: Run, expect FAIL** (no module).
- [ ] **Step 3: Implement** `web/llm_adapters.py`.
- [ ] **Step 4: Run, expect PASS**; `ci/run_test.sh llm_gateway` still passes.
- [ ] **Step 5: Commit** `feat(llm): adapters that list, load and unload models per server type`.

### Task 3: Loading on demand, the busy warning

**Files:**
- Modify: `web/llm_catalogue.py`
- Test: `scratch/test_llm_catalogue.py` (section 3)

**Interfaces:**
- Consumes: Task 2 adapters.
- Produces:
  - `class ModelBusy(RuntimeError)`, `class ModelPinned(RuntimeError)` (texts: Global Constraints).
  - `@contextmanager using(entry: Entry, user: dict|None)` — counts the call as running on the entry's machine (machine label, else the server id) for its whole duration; before yielding, `ensure_loaded(entry, user)`; yields `loaded_seconds: float|None` (seconds spent loading, None when it was loaded).
  - `ensure_loaded(entry, user)`: rules of the spec's "Loading": loaded → return; adapter cannot unload → return (the server loads on demand); another studio call running on the machine, or any loaded model on the machine reports `busy` → `ModelBusy` (alternatives: `fallback_model` first, then other `offered(user)` entries whose machine is free or that are already loaded, at most 3); else under the machine's `threading.Lock`: unload every loaded chat model of every server of the machine (a pinned one in the way → `ModelPinned`), `load` with `LLM_LOAD_TIMEOUT`, log `localspark.llm_catalogue` one line `model loaded: server=<name> model=<alias> seconds=<s> user=<username>`. Calls for the same model arriving during the load wait on the lock and then find it loaded; calls for another model find the machine running and get `ModelBusy`.
  - A failed load releases the lock and raises `AdapterError` (Review Focus 3).

- [ ] **Step 1: Write the failing tests** (two fake servers `lem` and `uns` with machine "ai", one `lms` with machine "ws"):
  - `lem` has A loaded, `uns` has C loaded; `using(B on lem)` → recorded `unload A` on lem, `unload C` on uns, `load B` on lem, in that order; loaded_seconds > 0.
  - `using(A)` while A is loaded → no load/unload requests.
  - Review Focus 2: thread 1 in `using(A)` with the fake's chat delayed 3 s; thread 2 `using(B)` on the same machine → `ModelBusy` whose text equals the constraint text with `use LM_x, which is free` (fallback = `LM_x` on `lms`); no unload recorded while thread 1 runs.
  - no free alternative → text ends `ask an administrator to make this model available on LM Studio.`
  - the pinned embedding model on lem is never unloaded; a pinned CHAT model in the way → `ModelPinned` with the constraint text.
  - Review Focus 3: `fail_load` on lem → AdapterError; the next `using(B)` tries again (a second load recorded).
  - `lms` (can_unload False): `using(LM_x)` sends no load/unload.
- [ ] **Step 2: Run, expect FAIL** (no `using`).
- [ ] **Step 3: Implement** in `web/llm_catalogue.py`.
- [ ] **Step 4: Run, expect PASS.**
- [ ] **Step 5: Commit** `feat(llm): load a model on demand, warn when its machine is busy`.

### Task 4: One call path for every feature

**Files:**
- Modify: `web/ai_llm.py`, `web/genie.py`, `web/copilot.py`, `web/notebook_assistant.py`, `web/ai_sql.py`, `web/vector_index.py`, `web/vector_search_sql.py`, `web/llm_gateway.py` (feature model lists hold aliases; `clean_limits` accepts any offered name)
- Test: `scratch/test_llm_catalogue.py` (section 4); existing tests must pass unchanged in behaviour

**Interfaces:**
- Consumes: `resolve`, `offered`, `using`, `provider_kind` (Tasks 1–3).
- Produces:
  - `ai_llm.chat(model, text, budget, system=None, history=None, max_input=..., user=None, feature=None)`: `model` is a name; `llm_catalogue.resolve(model, "chat")` (UnknownModel → `AiQueryError("model '<name>' is not offered for ai_query")` when `feature == "sql"`, else the UnknownModel text); non-cloud only (a cloud alias → AiQueryError "cloud models are not available here"); base/key from the entry's server (address checked by `check_local_base_url` each call); the request's `"model"` = `entry.model_id`; inside `llm_catalogue.using(entry, user)`; gateway guard with `provider_kind(server)` and the alias; `ModelBusy` / `ModelPinned` / `AdapterError` become `AiQueryError(str(e))`.
  - `ai_llm.embed(model, texts, ..., user=None, feature=...)`: the same with kind "embedding".
  - `genie.providers_for_user(user)` and `copilot.providers_for(user)`: `{"providers": [{"id": server id, "name": server name, "available": True, "models": [aliases], "loaded_models": [aliases]}], "default_provider": <server id of default_model>, "default_model": <alias>}` built from `offered(user)` (loaded state from each adapter's `loaded()` in `asyncio.to_thread` at the route; an unreachable server keeps its ticked models, `available: False`).
  - Ask Data, the copilot and the notebook assistant call `llm_chat(alias, messages, user, feature, budget)` = `ai_llm.chat` for non-cloud entries, `genie.call_openai|call_gemini|call_anthropic(entry.model_id, ...)` for cloud ones; the `provider` a page sends is ignored except as a hint when the model is missing.
  - `ai_sql.detect_llm_use` / the rewrite treat any offered chat name as an LLM model (was: `ai_query_models`); `vector_index` model choices = `offered(user, "embedding")` aliases plus legacy bare ids.
  - Ask Data's and the copilot's error for `ModelBusy` / `ModelPinned` is the warning text alone (no "The model could not answer (...)" prefix).
  - When `loaded_seconds` is set, Ask Data's and the copilot's explanation gets ` ({alias} was loaded first: {s:.0f} s)`.

- [ ] **Step 1: Write the failing tests**: with fakes for lem (Qwen loaded) and lms (gemma):
  - the copilot (`generate_copilot_sql(..., model="LEM_Qwen")`) posts to lem with `"model": "Qwen"`; `model="LM_google/gemma-4-12b"` posts to lms `/v1/chat/completions` with `"model": "google/gemma-4-12b"` (Review Focus 4).
  - `ai_query('LM_google/gemma-4-12b', 'hi')` through `execute_sql` as a power user answers; `ai_query('Qwen', 'hi')` (legacy bare id) answers (Review Focus 5); `ai_query('OLL_unknown', 'x')` → "is not offered".
  - Ask Data as a power user with model LEM_B while a slow call on lem runs → the assistant message is exactly the busy warning.
  - a vector index created with legacy model "nomic" still refreshes (Review Focus 5); one created with `LEM_nomic` embeds on lem with `"model": "nomic"`.
  - the gateway records provider `local` and model `LEM_Qwen` for the copilot call.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** (remove `genie.call_ollama` / `call_lmstudio` uses from the three features; keep the functions only if another caller needs them).
- [ ] **Step 4: Run, expect PASS**, then the existing suites: `ci/run_test.sh` for `llm_gateway`, `copilot_llm`, `ai_query_llm`, `ai_text_functions`, `notebook_assistant`, `vector_search`, `semantics`, `llm_off_loop`, `route_access`, `api_auth_gate`; `python3 scratch/test_governance_coverage.py`. Tests that configured the old keys keep working through the upgrade path; a test that relied on Ollama / LM Studio auto-detection is changed to configure a server, and the change is listed in the commit message.
- [ ] **Step 5: Commit** `feat(llm): every feature calls a model by its alias through the catalogue`.

### Task 5: Routes and screens

**Files:**
- Create: `web/llm_catalogue_routes.py` (router included in `web/app.py` next to `llm_gateway_routes`)
- Modify: `web/templates/index.html`
- Create: `scratch/verify_llm_servers_ui.py` (studio `lsui` on port 8167; fakes from `scratch/_fake_llm_servers.py` copied into the container on 127.0.0.1:8893 (lemonade type, machine "ai") and 127.0.0.1:8894 (lmstudio type, machine "ws"))
- Test: `scratch/test_llm_catalogue.py` (section 5)

**Interfaces:**
- Consumes: Tasks 1–4.
- Produces:
  - `GET /api/llm/servers` (admin): `{"servers": public_servers + per model "alias" and "loaded", "reachable": bool, "error": str}` — each server listed in a worker thread, 10 s each, an unreachable one with `reachable: false` and its stored models (Review Focus 1); `"default_model"`, `"fallback_model"`, `"types"`, `"prefixes"`.
  - `PUT /api/llm/servers` (admin, JSON `{"servers": [...], "default_model", "fallback_model"}`): `clean_servers` (400 with the reason), audited `LLM_SERVERS_SAVE` (server names only).
  - `POST /api/llm/servers/{id}/refresh` (admin): that server's models now.
  - Settings > AI: the "LLM servers" card (`llm-servers`, per server `llm-server-<id>` with `llm-server-name|type|address|key|machine|prefix`, `llm-server-refresh`, model rows `llm-model-<alias>` with checkbox `llm-model-tick`, kind select `llm-model-kind`, badge `llm-model-loaded`; long lists show 10 ticked-first rows and "show all N" `llm-models-all`), `llm-server-add`, `llm-default-model`, `llm-fallback-model`, `llm-servers-save`; the old Ollama, LM Studio and local-server blocks and the default-provider select are removed; cloud key fields stay.
  - Pickers (copilot `copilot-model`, Ask Data, notebook assistant): aliases grouped by server name (existing grouping), a `●` loaded mark; errors shown as sent.
- [ ] **Step 1: Write the failing tests**: section 5 (TestClient): GET as power user 403; as admin lists both fakes with aliases and `loaded`; a stopped fake → `reachable: false`, models kept; PUT duplicate alias → 400 naming both; PUT audited; no address or key in any answer. Browser test: admin adds nothing (servers seeded by setup), ticks `google/gemma-4-12b` on LM Studio, saves, reload shows it ticked; the power user's copilot picker lists `LM_google/gemma-4-12b` and `LEM_Qwen` (ticked in setup) and not the unticked ones; picking LEM_B while the fake lem runs a slow call shows the busy warning in the copilot panel; zero page errors.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run, expect PASS**, plus `verify_csp_ui.py`, `verify_llm_gateway_ui.py`, `verify_copilot_llm_ui.py`, `verify_notebook_assistant_ui.py`, `python3 scratch/test_iso_dates.py`, `python3 ci/test_run_local.py`.
- [ ] **Step 5: Commit** `feat(ui): LLM servers with chosen models; one model list in the assistants`.

### Task 6: Docs, CI, hand test

**Files:** `CLAUDE.md` (new bullet "Model catalogue", amend the ai_query and copilot bullets), `README.md`, `docs/index.html` (`#llm-servers`), `FEATURE_COMPARISON.md`, `ci/plan.json` (`llm_catalogue`, `llm_servers_ui`), `docker-compose.yml` (`LLM_LOAD_TIMEOUT`), `MANUAL_TESTS.md` (N86, git-ignored).

- [ ] **Step 1:** write the docs and the hand test N86 (set up Lemonade with machine "ai-server", Unsloth with its key and the same machine, LM Studio; tick Qwen 35B on Lemonade and gemma-4-12b on LM Studio; Ask Data with each; a model on Unsloth unloads Lemonade's; the busy warning with two browsers).
- [ ] **Step 2:** `docker compose config -q`, `python3 ci/test_run_local.py`.
- [ ] **Step 3:** commit `docs(llm): the model catalogue`, push, `ssh aiserver free -g`, gate.
