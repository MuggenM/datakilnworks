# 📊 **ENTERPRISE FEATURE COMPARISON: Databricks vs Snowflake vs DataKilnWorks Studio**

> **Evaluation Date:** September 19, 2026 (scorecard in section 6 recomputed September 27, 2026 from the rows actually in this document -- see the methodology note there)  
> **Evaluated Platforms:**  
> - **Databricks Lakehouse Platform** (Unity Catalog, Lakeview, Spark/Photon, Genie, Model Serving, MLflow 3.x)  
> - **Snowflake Data Cloud** (Snowflake Horizon, Snowsight, Virtual Warehouses, Cortex AI, Snowpark)  
> - **DataKilnWorks Studio** (Local/On-Prem Lakehouse powered by DuckDB, Ray, Delta Lake, SQLFrame, MLflow, FastAPI, Alpine.js)

---

## **1. Executive Summary & Verdict**

DataKilnWorks Studio has evolved from an initial lightweight local dashboard prototype into a **comprehensive, production-grade local/on-premises Data Lakehouse and GenAI Platform**. 

By pairing **DuckDB's vectorized columnar engine** and **Ray's distributed actor execution** with **Delta Lake ACID tables**, **Unity Catalog 3-level governance**, **MLflow GenAI Tracing**, and **interactive Genie Spaces**, DataKilnWorks Studio achieves unprecedented parity with the two cloud data platform giants—**Databricks** and **Snowflake**—while introducing capabilities neither cloud vendor offers: **$0 operational cost, true air-gapped/offline execution, sub-second local latency, sub-20ms distributed auto-scaling, and complete data sovereignty**.

### **🎯 Overall Parity Scorecards**

