"""
DataFrame writes from sandboxed notebook kernels (`df.write.saveAsTable(...)` in sandbox/shim.py), design
docs/superpowers/specs/2026-12-05-sandbox-for-non-admins-design.md section 3.

The kernel sends its rows as an Arrow stream to POST /api/sandbox/tables/write (web/sandbox_gateway.py); this module checks
and writes them as the kernel's user:

  * names: `[a-z0-9_]` only (volumes.clean_ident), a LOCAL catalog that is not read-only (an S3 mount is refused in this
    version), no link on the way to the table folder;
  * permission: exactly the SQL editor's rule, by checking the statement the write stands for (`CREATE TABLE ... AS` for a new or
    overwritten table, `INSERT INTO` for an append) with permissions.enforce_sql_permissions;
  * tags: every column tag of a same-named column, and every table-level tag, of the tables this user's sandboxed notebooks have
    read (web/sandbox_reads.py) is set on the written table where missing (source `sandbox`). The rows arrived masked and
    filtered for this user, but an exempt user could otherwise copy a tagged column into an untagged table;
  * a history row (client NOTEBOOK_SANDBOX). No lineage edge: the studio cannot tell which of the tables read fed the DataFrame.
"""

import logging
import os
import time
from typing import Any, Dict, List, Optional

import pyarrow as pa
from fastapi import HTTPException

logger = logging.getLogger("localspark.sandbox_writes")

MODES = ("append", "overwrite", "error_if_exists")


def max_bytes() -> int:
    try:
        return max(1, int(os.getenv("SANDBOX_WRITE_MAX_MB", "512"))) * 1024 * 1024
    except ValueError:
        return 512 * 1024 * 1024


def _clean(value: str, what: str) -> str:
    from web import volumes
    try:
        return volumes.clean_ident(value, what)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid {what} name {value!r}: use lower-case letters, digits and _.")


def _local_catalog(catalog: str) -> Dict[str, Any]:
    from web.warehouses import load_catalogs
    if catalog == "warehouse":
        return {"id": "warehouse", "path": os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), "read_only": False}
    cat = next((c for c in load_catalogs() if c.get("id") == catalog), None)
    if cat is None:
        from web.warehouses import get_catalog
        if get_catalog(catalog):
            raise HTTPException(status_code=400, detail=f"Catalog '{catalog}' is an external storage mount: DataFrame writes go to "
                                                        "local catalogs only. Use SQL (INSERT / CREATE TABLE AS) instead.")
        raise HTTPException(status_code=404, detail=f"Catalog '{catalog}' not found.")
    if not cat.get("path"):
        raise HTTPException(status_code=400, detail=f"Catalog '{catalog}' has no local folder.")
    return cat


def _target_path(cat: Dict[str, Any], schema: str, table: str) -> str:
    root = os.path.realpath(cat["path"])
    path = os.path.join(root, schema, table)
    for part in (os.path.join(root, schema), path):
        if os.path.islink(part):
            raise HTTPException(status_code=400, detail="The table folder is a link: refused.")
    if os.path.commonpath([root, os.path.realpath(path)]) != root:
        raise HTTPException(status_code=400, detail="Invalid table location.")
    return path


