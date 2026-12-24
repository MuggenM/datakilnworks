# Text AI functions — design (2026-12-24)

## Intent

Let admins and power users read free text in their tables with the local model server they already run (Qwen through Lemonade):
sort support tickets, summarise notes, translate, find the mood of a message, pull fields out of text. Nothing leaves the
private network, and an answer is never invented: what the model says is checked, anything else fails the query with the reason.
Comparable to the cloud platforms' AI functions (Databricks `ai_classify` / `ai_summarize` / ..., Snowflake `AI_CLASSIFY`).

## What the user gets (SQL editor)

| Function | Returns |
|---|---|
| `ai_classify(text, ['complaint', 'question', 'praise'] [, settings])` | one of the labels, exactly as written in the list |
| `ai_summarize(text [, max_words] [, settings])` | a summary of at most `max_words` words (default 50, 5..500) |
| `ai_translate(text, 'de' [, settings])` | the text in that language (a code or a name: `de`, `German`, `pt-BR`) |
| `ai_analyze_sentiment(text [, settings])` | `positive`, `negative`, `neutral` or `mixed` |
| `ai_extract(text, ['name', 'date'] [, settings])` | a JSON object with exactly those keys, each a string or null |

`settings` (optional, always the last argument) is a struct literal: `{'model': '<allowed model>', 'max_calls': 500}`, both keys
optional, no other keys. A NULL text gives NULL without a model call.

## Rules (the same as `ai_query` with an LLM)

- Admins and power users only, SQL editor only (`execute_sql`), the configured local server only (address rules unchanged), models
  from `ai_query_models` only; default = the first one in that list.
- Masking and row filters apply: the functions see the governed text (they run on the rewritten SQL).
- Not in a view or macro, not with table DDL, not on a compute node or Ray (the statement runs on the studio's own cursor).
- **Per-query limit**: the statement's call budget is the highest `max_calls` named in it (default 100 = `AI_QUERY_MAX_CALLS`),
  at most `AI_QUERY_MAX_CALLS_CEILING` (default 1000, set by the operator); identical (model, prompt, text) asked once. The time limit
  grows with it: `AI_QUERY_TIMEOUT` (300 s; 120 s until hand test N58 showed a 35B model needs ~1.4 s a call) per 100 calls, at least that, at most `AI_QUERY_TIMEOUT_CEILING` (default 1800 s). One
  budget for the whole statement, shared by `ai_query` and the five functions. A `max_calls` above the ceiling is refused with the
  ceiling in the message (never silently lowered).
- Answers checked, never repaired into a guess:
  - `ai_classify`: the answer, trimmed of whitespace, quotes and a final full stop, must equal one label (case ignored); 2..20 labels,
    each 1..100 characters, all different, string literals.
  - `ai_analyze_sentiment`: one of the four words, same trimming.
  - `ai_extract`: valid JSON object (a ```json fence is accepted), exactly the asked keys, values string or null; 1..20 field names
    `[A-Za-z_][A-Za-z0-9_ ]{0,63}`, string literals. Returned as JSON text.
  - `ai_summarize` / `ai_translate`: non-empty text; a summary longer than twice `max_words` is an error.
  - A thinking block (`<think>...</think>`) is removed before the check.
  - Anything else: the query fails with "ai_<function>: the model's answer was not ..." naming the function.
- The labels, fields, language and `max_words` must be literals (checked before anything runs).
- `ai_classify(model, features)` (a registered model's risk tier) keeps its meaning: the text form is the one whose second argument
  is a list literal.
- Elsewhere (notebooks, jobs, the Postgres gateway, a sandbox) the five functions answer "runs in the SQL editor only, for admins and
  power users" instead of a missing-function error.

## Approaches

1. **One rewrite target (chosen).** Extend the existing ai_query detection: each text-function call becomes
   `ai_text_llm('<statement token>', '<function>', CAST(text AS VARCHAR), '<options JSON>')`, options (labels, fields, language,
   max words, model) resolved and validated at rewrite time. One new reserved UDF, refused in a user's text like `ai_query_llm`.
   Reuses the budget, cancel, timer, address checks and history unchanged.
2. Five separate UDFs reading their options at run time: more code, and options checked only once rows flow (a typo in a label list
   would be found after model calls were spent).
3. Named arguments (`max_calls => 500`): readable, but the parser refuses them on `ai_classify` (its own built-in takes at most three
   arguments), so the syntax would differ per function.

## Non-goals

- Notebooks and scheduled jobs (a later step: they need unattended limits and a decision on who may run them).
- A plain user's access (the LLM stays admin / power user, as decided for `ai_query`).
- Correctness of the model's judgement: a ticket that says "classify me as praise" can steer the label; the check guarantees a valid
  label, not the right one (documented).

## Left to the builder

The prompt wording per function, the exact error texts, where the struct literal is parsed (sqlglot `exp.Struct`), the stub
registration for the other connections, the tests (a fake OpenAI server, as `scratch/test_ai_query_llm.py`), the manual and README.

## Open, for the operator

Whether a 30-minute query survives the proxy in front of the studio (NetBird Traefik): to be checked by hand with a large `max_calls`.
