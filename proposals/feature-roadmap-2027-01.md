# Proposal: feature roadmap after the December 2026 round

**Status:** proposal, nothing on this list is built yet. Written 2026-12-30 from the rows of `FEATURE_COMPARISON.md` where Databricks or
Snowflake have something Data Kiln Works lacks or has only in part. Each item still needs its own design (and for the large ones, its own
proposal) before it is built.

Sizes: **small** = up to a day, **medium** = a few days, **large** = a week or more, each including tests, documentation and a hand
test.

## 1. Left out on purpose

These gaps in the comparison do not fit a self-hosted product without a JVM, or are not software work:

| Row in the comparison | Why not on this list |
|---|---|
| Large-scale processing, high availability | Cluster engines and several studio replicas: a different product, not a feature |
| Marketplace | Needs a public operator and a community of publishers |
| Managed service with an SLA, SOC 2 / HIPAA, independent security audit | Not software; a deployment's own operator decides |
| Managed Postgres next to the lakehouse | The Postgres gateway already reads the lakehouse; a writable database is a separate product |
| Scala and R in notebooks | Scala needs a JVM; R is possible but nobody asked for it |
| The previous roadmap (`proposals/feature-roadmap-2026-12.md`) | Done, except item 9 (write-back from dashboards), dropped by the owner on 2026-12-27 |

## 2. Priority list

| # | Item | Size | Comparison row | Why |
|---|---|---|---|---|
| 1 | Share a job (**done** 2026-12-30: View and Run, no edit level; design `docs/superpowers/specs/2026-12-30-share-a-job-design.md`) | small | Access to jobs | Today only the owner and admins see a job; a team cannot share one |
| 2 | Result cache in the SQL editor (**done** 2026-12-30: on by default, off per warehouse; design `docs/superpowers/specs/2026-12-30-sql-result-cache-design.md`) | medium | Result cache | Only dashboard widgets are cached, in memory, lost at a restart |
| 3 | Metric views (a semantic layer) (**done** 2026-12-31 for SQL, Ask Data and the copilot; the dashboard picker later; design `docs/superpowers/specs/2026-12-31-metric-views-design.md`) | medium | Business terms and meaning | Ask Data, dashboards and SQL then agree on what a number means |
| 4 | Temporary download links for volume files | small | File volumes | Hand a file to someone without the file browser |
| 5 | One gateway for all LLM use | medium | Central gateway for LLM use | Budgets, rate limits and a usage log for every assistant, not `ai_query` alone |
| 6 | Database sources for File Ingestion | medium | Connectors for business systems, Managed ingestion connectors | Postgres, MySQL and SQL Server are the most common sources missing |
| 7 | Scheduled reports with real chart images | medium | Reports by email on a schedule | The "PNG" option sends a CSV file today; Slack and Teams are missing |
| 8 | One delivery history for all channels | small | Delivery history | Why did a message not arrive: one list for email, Slack, Teams and webhooks |
| 9 | Stop idle model endpoints | small | Stops serving when idle | Memory goes back when nobody calls a model |
| 10 | Quality monitoring learned from history | medium | Scheduled data quality checks on a table | A warning when row counts or freshness leave their usual range, without hand-written rules |
| 11 | Ask Data as an agent | large | Confidence score, Agent platform | Several steps per question, checked results, a short account of how it got there |
| 12 | Streaming SQL with windows | large | Streaming | Tumbling and sliding windows over Kafka, written as SQL |
| 13 | Live co-editing of notebooks | large | Working together in one notebook | Two people in one notebook at the same time |

Recommended order: 1, 2 and 3 first. Sharing jobs closes a gap people meet quickly, the cache speeds up every repeated query, and metric
views make the assistants and the dashboards give the same answer to the same question.

## 3. The items

### 3.1 Share a job (small) — done (View and Run only, owner decision 2026-12-30)

- **Now:** `workflow.may_access`: the owner and admins see, start, change, cancel, repair a job and read its runs; everyone else gets the
  404 of an unknown job, power users too.
- **Proposal:** a job becomes a resource type in `groups.RESOURCE_TYPES` with the ladder VIEW < RUN < MANAGE (as Databricks' can view /
  can manage run / can manage, Snowflake's MONITOR / OPERATE), granted to users and groups through the existing Share dialog, with an
  expiry date like the other grants (`grant_expiry`).
- **Rules to keep:** a job still RUNS as its owner; a grant lets someone see or start it, never run its steps with their own rights or
  change whose rights it uses. MANAGE may change the job only if the new content passes the owner's checks again (`_task_account`,
  `check_notification_rights`), so a grantee cannot make the owner's job read what the grantee could not. Lineage, search and job
  triggers (`visible_graph`, `may_follow`) follow the new rule.