def _copy_tags(owner: str, catalog: str, schema: str, table: str, columns: List[str]) -> List[Dict[str, Optional[str]]]:
    from web import sandbox_reads
    from web.governance import tags
    have = tags.effective_tags(catalog, schema, table, columns) if columns else {}
    have_table = tags.effective_table_tags(catalog, schema, table)
    wanted_cols: Dict[str, Dict[str, str]] = {}
    wanted_table: Dict[str, str] = {}
    lower = {c.lower(): c for c in columns}
    for name in sandbox_reads.tables_for(owner):
        parts = name.split(".")
        if len(parts) != 3 or tuple(parts) == (catalog, schema, table):
            continue
        for key, info in tags.effective_table_tags(*parts).items():
            wanted_table.setdefault(key, info["value"])
        src = tags.effective_tags(parts[0], parts[1], parts[2], list(lower))
        for col, ctags in src.items():
            for key, info in ctags.items():
                if info.get("level") == "column":
                    wanted_cols.setdefault(lower[col], {}).setdefault(key, info["value"])
    copied = []
    for key, value in sorted(wanted_table.items()):
        if key not in have_table:
            tags.set_tag(catalog=catalog, schema_name=schema, table_name=table, tag_key=key, tag_value=value,
                         actor=owner, source="sandbox")
            copied.append({"column": None, "tag": key, "value": value})
    for col, ctags in sorted(wanted_cols.items()):
        for key, value in sorted(ctags.items()):
            if key not in have.get(col, {}) or have[col][key].get("level") != "column":
                tags.set_tag(catalog=catalog, schema_name=schema, table_name=table, column_name=col, tag_key=key,
                             tag_value=value, actor=owner, source="sandbox")
                copied.append({"column": col, "tag": key, "value": value})
    return copied


def write_dataframe(user: Dict[str, Any], catalog: str, schema: str, table: str, mode: str, data: pa.Table) -> Dict[str, Any]:
    from deltalake import DeltaTable, write_deltalake
    from web import permissions
    from web.audit import log_query
    owner = user.get("username") or ""
    catalog, schema, table = _clean(catalog or "warehouse", "catalog"), _clean(schema, "schema"), _clean(table, "table")
    if mode not in MODES:
        raise HTTPException(status_code=400, detail=f"Unknown mode {mode!r}: use append, overwrite or error_if_exists.")
    if data.num_columns == 0:
        raise HTTPException(status_code=400, detail="The DataFrame has no columns.")
    cat = _local_catalog(catalog)
    if cat.get("read_only"):
        raise HTTPException(status_code=403, detail=f"Catalog '{catalog}' is read-only.")
    path = _target_path(cat, schema, table)
    exists = os.path.isdir(os.path.join(path, "_delta_log"))
    if exists and mode == "error_if_exists":
        raise HTTPException(status_code=409, detail=f"Table {catalog}.{schema}.{table} already exists: use mode('append') or mode('overwrite').")
    q = f'"{catalog}"."{schema}"."{table}"'
    stands_for = f"INSERT INTO {q} SELECT 1" if exists and mode == "append" else f"CREATE TABLE {q} AS SELECT 1"
    permissions.enforce_sql_permissions(stands_for, user, default_catalog=catalog)   # the editor's rule: 403 with its text

    started = time.perf_counter()
    text = f"-- DataFrame write {mode} {catalog}.{schema}.{table} ({data.num_rows} rows)"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_deltalake(path, data, mode="append" if mode == "append" else "overwrite",
                        schema_mode="overwrite" if mode == "overwrite" and exists else None)
        DeltaTable(path)                                   # it reads back
    except HTTPException:
        raise
    except Exception as exc:
        log_query(query_text=text, duration_ms=(time.perf_counter() - started) * 1000, status="FAILED", error_message=str(exc),
                  client="NOTEBOOK_SANDBOX", user=owner, catalog=catalog)
        raise HTTPException(status_code=400, detail=f"The write failed: {exc}")
    copied = []
    try:
        copied = _copy_tags(owner, catalog, schema, table, list(data.column_names))
    except Exception as exc:                 # logged loudly; the table exists, its tags are what an admin must look at
        logger.error(f"could not copy tags onto {catalog}.{schema}.{table} after a notebook write by {owner}: {exc}", exc_info=True)
    log_query(query_text=text, duration_ms=(time.perf_counter() - started) * 1000, rows_produced=data.num_rows, status="SUCCESS",
              client="NOTEBOOK_SANDBOX", user=owner, catalog=catalog)
    return {"rows": data.num_rows, "table": f"{catalog}.{schema}.{table}", "tags_copied": copied}