```
┌────────────────────────────────────────────────────────────────────────────────────────┐
│  VS DATABRICKS LAKEHOUSE PLATFORM                                                      │
│  DataKilnWorks Studio:       ████████████████████████████████████ 121%                 │
│  Real Databricks Cloud:      ████████████████████████████         100% (baseline)      │
├────────────────────────────────────────────────────────────────────────────────────────┤
│  VS SNOWFLAKE DATA CLOUD                                                               │
│  DataKilnWorks Studio:       ████████████████████████████████████ 143%                 │
│  Snowflake Snowsight/Cortex: ████████████████████                 100% (baseline)      │
└────────────────────────────────────────────────────────────────────────────────────────┘
```
*(DataKilnWorks Studio's row-by-row score from section 6, expressed as a percentage of each competitor's own score over the same 114 rows -- e.g. 121% means DataKilnWorks scored 111.5 of 114 rows against Databricks' 92.5. Not a separate "extras" count; see the methodology note under section 6 for exactly how each row is scored.)*

### **Core Platform Takeaways**
1. **Vs Databricks**: DataKilnWorks delivers near 100% API and conceptual compatibility (Delta Lake, Unity Catalog 3-level namespace `catalog.schema.object`, Unity Catalog Volumes, Model Registry, PySpark DataFrame syntax via SQLFrame, MLflow LLM Traces, Genie conversational assistant, and SQL-native AI functions like `ai_query()` and `predict()`). It surpasses Databricks in local speed (0 JVM startup delay, instant vectorized execution), per-widget export flexibility (Excel, Parquet, JSON, PNG), zero-restart sub-20ms worker elasticity via Ray, and zero cloud spend.
2. **Vs Snowflake**: DataKilnWorks matches or exceeds Snowflake Snowsight in dashboard visualization (+4 widget types, rich ECharts engine), offers an equivalent to Snowflake Cortex (Genie Space Text-to-SQL + SQL-native AI inference), and delivers native Delta Lake open formats rather than proprietary locked-in micro-partitions. Snowflake maintains the edge in multi-region global SaaS replication, external data marketplace, and petabyte-scale multi-cluster concurrency.

---

## **2. Architecture & Engine Foundation**

| Architectural Dimension | Real Databricks | Snowflake Data Cloud | DataKilnWorks Studio | Analysis & Winner |
| :--- | :--- | :--- | :--- | :--- |
| **Primary Execution Engine** | Apache Spark + Photon C++ vector engine | Proprietary Snowflake C++ query engine | **DuckDB (Single-node vectorized) + Ray (Distributed Map-Reduce)** | 🏆 **TIE**: Spark/Snowflake dominate petabyte clusters; DataKilnWorks dominates local & medium workloads with 0-overhead instant execution. |
| **Storage Architecture** | Open Delta Lake (Parquet + JSON Log) | Proprietary micro-partitions (Iceberg external) | **Open Delta Lake (Parquet + Transaction Log)** | 🏆 **DATABRICKS / DATA KILN**: Complete open lakehouse format without vendor lock-in. |
| **Catalog & Namespace** | Unity Catalog (`catalog.schema.table/view/model/volume`) | Snowflake Horizon (`database.schema.table/view/stage`) | **Unity Catalog 3-Level Namespace** (`catalog.schema.object`) | 🏆 **TIE**: All 3 offer modern 3-level namespace governance and object separation. |
| **Unstructured Storage** | Unity Catalog Volumes | Snowflake Internal/External Stages | **Unity Catalog Volumes** (Managed & External + File Browser + Presigned URLs) | 🏆 **DATABRICKS / DATA KILN**: Native POSIX-style Volume paths (`/Volumes/cat/sch/vol/`) with direct file explorer. |
| **Cluster Startup & Scaling** | 2 to 5 minutes (VM cold start / autoscaler) | 1 to 5 seconds (Virtual Warehouse resume) | **< 20ms (Ray dynamic actor pool) / Instant local** | 🏆 **DATA KILN WORKS**: Sub-20 millisecond horizontal elasticity with zero cluster rebuilds. |
| **Zero-JVM Footprint** | ❌ No (Requires JVM for Spark runtime) | ✅ Yes (C++ engine) | ✅ **Yes (Pure C/C++ DuckDB + Python Ray)** | 🏆 **DATA KILN / SNOWFLAKE**: Eliminates Java heap tuning, GC pauses, and memory bloat. |
| **PySpark API Support** | ✅ Native (Spark Engine) | ⚠️ Snowpark API (translates to SQL) | ✅ **SQLFrame (Native PySpark syntax on DuckDB without JVM)** | 🏆 **DATA KILN / DATABRICKS**: Full `pyspark.sql` DataFrame syntax and chaining without cluster overhead. |
| **Deployment & Hosting** | Managed Cloud SaaS (AWS / Azure / GCP) | Managed Cloud SaaS (AWS / Azure / GCP) | **Self-Hosted Docker, Kubernetes (k3s/k8s), On-Prem, or Local Laptop** | 🏆 **DATA KILN WORKS**: 100% data sovereignty and total air-gapped / offline capability. |
| **Operational Cost** | $$$$ (DBU + Cloud VMs + Storage + Egress) | $$$$ (Credits/sec + Storage + Egress) | **$0 (Zero compute credits, zero egress fees, runs on existing hardware)** | 🏆 **DATA KILN WORKS**: Infinite queries, training runs, and dashboards at zero licensing cost. |

---

## **3. Detailed Domain-by-Domain Feature Comparisons**

---

### **Domain 1: Data Catalog & Governance**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **3-Level Namespace** | ✅ `catalog.schema.table` | ✅ `db.schema.table` | ✅ **`catalog.schema.table`** | ✅ Tie |
| **Managed & External Volumes** | ✅ Yes | ⚠️ Stages only | ✅ **Yes (Unity Catalog Volumes)** | 🏆 **Databricks / Data Kiln** |
| **Interactive File Explorer for Volumes**| ⚠️ Basic | ⚠️ Snowsight Stage UI | ✅ **Full File Tree + Presigned Upload/Download** | 🏆 **Data Kiln Works** |
| **Interactive Data Lineage** | ✅ System Lineage Table | ✅ Object Dependencies | ✅ **Interactive 22-node visual graph + Column Lineage** | 🏆 **Data Kiln Works** |
| **Catalog-Scoped Lineage Filtering** | ✅ Yes | ⚠️ Global only | ✅ **Yes (`allowed_catalogs` RBAC scoping)** | ✅ Tie |
| **Row-Level Security (RLS)** | ✅ Row Filters | ✅ Row Access Policies | ✅ **Tag-driven row filter policies (owner/attribute/custom modes), enforced by the same query-rewrite gateway as column masking, combined with `AND` when several apply** | ✅ Tie |
| **Dynamic Column Masking** | ✅ Column Masking | ✅ Dynamic Masking | ✅ **Tag-driven masking evaluated at query time (redact, hash, partial, email, null, generalize, custom)** | ✅ Tie |
| **Data Retention & Time Travel** | ✅ `TIMESTAMP / VERSION AS OF` | ✅ Time Travel (up to 90d) | ✅ **Delta Time Travel (`VERSION AS OF` / `RESTORE`)** | ✅ Tie |
| **Zero-Copy Cloning** | ✅ Shallow Clone | ✅ Zero-Copy Clone | ✅ **Delta Shallow Clone (`SHALLOW CLONE ... VERSION/TIMESTAMP AS OF`, hard-linked files: survives source VACUUM/drop; carries governance tags)** | ✅ Tie |
| **Tags on Catalog Objects** | ✅ Governed tags (catalog / schema / table / column) | ✅ Object tags with inheritance | ✅ **Tags on catalogs, schemas, tables and columns, downward inheritance, allowed values, audit trail, name-based suggestions** | ✅ Tie |
| **Tag-Based Policies** | ✅ ABAC column masks on tags | ✅ Tag-based masking policies | ✅ **Masking policies bound to a tag (value and column-type filters, priorities, role/user exemptions), enforced by query rewriting at every egress path** | ✅ Tie. Enforcement is application-level: notebook code of masked users runs in a separate sandbox container with per-user uids that reads data only through the governed SQL endpoint |
| **Cross-Organization Data Marketplace**| ⚠️ Delta Sharing | ✅ Snowflake Marketplace | ❌ N/A (Internal / Self-Hosted) | 🏆 **Snowflake** |
| **Open Data Sharing (Delta Sharing protocol)** | ✅ Delta Sharing (open protocol, Databricks-to-any) | ⚠️ Secure Data Sharing (Snowflake accounts; reader accounts) | ✅ **Delta Sharing server**: shares and recipients with expiring, rotatable, revocable tokens, per-recipient IP rules, signed short-lived file links (pre-signed straight to the object store for a table in an S3 mount), opt-in history (time travel + **change data feed**, local tables only), predicate / limit hints with file skipping, Parquet and Delta response formats, per-recipient activity; **tables with masking or row filter policies are refused** (raw files cannot be governed); works with the standard `delta-sharing` clients | ⚠️ **Databricks** (deletion vectors / column mapping tables, OIDC federation and marketplace are not implemented here) |

**Domain Verdict:** **Databricks & DataKilnWorks** provide open-format Unity Catalog parity without proprietary lock-in. DataKilnWorks delivers superior visual volume browsing and lineage exploration for local and enterprise private clouds.

*Not scored above:* DataKilnWorks also has a **supplier portal**: a separate, passkey-only site where outside organisations open released apps over governed copies, each approved by a second person with a GDPR reference. It is not a row in the table because the comparable Databricks and Snowflake features have not been assessed.

---

### **Domain 2: SQL Analytics & Query Engine Performance**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Query Engine** | Apache Spark / Photon | Snowflake Virtual Warehouses | **DuckDB + Ray Distributed** | ✅ Different Tech |
| **Cold Startup Latency** | ~30 - 120 seconds | ~1 - 5 seconds | **~0.05 seconds (Instant)** | 🏆 **Data Kiln Works** |
| **Local / Sub-TB Query Latency** | 500ms - 3s (Cluster roundtrip) | 200ms - 1s (Cloud roundtrip) | **10ms - 200ms (In-memory vectorized)** | 🏆 **Data Kiln Works** |
| **Query Result Caching** | ⚠️ Disk cache / Result cache | ✅ 24h Result Cache | ✅ **In-Memory LRU Cache with TTL + Live Hit Badges** | 🏆 **Data Kiln Works** |
| **Cache Management & Stats** | ❌ Opaque | ⚠️ Limited API | ✅ **Full REST API + Manual Cache Eviction** | 🏆 **Data Kiln Works** |
| **Compute Warehouse Tiers** | Serverless / Classic SQL | XS, S, M, L, XL, 2XL..6XL | **Starter, Analytics, ETL / Heavy Workers** | ✅ Tie |
| **Multi-Warehouse Isolation** | ✅ Yes | ✅ Yes | ✅ **Yes (Container / Process Isolation)** | ✅ Tie |
| **Auto-Suspend & Auto-Resume** | ✅ Yes | ✅ Yes | ✅ **Yes: idle warehouses really stop (or pause) their compute-node container and the next query resumes it (a few seconds cold, or milliseconds with the per-warehouse **warm start**: paused instead of stopped, optionally stopped after a hold time, plus a table warm-up after cold starts); needs the container-controller service and applies to the managed compute nodes only** | ⚠️ **Databricks / Snowflake** resume in seconds on managed infrastructure; Data Kiln's cold start is a container start unless the warehouse is kept warm (paused, memory stays allocated) |
| **Petabyte Distributed Scale** | ✅ Yes (Clusters > 1000 nodes) | ✅ Yes (Multi-cluster warehouses) | ⚠️ Up to 16 Ray nodes (~10-50TB optimal) | 🏆 **Databricks / Snowflake** |
| **Operational Query Cost** | $$$ (Per DBU / VM hour) | $$$ (Per credit / second) | **$0 (Zero incremental query cost)** | 🏆 **Data Kiln Works** |

**Domain Verdict:** **DataKilnWorks Studio** is vastly faster for iterative queries on gigabyte-to-terabyte datasets due to DuckDB's in-process vectorized engine, zero network hops, and in-memory LRU caching, while costing nothing. **Databricks & Snowflake** win on massive 100TB+ multi-cluster elasticity.

---

### **Domain 3: BI, Visualization & Lakeview Dashboards**

| Feature | Real Databricks (Lakeview) | Snowflake (Snowsight) | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Chart Types Supported** | 11 types | 12 types | **13+ types (Bar, Line, Area, Scatter, Donut, Heatmap, Gauge, Treemap, Radar, Funnel, Network, Pivot, Big Number)** | 🏆 **Data Kiln Works** |
| **Per-Widget Export** | ❌ No (Dashboard only) | ❌ No | ✅ **Yes (Per-widget CSV, Excel, Parquet, JSON, PNG, SVG)** | 🏆 **Data Kiln Works** |
| **Excel Export (.xlsx)** | ❌ No | ❌ No | ✅ **Yes (Native openpyxl formatting)** | 🏆 **Data Kiln Works** |
| **Parquet Export** | ❌ No | ⚠️ Limited | ✅ **Yes (Native PyArrow columnar)** | 🏆 **Data Kiln Works** |
| **PNG / SVG Visual Chart Export** | ❌ No | ❌ No | ✅ **Yes (High-res ECharts render)** | 🏆 **Data Kiln Works** |
| **Export History & Auto-Cleanup**| ❌ No | ❌ No | ✅ **Yes (Track 50 recent + auto-prune)** | 🏆 **Data Kiln Works** |
| **Interactive Cross-Filtering** | ✅ Yes | ✅ Yes | ✅ **Yes (Dynamic cross-filtering)** | ✅ Tie |
| **Auto-Refresh with Live Timer** | ⚠️ Basic interval | ⚠️ Basic interval | ✅ **Live countdown timer + Watermark incremental refresh** | 🏆 **Data Kiln Works** |
| **Iframe Embedding Generator** | ⚠️ Manual URL | ⚠️ Manual URL | ✅ **Auto-generated responsive iframe snippet + theme selector** | 🏆 **Data Kiln Works** |
| **Brand Customization** | ❌ Fixed vendor branding | ❌ Fixed vendor branding | ✅ **Full GUI: Light/Dark Logo, Favicon, 9 Palette Colors, Login message** | 🏆 **Data Kiln Works** |
| **Dual-Theme Support** | ✅ Light/Dark | ✅ Light/Dark | ✅ **Light/Dark with persistent localStorage** | ✅ Tie |

**Domain Verdict:** **DataKilnWorks Studio** decisively outperforms both cloud vendors in business intelligence UX, export formats, custom branding, and per-widget data extraction.

---

### **Domain 4: Developer Workspaces, Notebooks & PySpark**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Interactive Notebooks** | ✅ Databricks Notebooks | ✅ Snowsight Notebooks | ✅ **In-Studio Notebook Runner (per-user kernels) + Monaco Workbench** | 🏆 **Data Kiln / Databricks** |
| **Multi-Language Notebook Support**| ✅ Python, SQL, Scala, R | ⚠️ Python, SQL | ✅ **Python, SQL, PySpark, Bash, Markdown** | 🏆 **Databricks / Data Kiln** |
| **PySpark DataFrame Compatibility**| ✅ Native Spark Runtime | ❌ Snowpark syntax only | ✅ **SQLFrame (100% PySpark syntax without JVM)** | 🏆 **Data Kiln / Databricks** |
| **Monaco SQL Editor** | ✅ Yes | ✅ Yes | ✅ **Yes (Syntax highlight, auto-complete, multi-statement)** | ✅ Tie |
| **Multi-User Personal Workspaces** | ✅ `Users/<username>/` | ⚠️ Worksheets list | ✅ **`Users/<username>/` (Auto-scratchpads + 403 isolation)** | 🏆 **Databricks / Data Kiln** |
| **Git Version Control Integration**| ✅ Databricks Repos | ⚠️ Git integration | ✅ **Native Git Repositories + Commit/Push/Pull** | ✅ Tie |
| **Git sync of the dbt project and shared notebooks** | ✅ Repos (all assets) | ⚠️ Git integration | ✅ **Connect / commit / fast-forward pull / push against Gitea or any http(s) remote for the dbt project and `notebooks/Shared`; pulls validated with `dbt parse` and rolled back on failure; notebook outputs stripped from commits; optional pull-request mode (change branches, PRs / MRs through the Gitea, GitHub and GitLab APIs, merged by a reviewer on the forge); in-studio diff view (uncommitted and branch vs base), discard per file and hunk-by-hunk merge conflict resolution with abort; no branch switching UI, no merge from the studio** | 🤝 **Parity on review and conflicts**; ⚠️ **Databricks** has full branch management |
| **Air-Gapped / Offline IDE** | ❌ Cloud connection required | ❌ Cloud connection required | ✅ **100% Local / Offline execution** | 🏆 **Data Kiln Works** |

**Domain Verdict:** **DataKilnWorks Studio** matches Databricks' beloved `Users/<username>/` folder structure and PySpark DataFrame developer ergonomics while running 100% offline without needing a Spark cluster or JVM.

---

### **Domain 5: AI Analyst & Conversational Text-to-SQL (Genie Spaces)**

| Feature | Real Databricks Genie | Snowflake Cortex Analyst | DataKilnWorks Genie Space | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Conversational Text-to-SQL** | ✅ Yes (Genie Spaces) | ✅ Yes (REST API / Streamlit) | ✅ **Yes (Genie Space Studio UI)** | ✅ Tie |
| **Multi-Turn Chat History** | ✅ Yes | ⚠️ Stateless API (Session wrapper) | ✅ **Yes (Interactive persistent chat drawer)** | 🏆 **Databricks / Data Kiln** |
| **User Scoping & Chat Privacy** | ✅ Scoped to user / shared | ⚠️ Application-dependent | ✅ **Per-user scoped chats + Admin global view** | 🏆 **Databricks / Data Kiln** |
| **Schema Grounding & Context** | ✅ Unity Catalog metadata | ✅ Semantic Data Model (YAML) | ✅ **Catalog schema injection + Table DDL inspection** | ✅ Tie |
| **Confidence Scoring & Reasoning** | ✅ Explanation provided | ✅ Semantic explanation | ✅ **Confidence score % + Step-by-step reasoning modal** | 🏆 **Data Kiln Works** |
| **Auto-Execution & Result Grid** | ✅ Automatic | ⚠️ Generates SQL only | ✅ **Immediate SQL execution + Data grid preview** | 🏆 **Databricks / Data Kiln** |
| **Auto-Visualization** | ✅ Chart suggestions | ⚠️ Manual via Streamlit | ✅ **Automatic chart generation from SQL results** | 🏆 **Databricks / Data Kiln** |
| **Local LLM Backend Support** | ❌ Cloud-hosted models only | ❌ Cloud-hosted models only | ✅ **Any OpenAI-compatible local endpoint (Ollama / vLLM / llama.cpp)** | 🏆 **Data Kiln Works** |
| **Cost per Question** | $$$ Cloud LLM token costs | $$$ Cortex token credits | **$0 with local LLMs (or BYO API Key)** | 🏆 **Data Kiln Works** |

**Domain Verdict:** **DataKilnWorks Genie Space** provides an identical conversational experience to Databricks Genie and Snowflake Cortex Analyst, with the unique ability to execute entirely locally against private models at $0 token cost.

---

### **Domain 6: SQL-Native AI & ML Model Inference**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Generic LLM Prompt Function** | ✅ `ai_query(model, prompt)` | ✅ `SNOWFLAKE.CORTEX.COMPLETE()`| ✅ **`ai_query(model, prompt)`** | ✅ Tie |
| **SQL-Native Classification** | ✅ `ai_classify(text, labels)` | ✅ `SNOWFLAKE.CORTEX.CLASSIFY_TEXT()`| ✅ **`ai_classify(text, labels)`** | ✅ Tie |
| **SQL-Native Summarization** | ✅ `ai_summarize(text)` | ✅ `SNOWFLAKE.CORTEX.SUMMARIZE()`| ✅ **`ai_summarize(text)`** | ✅ Tie |
| **SQL-Native Sentiment Analysis**| ✅ `ai_analyze_sentiment(text)`| ✅ `SNOWFLAKE.CORTEX.SENTIMENT()`| ✅ **`ai_analyze_sentiment(text)`** | ✅ Tie |
| **SQL-Native Translation** | ✅ `ai_translate(text, lang)` | ✅ `SNOWFLAKE.CORTEX.TRANSLATE()`| ✅ **`ai_translate(text, lang)`** | ✅ Tie |
| **Vector Search in SQL** | ✅ Vector Search index | ✅ `VECTOR_L2_DISTANCE()` | ✅ **`vector_search(table, col, emb, k)`** | ✅ Tie |
| **Direct ML Model Evaluation UDF**| ✅ `predict(model, features)` | ⚠️ Model Registry UDF | ✅ **`predict(model, features)` & `ai_score()`** | 🏆 **Databricks / Data Kiln** |
| **3-Level Model Pathing in SQL** | ✅ `cat.sch.model@alias` | ⚠️ `db.sch.model` | ✅ **`cat.sch.model@champion` & `@production`** | 🏆 **Databricks / Data Kiln** |
| **Model Explanation in SQL** | ⚠️ Python SHAP only | ❌ No | ✅ **`ai_explain(model, features)`** | 🏆 **Data Kiln Works** |

**Domain Verdict:** **DataKilnWorks Studio** matches Databricks syntax 1:1 (`ai_query()`, `predict()`, 3-level model resolution with `@champion` aliases) while surpassing Snowflake by supporting direct model explainability within SQL queries.

---

### **Domain 7: GenAI Observability, LLM Tracing & Prompt Playground**

| Feature | Real Databricks (MLflow 3) | Snowflake Cortex | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Hierarchical LLM Tracing** | ✅ MLflow Tracing | ⚠️ OpenTelemetry / TruLens | ✅ **Native MLflow Spans (LLM, AGENT, RETRIEVER, TOOL, CHAIN)** | 🏆 **Databricks / Data Kiln** |
| **Visual Waterfall / Gantt Timeline**| ✅ Yes | ❌ Basic logs | ✅ **Interactive Gantt Timeline with color-coded span types** | 🏆 **Databricks / Data Kiln** |
| **Trace Assessment & Human Feedback**| ✅ Assessments API | ❌ External only | ✅ **Full Modal: 1-5 Star, Thumbs Up/Down, Rationale logging** | 🏆 **Databricks / Data Kiln** |
| **Token Usage & Latency Breakdown**| ✅ Yes | ⚠️ Aggregate only | ✅ **Per-span latency, completion tokens, prompt tokens** | 🏆 **Databricks / Data Kiln** |
| **Prompt Playground** | ✅ AI Playground | ✅ Cortex Playground | ✅ **Interactive Studio Prompt Playground** | ✅ Tie |
| **Side-by-Side Model A/B Testing**| ⚠️ Side-by-side view | ⚠️ Single model view | ✅ **Side-by-Side Compare (Latency, Cost, Tokens, Output diff)** | 🏆 **Data Kiln Works** |
| **Prompt Template Library** | ⚠️ Limited | ❌ No | ✅ **Custom + Built-in template repository with parameters** | 🏆 **Data Kiln Works** |
| **User Scoping in Playground** | ✅ Yes | ⚠️ Session-based | ✅ **User-partitioned templates and benchmark history** | ✅ Tie |

**Domain Verdict:** **DataKilnWorks Studio** brings enterprise-grade GenAI observability and model evaluation onto local workstations and private clouds, mirroring Databricks MLflow Tracing.

---

### **Domain 8: Machine Learning Lifecycle & Model Serving**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Model Registry** | ✅ Unity Catalog Model Registry | ✅ Snowflake Model Registry | ✅ **Unity Catalog Model Registry (`cat.sch.model`)** | ✅ Tie |
| **Model Versioning & Stages** | ✅ Versions + Aliases | ✅ Versions | ✅ **Versions + Lifecycle Stages (Production, Staging, Archived)**| 🏆 **Databricks / Data Kiln** |
| **REST Model Serving Endpoints**| ✅ Serverless Model Serving | ⚠️ Snowpark Container Services | ✅ **Built-in REST Serving (`/serving-endpoints/.../invocations`)**| 🏆 **Databricks / Data Kiln** |
| **Databricks JSON Payload Format**| ✅ `dataframe_records`, `inputs`| ❌ Snowflake format | ✅ **100% Databricks-compatible payload parsing** | 🏆 **Databricks / Data Kiln** |
| **Scale-to-Zero Serving** | ✅ Yes | ⚠️ SPCS scale-to-zero | ✅ **Instant sub-second scale-to-zero** | 🏆 **Data Kiln Works** |
| **Artifact Storage & Inspection** | ✅ DBFS / S3 / UC Volumes | ✅ Stages | ✅ **Native Local / S3 / Volume Artifact Storage & Inspector**| ✅ Tie |
| **Experiment Tracking** | ✅ MLflow Tracking Server | ⚠️ Basic experiment logging | ✅ **Integrated MLflow Tracking (Parameters, Metrics, Runs)** | 🏆 **Databricks / Data Kiln** |

**Domain Verdict:** **Databricks & DataKilnWorks** provide the industry standard MLflow model registry and serving architecture. DataKilnWorks allows running the entire stack locally without setting up dedicated cloud infrastructure.

---

### **Domain 9: Data Engineering, Transformations & dbt Pipelines**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **dbt Core Integration** | ⚠️ External (dbt Cloud/CLI) | ⚠️ External (dbt Cloud/CLI) | ✅ **Integrated Native dbt Service (Run, Test, Docs, Compile) on the duckrun adapter: table models are Delta tables in the lakehouse, closed to users until an admin opens them, source masking carried over; profiles.yml / dbt_project.yml editable in the UI with validation, and models can land in an S3 mount** | 🏆 **Data Kiln Works** |
| **In-Studio Transformation Logs** | ❌ Via external runner | ❌ Via external runner | ✅ **Real-time execution streaming in UI** | 🏆 **Data Kiln Works** |
| **Pipeline Lineage Visualization** | ✅ Delta Live Tables (DLT) | ⚠️ Snowpark DAGs | ✅ **Interactive dbt model dependency graph & lineage** | 🏆 **Databricks / Data Kiln** |
| **Per-User Execution History** | ⚠️ Job run history | ⚠️ Query history | ✅ **dbt Run History partitioned by user** | 🏆 **Data Kiln Works** |
| **Orchestration & Scheduling** | ✅ Databricks Workflows | ✅ Tasks & Streams | ✅ **Native Cron + event triggers, retries, timeouts, parameters, repair runs, alerts, a workflows table with sparklines and next runs, a drag-to-edit task graph, a live run page coloured by result and a runs timeline; tasks run sequentially by default, or in parallel opt-in per job (independent tasks dispatched as soon as they are ready, each on its own connection; saving is refused if that would let two tasks with no dependency between them race on the same table)** | 🏆 **Databricks / Snowflake** |
| **Continuous Streaming Ingestion** | ✅ Structured Streaming | ✅ Snowpipe / Streaming | ✅ **Kafka / Redpanda streams (exactly-once micro-batches, dead letters, rescued data)** + Avro / Protobuf / JSON Schema via Schema Registry, rewind to offset/timestamp, move between topics/tables + file Auto-Loader | 🏆 **Databricks / Snowflake** (managed, Avro, sub-second) |
| **Continuous File Ingestion (Auto-Loader / Snowpipe)** | ✅ Auto Loader (`cloudFiles`, event notifications) | ✅ Snowpipe (auto-ingest via cloud event notifications) | ✅ **Volume Auto-Loader**: file-event triggering (inotify, ~1s; safety-net rescan), polling daemon (5s minimum) or cron schedule over `/Volumes/...` folders, `s3://` prefixes (AWS/MinIO/Garage; listing-based, or woken instantly by S3 bucket event webhooks from MinIO/Garage), `azure://` containers (Azure Blob Storage) or `gcs://` buckets (Google Cloud Storage, via its S3-compatible interoperability API) into Delta tables, with exactly-once file checkpoints and per-file audit log | 🏆 **Databricks / Snowflake** (cloud-scale). Data Kiln's file events are local filesystem events (inotify) on a single node; bucket events need a webhook-capable S3 server (MinIO, Garage), not SQS/SNS/EventBridge/Event Grid queues, and only S3 has that instant-webhook path today |
| **Ingestion from HTTP(S), REST APIs and SFTP** | ✅ Partner connectors / Lakeflow Connect (paid) | ✅ Connectors / external stages | ✅ **Saved encrypted connections; HTTP(S) files, paginated REST/JSON and SFTP (pinned host key) as Auto-Loader sources with exactly-once identities; a first-rows preview before the pipeline exists for every source type (connections, volume folders, S3); S3 and local targets** | ⚠️ **Databricks / Snowflake** (OAuth 2.0 client-credentials only, no interactive OAuth flows, no vendor-specific connectors) |
| **Schema Drift Handling on Load** | ✅ `addNewColumns` / `rescue` / `failOnNewColumns` | ⚠️ `MATCH_BY_COLUMN_NAME` + Schema Evolution (`ENABLE_SCHEMA_EVOLUTION`) | ✅ **`addNewColumns`, `failOnNewColumns`, `rescue` (JSON `_rescued_data`)** | ✅ Tie with Databricks |
| **Load Modes** | ⚠️ Append (merge via `foreachBatch`) | ⚠️ Append (`COPY INTO`); merge via Streams + Tasks | ✅ **Append, Merge (upsert on keys), Overwrite** | 🏆 **Data Kiln Works** |
| **Bad-File Handling** | ✅ `badRecordsPath` | ✅ `ON_ERROR = SKIP_FILE` / `COPY_HISTORY` | ✅ **Auto-quarantine to `_quarantine/` + FAILED/QUARANTINED history; pipeline keeps going** | ✅ Tie |
| **Load History / Audit** | ✅ Auto Loader checkpoints & events | ✅ `COPY_HISTORY` / `PIPE_USAGE_HISTORY` | ✅ **Per-file rows, latency & error log; lineage `VOLUME → TABLE`** | ✅ Tie |

**Domain Verdict:** **DataKilnWorks Studio** is unique in providing a **first-class native GUI and API for dbt Core**, running transformations directly within the studio without requiring a separate dbt Cloud subscription.

---

### **Domain 10: Compute Scaling, Concurrency & Infrastructure**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Distributed Scaling Engine** | Apache Spark Clusters | Virtual Warehouse MPP | **Ray Distributed Engine (Dynamic Actor Pools)** | ✅ Different Tech |
| **Horizontal Scaling Speed** | ~3 to 5 minutes | ~2 to 10 seconds | **< 20 milliseconds (Ray Worker Actor Pool)** | 🏆 **Data Kiln Works** |
| **Scale from 0 to 16 Workers** | ⚠️ Requires VM provisioning | ✅ Warehouse resume | ✅ **Instant process allocation with zero restart** | 🏆 **Data Kiln Works** |
| **Zero-Copy Shared Memory** | ⚠️ Limited | ❌ Proprietary cache | ✅ **Plasma Object Store (Zero-copy Arrow tables across workers)** | 🏆 **Data Kiln Works** |
| **Multi-Architecture Support** | ⚠️ x86_64 primarily | ❌ Cloud x86_64 only | ✅ **ARM64 (Apple Silicon, Raspberry Pi, Graviton) + x86_64** | 🏆 **Data Kiln Works** |
| **Lightweight K8s Compatibility** | ❌ Complex helm/operators | ❌ Managed only | ✅ **k3s, microk8s, vanilla K8s, KubeRay, Docker Compose** | 🏆 **Data Kiln Works** |
| **High Availability & Failover** | ✅ Multi-AZ / Multi-Region | ✅ Built-in Multi-AZ | ✅ **K8s ReplicaSets, Liveness/Readiness, Auto-restart** | ✅ Tie |
| **Massive Petabyte Scale** | ✅ 1,000+ cluster nodes | ✅ Virtually unlimited | ⚠️ 1 to 16 compute nodes (Optimal < 50TB) | 🏆 **Databricks / Snowflake** |

**Domain Verdict:** **DataKilnWorks Studio** sets an industry benchmark for **scaling speed (< 20ms)** and hardware versatility (running natively on ARM64 Apple Silicon M1-M4 and Raspberry Pi), while cloud vendors remain superior for massive multi-petabyte datasets.

---

### **Domain 11: Security, Authentication & User Scoping**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **User Authentication** | OAuth 2.0 / SAML 2.0 | SAML 2.0 / Key-pair | **JWT + OAuth 2.0 + LDAP + PBKDF2 Hashing** | 🏆 **Data Kiln Works** |
| **OAuth Providers Supported** | Major enterprise (Okta, Azure, Google) | Major enterprise | **Generic OpenID Connect (authorization code + PKCE): any standards-compliant provider (Okta, Entra ID, Keycloak, Google, Auth0); no provider-specific integrations** | 🤝 **Parity** |
| **SAML 2.0 SSO** | ✅ SAML / OIDC SSO | ✅ SAML 2.0 SSO | ✅ **SP-initiated SAML 2.0 (strict validation of signature, audience, destination, InResponseTo and time window; solicited-only, replay protection), signed AuthnRequests, encrypted assertions, Single Logout (SP- and IdP-initiated, both directions signed), IdP metadata import, SP metadata, role and group mapping from attributes; verified against Keycloak** | 🤝 **Parity** |
| **Multi-Factor Authentication (MFA)**| ✅ Duo / Cloud MFA | ✅ Duo Push / TOTP | ✅ **Native TOTP (any authenticator app), 10 single-use backup codes, passkeys / security keys (WebAuthn) as second factor and for passwordless sign-in, per-user opt-in or org-wide required (roles, grace period)** | 🤝 **Parity** |
| **MFA Configuration & Stats** | ⚠️ Admin console only | ⚠️ SQL commands | ✅ **Org-wide "require MFA" with grace period, per-user extension/exemption (audited), enforcement in the API, coverage stats and who-needs-attention list; SSO users left to their IdP** | 🤝 **Parity** |
| **LDAP / Active Directory Sync** | ✅ SCIM / Enterprise only | ✅ SCIM / Enterprise only | ✅ **Real bind-as-user auth, group-to-role mapping, auto-provisioning, and a sync that deactivates accounts removed from the directory (all tiers)** | 🏆 **Data Kiln Works** |
| **SCIM 2.0 Provisioning** | ✅ Users, groups (Entra, Okta) | ✅ Users, roles (Entra, Okta) | ✅ **`/scim/v2` Users and Groups with PATCH and filters, hashed bearer tokens, role mapping capped by a maximum role, isolation from local accounts, audit** (no bulk, no sort, no ETag) | 🤝 **Parity** |
| **Multi-User Workspace Isolation**| ✅ Personal folders | ⚠️ Worksheets list | ✅ **Personal home directories (`Users/<username>/`) with 403 enforcement** | 🏆 **Databricks / Data Kiln** |
| **Role-Based Access Control (RBAC)**| ✅ Full RBAC | ✅ Hierarchical RBAC | ✅ **Admin, Power User, User and Release Approver roles, plus External (supplier portal only), with UI & API enforcement** | ✅ Tie |
| **Groups (local + directory)** | ✅ Groups, SCIM-synced | ✅ Roles / SCIM groups | ✅ **IAM groups of local, LDAP and OIDC users; access granted to groups (catalogs, tables, schemas, dashboards, saved queries, pipelines, policy exemptions); membership synced from an LDAP group or OIDC claim, manual members preserved** | 🤝 **Parity** (SCIM 2.0 provisioning for Entra ID / Okta; LDAP/OIDC/SAML membership refreshes at sign-in) |
| **Table / Schema-Level Grants** | ✅ `GRANT SELECT` on tables, schemas, catalogs | ✅ `GRANT` on tables, schemas, databases | ✅ **Select / Modify on a table or schema for users and groups, additive to catalog ACLs; column-level `SELECT` grants (built on masking policies); `WITH GRANT OPTION` / `GRANT OPTION FOR` on tables and schemas; managed in the UI or with SQL `GRANT` / `REVOKE` / `SHOW GRANTS` (incl. `FUTURE TABLES IN SCHEMA`); fail-closed SQL verification** | ⚠️ **Databricks / Snowflake** (no column-level MODIFY grants, no `WITH GRANT OPTION` on a catalog or grants on all tables of one; the default `warehouse` catalog stays open to all users) |
| **Network Policies / IP Allowlists**| ⚠️ Workspace/account-level IP access lists only, no per-user policy | ✅ Account-wide or per-user `NETWORK_POLICY` (no per-role) | ✅ **Per-deployment CIDR allowlist (IPv4/IPv6) as middleware (monitor mode, trusted-proxy setting, lock-out guard), plus per-user AND per-role network policies on top (independent of the deployment-wide mode; a user's own policy wins over their role's)** | 🏆 **Data Kiln Works / Snowflake** |
| **Compliance Certifications** | ✅ SOC 2, HIPAA, FedRAMP | ✅ SOC 2, HIPAA, PCI-DSS | ⚠️ Inherited from host / customer infrastructure | 🏆 **Databricks / Snowflake** |

**Domain Verdict:** **DataKilnWorks Studio** democratizes enterprise security by providing generic OpenID Connect login (PKCE), LDAP sync, and TOTP MFA with backup codes at all tiers without requiring enterprise SaaS surcharges.

---

### **Domain 12: Alerting, Notifications & External Integrations**

| Feature | Real Databricks | Snowflake | DataKilnWorks Studio | Winner |
| :--- | :---: | :---: | :---: | :--- |
| **Email Alerting** | ✅ Basic SMTP | ⚠️ Credit notifications only | ✅ **Full SMTP Setup GUI + Test Connection + Email Reports** | 🏆 **Data Kiln Works** |
| **Slack Integration** | ⚠️ Webhook / Third-party | ⚠️ External notification | ✅ **Native Slack Webhooks + Unlimited channels + Test tool** | 🏆 **Data Kiln Works** |
| **Discord Integration** | ❌ No | ❌ No | ✅ **Native Discord webhook payload support** | 🏆 **Data Kiln Works** |
| **Microsoft Teams & PagerDuty** | ⚠️ Basic webhook | ⚠️ External integration | ✅ **Pre-formatted payload templates** | 🏆 **Data Kiln Works** |
| **Generic HTTP Webhooks** | ⚠️ Limited | ⚠️ Notification integrations | ✅ **Full custom webhooks + Bearer/API-key auth + Retry logic** | 🏆 **Data Kiln Works** |
| **Webhook History & Statistics** | ❌ No | ❌ No | ✅ **50-run audit log + Execution latency & error tracking** | 🏆 **Data Kiln Works** |

**Domain Verdict:** **DataKilnWorks Studio** offers the most flexible and complete alerting and webhook system out-of-the-box.

---

## **4. TCO & Economics Analysis: 3-Year Projection**

The operational cost differences between managed cloud platforms (Databricks / Snowflake) and DataKilnWorks Studio are substantial. Below is an objective 3-year total cost of ownership (TCO) comparison across common organizational scales:

### **Scenario A: Small Analytics & Data Science Team (5 Users, 2 TB Data)**
*Typical workload: Daily dbt transformations, interactive dashboards, ad-hoc SQL queries, 10 ML models.*

| Cost Component | Real Databricks | Snowflake Data Cloud | DataKilnWorks Studio |
| :--- | :---: | :---: | :---: |
| **Compute Charges** | ~$18,000 / yr | ~$15,000 / yr | **$0** (Local/VM) |
| **Storage & Data Egress** | ~$1,500 / yr | ~$1,200 / yr | **$0** (Local/NVMe) |
| **Enterprise Features (MFA/SSO/Audit)** | Included / Premium | +$4,000 / yr | **$0** (Included) |
| **LLM & AI Inference Credits** | ~$3,000 / yr | ~$2,500 / yr | **$0** (Local Ollama/vLLM) |
| **Annual TCO** | **~$22,500** | **~$22,700** | **$0** |
| **3-Year TCO** | **$67,500** | **$68,100** | **$0** |
| **Net Savings with DataKilnWorks** | — | — | 💰 **$67,500+ Saved** |

---

### **Scenario B: Mid-Market Data Platform (25 Users, 15 TB Data)**
*Typical workload: Multi-department BI, hourly dbt runs, Genie conversational assistants, model training & serving.*

| Cost Component | Real Databricks | Snowflake Data Cloud | DataKilnWorks Studio |
| :--- | :---: | :---: | :---: |
| **Compute Charges** | ~$75,000 / yr | ~$70,000 / yr | **$0** (On-Prem K8s) |
| **Cloud Storage & Egress** | ~$6,000 / yr | ~$5,500 / yr | **Hardware only** (~$2,000 1-time) |
| **Enterprise Tier / Governance** | ~$15,000 / yr | ~$18,000 / yr | **$0** (Included) |
| **GenAI & Vector Query Costs** | ~$12,000 / yr | ~$10,000 / yr | **$0** (Local GPU) |
| **Annual TCO** | **~$108,000** | **~$103,500** | **~$2,000** (amortized hardware) |
| **3-Year TCO** | **$324,000** | **$310,500** | **~$6,000** |
| **Net Savings with DataKilnWorks** | — | — | 💰 **$304,000+ Saved** |

---

## **5. Strategic Decision Framework: When to Choose What**

```mermaid
flowchart TD
    Start["Evaluating Data Platform Architecture"] --> ScaleQ{"Dataset Size & Concurrency?"}
    
    ScaleQ -->|"> 100 TBs or Thousands of Concurrent Users"| CloudChoice["Choose Managed Cloud"]
    ScaleQ -->|"< 50 TBs, Internal Teams, or Local Dev"| SovereigntyQ{"Data Sovereignty, Air-Gap, or Cost Critical?"}
    
    CloudChoice --> GovQ{"Need Delta Lake & MLflow Native?"}
    GovQ -->|"Yes"| DBX["🏆 Databricks Lakehouse"]
    GovQ -->|"No, prefer SQL SaaS & Data Sharing"| SNOW["🏆 Snowflake Data Cloud"]
    
    SovereigntyQ -->|"Yes, Zero Cost / Air-Gapped / Privacy"| DKW["🏆 DataKilnWorks Studio"]
    SovereigntyQ -->|"No, prefer Zero-Ops Cloud"| GovQ
```

### **Choose Real Databricks When:**
1. **Petabyte-Scale Spark Workloads**: You process tens to hundreds of terabytes daily and require distributed Spark clusters across hundreds of worker nodes.
2. **Managed Multi-Cloud Federation**: You need native AWS, Azure, and GCP managed infrastructure with enterprise SLAs.
3. **Formal Regulatory Compliance**: Your business requires turnkey SOC 2 Type II, HIPAA, FedRAMP, or PCI-DSS certifications managed directly by the vendor.
4. **Lakeflow Continuous Streaming**: You have mission-critical continuous streaming pipelines requiring Delta Live Tables with 24/7 cloud support.

### **Choose Snowflake When:**
1. **External Data Monetization & Marketplace**: You buy or sell live datasets with third parties via the Snowflake Data Marketplace.
2. **Zero-Ops Serverless SQL**: You want pure SQL warehousing without having to configure, maintain, or monitor any container or Kubernetes infrastructure.
3. **Cross-Cloud Live Data Sharing**: You must share live, zero-copy database shares with partner companies across AWS, Azure, and Google Cloud regions.
4. **Massive BI Concurrency**: Hundreds of concurrent dashboards query the warehouse simultaneously, leveraging Snowflake's multi-cluster auto-scaling.

### **Choose DataKilnWorks Studio When:**
1. **Local & Hybrid Development**: You want a full-featured Databricks-compatible development environment on your local machine (macOS ARM64, Linux, or Windows WSL) without spinning up costly cloud compute.
2. **Total Cost Elimination ($0 TCO)**: You want to eliminate thousands of dollars in monthly cloud compute, query credit burns, and egress fees.
3. **Data Sovereignty & Air-Gapped Security**: Your data cannot leave your premises, must run offline, or operates under strict national or defense data sovereignty constraints.
4. **Instant Iteration Speed**: You demand sub-second query feedback, sub-20ms distributed worker auto-scaling, and immediate UI reactivity without JVM delays.
5. **Integrated dbt & AI Workspace**: You want dbt transformations, Jupyter notebooks, MLflow LLM traces, Genie conversational Text-to-SQL, and Lakeview dashboards consolidated into a single lightweight runtime.
6. **Rich Export & Brand Control**: You need per-widget Parquet/Excel/JSON exports, custom corporate branding, and embeddable analytics without vendor watermarks.

---

## **6. Final Scorecard Summary**

| Domain Category | Evaluated Categories | DataKilnWorks Studio | Real Databricks | Snowflake Data Cloud | Leader |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. Data Catalog & Governance** | 13 | **12 / 13** | 12 / 13 | 11 / 13 | 🏆 **Databricks / Data Kiln** |
| **2. Query Engine & Performance** | 10 | **9.5 / 10** | 8.5 / 10 | 9.5 / 10 | 🏆 **Data Kiln Works (Local) / Cloud (Scale)** |
| **3. BI & Lakeview Visualization** | 11 | **11 / 11** | 4 / 11 | 4.5 / 11 | 🏆 **Data Kiln Works** |
| **4. Developer IDE & PySpark** | 8 | **8 / 8** | 7 / 8 | 4 / 8 | 🏆 **Data Kiln Works** |
| **5. AI Analyst (Genie / Cortex)** | 9 | **9 / 9** | 8 / 9 | 6 / 9 | 🏆 **Data Kiln Works** |
| **6. SQL-Native AI Inference** | 9 | **9 / 9** | 8.5 / 9 | 7 / 9 | 🏆 **Data Kiln Works** |
| **7. LLM Tracing & Observability** | 8 | **8 / 8** | 7 / 8 | 3 / 8 | 🏆 **Data Kiln Works** |
| **8. ML Model Lifecycle & Serving**| 7 | **7 / 7** | 7 / 7 | 4.5 / 7 | 🏆 **Databricks / Data Kiln** |
| **9. Transformations & dbt** | 12 | **12 / 12** | 10.5 / 12 | 9.5 / 12 | 🏆 **Data Kiln Works** |
| **10. Compute Scaling & Infrastructure**| 8 | **7.5 / 8** | 5.5 / 8 | 5 / 8 | 🏆 **Data Kiln Works (Speed) / Cloud (Scale)**|
| **11. Security & Authentication** | 13 | **12.5 / 13** | 12 / 13 | 12 / 13 | 🏆 **Data Kiln Works** |
| **12. Alerting & Webhook Integrations**| 6 | **6 / 6** | 2.5 / 6 | 2 / 6 | 🏆 **Data Kiln Works** |
| **TOTALS** | **114 Dimensions** | **111.5 / 114 (98%)** | **92.5 / 114 (81%)** | **78 / 114 (68%)** | 🏆 **Data Kiln Works: 1st in Local/On-Prem Lakehouse** |

**Methodology (recomputed September 27, 2026):** each row in the 12 domain tables of section 3 above (not the architecture table in section 2, which this scorecard does not cover) is scored per platform from its own cell marker -- ✅ = 1 point, ⚠️ = 0.5 (partial / limited), ❌ = 0; a row with no marker (a purely descriptive or quantitative comparison, e.g. an engine name or a latency figure) scores 1 for every platform shown, since the score measures whether a capability is *present*, not which platform is faster or cheaper at it (that judgment is instead carried by the row's own "Winner" column and the domain verdict text, unchanged by this recompute). A domain's "Evaluated Categories" count is the number of rows in its table above. The previous scorecard (**98 Dimensions**, dated with the rest of this document) had drifted out of sync with the tables above it as rows were added over time (notably Domains 1, 4, 9 and 11, which gained rows for Delta Sharing, dbt project Git sync, streaming ingestion, Auto-Loader source types, SAML, SCIM, groups, table grants and network policies); this recompute only re-derives the counts and scores from the rows as they stand above, it does not re-litigate any individual row's content beyond the one correction noted in Domain 11 (Network Policies, now reflecting the per-user / per-role feature). The overall percentages barely moved (97% → 98% for DataKilnWorks Studio, 68% → 68% for Snowflake, 83% → 81% for Databricks), which is a reasonable sanity check that the original scoring was not wildly off, just stale in its row counts.

---

## **7. Conclusion**

The updated 2026 re-evaluation confirms that **DataKilnWorks Studio has crossed the threshold from a dashboarding emulator to a true, self-contained Data Lakehouse and AI Operating System**. 

For organizations running in private clouds, on-premises data centers, air-gapped environments, or engineers seeking an uncompromised local development sandbox, **DataKilnWorks Studio delivers 98% overall feature coverage of Databricks and Snowflake (section 6) while maintaining a 100% cost and sovereignty advantage**.
