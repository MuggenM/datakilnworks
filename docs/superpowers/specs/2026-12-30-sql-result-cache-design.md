# Result cache in the SQL editor (design, 2026-12-30)

Roadmap item 2 of `proposals/feature-roadmap-2027-01.md`. Short design; the owner decided the open question ("on by default with an off
switch", 2026-12-30).

## Why

Every SQL editor query runs again from scratch, also when nothing changed since the same query a minute ago. Only dashboard widgets have a
cache, in memory, lost at a restart.

## Goals

- A repeated read-only query in the SQL editor returns the stored answer, but only while that answer is still exactly right.
- On by default for every SQL warehouse; a per-warehouse switch (`result_cache`, admin / power user in the warehouse dialog) turns it off;
  `RESULT_CACHE=off` turns it off everywhere.
- The answer says "From cache · <age>" and offers *Run again* (skips the cache, and stores the new answer).

## Anti-goals

- Never an answer computed under other masks or row filters than the caller's, or for a table the caller may not read.
- Never an answer older than the tables it read.

## Rules

- **Where:** `run_sql_as` with client `SQL_EDITOR` only, after the permission check and governance (so a refused caller never reaches the
  cache), before dispatch. Module `web/result_cache.py`.
- **Key:** SHA-256 of the governed SQL + `gateway.fingerprint` (masks and row filters) + the default catalog + the state of every table
  the query reads. Two people share an entry only when governance turned their text into the same SQL under the same masks and filters.
- **Table state:** each table read by name is resolved to its folder in a LOCAL catalog (`catalog.schema.table`; one part = the editor's
  catalog and `dbo`; two parts = `<editor catalog>.<schema>.<table>` or `<catalog>.dbo.<table>`, used only when exactly one of them is a Delta
  table); state = the `_delta_log` folder's inode + the newest commit file's number and mtime. Any write, by anyone, gives a new key; a table
  dropped and made again has a new folder.
- **Never cached:** anything but ONE plain query (sqlglot; unparsable = no), a table function or file scan (`read_*`, `delta_scan`, time
  travel, pins in `.metadata`), a table that is not a Delta folder in a local catalog (buckets, mounts, `information_schema`, `pg_catalog`,
  views, temp tables), volatile or outside functions (`now()`, `current_*`, `random()`, `uuid()`, `nextval`, `getenv`, sampling, `ai_*`,
  `predict*`, `vector_search`, ...), errors, and results above `RESULT_CACHE_ENTRY_MAX_MB` (50).
- **Storage:** `.metadata/result_cache/<key>.json.gz` (columns, rows, row count, time; written as a temporary file and renamed);
  `RESULT_CACHE_HOURS` (24) lifetime; at most `RESULT_CACHE_MAX_MB` (1024) on disk, the least recently used entry goes first. My call: compressed
  JSON instead of Arrow, because the editor's answer is already rows of JSON values.
- **History:** a cache hit is recorded as a normal successful run with `executed_by` = "Result cache".
- **Admins:** `GET /api/sql/result-cache` (entries, size, limits), `POST /api/sql/result-cache/clear`; a button in the warehouses view.
- A hit still wakes a stopped warehouse first (the run path's order is unchanged); left as is.

## Approaches

- On by default with an off switch per warehouse (chosen): table states in the key keep it correct, so opting in would only delay the gain.
- Opt-in per warehouse (the proposal's first line): more cautious, nothing faster until an admin acts.

## Left to the builder

- Wording and placement of the banner, the switch and the admin button.