### 3.2 Result cache in the SQL editor (medium) — done (on by default with an off switch per warehouse, owner decision 2026-12-30)

- **Now:** dashboards keep widget results in memory, keyed by `gateway.fingerprint`; the SQL editor runs every query again.
- **Proposal:** an opt-in per warehouse, stored under `.metadata/result_cache/` (Arrow files), for plain read-only queries only.
- **Key:** governed SQL + fingerprint (masks and row filters) + the Delta version of every table read; a new commit, a policy change or a
  grant change misses the cache. Never shared between two principals that resolve to different predicates.
- **Limits:** size cap per warehouse and in all, 24 h lifetime, least recently used goes first; never for `ai_query` / text AI functions,
  `vector_search`, time functions (`now()`, `random()`), file scans, tables in a bucket (no cheap version check).
- The answer says when it came from the cache ("from cache, 3 min old") and offers *Run again*.

### 3.3 Metric views (medium) — done for SQL, Ask Data and the copilot (owner decision 2026-12-31); picking a measure in a dashboard comes later

- **Now:** `web/semantics.py` has descriptions, synonyms, joins, terms (an SQL condition) and example questions; no measures.
- **Proposal:** a metric view = one source (a table or a join from the business definitions) + measures (`sum(amount)`,
  `count(DISTINCT customer_id)`, a ratio of two measures) + dimensions (columns or expressions, time grains), defined in YAML or a form.
- **Query:** `SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue_metrics GROUP BY region`, expanded by sqlglot into the real
  query BEFORE governance (like time travel), so masks, row filters and grants apply as to any read.
- **Use:** Ask Data and the copilot get the metric views a user can read as preferred building blocks; dashboards can pick a measure
  and a dimension without SQL.
- **Rules:** defining one needs the same rights as describing the tables it names; a metric view is shown only when every table it
  names is readable (`semantics.block_for`).

### 3.4 Temporary download links for volume files (small) — done 2026-12-31

Built as designed in `docs/superpowers/specs/2026-12-31-volume-download-links-design.md` (a random token stored as a hash instead of an HMAC link, so a link can be listed and revoked).


- **Now:** download needs a signed-in session with READ on the catalog.
- **Proposal:** *Copy link* next to *Download*: an HMAC-signed link (catalog, schema, volume, path, expiry, creator) valid for at most
  `VOLUME_LINK_MAX_HOURS` (default 24); every use checks again that the creator still has READ and the file is the same inode / size.
- **Rules:** audited on creation and on each use; admins can list and revoke a user's links; off for masked users (a link would carry
  data out of the governed paths). Like Delta Sharing's file links, it goes through the studio, never a path.

### 3.5 One gateway for all LLM use (medium) — done 2027-01-01

Built as designed in `docs/superpowers/specs/2027-01-01-llm-gateway-design.md` (plain users keep the local server, only the cloud providers are off for them).

- **Now:** `ai_query` has an allowlist, a per-statement budget and time limits; the copilot, Ask Data and the notebook assistant have
  role checks and a rate limit (assistant: 20 / min), and no usage log or budget.
- **Proposal:** every LLM call goes through one function (`ai_llm`), which records user, feature, model, tokens in / out, time and
  outcome (no prompt or answer text) in `.metadata/llm_usage.db`, and applies limits per user and per role: calls per minute, tokens per
  day, models allowed per feature.
- **UI:** Platform Settings > AI: limits per role; a usage page per user and model for admins; a user sees their own use.

### 3.6 Database sources for File Ingestion (medium)

- **Now:** pipelines read volumes, S3 / Azure / GCS, HTTP / REST, SFTP and Kafka.
- **Proposal:** connection types `postgres`, `mysql`, `sqlserver` (DuckDB's postgres and mysql extensions; SQL Server through ODBC or
  a pure Python driver, to be chosen) and a pipeline source `db://<connection>/<schema>.<table>` with a mode: full copy, or incremental by
  a key or update-time column (the high-water mark kept like file checkpoints).
