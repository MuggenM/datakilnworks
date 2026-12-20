# Model functions in notebooks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `predict()` and the other model functions work in every notebook (`%sql`, `spark.sql`, `conn.sql`), scored by the studio in batches.

**Architecture:** The studio gets `ai_sql.apply(function, calls)` (the SQL editor's own rules, many calls at once) behind
`POST /api/kernel/model-functions`, reachable with the kernel API token. One self-contained file, `web/kernel_model_functions.py`,
registers vectorised (Arrow) DuckDB functions of the same names in a kernel; each vector is one call to that route. Local kernels get
it as startup file `02_dkw_models.py`, sandboxed kernels load it from `sandbox/shim.py`.

**Tech Stack:** Python 3.14, DuckDB 2.0 Python UDFs (`create_function(..., type="arrow")`), FastAPI, urllib (kernel side).

**Spec:** `docs/superpowers/specs/2026-12-20-model-functions-in-notebooks-design.md`

## Global Constraints

- Function names: `predict`, `predict_score`, `ai_predict`, `ai_score`, `ai_classify`, `ai_explain`, `ai_query`; return DOUBLE for
  `predict_score` / `ai_score`, VARCHAR for the rest (as `ai_sql.register_duckdb_ai_functions`).
- `ai_query` with an LLM stays SQL-editor only; in a notebook `ai_query` = registered model or the existing "not found ... does not
  call an LLM" error.
- Errors carry the SQL editor's text exactly (`No prediction from '<name>': ...`, `Model '<x>' not found ...`).
- At most 5,000 calls per request; the kernel splits larger vectors.
- The kernel file imports nothing from `web.*` (kernels cannot import the studio's code).
- No "Databricks" in anything shown. Tracked test scripts carry no personal paths or credentials.

## Review Focus

1. A STRUCT with DECIMAL, DATE or TIMESTAMP fields: sent as float / ISO text, scored, no JSON error.
2. One vector naming two different models (a model-name column): each row scored by its own model, values in row order.
3. NULL model or features mixed with real rows: NULL for those rows, the others scored, no call when the whole vector is NULL.
4. An error in one row (missing input) fails the query with the SQL editor's text, not a generic HTTP message.
5. A sandboxed query that is sent to the studio (warehouse tables only) also has the functions there.

---

### Task 1: Studio side: `ai_sql.apply` and the route

**Files:**
- Modify: `web/ai_sql.py`, `web/app.py` (route + sandbox middleware), `web/kernel_api_token.py` (`PATH_PREFIXES`)
- Test: `scratch/test_model_functions_notebooks.py` (new; sections "apply" and "route")

**Interfaces:**
- Produces: `ai_sql.FUNCTIONS: Dict[str, str]` (name -> DuckDB return type), `ai_sql.apply(function: str, calls: List[Tuple[Any, Any]]) -> List[Any]`
  (one value per call, in order; None for a call whose model or features is None; raises `ValueError` for an unknown function,
  `PredictionError` / `ValueError` with the SQL editor's text otherwise).
- Produces: `POST /api/kernel/model-functions` body `{"function": str, "calls": [[model, features], ...]}` -> 200 `{"values": [...]}`,
  400 (unknown function, not a list, > 5,000 calls), 422 `{"detail": <error text>}`.

- [ ] **Step 1: Write the failing test** — `scratch/test_model_functions_notebooks.py`, set up like `scratch/test_honest_predictions.py`
  (throwaway warehouse, `start_runner`, `serving.create_model_version` + joblib file; models `clf` (LogisticRegression on a/b) and
  `reg` (LinearRegression on a/b), plus one demo version from `serving.DEMO_VERSIONS`). Checks:
  - `apply("predict", [("clf", {"a": 11.0, "b": 1.0}), ("clf", {"a": 0.0, "b": 1.0})]) == ["1", "0"]` and equals the scalar
    `predict_scalar` for each row; one `score_model` call for the two rows (wrap `serving.score_model` and count).
  - Mixed models in one call list: `apply("predict_score", [("clf", r1), ("reg", r1), ("clf", r2)])` = the three scalar values, in order.
  - `apply("predict", [("clf", None), (None, r1)]) == [None, None]`, no scoring call.
  - Struct text and JSON text features: `apply("predict", [("clf", "{'a': 11.0, 'b': 1.0}"), ("clf", '{"a": 11.0, "b": 1.0}')]) == ["1", "1"]`.
  - A missing input raises with the same text as `predict_scalar("clf", {"a": 11.0})`.
  - `ai_query` with an unknown name raises the "does not call an LLM" text; `predict_score` on the demo model raises its demo text.
  - Route with an admin session cookie: 200 values; 422 detail = the error text; 400 for `function: "drop_table"`, for 5,001 calls,
    for `calls: "x"`; with a kernel API token (`kernel_api_token.mint("admin")`, `Authorization: Bearer`) 200; the same token on
    `/api/models/clf/score` 401 (unchanged reach); a request from the sandbox's address (`client=(<sandbox peer ip>, …)` as
    `sandbox_client.is_sandbox_peer` accepts, see `scratch/test_sandbox_doors.py`) reaches the route, and is still refused on `/api/catalogs`.
- [ ] **Step 2: Run it, expect FAIL** — `CI_MOUNT_SOURCES=1 ci/run_test.sh model_functions_notebooks` → AttributeError `apply`.
- [ ] **Step 3: Implement** `FUNCTIONS` and `apply` in `web/ai_sql.py`: group the non-None calls by `str(model).strip()`, one
  `score_model(name, {"dataframe_records": [parse_features(f) ...]})` per name, then the per-function picking of the scalar functions
  applied to prediction i; rewrite the seven `*_scalar` functions as `apply(<name>, [(m, f)])[0]` (one code path). Route in `app.py`
  next to `/api/models/{name}/score` (`get_current_user`, `asyncio.to_thread(ai_sql.apply, ...)`); `PATH_PREFIXES += ("/api/kernel/",)`;
  `_sandbox_isolation` lets `/api/kernel/` through (update its docstring and refusal text).
- [ ] **Step 4: Run it, expect PASS**; also `ci/run_test.sh honest_predictions` and `ci/run_test.sh api_auth_gate` pass.
- [ ] **Step 5: Commit** `feat(models): score many SQL model-function calls at once for notebooks`.

### Task 2: The kernel file and local kernels

**Files:**
- Create: `web/kernel_model_functions.py`
- Modify: `web/kernel_launch.py` (startup file `02_dkw_models.py` from env `DKW_KERNEL_MODEL_FUNCTIONS`), `web/kernel_isolation.py`
  (`MODEL_FUNCTIONS` path, passed in the kernelspec env like `HISTORY_HOOK`)
- Test: `scratch/test_model_functions_notebooks.py` (section "kernel"), `scratch/test_kernel_isolation.py` (startup file installed,
  `predict` exists in a real kernel)

**Interfaces:**
- Consumes: the route of Task 1.
- Produces: `register(con) -> None` in `web/kernel_model_functions.py` (Arrow UDFs, the seven names, on a DuckDB connection; `con` may
  be a duckrun connection: use `getattr(con, "con", con)`); module constant `MAX_CALLS = 5000`. Run as a startup file it registers on
  the namespace's `duckrun_conn` when present; names it leaves in the namespace start with `_dkw_mf`.

- [ ] **Step 1: Write the failing test** — section "kernel": start the studio app with uvicorn in a thread on 127.0.0.1 (as
  `scratch/test_llm_off_loop.py` does), write a token from `kernel_api_token.mint("admin")` to `<tmp home>/.dkw_api_token`, set
  `HOME` and `DKW_KERNEL_API_URL`, load the file with `importlib` and `register(duckdb.connect())`. Checks:
  - `SELECT predict('clf', {'a': 11.0, 'b': 1.0})` = `'1'`; `predict_score` = the scalar value (DOUBLE).
  - 5,000 rows from `range(5000)` with a STRUCT column scored, values equal `apply`'s; the route was called
    `ceil(5000 / vector size)` times at most and never 5,000 times (count requests in a wrapper around the route or the server log).
  - A STRUCT `{'a': 11.0::DECIMAL(10,2), 'b': 1.0, 'd': DATE '2026-01-02'}` reaches the studio as JSON (recorded request body: `a`
    a number, `d` the text `2026-01-02`), no serialisation error.
  - A model-name column with `clf` and `reg` mixed gives each row its own model's value.
  - NULL rows give NULL; a pandas DataFrame registered as a view is scored.
  - A missing input fails the query with the SQL editor's text in the DuckDB error.
  - `ai_query('some text', 'x')` fails with the "does not call an LLM" text.
- [ ] **Step 2: Run it, expect FAIL** (file missing).
- [ ] **Step 3: Implement** `web/kernel_model_functions.py` (urllib POST with `Authorization: Bearer <token read per call>`, timeout
  600 s, errors raised as `RuntimeError(<detail>)`; DECIMAL -> float, date / datetime / time -> `isoformat()`; split at `MAX_CALLS`)
  and the startup-file install in `kernel_launch.py` / `kernel_isolation.py`.
- [ ] **Step 4: Run it, expect PASS**; `ci/run_test.sh kernel_isolation` passes with its new checks (it needs
  `DOCKER_NETWORK=datakilnworks_default` here).
- [ ] **Step 5: Commit** `feat(notebooks): model functions in local kernels`.

### Task 3: Sandboxed kernels, docs, CI

**Files:**
- Modify: `sandbox/shim.py` (load `DKW_MODEL_FUNCTIONS` like `_load_mlflow`, `register(_local)`), `sandbox/worker.py` (env
  `DKW_MODEL_FUNCTIONS`, default `/opt/runner/kernel_model_functions.py`), `docker-compose.yml` (mount `./web/kernel_model_functions.py`
  read-only beside `mlflow_shim.py`), `scratch/sandbox_pair.sh` (same mount), `scratch/test_notebook_sandbox.py`, `ci/plan.json`
  (`model_functions_notebooks`), `README.md`, `docs/index.html`, `CLAUDE.md`, `MANUAL_TESTS.md` (hand test after the deploy)
- Test: `scratch/test_notebook_sandbox.py` via `scratch/sandbox_pair.sh`

- [ ] **Step 1: Write the failing test** in `test_notebook_sandbox.py`: a sandboxed kernel runs `%sql SELECT predict('<a demo or real
  model>', {...})` (no table), a query on a DataFrame, and a query on a warehouse table only (sent to the studio); all three give the
  model's value; a missing input gives the SQL editor's text.
- [ ] **Step 2: Run it, expect FAIL** (`scratch/sandbox_pair.sh test_notebook_sandbox`).
- [ ] **Step 3: Implement** the loader, env and mounts; if the warehouse-only case fails, register the functions on the gateway's
  connection (`web/sandbox_gateway.py`) with `ai_sql.register_duckdb_ai_functions`.
- [ ] **Step 4: Run it, expect PASS**; docs updated (README model-functions section, manual's SQL functions part, CLAUDE.md
  "Predictions" bullet: where notebook model functions score); `python3 ci/test_run_local.py` and `ci/run_test.sh ci_services_wiring` pass.
- [ ] **Step 5: Commit** `feat(notebooks): model functions in sandboxed kernels`, push, run the gate.
