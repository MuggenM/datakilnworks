# ai_query with a Local LLM Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In SQL, `ai_query('<allowed model>', <text>)` asks a local OpenAI-compatible server, for admins and power users only,
within limits for each statement.

**Architecture:** A new provider in `web/llm_settings.py` (base URL, optional key, allowed models). `web/ai_llm.py` makes the
call. `execute_sql` detects LLM use with sqlglot, refuses it for other roles, and rewrites `ai_query(` to
`ai_query_llm('<statement token>', ...)`. The rewritten statement runs only on the studio's local path, and the token maps to
this statement's budget.

**Tech Stack:** Python 3.11, sqlglot, DuckDB Python UDFs, requests.

**Spec:** `docs/superpowers/specs/2026-12-02-ai-query-llm-design.md`

## Global Constraints

- Only a base URL whose host is a literal private, NetBird or loopback IP is accepted: 10/8, 172.16/12, 192.168/16, 100.64/10, 127/8, fc00::/7. Host names are refused, which also rules out DNS tricks. No redirects.
- The cloud keys (OpenAI, Gemini, Anthropic) are never read by `ai_query`.
- Defaults: `AI_QUERY_MAX_CALLS` 100, `AI_QUERY_TIMEOUT` 120 s per statement, 60 s per call, input cut at 8,000 characters, answer capped at 32 KB, cache per statement on (model, text).
- Only models in the `ai_query_models` setting are allowed. The default is empty, and the VPS setting is the user's chosen model. The server's address never goes into the repository.
- A failure fails the query with a reason, never a placeholder.
- Roles: admin and power_user. Everyone else may only use `ai_query` with a string literal naming a registered model, as today.

## Review Focus

- `ai_query` hidden in a view, CTE or subquery, or written in another case (`AI_QUERY`) or quoted (`"ai_query"`) → still detected (Task 3 test `detect_variants`).
- A user writing `ai_query_llm(...)` directly with a guessed token → refused for everyone (Task 3 test `reserved_name`).
- A NULL input row → NULL answer without a call, and an empty string → a call (Task 2 test `null_and_empty`).
- The server answers 200 with no `choices`, or with `content: null` → the query fails with "the model gave no answer" (Task 2 test `odd_answers`).
- A cancel from the SQL editor during LLM calls → the query stops and the budget is released (Task 3 test `cancel`).

---

### Task 1: Settings for the local server

**Files:**
- Modify: `web/llm_settings.py` (defaults, `save_llm_config`, `get_masked_llm_config`, `test_llm_connection` provider `local_openai`), `web/templates/index.html` (LLM settings block near line 16615, plus `llmConfig` defaults near 19066), `web/app.py` (only if the settings route filters keys)
- Test: `scratch/test_ai_query_llm.py` (section "settings")

**Interfaces:**
- Produces config keys: `local_openai_base_url: str`, `local_openai_api_key: str` (masked like the others, and `__CLEAR__` clears it), `ai_query_models: list[str]` (each 1–200 printable characters, at most 20). Also `llm_settings.check_local_base_url(url: str) -> str`, which returns the normalised URL without a trailing `/` or raises `ValueError` with a reason, and is called on save. `test_llm_connection(provider="local_openai")` lists `GET <base>/models` ids.

- [ ] **Step 1: Write failing tests:** `check_local_base_url` accepts `http://192.168.2.10:13305/api/v1` and `http://100.70.1.2:8000/v1`, and refuses `http://example.com/v1`, `http://8.8.8.8/v1`, `ftp://10.0.0.1`, `http://user:pw@10.0.0.1/` and `http://[::ffff:8.8.8.8]/`. Save, then load: the key comes back masked, a masked value keeps the stored key, and `ai_query_models` is stored. The file is 0600.
- [ ] **Step 2:** Run `CI_MOUNT_SOURCES=1 ci/run_test.sh ai_query_llm`. Expected: FAIL.
- [ ] **Step 3:** Implement it, and add the UI fields: "Local OpenAI-compatible server", the base URL, the key, "Models ai_query may use" (one per line) and a Test button showing the model ids.
- [ ] **Step 4:** Run it. Expected: the "settings" section passes.
- [ ] **Step 5:** Commit `feat(llm): settings for a local OpenAI-compatible server`.

### Task 2: The call (`web/ai_llm.py`)

**Files:** Create `web/ai_llm.py`. Test: `scratch/test_ai_query_llm.py` (section "call", using an in-process fake server on 127.0.0.1 that implements `/v1/models` and `/v1/chat/completions` and records requests)

