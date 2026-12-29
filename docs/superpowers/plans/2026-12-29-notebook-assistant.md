# Notebook Assistant Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In a notebook, *Ask AI* turns a request in plain words into ONE new, unrun code cell, and *Fix with AI* turns a failed cell plus its error into a corrected version of that cell, using the SQL copilot's LLMs and rules.

**Architecture:** A new module `web/notebook_assistant.py` builds the prompt (request, earlier code cells from the saved file, the readable tables with masked samples, the error for a fix), calls the provider the copilot would use, and returns code as text; the route `POST /api/notebooks/assistant` in `web/app.py` runs it in a worker thread. The notebook runner gives the page each cell's `id` and its AI mark (`metadata.dkw`), and keeps the mark only while the cell's text is the AI's. The page adds the buttons, puts the answer in a new cell (Ask AI) or into the cell's editor as one undoable edit (Fix with AI).

**Tech Stack:** FastAPI, nbformat, the copilot's provider calls (`web/genie.py` call_*, `web/ai_llm.chat`), Alpine.js + Monaco in `web/templates/index.html`, Playwright.

**Spec:** `docs/superpowers/specs/2026-12-29-notebook-assistant-design.md`

## Global Constraints

- Never runs code: the server never executes, imports or parses the answer as code; the page never runs the cell.
- The LLM gets: the request; code cells' SOURCE above the target cell (saved file); `genie.extract_schema_context(conn=None, can_read=permissions.table_reader(user))` + `semantics.block_for`; for fix also the failing cell's current editor text and its error (`ename`, `evalue`, `traceback`). Never any other output.
- Providers = `copilot.providers_for(user)` (ai_query server only for `genie.LLM_ROLES`); no provider = `"No LLM is set up for the notebook assistant. An administrator can set up the local server under Settings > LLM (for administrators and power users) or an Ollama / LM Studio server."`
- A user without a notebook route (`notebook_access.execution_route(user)` is None) gets 403 `"You cannot run notebook code, so the notebook assistant is off"`; the page hides the buttons when `notebookExecutionAllowed` is false.
- No usable code in the answer = `success: false`, error `"the model did not return code"`; never an empty or template cell.
- Caps: request 2,000 characters (400 above), earlier cells 12,000 characters (whole cells, oldest dropped first), error text 4,000 characters (the END of the traceback kept), answer 64 KB (over = error `"the answer is too long"`); 20 calls a minute per user (429).
- Log line per call on logger `localspark.notebook_assistant`: user, mode, provider, model, characters sent, success; never request, code or error text.
- Blocking network calls only in a worker thread; the schema context opens its own read-only connection (`conn=None`), never `get_duckrun_conn()`.
- No "Databricks" in anything shown; LLM text only through `x-text` / Monaco, never `x-html`.

## Review Focus

