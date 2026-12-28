# Proposal: feature roadmap after the data quality checks (December 2026)

**Status:** proposal, nothing on this list is built yet. Written 2026-12-23 after checking two lists of suggestions against the code.
Each item still needs its own design (and for the large ones, its own proposal) before it is built.

Sizes: **small** = up to a day, **medium** = a few days, **large** = a week or more, each including tests, documentation and a hand
test.

## 1. Already done (removed from the list)

| Suggestion | Where it stands |
|---|---|
| Business definitions for Ask Data and the copilot | `web/semantics.py`: table / column descriptions, synonyms, joins, terms and example questions, shown only when every table they name is readable |
| Time travel inside a query | `web/time_travel_sql.py`: `VERSION AS OF` / `TIMESTAMP AS OF` / `AT (...)`, `RESTORE`, `table_changes()`, in notebooks and on tables in a bucket |
| Data quality checks | `web/quality.py`: rules per table, schedule, run as the owner, history, catalog marks, messages, a job step, time limits |
| Grant dropdown error message | the grant forms say "Could not load the accounts" and ask again on the next keystroke |
| Gate memory check | `ci/gate_remote.py` refuses to start below `--min-free-gb` (48) of available memory and names the biggest programs |
| Flaky browser tests | `git_pr_ui` and `grant_user_picker_ui` shared a studio container name and removed each other's studio; the gate now holds container names like ports (`ci/run_local.py` `_containers`), and `ci/test_run_local.py` refuses a shared name. `dashboard_apps_ui` and `s3_events_ui` were fixed before |
| Grants that expire | `web/grant_expiry.py`: `GRANT ... UNTIL`, an until date in the grant forms and the Share dialog, checks ignore an expired grant at once, removed and audited `GRANT_EXPIRED`; column grants take no date |
| Download files from volumes | *Download* per file (READ on the catalog), no link followed, sent as an attachment, audited `VOLUME_DOWNLOAD` |
| Download a chart as PNG | existed (export menu > *PNG Image*); now named after the widget, theme background, Chart.js charts too |

## 2. Priority list

Checked against the code on 2026-12-23: none of these existed yet. Items 1 to 3 were built the same day (section 1).

| # | Feature | Size | Comparable to | Why at this place |
|---|---|---|---|---|
| 1 | Grants that expire (**done**) | small | Snowflake temporary role grants | Closes a governance gap for suppliers, auditors and testers; builds on the existing grant code |
| 2 | Download files from volumes (**done**) | small | Unity Catalog volumes (download) | The one missing operation of volumes; reuses their access rules and link-safe file opening |
| 3 | Download a chart as PNG (**done**) | small | Dashboard image export | **Turned out to exist** (export menu > PNG Image); fixed: file named after the widget, background follows the theme, Chart.js fallback |
| 4 | Text AI functions (**done**) | medium | Databricks AI functions | Useful at once with a local model server; same path, budget and rights as `ai_query` |
| 5 | Quality checks while loading (**done**) | medium | Databricks pipeline expectations | Builds directly on `web/quality.py`; catches bad data before it lands |
| 6 | Column lineage in the lineage view (**done**) | medium | Unity Catalog column lineage | sqlglot column lineage already runs for the dbt tag carry-over |
| 7 | Your own dashboard colours (**done**) | medium | Databricks dashboard themes | Apps and the supplier portal get the organisation's colours |
| 8 | Self-refreshing views (**done**) | large | Databricks materialized views, Snowflake dynamic tables | Valuable, but touches governance, jobs and the catalog |
| 9 | SQL write-back from dashboards (**dropped**, user decision 2026-12-27) | large | Databricks Apps forms | Dashboards stay read-only; inserting or changing records belongs in an app form (`proposals/app-write-back.md`), not in a dashboard |
| 10 | Vector search (**done**) | large | Databricks Vector Search, Snowflake Cortex Search | Lets Ask Data find relevant rows and documents; new storage and extension |
| 11 | Explaining predictions (**done** 2026-12-29: `ai_explain`, SHAP of tree models in the model runner) | large | Databricks model explanations (SHAP) | Mainly helps users of the model functions; heavy for the model runner |

Recommended order: 1 to 3 as one batch (one gate run, one deployment), then 4 and 5, then the rest by need.

## 3. The items

### 3.1 Grants that expire (small) — done