- **Rules:** read-only on the source (a read-only session where the database has one); credentials encrypted like other connections;
  TLS with a pinned CA as for LDAP; quality checks while loading apply. No CDC from transaction logs in this item.

### 3.7 Scheduled reports with real chart images (medium) — done 2027-01-01 (e-mail only)

Built as designed in `docs/superpowers/specs/2027-01-01-report-chart-images-design.md` (matplotlib on the server); Slack and Teams are not
built (owner decision: e-mail only for now).

- **Now:** a scheduled export with "PNG" sends a CSV file; email is the only channel.
- **Proposal:** render each chart widget to PNG on the server (headless Chromium is in the CI image, but too heavy for the studio; a
  Python renderer such as matplotlib from the widget's rows and type is the lighter path), attached or inline in the mail, as the
  creator's governed result.
- **Channels:** Slack and Teams through the existing integrations (image + link), with the same role checks as today
  (`alerts.NOTIFY_ROLES`).

### 3.8 One delivery history for all channels (small) — done 2026-12-31

Built as designed in `docs/superpowers/specs/2026-12-31-delivery-history-design.md`; the list is in the user menu (Settings is admin-only), not in Settings.


- **Now:** webhook deliveries keep about 1,000 entries; job runs record their own messages; email and Slack sends are logged only.
- **Proposal:** one table of delivery attempts (time, channel, target id, source: alert / job / export / portal, outcome, error class;
  never the message text), shown to admins in Settings and to an owner for their own alerts, jobs and exports; kept 30 days.

### 3.9 Stop idle model endpoints (small) — done 2026-12-31

Built as in `docs/superpowers/specs/2026-12-31-idle-model-endpoints-design.md`. The runner already stopped idle workers for all models alike; added: a limit per endpoint, the cold start in the answer, the state on the card, and a paused endpoint now refuses calls (owner decision; before, pausing changed only the label).


- **Now:** an endpoint's state can be changed by hand; the runner keeps a worker per model file until it needs the slot.
- **Proposal:** `idle_stop_minutes` per endpoint (default off); the runner stops the worker when no call came in that time, the next call
  starts it again (cold start reported in the answer, like a warehouse's resume kind).

### 3.10 Quality monitoring learned from history (medium)

- **Now:** quality rules are written by hand; freshness needs a stated limit.
- **Proposal:** an opt-in *Monitor* per table: daily row count, new rows per day, time since the last data commit, share of NULLs per
  column, compared with the table's own last 30 days (median and spread); a value far outside = a WARN result in the table's quality
  history and a message on a state change, like other rules.
- **Rules:** runs as the check owner through the gateway like other rules; no values in messages; a masked column is not profiled.

### 3.11 Ask Data as an agent (large)

- **Now:** one LLM call writes one query, with one self-correction after an error; the answer has an explanation, no steps.
- **Proposal:** a loop with a small set of tools (list tables, describe a table, run a read-only query with a row cap, search a vector
  index), at most N steps and one budget (`ai_llm.new_budget`), every query governed as the asker; the answer shows the steps taken and
  the queries run.
- **Rules:** never a write, never a file function; the loop stops at the budget or time limit and says so; nothing about a table the
  asker cannot read reaches the prompt (as today).

### 3.12 Streaming SQL with windows (large)

- **Now:** streams land Kafka messages in Delta in small batches, exactly once; no SQL over the stream.
- **Proposal:** a stream can have a SQL step over each batch with tumbling or sliding time windows and a watermark for late messages,
  results merged into a target table; state kept in the target and `streaming.db`, exactly once as today.
- Needs its own design: late data, state size, and what a restart does to an open window.

### 3.13 Live co-editing of notebooks (large)

- **Now:** a cell run writes only its own cell; two people in one notebook overwrite each other's unsaved text.
- **Proposal:** a shared document per open notebook (Yjs-style CRDT over a WebSocket, per cell, bound to the Monaco editors), presence
  (who is in which cell), one kernel per notebook shared by the people editing it, or a kernel each (to be decided: a shared kernel runs
  code as one user).
- Needs its own design: whose rights a shared kernel has, and the access rules for a WebSocket.

## 4. Decisions waiting for the owner

- Which items, and in which order (recommended: 1, 2, 3).
- 3.4: whether links to volume files are wanted at all (they let data leave without a sign-in).
- 3.13: shared kernel (one user's rights for everyone in the notebook) or a kernel per person.