- A `%sql` cell that fails: Fix returns SQL and the cell still starts with `%sql` (the model often answers a ```sql block without it).
- Cells added or deleted while the LLM answers: the answer lands on the cell with the sent id, or nowhere.
- A model that "thinks" (`<think>...</think>`) or wraps the JSON in prose: the code is still found, the thinking never lands in the cell.
- A notebook whose cells have no `id` (an old file): Ask AI and Fix with AI still work (the runner gives them ids on read).
- The AI mark: it survives a reload while the text is unchanged, and disappears after an edit or a run.

---

### Task 1: The assistant module and route

**Files:**
- Create: `web/notebook_assistant.py`
- Modify: `web/app.py` (payload model + route next to `/api/notebooks/access`)
- Test: `scratch/test_notebook_assistant.py` (new; add `{"name": "notebook_assistant"}` to `ci/plan.json`)

**Interfaces:**
- Produces: `generate(user: dict, path: str, mode: str, cell_id: str | None, request: str = "", source: str | None = None, error: dict | None = None, provider: str | None = None, model: str | None = None) -> dict` returning `{"success": True, "code", "explanation", "provider", "model", "cell_id"}` or `{"success": False, "error", "provider", "model"}`; `parse_answer(text: str, sql_cell: bool) -> dict` (`{"code", "explanation"}`, ValueError `"the model did not return code"`).
- Route `POST /api/notebooks/assistant` body `{path, mode: "write"|"fix", cell_id?, request?, source?, error?: {ename, evalue, traceback: [str]}, provider?, model?}`; `_notebook_user(request, path, execute=True)` (write access + route; 403 text from Global Constraints when the route is None); `asyncio.to_thread(notebook_assistant.generate, ...)`.

- [ ] **Step 1: Write the failing tests** in `scratch/test_notebook_assistant.py` (the setup of `scratch/test_copilot_llm.py`: throwaway warehouse with tables `orders` readable and `secret_t` in a catalog `priv` the plain user cannot read, a `Fake` OpenAI-compatible server recording every POST, the ai_query server set to it, TestClient with sessions):
  - `write_inserts_code`: admin, notebook with cells `[code "import pandas as pd", markdown "# notes", code "df = 1" with an output "SECRET_OUTPUT_123"]`, fake answers `{"code": "print(df)", "explanation": "x"}`; answer success, code `print(df)`; the recorded prompt contains `import pandas as pd` and `df = 1` and `warehouse.dbo.orders`, and does NOT contain `SECRET_OUTPUT_123` nor `# notes`.
  - `write_only_cells_above`: `cell_id` of cell 1 → the prompt has no `df = 1`.
  - `fix_sends_error_and_editor_text`: mode fix on cell 3 with `source="df = 2"` and `error={"ename": "NameError", "evalue": "name 'x' is not defined", "traceback": ["line A", "line B"]}` → the prompt has `df = 2`, `NameError`, `line B`, not the saved `df = 1`.
  - `fix_sql_cell_keeps_magic`: fix on a cell whose source starts with `%sql`, fake answers "```sql\nSELECT 1\n```" → code `"%sql\nSELECT 1"`.
  - `parse_answer`: JSON `code`; a ```python block inside prose; a `<think>` block before the JSON (removed); no code → ValueError with the exact text; an answer over 64 KB → `"the answer is too long"`.
  - `plain_user_tables`: as user `bob` (role user, cannot read `priv`), the prompt has no `secret_t`; and `bob` is offered no `local` provider (providers_for) and asking for it fails with the copilot's local-server text.
  - `no_route_refused`: a user whose `execution_route` is None (`release_approver` or masked under `GOVERNANCE_NOTEBOOK_EXECUTION=sandbox`) gets 403 with the exact text.
  - `no_llm`: no provider configured → success false with the exact NO_LLM text; fake returns prose without code → `"the model did not return code"`; fake returns HTTP 500 → success false.
  - `caps`: a 2,001-character request → 400; 30 earlier cells of 1,000 characters → the prompt holds only the newest that fit 12,000 and never half a cell; a 10,000-character traceback → only its last 4,000 characters are sent.
  - `rate_limit`: the 21st call within a minute → 429.
  - `unknown_cell`: a `cell_id` not in the file → 409 `"the cell is no longer in the notebook"`.
  - `log_has_no_text`: capture `localspark.notebook_assistant`; the line names mode/provider/model and contains none of the request, code or error text.
- [ ] **Step 2: Run, verify it fails:** `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh notebook_assistant`. Expected: FAIL (no module / 404).
- [ ] **Step 3: Implement** `web/notebook_assistant.py` and the route. Provider dispatch exactly as `copilot.generate_copilot_sql` (local → `ai_llm.chat(model, text, ai_llm.new_budget(), system=...)`, else `genie.call_ollama/lmstudio/openai/gemini/anthropic`); for providers whose helper parses JSON, pass the raw text through `parse_answer`. The system prompt states the platform facts of the spec's "Prompt" and "Sandbox or local" sections (tables by name only, files under `/Volumes` through `kiln.fs` / `spark.read`, writes `saveAsTable` / `insertInto` or SQL, `mlflow.sklearn.log_model(sk_model=..., artifact_path="model", registered_model_name=...)` for scikit-learn / xgboost / lightgbm, libraries pandas numpy scikit-learn xgboost lightgbm shap, no `pip install`, train on a DataFrame so the model names its inputs, one cell, the answer format). Cells are read with `nbformat` from `workspace.get_safe_path(path)` (ids normalised as in Task 2). Rate limit: in-memory per username, 20 in a rolling 60 s.
- [ ] **Step 4: Run, verify it passes,** plus `ci/run_test.sh copilot_llm` and `python3 scratch/test_governance_coverage.py`. Expected: all pass (the module runs no SQL itself; `extract_schema_context` is already governed).
- [ ] **Step 5: Commit** `feat(notebook-assistant): Ask AI and Fix with AI on the server`.

### Task 2: Cell ids and the AI mark in the notebook runner

**Files:**
- Modify: `web/notebook_runner.py` (`_parse_cell_for_ui`, `save_cell_source`, `execute_single_cell`'s source save), `web/app.py` (`NotebookCellSavePayload.ai`)
- Test: `scratch/test_notebook_cell_writes.py` (new section)

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: every cell in the page data has `"id": str` and `"ai": {"provider", "model"} | None`; `save_cell_source(path, cell_index, source, ai: dict | None = None)`: with `ai` sets `metadata["dkw"] = {"ai_written": True, "provider", "model"}`, without it removes `metadata["dkw"]["ai_written"]` (and an empty `dkw`); `POST /api/workspace/notebook/cell/save` accepts optional `ai: {provider: str, model: str}` (strings, 100 characters each, else 422). A cell run removes the mark. A file whose cells lack ids gets them on read (`nbformat.validator.normalize` or assigning `uuid4().hex[:8]`), written back with the next save.

- [ ] **Step 1: Write the failing tests:** `ui_cells_have_ids` (an old notebook without ids → every cell has a non-empty unique `id`, stable across two reads after one save); `ai_mark_set_and_kept` (save with `ai` → the next read has `ai == {"provider": "local", "model": "m"}`); `ai_mark_cleared_by_save_without_it`; `ai_mark_cleared_by_run` (run the cell through `execute_single_cell` with a local kernel → `ai` is None); `ai_field_checked` (route: `ai: {"provider": 5}` → 422).
- [ ] **Step 2: Run, verify it fails:** `ci/run_test.sh notebook_cell_writes`. Expected: the new checks FAIL.
- [ ] **Step 3: Implement** as in Interfaces.
- [ ] **Step 4: Run, verify it passes,** plus `ci/run_test.sh notebook_assistant`. Expected: pass.
- [ ] **Step 5: Commit** `feat(notebook-assistant): cell ids and the AI-written mark`.

### Task 3: The page, its browser test, docs

**Files:**
- Modify: `web/templates/index.html` (cell toolbar, end row, error block, state `nbAi`)
- Create: `scratch/verify_notebook_assistant_ui.py` (throwaway studio `naui` on port 8158, fake LLM inside the container on 127.0.0.1:8899 as `verify_copilot_llm_ui.py` does; add `{"name": "notebook_assistant_ui", "ui": true}` to `ci/plan.json` the way the other UI entries are written)
- Modify docs: `docs/index.html` (notebooks section: Ask AI / Fix with AI, what is sent, who), `README.md`, `FEATURE_COMPARISON.md` (a row "AI assistant in notebooks" next to "SQL assistant in the editor"), `CLAUDE.md` (a bullet), `scratch/verify_csp_ui.py` if it needs the new box opened.

**Interfaces:**
- Consumes: Task 1's route and answer; Task 2's `id` / `ai` on cells and `cell/save` with `ai`; `GET /api/sql/copilot/providers`.
- Produces: test ids `nb-ai-ask` (toolbar button), `nb-ai-add` (end row), `nb-ai-box`, `nb-ai-request`, `nb-ai-provider`, `nb-ai-write`, `nb-ai-cancel`, `nb-ai-error`, `nb-ai-mark` (on an AI-written cell), `nb-ai-note` (explanation + provider / model), `nb-ai-fix` (in `nb-error-output`).

- [ ] **Step 1: Write the browser test** with these checks: as admin, *Ask AI* on cell 1 → a NEW cell right below cell 1 with the fake's code, `nb-ai-mark` visible, nothing ran (no output, execution count empty); reload → the mark is still there; typing in the cell → the mark disappears after leaving the cell; a cell that fails (`1/0`) → `nb-ai-fix` → the cell's text is the fake's fix, not run, Ctrl+Z restores `1/0`; a cell added while the fake waits (fake answers after 3 s) → the answer still lands below the original cell; fake answers prose → `nb-ai-error` shows `the model did not return code` and no cell is added; a plain user under the default mode (`admin_local`, sandbox absent in this throwaway studio) has no route → no `nb-ai-ask` / `nb-ai-add` / `nb-ai-fix`; Monaco blocked (route `**/cdnjs.cloudflare.com/**` aborted) → Ask AI still adds the cell into the text area; zero CSP violations (as `verify_csp_ui.py` counts them).
- [ ] **Step 2: Run, verify it fails:** `timeout 900 env DOCKER_NETWORK=datakilnworks_default /usr/bin/python3 scratch/verify_notebook_assistant_ui.py`. Expected: FAIL (no `nb-ai-ask`).
- [ ] **Step 3: Implement the page.** State `nbAi = {open, cellId, mode, request, provider, model, busy, error, seq}`; the providers list loaded once from `/api/sql/copilot/providers`. *Write cell*: POST with the cell id; on success find the cell's CURRENT position by id, `addNotebookCell(thatIndex, 'code')`, put the code into the new cell, save it with `ai`, and set `cell.ai = {provider, model, source: code}` on it. *Fix with AI*: POST with the cell's id, its current editor text and its last error output; on success, if the cell with that id still exists, replace its text as ONE edit (`editor.executeEdits` with a full-range edit, `pushUndoStop` before and after; the text area: `setRangeText` + an input event), set `cell.ai`. `saveNotebookCell` sends `ai` only while `cell.source === cell.ai.source`, else clears `cell.ai`. An answer is dropped when `nbAi.seq` moved (Cancel, a newer request) or the session epoch changed (`authEpoch`, as the other loads). Buttons only when `notebookExecutionAllowed`.
- [ ] **Step 4: Run, verify it passes,** plus `verify_notebook_editor_ui.py`, `verify_notebook_restart_ui.py` and `verify_csp_ui.py` (same command style). Expected: all pass.
- [ ] **Step 5: Docs** as listed (what is sent and to whom: with a cloud provider the notebook code goes to that service; outputs never, the error text only on Fix). `python3 scratch/test_iso_dates.py` passes; `grep -c Databricks` finds nothing new in shown text.
- [ ] **Step 6: Commit** `feat(notebook-assistant): Ask AI and Fix with AI in the notebook editor`.

## Closing checks

- `python3 scratch/test_governance_coverage.py` and `python3 ci/test_run_local.py` pass (a new UI test port and container name must be found by it).
- `ci/run_test.sh copilot_llm`, `notebook_cell_writes`, `notebook_assistant` pass.
