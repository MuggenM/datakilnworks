# Data Kiln Works - Local Lakehouse & Studio (SQLFrame + DuckDB + duckrun)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

A lightweight, local data lakehouse platform that provides full Lakehouse and Spark DataFrame developer parity without requiring a JVM or cloud cluster infrastructure.

Includes **Data Kiln Works**—a powerful data lakehouse web workbench with **Data Ingestion ("Add Data" Wizard)**, **Catalog Explorer**, **Monaco SQL Editor**, and **Delta Time-Travel Inspector**.

---

## 🏗️ Architecture

```text
┌──────────────────────────────────────────────────────────────────────────────────┐
│  DATA KILN WORKS WEB UI (Port 8891)                                              │
│  - Data Ingestion Wizard (CSV, TSV, Parquet, JSON drag-and-drop across Catalogs) │
│  - Dashboards (KPI tiles, Bar, Line, Pie/Donut charts, Data tables)              │
│  - AI Query Assistant (Conversational Text-to-SQL with your chosen models & charts)│
│  - SQL Warehouses Manager (Compute cluster sizing, vCPU threads & RAM controls)  │
│  - Query History & Audit Logging (SQLite WAL log with Warehouse & Catalog tags)  │
│  - Jobs & Pipelines / Local Workflows (DAG engine, Delta compaction & Papermill) │
│  - Catalog Explorer (3-Level Namespace: catalog.schema.table, ACID log)          │
│  - Monaco SQL Editor (Live compute warehouse selector, cross-catalog joins)      │
│  - Workspace (In-Studio notebook runner, per-user folders, per-user kernels)     │
│  - Compute Monitor (DuckDB engine stats & active cluster pools)                  │
└────────────────────────┬─────────────────────────────────────────────────────────┘
                         │ REST APIs (FastAPI)
┌────────────────────────▼─────────────────────────────────────────────────────────┐
│  Compute Layer: Dynamic SQL Warehouses & Ray Distributed Compute Fabric           │
│  - Named Compute Endpoints: Serverless Starter, Analytics Pro, ETL & Maintenance │
│  - Ray Distributed Compute Fabric: Dynamic DuckDBWorkerActor pools per Warehouse  │
│  - Elastic Sub-Second Scaling ([-] N w [+]): Zero container rebuilds or restarts   │
│  - Distributed Map-Reduce / Scatter-Gather: Parallel Delta Lake Parquet scanning  │
│  - Arrow results of parallel scans merged in the studio (pyarrow)                 │
│  - Kubernetes: Helm chart, tested on one-node kind (x86_64)                       │
│  - Sizing T-Shirt Profiles: 2X-Small (1T/1GB) to 2X-Large (16T/32GB)             │
│  - Vectorized C++ execution, zero JVM overhead, dynamic SET threads & max_memory │
│  - Local Workflow DAG Scheduler & Headless Papermill Notebook runner             │
└────────────────────────┬─────────────────────────────────────────────────────────┘
                         │ Arrow C-Stream & In-Memory Attach
┌────────────────────────▼─────────────────────────────────────────────────────────┐
│  Storage Layer: Multi-Warehouse Catalog Storage (duckrun + delta-rs)             │
│  - 3-Level Namespace Hierarchy: catalog.schema.table                             │
│  - Multi-Lakehouse Catalog Isolation: ./warehouse/catalogs/{catalog_id}/         │
│  - Sub-millisecond ATTACH for instant zero-copy cross-catalog joins              │
│  - Delta Lake ACID transaction logs, OCC commits, and time-travel snapshots      │
│  - Automated OPTIMIZE compaction & VACUUM storage maintenance                    │
└──────────────────────────────────────────────────────────────────────────────────┘
```

---

## 🚀 Quickstart

### 1. Launch Stack
```bash
cd datakilnworks
docker compose up -d
```

`docker compose up -d` first runs the one-shot `datakilnworks-init` service (`python -m web.init`: validates the bootstrap-admin settings, creates / migrates every database, seeds the dbt project, checks the volumes) and starts the studio only if it succeeds; on a misconfiguration read `docker compose logs datakilnworks-init`. On Kubernetes the same command is the init container of the Helm chart in [`deploy/helm/`](deploy/helm/README.md) (studio as one `Recreate` pod, compute nodes, PVCs, `/healthz` and `/readyz` probes).

### 2. Available Interfaces

| Interface | URL | Credentials / Notes |
| :--- | :--- | :--- |
| **Data Kiln Works** (the studio) | [http://localhost:8891](http://localhost:8891) | **Sign-in required.** A new warehouse has no accounts: set `INIT_ADMIN_USERNAME` and `INIT_ADMIN_PASSWORD_HASH` in `.env` before the first start (see `.env.example`); that admin chooses a new password at the first sign-in. |
| **Supplier portal** | [http://localhost:8892](http://localhost:8892) | For invited suppliers only, with a passkey; studio accounts are refused (section 27c). `PORTAL=off` switches it off. |
| **Postgres gateway** (optional) | `localhost:5433` (TLS) | psql, Python and DBeaver with a personal access token; off unless `PG_WIRE=on` and the profile `pg` (section 27d). |

---

## 🌟 Features Implemented

### 1. 📥 Data Ingestion ("Add Data" Wizard)
* **Drag-and-Drop File Upload**: Upload `.csv`, `.tsv`, `.parquet`, or `.json` files directly from your browser.
* **Auto-Schema Inference**: DuckDB analyzes file headers and types in-process without reading into memory.
* **Interactive Preview**: Inspect inferred column data types, nullability, and the first 25 sample rows before writing.
* **Destination Configuration**: Choose target catalog, schema (`dbo`, `bronze`, `silver`), table name, and write strategy (`Overwrite` vs `Append`).
* **ACID Delta Lake Materialization**: Creates a true Delta table with Parquet columnar data and `_delta_log/` transaction versioning via `duckrun` & `delta-rs`.
* **One-Click Transitions**: Jump immediately from ingestion into either the **Catalog Explorer** or the **Monaco SQL Editor**.

### 2. 📊 BI Dashboards
* **Interactive Data Visualizations**: Apache ECharts draws 23 widget types (bar, line, area, scatter, bubble, mixed, waterfall, pie / donut, heatmap, treemap, sunburst, box plot, radar, funnel, gauge, Gantt, graph, tree, world map, KPI, KPI with trendline, data table, pivot table), plus text blocks in apps.
* **KPI Number Cards**: Single-metric KPI tiles with currency / unit formatting, sub-millisecond query latency badges, and query hints.
* **Live In-Process Query Execution**: Dashboards execute SQL queries directly against underlying Delta Lake tables via DuckDB's vectorized C++ engine, returning sub-10ms results without cluster startup delays.
* **Dashboard Management**: Switch between multiple dashboards, create new dashboards, and delete dashboards.
* **Scheduled exports by e-mail**: a dashboard's *Schedules* send its widgets on a schedule as CSV or Parquet files, or as **Charts in the mail**: the studio draws bar, line, area, pie / donut, scatter, KPI and table widgets as pictures (matplotlib, in the dashboard's colours) shown in the mail and attached; other widget types are listed as not shown, with an *Open the dashboard* link (`STUDIO_PUBLIC_URL/?dashboard=<id>`). Every widget runs as the schedule's creator, with their rights, masks and row filters; a widget that could not run is named in the mail and in the list ("1 of 3 widgets could not run: …"; never the engine's error text), and the run is *success*, *partial* or *failed*.
* **Your own colours**: an organisation-wide accent colour and chart palette (Platform Settings > Branding: a preset or up to 8 colours of your own), overridable per dashboard (its *Colours* button). Charts with one series use the accent, pies and multi-series charts the palette, in the studio, the embedded view and the supplier portal. Only `#rrggbb` values are accepted; a hard-to-read colour is saved with a warning.
* **Widget Designer Modal**:
  - Add widgets on the fly with custom SQL queries.
  - The query field of the Add widget and Edit widget dialogs is a SQL code editor (colours, line numbers); **Format** (or Shift+Alt+F) lays a query out over several lines with upper-case keywords and changes nothing else (comments, `:parameters`, strings kept; Ctrl+Z undoes it).
  - Interactive "Test Query" button with live schema / column inference and execution latency stats.
  - Auto-detected X-Axis and Y-Axis column dropdown pickers.
  - Flexible layout support (1/4 width, half width, full width cards).
  - Quick query presets for instant exploration (Department Salary, NYSE Sector Cap, Product Valuation, Top Customers).
* **Persistent Storage**: Dashboard definitions and widget layouts are persisted in `warehouse/.metadata/dashboards.json`.

### 3. ⏱️ Query History & Audit Logging
* **Universal Execution Tracking**: Automatically logs every SQL statement executed across the Monaco SQL Workbench, Dashboards, Data Ingestion, and notebooks (`%%sql`, `spark.sql()`, `conn.sql()`).
* **Persistent SQLite WAL Backend**: High-performance SQLite engine (`warehouse/.metadata/history.db`) operating with Write-Ahead Logging (`WAL`) to prevent lock contention between concurrent readers and writers.
* **Granular Audit Metrics**:
  - `query_id`, `query_text`, `executed_at`, `duration_ms`, `rows_produced`, `status` (`SUCCESS` / `FAILED`), `error_message`, `client` (`SQL_EDITOR`, `NOTEBOOK`, `NOTEBOOK_SANDBOX`, `DASHBOARD`, `INGESTION`, `POSTGRES_WIRE`, ...), and `user`.
* **Search & Multi-Dimensional Filtering**:
  - Filter by execution status (`SUCCESS` vs `FAILED`).
  - Filter by execution source (`SQL Editor`, `Notebook`, `Dashboard`, `Ingestion`).
  - Filter by latency threshold (e.g. `>5ms`, `>20ms`, `>100ms`).
  - Substring search across SQL queries and error tracebacks.
* **Interactive Query Inspection**: Modal inspection with full SQL statement, copy-to-clipboard, execution metadata, and one-click "Open in Monaco SQL Editor".
* **Edit a historic query as a working copy** (`web/sql_qualify.py`, `POST /api/sql/qualify`): the inspected SQL is editable; **Qualify table names** completes every table to `catalog.schema.table` by inserting the missing prefix in place (formatting and comments stay; only names that resolve to exactly one table are completed, unknown or ambiguous ones are listed and left alone), then *Open in SQL editor* or *Save as query*. The history record itself is never rewritten.
* **Append-only, except for administrators**: only an admin sees checkboxes, *Delete selected* and *Clear History* (`POST /api/history/delete`, `DELETE /api/history`, both admin-only); each deletion is audited (`HISTORY_DELETE` / `HISTORY_CLEAR`: who, how many, which ids, never the SQL).