- **What the user gets:** `GRANT SELECT ON TABLE c.s.t TO bob UNTIL '2027-01-31'` (catalog, schema, table and column grants), and an
  optional *until* date in the grant forms (catalog dialog, a table's Access tab, the Share dialog). Lists show the date.
- **How:** an `expires_at` column on `catalog_permissions` and `resource_grants` (migrated with an `ALTER`); every check ignores an
  expired row at once (no window between the date and the clean-up); a background task in `startup_event` deletes expired rows and
  writes `GRANT_EXPIRED` to the governance audit. Built without dates for column-level grants (exempt lists of the masking policy): `UNTIL` on one is refused.
- **Rules to keep:** an expiry never widens access; `REVOKE` still removes at once; `SHOW GRANTS` shows the date.
- **Open:** whether a reminder message goes to the grantor a few days before.

### 3.2 Download files from volumes (small) — done (the optional link without sign-in was not built)

- **What the user gets:** a download button per file in a volume, for anyone with READ on the volume's catalog.
- **How:** `GET /api/volumes/{catalog}/{schema}/{volume}/files/download?path=` through `_volume_for` and the O_NOFOLLOW helpers of
  `web/volumes.py` (`open_regular_file`), streamed, `Content-Disposition: attachment` with an escaped name, audited.
- **Optional:** a link that works without signing in and expires after a set time (signed like Delta Sharing's file links, bound to the
  file's inode and size so a replaced file is not served). Admin and power users only, audited, short default lifetime.

### 3.3 Download a chart as PNG (small) — existed, improved

The widget's export menu already had *PNG Image* (ECharts' own image); the earlier review missed it. Fixed on 2026-12-23: the file
is named after the widget's title instead of its id, the background follows the light or dark theme (it was always dark), and charts
drawn by the Chart.js fallback export too. Test: the "chart as an image" section of `scratch/verify_dashboard_apps_ui.py`.

### 3.4 Text AI functions (medium) — done (SQL editor only; a settings argument raises the call limit up to a ceiling)

- **What the user gets:** `ai_classify(text, ['complaint', 'question', 'praise'])`, `ai_summarize(text [, max_words])`,
  `ai_translate(text, 'de')`, `ai_analyze_sentiment(text)`, `ai_extract(text, ['name', 'date'])`.
- **How:** the `ai_query` path (`web/ai_llm.py`, `rewrite_for_budget`): admins and power users, the SQL editor only, the allowlisted
  models (the first one by default), the per-query call budget and time limit, the same address rules. A fixed prompt per function,
  answers checked against the allowed labels (anything else = NULL or an error, never a guess). `ai_classify(model, features)` keeps
  its current meaning: the text form is chosen by its argument types.
- **Open:** whether notebooks get them (the kernel door of the model functions exists).

### 3.5 Quality checks while loading (medium) — done (file ingestion pipelines only; Kafka streams and job tasks not checked)

- **What the user gets:** on a table's Quality tab, a rule can also run *when data is loaded* by a file ingestion pipeline or a job's
  SQL / ingest task, with an action per rule: warn, skip the bad rows (kept in a `<table>_rejected` table), or stop the load.
- **How:** row-level rules only (never empty, range, only these values, custom condition) are evaluated on the incoming batch before
  the Delta commit; table-level rules (row count, unique, freshness) stay with the scheduled checks. Results go into the same history.
- **Rules to keep:** the batch is checked with the loader's rights; a rule that cannot run counts as failed for "stop".

### 3.6 Column lineage in the lineage view (medium) — done (in the details panel, not drawn on the canvas; notebooks not traced)

- **What the user gets:** expand a table in the lineage graph to see its columns, and for a column where it comes from and what reads it.
- **How:** store column links (`lineage_column_edges`) when a statement is recorded (editor, jobs, dbt), computed with sqlglot like
  `dbt_governance._leaf_sources`; draw them in the lineage view.
- **Rules to keep:** the visibility rules of `lineage.visible_graph` apply per link; a masked column's links are shown only to those
  who may see the column's lineage at all.

### 3.7 Your own dashboard colours (medium) — done (organisation default + per dashboard; chart colours only, no fonts or backgrounds)

- **What the user gets:** per dashboard an accent colour and a chart palette (from a few presets or your own hex values), applied in the
  studio, the embedded view and the supplier portal.
- **How:** a `style` field validated on save (colours only, no CSS text); the portal gets it through the published allow-list.

### 3.8 Self-refreshing views (large) — done (full rewrite per refresh, local catalogs only; design `docs/superpowers/specs/2026-12-28-materialized-views-design.md`)

- **What the user gets:** `CREATE MATERIALIZED VIEW c.s.v AS SELECT ...` with a schedule or "when a source changes"; the result is a
  Delta table that readers query like any table.
- **How:** a managed job per view (like the portal's), refresh as the owner with the owner's rights, tags carried over from the sources
  (`gateway.propagate_tags`), the source change trigger reused from the job triggers.
- **Needs its own proposal:** what a reader may see when the owner's rights differ from the reader's.

### 3.9 SQL write-back from dashboards (large, **dropped**)

- **Decision (user, 2026-12-27):** dashboards stay read-only. Writing records (inserts, write-backs) is done from an app form only, as designed in `proposals/app-write-back.md`; no dashboard gets a write path.


Designed in `proposals/app-write-back.md`. **Done as app forms** (2026-12-28, design `docs/superpowers/specs/2026-12-28-app-forms-design.md`): Form and
Editable table blocks on app pages only.

### 3.10 Vector search (large, **done**: an index file per column in `.metadata`, numpy ranking instead of `vss`, design `docs/superpowers/specs/2026-12-27-vector-search-design.md`)

- **What the user gets:** `vector_search('c.s.t', 'text column', 'question', 10)` and an index per table column, refreshed after
  writes; Ask Data uses it to find relevant rows.
- **How:** embeddings from the local model server (an allowlisted embedding model), stored in a Delta table next to the source, searched
  with DuckDB's `vss` extension; the source table's access rules, masks and row filters apply to every result.

### 3.11 Explaining predictions (large)

**Done 2026-12-29** (design `docs/superpowers/specs/2026-12-29-explaining-predictions-design.md`): tree models only; other kinds refused.

- **What the user gets:** `ai_explain(model, features)` returns the inputs that moved the prediction most, with their contribution.
- **How:** SHAP values in the model runner's worker (the model's own process, its memory limit), returned next to the prediction;
  only for model types SHAP supports, an error otherwise.

## 4. Decisions waiting for the owner

- The supplier portal on the internet (it is reachable only through the private network until then).
- Notebooks importing workspace `.py` files: reviewed in `proposals/notebook-workspace-imports.md`.

## 5. Known limits, no work planned

- Admin notebooks read tables in a bucket but do not write them (writes go through the SQL editor).
- Delta Sharing in the Delta format is not verified end to end with the real client: that needs a real AWS, Azure or GCS bucket.
- An admin's `ATTACH` or `EXPORT DATABASE` of a local file is checked but not pinned.
