# Model functions in notebooks (short design)

Approved 2026-12-20 ("yes, run with it").

## Intent

`predict()` and the other model functions work only in the SQL editor. Hand test N33 showed the flow that is missing: train and
register a model in a notebook, then score a table with SQL right there. Today an admin's notebook (a local kernel) has no model
functions at all, and a sandboxed notebook has them only when its whole query is sent to the studio (warehouse tables only), never
for a plain value or a DataFrame.

## Goals

- `predict`, `predict_score`, `ai_predict`, `ai_score`, `ai_classify`, `ai_explain` and `ai_query` (registered model only) work in
  `%sql` and `spark.sql(...)` / `conn.sql(...)` in every notebook: admins' local kernels and sandboxed kernels, on warehouse tables,
  DataFrames / temp views and plain values.
- The same answers and the same errors as the SQL editor: a missing input, an unknown model or a model that gives no prediction fails
  the query with the same text; a demo model is marked the same way.
- Rows are scored in batches (one studio call per DuckDB vector, about 2,000 rows), never one call per row.

## Non-goals / anti-goals

- `ai_query` with an LLM stays SQL-editor only (CLAUDE.md, ai_query bullet).
- No model file, registry or model runner access from a kernel: scoring stays in the studio (the model runner rule: a model file is
  only opened by the model runner).
- No new rights: whoever may score in the SQL editor (any signed-in user) may score from a notebook, as themselves.

## Approaches

1. **Kernel-side vectorised functions that call the studio (chosen).** Each kernel registers Arrow UDFs with the same names on its own
   DuckDB connection; each vector becomes one HTTP call to a new studio route that runs the SQL editor's own function code for a list
   of calls. Works for both kernel kinds and for every kind of input; one copy of the rules (in `web/ai_sql.py`).
2. Send every query that uses a model function to the studio. Fails for DataFrames and temp views (they exist only in the kernel) and
   changes what an admin's notebook query runs on.
3. A Python helper only (`kiln.models.predict(name, df)`). Not SQL, so not what was asked.

## The how (decided)

- **Studio:** `web/ai_sql.py` gets `apply(function, calls)`: `calls` = a list of `(model, features)`; it groups calls by model name,
  scores each group with ONE `score_model` call (records list), and maps every prediction through the same picking rules as the
  scalar functions, which become `apply(name, [(m, f)])[0]` (one code path). An error fails the whole batch with the SQL editor's text.
- **Route:** `POST /api/kernel/model-functions` `{"function": <name>, "calls": [[model, features], ...]}` -> `{"values": [...]}`;
  422 with the error text; 400 for an unknown function or a bad body; at most 5,000 calls per request. Any signed-in user; the kernel
  API token (web/kernel_api_token.py) is accepted there too (`PATH_PREFIXES` gains `/api/kernel/`), and the sandbox middleware lets a
  sandboxed kernel reach `/api/kernel/*`.
- **Kernels:** one self-contained file `web/kernel_model_functions.py` (no `web.*` imports: kernels cannot import the studio's code)
  with `register(con)`: Arrow UDFs for the seven names on the given DuckDB connection, each vector POSTed with the token in
  `~/.dkw_api_token` to `DKW_KERNEL_API_URL`. Features may be a STRUCT (dicts) or VARCHAR (JSON / struct text, parsed by the studio as
  now); DECIMAL becomes float, dates / times ISO text. A NULL model or features row gives NULL without a call.
  - Local kernels: installed as startup file `02_dkw_models.py` by `kernel_launch.py` (env `DKW_KERNEL_MODEL_FUNCTIONS`, set in
    `kernel_isolation.py`, like the history hook); it registers on the shim's connection. `web/` is bind-mounted: no image rebuild.
  - Sandboxed kernels: `sandbox/shim.py` loads the same file (mounted read-only, like `mlflow_shim.py`) and registers on its private
    connection. A query the shim sends to the studio already has the studio's own functions; the gateway's connection must have them
    (checked by the test, added if missing).

## Left to the builder

- Batch size per request when a vector holds more than 5,000 rows (split it).
- How a failed call is shown in the kernel (the studio's error text as the exception message, nothing else).

## Tests

- `scratch/test_model_functions_notebooks.py` (new): `ai_sql.apply` against a real registered scikit-learn model through the model
  runner (as `test_honest_predictions.py` does) and a demo model; the route (token, 422, 400, limits, sandbox address rule); the kernel
  file registered on a plain DuckDB connection against a live studio: a STRUCT column of 5,000 rows scored in batches (call count
  checked), a VARCHAR feature, a DataFrame, NULLs, an unknown model's error text.
- The existing `test_honest_predictions.py`, `test_kernel_isolation.py` and `test_notebook_sandbox.py` still pass.
