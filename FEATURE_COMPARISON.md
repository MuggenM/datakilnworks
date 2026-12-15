# Feature comparison: Databricks, Snowflake and Data Kiln Works

**Re-evaluated on 1 December 2026; DKW rows brought up to date and vendor news added on 10 December 2026** (see
[What is new since 1 December](#11-new-since-1-december-2026)). This replaces the earlier scorecard (98%, 121% and 143%). Those numbers should not be used: see
[What changed](#what-changed-in-this-re-evaluation). [FEATURE_COMPARISON_GAPS.md](FEATURE_COMPARISON_GAPS.md) has more detail on the limits.

## Summary

Data Kiln Works (DKW) is a **self-hosted lakehouse for one team or a small organisation**. It runs DuckDB on Delta tables, with a studio
for SQL, notebooks, jobs, dashboards, dbt and governance. It follows many Databricks ideas, but it is not a replacement for Databricks or
Snowflake at their scale, and it is not fully compatible with either.

- **Where it fits well:** your own hardware, data that must stay there, offline work (with local models), data that one machine can
  process, and open Delta tables.
- **Where the cloud platforms are clearly ahead:** scale, high availability, managed operation, AI functions in SQL, model serving,
  streaming, marketplaces and certifications, and since 2026 also managed Postgres, AI assistants and agents for business users,
  coding agents and central governance of LLM use.
- **Not a difference any more:** widget downloads, Excel, themes, chat notifications, built-in dbt, Git and fast start-up. The earlier
  version wrongly counted several of these as missing from Databricks or Snowflake.

### How to read the tables

| Mark | For Data Kiln Works | For Databricks and Snowflake |
|---|---|---|
| ✅ | Built | Available |
| ⚠️ | Partly built, or with an important limit (named in the row) | Available with a limit, or in another form |
| ❌ | Not built | Not available |

- **DKW:** the claims the earlier version made were checked against the code. The SQL AI functions and time travel in a query were also run.
  ✅ means the feature exists. It does not mean that every part was tested again for this document or that it equals the cloud version.
- **Databricks and Snowflake:** a **link** means the statement was checked in their documentation on 1 December 2026, through search results
  rather than by using the product. Editions, regions and previews can differ. **†** means it was **not checked again** and comes from the
  earlier version or general knowledge, so check it before you rely on it.
- There is **no total score and no winner per row**. The rows are not equally important, and which rows are listed decides such a total.

---

## 1. Architecture and scale

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Engine | Spark and Photon † | Its own engine † | DuckDB; Ray can spread some scans over several workers |
| Large-scale processing | ✅ † | ✅ † | ❌ Each query mainly runs on one machine. At most 16 Ray workers per warehouse. **No large data size has been benchmarked**; the earlier "10-50 TB" had no measurement behind it |
| Warehouse start-up | ✅ [Serverless: typically 2-6 s; pro and classic: about 4 min][dbx-wh] | ✅ Seconds † | ⚠️ A running node answers at once. A stopped one needs a container start; a paused one resumes faster but keeps its memory. "Under 20 ms" was never measured |
| Stopping when idle | ✅ † | ✅ † | ⚠️ Compute node containers only, and only with the Docker controller (not in Helm) |
| Table format | Delta Lake † | Its own format, and Iceberg † | Delta Lake |
| PySpark DataFrames | ✅ Native † | ⚠️ [Snowpark Connect runs PySpark code; some APIs are partial or unsupported][sf-spark] | ⚠️ SQLFrame on DuckDB, without a JVM. Not every PySpark function exists |
| High availability | ✅ † | ✅ † | ❌ **One studio pod by design** (SQLite). Kubernetes restarts it, but it has no second copy to take over |
| Kubernetes | Managed service † | Managed service † | ⚠️ Helm chart, tested in CI on a one-node kind cluster. k3s, microk8s and KubeRay were not tested |
| ARM64 | Not compared | Not compared | ⚠️ Not built or tested in CI |
| Self-hosted and offline | ❌ † | ❌ † | ✅ After installation, if the needed images and DuckDB extensions are already there and you use local models |
| Managed service with an SLA | ✅ † | ✅ † | ❌ You run, update and back it up yourself |

## 2. Catalog, governance and sharing

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Three-level names | ✅ † | ✅ † | ✅ |
| File volumes | ✅ Volumes † | ⚠️ Stages † | ⚠️ List, upload, preview and delete. **No download and no presigned links**; an external location must be inside the warehouse folder |
| Table lineage | ✅ [Recorded automatically][dbx-lineage] | ✅ [Lineage tab][sf-lineage] | ✅ From SQL, jobs, dbt, dashboards, Auto Loader and streams, including the files a query reads. Not every SQL statement can be analysed. Names after a `USE` resolve where the `USE` points |
| Column lineage | ✅ [With gaps, such as UDFs and path-based references][dbx-lineage] | ✅ [Per column, also through GET_LINEAGE][sf-lineage] | ❌ Not in the lineage view. It is only used internally, to carry dbt tags over |
| Lineage follows access rights | ✅ [Without access, only a masked node][dbx-lineage] | ✅ † | ✅ Tables, jobs, saved queries, dashboards, SQL text and the counts are filtered |
| Row filters and column masks | ✅ [Per table or by policy][dbx-mask] | ✅ [Masking and row access policies][sf-table] | ✅ Based on tags, by rewriting the query. This is done by the application, not by the storage |
| Tags and tag-based policies | ✅ [ABAC with governed tags; DENY policies are in beta][dbx-abac] | ⚠️ [Masking is generally available; row access by tag was listed as public preview][sf-abac] | ✅ |
| Grants on tables and schemas | ✅ † | ✅ † | ⚠️ SELECT and MODIFY, plus SELECT on columns. The default catalog is open to every studio user |
| Time travel | ✅ [In SQL; about 7 days by default][dbx-history]. [On tables with ABAC policies: beta][dbx-abac-time] | ✅ [In SQL][sf-time] | ⚠️ Look at, compare and restore a version in the studio. **Not in a query:** `VERSION AS OF` and `AT (VERSION => n)` both fail |
| Cloning without copying data | ✅ [Shallow clone][dbx-clone] | ✅ [Clone][sf-clone] | ✅ `SHALLOW CLONE`, with hard links, for local tables |
| Open sharing with other organisations | ✅ [OpenSharing, formerly Delta Sharing][dbx-share] | ⚠️ Own sharing, mainly between accounts † | ⚠️ Delta Sharing server. Tables with masks, row filters, deletion vectors or column mapping are refused. The Delta response format has not been tested from start to finish |
| Marketplace | ✅ [Databricks Marketplace][dbx-share] | ✅ † | ❌ |
| Reviewed data releases to suppliers | Not compared | Not compared | ✅ Supplier portal: approval by a second person, separate copies, passkeys, released dashboard apps and audit reports. Its own process, key and session store; it reads studio data read-only. A security check was done and its findings fixed, but it is **not yet open to the internet** |

## 3. SQL and dashboards

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| SQL editor | ✅ † | ✅ † | ✅ |
| SQL clients outside the browser (psql, Python, DBeaver) | ✅ Own JDBC / ODBC drivers and a Python connector, with personal access tokens † | ✅ Own JDBC / ODBC drivers and a Python connector † | ⚠️ The Postgres protocol: psql, psycopg, pg8000 and pgjdbc (DBeaver) with a personal access token; read-only, with the user's own rights; no driver of its own |
| Result cache | ✅ [Local, plus a remote cache on serverless, 24 h][dbx-cache] | ✅ [24 h, extended on reuse up to 31 days][sf-cache] | ⚠️ Dashboard widgets only, in memory, lost at a restart |
| Chart types | Not counted again | Not counted again | ✅ At least 17 chart types, plus tables. The earlier comparison of numbers was dropped |
| Download a widget's data | ✅ [CSV, TSV and Excel, up to 1 million Excel rows][dbx-export] | ⚠️ [Worksheet results as CSV or TSV; legacy dashboards are being retired][sf-export] | ✅ CSV, Excel, JSON and Parquet |
| Download a chart as an image | ✅ [PNG][dbx-export] | Not confirmed | ❌ Routes to store a PNG or SVG exist, but the studio has no button for it |
| Filter by clicking a chart | ✅ † | ✅ † | ✅ |
| Automatic refresh | ✅ † | ✅ † | ⚠️ With a countdown. Code for refreshing only new rows exists, but this review did not confirm that it works |
| Themes and branding | ✅ [Colours, fonts and backgrounds per dashboard; custom account URL][dbx-theme] | Not checked | ⚠️ Title, logo, icon, sign-in message and footer. Dashboards have a light and a dark theme, **without your own colours** |
| Embedding | ✅ [Iframe; people without an account in preview][dbx-embed] | Not checked | ⚠️ Iframe, only for signed-in users with access |
| Reports by email on a schedule | ✅ [Email, Slack and Teams][dbx-export] | Not checked | ⚠️ Email with exported files, set up by admins and power users. "PNG" sends a CSV file. Before this revision, creating an export in the studio failed |

## 4. Notebooks and development

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Notebooks | ✅ † | ✅ [Notebooks in Workspaces][sf-git] | ✅ One kernel per user and notebook, each under its own operating system user. **Only admins run outside the sandbox**: every other account runs in a separate sandbox container that writes tables, volume files and MLflow runs only through checked routes, so masks, row filters and grants apply there too |
| Languages | Python, SQL, Scala and R † | Python and SQL † | ⚠️ Python, SQL and Markdown. Shell commands through IPython. **No Scala or R** |
| Private files per user | ✅ † | ✅ [A private workspace per user][sf-work] | ✅ |
| Code editor for files | ✅ † | ✅ [Workspaces][sf-work] | ✅ Python, SQL, Markdown and other text files, and dbt models, in the same code editor as the SQL editor (colours, Ctrl+S, a warning before unsaved text is lost). Workspace `.py` files cannot be imported by notebooks |
| Git | ✅ † | ✅ [Pull, commit, push and conflicts in Workspaces][sf-git] | ⚠️ The dbt project and shared notebooks only, not personal files. Pull requests, differences and conflicts work. Only Gitea was tested for real, GitHub and GitLab against stand-ins |
| Working together in one notebook | ✅ † | Not checked | ❌ No live editing together |

## 5. Asking questions in plain language

| Topic | Databricks Genie | Snowflake Cortex | Data Kiln Works Genie |
|---|---|---|---|
| Question to SQL | ✅ † | ✅ [Cortex Analyst][sf-analyst] | ⚠️ Works with a model you connect. **Without one, or if the model fails, it uses simple built-in rules**, which are no substitute for a model |
| Follow-up questions and saved chats | ✅ † | ✅ [Follow-up questions][sf-analyst] and [saved threads in Snowflake Intelligence][sf-agents] | ✅ Chats per user |
| Charts | ✅ † | ✅ [Agents can make charts][sf-agents] | ⚠️ Bar, line, pie or table, as suggested by the model |
| Business terms and meaning | ✅ † | ✅ † | ⚠️ Table and column information plus sample rows; no semantic model |
| Confidence score | Not compared | Not compared | ❌ **Does not exist.** Genie gives an explanation, not a score or step-by-step reasoning |
| SQL assistant in the editor | ✅ Databricks Assistant † | ✅ [CoCo, formerly Cortex Code][sf-coco] | ⚠️ Writes SQL with a connected model only. Without one, or when the model fails, it says so and **never makes up a query** |
| Models on your own hardware | ❌ † | ❌ † | ✅ Ollama, LM Studio or any OpenAI-compatible server on a private address |

## 6. AI and models in SQL

This was the least accurate part of the earlier version: it gave DKW 9 out of 9.

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Ask an LLM in SQL | ✅ [`ai_query`][dbx-aiq] | ✅ [`AI_COMPLETE`][sf-ai] | ⚠️ `ai_query` asks a local OpenAI-compatible server (private, NetBird or loopback address only), for admins and power users in the SQL editor, with the models an admin allowed and limits per query. No cloud models, no `returnType` / `modelParameters` |
| Classify text | ✅ [`ai_classify`][dbx-aic] | ✅ [`AI_CLASSIFY`][sf-ai] | ❌ `ai_classify` takes a model name and features. Text with labels gives an error |
| Summarise, translate, sentiment | ✅ [All three; sentiment was listed as public preview][dbx-ai] | ✅ [Translate, sentiment and a replacement for `SUMMARIZE`][sf-aimig] | ❌ The functions do not exist |
| Vector search | ✅ [`vector_search`][dbx-ai] | ✅ [Vector similarity functions][sf-vec] | ❌ `vector_search` does not exist |
| Predict with a registered model | ✅ † | ✅ † | ⚠️ `predict` and `predict_score`: the model's own prediction or an error. Your own models run in a locked-down model runner, see below |
| Choose a model version by alias | ✅ † | Not checked | ✅ For example `@champion` |
| Explain a prediction | ⚠️ SHAP in Python † | ✅ [Shapley values, also from SQL (the overview calls it a preview)][sf-explain] | ❌ `ai_explain` returns a recommendation text, or "No action required.". It does not explain the model |

> **Predictions:** they come from the registered model, or you get an error. Your own scikit-learn, XGBoost and LightGBM models run in
> the separate `model-runner` container (no network, no data, no keys), because loading a model file runs its code. Other libraries, ONNX
> and GPU models are not supported, and the Helm chart has no runner. The two sample models are demo formulas and say so in every result.

## 7. Machine learning and LLM tracing

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Experiment tracking | ✅ MLflow † | ✅ [Runs, metrics and comparison][sf-exp] | ⚠️ An MLflow-style API and screens, not the full MLflow server |
| Model registry | ✅ † | ✅ † | ✅ Versions, stages and aliases |
| Model serving | ✅ † | ✅ [Container services][sf-serve] | ⚠️ Databricks-style input; the model file runs in the separate `model-runner` container (scikit-learn, XGBoost, LightGBM). No serving container per endpoint, no GPU |
| Stops serving when idle | ✅ † | ✅ [Default: stops after 30 min without traffic][sf-serve] | ❌ An endpoint's status can be changed, but there is no serving container to stop |
| Artifacts | ✅ † | ✅ † | ⚠️ Local artifact store. An S3 store was not confirmed |
| LLM traces, spans and feedback | ✅ MLflow Tracing † | ✅ [Traces, spans and evaluations][sf-obs] | ✅ Stored and shown in the studio. No built-in automatic evaluation was found |
| Prompt playground | ✅ [Models side by side][dbx-play] | ✅ † | ✅ Models side by side, plus templates. This review found no cost calculation, although the earlier version listed one |

## 8. Data engineering

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| dbt | ✅ [dbt tasks in jobs][dbx-dbt] | ✅ [dbt Projects on Snowflake, generally available since November 2025][sf-dbt] | ✅ Run and edit in the studio; tables become Delta tables. Output appears when the run ends, **not live**. The studio has no screen for dbt docs. Models are edited in a code editor, and dbt runs under its own operating system account without the studio's keys |
| Jobs | ✅ † | ✅ Tasks † | ✅ Schedules, triggers, retries, timeouts, parameters, repair, a graph and optional parallel tasks. All inside the one studio process |
| Streaming | ✅ Structured Streaming † | ✅ † | ⚠️ Small batches from Kafka into Delta, exactly once. No streaming SQL and no windows |
| Loading files automatically | ✅ Auto Loader † | ✅ Snowpipe † | ✅ Local, S3, Azure, GCS, HTTP and SFTP. Instant for local files and S3 webhooks, otherwise by checking on a timer. No cloud queues. Azure and GCS were tested on stand-ins |
| Connectors for business systems | ✅ † | ✅ † | ⚠️ HTTP, REST and SFTP only |
| New or changed columns | ✅ † | ⚠️ † | ✅ Add, rescue or stop |
| Bad files and load history | ✅ † | ✅ † | ✅ |

## 9. Security and sign-in

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Single sign-on | ✅ † | ✅ † | ✅ OIDC and SAML; both were tested with Keycloak |
| Multi-factor sign-in and passkeys | ⚠️ [Their advice: set it up at your identity provider][dbx-net] | ✅ † | ✅ Authenticator app, passkeys, backup codes and a policy for local and LDAP accounts |
| LDAP sign-in | Through an identity provider † | Through an identity provider † | ✅ |
| User provisioning | ✅ [Automatic identity management or SCIM][dbx-net] | ✅ SCIM † | ⚠️ SCIM 2.0 for users and groups, without bulk, sorting or ETags |
| Network rules | ✅ [Rules on identity, network and access type, with a test mode][dbx-net] | ✅ For the account or per user † | ✅ For the whole studio, per role and per user. A test mode only for the whole studio |
| Access to jobs | ✅ Can be shared † | ✅ Can be shared † | ⚠️ The owner and admins only; a job cannot be shared |
| Independent security audit | ✅ † | ✅ † | ❌ None. The project's own access review was not line by line, and limits remain. For example, admins' notebooks (the only ones outside the sandbox) can read every catalog's files. Admins' SQL no longer reaches the server's own files |
| SOC 2, HIPAA and similar | ✅ † | ✅ † | ❌ A self-hosted installation does **not** get these from its host |

## 10. Alerts and messages

| Topic | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Email | ✅ [Notification destinations][dbx-notify] | ✅ [Emails sent from SQL, for example by an alert][sf-email] | ✅ Through your own mail server; its certificate is always checked |
| Slack, Teams, PagerDuty and webhooks | ✅ [All four][dbx-notify] | ✅ [Through webhooks][sf-hook] | ✅ Also a Discord template |
| Delivery history | Not checked | ✅ [Every attempt, up to 14 days][sf-hist] | ⚠️ For webhooks (about 1,000 entries) and in each job run, not one history for every channel |
| Who can send | Not compared | [Needs rights on the integration][sf-hook] † | ✅ Admins and power users: direct messages, alerts, jobs and scheduled exports. Alerts, jobs and exports check their owner's role again when sending |

## 11. New since 1 December 2026

### Databricks and Snowflake: notable features released or reaching general availability in 2026

These are additions to the comparison, not a full list. Most have no counterpart in DKW, and DKW does not plan to copy them all.

| Feature | Databricks | Snowflake | Data Kiln Works |
|---|---|---|---|
| Managed Postgres next to the lakehouse | ✅ [Lakebase][dbx-lakebase], generally available on AWS since January 2026 (other clouds later) | ✅ [Snowflake Postgres][sf-pg], generally available since February 2026 | ❌ Only DuckDB on Delta tables; SQLite for the studio's own data |
| AI assistant for business users | ✅ [Genie One][dbx-genie1] (formerly Databricks One): chat, memory, desktop app | ✅ [CoWork][sf-cowork] (formerly Snowflake Intelligence) | ⚠️ Genie chats per user with a connected model; no memory, agents or desktop app |
| Coding agent | ✅ Genie Code † | ✅ [CoCo][sf-coco] (formerly Cortex Code) in Snowsight, a desktop IDE and a CLI | ⚠️ SQL assistant in the editor only |
| Agent platform | ✅ Agent Bricks † | ✅ Agents in CoWork † | ❌ |
| Central gateway for LLM use (budgets, rate limits, logging) | ✅ [Unity Gateway][dbx-gateway], generally available since August 2026; its service policies are in beta | Not checked | ⚠️ `ai_query` only: an admin allowlist of models, limits per query, local servers only |
| Managed ingestion connectors | ✅ Lakeflow Connect † | ✅ [Openflow][sf-openflow] (Apache NiFi based, about 28 connectors) | ⚠️ HTTP/REST, SFTP, Kafka and object storage |
| Grants that expire by themselves | Not checked | ✅ [Temporary role grants][sf-tempgrant], generally available since 1 December 2026 | ❌ |
| Business definitions for AI questions | ✅ Genie Ontology † | ✅ Semantic views † | ❌ Table and column information only |

Sources: the vendors' own documentation and announcements, found through search on 10 December 2026; rows with † come from secondary summaries of the vendors' June 2026 conferences only.

### Data Kiln Works since 1 December 2026

- **Notebooks:** every account except admins runs in the sandbox, which can now write tables, volume files and MLflow runs through checked
  routes; admins' notebooks got `/Volumes` support in `dbutils.fs` and the Spark reader.
- **Models and AI:** the separate model runner for your own models; `ai_query` and the SQL assistant use a local OpenAI-compatible server
  (admins and power users, with limits). The SQL assistant no longer invents a query without a model.
- **Security:** admins' SQL is kept off the server's files; dbt runs under its own account; the supplier portal has its own key and store
  and was hardened after a security check; mail server certificates are always checked.
- **Postgres access:** psql, Python scripts and DBeaver read the lakehouse through a separate gateway with personal access tokens,
  read-only and governed like the SQL editor.
- **Editing and results:** a code editor for workspace text files and dbt models; long result values wrap and open as rendered Markdown.
- **Smaller:** a message when a session has ended, an offer to reload after an update, the first query no longer waits for Ray, dates in
  ISO format, the dashboard Email dialog sends what it says.

---

## Costs

The earlier version compared estimated cloud bills with **$0** for DKW. Those estimates had no sources and the comparison was not fair, so it
was removed. DKW has no usage fee of its own, but you still pay for:

- servers, storage, power, network and backups, plus hardware for local models
- time for installing, updating, monitoring, security and incidents, often the largest cost
- external services you connect, such as hosted models or cloud storage

For a fair comparison, take one real month of work, use the vendors' own price calculators with your region and discounts, and include the
hours your team spends on running DKW.

## Which one to choose

**Choose Databricks** for large Spark workloads, streaming, managed machine learning and model serving, or a managed lakehouse.

**Choose Snowflake** for managed SQL with many users at once, AI functions in SQL, sharing with other Snowflake users or its marketplace.

**Choose Data Kiln Works** if all of these are true:
- The data and queries fit on hardware you manage. **Test this with your own data first.**
- Keeping control of the data, working offline or having open Delta tables matters more than a managed service.
- One studio instance, with short interruptions during updates, is acceptable.
- Someone can look after security, updates, backups and restores.
- You don't need the features marked ❌ above, especially AI functions in SQL and high availability.

---

## What changed in this re-evaluation

**Data Kiln Works claims that were wrong or too strong**
- **Did not exist:** `ai_summarize`, `ai_translate`, `ai_analyze_sentiment`, `vector_search`, presigned links for volumes, column lineage in
  the lineage view, Genie's confidence score, stopping model serving when idle, and live dbt output.
- **Did something else:** `ai_query` never called an LLM (it returned your own text as if it were an answer; then an error; since 2 December 2026 it asks a local LLM), `ai_classify` does not classify text and `ai_explain` does not explain a model.
  Predictions could come from a fixed formula without saying so (fixed later on 1 December 2026).
- **Too strong:** high availability (one pod), `VERSION AS OF` (not in queries), PNG and SVG export (no button), nine custom colours (removed),
  the result cache (dashboards only), "100% PySpark syntax", and certifications that were "inherited" from the host.
- **Never measured or tested:** "under 20 ms", "0.05 s" start-up, "10-50 TB", ARM64 and Raspberry Pi, and KubeRay.

**Databricks and Snowflake claims that were wrong or out of date**
- **Databricks** does have widget downloads, Excel and PNG export, themes, serverless start-up in seconds, a result cache that outlives a
  warehouse restart, dbt tasks, side-by-side models, a marketplace and network rules for selected identities.
- **Snowflake** does have built-in dbt, support for PySpark code, Git with push, private workspaces, traces and spans, Shapley values from
  SQL, experiment tracking, serving that stops when idle, webhooks, and a notification history.

**The score was removed** because its method could not be fair: a row without a mark gave every platform a point, small DKW extras had their
own rows while much larger cloud features did not, and 121% and 143% were ratios between those totals, not "parity".

**Still to do:** check every † cell, try the same tasks on all three platforms, and measure speed and cost with the same data.

[dbx-wh]: https://docs.databricks.com/aws/en/compute/sql-warehouse/warehouse-types
[dbx-cache]: https://docs.databricks.com/aws/en/sql/user/queries/query-caching
[dbx-export]: https://docs.databricks.com/aws/en/ai-bi/release-notes/2026
[dbx-theme]: https://learn.microsoft.com/en-us/azure/databricks/ai-bi/release-notes/2025
[dbx-embed]: https://docs.databricks.com/aws/en/dashboards/share/embedding/
[dbx-dbt]: https://docs.databricks.com/aws/en/jobs/how-to/use-dbt-in-workflows
[dbx-notify]: https://docs.databricks.com/aws/en/admin/workspace-settings/notification-destinations
[dbx-share]: https://docs.databricks.com/aws/en/data-sharing/
[dbx-play]: https://docs.databricks.com/aws/en/large-language-models/ai-playground
[dbx-net]: https://docs.databricks.com/aws/en/security/network/context-based-policies
[dbx-lineage]: https://docs.databricks.com/aws/en/data-governance/unity-catalog/data-lineage
[dbx-mask]: https://docs.databricks.com/aws/en/data-governance/unity-catalog/filters-and-masks
[dbx-abac]: https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/core-concepts
[dbx-abac-time]: https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/time-travel
[dbx-history]: https://docs.databricks.com/aws/en/tables/history
[dbx-clone]: https://docs.databricks.com/aws/en/delta/clone
[dbx-aiq]: https://docs.databricks.com/aws/en/sql/language-manual/functions/ai_query
[dbx-aic]: https://docs.databricks.com/aws/en/sql/language-manual/functions/ai_classify
[dbx-ai]: https://docs.databricks.com/aws/en/large-language-models/ai-functions
[sf-table]: https://docs.snowflake.com/en/sql-reference/sql/alter-table
[sf-abac]: https://docs.snowflake.com/en/user-guide/tag-based-policies
[sf-time]: https://docs.snowflake.com/en/user-guide/data-time-travel
[sf-clone]: https://docs.snowflake.com/en/sql-reference/sql/create-clone
[sf-cache]: https://docs.snowflake.com/en/user-guide/querying-persisted-results
[sf-ai]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/aisql
[sf-aimig]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/aisql-migrate-legacy-functions
[sf-vec]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/vector-embeddings
[sf-dbt]: https://docs.snowflake.com/en/release-notes/2025/other/2025-11-06-dbt-projects-on-snowflake-ga
[sf-spark]: https://docs.snowflake.com/en/developer-guide/snowpark-connect/snowpark-connect-overview
[sf-lineage]: https://docs.snowflake.com/en/user-guide/ui-snowsight-lineage
[sf-export]: https://docs.snowflake.com/en/user-guide/ui-snowsight-query
[sf-git]: https://docs.snowflake.com/en/user-guide/ui-snowsight/workspaces-git
[sf-work]: https://docs.snowflake.com/en/user-guide/ui-snowsight/workspaces
[sf-analyst]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-analyst
[sf-agents]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-monitor
[sf-explain]: https://docs.snowflake.com/en/developer-guide/snowflake-ml/model-registry/model-explainability
[sf-exp]: https://docs.snowflake.com/en/developer-guide/snowflake-ml/experiments
[sf-serve]: https://docs.snowflake.com/en/developer-guide/snowflake-ml/inference/service-management
[sf-obs]: https://docs.snowflake.com/en/user-guide/snowflake-cortex/ai-observability
[sf-email]: https://docs.snowflake.com/en/user-guide/email-stored-procedures.html
[sf-hook]: https://docs.snowflake.com/en/user-guide/notifications/webhook-notifications
[sf-hist]: https://docs.snowflake.com/en/sql-reference/functions/notification_history
[sf-coco]: https://www.snowflake.com/en/product/snowflake-coco/
[sf-cowork]: https://www.snowflake.com/en/product/snowflake-cowork/
[sf-pg]: https://docs.snowflake.com/en/release-notes/2026/other/2026-02-24-snowflake-postgres-ga
[sf-openflow]: https://docs.snowflake.com/en/user-guide/data-integration/openflow/connectors/about-openflow-connectors
[sf-tempgrant]: https://docs.snowflake.com/en/release-notes/2026/other/2026-12-01-temporary-role-grants-ga
[dbx-lakebase]: https://docs.databricks.com/aws/en/release-notes/lakebase/
[dbx-genie1]: https://docs.databricks.com/aws/en/ai-bi/release-notes/2026
[dbx-gateway]: https://docs.databricks.com/aws/en/ai-gateway/ai-governance
