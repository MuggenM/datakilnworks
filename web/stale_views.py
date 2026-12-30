"""Removes what duckrun's refresh() leaves behind: it registers the tables it finds and never drops the view of a table whose folder
is gone, nor a schema whose folder is gone. Without this, a dropped table, a deleted self-refreshing view and a dropped schema stayed
listed in information_schema (which the SQL copilot and Ask Data read) until a restart, and a query on such a view failed with a Delta
"path does not exist" error (regression run on the VPS, 2026-12-30).

Imports nothing of `web`: the studio, Ray actors and compute nodes call it after each refresh. Only LOCAL catalogs are looked at (a
bucket is never probed), and only views duckrun itself registered: exactly `SELECT * FROM delta_scan('<catalog root>/<schema>/<table>')`
with that table's own folder. Views a user made are never touched."""
import os
import re

_DELTA = re.compile(r"delta_scan\(\s*'((?:[^']|'')*)'\s*\)", re.IGNORECASE)
_KEEP_SCHEMAS = {"main", "dbo", "information_schema", "pg_catalog"}


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def prune(conn) -> int:
    """Drops stale duckrun views and empty folder-less schemas on a duckrun connection (or its raw DuckDB connection with the
    catalogs given by `conn._catalogs`). Returns how many objects it dropped. Never raises."""
    con = getattr(conn, "con", conn)
    catalogs = getattr(conn, "_catalogs", None) or {}
    dropped = 0
    for name, entry in list(catalogs.items()):
        try:
            root = getattr(entry, "root_path", None)
            if not isinstance(root, str) or not root.startswith("/"):
                continue
            root = os.path.normpath(root)
            for schema, view, text in con.execute(
                    "SELECT schema_name, view_name, sql FROM duckdb_views() WHERE database_name = ? AND NOT internal", [name]).fetchall():
                m = _DELTA.search(text or "")
                if not m:
                    continue
                path = os.path.normpath(m.group(1).replace("''", "'"))
                if path != os.path.join(root, schema, view) and not (schema == "dbo" and path == os.path.join(root, view)):
                    continue                                # not duckrun's own view of that table: leave it
                if os.path.isdir(path):
                    continue
                con.execute(f"DROP VIEW IF EXISTS {_q(name)}.{_q(schema)}.{_q(view)}")
                dropped += 1
            for (schema,) in con.execute(
                    "SELECT schema_name FROM duckdb_schemas() WHERE database_name = ? AND NOT internal", [name]).fetchall():
                if schema in _KEEP_SCHEMAS or os.path.isdir(os.path.join(root, schema)):
                    continue
                left = con.execute("SELECT (SELECT count(*) FROM duckdb_views() WHERE database_name = ? AND schema_name = ? AND NOT internal)"
                                   " + (SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND schema_name = ?)",
                                   [name, schema, name, schema]).fetchone()[0]
                if not left:
                    con.execute(f"DROP SCHEMA IF EXISTS {_q(name)}.{_q(schema)}")
                    dropped += 1
        except Exception:
            continue
    return dropped
