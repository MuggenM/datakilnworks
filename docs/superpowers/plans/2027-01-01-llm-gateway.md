# One Gateway for All LLM Use — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** every LLM call (checked route, direct route, embeddings) passes one gateway that enforces per-role limits and records the call
without its text, with a usage view for admins and for each user.

**Architecture:** a new module `web/llm_gateway.py` (limits from `llm_config.json`, store `.metadata/llm_usage.db`) used as a context
manager around the HTTP call in `ai_llm.chat` / `ai_llm.embed` and the five `genie.call_*`; callers pass `user` and `feature`. Routes in
a small router module; UI in `index.html`.

**Tech Stack:** Python 3.14, FastAPI, SQLite, requests, Alpine.js, Playwright.

**Spec:** `docs/superpowers/specs/2027-01-01-llm-gateway-design.md`

## Global Constraints

- Never store or log prompt text, answer text, a server address or a server's error text; only the fields of `llm_calls`.
- Features: `sql`, `copilot`, `ask_data`, `notebook_assistant`, `vector_index`, `vector_search`, `embedding_test`. Interactive (counted per
  minute): `copilot`, `ask_data`, `notebook_assistant`, `vector_search`.
- Providers: `local`, `ollama`, `lmstudio`, `openai`, `gemini`, `anthropic`.
- Defaults: admin 0 / 0 / all six; power_user 60 / 2000000 / all six; user 20 / 200000 / `local`, `ollama`, `lmstudio`. 0 = no limit. Any role not
  listed (release_approver, external, unknown, no user) gets the `user` row.
- A store that cannot be opened = the limit check refuses ("the usage store is not available"); a failed record write is logged, never
  raised.
- Messages, exact: rate "You have reached {n} AI requests a minute; try again in a minute." tokens "You have used your {n} tokens for
  today; this resets at midnight (server time)." provider "Your role may not use {provider}; an administrator can allow it in Platform
  Settings > AI." model "The model {model} is not allowed for {feature}."
- `LLM_USAGE_DAYS` default 90. No "Databricks" in anything shown. ISO dates on screen (`isoTime` etc.).
- The existing limits stay: `ai_query`'s Budget, the notebook assistant's 20 / min, `ai_query_models`, `embedding_models`, `LLM_ROLES`.

## Review Focus

1. A direct-route call whose caller forgets `feature=`: the scan in `test_llm_gateway.py` must catch it (Task 3).
2. Concurrent calls from worker threads writing the store at once: no "database is locked" lost rows (Task 1, a 20-thread test).
3. An `ai_query` statement crossing the daily limit mid-way: it stops with the tokens message, rows already answered are not lost from the
   record (Task 2).
4. A server that reports no usage and sends a huge answer: the estimate is characters / 4 of what was sent and received, never crashes on
   non-text (Task 1 / 2).
5. A plain user picking a cloud provider: refused before any byte is sent, recorded as refused (Task 3, a request-counting fake).

---

### Task 1: The gateway module, store and limits

**Files:**
- Create: `web/llm_gateway.py`
- Modify: `web/llm_settings.py` (load / save `llm_limits`), `web/init.py` (`_database_steps` + `web.llm_gateway:init_llm_usage_db`),
  `web/app.py` (`cron_scheduler_loop`: `llm_gateway.prune()`)
- Test: `scratch/test_llm_gateway.py` (section 1)