### 4. 🔄 Jobs & Pipelines (Local Workflows / DLT)
* **Workflows & DLT Orchestration**: Full DAG orchestration engine running in-process without requiring external workflow tools (no Apache Airflow, Celery, or Redis dependencies).
* **Access**: a job, its SQL and its runs are visible to its **owner and admins**, who are also the only ones who can change, delete or share it; it always runs with the owner's rights. **Sharing** (*Share* on the job, users or groups, optional end date): **View** = the job, its graph, its SQL and its runs' statuses, never task logs or error texts (written with the owner's rights); **Run** = also start, cancel and repair, with the logs; nobody it is shared with can change it, and a run records who started it. Jobs without an owner, such as the samples, are for admins.
* **Orchestration**: per-task **retries with backoff**, **timeouts** (task and job; SQL is interrupted), **run conditions** (`all_success`, `all_done`, `at_least_one_failed`, ... for error handlers), **run parameters** (`{{ params.x }}`, injection-guarded because jobs run with the owner's rights), **event triggers** (after another job, Ingestion pipeline loaded files, Delta table changed), **cancel** and **repair run** (re-run only what failed), max-concurrent-runs, cron catch-up after downtime and **failure/success notifications** (email, Slack, webhook). Tasks of one run execute sequentially by default, or **in parallel** opt-in per job: independent tasks (no dependency between them) are dispatched as soon as they are ready, each on its own connection; saving a parallel job is refused if that would let two tasks with no dependency race on the same table.
* **Task graph and run page** (`web/static/dag.js`, `dag.css`; Jobs & Pipelines): the tasks of a workflow are a **graph you edit by dragging** (move tasks, drag from a task's port to another to add a dependency, click a line + Delete to remove one, add / rename / delete tasks, side panel for every task setting, draft + Save with server validation, positions stored), switchable with the classic list. A **workflows table** (last run, sparkline of the last 10 runs, next run, owner, filters and sort, Run), a **details block** with owner / run as / next run, **Pause / Resume** and a **runs timeline** with success rate and durations complete the overview. A **run opens as a page**: graph coloured by result and live, run selector, Cancel / Repair, per-task table with logs and attempts; each run keeps a snapshot of its graph.
* **Multi-Type Task Pipeline**:
  - **SQL Transformations (`sql`)**: Vectorized DuckDB execution (`CREATE OR REPLACE TABLE ... AS SELECT ...`).
  - **Delta Compaction & Vacuum (`optimize`)**: Native `dt.optimize.compact()` bin-packing and `dt.vacuum()` storage cleanup on Delta tables.
  - **Headless Notebook Execution (`notebook`)**: Headless `.ipynb` notebook runs via `papermill` with parameter injection and output recording.
  - **File Ingestion (`ingest`)**: Automated CSV/Parquet/JSON file ingestion to target Delta tables.
  - **dbt (`dbt`)**: a dbt command on the project (admins and power users).
  - **Supplier portal copies (`materialize`)**: only in the jobs the portal manages itself; never added by hand.
* **Topological DAG Scheduling**: Automatic dependency resolution and cycle detection executing tasks in deterministic order.
* **Dual Execution Triggers**:
  - **Manual Run ("Run Now")**: Immediate on-demand pipeline execution directly from the studio UI.
  - **Standard Cron Schedules**: Autonomous background cron loop powered by `croniter` (e.g., hourly `0 * * * *`, nightly `0 2 * * *`).
* **Interactive Visual Workflow Workbench**:
  - Visual DAG flow representation displaying task execution sequence and dependency hierarchy.
  - Interactive Pipeline Editor with one-click templates (**Medallion ETL**, **Delta Maintenance**, **Papermill Notebook**).
  - Detailed Execution Audit Trail tracking run status (`SUCCESS`, `FAILED`), execution duration, and per-task logs/outputs.

### 5. ✨ AI Query Assistant (Conversational Text-to-SQL)
* **Natural Language Exploration**: Chat directly with local Delta Lakehouse tables in conversational plain English.
* **Automatic Schema Extraction & Value Sampling**: Backend extracts table definitions, column types, nullability, and actual sample rows from catalog metadata to ground LLM completions in real schema context.
* **Vectorized DuckDB SQL Generation**: Generates high-efficiency DuckDB-compatible SQL queries with automatic self-correction against syntax or column hallucinations.
* **Integrated Data & Chart Visualizations**:
  - Automatically recommends and renders visual charts (Bar, Line, Donut) or data tables based on query shape.
  - Interactive chart metric toggles and dynamic type switching directly in the chat stream.
* **Flexible Provider Support**:
  - **Chosen models on your own servers** (`web/llm_catalogue.py`): an administrator adds the LLM servers under Platform Settings > AI > LLM servers (Lemonade, Unsloth, LM Studio, Ollama, any OpenAI-compatible server, plus OpenAI, Google Gemini and Anthropic with a key) and ticks the models people may pick. Each model is named `<PREFIX>_<model id>` (`LEM_Qwen3-35B`, `LM_google/gemma-4-12b`), so one list serves Ask Data, the SQL copilot, the notebook assistant and `ai_query`; the studio knows the model's server.
  - **Loaded when needed**: picking a model that is not loaded loads it on its server, after unloading the other chat models of every server on the same machine (they share its memory). When that machine is busy answering with another model, the answer says so and names a free model on another machine, or advises asking an administrator to make the model available on LM Studio.
  - **No model, no query**: without a model, or when the model fails or gives no SQL, Ask Data says why and runs nothing. It never makes up a query.
* **One gateway for all AI calls** (`web/llm_gateway.py`): every LLM call of the studio (SQL `ai_query` and the text AI functions, the SQL copilot, Ask Data, the notebook assistant, vector search and its index builds; the local server, Ollama, LM Studio and the cloud providers) passes the same limits per role, set under Platform Settings > AI: calls per minute (interactive features), tokens per day, which providers the role may use (by default plain users get no cloud provider), and optional model lists per feature. Each call is recorded without its prompt or answer (who, feature, provider, model, tokens, seconds, outcome; tokens estimated from characters when the server reports none; kept `LLM_USAGE_DAYS`, 90). Admins see everyone's usage in the same tab; every user sees their own under the user menu > *My AI usage*.
* **Persistent Multi-Turn Conversations**: Preserves chat threads and execution history across sessions in `warehouse/.metadata/genie_chats.json`.
* **Business definitions** (shared with the SQL copilot): describe tables and columns (with synonyms) on a table's *Descriptions* tab in the catalog, and add joins, business terms (a definition and an optional SQL condition) and example questions with their SQL in Ask Data > *Knowledge* (or *Save as example* on a good answer). Both assistants get them with every question: only what names tables the asker may read, the closest examples first, at most `SEMANTICS_PROMPT_CHARS` (6,000) characters. Describing a table or adding a join needs manage rights on its catalog; terms and examples an admin or power user. Example SQL must be one read-only query with full `catalog.schema.table` names (*Test* runs it with your rights).
* **Metric views**: define a number once in Ask Data > *Knowledge* > *Metric views* (a source table plus many-to-one joins, an optional fixed filter, measures such as `sum(amount)`, `count(DISTINCT customer_id)` or a ratio of two, dimensions with day / week / month / quarter / year grains) and query it as `SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue GROUP BY ALL`. The query is rewritten into the plain aggregate before governance, so grants, masks and row filters apply as to the same query written by hand; a ratio is total over total per group. Shown in the catalog tree, to Ask Data and to the copilot only for people who may read every table it uses; defining one needs manage rights on those catalogs.

### 6. 🗄️ Catalogs (Multi-Catalog Lakehouses)
* **3-Level Namespace (`catalog.schema.table`)**: Three-level names across multiple storage warehouses (e.g. `warehouse.dbo.silver_employees`, `dev_catalog.dbo.test_dev`, `finance_lake.invoicing.invoices`).
* **Multi-Catalog Storage Isolation**: Catalogs are stored as isolated Delta Lake directories in `./warehouse/catalogs/{catalog_id}/`.
* **Zero-Copy Cross-Catalog Joins**: Secondary lakehouses are mounted via DuckDB's in-memory `ATTACH` mechanism, allowing seamless cross-catalog queries, joins, and aggregations in a single SQL statement.
* **Catalog & Schema Management**:
  - Create new catalogs (`+ Catalog`) with custom descriptions and storage isolation.
  - Create new schemas (`+ Schema`) within any existing catalog; delete an empty one with the trash button on its row (or `DROP SCHEMA`).
  - **Collapsible Hierarchical Tree**: Interactive carets allow collapsing/expanding individual schemas (e.g., `dbo`) and entire catalogs to manage large namespaces, complete with a one-click "Expand / Collapse All" toggle in the header.
* **Schema & Metadata Explorer**: Column names, data types, nullability, and storage footprint.
* **Sample Data Preview**: Instant vectorized preview of Delta table rows with zero cold start.
* **Delta Lake History & Time Travel**: Inspect all immutable ACID transaction commits (`WRITE`, `UPDATE`, `MERGE`), commit timestamps, affected rows, and one-click "Query this Version (Time Travel)".

### 7. ⚡ SQL Warehouses (Dynamic Compute Sizing & Ray Elastic Pools)
* **Dedicated Compute Endpoints**: Multiple named SQL Warehouses (`Serverless Starter`, `Analytics Pro`, `ETL & Maintenance`, or custom).
* **Configurable T-Shirt Cluster Sizing**:
  - `2X-Small`: 1 vCPU, 1GB RAM (Light ad-hoc exploration)
  - `X-Small`: 2 vCPU, 2GB RAM (Standard queries)
  - `Small`: 2 vCPU, 4GB RAM (Default interactive warehouse)
  - `Medium`: 4 vCPU, 8GB RAM (ETL & aggregation jobs)
  - `Large`: 8 vCPU, 16GB RAM (Heavy joins & reporting)
  - `2X-Large`: 16 vCPU, 32GB RAM (Max local parallelism)
  - `Custom`: Set exact thread count (1–64) and RAM limits (`4GB`, `16GB`, etc.)
* **Dynamic In-Process Enforcement**: Applied on-the-fly to the DuckDB connection via vectorized `SET threads = N` and `SET max_memory = 'XGB'` with zero container rebuilds or restarts.
* **Elastic Ray Actor Pools (Scale-on-the-Fly)**: Seamlessly scale warehouse worker instances dynamically (`[-] N w [+]`) from 0 to 16+ Ray-orchestrated DuckDB worker actors in sub-20 milliseconds. See [Section 22](#22-⚡-ray-distributed-compute-engine--kubernetes-scaling-strategy) for full Kubernetes deployment details.
* **Lifecycle Management**:
  - Start, stop, edit, and delete warehouses from the dedicated **SQL Warehouses** workbench tab.
  - **Real container auto-suspend** (`web/warehouse_lifecycle.py`, `web/container_control.py`, `controller/controller.py`): configurable auto-stop timeouts (5m, 10m, 15m, 30m, 1h, Never) are enforced. A warehouse idle for its timeout has its compute-node container stopped (frees its memory) or, with `WAREHOUSE_SUSPEND_MODE=pause`, frozen (instant resume, memory stays allocated). The next query resumes it automatically, waits for the worker to answer (about 2 s here) and says so in the result (`warehouse_resumed_ms`); concurrent queries wait for that one resume. A running query is never cut off (checked on the studio and on the node), the idle clock starts when work ends, a container stopped by hand is noticed, and Start / Stop in the UI really start and stop the container (admin or power user only).
  - **Warm start** (per warehouse): `standby_mode` `pause` freezes the idle compute node (instant resume, memory kept) instead of stopping it, `warm_hold_mins` stops it after all once it has been held warm that long, and `warm_tables` are read once by the worker after a cold start. Overrides `WAREHOUSE_SUSPEND_MODE`; the SQL editor reports `warehouse_resume_kind` (warm/cold).
  - **The Docker socket stays out of the studio.** A tiny `container-controller` service is its only holder and exposes nothing but start / stop / pause / unpause on an allow-list of this compose project's compute nodes, behind a token, on an internal network shared with the studio only (no exec, create, remove or image access; anything else is a 404). Rootless Docker keeps the socket elsewhere: set `DOCKER_SOCKET_PATH=/run/user/<uid>/docker.sock` in `.env`. Without the controller (or for a warehouse whose endpoint it does not manage) nothing is enforced and the UI says *not enforced* instead of pretending.
  - Real-time metrics overview: Total Warehouses, Active Running Clusters, Total Allocated Cores, and Processed Query Counter.
* **Query Attribution**: Every query records the executing SQL Warehouse ID in SQLite audit logs.

### 8. 💻 Monaco SQL Editor
* Powered by Monaco Editor (the editor of VS Code).
* **Live Warehouse Switcher**: Dropdown in the top toolbar to route queries through any configured SQL Warehouse with running/stopped status indicators.
* **Quick Cross-Catalog Snippets**: One-click snippets for table inspection, cross-catalog joins, and `SHOW TABLES`.
* Keyboard shortcut: <kbd>Ctrl+Enter</kbd> or <kbd>Cmd+Enter</kbd> to execute queries.
* Execution time metrics (latency in milliseconds, rows returned).
* Results table with sticky headers and **Export CSV**.
* **Result cache**: a repeated query is answered from the stored result ("From cache · 3 min old", *Run again* runs it anyway), only while every table it reads is unchanged and only for people under the same masks and row filters; queries with times, random values, AI functions, file scans or tables outside the local catalogs always run. 24 h, 50 MB per answer, 1 GB in all; on per warehouse (switch in the warehouse dialog), admins clear it under SQL Warehouses.
* **Saved Queries Integration**: Save queries directly with <kbd>Ctrl+S</kbd>, quick-switch between saved templates via toolbar dropdown, and track active query state with unsaved change badges.

### 9. 📜 Saved Queries Library
* **Centralized Query Catalog**: Persistent storage of named, documented, and tagged SQL statements stored in `warehouse/.metadata/saved_queries.json`.
* **Dedicated Workbench View (`SQL & BI > Queries`)**:
  - Filterable master table with query search and category tag pills (`All`, `HR`, `Finance`, `Ops`, `Dev`, `IoT`).
  - Metric summary cards: Total Library Queries, Total Executions, Unique Tags, and Most Active Query.
  - Quick action buttons: **Run in SQL Editor** (instant vectorized execution), **Open in Editor**, **Edit Metadata**, **Duplicate Query**, and **Delete**.
  - Collapsible SQL Preview Drawer with line numbers, metadata badges, execution timestamps, and one-click **Copy SQL**.
* **Monaco SQL Editor Integration**:
  - **Save (<kbd>Ctrl+S</kbd> / <kbd>Cmd+S</kbd>)**: Save updates in-place directly from Monaco editor or prompt for initial save.
  - **Save As...**: Clone and save the active SQL query as a new reusable library template.
  - **Active Query Indicator**: Dynamic pill showing current query name and unsaved modification flag (`*`) with detach capability.
  - **Saved Queries Quick-Selector**: Instant dropdown in the SQL Editor toolbar to switch queries without leaving the editor.
* **Execution Tracking**: Executing a saved query automatically increments its `run_count` and updates its `last_run_at` timestamp across all sessions.
* **Universal Search Priority**: Indexed with top relevance ranking in the global <kbd>Ctrl+P</kbd> search palette with amber `SAVED` badges.
* **Sharing** (`web/groups.py`): the owner's **Share** button gives users or groups *View* (see and run) or *Edit* (also change). Only the owner or an administrator deletes a query or changes who it is shared with; sharing never widens data access, because the query still runs with each person's own permissions.

### 10. 🔍 Universal Search (`Ctrl+P`) Command Palette
* **Spotlight Modal**: Global shortcut <kbd>Ctrl+P</kbd> or <kbd>Cmd+P</kbd> opens a centered search palette from any view.
* **Unified 8-Way Entity Search**:
  - **Saved Queries**: Top-priority library queries with direct execution in the SQL Editor.
  - **Tables & Catalogs**: Search across all lakehouse catalogs with direct navigation to table inspection.
  - **Columns & Data Types**: Instant fuzzy search across table schemas (e.g. `price`, `salary`, `market_cap_b`) with direct routing to the Schema tab.
  - **Notebooks**: Recursive discovery in `./notebooks/*.ipynb` opened in the in-Studio notebook runner.
  - **Dashboards**: Match by dashboard names and widget titles.
  - **Jobs & Pipelines**: Match workflow DAGs and individual task names.
  - **Query History**: Search historical SQL executions from SQLite WAL logs with 1-click loading into the Monaco SQL Editor.
  - **SQL Warehouses**: Search compute profiles and active cluster endpoints.
* **Sub-Millisecond Response**: In-memory metadata caching delivering sub-millisecond search latencies (< 1ms).
* **Keyboard Navigation**: Full arrow key navigation (<kbd>↑</kbd> / <kbd>↓</kbd>), <kbd>Enter</kbd> to open, <kbd>Shift+Enter</kbd> to query table in editor, <kbd>Tab</kbd> to cycle categories, and <kbd>Esc</kbd> to close.

### 11. 📁 Workspace Browser & Native In-Studio Notebook Runner
* **Native In-Studio Notebook Execution (no separate Jupyter server)**:
  - **Direct In-Browser Cell Execution**: Execute any code cell directly inside the Data Kiln Works right-pane with the **▶ Run** button or the Jupyter keys: <kbd>Shift+Enter</kbd> runs and moves to the next cell (a new one after the last), <kbd>Ctrl+Enter</kbd> runs and stays, <kbd>Alt+Enter</kbd> runs and inserts a cell below. You can type on while a cell runs: the run writes only its own cell.
  - **Persistent Stateful Kernel Sessions**: Built-in `IPython` / `ipykernel` runner maintains live in-memory state across cell executions (variables, DataFrames, and imports persist from cell to cell).
  - **Pre-loaded notebook globals**: Native access to `spark` (SQLFrame session), `conn` (duckrun Delta session), `kiln` (`dbutils` is an older name that still works; `kiln.fs` ls / head / put / cp / mv / rm / mkdirs; `/Volumes/<catalog>/<schema>/<volume>/...` paths work there and in `spark.read`; in admin notebooks also in `df.write.csv` / `parquet` / `json`), `display()` (rich DataTables & HTML previews), and `%sql` / `%%sql` magics.
  - **Sequential "▶ Run All"**: Execute all cells in order with a single click, with live execution spinners and cumulative runtime tracking.
  - **Editable Cells**: A Monaco code editor per cell (Python, `%sql` cells as SQL, Markdown while editing a text cell; a plain text box when Monaco cannot load), auto-saving, and quick cell management (`+ Code`, `+ Text`, `Delete Cell`, `Copy Source`).
  - **Rich Multi-MIME Outputs**: Live output rendering for stdout/stderr console streams, interactive HTML tables, Matplotlib/Seaborn charts (`image/png`), and formatted tracebacks with ANSI code stripping.
  - **Automatic Disk Persistence**: Updates `.ipynb` files on the host filesystem immediately with captured outputs, execution counters (`In [N]:`), and user edits.
  - **Ask AI and Fix with AI**: describe a step in plain words and the notebook assistant writes ONE new code cell below (not run, marked *AI-written* until you change or run it); in a failed cell's error, *Fix with AI* replaces the cell's text with a corrected version as one undoable edit. The model gets your request, the code of the cells above (never outputs), the tables you may read with masked samples and, for a fix, the cell's text and error; same LLMs and rules as the SQL copilot (the local server for administrators and power users only). No usable answer = its reason, never a made-up cell.
  - **Kernel Management**: Live status indicator (`● Kernel: Idle`, `● Kernel: Busy`, `○ Kernel: Stopped`), one-click **Restart Kernel**, and **Clear Outputs**.
* **Workspace layout**:
  - Creates the folder layout in `./notebooks/`: `Users/{user}/` (user scratchpads) and `Shared/` (shared team transforms and utilities).
* **Two-Pane Workspace Workbench**:
  - **Left Pane (Hierarchical Tree Browser)**:
    - Expandable and collapsible directory tree with persistent open/closed state.
    - Live file filter search box to quickly locate notebooks and scripts across nested directories.
    - Type-specific icons: Jupyter Notebooks (`.ipynb`, purple), Python scripts (`.py`, blue), SQL scripts (`.sql`, green), and Folders (amber).
    - Quick actions per item: New Notebook inside folder, Rename, and Delete.
  - **Right Pane (In-Studio Workbench)**:
    - Dedicated interactive notebook environment, text/script viewer with one-click "Query in Monaco SQL Editor", and folder overview cards.
* **Workspace Management Operations**:
  - `+ New Notebook`: Creates valid `.ipynb` notebooks with Python 3 kernel metadata directly in the chosen folder.
  - `+ New Folder`: Creates nested subdirectories on the local filesystem.
  - `Upload`: Upload notebooks or scripts from your desktop directly into any workspace folder.
  - In-place renaming and deletion with confirmation safeguards and path traversal protection.
* **Per-user access**: every notebook, file and kernel endpoint requires a valid session and only serves `Users/<you>/` and `Shared/` (admins see everything). Kernels are per user, so two people opening the same Shared notebook never share variables. There is deliberately no JupyterLab server: one shared server saw every user's folder plus the warehouse files.
* **Running notebooks: only admins run in the studio**: a kernel in the studio container can read and write every catalog's table files, so neither catalog grants nor masking can be enforced inside it. By default (`GOVERNANCE_NOTEBOOK_EXECUTION=admin_local`) only admins no masking policy applies to get such a kernel; everyone else's notebooks, and their scheduled notebook jobs, run in the **notebook sandbox**, a separate container with no warehouse mount (see *Notebook sandbox* below), and keep their features through checked studio routes: SQL reads and writes (`spark.sql`, `%sql`, `CREATE TABLE AS`, `INSERT`, `DROP` ...: the SQL editor's own checks), `df.write.saveAsTable`, `mlflow` (runs, models, registry), and `kiln.fs` / `spark.read` on `/Volumes/...`. A notebook shows a *sandbox* badge. If the sandbox is not running, those users can open and edit notebooks but not run them.
* **Universal Search (`Ctrl+P`) Deep-Linking**: Selecting any notebook result in Universal Search opens it immediately in the interactive in-studio notebook runner.

### 12. 🎨 Data Kiln Works UI/UX & Themes
* **Workspace Default Landing & Session Persistence**: Page reloads now land directly on the **Workspace Browser** instead of Catalog Explorer. Active view state is stored in `localStorage` (`dbx_current_view`), ensuring browser refreshes never lose your active tab.
* **Dark / Light Mode Theme Switcher**: Top navigation header features an instant theme toggle (<i class="ph ph-sun"></i> / <i class="ph ph-moon"></i>) with FOUC prevention, persistent preference storage in `localStorage` (`dbx_theme`), and live Monaco SQL editor theme switching (`vs-dark` vs `vs`).

### 13. ⚙️ Compute & Engine Monitor
* Active DuckDB engine version, duckrun adapter version, total registered catalogs, and active tables.

### 14. 🏛️ Data Governance & Interactive Lakehouse Lineage
* **Access**: tables, jobs, saved queries and dashboards appear only for people who may see them. The SQL of an editor query is only returned to its author, admins and power users; links between readable tables stay for everyone.
* **Column lineage**: select a table in the lineage view and click one of its columns to see where its data comes from and which columns are built from it, through every step (SQL editor statements, job SQL tasks, dbt models; file ingestion pipelines and streams are named as the source). A statement that cannot be followed column by column is marked "not traced" instead of guessed; a link to a table you may not read is left out. Notebooks are not traced.
* **Automated AST Pipeline Parsing**: `sqlglot` DuckDB dialect parser continuously extracts lineage edges from SQL `CREATE TABLE AS SELECT`, `INSERT INTO`, `MERGE INTO`, `SELECT ... FROM read_csv/read_parquet`, jobs, and Dashboards into an embedded SQLite graph store.
* **5-Stage Medallion Dependency DAG**: Visualizes end-to-end data lifecycle across `1. Sources & Files` $\rightarrow$ `2. Bronze Layer (Raw)` $\rightarrow$ `3. Silver Layer (Cleaned)` $\rightarrow$ `4. Gold Layer (Business Aggregates)` $\rightarrow$ `5. Dashboards & BI`.
* **Global Lineage Explorer & Search**: Dedicated navigation link (`/lineage`), stage column filtering, real-time node search, and Slide-over Node Inspector displaying full schema metadata, upstream sources, downstream consumers, and direct navigation links.
* **In-Catalog Table Lineage View**: The table detail view includes a dedicated **Lineage Graph** tab highlighting the active focus table with connected upstream inputs and downstream targets.
* **Automated Blast Radius (Impact Analysis)**: One-click downstream impact analysis calculates every dependent table, pipeline, and BI dashboard that would be affected by schema changes or upstream disruptions.

### 15. ⏱️ Delta Lake Time-Travel Visual Diff & 1-Click ACID Restore
* **Visual Diff Engine**: Instant sub-second comparison between any two historical Delta Lake transaction log commits (`vA` $\rightarrow$ `vB`).
  - **KPI Metrics**: Total historical rows, target rows, net row diff, added rows count, deleted rows count.
  - **Row Mutations**: Interactive paginated tables displaying exact added rows (green `+`) and removed rows (red `-`).
  - **Schema Evolution Detection**: Automated detection of added columns, removed columns, and mutated data types between Delta versions.
* **1-Click ACID Rollback**: Roll back any table to a historical version with zero data copying or destructive file deletion. Powered by `deltalake.DeltaTable.restore()`, this appends an immutable, audited `RESTORE` transaction commit into the Delta Lake transaction log (`_delta_log/`). The same in SQL (`web/sql_restore.py`): `RESTORE TABLE catalog.schema.table TO VERSION AS OF 3` or `... TO TIMESTAMP AS OF '2026-12-01 10:00'` (`TABLE` and `TO` optional), with the button's rule: write access to the table, never a read-only catalog.
* **Delta History Actions**: One-click **Diff** inspection, snapshot **Query** generation (`SELECT * FROM catalog.schema.table VERSION AS OF N`), and instant **Restore** confirmation modal directly within the table history.
* **Time travel in SQL** (`web/time_travel_sql.py`): `FROM t VERSION AS OF 3`, `FROM t TIMESTAMP AS OF '2026-12-01 10:00'` (UTC unless the text has an offset; also `TIMESTAMP '...'` and `current_timestamp - INTERVAL 1 HOUR`) and the same as `AT (VERSION => 3)` / `AT (TIMESTAMP => ...)`, anywhere a table name goes: joins and `EXCEPT` of two versions, `CREATE TABLE ... AS SELECT` from an old version, dashboards, alerts, jobs and the Postgres gateway. The old version is read with the rights of the table and **today's masks and row filters**, from a checked copy of its log. A version that does not exist, history that was cleaned up (VACUUM), a time before the first version and anything that is not a Delta table of the lakehouse are clear errors. Tables in an S3 bucket work too: their old version is read from the studio's checked copy of their log, never from the bucket's own log `RESTORE` works on them as well.
* **Change feed in SQL**: `SELECT * FROM table_changes('warehouse.dbo.orders', 3 [, 7])` (versions or times) gives the rows each version inserted and deleted, with `_change_type` (`insert` / `delete`; an update is a delete of the old row plus an insert of the new one), `_commit_version` and `_commit_timestamp`. It works on every Delta table (no change data feed setting needed): each version is compared with the one before, so it costs two scans per version and covers at most 50 versions per call; versions without data changes (OPTIMIZE, VACUUM) are skipped. Governed like the table: today's masks and row filters apply, so a change only in a masked column is not shown.
* **Time travel in notebooks**: the SQL above in `%sql`, `spark.sql` and `conn.sql`, and `spark.read.option("versionAsOf", 2)` / `.option("timestampAsOf", "...")` with `.table(...)`. Sandboxed kernels have the studio answer it (governed as in the SQL editor); an admin's own kernel rewrites it itself (`web/kernel_time_travel.py`) and also reads `.format("delta").load(<folder>)` at a version. An admin's kernel has no bucket credentials, so a query on a bucket catalog (current or old version) is sent to the studio's read-only `POST /api/kernel/sql` and answered as that admin, governed like the SQL editor.

* **Delta Shallow Clone** (`web/table_clone.py`): `CREATE [OR REPLACE] TABLE [IF NOT EXISTS] t SHALLOW CLONE src [VERSION AS OF n | TIMESTAMP AS OF '...']` from the SQL editor, a **Clone** button in the Catalog explorer, or `POST /api/table/{schema}/{table}/clone`. The clone is a new Delta table with its own log (version 0 is an audited `CLONE` commit) that shares the source's Parquet files, so it copies no data and costs no storage until it diverges.
  - **Hard links rather than path references**: neither delta-rs nor DuckDB follows an absolute path into another table, and a reference-based clone breaks when the source is vacuumed. Hard-linking the immutable data files keeps the clone an ordinary table for every reader and keeps it valid if the source is vacuumed, rewritten or dropped. Requires local catalogs on one filesystem; tables with deletion vectors or row tracking are refused; file statistics are preserved exactly; works on partitioned tables, at any version still covered by the log, and for a clone of a clone.
  - **Governed**: a user a masking or row-filter policy applies to cannot clone (it would hand them the raw files). Everyone else's clone receives the source's effective tags, including schema/catalog-inherited ones, before it exists, so policies keep applying to it.

### 16. ⚡ Visual Query Execution Profiler (DuckDB Vectorized Plan Inspector)
* **Vectorized Execution Tree**: Inspect DuckDB physical operator trees (Delta Scans, Hash Joins, Hash Group-By Aggregations, Filters, Order-By Sorts, and Projections) rendered with hierarchical visual indentation and category color-coding.
* **Automated Bottleneck Detection**: Automatically detects and highlights the slowest operator consuming the highest percentage of query latency, accompanied by a prominent warning banner and actionable performance diagnostics.
* **Rich Operator Telemetry**:
  - Cardinality & Selectivity: Input rows vs. output rows and filter selectivity ratios.
  - Granular Timings: Execution time per operator (in $\mu$s, ms, or s) and cumulative query time percentage.
  - Delta Lake Pruning Metrics: File pruning statistics (e.g. `Scanning Files: 1/4`) showing vectorized file skipping.
  - Expandable Node Details: Deep inspection of internal DuckDB expressions, hash keys, aggregate functions, and projection lists.
* **Dual Integration Points**:
  - **Monaco SQL Editor**: Dedicated **⚡ Profile** toolbar button, "Table" vs. "Query Profile" results tabs, and instant latency pill.
  - **Query History & Audit Log**: **Profile** action button on every historical query and interactive plan tree in the Query Execution Details modal.

### 17. 📊 Interactive Dashboard Parameters & Cross-Filtering
* **Global Parameters Toolbar**: Top filter ribbon on Dashboards featuring dynamic category dropdowns (`department`, `sector`, `category`), quick date range presets (`All Time`, `Last 7D`, `Last 30D`, `YTD`), and instant filter reset.
* **Dynamic Warehouse Discovery**: Dropdowns automatically query distinct dimension values from underlying Delta Lake warehouse tables without manual configuration.
* **Interactive Chart Cross-Filtering**: Direct click-to-filter on chart widgets (bar charts, pie charts, donut charts). Clicking any segment automatically applies the clicked dimension as an active filter across all widgets on the dashboard.
* **Active Filter Pills & Reset**: Visual badge displaying active cross-filtered dimensions with 1-click dismissal (`×`) and a global **Reset Filters** action.
* **Safe Parameter Substitution**: Backend SQL parameter compiler supports `:param` and `{{param}}` syntax with parameterized sanitization and null-safe execution (`(:param IS NULL OR col = :param)`).

### 17b. 🧩 Apps (dashboards with pages, typed parameters and text) 
* **An app is a dashboard with pages.** Parameters (text, number, date, choice, or a table picker filled from the catalogue), several pages, KPI/chart/table widgets, markdown text blocks. **No author code runs anywhere**: an app is data (a JSON spec), drawn by the same fixed dashboard renderer, so there is nothing to inject. Text is escaped before the few allowed markdown forms (bold, code, headings, lists, https links) are applied.
* **Apps catalogue** (sidebar > Apps): your apps, three clonable **samples** (Sales explorer, Customer segments, Table explorer; they use generated data, so they work on any warehouse) and, for admins/power users, uploaded static HTML apps (sandboxed iframe, see `web/apps.py`).
* **Typed binding, not string pasting.** A declared parameter is validated for its type (number parsed, date parsed, choice checked against its list, text length-capped) and rendered as a literal; the placeholder scanner skips string literals, quoted identifiers, comments and `::` casts. A table-picker value must be one of the offered names. Saving an app checks that every query is one read-only `SELECT` and that every `:name` is declared.
* **Runs as the viewer.** Masking, row filters and catalog/table access apply to whoever is looking (not the author); the dashboard list, read, query, export and edit endpoints now enforce dashboard permissions (viewer / editor / owner), which they did not before. Click a bar or slice to set a parameter; export any widget (CSV, Excel, Parquet, JSON) with the page's current values.
* **Forms that write rows (apps only).** A *Form* block adds a row, or adds or changes one by its key; an *Editable table* shows the rows of a query with Edit / Delete buttons that open an update or delete form for that row. The author picks the table and, per column, a field (type from the column, optional choices, limits), the key, or a value the server fills in (`$user`, `$now`, `$app`, `$form` or a fixed value). Every submit runs **as the viewer**: they need WRITE on the table, a masked column is refused, and users with masks or row filters may write only when an admin allowed it on that form (and then only rows they can see, which must stay inside their filter). One Delta commit per submit, tagged with the app, form, user and request id; a double click or a retry writes once; a row changed meanwhile is refused with "reload". *Test as me* checks a form without writing. Plain dashboards, the supplier portal, the embedded view and exports never write and show no forms. Dashboards themselves stay read-only.
* Design notes: `proposals/declarative-apps.md`, `docs/superpowers/specs/2026-12-28-app-forms-design.md`.

### 18. 🧠 Monaco Context-Aware Autocomplete
* **Live Catalog Metadata Ingestion**: Dynamically indexes all catalogs, schemas, tables, and column schemas with data types (`BIGINT`, `VARCHAR`, `TIMESTAMP`, etc.) from DuckDB and the catalog via fast in-memory caching.
* **Clause-Aware Completion**:
  - Automatically suggests tables and views (with row count and column previews) after `FROM`, `JOIN`, `INTO`, or `TABLE`.
  - Prioritizes table columns (with data types) after `SELECT`, `WHERE`, `GROUP BY`, `ORDER BY`, `HAVING`, and `ON`.
  - **Rich DuckDB Function Snippets**: Autocompletes analytical, mathematical, date, and Delta Lake time-travel functions (`ROUND`, `DATE_TRUNC`, `COUNT(*)`, `delta_scan`, etc.) with multi-stop tab navigation.
  - Scoped column completion on table or alias dot-access (e.g. `silver_employees.` or `emp.`).

### 19. ✨ Inline Copilot (<kbd>Ctrl+I</kbd>)
* **Keyboard-First In-Editor Assistant**: Invoked via <kbd>Ctrl+I</kbd> / <kbd>Cmd+I</kbd> or the **✨ Copilot** button in the SQL Editor toolbar.
* **Schema-Injected NL-to-SQL Synthesis**: Translates natural language requests into production-grade DuckDB SQL using active Lakehouse table definitions, column types, and editor context.
* **Multi-Model Provider Negotiation**: Compatible with local LLMs (Ollama `qwen2.5-coder`, `llama3.2`, LM Studio), remote cloud APIs (OpenAI, Gemini, Claude), and the `ai_query` server for admins and power users. Without an LLM it says so and writes nothing: it never invents a query. With Ollama or LM Studio it waits up to `LLM_TIMEOUT_SECONDS` (300) and lets the model write `LLM_MAX_TOKENS` (4096) tokens, its thinking included: a model that thinks first, on a slow machine, needs both.
* **Interactive Action Workflow**:
  - Monospace SQL preview block with syntax styling and plain English logic explanations.
  - One-click insertion options: **Insert at Caret** (<kbd>Enter</kbd>), **Replace Query** (<kbd>Shift+Enter</kbd>), and **Run Immediately** (<kbd>Ctrl+Enter</kbd>).

### 20. 🌐 External Storage & DB Mounts (Zero-Copy Lakehouse Federation)
* **Zero-Copy Cross-Database Federation**: Query external operational databases and object storage buckets directly inside DuckDB as attached catalogs without ETL pipelines or data duplication.
* **Native Connector Support**:
  - **PostgreSQL**: Vectorized federation via DuckDB's native `postgres` extension (`ATTACH 'dbname=... host=... user=...' AS pg_local (TYPE postgres)`). Allows instant zero-copy queries against live relational tables and pgvector stores.
  - **S3 / MinIO / Garage S3**: Direct object storage queries via DuckDB's native `httpfs` extension and S3 secrets configuration (`CREATE SECRET (TYPE s3, KEY_ID '...', SECRET '...', ENDPOINT '...', URL_STYLE 'path')`). Exposes remote Parquet/Delta buckets as first-class schemas.
  - **SQLite**: Local relational database attachment (`ATTACH '/path/to/db.sqlite' AS sqlite_db (TYPE sqlite)`).
  - **Microsoft Fabric OneLake**: a Lakehouse mounted read-only as a catalog through a service principal (`web/onelake.py`); its managed tables under `Tables/<table>` become the catalog's tables. For testing against an emulator, `POST /api/catalogs/onelake/mount` also accepts an optional `authority` (a non-Microsoft sign-in authority) and `ca_cert_pem` (trusted container-wide while mounted); neither is needed for a real tenant. Verified end to end against [fabric-emulator](https://github.com/calvinchengx/fabric-emulator).
  - **Azure Blob Storage / Google Cloud Storage**: mounts used as file ingestion sources (`azure://`, `gcs://`), not yet queryable as catalogs.
* **3-Level Namespace Integration**: Mounted external databases automatically populate the catalog hierarchy (`pg_local.public.demo_data`, `garage_s3.localspark.demo_metrics.parquet`) alongside local Delta Lakehouses, complete with catalog type badges (`POSTGRES`, `GARAGE S3`, `SQLITE`).
* **Interactive Mount Manager**:
  - Dedicated **Mount** modal in the catalog toolbar with multi-database tab configuration.
  - Live connection testing (`POST /api/mounts/test`) validating credentials and discovering remote tables/files before mounting.
  - Active mount registry management (`warehouse/.metadata/storage_mounts.json`, credentials encrypted) with auto-attachment across all SQL warehouse sessions.
* **Monaco SQL & Copilot Autocomplete**: Tables and columns from external mounts are automatically indexed into Monaco Editor context-aware autocomplete and Copilot prompts for seamless cross-database joins (`SELECT * FROM warehouse.dbo.silver_employees e JOIN pg_local.public.demo_data p ON e.id = p.id`).

### 21. 🤖 MLflow Model Registry & Local Scoring
* **A prediction or an error**: predictions come from the chosen model version, never from a substitute. Your own scikit-learn, XGBoost
  and LightGBM models run only in the `model-runner` container (no network, no data, no keys, one process and user per model file),
  because loading a model file runs its code. Missing inputs are never filled in, and a failed prediction stops a SQL query. The two sample models are demo formulas and are labelled as such.
* **Explaining a prediction**: `ai_explain(model, features)` answers JSON with the model's prediction and each input's SHAP contribution
  (largest first; `base_value` + the contributions = the model's own output, in the unit `explains.measure` names), computed from the
  model's trees in the model runner. Tree models only (xgboost, lightgbm, scikit-learn trees and forests); any other model, a sample
  formula, or an explanation that does not add up stops the query with the reason.
* **Model functions in notebooks too**: `predict()`, `predict_score()`, `ai_predict()`, `ai_score()`, `ai_classify()`, `ai_explain()` and
  `ai_query()` with a registered model work in `%sql` and `spark.sql(...)` in every notebook, on warehouse tables, DataFrames and plain
  values, with the SQL editor's answers and errors. The studio scores them, a batch of rows per call (`ai_query` with an LLM stays in the SQL editor).
  `%sql` is DuckDB SQL (features as `{'income': income}`); `spark.sql(...)` is Spark SQL (`named_struct('income', income)`).
* **`ai_query` with a local LLM**: `ai_query('<model>', <text>)` in the SQL editor asks a local OpenAI-compatible server (an IP address on a
  private network, NetBird or this machine; never a cloud key), for admins and power users only, with only the models an admin allowed,
  at most 100 calls and 300 s per query (`AI_QUERY_MAX_CALLS`, `AI_QUERY_TIMEOUT`). Masks and row filters apply before a value is sent.
* **Text AI functions** (same rules as `ai_query`): `ai_classify(text, ['complaint', 'question', 'praise'])`, `ai_summarize(text [, max_words])`,
  `ai_translate(text, 'de')`, `ai_analyze_sentiment(text)` (positive / negative / neutral / mixed) and `ai_extract(text, ['name', 'date'])` (JSON
  with exactly those keys). The model's answer is checked; one that does not fit fails the query instead of being guessed. An optional last
  argument `{'model': '<allowed model>', 'max_calls': 500}` picks another allowed model and raises the query's call limit (the time limit grows
  with it, 300 s per 100 calls), up to `AI_QUERY_MAX_CALLS_CEILING` (1000) and `AI_QUERY_TIMEOUT_CEILING` (1800 s); `ai_query` takes it too.
* **Enterprise Model Governance & Versioning**:
  - Register machine learning models with multi-version lifecycle tracking (`v1`, `v2`, `v3`).
  - Model metadata tracking: Model flavors (`xgboost`, `lightgbm`, `sklearn`, `python_function`), training run IDs, registration timestamps, and evaluation metrics (`accuracy`, `auc_roc`, `f1_score`).
  - Stage governance: Transition model versions between stages (`None`, `Staging`, `Production`, `Archived`) with automated live routing to the active `Production` version.
* **In-Process HTTP Scoring Endpoint**:
  - Real-time scoring endpoint (`POST /api/models/{name}/score`): the studio passes the model file to the `model-runner` container and never loads it itself.
  - Flexible payload formats: Pandas-compatible DataFrame records (`{"dataframe_records": [...]}`), split format (`{"dataframe_split": {"columns": [...], "data": [...]}}`), `{"inputs": [...]}` or `{"instances": [...]}`, always with the names of the inputs.
  - Serving lifecycle: *Pause Endpoint* refuses every call (score URL, SQL model functions, notebooks) until *Start Endpoint*; a request counter.
  - Stop when idle: the model is loaded on the first call and stopped after a time without calls (per endpoint: the default 10 min, 5, 30,
    60 min or off); the next call starts it again and reports `cold_start_s`. The card shows Running / Stopped when idle / Paused and the
    last cold start.
* **Interactive In-Studio Scoring Playground**:
  - Test inference queries interactively without leaving Data Kiln Works.
  - 1-click test scenario presets (e.g. *High Risk Attrition*, *Low Risk / Retained*, *Imminent Failure*, *Healthy Machine*).
  - Live JSON payload editor with real-time model evaluation cards and raw JSON prediction trees.
  - One-click **Copy cURL Command** for seamless terminal or API integration testing.

### 22. ⚡ Ray Distributed Compute Engine & Kubernetes Scaling Strategy
* **Ray-Native Dynamic Compute Orchestration**:
  - Eliminates privileged Docker socket mounts and static worker containers.
  - Stateful [`DuckDBWorkerActor`](web/ray_engine.py) pools mapped per SQL Warehouse with isolated memory caps (`max_memory`), thread allocations (`threads`), and in-memory catalog mounting.
  - Managed by [`RayClusterManager`](web/ray_engine.py) singleton with round-robin query dispatch and cluster telemetry tracking.
* **Sub-Second Horizontal Scaling on the Fly**:
  - Scale compute workers up, down, or to zero directly from the UI or API (`[-] N w [+]`) in **< 20 milliseconds** without restarting containers or interrupting active sessions.
  - Persistent state synchronization in `warehouse/.metadata/sql_warehouses.json`.
* **Distributed Map-Reduce / Scatter-Gather over Delta Lake**:
  - Parallel partition scanning via [`execute_distributed_delta_scan()`](web/ray_engine.py).
  - Inspects Delta transaction logs (`DeltaTable.file_uris()`), slices Parquet files into balanced chunks, executes vectorized DuckDB scans across workers in parallel, and merges Apache Arrow tables with zero copy (`pyarrow.concat_tables`).
  - Tested execution latency: **6.77 ms** for distributed partition scan.
* **REST APIs & Studio Dashboard Controls**:
  - `GET /api/compute/ray/status`: Cluster health, active nodes, CPU cores, memory RSS, and Plasma object store stats.
  - `POST /api/compute/ray/start` & `POST /api/compute/ray/stop`: Lifecycle controls for Ray cluster and worker actor pools.
  - `POST /api/compute/warehouses/{id}/scale`: Dynamically scales target worker count (`{"target_workers": N}`).
  - `POST /api/compute/warehouses/{id}/distributed-query`: Parallel scatter-gather execution across Delta Parquet files.
  - Dedicated Ray Dashboard monitor in SQL Warehouses view with dynamic steppers, telemetry metrics, and test scan trigger.

#### 🌐 Kubernetes Cluster Deployment & Sizing Strategy (Generic Guide)

When deploying Data Kiln Works on a Kubernetes cluster (e.g. **k3s**, **microk8s**, **vanilla Kubernetes**, **EKS**, or **KubeRay**), the resource configuration is **strictly dependent on the physical resources available across your Kubernetes worker nodes**.

##### 1. The Heterogeneous Cluster Reality
Real-world Kubernetes clusters (especially edge, on-premise, or homelab environments) rarely consist of identical machines. They frequently feature a **heterogeneous mix**:
* **Mixed CPU Architectures**: ARM64 / ARMv8 (e.g. Raspberry Pi 4/5, Ampere Altra, Apple Silicon) alongside x86_64 (Intel Xeon, AMD EPYC, Intel NUCs). **CI builds and tests x86_64 only. ARM64 has not been tested**, and an image built on x86_64 does not run natively on an ARM64 node: that needs an image built for ARM64. The ARM64 rows below are sizing examples, not tested hardware.
* **Varying Memory Capacities**: Nodes with 8 GB, 16 GB, 32 GB, or 64 GB+ RAM.
* **Varying CPU Cores**: Nodes with 4, 6, 8, or 16+ cores.

##### 2. The "Lowest Common Denominator" (LCD) Compute Pod Sizing Model
Rather than configuring a single monolithic Ray worker pod sized to fill an entire physical machine (which would fail to schedule on smaller nodes in a heterogeneous cluster), the recommended strategy is to define a modular, atomic **Lowest Common Denominator (LCD) Ray Worker Pod**:

> **Recommended LCD Unit:** **`1 Ray Worker Pod = 2 vCPU, 4 GB RAM`**  
> *(or `2 vCPU, 3 GB RAM` if running tight 8 GB nodes)*

By sizing worker pods to the lowest common denominator, **Kubernetes' default scheduler automatically bin-packs the optimal number of Ray workers onto each node according to its capacity**:

| Kubernetes Node Spec | Hardware Example | Ray Worker Pods Scheduled | Total Node Compute Allocated | Headroom Left (OS, k3s, Flannel, Kubelet) |
| :--- | :--- | :---: | :--- | :--- |
| **4 Cores, 8 GB RAM** | Raspberry Pi 4/5, Thin Client | **1 Pod** | 2 vCPU, 4 GB RAM | 2 vCPU, 4 GB RAM |
| **6 Cores, 16 GB RAM** | Hexa-Core AMD Ryzen / NUC | **2 Pods** | 4 vCPU, 8 GB RAM | 2 vCPU, 8 GB RAM |
| **8 Cores, 32 GB RAM** | 8-Core Intel Xeon / Apple Silicon | **3–4 Pods** | 6–8 vCPU, 12–16 GB RAM | 2 vCPU, 16 GB RAM |
| **16 Cores, 64 GB RAM**| Dual Xeon / High-Density Server | **6–7 Pods** | 12–14 vCPU, 24–28 GB RAM | 2–4 vCPU, 36 GB RAM |

##### Why LCD Sizing is Superior for Heterogeneous Compute:
1. **Zero Node-Affinity Complexity**: You do not need custom node-selector rules or separate deployments per machine type. A single `Deployment` or `KubeRay` manifest scales seamlessly across all nodes.
2. **Superior Memory Isolation & Fault Tolerance**: If an intense analytical query exhausts memory in one DuckDB actor, only that single 4 GB pod restarts, without impacting the rest of the node.
3. **Vectorized Thread Efficiency**: Multiple smaller DuckDB instances (each with 2 dedicated threads) process morsels with lower thread synchronization overhead than a single monolithic 16-thread DuckDB process.
4. **Shared object store**: results travel back through Ray's own object store, so no extra transport is needed between the pods.

##### 3. Kubernetes Configuration & Manifests
To deploy Data Kiln Works with Ray on Kubernetes:

* **Environment Variables**:
  - `RAY_ADDRESS`: Set to `ray://<ray-head-service>:10001` when connecting to a remote KubeRay cluster, or omit for single-pod embedded mode (`local://embedded`).
  - `WAREHOUSE_DIR`: Point to a shared PersistentVolumeClaim (NFS, Ceph, Longhorn, or MinIO S3 bucket) accessible by all workers.

* **Sample Ray Worker Kubernetes Deployment (LCD Sizing)**:
```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ray-worker-lcd
  namespace: datakilnworks
spec:
  replicas: 6  # Adjust based on total cluster LCD capacity
  selector:
    matchLabels:
      app: ray-worker
  template:
    metadata:
      labels:
        app: ray-worker
    spec:
      containers:
      - name: ray-worker
        image: localspark-lakehouse-notebook:latest
        command: ["ray", "start", "--address=ray-head:6379", "--block"]
        resources:
          requests:
            cpu: "2"
            memory: "3.5Gi"
          limits:
            cpu: "2"
            memory: "4Gi"
        volumeMounts:
        - name: warehouse-storage
          mountPath: /workspace/warehouse
        - name: dshm
          mountPath: /dev/shm
      volumes:
      - name: warehouse-storage
        persistentVolumeClaim:
          claimName: lakehouse-shared-pvc
      - name: dshm
        emptyDir:
          medium: Memory
          sizeLimit: 1Gi  # Fast Plasma object store buffer
```

### 23. 🔐 Enterprise Authentication Frameworks (LDAP, OIDC, SAML 2.0 & RBAC)
* **Centralized Identity & Access Management (IAM)**:
  - Configure corporate identity providers under **Platform Settings > Authentication**.
  - Passwords hashed with salted `PBKDF2-HMAC-SHA256` with server-side sessions in an HttpOnly cookie (`localspark_session`).
  - **Env-var-driven bootstrap, not hardcoded credentials**: a brand-new, empty warehouse volume seeds no accounts on its own. It reads a single admin account from `INIT_ADMIN_USERNAME` / `INIT_ADMIN_PASSWORD_HASH` / `INIT_ADMIN_DISPLAY_NAME` (the hash is generated with `python -m web.auth hash-password`, so a plaintext password never needs to touch `.env` or a config file), and refuses to start if none is configured — there would be no way to log in. This only ever runs once, against a genuinely empty `users` table; an already-seeded warehouse (including every existing deployment) is completely unaffected regardless of what these variables are set to. The bootstrap admin (and any account whose password an admin resets on their behalf) is forced to change that password on first login — enforced server-side, not just hidden in the UI, so a direct API call can't skip it.
* **LDAP & Active Directory Integration** (`web/ldap_auth.py`; real bind/search/sync, not a stub):
  - Login for an unknown or LDAP-provisioned username does a real service-account bind, searches for the user (username filter-escaped against LDAP injection), then re-binds *as that user's DN* with the password given — the actual credential check, so a directory-side password change or account lock takes effect on the next login, never a cached hash.
  - Group membership (reverse search, `member`/`uniqueMember`, configurable) maps to a role via `admin_group` / `power_user_group` / `default_role`; the local account is created or updated with `auth_source='ldap'` and a random password hash nobody knows, so it can only ever authenticate through LDAP. An existing **local** username is always refused here first, so an LDAP login attempt can never take over a local account.
  - **Sync group & role groups**: set `sync_group` (a group DN, e.g. `cn=datakilnworks,...`) and only its members can log in, get discovered by sync, or stay active — login is refused for other directory users, bulk sync skips them, and a re-sync deactivates an account that left the group. Empty means everyone under the user search base. `admin_group` / `power_user_group` / `user_group` map directory groups to the local roles (first match wins); a member of `sync_group` in none of them gets `default_role`, never a silent skip.
  - **Sync**: `POST /api/auth/frameworks/ldap/sync` (or the *Sync LDAP Users Now* button) provisions every directory user under the user search base who has never logged in yet, re-resolves every already-known LDAP account's role against the directory, and deactivates one locally if its directory entry is gone. An existing local (or already-provisioned LDAP) username is always left untouched, never overwritten.
  - **Test Bind & Search** (beyond the existing TCP/TLS-only *Test Connection*) does the real service bind and a bounded search, for a config that is actually usable, not just reachable.
* **TOTP Two-Factor Authentication** (`web/mfa.py`, RFC 6238; any authenticator app):
* **Passkeys and security keys (WebAuthn)** (`web/webauthn_auth.py`, `webauthn` package): register fingerprint / face / hardware-key credentials (password-confirmed), use them as the **second factor** after the password or for **passwordless sign-in** (user verification required, so it is multi-factor by itself). Counts for the two-factor policy, checks origin, RP id, signature and the signature counter (clone detection), single-use server-side challenges; not for OIDC/SAML accounts. **Passkey-only accounts** (local or LDAP; no password; an administrator issues a single-use, expiring, hashed enrolment link; user-verified first passkey; passkey re-confirmation; the last passkey cannot be removed); autofill sign-in in the username field; an administrator's **attestation policy** (accept any / record the model / require a verified, optionally approved model against pasted trust roots), including a **per-role hardware requirement** (e.g. mandatory hardware security keys for administrators) even when the policy stays lenient for everyone else. A **FIDO Metadata Service cache** (`web/fido_mds.py`) adds the model's real name, certification status and, importantly, whether the FIDO Alliance has revoked it -- a revoked model is refused at registration unconditionally. `WEBAUTHN_RP_ID`, `WEBAUTHN_ORIGINS`, `WEBAUTHN_PASSWORDLESS`.
  - Self-service from the user menu → *Two-factor authentication*: scan a QR code (rendered in the browser; the secret never goes to a third party), confirm with a first code, and receive 10 single-use backup codes, shown once.
  - Applies to password sign-ins (local and LDAP accounts). Login becomes two steps: the password returns only a 5-minute token that is *not* a session; `POST /api/auth/login/mfa` with a code (or backup code) issues the session. OIDC accounts are excluded, since their identity provider owns the second factor.
  - Codes are single-use (replay-protected), accepted ±1 step for clock drift, and 5 wrong codes lock the second factor for 5 minutes. The secret is encrypted at rest (key `mfa.key` in the secrets folder `DKW_SECRETS_DIR`, mode 0600), backup codes are stored as HMACs, and no user endpoint returns either.
  - Turning MFA off or regenerating backup codes needs a current code (plus the password for local accounts), so a stolen session alone can't remove it. An administrator can switch off another user's MFA from Users & IAM when a device is lost.
  - **SCIM 2.0 provisioning** (`web/scim.py`, `/scim/v2/Users|Groups`, Users & IAM > Provisioning (SCIM)) for Entra ID / Okta: create/update/deactivate/delete users and groups mapped onto local ones. Bearer tokens (shown once, SHA-256 hashed, revocable, expiring), off by default. **SCIM only sees and changes what it created** (`users.scim_managed`, groups with source `scim`): local accounts, the admin, LDAP users and hand-made groups are invisible (404) and collisions are refused (409). Users are created for the chosen sign-in provider (OIDC or SAML) and OIDC/SAML logins no longer change their role or name. Roles = default role, optional `roles` attribute and IdP-group-to-role mapping, **capped by a max role (default power_user)** so a compromised token cannot mint admins. Filters (`eq ne co sw ew pr and or not`), paging, Entra and Okta PATCH dialects, soft delete + restore on re-provision, immutable userName, groups with SCIM-owned members only (manual members untouched), audit `SCIM_*`. Tests: `scratch/test_scim.py`, `scratch/verify_scim_ui.py`.
  - **IP allowlist** (`web/ip_allowlist.py`, `_ip_allowlist_gate` middleware; Users & IAM > Network access): per-deployment CIDR rules (IPv4/IPv6, mapped addresses normalised) in mode off / monitor / enforce, applied to every request before anything else (UI, login, SSO callbacks, /docs). **Trusted-proxy setting**: `X-Forwarded-For` is read only when the TCP peer is a declared proxy (setting or `TRUSTED_PROXIES`), from the right, skipping proxies, first other hop = client; untrusted peers are judged by themselves, garbage fails closed, `/0` refused. Loopback without forwarding headers and the sandbox's `/api/sandbox/*` calls always pass. Lock-out guards (a change that blocks the acting admin under the new proxy settings is refused, empty enforce refused), `IP_ALLOWLIST_OVERRIDE=off` break-glass, in-memory activity list, audit `IP_ALLOWLIST_UPDATE`. The studio now starts with `uvicorn --no-proxy-headers`. **Per-user / per-role network policies** on top: restrict one account, or every account of a role, to chosen address ranges, independently of the global list's own mode; a user's own policy wins over their role's, and it only ever applies once a session exists (a blocked account can still see why and sign out). Tests: `scratch/test_ip_allowlist.py`, `scratch/test_network_policy.py`, `scratch/verify_ip_allowlist_ui.py`.
  - **Two-factor policy** (`web/mfa_policy.py`; Users & IAM > Two-factor policy): an administrator can *require* MFA for chosen roles with a **grace period**. Covers accounts this studio authenticates (local, LDAP); OIDC/SAML accounts are excluded and counted separately. Grace: reminder in the UI; after the deadline the API refuses everything except enrolment (`_mfa_policy_gate` middleware, same shape as the forced password change), and a covered user cannot turn MFA off. Per-user **extension** and **exemption** (reason required), all audited (`MFA_POLICY_UPDATE`, `MFA_EXEMPT`, `MFA_EXTEND`). Guards: the acting admin must be enrolled before turning it on, and `MFA_POLICY_OVERRIDE=off` in the environment suspends enforcement (break-glass). **MFA stats**: covered, enrolled %, grace, overdue, exempt, SSO, per role, enrolments per week, who needs attention. API: `/api/mfa/policy`, `/api/mfa/stats`, `/api/users/{id}/mfa/exempt|extend`. Tests: `scratch/test_mfa_policy.py`, `scratch/verify_mfa_policy_ui.py`.
* **OIDC & OAuth 2.0 Providers** (`web/oidc_auth.py`; a real authorization-code flow, not a stub):
  - Federate logins with Azure AD, Okta, Keycloak, or Google Identity. A **Sign in with <provider>** button appears on the login screen once OIDC is enabled with an issuer and client ID; register `redirect_uri` (default `http://localhost:8891/api/auth/oidc/callback`, editable) with the provider.
  - Auto-discovery via `.well-known/openid-configuration` (the document's `issuer` must equal the configured one). PKCE (S256) always, plus `state` and `nonce`; the attempt is remembered only in a short-lived signed HttpOnly cookie. Public clients (no secret) work.
  - The ID token is verified against the provider's JWKS with an asymmetric-algorithm allow-list (never `none`/HS256), and `iss`, `aud`/`azp`, `exp` and `nonce` are checked. Username comes from `username_claim` (default `preferred_username`, else a *verified* email); role from `admin_claim` with `admin_value` / `power_user_value` (userinfo is consulted if the claim isn't in the ID token), else `default_role`.
  - Accounts are created with `auth_source='oidc'` and no usable password. An existing local or LDAP username, a deleted account, or one an administrator deactivated is always refused: an OIDC login can never take over or reactivate an account. Roles are refreshed on each login (there is no background sync for OIDC).
* **SAML 2.0 Single Sign-On** (`web/saml_auth.py`; this studio is the Service Provider, built on `python3-saml`, verified against a real Keycloak):
  - **Sign in with <provider>** button once SAML is enabled with an IdP entity id, SSO URL and signing certificate. *Import from metadata URL* in Settings > Authentication fills those from the IdP; the studio's own metadata is served at `/api/auth/saml/metadata` (ACS `<public URL>/api/auth/saml/acs`, HTTP-POST binding; set *Studio public URL* when behind a proxy).
  - Validated in strict mode: XML signature against the configured certificate(s) (several allowed for key rollover), issuer, audience, destination, recipient, `InResponseTo`, time window, deprecated algorithms and signature wrapping. On top of that: **solicited only** (a response must answer a sign-in this studio started; IdP-initiated sign-in is off unless allowed), **replay protection** (an assertion is accepted once), a **browser-binding cookie** on https deployments, and signed assertions required by default.
  - Accounts are created with `auth_source='saml'` and no usable password; an existing local, LDAP or OIDC username, a deleted or a deactivated account is always refused. The role comes from the group attribute (`admin_value` / `power_user_value`, else `default_role`); platform groups can be mapped to SAML attribute values and follow them at sign-in (an assertion without the attribute never strips anyone).
  - **Signed AuthnRequests and encrypted assertions**: this studio generates its own signing/decryption certificate automatically the first time it's needed (Settings > Authentication > SAML shows it, with a copy button and a rotate button); register it with the IdP, then turn on *Sign AuthnRequests* and/or *Require encrypted assertions*. Decrypting an assertion the IdP chose to encrypt works regardless of that setting.
  - **Single Logout (SLO)**: set the IdP's Single Logout URL (imported from metadata when the IdP publishes one) and signing out redirects through the IdP to end its SSO session too, not just this studio's; an IdP-initiated logout (started from the IdP's own dashboard) is answered the same way. Both directions are signed. The local session always ends immediately, whether or not the IdP round trip succeeds.
* **Granular Role-Based Access Control (RBAC)**:
  - Pre-defined roles: `admin`, `power_user`, and `user`.
  - Zero-trust Catalog permissions (`READ`, `WRITE`, `ADMIN`) with query-level AST authorization checks.
* **Groups** (`web/groups.py`; IAM > Groups): named sets of users (local, LDAP and OIDC accounts alike). Grant access to a group instead of to each person: a person's access is the highest of their own and their groups' grants; groups only add access and never change a role. Grantable to a group: **catalogs** (READ/WRITE/ADMIN), **dashboards** (viewer/editor), **saved queries** (View/Edit), **ingestion pipelines** (Run/Manage), **tables and schemas** (see below) and, in governance, **policy exemptions and row-filter attributes**. Deleting a group removes every grant it held. Changes are audited (`GROUP_*`, `GRANT_*`).
* **Directory group sync**: a group can be mapped to an **LDAP group DN** (*Browse…* lists the directory's groups) or an **OIDC groups-claim value**. Members follow the directory at sign-in, on *Sync LDAP now* and on LDAP discovery/sync, are marked *via directory* and cannot be removed by hand; manual members are never touched. If the directory cannot really be asked (a missing search base, a failed search, an OIDC token without the claim) nobody loses access.
* **Table- and schema-level grants** (`web/table_access.py`): *Select* or *Modify* on `catalog.schema.table`, or on a whole schema (including tables created later), for someone without access to the rest of the catalog. They only add access; the explorer shows such a user a pruned, read-only catalog, and SQL is admitted only when the parser and tokenizer agree that every reference to the catalog is a fully qualified granted table (anything else is refused). The catalog SQL fence itself is tokenizer-based, so quoted identifiers, comments inside names and `USE <catalog>` cannot dodge it. The same grants are managed with **SQL `GRANT` / `REVOKE` / `SHOW GRANTS`** in the SQL editor (`web/sql_grants.py`): `GRANT SELECT ON TABLE c.s.t TO GROUP g`, schemas (including `FUTURE TABLES IN SCHEMA`), catalogs, `ALL PRIVILEGES`, users and groups; grants only raise, revokes remove the privilege and those above it, and every statement is audited.
  - **`WITH GRANT OPTION` / `GRANT OPTION FOR`** (table and schema grants only, never a catalog): `GRANT SELECT ON TABLE c.s.t TO GROUP g WITH GRANT OPTION` lets that group grant SELECT on that same table to further principals without being an administrator or the catalog owner; `REVOKE GRANT OPTION FOR SELECT ON TABLE c.s.t FROM GROUP g` drops just the option, keeping the privilege. Revoking the underlying privilege is never delegated, only granting it.
  - **Grants that end** (`web/grant_expiry.py`): `GRANT SELECT ON TABLE c.s.t TO USER bob UNTIL '2027-01-31'` (catalog, schema and table grants, also shares of saved queries, pipelines and apps through the *Share* dialog's *until* date) ends the grant after that day. Past its date a grant gives nothing at once; a background task then deletes it and audits `GRANT_EXPIRED`. Granting again replaces the date, `SHOW GRANTS` lists it, column-level grants take none.
  - **Column-level grants** (`web/column_grants.py`): `GRANT SELECT (email, ssn) ON TABLE c.s.t TO USER alice` -- built on masking policies rather than a new access model. The first grant on a column masks it to NULL for everyone except administrators and whoever is explicitly granted (through a private, auto-created masking policy); further grants add principals, `REVOKE` removes them. Because every grant here only ever adds access, `REVOKE` never reopens a column to the public again -- an administrator does that by deleting the policy directly, in Governance > Masking.

### 24. 🛠️ Platform Settings
* **Branding**: title, logo, browser icon, sign-in message and footer text of the studio.
* **Email, Slack and webhooks**: the channels that jobs, alerts, scheduled exports and the supplier portal use.
* **AI endpoints and sign-in**: model hosts and API keys, LDAP and single sign-on.
* **Catalog access**: per user and group, in each catalog's *Access* dialog (not in the settings).

### 25. 🧱 dbt Core Workbench & Interactive CTE Stepper
* **Native dbt-core Integration**:
  - Full dbt project management inside Data Kiln Works (`./dbt_project`).
  - **Runs on the duckrun dbt adapter** (`type: duckrun` in `dbt_project/profiles.yml`; duckrun is a dbt adapter built on dbt-duckdb): SQL executes in DuckDB, and `table` / `incremental` models are written as real **Delta Lake tables into the lakehouse** at `<warehouse>/<schema>/<model>` (schema `dbt` by default; a model with `+schema: marts` lands in `dbt_marts`), so they appear in the catalog and SQL editor like any other table. `view` models stay views in `dbt_analytics.duckdb`. `dbt-core`, `jinja2` and `duckrun` are pinned in `requirements.txt`.
  - **Closed by default, opened deliberately** (`web/dbt_governance.py`, built on the governance engine): before a run, every schema dbt writes to is tagged `access=closed` (inherited by every table below it, so a model is closed the instant it exists), and one row policy, *dbt output closed by default*, denies all rows of `access=closed` tables to everyone except admin and power_user (edit the policy in Governance to change who is exempt). Users see the table's structure and no rows until an administrator opens that table (**Open to users** in the Transformations view, or `POST /api/dbt/models/{name}/open`; audited; a schema an admin opened is never re-closed). Opening does not lift masking: after each run every output column gets the tags of the source columns it derives from (sqlglot column lineage through the whole model DAG: renames, aggregates and CTEs are followed; unresolvable lineage falls back to tagging with every source tag) and the table gets its sources' table-level tags, so masks and row filters keep applying, and a removed source tag disappears from the output on the next run. Note that a policy applying to a role makes those users governed (notebooks in the sandbox, no file functions). `DBT_CLOSED_BY_DEFAULT=false` switches all of this off.
  - **Edit dbt's configuration from the UI** (`web/dbt_config.py`; administrators only, because both files decide what dbt does as the system): **Project files** in the Transformations view opens `profiles.yml` and `dbt_project.yml`. Every save is validated first (YAML, the project's profile must exist, and `dbt parse` on a scratch copy, plus a check that hooks only call macros that exist, which `dbt parse` does not do) and is refused with dbt's own message, leaving the file untouched. The previous version is kept (last 20 per file, in the warehouse metadata) and can be reloaded, and each save is written to the governance audit log (who and how many lines; never the content). Plain-text credentials are flagged.
  - **Guided settings above the text**: a small form for what people actually change (where dbt writes: local warehouse or an S3 mount, the schema, threads, and the default materialization per model folder). *Apply to the files* proposes the change as minimal text edits, so comments, ordering and everything the form does not know about are untouched, and nothing is saved until you press Save (same validation). Everything else stays plain YAML in the editor.
  - **Where the dbt project lives (production)**: keep the dbt project (models, `profiles.yml`, `dbt_project.yml`) in its **own git repository**, not in the platform's, and set `DBT_PROJECT_HOST_DIR` in `.env` to a checkout of it (default `./dbt_project` is for development). An empty directory is seeded once from `web/dbt_template/` (a starter project with a smoke-test model); an existing project is never overwritten. The studio never commits: UI edits change the working tree, so commit them from your own workflow. Config history and the audit trail are application data (`warehouse/.metadata/dbt_config_history`, the governance audit log), not part of the project repository.
  - **Land dbt's tables in an S3 mount instead of local storage**: pick an S3 mount in the editor and *Fill in the profile*. The models are written to `s3://<bucket>/<schema>/<model>` (the same layout the mount's catalog reads), and the mount's endpoint and keys are referenced as environment variables, never written into the file: every S3 mount is exported to dbt as `DKW_MOUNT_<ID>_{BUCKET,ENDPOINT,ENDPOINT_URL,KEY_ID,SECRET,REGION,URL_STYLE,USE_SSL}`, so rotating the mount's key updates dbt. Closed-by-default, opening and tag carry-over work exactly as for local output, in the mount's catalog (`<catalog>.<schema>.<model>`); reading it as a user also needs the usual catalog READ permission. If no mount matches the profile's bucket the run works but governance reports the tables are not in any catalog. 
  - **Upgrading from the plain dbt-duckdb adapter**: the old tables live in schema `main` inside the DuckDB file and are simply left behind; a profile that keeps dbt's default schema `main` would collide with them, so the project's `on-run-start` macro (`drop_legacy_duckdb_tables`) drops only those legacy tables once. It is a no-op otherwise.
* **Interactive CTE Step Debugger**:
  - Inspect intermediate Common Table Expressions (`WITH cte AS (...)`) step-by-step.
  - View row count, column schemas, and live tabular output for each CTE before compiling the final model.
* **Model Runner & Console**:
  - One-click `dbt run`, `dbt test`, and `dbt compile` with real-time log output drawer.

* **Git sync of the dbt project** (`web/git_sync.py`; Project files > Git): connect, commit, fast-forward-only pull (checked with `dbt parse`, rolled back on failure) and push (never forced) to a self-hosted Gitea or any http(s) remote. The token goes to git through environment variables only, commits are authored as the acting user and audited, a plaintext credential in `profiles.yml` blocks a commit, every dbt run records the commit it ran from, and it only acts when the dbt project is its own repository (`GIT_REMOTE_URL`, `GIT_TOKEN`, `GIT_BRANCH`). `deploy/gitea/` has a Docker Compose file and a Helm values/NetworkPolicy set for Gitea. **Pull-request mode** (`GIT_MODE=pull_request`): commits go to an automatically opened change branch, *Open pull request* asks Gitea (API) for a review, a reviewer merges on the server and *Finish* returns to the base branch (merge, squash and rebase are recognised); the base branch is never pushed to, nothing is force-pushed, and a merge conflict on *Update from base* is left in progress for the in-studio resolver (see below). Also available for the shared notebooks (`NOTEBOOKS_GIT_MODE`). **GitHub and GitLab** work too (`GIT_FORGE=github|gitlab`, guessed from the host; GitHub Enterprise and self-hosted GitLab incl. subgroups; `GIT_API_URL` overrides): PR / MR open, lookup, merged detection (also squash) through each forge's REST API, and git authenticates with the header each forge expects.
* **Git review** (`web/git_review.py`; *Review changes*, both repositories): a **diff view** of uncommitted changes and of *this branch vs base* (per-file +/- counts, unified diff with line numbers, notebooks cell by cell, binary/huge files handled, path-checked), **discard one file**, and **merge conflict resolution**: a conflicting *Update from base* (or *Merge remote changes* in direct mode) leaves the merge in progress; each file is resolved whole (yours / incoming / keep / delete) or hunk by hunk (yours, incoming, both, typed text) or by editing the full text; *Finish merge* refuses unresolved files, leftover markers, a project that fails `dbt parse` / notebook JSON validation or a plaintext credential; *Abort* restores the exact prior state; resolved files can be reopened. Tests: `scratch/test_git_review.py`, `scratch/test_git_forges.py` (mock GitHub / GitLab), `scratch/verify_git_review_ui.py` (throwaway Gitea via `scratch/gitea_up.sh`).
* **Git sync of shared notebooks** (Workspace > Git): the same engine for `notebooks/Shared` only, never the private `Users/` folders; outputs are stripped from committed notebooks by a git clean filter (`NOTEBOOKS_GIT_REMOTE_URL`, ...).

### 26. 🔔 Alerts & Notifications
* **SQL alerts** run a query on a schedule and compare one value with a threshold, always with the rights of the alert's owner.
* **Messages** by email, Slack or webhook (generic JSON, Discord, Microsoft Teams, PagerDuty) when the status changes. They never contain the
  value. Administrators and power users set them up. The same roles set job notifications and the email of scheduled exports, and the
  owner's role is checked again at every send.
* **Message deliveries** (user menu; `GET /api/deliveries`): one history of every send attempt on every channel and from every
  feature (alerts, quality checks, jobs, exports, dashboard e-mail, the portal, hand sends): channel, addresses or the webhook's name,
  source, owner, sent / failed and a reason from a fixed list; never the text or the other server's answer. Owners see their own,
  admins all; 30 days (`DELIVERY_HISTORY_DAYS`). A *Deliveries* button on an alert, a job and an export filters it to that item.

* **Data quality checks** (`web/quality.py`, a table's *Quality* tab): rules without SQL (at least N rows, a column never or at most X % empty,
  unique, between limits, only listed values, new data within N hours by commit time or a time column) plus one custom condition. A
  table's rules run together on a schedule (hourly, every N hours, daily at a time, a cron line), by hand, or as a job step that fails
  the job, always as their owner with the owner's rights, masks and row filters; a rule that cannot run is an error, never a pass. Every
  run is kept (500 per table), a failing table gets a red dot in the catalog, and messages go out when the state changes (never a
  value). Setting up needs the right to manage the catalog; a measured value is shown only to those no mask or row filter applies to.
* **Quality checks while loading** (`web/quality_load.py`): a never empty, range, accepted values or custom rule can also check every
  file a file ingestion pipeline loads into the table, before anything is written: *warn* (the rows land and are counted), *skip bad
  rows* (they go to `<table>_rejected` with their file, the time and the rules they failed; that table gets the target's tags first, and
  loading the same file again replaces its rejected rows) or *stop the load* (nothing of the file lands, it is quarantined naming the
  rule). A rule that cannot be checked on the file (a missing column) counts as failed. The file history shows skipped and warned rows;
  a load check that did not pass appears in the rule's history, marked as such. Kafka streams and job tasks are not checked.
* **Self-refreshing views** (`web/mviews.py`, a table's *Refresh* tab): `CREATE MATERIALIZED VIEW c.s.v [REFRESH ON CHANGE | REFRESH
  EVERY '1 hour' | REFRESH CRON '0 6 * * *'] AS SELECT ...` keeps the query's result as a Delta table that its owner's query writes again
  when a source changes or on the schedule (a managed job per view). Each refresh runs as the owner and the sources' tags follow the
  result, so readers get their own masks and row filters; a refresh the owner's rights refuse, or a dropped source, empties the view.
  `REFRESH`, `ALTER ... PAUSE | RESUME` and `DROP MATERIALIZED VIEW` (also the tab's *Refresh now*, *Pause* and *Delete view*); nobody
  else writes the view's table (SQL, Restore, Clone, Drop Table, pipelines, app forms). Tables are named in full and read by name (no file scans); a view over tagged columns may not use UNION.
* **Vector search** (`web/vector_index.py`, `web/vector_search_sql.py`, a table's *Search index* tab): a search index on a text column
  turns each text into a vector with an embedding model of the local model server (allowed by an administrator in Platform Settings >
  AI) and is refreshed after writes, embedding only new texts. `SELECT * FROM vector_search('catalog.schema.table', 'column', 'what you
  look for', 10)` in the SQL editor answers the closest rows with a `score`; Ask Data adds the rows that match a question to its prompt.
  Results follow the reader's rights, masks and row filters: a hidden row never appears and never takes part in the ranking, a masked
  column cannot be searched. The index is built with its owner's rights; it works in the SQL editor (in a plain query, not in a write) and Ask Data only.

### 27. 📂 Volumes & File Ingestion (automatic file loading)
* **Volumes** (`/Volumes/<catalog>/<schema>/<volume>/`): create, browse (open folders such as `_quarantine`; a quarantined file can be previewed in its original format), upload (into the open folder), download, preview and delete files (download: anyone with READ on the catalog, sent as an attachment, audited `VOLUME_DOWNLOAD`, no link is followed); **temporary download links** (*Copy link*: `<studio>/files/<token>` downloads one file for anyone who has it, 1 h up to `VOLUME_LINK_MAX_HOURS`, at most `VOLUME_LINK_MAX_USES` downloads; admins and power users by default (`VOLUME_LINK_ROLES`), never a masked user; every download checks again that the creator could still download the file and that it is the same file; audited, listed and revocable under *Links*; `VOLUME_LINKS=off`); admins and power users can delete a volume with its files (*Delete volume*; refused while an ingestion pipeline reads it); paths are traversal-guarded and stored under `warehouse/volumes/`.
* **Ingestion pipelines**: a background daemon polls a volume folder (`*.csv`, `*.tsv`, `*.json`, `*.jsonl`, `*.parquet`) every 5s or more, or on a 5-field cron schedule (UTC; missed ticks run once on catch-up), and loads new files into a Delta table.
  - **S3 and S3-compatible sources** (`web/autoloader_s3.py`, needs `boto3`): use `s3://bucket/prefix/` as the source. Each poll lists the prefix (`ListObjectsV2`, paginated), skips objects already checkpointed and streams each new one from S3 through DuckDB into Delta, so nothing is downloaded. Endpoint and credentials come from an S3 storage mount (choose one in the form, or it uses the mount for that bucket; without one the pipeline stops with an error naming the bucket, so a mount's credentials never go to a bucket nobody chose them for). An object's identity is key + size + ETag: identical bytes re-uploaded are not reloaded, a replaced object is. Same filters as local volumes (hidden segments, `_quarantine/`, `.tmp`/`.part`, pattern); csv/json/parquet, append/merge and schema policies unchanged. A malformed object is copied under `<prefix>/_quarantine/` and removed if the key may delete it (otherwise it stays and is recorded, never retried); a network or access error is a retryable FAILED, never a quarantine. S3 sources are polled (interval or cron): filesystem events do not exist for object stores, so *File events* is refused for them. Bucket-notification-driven triggering (SQS/webhooks) is not implemented.
  - **Azure Blob Storage and Google Cloud Storage sources** (`web/autoloader_azure.py`, `web/autoloader_gcs.py`; source only, not a target), mirroring the S3 path above: `azure://container/prefix/` (an Azure storage mount: account name/key or a connection string, via `azure-storage-blob`, listing/copy/delete, and DuckDB's native `azure` extension for in-place reads) and `gcs://bucket/prefix/` (a GCS storage mount: bucket + HMAC access key/secret from Cloud Storage's Interoperability settings, through GCS's S3-compatible API, reusing the S3 code above almost unchanged). Same polling, identity, filters, quarantine and error handling as S3; no file events, no bucket-notification triggering for either. `azure-storage-blob` is a new requirement. Tests: `scratch/test_autoloader_azure.py` (throwaway Azurite) and `scratch/test_autoloader_gcs.py` (throwaway Garage standing in for GCS's endpoint).
  - **File-watch triggering** (`web/autoloader_watch.py`): choose *File events* instead of a poll interval and the pipeline starts the moment a file lands, using Linux inotify (no dependency), so latency is about the 1 s debounce rather than a poll tick. Only "the writer is finished" events count (`IN_CLOSE_WRITE`, `IN_MOVED_TO`), so a half-written file is never loaded; `.part`/`.tmp`/hidden files, non-matching patterns and `_quarantine/` never trigger; sub-folders (also ones renamed in later) are watched recursively; bursts coalesce into a few cycles; a pipeline never runs two cycles at once. Ingestion is unchanged (same exactly-once checkpoints, schema policies and quarantine).
  - **S3 bucket events** (`web/s3_events.py`): a MinIO / Garage / any S3-compatible server POSTs its object-created notifications to `/hooks/s3-events` with a bearer token (created under *S3 events*, stored as a hash, revocable), and pipelines that chose *S3 events* run within about a second instead of polling. Events only wake a pipeline (the data still comes from listing the bucket, so a forged or repeated event loads nothing wrong); bursts are debounced into one run, events during a run cause one more, and the safety-net rescan catches lost events. An alternative to cron and to file events.
  - **Safety net**: events can be missed (network/FUSE filesystems, queue overflow, downtime), so a low-frequency rescan (default 5 min, min 30 s) still runs and the watcher start triggers an immediate catch-up cycle. If inotify is unavailable (non-Linux, the per-user instance limit `fs.inotify.max_user_instances`) the pipeline shows *watch unavailable* and keeps polling at its interval, retrying the watcher every few seconds. File watching and a cron schedule are alternatives.
  - **Exactly-once**: each file is fingerprinted (size + mtime + first 64KB) in a SQLite checkpoint (`.metadata/autoloader.db`) and committed as one Delta transaction.
  - **Streaming reads**: files stream through DuckDB into delta-rs in `AUTOLOADER_BATCH_ROWS` (default 100,000) batches, so memory does not scale with file size.
  - **Load modes**: `append`, `merge` (upsert on `merge_keys`, which must be columns of the incoming file) and `overwrite`.
  - **Schema evolution policies**: `addNewColumns`, `failOnNewColumns` and `rescue` (unknown columns go to a JSON `_rescued_data` column).
  - **Quarantine**: unreadable or corrupt files move to `_quarantine/` while the pipeline continues; Delta write and schema-policy failures are logged as `FAILED` and retried on the next cycle.
  - **Observability**: per-file history (rows, latency, error), KPI cards in the UI, and lineage `VOLUME → TABLE` (shown in the Raw Files column, created with the pipeline).
  - **Target catalog dropdown, including S3 catalogs**: the create dialog lists writable local catalogs and writable S3 mounts; for an S3 catalog the Delta table is written to `s3://<bucket>/<schema>/<table>` (append, merge and schema evolution as locally). Read-only mounts and non-Delta mounts are refused. The file format is a dropdown (CSV, TSV, Parquet, JSON, JSON Lines, NDJSON, or a custom glob).
  - **Connections: HTTP(S) files, REST/JSON APIs and SFTP** (`web/connections.py`, `web/autoloader_conn.py`): a saved login (secret stored encrypted, never returned) that a pipeline refers to as `conn://<name>/<path>` and can only extend, so the credential can never be sent to another host. HTTP files load when new or changed (ETag/Last-Modified, else content hash); REST sources take a records path, query parameters and pagination (page, offset, next link) and load each poll as one snapshot (unchanged responses are skipped; use merge or overwrite for full-state APIs); SFTP pins the server's host key fingerprint and checks it on every connect, waits until a file stops changing and can recurse into sub-folders. The remote is never modified; downloads are capped (`AUTOLOADER_MAX_DOWNLOAD_MB`). **OAuth 2.0 client credentials** for HTTP/REST connections (`auth: oauth2`, `web/oauth_client.py`): token URL, client id, secret (encrypted), scope, Basic-header or body client auth, extra token parameters; the access token is fetched, cached in memory only, refreshed before expiry and once on a 401, and never leaves the base URL's origin (the secret never leaves the token URL, no redirects, size and format checks). Tests: `scratch/test_oauth_connection.py`, `scratch/verify_oauth_connection_ui.py`. **Preview first rows** (`POST /api/autoloader/preview-source`) shows the inferred columns and the first rows of an HTTP file, a REST API's first page or an SFTP file before the pipeline is created (nothing is stored). **Preview for volume folders and `s3://` / `azure://` / `gcs://` sources** (`web/autoloader_preview.py`, same endpoint): the oldest matching file with the pipeline's own discovery filters, reader and storage mount (objects read in place, no download; scan capped at 3000 keys), a clickable file list, per-file formats flagged, nothing created (a missing folder is reported, not created); hidden warehouse folders such as `.metadata` are refused as a source (also for pipeline creation). Tests: `scratch/test_autoloader_preview.py` (throwaway Garage), `scratch/verify_autoloader_preview_ui.py`.
* **Streaming ingestion from Kafka / Redpanda** (`web/streaming.py`, `confluent-kafka` in `requirements.txt`; the *Streams* button, administrators and power users): a stream loads one topic into a Delta table in micro-batches through a `kafka` **connection** (bootstrap servers, PLAINTEXT / SSL / SASL_SSL / SASL_PLAINTEXT, PLAIN or SCRAM, private CA; the password is stored encrypted like every connection secret). **Exactly-once without a second store**: every Delta commit carries a per-partition application transaction with the next offset, so a restart (even with the studio's own bookkeeping wiped) resumes from the table and never duplicates; a crash before the commit re-reads the batch once. JSON messages become columns (numbers, text, booleans; nested values as JSON text) plus `_key, _topic, _partition, _offset, _timestamp`; a field that does not fit or is new goes to `_rescued_data` (or becomes a column with *Add new fields*); unparsable messages go to `<table>_dlq`. Also: topic dropdown and a **preview** of the newest messages, lag per partition, late partitions, retention-loss warning, a lease so two studio processes never read one stream, lineage `topic -> table`. **Schema Registry formats** (`format: avro | protobuf | jsonschema`; registry URL + optional basic auth on the connection; `fastavro`, `grpcio-tools`): Confluent wire format, schemas fetched by id and cached, column types taken from the schema (Avro logical types; Protobuf compiled with protoc incl. imported references and message-index paths, uint64 as decimal, Timestamp; JSON Schema integer/number/date-time...), records/arrays/maps/messages as JSON text, newer schema versions handled by the rescue/evolve rules, registry keys decoded, a registry outage retries instead of dead-lettering, redirects never followed; the dead-letter table keeps the exact bytes (`value_b64`). **Rewind and Move** (`web/stream_ops.py`, stopped streams only, audited `STREAM_REWIND` / `STREAM_MOVE`, dry runs): rewind to earliest / latest / a UTC timestamp / per-partition offsets; the position is recorded in the Delta table, so a rewind is a Delta commit that lowers those recorded offsets and, in *replace* mode, deletes the rows (and dead letters) at or after the new position in the same commit (no duplicates; *keep* re-appends them). Move changes connection, topic and/or target: same cluster (cluster id checked) or a new table keep the position, another topic or cluster needs a start position (also fixes the offset-id collision of a same-named topic on another cluster). Operations are written to `streams.pending` first and every step is idempotent, so a crash halfway is completed at the next start. API: `POST /api/streams/{id}/rewind|move` (`dry_run`). Tests: `scratch/test_stream_ops.py` (two throwaway Redpanda clusters). API: `/api/streams/...`. Tests: `scratch/test_streaming.py` (real throwaway Redpanda, including a SASL/SCRAM broker and simulated crashes) and `scratch/verify_streaming_ui.py`.
* **API**: `/api/volumes/...` and `/api/autoloader/pipelines/...` (create, update, delete, `run` / `run-now`, `reset`, `history`, `stats`).
* **Verification**: `python scratch/test_autoloader.py` (backend, throwaway warehouse) and `AUTOLOADER_UI_URL=<throwaway studio> python3 scratch/verify_autoloader_ui.py` (Playwright; it creates pipelines, so never point it at real data).

### 27b. 🔗 Delta Sharing server (share tables with outside organisations)

* **Open protocol** (`web/delta_sharing.py`, REST under `/delta-sharing`, admin UI *Share* in the catalog explorer): shares (named table sets), recipients (bearer token shown once with a downloadable profile file, only its SHA-256 stored; expiry, rotation, revocation) and short-lived HMAC-signed file links served by the studio. Works with the standard `delta-sharing` clients (Python, Spark, pandas, Power BI, ...), including time travel through `version`.
* **Governance first**: recipients get raw Parquet files, so a table with a masking or row filter policy for non-exempt users can **not** be shared; checked when added and on every request (a later policy cuts access off). Revoking a recipient, removing a table or unsharing kills already issued file links at once. Everything is audited (`SHARING_*`). **History is opt-in** per table (time travel and the **change data feed** `/changes`, read from the Delta log, expose deleted rows). Predicate/limit hints skip files, stats carry row/null counts and min/max for ints, short strings and dates, the Delta response format is available on request, and each recipient can be limited to **IP addresses**. Not implemented: reader-feature tables (deletion vectors, column mapping).
* **Tables in an S3 mount can be shared too**: query and metadata responses hand out a pre-signed URL straight to the mount's own S3-compatible endpoint instead of proxying the file through this server, so it never passes through here (verified end to end against a real throwaway Garage server with the standard `delta-sharing` client). A pre-signed link keeps its own short expiry once issued, like a real cloud Delta Sharing server -- revoking a recipient stops new links, not ones already handed out. Snapshot reads and time travel work for one; the change data feed does not (it reads the Delta log off local disk) and is refused with a clear reason.
* **TLS reverse proxy (optional)**: `docker compose --profile proxy up -d` adds Traefik (file provider only, no Docker socket, dashboard off) with your certificate, Let's Encrypt or its self-signed one, http→https redirect and the right `DELTA_SHARING_ENDPOINT` / `TRUSTED_PROXIES` hints; see `deploy/traefik/README.md`.

### 27c. 🏪 Supplier portal (show approved data to outside organisations)

* **A separate site** (`web/portal.py`, compose service `datakilnworks-portal`, port 8892): suppliers never reach the studio, and studio accounts cannot sign in to the portal. Its container sees only what the studio publishes for it (`web/portal_publish.py`) and the released copies, not the studio's tables, accounts or keys, and it closes when that is more than two minutes old. It is passkey-only: no passwords and no authenticator-app codes. An admin invites a person and sends them a one-time enrolment link. A security key needs a PIN.
* **Audiences, datasets, apps**: an *audience* is one supplier organisation. A *dataset* is one `SELECT` with explicit columns, built **as the audience** (its grants, masks and row filters) into a separate copy; suppliers never query the source tables. Suppliers open *apps* (dashboards with pages) whose widgets read `ds.<dataset>`. **Publishing a dataset shows nothing on its own**: an app that reads it must be released (*Release to audience*), and it is visible only while all its datasets are published.
* **Four-eyes approval**: an admin submits a dataset; a member of the approver team who did not submit it approves it with a GDPR reference. An edit returns the dataset to draft, and a changed data profile (columns, types, tags, masks, filters, settings) needs a new approval. A copy built under older rules is not served until it is rebuilt.
* **Withdrawal is final for that dataset**: its copy is deleted at once and it cannot be edited or submitted again. Its name can be used by a **new** dataset, which needs its own approval; apps that read the name show the new dataset once it is published.
* **Studio preview**: admins see `ds.` widgets in the studio for a chosen audience (published, up-to-date copies only, under the admin's own rights, which can differ from the supplier's). These widgets are not exported from the studio.
* **Limits and records**: 5,000 rows per widget, a 30 s query limit, rate limits, downloads only where allowed (spreadsheet formulas escaped), an append-only audit trail, reports, and email / Slack / Teams / webhook notifications without data in them.
* How to use it and its settings: the built-in manual (`/docs/`, *Supplier portal*). Design: `proposals/supplier-portal.md`. Do a security review before opening the portal to the internet.

### 27d. 🐘 Postgres gateway (psql, Python scripts and DBeaver)

* **Read the lakehouse with Postgres tools** (`pg_gateway/`, compose service `pg-gateway` in profile `pg`, port 5433): psql, psycopg, pg8000, JDBC (DBeaver, pgjdbc) and other clients connect with the user's own name and a **personal access token** as the password (user menu > *Access tokens*: shown once, only its hash stored, expiry, revoke; admins see and revoke every account's tokens in IAM). The database name is a catalog.
* **Read-only, with the user's own rights**: every statement is answered by the studio (`web/pg_wire.py`), through the same catalog rules, masks and row filters as the SQL editor, and recorded in the query history. Only one reading statement at a time is accepted (`SELECT`, `WITH`, `VALUES`, `SHOW`, `DESCRIBE`); anything that writes, attaches, loads, exports or sets engine options is refused, and the catalogs are attached read-only, so no statement can change a lakehouse table. Catalogue queries (`\d`, DBeaver's navigator, `pg_catalog`, `information_schema`) list only what that user may read.
* **The gateway holds nothing**: its container has no data, no accounts and no keys of the studio's (its own user, no capabilities, read-only root, only the studio on an internal network). TLS is required (TLS 1.3, `sslmode=require`; a self-signed certificate is made on the first start, its SHA-256 is shown in the *Access tokens* dialog and in *Settings > Postgres access*, where admins also see and end open sessions).
* **Turn it on**: `PG_WIRE=on` in `.env`, then `docker compose up -d datakilnworks-studio` and `docker compose --profile pg up -d pg-gateway`. The port is published on `127.0.0.1` unless `PG_WIRE_BIND` says otherwise (a published port bypasses host firewalls such as ufw: put it behind a VPN or a firewall rule). Settings and limits: the built-in manual (`/docs/`, *Postgres access*). Design: `docs/superpowers/specs/2026-12-15-postgres-gateway-design.md`.

### 28. 🛡️ Data Governance: Tags, Tag-Driven Column Masking & Row-Level Security
* **Tags** on catalogs, schemas, tables and columns (`pii=email`, `sensitivity=confidential`), stored in `warehouse/.metadata/governance.db`. Tags **inherit downward** (catalog → schema → table → column, most specific wins), so new columns from schema evolution or file ingestion are covered automatically. Optional allowed-value lists, an audit trail, orphan detection when a column is dropped, and a name-based **classifier** that suggests tags without reading any data.
* **Masking policies** point at a tag, not at objects: *"mask everything tagged `pii` for everyone except admins"* protects every current and future column carrying that tag. Mask types: `redact`, `hash` (stable keyed pseudonym, joins still work), `partial`, `email`, `null`, `generalize` and validated `custom` expressions. Masks are type-aware and always cast back to the column's type; a mask that does not fit a type yields `NULL`, so a policy can never leak because it did not apply. Exemptions by role and by user, priorities, and a per-type filter.
* **Row filter policies** (`web/governance/row_filters.py`) point at a tag on a catalog/schema/table (never a column, since a row filter restricts the whole table) and keep only the rows a column matches for the caller: **owner** (the column equals the caller's username), **attribute** (the column must be one of the caller's assigned values for a key in the built-in `principal_attributes` membership table — nothing assigned means nothing visible, never everything) or a validated **custom** boolean expression (`{col}`/`{user}`/`{role}` placeholders). Multiple applicable policies on one table combine with `AND`.
* **Enforced at query time by rewriting the SQL** (`web/governance/enforce.py`): each scan of a table with masked columns and/or a row filter becomes `(SELECT * [REPLACE (mask AS col)] FROM table [WHERE predicate AND ...])`, so filters, joins, aggregates and `ORDER BY` only ever see masked values and filtered rows (no `WHERE ssn = '…'` oracle, no `WHERE region = 'other'` oracle either). Views are inlined recursively, path scans (`delta_scan('…')`, `read_parquet('…')`) map back to their table, and the rewritten SQL is what workers, Ray and the local engine execute. Masked or row-filtered principals get a default-deny statement allowlist; anything that cannot be verified is refused, never run unmasked or unfiltered.
* **Every data-egress path is governed**: SQL editor, exports, profiles, previews, version diffs (Arrow-level masking and row filtering), dashboards (with a result cache keyed by the mask *and* row-filter predicate set — two users under one policy can resolve to different predicates and never share a cached result), Ask Data (LLM prompt samples are *always* masked, whoever asks), alerts, scheduled exports and jobs (run as their owner). Features that read data outside the governed catalogs (dbt, direct OneLake queries, distributed scans, notebook kernels) are refused for masked or row-filtered users. `scratch/test_governance_coverage.py` fails when a new unreviewed DuckDB execution site appears.
* **UI**: a *Governance* view (tags; masking policies with a live mask tester; row filter policies and a user-attributes manager; suggestions; *preview as user*; audit and coverage), tag chips and lock badges in the Catalog Explorer, and masked-column indicators in SQL results. Admins are exempt by default (`except_roles`), and their reads of tagged columns or row-filtered tables are audited (`EXEMPT_READ` / `ROW_FILTER_EXEMPT_READ`).
* **Groups in policies**: masking and row-filter policies can **exempt whole groups**, and attribute-mode row filters can give a **group** its own attribute values (a member sees the union of their own, their role's and their groups' values; no value still means no rows). Membership is read on every query, so joins, leaves and directory syncs act immediately; deleting a group removes it from every exemption (stricter, never looser).
* **Lifecycle**: when an exempt user (an admin, say) materialises tagged columns with `CREATE TABLE AS` / `INSERT ... SELECT` (SQL editor or a job), the new table is tagged like its sources (`source=propagated`); computed columns are tagged `sensitivity=unclassified` for review, and a copy of a row-filtered table is tagged with the same table-level tag so it isn't a full unfiltered leak of the original. Dropping a table removes its tags, tags of dropped columns are flagged as orphans (never silently deleted), and file ingestion's `_rescued_data` column is flagged `unclassified`.
* **Cost**: secret-free masks are SQL macros and run at native speed (about 50-70 M rows/s on one thread in our benchmark); the keyed `hash` mask is a vectorised Python UDF (about 1 M rows/s), so prefer `partial`/`email`/`generalize` on very large scans and reserve `hash` for join keys. Rewriting a query takes about 5-9 ms; installs without tags skip catalog lookups entirely.
* **Rollout**: `GOVERNANCE_ENFORCEMENT=audit` computes and logs what would be masked without changing results; `enforce` (default) applies it; `off` disables the gateway.
* **Verification**: `scratch/test_governance_phase{0..6}.py`, `scratch/test_governance_coverage.py`, and `scratch/verify_governance_ui.py` (Playwright, throwaway instance only).

---

## 🔐 Security Settings & Governance Trust Boundary

| Setting | Default | Effect |
| :--- | :--- | :--- |
| `GOVERNANCE_REQUIRE_AUTH` | `true` | `true`: every `/api` route except the sign-in steps and a few token-authenticated ones refuses a request **without a session** (401), and where a route still sees one it is the least-privilege `anonymous` user; the credential-less `X-User` header and guest mode are ignored. `false` is the old single-user local mode, in which such requests run as the local admin, so anyone who can reach the port is admin: only for a studio nobody else can reach. Invalid or expired credentials are **never** admin in either mode. |
| `GOVERNANCE_NOTEBOOK_EXECUTION` | `admin_local` | Where notebook code runs. `admin_local`: admins no masking policy applies to use the Studio's kernels, everyone else the notebook sandbox. `sandbox`: users no masking policy applies to use the Studio's kernels, users a policy applies to the sandbox. `exempt`: only users no policy applies to may run notebooks, in the Studio's kernels. `all`: everyone uses the Studio's kernels (no masking or catalog grants for notebook code). |
| `DELIVERY_HISTORY_DAYS` | `30` | How long the message delivery history keeps each send attempt (every channel, every feature). |
| `VOLUME_LINKS` / `VOLUME_LINK_ROLES` / `VOLUME_LINK_MAX_HOURS` / `VOLUME_LINK_MAX_USES` / `VOLUME_LINK_MAX_PER_USER` | `on` / `admin,power_user` / `24` / `100` / `20` | Temporary download links for volume files: `off` stops every link; the roles that may make them (never `external` / `release_approver`); the longest lifetime (at most 168); downloads per link; live links per account. |
| `SANDBOX_WRITE_MAX_MB` / `SANDBOX_FILE_MAX_MB` | `512` / `512` | Largest DataFrame a sandboxed notebook may write with `saveAsTable`, and largest `/Volumes` file it may read (writes use `VOLUME_UPLOAD_MAX_MB`). |
| `SANDBOX_URL` / `SANDBOX_TOKEN` / `SANDBOX_GATEWAY_URL` | `http://notebook-sandbox:8000` / generated / `http://datakilnworks-studio:8000` | Where the studio finds the sandbox worker, its token (generated by the worker on a volume the studio mounts read-only; set `SANDBOX_TOKEN` to override), and where kernels reach the studio. |
| `SANDBOX_TOKEN_TTL` / `SANDBOX_MAX_ROWS` / `SANDBOX_MAX_KERNELS` | `900` / `1000000` / `32` | Lifetime in seconds of the per-user token a kernel presents (renewed on every cell run), rows a sandboxed kernel may pull in one query, and concurrent sandbox kernels. |
| `JWT_SECRET_KEY` | per-install random | Session signing key. If unset, a random key is created in `DKW_SECRETS_DIR` (compose: the `dkw-secrets` volume; `warehouse/.metadata` when that is not set) (existing sessions are signed out once after upgrading). |
| `COMPUTE_TOKEN` | per-install random | Shared secret (`X-Compute-Token`) the studio sends to compute workers, which reject requests without it. Stored in `DKW_COMPUTE_SECRETS_DIR` (compose: the `dkw-compute-secrets` volume; `warehouse/.metadata` when that is not set) when unset. |
| `GOVERNANCE_ENFORCEMENT` | `enforce` | `enforce` applies masking and statement gating; `audit` computes and logs what would be masked but never changes or blocks a query; `off` disables the gateway. |
| `GOVERNANCE_ALLOWED_PATHS` | empty | Extra directories (`:`-separated) users and admins may read with file functions, besides warehouse tables, volumes, exports and `/tmp/uploads`. |
| `GOVERNANCE_ADMIN_FILES` | fenced | `open` lets admins' SQL read and write any file the studio can and read Iceberg tables (the old behaviour; break-glass only). |
| `SCAN_PIN_HOURS` | `6` | How long the hard links a file query reads from (`.metadata/scan_pins`) are kept after their last use. |
| `PG_WIRE` | `off` | `on` turns on the Postgres gateway (studio and `pg-gateway` service): psql, Python and DBeaver read with an access token, read-only and governed. |
| `PG_WIRE_BIND` / `PG_WIRE_PORT` | `127.0.0.1` / `5433` | Where the gateway's port is published on the host. |
| `PG_WIRE_TLS_NAMES` / `PG_WIRE_TLS_MIN_VERSION` | `localhost` / `1.3` | Names in the self-signed certificate made on the first start (comma-separated; for `sslmode=verify-full`); `1.2` for an older client. |
| `PG_WIRE_TOKEN_MAX_DAYS` | `365` | Longest lifetime of a personal access token (the default is 90 days). |
| `DBT_ISOLATION` | `on` | `off` runs dbt as the studio itself, with its environment (unsafe once power users edit models). |

**File access in SQL.** File functions (`read_csv`, `read_parquet`, `delta_scan`, `read_text`, …) accept only literal paths inside warehouse tables, volumes and exports for non-admin roles, regardless of masking policies: reading `.metadata` (session signing key, compute token, auth database) would otherwise let anyone forge an admin session. `query()`/`query_table()` and redefining the `gov_*` mask functions are refused for non-admins. **Admins** keep every table and catalog, remote storage (`s3://`, `https://`, ...), `ATTACH` of a database server, named extensions and `CREATE SECRET`, but their SQL reaches local files only inside the warehouse (never `.metadata`) and in `GOVERNANCE_ALLOWED_PATHS`: not the key folders, other processes, `/etc` or the studio's own code. Also refused for admins: computed file paths, `query()`, `getenv()`, an extension from a path or another repository, settings that move DuckDB's directories or lift its limits, and persistent secrets. `GOVERNANCE_ADMIN_FILES=open` restores the old behaviour (break-glass).

**Links and Delta logs.** What such a query reads is what was checked: the files are opened without following symbolic links and hard-linked into a root-only folder, and the query reads them there. A link anywhere on the way is refused. A Delta table's log may only name files of its own table (also for tables read by name). `COPY ... TO` writes into the same kind of folder first, and the result is then moved into place; it is available in the SQL editor, notebooks and job tasks. A view or macro over files is refused: create a table from the files instead. The same holds for a Delta table in a bucket: its log is checked and read from a root-only copy, the data files come from the bucket. Iceberg tables cannot be read in SQL, by administrators either: their metadata names files anywhere on the server and is not checked (`GOVERNANCE_ADMIN_FILES=open` allows it again).

**dbt runs as its own OS account** (`web/dbt_launch.py`): admins and power users write models, and dbt runs their SQL and Jinja outside the query gateway, so dbt (and the preview of a model) runs under uid `DBT_UID` (29999) with the warehouse data group, a clean environment (plus the variables `profiles.yml` / `dbt_project.yml` name, e.g. a mount's `DKW_MOUNT_<ID>_*`: whoever edits a model can read those) and its own folder for `target/` and logs. It cannot read the studio's keys, `.metadata` or environment. It needs the studio to run as root (the image does); otherwise dbt is refused. `DBT_ISOLATION=off` restores the old behaviour (unsafe once power users edit models).

**Notebook sandbox.** The `notebook-sandbox` service runs the kernels of every non-admin (and of masked admins). From the outside in:

* *Container:* no warehouse, metadata or notebooks mounted; read-only root; `cap_drop: ALL` plus only what switching users and stopping their kernels needs; PID and memory limits; it is alone with the studio on an `internal` network (no internet, no compute nodes, no Ray).
* *OS user:* every Studio user gets a separate uid and each kernel drops to it before any user code runs, so kernels of different users cannot read each other's files, memory or connection keys, and cannot regain root.
* *Data:* kernels reach the studio only through `/api/sandbox/*` (SQL, DataFrame writes, volume files) with a short-lived token bound to the user, and the MLflow API with a second token valid only there (both readable only by that uid). Every call re-resolves the user and applies the same permission check, masking rewrite and audit as the SQL editor (writes run the editor's own code path), so a changed policy or disabled account applies immediately. The studio refuses every other route to the sandbox's address, so the credential-less "local admin" of single-user mode is not reachable from a kernel.
* *Inside the kernel:* `spark`, `conn` and `%sql` work on a private in-memory DuckDB. A query that only reads warehouse tables is answered by the studio in one round trip (joins, filters and aggregates run there); a query that also touches local DataFrames pulls the tables it names (already masked, capped at `SANDBOX_MAX_ROWS`) and runs locally. Writes go to the studio: SQL statements that change a table run through the editor's checks; `df.write.saveAsTable` sends the rows, and the written columns get the tags of same-named columns in every table that user's notebooks read (so a tagged column is never copied into an untagged table). `mlflow` logs through the studio's MLflow API; `kiln.fs` and `spark.read` work on `/Volumes/...` only. Table files are not reachable.

**What column masking will and will not cover.** Studio queries (SQL editor, dashboards, previews, exports, alerts, Ask Data, jobs) are governed. **Notebook kernels and anything that can read `warehouse/` directly are outside that boundary**, because a Python process can open the files itself. Notebook code of everyone but admins therefore runs in the notebook sandbox instead (`GOVERNANCE_NOTEBOOK_EXECUTION`). Compute workers (`compute-node-01..03`) are no longer published on the host; they are reachable only on the compose network and require the compute token.

---

## 🧪 Interactive Notebook Verification

Open [`notebooks/sample_lakehouse_pipeline.ipynb`](notebooks/sample_lakehouse_pipeline.ipynb) in the Studio Workspace:
1. **PySpark-style DataFrame Transformations**: Create DataFrames with the PySpark API (SQLFrame on DuckDB, no PySpark or JVM), apply window functions (`dense_rank`), and view rich tables with `display()`.
2. **Delta Lake Materialization**: Materialize DataFrames to Delta tables via `conn.sql("CREATE OR REPLACE TABLE silver_employees AS SELECT * FROM transformed_df")`.
3. **Inspect Delta Logs**: Run `kiln.fs.ls("dbfs:/silver_employees")` to inspect Parquet data and `_delta_log/` transaction files.
4. **Interactive SQL**: Run SQL analytics with `%%sql`.
5. **ACID Transactions & Time Travel**: Execute `UPDATE` statements and query historical snapshots with `SELECT * FROM warehouse.dbo.silver_employees VERSION AS OF 0`.

---

## 📄 License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)**. See the [`LICENSE`](LICENSE) file for the full license text.