**Interfaces:**
- Produces: `class Budget(max_calls:int, deadline:float)` with `cache: dict`, `calls: int` and `cancelled: bool`. `chat(model: str, text: str | None, budget: Budget) -> str | None` raises `AiQueryError(str)`. It reads the config each call, checks that the model is in `ai_query_models` (else "model '<m>' is not allowed for ai_query"), returns None for a None input, cuts the input to 8,000 characters, and checks the budget (calls over max → "ai_query is limited to N model calls per query", past the deadline → "ai_query took longer than N s"). It sends `POST <base>/chat/completions` `{"model", "messages":[{"role":"user","content":text}], "stream": false}` with `allow_redirects=False`, timeout min(60, time left), and a Bearer key if one is set. It reads at most 32 KB plus 1 byte and returns `choices[0].message.content`.

- [ ] **Step 1: Write failing tests:** `answers` (the fake echoes, and the text comes back), `cache` (the same text twice gives one request), `max_calls`, `deadline`, `not_allowed`, `redirect_not_followed` (a 302 to another fake gives an error, and the second fake gets nothing), `odd_answers`, `too_long_answer`, `null_and_empty`, `unreachable` (a closed port gives "the LLM server is not reachable"), and `no_cloud_keys` (with `OPENAI_API_KEY` set and no local URL → "no local LLM server is configured", and no request goes anywhere).
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement `web/ai_llm.py`.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5:** Commit `feat(ai_query): call a local OpenAI-compatible model`.

### Task 3: SQL: detect, refuse, rewrite, run locally

**Files:**
- Modify: `web/ai_sql.py` (add `detect_llm_use(sql) -> bool`, `rewrite_for_budget(sql, token) -> str`, the UDF `ai_query_llm(token, model, text)`, and a registry `_BUDGETS: dict[str, Budget]` with a lock), `web/app.py` `execute_sql` (lines 3458–3660), `web/governance/enforce.py` (refuse the reserved name `ai_query_llm` in any user SQL), `web/compute_worker.py` (unchanged: `ai_query` there stays registered-model-only)
- Test: `scratch/test_ai_query_llm.py` (section "sql"; throwaway warehouse, TestClient, users admin / power / plain, a masked column, the fake server)

**Interfaces:**
- `detect_llm_use(sql)`: true if any `ai_query` call (sqlglot `Anonymous` / function name, case-insensitive, quoted too) has a first argument that is not a string literal naming a registered model (`serving.resolve_model_and_version`). Unparsable SQL that contains the text `ai_query` (case-insensitive) counts as true (fail closed).
- `execute_sql` order: after `govern_sql`, if `detect_llm_use(query)`: if the role is not admin or power_user, the answer is `{"success": False, "error": "ai_query with an LLM is for administrators and power users"}`, logged FAILED. Otherwise a token (`secrets.token_hex(16)`) is made, `run_sql = rewrite_for_budget(run_sql, token)`, a `Budget` is registered, the compute node and Ray branches are skipped, the local cursor branch runs with a `threading.Timer(AI_QUERY_TIMEOUT)` that calls `cur.interrupt()`, and the budget is removed in `finally`. Cancel sets `budget.cancelled`. The answer carries `llm_calls: N`; the history row is unchanged (no schema change), and the studio log records the user, the count and the model.
- `rewrite_for_budget` changes only `ai_query` calls that use an LLM. Registered-model calls in the same statement stay `ai_query`.

- [ ] **Step 1: Write failing tests:** `admin_gets_answers` (3 rows → 3 answers from the fake), `power_user_too`, `plain_user_refused` (and nothing reaches the fake), `plain_user_registered_model_ok`, `masked_value_sent_masked` (the fake receives the mask, not the value), `detect_variants`, `reserved_name` (`select ai_query_llm('x','m','t')` refused for admin too), `limit_fails_query` (`AI_QUERY_MAX_CALLS=2` with 3 distinct rows → error, no partial rows), `timeout_interrupts` (the fake sleeps; `AI_QUERY_TIMEOUT=3` → error within 10 s), `cancel`, and `not_on_compute_node` (a warehouse with an endpoint pointing at a recording fake gets no request).
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement it. Then run `governance_coverage` (host): a new execution site must call the gateway, since this path reuses the governed `run_sql`.
- [ ] **Step 4:** Run `ai_query_llm`, `honest_predictions`, `sql_file_access`, `route_access` and `governance_coverage`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(ai_query): local LLM calls for admins and power users, with limits`.

### Task 4: Docs, CI, ledger

**Files:** `docs/index.html` (AI functions section and env table), `README.md`, `FEATURE_COMPARISON.md` (the `ai_query` row), `CLAUDE.md` (the "Known trap" line and a bullet), `ci/plan.json` (`ai_query_llm`), `MANUAL_TESTS.md` (J2: set up the server in the settings on the VPS, run `ai_query` as admin, refused as a plain user)

- [ ] **Step 1:** Update the docs and add the plan entry. Push `development` and wait for CI. Expected: green.
- [ ] **Step 2:** Commit `docs(ai_query): local LLM`.
