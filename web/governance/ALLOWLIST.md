# Governance coverage allowlist

Every place in `web/` that executes SQL on a DuckDB connection is listed here or is *governed*
(its enclosing function calls the gateway: `govern_sql`, `governed_sql_or_raise`, `_gov_or_403`, `masked_relation`,
`mask_arrow`, ...). `scratch/test_governance_coverage.py` fails when a new, unreviewed site appears, so new data-reading
code cannot silently bypass column masking. To add a site: make it call the gateway, or add a row below with the
reason it does not need to. `file.py::*` covers every function in a file.

| Site | Status | Why it does not read governed data |
| :--- | :--- | :--- |
| ai_sql.py::rewrite_for_budget | sqlite | Renders the already governed SQL text again with sqlglot after renaming ai_query calls to ai_query_llm; executes nothing (execute_sql runs the result on its governed path) |
| alerts.py::* | sqlite | SQLite alert store; the alert query itself runs in `execute_alert_check`, which checks the owner's catalog access (enforce_sql_permissions) and is governed as the alert's owner |
| apps.py::_conn | sqlite | The `apps` metadata table (auth.db, SQLite): id/name/owner/visibility only, no warehouse data |
| apps.py::create_app | sqlite | Writes the `apps` metadata row; the zip's files go straight to disk, never through DuckDB |
| apps.py::get_app | sqlite | Reads the `apps` metadata row |
| apps.py::list_apps | sqlite | Reads the `apps` metadata table |
| apps.py::update_app_files | sqlite | Updates the `apps` metadata row's `updated_at`; the redeploy zip goes straight to disk |
| apps.py::update_app_meta | sqlite | Updates the `apps` metadata row (name/visibility) |
| apps.py::delete_app | sqlite | Deletes the `apps` metadata row; the actual data-reading site, `_run_app_query`, is governed (`gov_gateway.govern_sql`) and is not in this list |
| autoloader.py::* | sqlite | SQLite checkpoint store |
| pg_catalog.py::_rewrite_node | metadata | Builds sqlglot expressions for a catalogue query (`.sql()` text only); executes nothing |
| pg_catalog.py::_type_name | metadata | Renders a cast's type name with sqlglot; executes nothing |
| pg_catalog.py::rewrite | metadata | Rewrites a Postgres catalogue query with sqlglot; executes nothing |
| pg_catalog.py::_views | metadata | Creates the temp views and macros of a session's catalogue connection: an in-memory DuckDB of EMPTY tables, no warehouse attached, external access off |
| pg_catalog.py::build | metadata | Creates that in-memory catalogue (empty tables with the columns of the tables the user may read, described through govern_sql in `_columns`) |
| pg_catalog.py::run | metadata | Runs a catalogue query on the session's in-memory catalogue connection, which holds no data and no warehouse |
| pg_wire.py::_execute | executor | Runs only `result.sql` that `_run` got from `govern_sql` for the session's user (after the read-only rule and enforce_sql_permissions READ), on the session's own read-only connection |
| pg_wire.py::_use | setup | `USE "<catalog>".dbo` on a session cursor; the catalog id was validated at sign-in and is one the user may read |
| portal_apps.py::_execute | executor | Runs only `gov.sql` that `_govern` produced for the supplier viewer (enforce_sql_permissions + govern_sql as Principal.from_user) on a connection with only the portal catalog attached |
| portal_apps.py::rewrite_ds | sqlite | Rewrites `ds.<name>` to `portal.<audience>.<name>` in the SQL text with sqlglot; executes nothing |
| portal_build.py::_builds | sqlite | Reads portal_builds bookkeeping rows (portal.db) to decide whether a copy is stale |
| portal_build.py::_record | sqlite | Writes a portal_builds bookkeeping row (portal.db); the build's own query in `compute` is governed as the audience |
| portal_build.py::_set_state | sqlite | Release state transition approved -> published in portal.db |
| portal_build.py::audience_state_hash | sqlite | Reads the audience group's grants (auth.db) and principal attributes (governance.db) to detect stale copies; no user SQL |
| portal_release.py::_transition | sqlite | One conditional UPDATE of a release's state in portal.db (four-eyes: the first decision wins); no user SQL |
| portal_store.py::* | sqlite | Supplier-portal store (portal.db: audiences, dataset definitions, builds, the append-only audit trail); runs no user SQL, the copies are built in web/portal_build.py |
| sandbox_reads.py::* | sqlite | Which warehouse tables each user's sandboxed notebooks read (sandbox_reads.db), for copying tags on DataFrame writes; runs no user SQL |
| semantics.py::_save | sqlite | Business-definitions store (semantics.db): writes a join, term or example row; no warehouse data |
| semantics.py::delete | sqlite | Business-definitions store: deletes a join, term or example row |
| semantics.py::describe | sqlite | Business-definitions store: writes table and column descriptions |
| semantics.py::descriptions_for | sqlite | Business-definitions store: reads descriptions, filtered to the tables the caller may read |
| semantics.py::knowledge_for | sqlite | Business-definitions store: reads joins, terms and examples, filtered to the tables the caller may read |
| semantics.py::purge | sqlite | Business-definitions store: removes the entries of a dropped table or catalog |
| semantics.py::table_description | sqlite | Business-definitions store: reads one table's descriptions (the route checks that the caller may read the table) |
| semantics.py::tables_of_query | sqlite | Parses an example's SQL with sqlglot to list its tables; executes nothing |
| quality.py::init_quality_db | sqlite | Quality-check store (quality.db): creates its tables and adds the `on_load` column; no warehouse data |
| quality.py::record_load_run | sqlite | Quality-check store: records a load check's counts per rule (no values) as a run; no warehouse data |
| quality.py::load_rules | sqlite | Quality-check store: checks that the rules table and its `on_load` column exist before reading the load rules; no warehouse data |
| mviews.py::_conn | sqlite | Self-refreshing view store (mviews.db): opens it and creates its tables; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::get | sqlite | Self-refreshing view store (mviews.db): reads one view's definition; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::get_by_id | sqlite | Self-refreshing view store (mviews.db): reads one view's definition; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::list_all | sqlite | Self-refreshing view store (mviews.db): lists the definitions; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::save | sqlite | Self-refreshing view store (mviews.db): writes a definition; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::set_state | sqlite | Self-refreshing view store (mviews.db): writes a view's state; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::delete | sqlite | Self-refreshing view store (mviews.db): deletes a definition and its refreshes; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::record_refresh | sqlite | Self-refreshing view store (mviews.db): records a refresh's status (no values); no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::refreshes | sqlite | Self-refreshing view store (mviews.db): reads the recorded refreshes; no warehouse data (the view's query runs governed as its owner in `_read_result`) |
| mviews.py::reset_stale | sqlite | Self-refreshing view store (mviews.db): marks a refresh cut off by a restart as failed; no warehouse data |
| mviews.py::_check_shape | metadata | `Table.sql(dialect=...)` renders a table name for an error message (sqlglot); nothing is executed |
| quality_load.py::__init__ | volume-files | A private in-memory DuckDB per loaded file, for checking that file's own batches; attaches no catalog |
| quality_load.py::_failing_rows | volume-files | Evaluates a rule's per-row expression on the registered batch of the file being loaded (not a table read: the loader's own input, before it is written) |
| quality_load.py::check | volume-files | Describes the registered batch's columns on the same private connection; no table, no catalog |
| quality.py::_check_condition | sqlite | Parses a custom rule's condition to validate it; executes nothing |
| quality.py::_condition_sql | sqlite | Writes a stored condition back through sqlglot before a check runs it; executes nothing (the check query is governed in `_governed`) |
| quality.py::_ensure_table_row | sqlite | Quality-check store (quality.db): creates a table's check-set row; no warehouse data |
| quality.py::due_refs | sqlite | Quality-check store: reads the schedules to find the tables that are due |
| quality.py::_governed | executor | Runs a quality rule's query: `_governed_sql` applies `enforce_sql_permissions` and `gateway.govern_sql` as the checks' owner first |
| quality.py::_literal | sqlite | Writes a rule's limit as a SQL literal; executes nothing |
| quality.py::_rule_row | sqlite | Quality-check store: reads one rule row |
| quality.py::add_rule | sqlite | Quality-check store: writes a rule row (the table's columns come from the governed `table_columns`) |
| quality.py::delete_rule | sqlite | Quality-check store: deletes a rule row |
| quality.py::list_rules | sqlite | Quality-check store: reads a table's rule rows |
| quality.py::purge | sqlite | Quality-check store: removes the checks and history of a dropped table or catalog |
| quality.py::_table_row | sqlite | Quality-check store: reads a table's check-set row |
| quality.py::set_schedule | sqlite | Quality-check store: writes a table's schedule, owner and messages |
| quality.py::scheduler_loop | sqlite | Quality-check store: clears runs a stopped studio left marked as running |
| quality.py::states_for | sqlite | Quality-check store: reads each table's state, filtered to the tables the caller may read |
| quality.py::run_table | sqlite | Quality-check store: records a run, its results and the table's state; the rules' queries go through `_governed` |
| quality.py::table_columns | executor | DESCRIBE of the governed `SELECT * ... LIMIT 0` (`_governed_sql`, as the owner): column names and types only |
| vector_index.py::_build | executor | Search index build: every query of the table is `_governed` (enforce_sql_permissions + govern_sql as the index owner), on a fresh read-only connection; the store write is the index's own row |
| vector_index.py::table_columns | executor | DESCRIBE of the governed `SELECT * ... LIMIT 0` (as the user / owner): column names and types only |
| vector_index.py::_remove | sqlite | Search-index store (vector.db): deletes an index's definition; no warehouse data |
| vector_index.py::_row | sqlite | Search-index store: reads one definition; no warehouse data |
| vector_index.py::_update | sqlite | Search-index store: updates a definition's state and counts; no warehouse data |
| vector_index.py::create | sqlite | Search-index store: inserts a definition after the column was checked as the caller (governed DESCRIBE) |
| vector_index.py::all_searchable | sqlite | Search-index store: lists the searchable definitions; Ask Data keeps only the tables the asker may read, and each lookup is governed |
| vector_index.py::find | sqlite | Search-index store: looks a definition up by table and column; no warehouse data |
| vector_index.py::gov_state | sqlite | Reads the owner's grants, catalog permissions and principal attributes to hash them; no warehouse data |
| vector_index.py::indexes_of | sqlite | Search-index store: lists a table's definitions (the route checks the caller may read the table) |
| vector_index.py::init_db | sqlite | Search-index store: creates its table; no warehouse data |
| vector_index.py::purge | sqlite | Search-index store: removes the indexes of a dropped table or catalog |
| vector_index.py::recover_on_start | sqlite | Search-index store: resets builds a restart interrupted; no warehouse data |
| vector_index.py::refresh_tick | sqlite | Search-index store: lists the definitions to check; each refresh runs through `_build` |
| vector_search_sql.py::_visible_hashes | executor | The caller's `SELECT DISTINCT sha256(column)` after enforce_sql_permissions + `enforce.rewrite_for_principal` as the caller (their masks and row filters); hashes only, used to rank, never returned |
| app_forms.py::_conn | sqlite | App-form request ids (app_forms.db): creates the table; no warehouse data |
| app_forms.py::_stored_answer | sqlite | App-form request ids: reads the stored answer of a repeated request (counts and a version, no values) |
| app_forms.py::_store_answer | sqlite | App-form request ids: records a submit's answer (counts and a version, no values) |
| app_forms.py::prune | sqlite | App-form request ids: deletes ids older than 7 days |
| app_forms.py::_inside_filters | executor | A private in-memory DuckDB over ONE constructed row (the row a form would write), checked against the writer's row-filter predicates from governance; attaches no catalog, returns a count only. The governed visibility count (`_visible_count`) goes through enforce_sql_permissions + gateway.govern_sql; the write itself is delta-rs (no DuckDB) from a validated form definition |
| vector_search_sql.py::expand | executor | Runs only the governed DESCRIBE (`vector_index.table_columns`) and `_visible_hashes`; the statement it writes is governed by `enforce.govern` right after |
| quality.py::update_rule | sqlite | Quality-check store: updates a rule row |
| quality.py::view | sqlite | Quality-check store: reads a table's rules and history; values only for a viewer `show_values` allows |
| semantics.py::visible_tables | metadata | Lists table names from information_schema.tables and keeps the ones `table_reader` allows; reads no rows |
| metric_views.py::expand | sqlite | Renders the user's statement again with sqlglot after replacing each block that reads a metric view by its aggregate query over the source tables; reads only column metadata (catalog_meta) and executes nothing (it runs at the top of `enforce.govern`, so the result is governed like the same query written by hand; it checks READ on every source table itself) |
| metric_views.py::_rewrite_block | sqlite | Builds that aggregate query's sqlglot nodes (`.sql()` text only); executes nothing |
| metric_views.py::fix | sqlite | sqlglot transform callback of `_rewrite_block` (dimension / MEASURE() replacement); executes nothing |
| metric_views.py::all_views | sqlite | Metric view definitions in semantics.db; no warehouse data |
| metric_views.py::clean | metadata | Checks a definition with sqlglot and reads the source tables' columns (catalog_meta); reads no rows |
| metric_views.py::save | sqlite | Writes a metric view definition to semantics.db; no warehouse data |
| metric_views.py::get_by_id | sqlite | Reads a metric view definition from semantics.db |
| metric_views.py::delete | sqlite | Deletes a metric view definition from semantics.db |
| metric_views.py::purge | sqlite | Removes metric view definitions of a dropped table or catalog from semantics.db |
| time_travel_sql.py::expand | sqlite | Renders the user's statement again with sqlglot after replacing `t VERSION AS OF n` by `delta_scan(<t's folder>, version => n)`; executes nothing (it runs inside `enforce.govern`, before the rewrite, so the scan is governed like any scan of t's files) |
| time_travel_sql.py::_scan_for | sqlite | Builds the `delta_scan(...)` table node with sqlglot; executes nothing |
| time_travel_sql.py::_table_path | metadata | Reads the table's view definition from duckdb_views() to find its folder; reads no rows |
| time_travel_sql.py::_time_ms | executor | Evaluates a validated time (literals, TIMESTAMP / DATE casts, now() +/- intervals; no column, function or query) on a private in-memory DuckDB with nothing attached |
| kernel_time_travel.py::clause | executor | Runs inside an admin's own notebook kernel (local kernels are admins only), on that kernel's connection with its own file rights; builds the VERSION / TIMESTAMP AS OF text that time_travel_sql.expand then turns into a scan |
| kernel_time_travel.py::table | executor | Same kernel-side code: spark.read.option('versionAsOf').table(...) reads through the kernel's own connection, never in the studio |
| kernel_time_travel.py::load | executor | Same kernel-side code: .format('delta').option('versionAsOf').load(folder) as the kernel's own user |
| kernel_time_travel.py::studio_or_local_sql | executor | Same kernel-side code: reads the local copy of rows the studio already returned (and governed) for this kernel's owner from POST /api/kernel/sql, on the kernel's raw connection so the shim does not record the read a second time |
| time_travel_sql.py::_changes_for | sqlite | Builds the change feed of `table_changes(...)` with sqlglot as a UNION of `delta_scan(<t's folder>, version => n)` scans; executes nothing (it runs inside `enforce.govern`, before the rewrite, so every scan is governed like any scan of t's files) |
| permissions.py::* | sqlite | Catalog ACL store (auth.db, SQLite); the SQL fence itself only parses text with sqlglot and executes nothing |
| app.py::search_principals_endpoint | sqlite | Looks up users in the SQLite account store for the share dialog |
| autoloader_s3.py::configure_duckdb | system | Only installs httpfs and an S3 secret on the ingestion's private in-memory connection; runs no data query |
| autoloader_azure.py::configure_duckdb | system | Only installs the azure extension and a connection-string secret on the ingestion's private in-memory connection; runs no data query |
| autoloader_gcs.py::configure_duckdb | system | Only installs httpfs and a bucket-scoped gcs secret on the ingestion's private in-memory connection; runs no data query |
| kernel_isolation.py::sync_duckdb_extensions | system | Only runs `INSTALL <extension>` on a private in-memory connection so isolated notebook kernels find the extensions; runs no data query |
| autoloader.py::_open_source_reader | system | Reads volume files it was told to ingest; writes tables, never reads tagged tables |
| experiments.py::* | sqlite | MLflow tracking store |
| lineage.py::* | sqlite | Lineage graph store (`parse_sql_lineage` only renders SQL text with sqlglot) |
| playground.py::* | sqlite | Prompt-playground store (SQLite); Delta metadata checks only |
| search.py::* | sqlite | Searches SQLite metadata stores |
| app.py::_execute_sync | governed | Runs the SQL rewritten by the gateway in `execute_sql` (also dispatched to workers / Ray) |
| app.py::analyze_partition_suitability | uploaded-file | Analyses a file the user just uploaded |
| app.py::drop_table_api | ddl | `DROP TABLE`, no data returned |
| app.py::get_column_query_frequency | sqlite | Query-history statistics (SQLite) |
| app.py::get_delta_compatible_source_sql | uploaded-file | Inspects the uploaded file's schema |
| app.py::_new_shared_conn | setup | Connection setup (`SET`, catalog sync, mask installation), made once by `get_duckrun_conn` |
| stale_views.py::prune | setup | Reads `duckdb_views()` / `duckdb_schemas()` and drops duckrun's own view of a table, or an empty schema, whose folder is gone (no user data, no user SQL) |
| app.py::get_settings_endpoint | sqlite | Application settings (SQLite) |
| app.py::update_settings_endpoint | sqlite | Application settings (SQLite) |
| app.py::get_table_details | metadata | Returns schema, counts, partitions and Delta history only, never row values |
| app.py::ingest_create | uploaded-file | Reads only `upload_<id>.<ext>` files (id validated); writes the target table |
| app.py::ingest_preview | uploaded-file | Previews the file being uploaded |
| app.py::normalize_uploaded_file | uploaded-file | Repairs an uploaded parquet file |
| compute_worker.py::execute_query | executor | Executes SQL the studio already rewrote (worker requires the compute token) |
| compute_worker.py::get_worker_conn | setup | Worker connection setup |
| compute_worker.py::warmup | executor | Reads operator-listed tables once after a cold start (count(*), result discarded, never returned); no user data leaves the worker |
| copilot.py::get_autocomplete_metadata | metadata | `SHOW ALL TABLES`: names and types only |
| dbt_preview.py::main | guarded-at-endpoint | Evaluates a dbt preview as the dbt account (web/dbt_launch.py: no keys, no studio environment) on dbt's own DuckDB file, read-only; the preview endpoints are admin / power user only and refuse principals subject to masking |
| dbt_service.py::preview_dbt_source | guarded-at-endpoint | The endpoint refuses principals subject to masking |
| mounts.py::attach_mount_to_duckdb | admin-operation | ATTACH / secrets for storage mounts (admin only) |
| mounts.py::execute_postgres_ddl | admin-operation | Admin DDL on a mounted Postgres |
| mounts.py::get_mount_catalogs_metadata | metadata | Lists remote catalogs/tables |
| mounts.py::ingest_into_postgres_mount | admin-operation | Writes uploaded data into a mount (admin only) |
| mounts.py::sync_all_mounts | setup | Attaches mounts at startup |
| mounts.py::test_mount_connection | admin-operation | Connection test (admin only) |
| onelake.py::query_with_duckdb | guarded-at-endpoint | The endpoint authenticates and refuses principals subject to masking |
| profiler.py::execute_profiled_query | executor | Callers pass SQL already rewritten by the gateway (`profile_sql`, history profile) |
| ray_engine.py::__init__ | setup | Actor setup (`SET threads/memory`, mask installation) |
| ray_engine.py::execute_query | executor | Executes SQL the studio already rewrote |
| volumes.py::preview_volume_file | volume-files | Volume files are not tagged data |
| warehouses.py::apply_warehouse_compute | setup | `SET threads` / `SET max_memory` |
| warehouses.py::apply_warehouse_limits | setup | `SET threads` / `SET max_memory` from the stored warehouse (alert checks) |
| warehouses.py::sync_catalogs_with_duckrun | setup | ATTACH / DETACH of catalogs |
| workflow.py::init_runs_db | sqlite | Job-run store (SQLite) |
| workflow.py::_state_get | sqlite | Scheduler bookkeeping (last cron look, table versions) in the run store |
| app.py::readyz | sqlite | Readiness probe: `SELECT 1 FROM users LIMIT 1` on the accounts database, no user data returned |
| app.py::answer | sqlite | Column lineage route: one lookup in lineage.db that the table is known (`get_column_lineage_endpoint`) |
| remote_logs.py::_list_log | metadata | Lists the Delta log files of a table in a bucket (names, sizes, times) |
| remote_logs.py::_fetch | metadata | Fetches a bucket table's Delta log to check and rewrite it; the content is stored root-only, never returned |
| remote_logs.py::_register_view | ddl | duckrun's view registration for a bucket's table, over its checked log; no data returned |
| init.py::step_bootstrap_and_databases | sqlite | Initialisation step: counts accounts (`SELECT COUNT(*) FROM users`) to report the state; no user data |
| workflow.py::_state_set | sqlite | Scheduler bookkeeping (last cron look, table versions) in the run store |
| workflow.py::mark_orphaned_runs | sqlite | Marks runs left RUNNING by a dead process as FAILED (metadata only, no user data) |
