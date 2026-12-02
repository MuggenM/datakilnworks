# Design: `ai_query` with a local LLM

Status: approved on 2026-12-02: local models only, for admins and power users, with limits on rows and time.

## Why

In SQL, `ai_query('model', prompt)` is the Databricks way to ask an LLM a question about each row. Today it only knows
registered models and otherwise gives an error. The user has a local server with an OpenAI-compatible API, which can be
reached on their own network.

## Goals and limits

- `ai_query('<LLM model id>', <text>)` returns the model's answer as text, one call per row.
- **Local servers only.** It uses one configured address, an OpenAI-compatible base URL. Only a private, NetBird or loopback
  address is accepted (RFC 1918, 100.64.0.0/10, 127.0.0.0/8, fc00::/7). The cloud keys in the LLM settings (OpenAI, Gemini,
  Anthropic) are never used by `ai_query`.
- **Admins and power users only.** For other users, a statement that calls `ai_query` with anything other than the text of a
  registered model's name is refused before it runs. A registered model keeps working for everyone, as it does now.
- **Masks and row filters apply first.** The statement goes through `govern_sql` like any other, so the model only receives
  values the caller may see.
- **Limits for each statement:** at most `AI_QUERY_MAX_CALLS` model calls (default 100; above that the query fails rather than
  returning a partial result) and `AI_QUERY_TIMEOUT` seconds in total (default 120; then the query is interrupted). Each call
  has 60 s, the input is cut off at 8,000 characters, and the answer is capped at 32 KB. Identical (model, input) pairs within a
  statement are asked only once.
- **Allowed models:** the settings hold a list of the server's models that `ai_query` may use (Claude's call: the server offers
  many models, including very large ones). It starts with the one the user chose, a 7B SQL model. Another name is refused.
- Every failure (server not reachable, unknown model, timeout, limit) fails the query with a message that says why. A
  placeholder answer never appears.

## Not included

Cloud LLMs; streaming; `ai_query` on the portal (its apps allow no functions like this anyway); structured output and the
`returnType` / `modelParameters` arguments (later, if needed).

## How it works

- Settings: a new provider **"Local OpenAI-compatible server"** in the LLM settings (admin only), with a base URL (for example
  `http://<address>:<port>/api/v1`) and an optional key, saved in `llm_config.json` in `dkw-secrets`, as the other providers are.
  A *Test* button lists the server's models (`GET <base>/models`). The address is not in the repository.
- `web/ai_llm.py`: `chat(model, text)` sends `POST <base>/chat/completions` with redirects off and the timeouts above, using
  the same address check as the settings.
- Running: `execute_sql` detects (with sqlglot) a statement that calls `ai_query` with an LLM. Such a statement does not go to
  a compute node or Ray. It runs in a worker thread on the local path, on a cursor of its own (as the SQL editor's local path already does), with its `ai_query` calls rewritten to a reserved
  function that carries a random token for this statement, which maps to its budget (calls, deadline, cache). When the deadline passes, the connection is interrupted. The studio's
  shared connection is never used from that thread (the rule in CLAUDE.md).
- History: the query is recorded as usual. The answer and the studio log carry the number of LLM calls (no change to the history table).
- The manual, the README, `FEATURE_COMPARISON.md` and CLAUDE.md (the "Known trap" line) are updated.

## Tests

`scratch/test_ai_query_llm.py` (CI). It uses an in-process fake OpenAI-compatible server and checks: an answer per row, the
call limit, the timeout and interrupt, the cache, a public address refused, a redirect not followed, a normal user refused (a
registered model allowed), a masked column sent masked, and an unknown model and an unreachable server failing the query.

## Left to the builder

The exact sqlglot check for "is the first argument the name of a registered model", and whether the budget is kept in a
closure or a small object.
