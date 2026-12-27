# Vector search — design

Roadmap item 10 (`proposals/feature-roadmap-2026-12.md`, section 3.10). Approved in conversation on 2026-12-27.

## Intent

Search a text column by meaning instead of by exact words: "customers complaining about late deliveries" finds rows that say
"parcel arrived a week after the promised date". Two users of it:

- **People writing SQL**: a table function `vector_search(...)` returning the closest rows with a score.
- **Ask Data**: before writing SQL it looks up rows that match the question in the indexed columns, so the model sees real examples of the
  wording in the data.

The point is to make Ask Data and the text AI functions useful on free-text columns (comments, tickets, descriptions) where nobody knows
the exact words.

## Goals

- A **search index** per (table, text column), set up on the table's page, built in the background, kept up to date after the table
  changes, only new and changed texts embedded again.
- `vector_search('catalog.schema.table', 'column', 'search text', k)` in the SQL editor: the table's rows plus `score`, best first.
- Ask Data uses the indexes of tables the asker may read.
- **Governance is exact**: a result is what the caller would get from `SELECT * FROM <table>` (their masks, their row filters), ranked.
  Nothing about rows the caller cannot see influences the answer.

## Non-goals (this version)

- Files in volumes (PDF, Word, text): needs text extraction and chunking; later.
- Notebooks (local or sandboxed kernels): later, through the studio door the sandbox uses (`/api/kernel/sql`-style).
- Approximate (HNSW) indexes: search is exact, which is fine up to the row cap.
- Indexes on tables in an S3 / remote mount: local catalogs only (the change detection reads the Delta version locally).
- Hybrid keyword + vector ranking, re-ranking models.

## Anti-goals

- **No fallback to word matching** when the model server is down or no embedding model is set: the call fails with a clear message
  (same rule as the copilot and ai_query: never an invented answer).
- **No leak through ranking**: a column masked for the caller cannot be searched (its meaning would leak through the order of the
  results); rows a row filter hides never take part in the ranking.
- **No embedding vectors reachable by users or kernels**: vectors can be turned back into approximate text, so the index lives in the
  root-only metadata area, never in a Delta table in the catalog, and never in a query result.

## Constraints

- The embedding model runs on the same local model server as ai_query (`local_openai_base_url`, its address checks, its API key, no
  proxy, no redirects). Allowed models: a new setting `embedding_models` (allowlist, like `ai_query_models`), edited in Platform Settings
  next to the ai_query models. OpenAI-compatible `POST <base>/embeddings`.
- Every query of the source table goes through the gateway (`govern_sql`), as the caller (search) or the index owner (build).
- No blocking network I/O on the event loop: index builds and query embeddings run in worker threads (CLAUDE.md rule).
- New SQLite / DuckDB sites go in `web/governance/ALLOWLIST.md` with a reason.
- Nothing in the UI or docs says "Databricks".

## Approaches considered

