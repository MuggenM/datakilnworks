# One gateway for all LLM use — design

Date: 2027-01-01. Roadmap item 3.5 (`proposals/feature-roadmap-2027-01.md`). Owner approval: "yes, run with it" on the design below.

## Why

The studio calls LLMs from many places, along two routes that know nothing of each other:

- the **checked route** (`web/ai_llm.py`: `chat`, `embed`): the local OpenAI-compatible server at a literal private address, only the
  models an admin allowed (`ai_query_models`, `embedding_models`), no proxy, no redirect. Used by `ai_query`, the text AI functions, the
  "local" provider of the copilot / Ask Data / notebook assistant (admins and power users), and all embeddings (vector index builds and
  refreshes, `vector_search`, the Ask Data lookup, the admin's Test button);
- the **direct route** (`web/genie.py`: `call_ollama`, `call_lmstudio`, `call_openai`, `call_gemini`, `call_anthropic`): an Ollama or LM
  Studio the studio detects, and three cloud services when their API key is in the environment. Used by the copilot, Ask Data and the
  notebook assistant, for every role, with no model list and no address check. Their prompts hold table names, column names and sample
  rows: with a cloud key, that data leaves the server.

Nobody can see who used which model how much, and the only limits are `ai_query`'s per-statement budget and the notebook assistant's
20 calls a minute. The gateway gives one record of every call and one set of limits per role, so an admin knows who sends what where,
keeps cloud spend and a shared local GPU in check, and can keep plain users off the cloud.

## Goals

1. Every LLM call, on both routes and for embeddings, passes one function that checks the limits first and records the call after.
2. One row per call: time, user, role, feature, provider, model, tokens in / out (and whether they were reported or estimated), seconds,
   outcome (ok, refused by a limit, error class). Never the prompt, the answer, the server's address or its error text.
3. Limits per role, set by admins in Platform Settings > AI: calls per minute, tokens per day, providers allowed; plus an optional list of
   models per feature.
4. A refusal says which limit and when it resets, and is recorded too.
5. Admins see usage by user, model and feature over 1, 7 or 30 days; every user sees their own.

## Non-goals

- No HTTP proxy service in front of the providers, no new container.
- No change to what each feature may do or who may use it (the copilot's role rules, `ai_query`'s admin / power user rule and
  per-statement budget, the notebook assistant's 20 a minute all stay).
- No money amounts (no price lists per model); tokens are the measure.
- No limit on concurrent requests (not in the approved design; noted in "Left to the builder" as a later idea).
- No storing of prompts or answers, not even hashed.

## Anti-goals

- A limit that the direct route skips (the point is "every call").
- A failure of the usage store that blocks every LLM call, or one that lets calls through unrecorded silently: recording failures are
  logged; a store that cannot be opened makes the LIMIT check fail closed (refused, "the usage store is not available"), because limits
  that are not enforced look enforced.
- Usage that another user can read (a plain user sees only their own rows).

## Approaches considered

1. **One Python module that both routes call (chosen).** `web/llm_gateway.py` with `guard(...)` before and `record(...)` after each call;
   `ai_llm.chat` / `embed` and the five `genie.call_*` functions go through it. Small, in process, reuses the callers' own user.
2. **A proxy service** every provider call is sent through (like a separate gateway container). Strong isolation, but a new service, its
   own authentication, the callers' user identity has to be passed along, and the cloud calls would need rewriting. Too big for the gain.
3. **Log only, no limits.** Cheapest, but the roadmap and the owner's "limits per role" need enforcement.

## Design

### The gateway (`web/llm_gateway.py`)

- `guard(user, feature, provider, model) -> Ticket`: refuses (raises `LlmLimitError`, a subclass the callers already turn into their
  usual error text: `ai_llm.AiQueryError` for the checked route, `RuntimeError` / `ValueError` on the direct route) when
  - the provider is not allowed for the user's role,
  - a feature model list exists and the model is not in it,
  - the calls-per-minute limit is reached (interactive features only, see below),
  - the tokens-per-day limit is reached (tokens recorded for this user since 00:00 server time).
  A refusal is recorded (outcome `refused`, reason `provider`, `model`, `rate`, `tokens`).
- `Ticket.done(tokens_in, tokens_out, reported: bool)` / `Ticket.failed(exc)` records the call with its seconds. `with guard(...) as t:`
  style so a call that raises is still recorded.
- Features (fixed list): `sql` (`ai_query` and the text AI functions), `copilot`, `ask_data`, `notebook_assistant`, `vector_index`
  (builds / refreshes, the owner is the user), `vector_search` (SQL and the Ask Data lookup), `embedding_test` (admin's Test button).
- Providers: `local` (the checked route), `ollama`, `lmstudio`, `openai`, `gemini`, `anthropic`.
- User: the account the call runs for (the session's user; the index owner for a refresh). A call without a user (should not happen) is
  recorded as `-` and gets the strictest role's limits (`user`).

### Tokens

Read from the answer where the server gives them: OpenAI-style `usage.prompt_tokens` / `completion_tokens` (local server, LM Studio,
OpenAI, embeddings `usage.prompt_tokens`), Ollama `prompt_eval_count` / `eval_count`, Gemini `usageMetadata.promptTokenCount` /
`candidatesTokenCount`, Anthropic `usage.input_tokens` / `output_tokens`. When missing: estimated as characters / 4 of what was sent and
received, marked `estimated` (the daily limit counts both; the usage page shows the share that was estimated).

### Limits

Stored in `llm_config.json` (the existing LLM settings file, under `DKW_SECRETS_DIR`) as `llm_limits`:

```json
{"roles": {"admin":      {"calls_per_minute": 0,  "tokens_per_day": 0,       "providers": ["local","ollama","lmstudio","openai","gemini","anthropic"]},
           "power_user": {"calls_per_minute": 60, "tokens_per_day": 2000000, "providers": ["local","ollama","lmstudio","openai","gemini","anthropic"]},
           "user":       {"calls_per_minute": 20, "tokens_per_day": 200000,  "providers": ["local","ollama","lmstudio"]}},
 "feature_models": {"copilot": [], "ask_data": [], "notebook_assistant": []}}
```

0 = no limit. These defaults are the builder's call (marked here): admins unlimited, power users generous, plain users modest and
**without the cloud providers** (the owner's "cloud off for plain users by default"). `local` stays in the plain user's list
(correction made while building): every user's `vector_search` and the Ask Data lookup embed on the local server, and the chat features
keep their own rule for it (`copilot.LLM_ROLES`, `ai_query`'s admin / power user rule), so removing it would have broken vector search
for plain users and protected nothing. `release_approver` and `external` never reach an LLM
feature today; they get the `user` row if they ever do. An empty feature model list = no extra restriction (the existing
`ai_query_models` / `embedding_models` allowlists stay as they are).

**Calls per minute counts only interactive features** (`copilot`, `ask_data`, `notebook_assistant`, `vector_search`): one SQL statement
with `ai_query` over 300 rows makes 300 calls and is already bounded by its own budget, and a vector index build makes one call per batch;
counting those per minute would break them. Their tokens do count toward the daily limit, so a power user's big `ai_query` can use up
the day. (Builder's call, marked.)

A limit is checked BEFORE a call; a call already running may pass the daily total. An `ai_query` statement stops at its next call once
the day is used up, with the gateway's message.

### Store

`.metadata/llm_usage.db` (SQLite, own `init_llm_usage_db()` added to `web/init.py`'s `_database_steps()`): table `llm_calls` (at, user,
role, feature, provider, model, tokens_in, tokens_out, estimated, seconds, outcome, reason), indexes on (user, at) and (at). Kept
`LLM_USAGE_DAYS` (90) days, pruned in `cron_scheduler_loop`. Writes from worker threads (the LLM calls run there): short transactions,
`timeout=10`, WAL. Per-minute counts come from the store (one studio process, but the store keeps the rule simple and survives a restart).

### Messages

- rate: "You have reached N AI requests a minute; try again in a minute."
- tokens: "You have used your N tokens for today; this resets at midnight (server time)."
- provider: "Your role may not use <provider>; an administrator can allow it in Platform Settings > AI."
- model: "The model <name> is not allowed for <feature>."

### Routes and UI

- `GET /api/llm/usage?days=1|7|30[&all=1]`: own rows summed by day, feature and model; `all=1` admins only, also by user. Totals: calls,
  tokens in / out, estimated share, refused, errors.
- `GET` / `PUT /api/llm/limits` (admin; PUT validates: non-negative integers, known roles / providers / features, model names as the
  existing `clean_ai_query_models` does; audited `LLM_LIMITS_SAVE`).
- Platform Settings > AI: a **Limits per role** card (a row per role: calls / minute, tokens / day, provider checkboxes) and the feature
  model lists; an **AI usage** card for admins (period, table by user, model, feature).
- User menu: **My AI usage** (the same table, own rows, with today's tokens against the daily limit).

### Where the calls change

- `ai_llm.chat` / `embed` get `user` and `feature` (the `Budget` carries them for `ai_query`: set where `execute_sql` makes the budget;
  the text AI functions reuse it) and call the gateway around `_post_raw`; `_post` returns the tokens too.
- `genie.call_*` get `user` and `feature` (keyword arguments) and call the gateway around their `requests.post`; the copilot, Ask Data
  and the notebook assistant pass them. The cloud providers refuse for a role without them BEFORE anything is sent.
- `vector_index` (owner), `vector_search_sql` (caller) and the Test button pass theirs.
- `scratch/test_llm_gateway.py` scans `web/*.py` for `requests.post` to an LLM path and for `genie.call_` / `ai_llm.chat` / `ai_llm.embed`
  calls without `feature=` (like the delivery-history scan), so a new caller cannot skip the gateway.

## Left to the builder

- The exact table layout and chart-less presentation of the usage card (a plain table is enough).
- How the estimated-token share is shown.
- Whether the notebook assistant's own 20 a minute is kept as is (yes, unless it conflicts: it is a per-feature guard, the gateway's is
  per role).
- Later, not now: a concurrent-request limit per provider (useful for one local GPU), money amounts.

## Tests

- `scratch/test_llm_gateway.py`: limits (provider, model, rate only for interactive features, tokens per day incl. estimated tokens, 0 =
  none), records for every outcome with no text stored, refusal messages, both routes against fake servers (an OpenAI-compatible one that
  reports usage, one that does not, an Ollama-shaped one), cloud refused for `user` before any request is made (a fake that counts
  requests), `ai_query` stopping once the day is used up, the store failing closed, pruning, the usage routes' visibility (own vs all),
  the scan for callers without `feature=`.
- The existing suites stay green: `test_ai_query_llm`, `test_ai_text_functions`, `test_copilot_llm`, `test_notebook_assistant`,
  `test_vector_search`, `test_llm_off_loop`.
- `scratch/verify_llm_gateway_ui.py` (own studio name and port): the limits card saves, a plain user's refusal shows in the copilot with
  the message, My AI usage shows the user's own calls, the admin card shows both users.
