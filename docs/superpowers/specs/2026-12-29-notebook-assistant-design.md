# Notebook assistant: Ask AI and Fix with AI (design)

Date: 2026-12-29. Status: approved approach; builder check done; for the user's review.

## Intent

A notebook user describes one step in plain words ("train a LightGBM churn model on warehouse.dbo.customers and register it as
churn_lgbm") and an LLM writes that one cell. The user reads it, changes it if they want, and runs it themselves. When a cell fails,
**Fix with AI** proposes a corrected version of that cell. Why: building and registering a model (and similar Python work) should take a
description and a review, not knowing the pandas / scikit-learn / MLflow calls and this platform's own notebook API by heart. It came up
when the user asked whether Ask Data could train and register a model: it cannot (Ask Data writes SQL only), and an AI that RUNS
Python on its own is not wanted.

## Goals

- **Ask AI** on a notebook: a request in plain words gives ONE new code cell, inserted below the cell it was asked on (or at the end),
  not run.
- **Fix with AI** on a cell whose last run failed: the cell's code and its error text give a corrected version of THAT cell, not run.
- The code fits this platform: `spark.sql(...)`, `%sql`, `display(...)`, `kiln.fs`, the notebook MLflow (`mlflow.sklearn.log_model`,
  no `mlflow.lightgbm.log_model`), the model functions, the libraries in the image; no `pip install`.
- Same LLM choice and rules per user as the SQL copilot.

## Non-goals

- A chat panel, or several cells per request (user decision: one cell at a time).
- Running anything: the assistant never executes a cell, never calls the kernel, never retries on its own.
- Explaining existing code, autocomplete while typing, Markdown cells.
- Any change to what a cell may do when it runs (rights, sandbox, governance stay exactly as for typed code).

## Anti-goals (a failure even if it works)

- The AI runs code, or a cell runs without the user pressing Run.
- Data from cell OUTPUTS reaches the LLM other than the error text on Fix with AI.
- Something that looks like a generated cell when the LLM gave none (no fallback snippet, no template "best guess"): no usable code =
  an error message, as with the SQL copilot and Ask Data.
- A user can tell from the assistant that a table exists that they may not read.

## What the LLM is told (user decision 2026-12-29)

- **Ask AI:** the request; the notebook's **code cells** above the insertion point (their source only, so it reuses variables and imports);
  the tables the user may read with masked sample rows, exactly as the SQL copilot gets them (`genie.extract_schema_context(conn=None,
  can_read=permissions.table_reader(user))`, plus `semantics.block_for`). **Not** any cell output.
- **Fix with AI:** additionally the failing cell's code and its error text (exception name, message and traceback lines, the ones the
  page shows in `nb-error-output`). This is the only output that is sent, and only when the user presses the button.
- With a cloud provider (OpenAI, Gemini, Anthropic) the notebook code goes to that service, as SQL does with the copilot today; with
  Ollama, LM Studio or the Lemonade server (ai_query server) it stays on the network. The UI says which provider / model answered.

## Approaches

1. **A notebook-assistant endpoint in the studio, next to the copilot's** (chosen): its own prompt and answer parsing for Python, the
   copilot's provider choice and rules reused. One LLM call per click, in a worker thread.
2. A "Python mode" in `/api/sql/copilot/generate`: refused; that path expects SQL (prompt, `_sql_from_answer`), mixing them makes both
   worse.
3. The kernel calls the LLM: refused; kernels have no LLM keys or network to them, and a sandboxed kernel must not get either.

## How it works (decided)