1. **Index as a Delta table next to the source** (the roadmap's first sketch). Simple to query and back up, but the vectors become a
   catalog table that grants, kernels and the Postgres gateway can reach. Rejected for the anti-goal above.
2. **Index in the metadata area, keyed by a hash of the text** (chosen). One file per index under `.metadata/vector_index/`, rows
   `(text_sha256, vector)`. No primary key is needed in the source table: the search joins the caller's governed view of the table to the
   index on `sha256(column)`, so masks and row filters apply by construction and only visible rows are ranked. Incremental refresh embeds
   only texts whose hash is not yet in the index and drops hashes no longer present. Identical texts are embedded once.
3. **Index keyed by a user-chosen key column**. Needs a unique column the user must pick and keep unique; updates in place are cheaper,
   but most tables here (ingested files, streams) have no reliable key. Rejected: option 2 gives the same results with no setup.

Search is exact (cosine similarity over every visible row with `array_cosine_similarity` from DuckDB's `vss` extension); an HNSW index
does not fit the "only visible rows take part" rule without filtering after the fact.

## The design

### Setting up an index (table page, tab *Search index*)

- Visible to everyone who can read the table: lists the table's indexes (column, model, state, last refresh). The counts (texts indexed,
  build progress) and the last error are shown only to catalog managers and to readers with no mask and no row filter on the table
  (the quality checks' `show_values` rule): the counts are taken over the owner's view. *(Designer's call, from the builder check.)*
- Create / delete / rebuild: whoever may manage the table's catalog (`can_user_manage_catalog`). Fields: the text column (VARCHAR
  columns only), the embedding model (dropdown of `embedding_models`). One index per (table, column).
- The **index owner** is whoever created it (or last rebuilt it). Building and refreshing read the column AS THE OWNER through the
  gateway; the owner's account is resolved again at every refresh (no active admin / power_user / user account = state ERROR). If the
  column is masked for the owner, creating the index is refused. If a row filter applies to the owner, only the owner's visible rows are
  indexed (the tab says so); other users then simply find fewer rows.
- Building: background worker thread, progress shown (texts embedded / total distinct texts), batches of `VECTOR_EMBED_BATCH` (default
  64) texts per call, empty and NULL texts skipped, texts longer than `VECTOR_TEXT_MAX_CHARS` (default 8,000) cut to that length before
  embedding.
- Cap: `VECTOR_INDEX_MAX_ROWS` distinct texts per index (default 250,000); above it the build stops with state ERROR and says why
  (nothing partial is searchable).
- **Refresh after changes**: a background loop (started in `startup_event`, every 30 s) compares each index's recorded Delta version of
  its table AND the owner's governance state (governance version plus a hash of the owner's role, groups, attributes and grants, like the
  portal's `audience_state_hash`) with the current ones; when either moved, it refreshes incrementally (a wider row filter for the owner
  adds the newly visible texts). *(Designer's call, from the builder check.)* If the owner can no longer read the table, or the column is
  now masked for the owner, the index goes to ERROR and is **not searchable** until someone who may manage the catalog rebuilds it
  (rebuilding makes them the owner); other refresh failures keep the previous index searchable. A refresh that fails keeps the previous index searchable and
  records the error. A table dropped (`_purge_dropped_table`) or a catalog deleted removes its indexes.
- States: `building`, `ready`, `refreshing` (still searchable), `error` (searchable if a previous build completed, with the error shown),
  `stale` (the model's dimension changed: rebuild needed, not searchable).

### Storage

- `.metadata/vector_index/<index id>.duckdb` (root-only like the rest of `.metadata`, never below a catalog folder): table
  `vectors(h VARCHAR PRIMARY KEY, v FLOAT[<dim>])`, plus the index's definition in a small `vector_indexes` table in
  `.metadata/vector.db` (SQLite): id, catalog, schema, table, column, model, dimension, owner, state, rows, delta version, timestamps,
  last error (error class + a fixed text, never a value from the table).
- Written as a new file and renamed into place on each (re)build, so a search never sees half an index.

### Searching in SQL

`vector_search('catalog.schema.table', 'column', 'search text' [, k])`, k default 10, at most `VECTOR_SEARCH_MAX_K` (100). Arguments
must be literals.

- Expanded at the top of `enforce.govern` like time travel (a new module `web/vector_search_sql.py`, step next to
  `time_travel_sql.expand`), into a subquery over the source table joined to the index, so the rest of governance (rights, masks, row
  filters, scan pins) treats it as a read of that table:

  ```sql
  (SELECT t.*, array_cosine_similarity(i.v, [<query vector>]::FLOAT[<dim>]) AS score
     FROM catalog.schema.table t JOIN <index relation> i ON sha256(t."column") = i.h
     ORDER BY score DESC LIMIT k)
  ```
- The query text is embedded at expansion time (worker thread), with the index's own model; a model not in `embedding_models` any more,
  an unreachable server or a wrong dimension = the statement fails with a plain message (like `TimeTravelError`: `blocked`,
  `blocked_by_policy=False`).
- Refused: an unknown index, a column masked for the caller (`vector_search cannot search a masked column`), a table the caller cannot
  read (the normal refusal), a non-literal argument, an index not yet built.
- **The index relation is reserved**: user text that names it (or `.metadata/vector_index`) is refused, like `ai_query_llm`; only the
  expansion may produce it. It runs on the studio's own cursor (never a compute node or Ray actor), like ai_query statements.
- **Where it works (user decision 2026-12-27): the SQL editor and Ask Data's lookup only.** The expansion is NOT unconditional in
  `govern`: it runs only for the SQL editor's statement path (`execute_sql` / `run_sql_as` with the editor client) and for Ask Data's
  internal lookup. Every other governed caller (dashboards and dashboard apps, alerts, jobs, quality checks, HTML apps, the sandbox and
  kernel doors, the Postgres gateway, the portal build and portal apps, Ask Data's generated SQL) refuses a statement containing
  `vector_search` with "vector_search works only in the SQL editor". Ask Data is not told the function exists; its own SQL is refused like
  the other paths. So no result cache keyed by governed SQL ever holds a search.
- Who may search: anyone who may read the table, from the SQL editor (and Ask Data's lookup). Only the search text goes to the model server.
  Builder's call how the reserved relation is made readable to the cursor (an attached read-only database, a registered Arrow
  relation, ...), as long as user SQL cannot name it.
- History keeps the user's text; results are a normal grid with a `score` column.

### Ask Data

- After choosing the tables for its prompt (`extract_schema_context(can_read=)`), for each indexed column among them (at most 3 indexes),
  it runs the search with the question as the caller and puts the top 5 rows (only the indexed column and up to 4 other columns, values
  cut to 300 characters) in the prompt as a "Rows that match the question" block, quoted as data like `semantics.block_for`.
- Masks and row filters apply (it is the same governed search). A failing search (server down, refused) adds nothing to the prompt and
  logs a warning; the answer is not refused because of it.
- Only when an embedding model is configured.

### Settings

- Platform Settings > AI: `embedding_models` (allowlist) next to the ai_query models, plus a *Test* button that embeds "hello" and shows
  the dimension. Admin only, like the rest of that tab.

## Tests (named for the builder)

- `scratch/test_vector_search.py` (throwaway warehouse, a fake OpenAI-compatible embeddings server that gives deterministic vectors, e.g.
  bag-of-words): build, incremental refresh (only new texts embedded, counted at the fake server), drop; search ranking; a masked caller
  refused; a row-filtered caller never sees hidden rows and the ranking ignores them; reserved relation refused in user text; server
  down = error, never word matching; cap; dimension change = stale; Ask Data prompt block (masked values absent).
- `scratch/verify_vector_search_ui.py`: the *Search index* tab (create, progress, ready), a query in the SQL editor, light and dark
  contrast, no page errors.

## Left to the builder

- How the index relation is attached to the studio cursor, the exact module split, the fake server's vectors, the tab's layout (follow
  the Quality tab's), the background loop's place.