**Interfaces:**
- Produces:
  - `FEATURES: tuple`, `INTERACTIVE: frozenset`, `PROVIDERS: tuple`, `DEFAULT_LIMITS: dict` (spec's JSON)
  - `class LlmLimitError(RuntimeError)` with `.reason` in `provider|model|rate|tokens|store`
  - `limits() -> dict` (from `llm_settings.load_llm_config()["llm_limits"]`, defaults filled), `clean_limits(payload) -> dict` (ValueError
    on bad input)
  - `guard(user: Optional[dict], feature: str, provider: str, model: str) -> Ticket` — context manager; on enter checks, raises
    `LlmLimitError` (after recording `refused`); `Ticket.usage(tokens_in: Optional[int], tokens_out: Optional[int], sent_chars: int,
    received_chars: int)`; on clean exit records `ok` (estimated = chars // 4 when a count is None); on exception records `error` with
    `reason = type(exc).__name__`
  - `usage(user: Optional[str], days: int) -> dict` (`{"totals": {...}, "rows": [{day, user, feature, provider, model, calls, tokens_in,
    tokens_out, estimated_tokens, refused, errors}]}`; `user=None` = everyone), `tokens_today(user: str) -> int`
  - `init_llm_usage_db() -> None`, `prune(days: Optional[int] = None) -> int`

- [ ] **Step 1: Write section 1 of `scratch/test_llm_gateway.py`** (throwaway warehouse, `INIT_ADMIN_*`, standalone script with `check`):
  - `limits()` on a fresh config equals `DEFAULT_LIMITS`; `clean_limits` refuses a negative number, an unknown role / provider / feature
  - `guard(user_role("user"), "copilot", "openai", "m")` raises reason `provider` with the exact provider message; one row `refused`
  - feature model list `{"copilot": ["a"]}`: model `b` refused with the model message, `a` passes
  - rate: with `calls_per_minute` 3 for `user`, 3 copilot calls pass, the 4th raises `rate`; 10 `sql` calls in the same minute all pass
  - tokens: `tokens_per_day` 100; a call recording 60 + 50 reported tokens passes, the next raises `tokens` with the exact message;
    estimated tokens (counts None, 400 chars sent) count 100 toward the day
  - 0 = no limit (admin: 1000 calls, no refusal)
  - a call raising `RuntimeError("secret text 123")` inside the guard is recorded `error`, reason `RuntimeError`, and no row anywhere
    contains "secret text"
  - 20 threads x 10 guarded calls: 200 rows
  - store not openable (point the store path at a directory): `guard` raises reason `store`
  - `usage("alice", 7)` holds only alice's rows; `usage(None, 7)` both users
  - `prune(0)` removes old rows (insert one dated 100 days back, `prune()` removes it, keeps today's)
- [ ] **Step 2: Run it**: `DOCKER_NETWORK=datakilnworks_default CI_MOUNT_SOURCES=1 timeout 600 ci/run_test.sh llm_gateway` — Expected:
  fails at the import of `web.llm_gateway`.
- [ ] **Step 3: Implement `web/llm_gateway.py`**, `llm_settings` keeps `llm_limits` (load fills defaults; save through `clean_limits`),
  the init step and the prune call. Store: WAL, `timeout=10`, one short transaction per row; today = server-local midnight.
- [ ] **Step 4: Run it again** — Expected: section 1 all PASS.
- [ ] **Step 5: Commit** `feat(llm): one gateway for LLM calls: limits per role and a usage record without text`

### Task 2: The checked route (`ai_llm`) and its callers

**Files:**
- Modify: `web/ai_llm.py` (`Budget.user`, `Budget.feature`; `chat(..., user=None, feature=None)`, `embed(..., user=None, feature=None)`;
  `_post` returns `(text, tokens_in, tokens_out)`; guard around `_post_raw`), `web/app.py` (execute_sql sets `llm_budget.user` /
  `.feature = "sql"`; embedding Test passes `feature="embedding_test"`), `web/ai_sql.py` (text functions use the budget's user),
  `web/genie.py` (`call_local(..., user=)` → feature `ask_data`), `web/copilot.py` (local → `copilot`), `web/notebook_assistant.py`
  (local → `notebook_assistant`), `web/vector_index.py` (owner, `vector_index`), `web/vector_search_sql.py` (caller, `vector_search`)
- Test: `scratch/test_llm_gateway.py` (section 2)

**Interfaces:**
- Consumes: `guard`, `LlmLimitError` (Task 1). `LlmLimitError` is re-raised as `AiQueryError(str(e))` inside `ai_llm`.
- Produces: `chat(model, text, budget, system=None, history=None, max_input=..., user=None, feature=None)`; if `feature` is None the
  budget's is used; `embed(model, texts, timeout=120.0, any_model=False, user=None, feature="vector_search")`.

- [ ] **Step 1: Section 2 tests** with an in-process fake OpenAI-compatible server (reports `usage`) and a second one (no `usage`):
  - `ai_llm.chat` as a power user, feature `copilot`: one `ok` row, provider `local`, tokens from `usage`, `estimated` 0
  - the no-usage server: tokens estimated (chars / 4), `estimated` 1
  - `embed` records feature `vector_search`, tokens from `usage.prompt_tokens`
  - a Budget with user + feature `sql` and `tokens_per_day` small: the 3rd `chat` raises `AiQueryError` with the tokens message; the
    first two rows stay recorded
  - an HTTP 500 from the fake: row `error`, reason `AiQueryError`
- [ ] **Step 2: Run** — Expected: section 2 fails (no rows recorded).
- [ ] **Step 3: Implement** the `ai_llm` changes and pass `user` / `feature` at every caller listed above.
- [ ] **Step 4: Run** `llm_gateway`, then `ai_query_llm`, `ai_text_functions`, `copilot_llm`, `notebook_assistant`, `vector_search`,
  `llm_off_loop` — Expected: all PASS.
- [ ] **Step 5: Commit** `feat(llm): the local server's calls and embeddings go through the gateway`

### Task 3: The direct route (`genie.call_*`) and the scan

**Files:**
- Modify: `web/genie.py` (`call_ollama`, `call_lmstudio`, `call_openai`, `call_gemini`, `call_anthropic` take keyword `user=None,
  feature=None`; guard around `requests.post`; tokens per the spec's field list), `web/copilot.py`, `web/notebook_assistant.py`,
  `web/genie.py` `ask_genie` (pass them)
- Test: `scratch/test_llm_gateway.py` (section 3)

**Interfaces:**
- Consumes: `guard` (Task 1). A refusal reaches the caller as `LlmLimitError`, which is a `RuntimeError` subclass (Task 1 defines it
  so), so the callers' existing `except RuntimeError` / `except Exception` show `str(e)` unchanged.
- Produces: nothing new for later tasks.

- [ ] **Step 1: Section 3 tests**:
  - `call_ollama` against an Ollama-shaped fake (`prompt_eval_count`, `eval_count`): one `ok` row, provider `ollama`, those tokens
  - `call_openai` as a plain user with a request-counting fake (`OPENAI_API_KEY` set, the URL patched to the fake): refused with the
    provider message, the fake saw 0 requests
  - `call_anthropic` / `call_gemini` token fields parsed from fakes
  - `copilot.generate_copilot_sql` as a plain user with provider `openai`: `success: false`, the provider message, no request sent
  - scan: every call of `call_ollama|call_lmstudio|call_openai|call_gemini|call_anthropic|call_local|ai_llm.chat|ai_llm.embed` in
    `web/*.py` (outside their definitions) has `feature=` in the call or a `budget` argument (for `chat` from ai_sql / execute_sql), else
    FAIL naming file and line; and no `requests.post` to `/chat/completions`, `/api/chat`, `/v1/messages`, `generateContent`,
    `/embeddings` outside `ai_llm.py` / `genie.py`
- [ ] **Step 2: Run** — Expected: section 3 fails.
- [ ] **Step 3: Implement** the guard in the five functions and pass `user` / `feature` from the three callers.
- [ ] **Step 4: Run** `llm_gateway`, `copilot_llm`, `notebook_assistant`, `llm_off_loop`, `semantics` — Expected: all PASS.
- [ ] **Step 5: Commit** `feat(llm): Ollama, LM Studio and the cloud providers go through the gateway; cloud off for plain users`

### Task 4: Routes

**Files:**
- Create: `web/llm_gateway_routes.py` (router, included in `app.py`)
- Test: `scratch/test_llm_gateway.py` (section 4, TestClient)

**Interfaces:**
- Produces: `GET /api/llm/usage?days=1|7|30[&all=1]` → `usage(...)` (days other than 1 / 7 / 30 = 400; `all=1` non-admin = 403);
  `GET /api/llm/limits` (admin) → `{"limits": limits(), "features": FEATURES, "providers": PROVIDERS}`; `PUT /api/llm/limits` (admin,
  JSON) → `clean_limits` (400 with the reason), saved, audited `LLM_LIMITS_SAVE` (no values in the detail beyond role names).

- [ ] **Step 1: Section 4 tests**: a plain user's usage has only their rows; `all=1` as plain user 403, as admin both users; `days=2` 400;
  PUT as power user 403; PUT a negative 400; PUT valid then GET returns it; an audit row exists.
- [ ] **Step 2: Run** — Expected: 404s.
- [ ] **Step 3: Implement** the router.
- [ ] **Step 4: Run** `llm_gateway`, `api_auth_gate` — Expected: PASS (the new routes need a session).
- [ ] **Step 5: Commit** `feat(llm): usage and limits routes`

### Task 5: UI, docs, CI plan, hand test

**Files:**
- Modify: `web/templates/index.html` (Platform Settings > AI: card `llm-limits` with a row per role `llm-limit-<role>` and provider
  checkboxes, feature model textareas `llm-feature-models-<feature>`, save `llm-limits-save`; admin card `llm-usage-admin` with a period
  select; user menu `menu-llm-usage` + dialog `llmu` with `llmu-table` and today's tokens against the limit; all through `x-text`)
- Create: `scratch/verify_llm_gateway_ui.py` (throwaway studio `lgui` on 8166; check the name and port are free with
  `ci/test_run_local.py`)
- Modify: `ci/plan.json` (`llm_gateway`, `llm_gateway_ui`), `CLAUDE.md` (a bullet), `README.md`, `docs/index.html`,
  `FEATURE_COMPARISON.md` (row "Central gateway for LLM use"), `proposals/feature-roadmap-2027-01.md` (3.5 done)
- Hand test N85 in MANUAL_TESTS.md (row + section)

- [ ] **Step 1: Write the browser test**: admin sets `user` calls/min to 1 and saves (reload shows it); a plain user (made in SETUP) asks
  the copilot twice against a fake Ollama in the container on 127.0.0.1:11434, found through the studio's `OLLAMA_HOST` env (`self_started(..., env=)`): the second shows the rate message; My AI usage shows 2 rows (ok +
  refused) and today's tokens; the admin card lists the plain user; zero page errors.
- [ ] **Step 2: Run** — Expected: fails (no cards).
- [ ] **Step 3: Implement** the UI.
- [ ] **Step 4: Run** the browser test, `verify_csp_ui.py`, `test_iso_dates.py`, `test_governance_coverage.py`,
  `ci/test_run_local.py` — Expected: all PASS.
- [ ] **Step 5: Docs, plan.json, N85; commit** `feat(ui): AI limits per role and AI usage` and `docs(llm): ...`; push; gate.
