# Vector search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Search a text column by meaning: per-column indexes built from a local embedding model, `vector_search(...)` in the SQL
editor, and matching rows for Ask Data's prompt, all under the caller's governance.

**Architecture:** `web/vector_index.py` owns the index definitions (`.metadata/vector.db`) and the vectors (one Parquet file per index in
`.metadata/vector_index/`, rows `(h = sha256 of the text, v = list<float>)`), builds and refreshes them as the owner. `web/vector_search_sql.py`
expands `vector_search(...)` at the top of `enforce.govern` (SQL editor and Ask Data's lookup only): it runs the caller's governed
`SELECT DISTINCT sha256(col)` on its own read-only connection, ranks those hashes in Python (numpy cosine) against the index, and replaces
the call with an ordinary subquery over the table (`WHERE sha256(col) IN (...)`, a `CASE` score), which the rest of governance treats as a
plain read. The SQL that reaches governance and the engine never names the index file.

**Tech Stack:** FastAPI, DuckDB, pyarrow, numpy, sqlglot, Alpine.js.

**Spec:** `docs/superpowers/specs/2026-12-27-vector-search-design.md`

## Global Constraints

- Embeddings: `POST <local_openai_base_url>/embeddings` (OpenAI format), address through `llm_settings.check_local_base_url`, API key from
  the same settings, `trust_env=False`, no redirects; models only from the new allowlist `embedding_models`.
- Limits (env, read per call): `VECTOR_INDEX_MAX_ROWS` 250000 distinct texts, `VECTOR_TEXT_MAX_CHARS` 8000, `VECTOR_EMBED_BATCH` 64,
  `VECTOR_SEARCH_MAX_K` 100 (default k 10); Ask Data at most 3 indexes, 5 rows each, other columns at most 4, values cut to 300 characters.
- `vector_search` works only for govern clients `sql_editor` and `ask_data_lookup`; every other client gets
  `vector_search works only in the SQL editor` (blocked, `blocked_by_policy=False`).
- Refusals: masked column for the caller (`vector_search cannot search a masked column`), unreadable table (the normal refusal), non-literal
  arguments, unknown index, index not searchable, model no longer allowed, server down. Never a word-matching fallback.
- No blocking network or file work on the event loop (`asyncio.to_thread`); the shared duckrun connection never in a worker thread.
- Index errors stored as error class + fixed text, never a value from the table.
- Counts and last error shown only under the quality checks' `show_values` rule.
- No "Databricks" in anything shown.

## Review Focus

1. A caller with a row filter: hidden rows never appear AND never change the ranking (a hidden row with the best match must not push a
   visible one out of the top k).
2. A column masked for the caller is refused; a mask that starts to apply to the OWNER after creation sends the index to ERROR, not
   searchable.
3. Any path but the SQL editor (dashboard query, sandbox door, Postgres gateway, job SQL, Ask Data's generated SQL) refuses `vector_search`.
4. Refresh embeds only texts not yet indexed (counted at the fake server) and drops texts no longer present.
5. Model server down or the model removed from the allowlist: a clear error, no rows.

---

### Task 1: Indexes: settings, embedding client, store, build and refresh, routes

**Files:**
- Create: `web/vector_index.py`, `scratch/test_vector_search.py`, `scratch/_fake_embeddings.py` (deterministic server: bag-of-words over a
  fixed vocabulary, counts the texts it embedded, can be told to fail)
- Modify: `web/llm_settings.py` (`embedding_models` default `[]`, cleaned like `ai_query_models`, in the masked view and save), `web/ai_llm.py`
  (`embed`), `web/app.py` (routes, loop in `startup_event`, `_purge_dropped_table` + catalog deletion call `vector_index.purge`),
  `web/init.py` (`_database_steps` gets `vector_index.init_db`), `web/governance/ALLOWLIST.md`, `ci/plan.json` (`{"name": "vector_search", "extras": ""}`)

**Interfaces:**
- Produces: `ai_llm.embed(model: str, texts: List[str], timeout: float = 120) -> List[List[float]]` (raises `AiQueryError`);
  `vector_index.init_db()`, `create(user, ref: str, column: str, model: str) -> dict`, `delete(user, index_id)`, `rebuild(user, index_id)`,
  `list_for(user, ref) -> List[dict]`, `get(index_id) -> dict|None`, `find(ref, column) -> dict|None`, `load_vectors(index_id) -> (hashes: List[str], matrix: numpy.ndarray float32, normalised)`,
  `refresh_tick()`, `refresh_loop()`, `purge(catalog, schema=None, table=None)`, `IndexError_` (user-safe message).
  Index dict: `id, catalog, schema, table, column, model, dim, owner, state (building|ready|refreshing|error|stale), searchable (bool), texts, delta_version, gov_state, built_at, refreshed_at, error, progress`.
  Routes: `GET /api/vector-indexes/{catalog}/{schema}/{table}`, `POST` same (`{column, model}`), `DELETE /api/vector-indexes/{id}`,
  `POST /api/vector-indexes/{id}/rebuild`, `GET /api/vector-indexes/models` (signed in: the allowlist).

- [ ] **Step 1: Write the failing test** `scratch/test_vector_search.py` part 1 (throwaway warehouse like `test_quality_checks.py`, the fake
  server on 127.0.0.1, settings `local_openai_base_url` = it, `embedding_models` = `["fake-embed"]`; a Delta table `warehouse.dbo.tickets(id, body, region)` with 6 rows, two with the same body):
  - `ai_llm.embed` returns one vector per text; a model not in the allowlist raises; a redirect / HTTP 500 / down server raise.
  - create as admin → state `ready`, `texts == 5` (distinct, NULL/empty skipped), fake server counted 5.
  - a plain user cannot create (403 on the route); `list_for` hides `texts` / `error` from a row-filtered reader, shows them to admin.
  - append 2 rows (one new text) → `refresh_tick()` → fake counted +1 only; delete a row whose text is unique → its hash gone.
  - owner's governance change: a mask on `body` for the owner's role → `refresh_tick()` → state `error`, `searchable` False.
  - cap: `VECTOR_INDEX_MAX_ROWS=3` → create ends in `error`, nothing searchable.
  - server failing during a refresh of a ready index → state `error` with `searchable` True (previous index kept).
  - dropping the table (`_purge_dropped_table`) removes the definition and the file.
- [ ] **Step 2: Run it, see it fail** — `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh vector_search` → import error.
- [ ] **Step 3: Implement** `ai_llm.embed` (own answer cap 64 MB, `data[i].embedding` by `index`, all vectors same length), the settings
  field, `web/vector_index.py`: build in a worker thread on a fresh read-only duckrun connection: `SELECT DISTINCT "col"` governed as the
  owner (`gateway.govern_sql(..., client="vector_index")`, owner re-resolved like `quality._owner_account`; masked for the owner = refuse at
  create, ERROR on refresh), embed only hashes missing from the current file, write a new Parquet file `<id>.parquet.tmp` → rename; the
  gov_state = sha256 of (`store.get_version()`, owner role, groups, attributes, grants); `refresh_tick` compares Delta version (delta-rs
  `DeltaTable(path).version()`) and gov_state. Routes in app.py next to the quality routes; `refresh_loop` every 30 s via `asyncio.to_thread(refresh_tick)`.
- [ ] **Step 4: Run it, see it pass** — same command → `ALL PASS`; also `python3 scratch/test_governance_coverage.py` → passed; `ci/run_test.sh init` passes.
- [ ] **Step 5: Commit** `feat(vector-search): search indexes on text columns` and push.

### Task 2: `vector_search` in SQL

**Files:**
- Create: `web/vector_search_sql.py`
- Modify: `web/governance/enforce.py` (`govern`: expand step after time travel), `web/app.py` (nothing else if the editor passes
  `client="sql_editor"` already: check), `scratch/test_vector_search.py` (part 2)

**Interfaces:**
- Consumes: `vector_index.find`, `load_vectors`, `ai_llm.embed`.
- Produces: `vector_search_sql.mentions(sql) -> bool`; `expand(sql, principal, client: str, default_catalog: str) -> str` (raises
  `VectorSearchError`); `search(user, ref, column, text, k) -> {"columns", "rows"}` (governed, for Ask Data).

- [ ] **Step 1: Write the failing test** (part 2, same fixtures): as admin through `app.run_sql_as` (client SQL_EDITOR)
  `SELECT id, score FROM vector_search('warehouse.dbo.tickets', 'body', 'late parcel delivery', 3)` → 3 rows, best first, scores descending;
  a user with a row filter `region = 'EU'` → only EU rows AND the top EU row present even when a hidden row matches better (fixture: the best
  match is a non-EU row); a user with `body` masked → refused with the masked-column text; `client="dashboard"` and the sandbox door
  (`client="notebook_sandbox"`) and `client="pg_wire"` → refused "works only in the SQL editor"; non-literal k, unknown column, k > 100,
  server down, model removed from the allowlist → plain errors (`governance_blocked` false); history keeps the user's text.
- [ ] **Step 2: Run it, see it fail.**
- [ ] **Step 3: Implement.** Detection with sqlglot (any case / quoting; unparsable text naming `vector_search` = treat as mentioned). Expansion:
  caller's mask check on the column (`policies.masks_for_table`), then `SELECT DISTINCT sha256(CAST("col" AS VARCHAR)) AS h FROM <ref>` run
  through `enforce.rewrite_for_principal` as the caller on a fresh read-only connection (worker thread), intersect with the index hashes,
  numpy cosine with the embedded query, top k hashes → replace the call node with
  `(SELECT t.*, CASE sha256(CAST(t."col" AS VARCHAR)) WHEN '<h>' THEN <score> ... END AS score FROM <ref> t WHERE sha256(CAST(t."col" AS VARCHAR)) IN (...) ORDER BY score DESC LIMIT k) AS <alias or vector_search>`;
  no match = a subquery returning no rows with the table's columns. The result then goes through the normal governance below.
- [ ] **Step 4: Run it, see it pass**, plus `ci/run_test.sh sql_time_travel` and `governance_phase1` (the govern step did not break them).
- [ ] **Step 5: Commit** `feat(vector-search): vector_search in the SQL editor` and push.

### Task 3: Ask Data, screens, docs

**Files:**
- Modify: `web/genie.py` (lookup block after `semantics.block_for`), `web/templates/index.html` (table tab *Search index*, AI settings
  field + Test), `web/app.py` (`POST /api/vector-indexes/test-model` admin: embeds "hello", returns the dimension), docs (README, `docs/index.html`,
  CLAUDE.md, FEATURE_COMPARISON.md line "Vector search", roadmap item 10), `ci/plan.json` (`{"name": "vector_search_ui"}`)
- Create: `scratch/verify_vector_search_ui.py` (throwaway studio `vsui` on 8154, the fake server inside the container)

- [ ] **Step 1: Write the failing tests:** part 3 of `test_vector_search.py`: Ask Data's prompt (recorded by a fake chat server) holds the
  "Rows that match the question" block with the matching row's text for admin; for a masked user it holds no block for that column; a
  failing lookup adds nothing and the answer still comes. The browser test: create an index on the tab (testids `tab-vector`,
  `vector-panel`, `vector-column`, `vector-model`, `vector-create`, `vector-state`), wait for `ready`, run a `vector_search` in the editor and
  see the best row first; the AI settings field `embedding-models` + `embedding-test` shows a dimension; light/dark contrast ≥ 4.5; no page errors.
- [ ] **Step 2: Run them, see them fail.**
- [ ] **Step 3: Implement** the Ask Data block (`vector_search_sql.search` as the asker, in the existing worker thread, warning logged on
  failure), the tab (follow the Quality tab: `activeCatalogTab === 'vector'`, `loadVectorIndexes`, polling while `building`/`refreshing`),
  the settings field, the docs.
- [ ] **Step 4: Run them, see them pass**, plus `verify_csp_ui.py` (the new tab visited without violations) and `ci/test_run_local.py`.
- [ ] **Step 5: Commit** `feat(ui): search indexes on the table page, Ask Data finds matching rows` and push.