**Who and which LLM.** Every signed-in studio user who may open the notebook (`_notebook_user`, the same check as reading the notebook;
`external` and `release_approver` never reach notebooks). Providers exactly as `copilot.providers_for(user)`: detected Ollama / LM Studio
/ cloud keys for everyone, the ai_query server for admins and power users only (`genie.LLM_ROLES`), the same default. No provider = the
message "No LLM is set up for the notebook assistant ..." (the copilot's NO_LLM wording adapted). The page offers the provider / model
dropdown the SQL copilot has (`GET /api/sql/copilot/providers`, same answer).

**Endpoint.** `POST /api/notebooks/assistant` with JSON `{path, mode: "write"|"fix", cell_index, request?, provider?, model?}`:
- The server reads the notebook FILE itself (the user's current saved version, through the same access check as opening it) for the
  earlier code cells; the page sends the cell's id (see the calls below). For `fix` the page also sends the error text it shows (`error: {ename, evalue, traceback: [str]}`),
  capped; the server does not read outputs from the file.
- `write`: code cells with index < `cell_index` (or all when `cell_index` = number of cells), newest first until the context cap.
  `fix`: the cell at `cell_index` (must be a code cell) plus the cells above it, same cap.
- Runs in a worker thread (`asyncio.to_thread`; no blocking network in the event loop), with its own read-only connection for the schema
  context (never the shared one), like the copilot.
- Answer: `{success: true, code, explanation, provider, model}` or `{success: false, error, provider, model}`.

**Prompt.** A system prompt that states: the platform (a local lakehouse, DuckDB engine, SQLFrame `spark`), the notebook API (`spark.sql`,
`spark.table`, `.toPandas()`, `%sql` cells are DuckDB SQL, `display()`, `kiln.fs` on `/Volumes/...`, the notebook MLflow with
`mlflow.start_run`, `log_params`, `log_metric`, `mlflow.sklearn.log_model(sk_model=..., artifact_path="model",
registered_model_name=...)` for scikit-learn, xgboost and lightgbm estimators, the model functions), the libraries present (pandas,
numpy, scikit-learn, xgboost, lightgbm, shap; nothing can be installed), the table list, the notebook's earlier cells, and the rules:
ONE cell; use only listed tables with their full names; train on a DataFrame so the model names its inputs; never print secrets or read
files outside `/Volumes`; answer `{"code": "...", "explanation": "one sentence"}`, or a fenced ```python block. For `fix`: return the WHOLE
corrected cell, keep what is not part of the error.

**Answer handling.** JSON with `code`, else the first fenced `python` / `py` / unlabelled block; nothing = error "the model did not return
code" (never an empty or guessed cell). `<think>...</think>` removed (as `ai_sql.check_answer` does). The code is returned as text only:
the server never parses, imports or runs it. Size cap on the answer (e.g. 64 KB); over = error.

**Limits.** Context caps (the builder picks exact numbers; order of magnitude): earlier cells at most ~12,000 characters (newest first, a
cell is never cut in the middle: whole cells are dropped from the oldest end), error text at most ~4,000 characters (the end of the
traceback kept), request at most 2,000 characters. One LLM call per click; the LLM timeout / max tokens are the copilot's
(`genie.llm_timeout`, `llm_max_tokens`). A per-user rate limit like the app forms' (e.g. 20 calls / minute, 429).

**Page.**
- Each code cell's toolbar gets **Ask AI** (and the row under the last cell gets **+ AI cell**): a small inline box with the request
  text, the provider / model dropdown and *Write cell*; while waiting the box shows that the LLM is working and can be cancelled (the
  page drops the answer; the server call finishes on its own).
- The answer becomes a NEW code cell below (through the normal add-cell path, `addNotebookCell`, so the existing cell-state rules hold),
  with the code in it, a visible **AI-written** mark and the explanation + provider / model under the cell. Not run.
- A cell whose last run failed shows **Fix with AI** in its error block. The answer replaces that cell's text as ONE undoable edit in its
  editor (Ctrl+Z gives the old code back; the plain text area fallback keeps the old text in the box's undo too or shows it for copying),
  marked AI-written, not run, not saved until the user leaves the cell or runs it (the normal save rules).
- The AI-written mark disappears when the user edits the cell or runs it. It is stored in the cell's metadata (`metadata.dkw.ai_written:
  true`, plus provider / model, never the request text or the error) so it survives a reload until then.
- Errors (no LLM, LLM failed, no code in the answer, rate limit) show in the box, no cell is added.

**Audit / logs.** Each call is logged (`localspark.notebook_assistant`: user, mode, provider, model, sizes, success), never the request,
code or error text. No history row (it runs no SQL).

## Calls made after the builder check (mine, 2026-12-29)

- **`%sql` cells.** Ask AI may write a Python cell or a `%sql` cell (whichever the request needs). Fix with AI keeps the kind of the
  failing cell: a `%sql` cell gets SQL back, and its first line `%sql` is put back when the model leaves it out. The answer parser accepts
  a JSON `code` field or a fenced `python`, `py`, `sql` or unlabelled block.
- **Sandbox or local.** One prompt for everyone, written for what works in BOTH: tables only by name (`spark.sql`, `spark.table`,
  `%sql`), files only under `/Volumes` through `kiln.fs` / `spark.read`, writes only `saveAsTable` / `insertInto` or SQL; never a table's
  files directly. A cell that follows it runs for an admin and in the sandbox alike. A user who cannot run notebook code at all
  (`notebook_access.execution_route(user)` is None: a masked user under `GOVERNANCE_NOTEBOOK_EXECUTION=sandbox`, or a role that never runs
  code) gets no assistant: the endpoint refuses with "You cannot run notebook code, so the notebook assistant is off" and the page hides
  the buttons (the route is decided in a worker thread, as for running a cell).
- **Which code Fix fixes, and where the answer lands.** The page sends the failing cell's **id** and its **current editor text** (unsaved
  edits included: it is the user's own text) with the error; the earlier cells come from the saved file. The answer is put on the cell
  with that id when it arrives (as `runNotebookCell` does); a cell deleted meanwhile gets nothing. Ask AI likewise sends the id of the
  cell it was asked on, and the new cell goes below that cell wherever it is by then (or at the end).

## Constraints

- Never runs code; the server never executes or imports the answer.
- No blocking network call in an `async def` route; worker thread, own DuckDB connection.
- No "Databricks" in anything shown; ISO dates; every value in the page through `x-text` / Monaco (never `x-html` for LLM text).
- The SQL copilot and Ask Data keep their behaviour.
- New route needs a session (not in `_PUBLIC_API`).

## Left to the builder

- Exact caps, the rate-limit numbers, the wording of the box and messages, how the provider dropdown is shared with the SQL copilot's.
- Whether `write` / `fix` are one route with a mode or two routes.
- The test split: a fake OpenAI-compatible LLM as in `scratch/test_copilot_llm.py` (record what it receives: no outputs, only readable
  tables, the error text only for fix), and a browser test on a throwaway studio (Ask AI adds an unrun AI-written cell; Fix with AI replaces
  the failing cell's text, Ctrl+Z restores it; Monaco blocked = text-area fallback; zero CSP violations).
