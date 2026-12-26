"""
Automated Data Lineage Engine for Localspark Unity Catalog.
Extracts end-to-end data pipelines and table dependencies using sqlglot AST parsing across
Query History, Workflow DAGs, Lakeview Dashboards, and Data Ingestion events.
Stores the lineage graph in an embedded SQLite repository (/workspace/warehouse/.metadata/lineage.db).
"""

import os
import re
import time
import json
import sqlite3
import threading
import logging
import datetime
from typing import Dict, Any, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp

logger = logging.getLogger("localspark.lineage")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
if not os.path.exists(WAREHOUSE_DIR):
    local_alt = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "warehouse"))
    if os.path.exists(local_alt):
        WAREHOUSE_DIR = local_alt

METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
DB_PATH = os.path.join(METADATA_DIR, "lineage.db")


def get_db_connection() -> sqlite3.Connection:
    """Returns a SQLite connection for lineage storage."""
    os.makedirs(METADATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_lineage_db():
    """Initializes the lineage graph tables if they do not exist."""
    try:
        with get_db_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS lineage_nodes (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    layer TEXT NOT NULL,
                    catalog TEXT DEFAULT 'warehouse',
                    schema_name TEXT DEFAULT 'dbo',
                    metadata TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS lineage_edges (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    edge_type TEXT NOT NULL,
                    query_text TEXT,
                    job_id TEXT,
                    last_executed_at TEXT NOT NULL,
                    recorded_by TEXT,
                    UNIQUE(source_id, target_id, edge_type)
                );
            """)
            edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(lineage_edges)")}
            if "recorded_by" not in edge_cols:
                conn.execute("ALTER TABLE lineage_edges ADD COLUMN recorded_by TEXT")      # older texts: author unknown
            if "columns_traced" not in edge_cols:     # NULL = not attempted, 0 = the statement could not be traced, 1 = traced
                conn.execute("ALTER TABLE lineage_edges ADD COLUMN columns_traced INTEGER")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS lineage_column_edges (
                    edge_id TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    source_column TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_column TEXT NOT NULL,
                    PRIMARY KEY (edge_id, source_column, target_column)
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_colline_target ON lineage_column_edges(target_id, target_column);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_colline_source ON lineage_column_edges(source_id, source_column);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lineage_source ON lineage_edges(source_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lineage_target ON lineage_edges(target_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lineage_layer ON lineage_nodes(layer);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lineage_type ON lineage_nodes(node_type);")
    except Exception as e:
        logger.error(f"Failed to initialize lineage database: {e}")


# Initialize on module load
init_lineage_db()


def infer_medallion_layer(name: str, node_type: str = "TABLE") -> str:
    """Infers the Medallion architectural layer from entity naming conventions."""
    name_lower = name.lower()
    if node_type == "FILE":
        return "RAW_FILE"
    elif node_type == "DASHBOARD":
        return "PRESENTATION"
    elif node_type == "QUERY":
        return "ANALYTICS"
    elif node_type == "JOB":
        return "ORCHESTRATION"
    elif node_type == "MODEL":
        return "MODEL"

    if "gold" in name_lower:
        return "GOLD"
    elif "silver" in name_lower:
        return "SILVER"
    elif "bronze" in name_lower:
        return "BRONZE"
    elif any(k in name_lower for k in ["kpi", "metric", "summary", "agg", "report", "fact", "dim"]):
        return "GOLD"
    elif any(k in name_lower for k in ["clean", "enrich", "stg", "staging", "employee", "ticker"]):
        return "SILVER"
    elif any(k in name_lower for k in ["raw", "landing", "telemetry", "ingest"]):
        return "BRONZE"
    return "SILVER"


def make_table_id(catalog: str, schema_name: str, table_name: str) -> str:
    """Generates standard unique node ID for a table."""
    c = catalog or "warehouse"
    s = schema_name or "dbo"
    t = table_name.strip()
    return f"table:{c}.{s}.{t}"


def table_ref(name: str, default_catalog: str = "warehouse", default_schema: str = "dbo") -> Tuple[str, str, str, str]:
    """(node id, catalog, schema, table) of a name in SQL. A catalog that is written out is kept: the node's catalog decides who sees it."""
    parts = name.split(".")
    table, schema = parts[-1], parts[-2] if len(parts) > 1 else default_schema
    catalog = parts[-3].lower() if len(parts) > 2 else default_catalog
    return make_table_id(catalog, schema, table), catalog, schema, table


def _upsert_table(name: str, default_catalog: str = "warehouse", default_schema: str = "dbo") -> str:
    node_id, catalog, schema, table = table_ref(name, default_catalog, default_schema)
    upsert_node(node_id, table, "TABLE", catalog=catalog, schema_name=schema)
    return node_id


_FILE_NAME = re.compile(r"/|\.(parquet|csv|tsv|json|jsonl|ndjson|xlsx?)(\.(gz|zst))?$", re.IGNORECASE)


def _file_label(path: str) -> str:
    """The file's name only; an address may carry a signature after the ?, which never goes into the graph."""
    return os.path.basename(path.split("?")[0] if "://" in path else path)


def parse_sql_lineage(sql_text: str) -> Tuple[Optional[str], Set[str], Set[str]]:
    """
    Parses a SQL query using sqlglot to extract target table, source tables, and source files.
    Returns (target_table, source_tables, source_files).
    """
    if not sql_text or not sql_text.strip():
        return None, set(), set()

    clean_sql = sql_text.strip()
    target_table: Optional[str] = None
    source_tables: Set[str] = set()
    source_files: Set[str] = set()

    try:
        parsed = sqlglot.parse_one(clean_sql, read="duckdb")
    except Exception:
        try:
            parsed = sqlglot.parse_one(clean_sql)
        except Exception:
            # Fallback regex parsing if syntax is unconventional
            return fallback_regex_parse(clean_sql)

    # 1. Determine Target Table
    if isinstance(parsed, (exp.Create, exp.Insert, exp.Update)):
        if parsed.this:
            if isinstance(parsed.this, exp.Schema):
                target_table = parsed.this.this.sql()
            else:
                target_table = parsed.this.sql()
    elif isinstance(parsed, exp.Merge):
        if parsed.this:
            target_table = parsed.this.sql()

    # Clean target name
    if target_table:
        target_table = target_table.replace('"', '').replace("'", "").strip()

    # 2. Extract CTE names to exclude them from external source tables
    cte_names = set()
    for cte in parsed.find_all(exp.CTE):
        if cte.alias:
            cte_names.add(cte.alias.replace('"', '').strip().lower())

    # 3. Extract Source Tables
    for table_expr in parsed.find_all(exp.Table):
        name = table_expr.name
        db = table_expr.db
        if not name:
            continue
        clean_name = name.replace('"', '').replace("'", "").strip()
        if not db and _FILE_NAME.search(clean_name):          # FROM 'folder/file.parquet'
            source_files.add(_file_label(clean_name))
            continue
        if not db and clean_name.lower() in cte_names:
            continue

        full_name = ".".join(x for x in (table_expr.catalog, db, clean_name) if x)
        if target_table and (full_name == target_table or clean_name == target_table):
            continue
        source_tables.add(full_name)

    # 4. Extract Source Files (read_csv, read_parquet, ...: the first argument, the rest are options) and generators
    from web.governance.enforce import FILE_SCAN_FUNCS, _first_arg, _func_name, _literal_paths
    for func in parsed.find_all(exp.Func):
        fname = _func_name(func)
        if fname in FILE_SCAN_FUNCS or fname == "sniff_csv":
            arg = _first_arg(func)
            for path in (_literal_paths(arg) if arg is not None else None) or []:
                source_files.add(_file_label(path))
        elif fname == "range":
            source_files.add("generator:synthetic_range")

    return target_table, source_tables, source_files


def fallback_regex_parse(sql_text: str) -> Tuple[Optional[str], Set[str], Set[str]]:
    """Simple regex fallback when sqlglot encounters unknown dialect extensions."""
    target = None
    sources = set()
    files = set()

    create_match = re.search(r'CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+([a-zA-Z0-9_\.]+)', sql_text, re.IGNORECASE)
    if create_match:
        target = create_match.group(1)

    insert_match = re.search(r'INSERT\s+INTO\s+([a-zA-Z0-9_\.]+)', sql_text, re.IGNORECASE)
    if insert_match and not target:
        target = insert_match.group(1)

    from_matches = re.findall(r'(?:FROM|JOIN)\s+([a-zA-Z0-9_\.]+)', sql_text, re.IGNORECASE)
    for m in from_matches:
        if m.upper() not in ["SELECT", "WHERE", "GROUP", "ORDER", "RANGE"]:
            if m != target:
                sources.add(m)

    file_matches = re.findall(r'(?:read_\w+|\w+_scan)\s*\(\s*\[?\s*[\'"]([^\'"]+)[\'"]', sql_text, re.IGNORECASE)
    for f in file_matches:
        files.add(_file_label(f))

    if "range(" in sql_text.lower():
        files.add("generator:synthetic_range")

    return target, sources, files


def upsert_node(
    node_id: str,
    name: str,
    node_type: str,
    layer: Optional[str] = None,
    catalog: str = "warehouse",
    schema_name: str = "dbo",
    metadata: Optional[Dict[str, Any]] = None
):
    """Inserts or updates a node in the lineage repository."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    inferred_layer = layer or infer_medallion_layer(name, node_type)
    meta_json = json.dumps(metadata or {})

    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO lineage_nodes (id, name, node_type, layer, catalog, schema_name, metadata, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                node_type=excluded.node_type,
                layer=excluded.layer,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
        """, (node_id, name, node_type, inferred_layer, catalog, schema_name, meta_json, now_iso, now_iso))


def delete_node(node_id: str):
    """Removes a node and every edge touching it."""
    with get_db_connection() as conn:
        conn.execute("DELETE FROM lineage_edges WHERE source_id = ? OR target_id = ?", (node_id, node_id))
        conn.execute("DELETE FROM lineage_nodes WHERE id = ?", (node_id,))


def delete_nodes_by_type(node_type: str) -> int:
    """Removes all nodes of a type (and their edges); returns how many nodes were deleted."""
    with get_db_connection() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM lineage_nodes WHERE node_type = ?", (node_type,)).fetchall()]
        for node_id in ids:
            conn.execute("DELETE FROM lineage_edges WHERE source_id = ? OR target_id = ?", (node_id, node_id))
        conn.execute("DELETE FROM lineage_nodes WHERE node_type = ?", (node_type,))
    return len(ids)


def upsert_edge(
    source_id: str,
    target_id: str,
    edge_type: str = "TRANSFORMS_TO",
    query_text: Optional[str] = None,
    job_id: Optional[str] = None,
    recorded_by: Optional[str] = None
):
    """Inserts or updates a directed edge. `recorded_by` = the user whose query text it is. A new text replaces the old one's author and
    job with it: `visible_graph` decides by them who sees the text."""
    if source_id == target_id:
        return

    edge_id = f"{source_id}->{target_id}:{edge_type}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO lineage_edges (id, source_id, target_id, edge_type, query_text, job_id, last_executed_at, recorded_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, target_id, edge_type) DO UPDATE SET
                query_text=COALESCE(excluded.query_text, lineage_edges.query_text),
                job_id=CASE WHEN excluded.query_text IS NULL THEN COALESCE(excluded.job_id, lineage_edges.job_id) ELSE excluded.job_id END,
                recorded_by=CASE WHEN excluded.query_text IS NULL THEN lineage_edges.recorded_by ELSE excluded.recorded_by END,
                last_executed_at=excluded.last_executed_at
        """, (edge_id, source_id, target_id, edge_type, query_text, job_id, now_iso, recorded_by))


def record_query_lineage(sql_text: str, client: str = "SQL_EDITOR", job_id: Optional[str] = None, user: Optional[str] = None,
                         catalog: Optional[str] = None):
    """Parses a query dynamically executed in the studio and updates the lineage graph. `catalog` = the one chosen for names without one."""
    if not sql_text or not sql_text.strip():
        return

    for stmt_sql, cat, schema in _statements_in_scope(sql_text, catalog or "warehouse"):
        _record_statement(stmt_sql, sql_text, cat, schema, job_id, user)


def _statements_in_scope(sql_text: str, catalog: str) -> List[Tuple[str, str, str]]:
    """[(statement, catalog, schema)]: each statement of the text with the catalog and schema the USE before it chose (names without
    them resolve there). One statement without USE, or text that does not parse, is returned whole with the chosen catalog."""
    try:
        stmts = [s for s in sqlglot.parse(sql_text, read="duckdb") if s is not None]
    except Exception:
        return [(sql_text, catalog, "dbo")]
    if len(stmts) <= 1 and not any(isinstance(s, exp.Use) for s in stmts):
        return [(sql_text, catalog, "dbo")]
    try:
        from web.permissions import get_all_catalog_ids
        known = {c.lower() for c in get_all_catalog_ids()} | {"warehouse"}
    except Exception:
        known = {"warehouse"}
    out, schema = [], "dbo"
    for stmt in stmts:
        if not isinstance(stmt, exp.Use):
            out.append((stmt.sql(dialect="duckdb"), catalog, schema))
            continue
        target = stmt.this
        if not isinstance(target, exp.Table):
            continue
        parts = [p.name.lower() for p in (target.args.get("catalog"), target.args.get("db"), target.this) if p is not None and p.name]
        kind = (getattr(stmt.args.get("kind"), "name", "") or "").lower()
        if len(parts) >= 2:                                         # USE catalog.schema
            catalog, schema = parts[-2], parts[-1]
        elif len(parts) == 1 and kind != "schema" and (kind in ("database", "catalog") or parts[0] in known):
            catalog, schema = parts[0], "dbo"                       # USE catalog: the studio keeps its tables in dbo
        elif len(parts) == 1:
            schema = parts[0]                                       # USE schema: in the current catalog
    return out


def _record_statement(stmt_sql: str, sql_text: str, catalog: str, schema: str, job_id: Optional[str], user: Optional[str]) -> None:
    target, sources, files = parse_sql_lineage(stmt_sql)

    # If this query creates/modifies a table
    if target:
        target_id = _upsert_table(target, catalog, schema)

        # Connect source files -> target
        for f in files:
            file_id = f"file:{f}"
            upsert_node(file_id, f, "FILE", layer="RAW_FILE")
            upsert_edge(file_id, target_id, edge_type="INGESTS_TO", query_text=sql_text, job_id=job_id, recorded_by=user)

        # Connect source tables -> target
        source_ids = []
        for s in sources:
            src_id = _upsert_table(s, catalog, schema)
            upsert_edge(src_id, target_id, edge_type="TRANSFORMS_TO", query_text=sql_text, job_id=job_id, recorded_by=user)
            source_ids.append(src_id)
        record_column_links(stmt_sql, catalog, schema, target_id, source_ids)


# ---------------------------------------------------------------------------------------------------------------------------------
# Column lineage (design docs/superpowers/specs/2026-12-26-column-lineage-design.md): which source columns each output column of a
# statement derives from, stored per table link (lineage_column_edges.edge_id = lineage_edges.id). A statement that cannot be traced
# stores nothing and marks its links columns_traced = 0: never "every column from every source column".

_IDENT = re.compile(r"^[A-Za-z0-9_]+$")


def local_columns(cat: str, sch: str, tbl: str) -> Optional[List[str]]:
    """The column names of a local catalog's Delta table, in order; None for a mount, a missing table or an odd name."""
    if not all(_IDENT.match(x or "") for x in (cat, sch, tbl)):
        return None
    root = WAREHOUSE_DIR if cat.lower() == "warehouse" else os.path.join(WAREHOUSE_DIR, "catalogs", cat)
    path = os.path.join(root, sch, tbl)
    if not os.path.isdir(os.path.join(path, "_delta_log")):
        return None
    try:
        from deltalake import DeltaTable
        return [f.name for f in DeltaTable(path).schema().fields]
    except Exception:
        return None


def column_links(stmt_sql: str, catalog: str, schema: str, columns_of) -> Optional[List[Tuple[str, str, str, str]]]:
    """[(source table id, source column, target table id, target column)] of a statement that writes a table (CREATE ... AS, INSERT ...
    SELECT), or None when it cannot be traced (unparsable, a star over a table whose columns are unknown, a column count that does not
    match). A literal or count(*) is traced but derives from no column. `columns_of(cat, sch, tbl)` = a table's column names or None."""
    from sqlglot.lineage import lineage as _lineage
    from sqlglot.optimizer.qualify import qualify
    try:
        tree = sqlglot.parse_one(stmt_sql, read="duckdb")
        if not isinstance(tree, (exp.Create, exp.Insert)):
            return None
        query = tree.expression
        if not isinstance(query, exp.Query):
            return None
        target = tree.this
        listed = None
        if isinstance(target, exp.Schema):
            listed = [c.name for c in target.expressions]
            target = target.this
        if not isinstance(target, exp.Table) or not target.name:
            return None
        target_id, tcat, tsch, ttbl = table_ref(".".join(x for x in (target.catalog, target.db, target.name) if x), catalog, schema)

        query = query.copy()
        ctes = {c.alias.lower() for c in query.find_all(exp.CTE) if c.alias}
        mapping: Dict[str, Dict[str, Dict[str, str]]] = {}
        # sqlglot's qualify lower-cases unquoted names; the links keep the names as the tables have them (CSV headers like CustomerID)
        real_tables: Dict[str, Tuple[str, Dict[str, str]]] = {}   # "cat.db.name" lower -> (table id as written, column lower -> real)
        unknown = False
        for t in query.find_all(exp.Table):
            if not t.name or (not t.db and t.name.lower() in ctes):
                continue
            if not t.db:
                t.set("db", exp.to_identifier(schema))
            if not t.catalog:
                t.set("catalog", exp.to_identifier(catalog))
            cols = columns_of(t.catalog.lower(), t.db, t.name)
            key = f"{t.catalog}.{t.db}.{t.name}".lower()
            real_tables.setdefault(key, (table_ref(f"{t.catalog}.{t.db}.{t.name}", catalog, schema)[0],
                                         {c.lower(): c for c in cols or []}))
            if cols is None:
                unknown = True
                continue
            mapping.setdefault(t.catalog.lower(), {}).setdefault(t.db.lower(), {})[t.name.lower()] = {c.lower(): "VARCHAR" for c in cols}
        if unknown and any(isinstance(s, exp.Star) or (isinstance(s, exp.Column) and isinstance(s.this, exp.Star))
                           for s in query.find_all(exp.Star, exp.Column)):
            return None                                     # a star over a table whose columns are unknown
        # the catalog names in the SQL are lower-cased like the mapping's keys
        for t in query.find_all(exp.Table):
            if t.catalog:
                t.set("catalog", exp.to_identifier(t.catalog.lower()))
        written = [p.alias_or_name for p in query.selects]        # before qualify: the case as written
        qualified = qualify(query, schema=mapping, dialect="duckdb", validate_qualify_columns=False, quote_identifiers=False)
        outputs = [p.alias_or_name for p in qualified.selects]
        if any(not o or o == "*" for o in outputs):
            return None
        target_cols = columns_of(tcat, tsch, ttbl)
        target_real = {c.lower(): c for c in target_cols or []}
        if isinstance(tree, exp.Insert) and tree.args.get("by_name"):
            if not target_cols or any(o.lower() not in target_real for o in outputs):
                return None                                 # BY NAME: each output goes to the target column of that name
            targets = [target_real[o.lower()] for o in outputs]
        elif isinstance(tree, exp.Insert):
            targets = listed or target_cols
            if not targets or len(targets) != len(outputs):
                return None
        elif listed and len(listed) == len(outputs):
            targets = listed
        else:
            star_free = len(written) == len(outputs) and not any(w == "*" for w in written)
            targets = [target_real.get(o.lower()) or (written[i] if star_free else None) or o for i, o in enumerate(outputs)]
        sql = qualified.sql(dialect="duckdb")
        out: List[Tuple[str, str, str, str]] = []
        for out_col, tgt_col in zip(outputs, targets):
            node = _lineage(out_col, sql, schema=mapping, dialect="duckdb")
            for n in node.walk():
                if n.downstream:
                    continue
                src = n.source
                if not (isinstance(src, exp.Table) and src.db and src.name):
                    continue                                # a literal, count(*), a star: no source column
                if isinstance(n.expression, exp.Star):
                    continue
                src_col = n.name.split(".")[-1]
                if not src_col or src_col == "*":
                    continue
                src_id, real_cols = real_tables.get(f"{src.catalog}.{src.db}.{src.name}".lower(),
                                                    (table_ref(".".join(x for x in (src.catalog, src.db, src.name) if x), catalog, schema)[0], {}))
                src_col = real_cols.get(src_col.lower(), src_col)
                if tgt_col == out_col and src_col.lower() == tgt_col.lower():
                    tgt_col = src_col                       # only the lower-cased name was known: a star takes the source's own name
                link = (src_id, src_col, target_id, tgt_col)
                if link not in out:
                    out.append(link)
        return out
    except Exception as exc:
        logger.debug(f"column lineage of a statement could not be traced: {exc}")
        return None


def record_column_links(stmt_sql: str, catalog: str, schema: str, target_id: str, source_ids: List[str]) -> None:
    """Replaces the column links of each table link source -> target this statement recorded, and marks whether it was traced."""
    if not source_ids:
        return
    found = column_links(stmt_sql, catalog, schema, local_columns)
    with get_db_connection() as conn:
        for src_id in dict.fromkeys(source_ids):
            if src_id == target_id:
                continue                                    # no table link for a table read from itself
            edge_id = f"{src_id}->{target_id}:TRANSFORMS_TO"
            conn.execute("DELETE FROM lineage_column_edges WHERE edge_id = ?", (edge_id,))
            if found is not None:
                conn.executemany("INSERT OR IGNORE INTO lineage_column_edges (edge_id, source_id, source_column, target_id, target_column) "
                                 "VALUES (?, ?, ?, ?, ?)",
                                 [(edge_id, s, sc, t, tc) for s, sc, t, tc in found if s == src_id])
            conn.execute("UPDATE lineage_edges SET columns_traced = ? WHERE id = ?", (0 if found is None else 1, edge_id))


_SCAN_LOCK = threading.Lock()
# Recorded when it happened, so no scan finds it again: editor queries (no job, not a dbt model's), Auto Loader pipelines and streams.
_RECORDED = ("(edge_type IN ('AUTOLOADED_TO', 'STREAMED_TO') OR (edge_type IN ('TRANSFORMS_TO', 'INGESTS_TO') AND job_id IS NULL "
             "AND target_id NOT LIKE 'table:dbt_analytics.%'))")


def scan_and_sync_all_assets():
    """Comprehensive asset scanner to build full Lakehouse lineage from all system metadata. Recorded links stay (they are never
    deleted and written back), except those of a table that no longer exists."""
    with _SCAN_LOCK:
        _scan_and_sync()


def _scan_and_sync():
    logger.info("Starting comprehensive Lakehouse data lineage scan...")

    try:
        _backfill_column_links()
    except Exception as exc:
        logger.warning(f"Column lineage back-fill failed: {exc}")
    with get_db_connection() as conn:
        # links the scan writes again keep whether their columns were traced (dbt's are traced after each dbt run, not by the scan)
        traced_before = dict(conn.execute(f"SELECT id, columns_traced FROM lineage_edges WHERE NOT {_RECORDED} AND columns_traced IS NOT NULL").fetchall())
        conn.execute(f"DELETE FROM lineage_edges WHERE NOT {_RECORDED}")
        conn.execute("DELETE FROM lineage_nodes WHERE id NOT IN (SELECT source_id FROM lineage_edges UNION SELECT target_id FROM lineage_edges)")
        recorded = [(e["id"], e["source_id"], e["target_id"]) for e in conn.execute("SELECT id, source_id, target_id FROM lineage_edges").fetchall()]
    existing: Set[str] = set()
    scanned: Set[str] = set()

    # 1. Scan Unity Catalog tables
    try:
        from web.warehouses import scan_all_catalogs_and_tables
        catalog_data = scan_all_catalogs_and_tables()
        catalogs = catalog_data.get("catalogs", []) if isinstance(catalog_data, dict) else catalog_data
        for cat in catalogs:
            cat_id = cat.get("id", "warehouse")
            if not cat.get("is_mounted"):
                scanned.add(cat_id.lower())
            for schema in cat.get("schemas", []):
                schema_name = schema.get("name", "dbo")
                for tbl in schema.get("tables", []):
                    tbl_name = tbl.get("name") if isinstance(tbl, dict) else str(tbl)
                    if tbl_name:
                        t_id = make_table_id(cat_id, schema_name, tbl_name)
                        existing.add(t_id.lower())
                        upsert_node(
                            node_id=t_id,
                            name=tbl_name,
                            node_type="TABLE",
                            catalog=cat_id,
                            schema_name=schema_name,
                            metadata={"format": "delta"}
                        )
        def gone(node_id: str) -> bool:
            return node_id.startswith("table:") and node_id[6:].split(".")[0].lower() in scanned and node_id.lower() not in existing
        with get_db_connection() as conn:
            conn.executemany("DELETE FROM lineage_edges WHERE id = ?", [(i,) for i, src, dst in recorded if gone(src) or gone(dst)])
            conn.executemany("DELETE FROM lineage_nodes WHERE id = ? AND id NOT IN (SELECT source_id FROM lineage_edges UNION SELECT target_id FROM lineage_edges)",
                             [(n,) for _, *ends in recorded for n in ends if n.lower() not in existing])
    except Exception as e:
        logger.warning(f"Error scanning catalog tables for lineage: {e}")

    # 2. Scan Workflow DAGs (Jobs & Pipelines)
    try:
        from web.workflow import load_jobs
        jobs = load_jobs()
        for job in jobs:
            job_id = f"job:{job['id']}"
            upsert_node(job_id, job["name"], "JOB", layer="ORCHESTRATION", metadata={"description": job.get("description", "")})
            for task in job.get("tasks", []):
                params = task.get("parameters", {})
                query = params.get("query", "")
                if query:
                    target, sources, files = parse_sql_lineage(query)
                    if target:
                        t_id = _upsert_table(target)
                        upsert_edge(job_id, t_id, edge_type="ORCHESTRATES", job_id=job["id"])

                        for f in files:
                            f_id = f"file:{f}"
                            upsert_node(f_id, f, "FILE", layer="RAW_FILE")
                            upsert_edge(f_id, t_id, edge_type="INGESTS_TO", query_text=query, job_id=job["id"])

                        s_ids = []
                        for s in sources:
                            s_id = _upsert_table(s)
                            upsert_edge(s_id, t_id, edge_type="TRANSFORMS_TO", query_text=query, job_id=job["id"])
                            s_ids.append(s_id)
                        record_column_links(query, "warehouse", "dbo", t_id, s_ids)

                elif task.get("type") == "optimize":
                    target_tbl = params.get("target_table", "")
                    if target_tbl:
                        t_id = _upsert_table(target_tbl)
                        upsert_edge(job_id, t_id, edge_type="MAINTAINS", job_id=job["id"])
    except Exception as e:
        logger.warning(f"Error scanning jobs for lineage: {e}")

    # 3. Scan Lakeview Dashboards
    try:
        dashboards_file = os.path.join(METADATA_DIR, "dashboards.json")
        if os.path.exists(dashboards_file):
            with open(dashboards_file, "r") as f:
                dash_data = json.load(f)
            dashboards = dash_data.get("dashboards", []) if isinstance(dash_data, dict) else dash_data
            for d in dashboards:
                d_id = f"dashboard:{d['id']}"
                upsert_node(d_id, d["name"], "DASHBOARD", layer="PRESENTATION", metadata={"description": d.get("description", "")})
                for w in d.get("widgets", []):
                    query = w.get("query", "")
                    if query:
                        _, sources, _ = parse_sql_lineage(query)
                        for s in sources:
                            s_id = _upsert_table(s)
                            upsert_edge(s_id, d_id, edge_type="READ_BY", query_text=query)
    except Exception as e:
        logger.warning(f"Error scanning dashboards for lineage: {e}")

    # 4. Scan Saved Queries
    try:
        from web.saved_queries import get_saved_queries
        queries = get_saved_queries()
        for q in queries:
            q_id = f"query:{q['id']}"
            upsert_node(q_id, q["name"], "QUERY", layer="ANALYTICS", metadata={"tags": q.get("tags", [])})
            _, sources, _ = parse_sql_lineage(q.get("query_text", ""))
            for s in sources:
                s_id = _upsert_table(s)
                upsert_edge(s_id, q_id, edge_type="READ_BY", query_text=q.get("query_text", ""))
    except Exception as e:
        logger.warning(f"Error scanning saved queries for lineage: {e}")

    # 5. Scan dbt Project Models and Dependencies
    try:
        from web.dbt_service import list_dbt_models
        dbt_data = list_dbt_models()
        models = dbt_data.get("models", [])
        model_id_by_name = {m["name"]: make_table_id("dbt_analytics", m.get("schema", "main"), m["name"]) for m in models}

        for m in models:
            m_name = m["name"]
            m_schema = m.get("schema", "main")
            m_mat = m.get("materialization", "table")
            layer = "GOLD" if (m_mat == "table" or "fct_" in m_name) else "SILVER"
            m_id = model_id_by_name[m_name]
            upsert_node(
                node_id=m_id,
                name=m_name,
                node_type="VIEW" if m_mat == "view" else "TABLE",
                layer=layer,
                catalog="dbt_analytics",
                schema_name=m_schema,
                metadata={
                    "materialization": m_mat,
                    "description": m.get("description", ""),
                    "tags": m.get("tags", []),
                    "dbt": True
                }
            )

            # Parse dependencies from dbt manifest depends_on nodes
            for dep in m.get("depends_on", []):
                if dep.startswith("source."):
                    parts = dep.split(".")
                    src_tbl = parts[-1]
                    s_id = make_table_id("warehouse", "dbo", src_tbl)
                    upsert_node(s_id, src_tbl, "TABLE", catalog="warehouse", schema_name="dbo")
                    upsert_edge(s_id, m_id, edge_type="TRANSFORMS_TO", query_text=f"dbt source: {src_tbl}")
                elif dep.startswith("model."):
                    parts = dep.split(".")
                    ref_name = parts[-1]
                    ref_id = model_id_by_name.get(ref_name, make_table_id("dbt_analytics", "main", ref_name))
                    upsert_edge(ref_id, m_id, edge_type="TRANSFORMS_TO", query_text=f"dbt ref: {ref_name}")
    except Exception as e:
        logger.warning(f"Error scanning dbt models for lineage: {e}")

    # 6. Scan MLflow Experiments & Models for Delta Lineage
    try:
        from web.delta_lineage import sync_ml_models_to_lineage_graph
        sync_ml_models_to_lineage_graph()
    except Exception as e:
        logger.warning(f"Error scanning ML models for lineage: {e}")

    with get_db_connection() as conn:
        for edge_id, value in traced_before.items():
            conn.execute("UPDATE lineage_edges SET columns_traced = ? WHERE id = ? AND columns_traced IS NULL", (value, edge_id))
        conn.execute("DELETE FROM lineage_column_edges WHERE edge_id NOT IN (SELECT id FROM lineage_edges) "
                     "AND NOT (edge_id LIKE 'dbt:%' AND target_id IN (SELECT id FROM lineage_nodes))")
    logger.info("Lakehouse data lineage scan completed successfully.")


def get_global_lineage(
    layer: Optional[str] = None,
    schema: Optional[str] = None,
    search: Optional[str] = None,
    allowed_catalogs: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Returns the full Lakehouse lineage graph with optional filtering and catalog RBAC."""
    try:
        from web.delta_lineage import sync_ml_models_to_lineage_graph
        sync_ml_models_to_lineage_graph()
    except Exception:
        pass

    with get_db_connection() as conn:
        query_nodes = "SELECT * FROM lineage_nodes WHERE 1=1"
        params_nodes = []
        if layer and layer.upper() != "ALL":
            query_nodes += " AND layer = ?"
            params_nodes.append(layer.upper())
        if schema and schema.lower() != "all":
            query_nodes += " AND schema_name = ?"
            params_nodes.append(schema.lower())
        if search:
            query_nodes += " AND name LIKE ?"
            params_nodes.append(f"%{search}%")

        rows_nodes = conn.execute(query_nodes, params_nodes).fetchall()
        node_map = {r["id"]: dict(r) for r in rows_nodes}

        if allowed_catalogs is not None:
            node_map = {
                k: v for k, v in node_map.items()
                if not v.get("catalog") or v.get("catalog") in allowed_catalogs or v.get("node_type") in ("FILE", "QUERY", "JOB")
            }
        node_ids = set(node_map.keys())

        # Parse metadata JSON
        for n in node_map.values():
            if n.get("metadata"):
                try:
                    n["metadata"] = json.loads(n["metadata"])
                except Exception:
                    n["metadata"] = {}

        # Edges
        rows_edges = conn.execute("SELECT * FROM lineage_edges").fetchall()
        edges = []
        for e in rows_edges:
            # Include edge if both endpoints are in node_ids, or if searching, include connecting edges
            if e["source_id"] in node_ids or e["target_id"] in node_ids or not (layer or schema or search):
                edges.append(dict(e))

        # Ensure endpoints exist in node_map
        all_edge_nodes = set([e["source_id"] for e in edges] + [e["target_id"] for e in edges])
        missing_ids = all_edge_nodes - node_ids
        if missing_ids:
            placeholders = ",".join(["?"] * len(missing_ids))
            extra_nodes = conn.execute(f"SELECT * FROM lineage_nodes WHERE id IN ({placeholders})", list(missing_ids)).fetchall()
            for r in extra_nodes:
                d = dict(r)
                if d.get("metadata"):
                    try:
                        d["metadata"] = json.loads(d["metadata"])
                    except Exception:
                        d["metadata"] = {}
                node_map[d["id"]] = d

        # Layer summary statistics
        counts_by_layer = {}
        for n in node_map.values():
            lyr = n.get("layer", "UNKNOWN")
            counts_by_layer[lyr] = counts_by_layer.get(lyr, 0) + 1

        return {
            "nodes": list(node_map.values()),
            "edges": edges,
            "total_nodes": len(node_map),
            "total_edges": len(edges),
            "layers": counts_by_layer
        }


MAX_COLUMN_STEPS = 10          # steps followed from a column, each way
MAX_COLUMN_ENTRIES = 200       # entries per list


def _split_table_id(table_id: str) -> Optional[Tuple[str, str, str]]:
    if not str(table_id).startswith("table:"):
        return None
    parts = table_id[6:].split(".")
    return (parts[0], parts[1], ".".join(parts[2:])) if len(parts) >= 3 else None


def _table_visible(table_id: str, can_read) -> bool:
    """The rule of visible_graph's seen() for a table node: dbt's own nodes are shown, every other table needs READ."""
    parts = _split_table_id(table_id)
    if parts is None:
        return False
    return parts[0] == "dbt_analytics" or bool(can_read(parts[0], parts[1], parts[2]))


def record_dbt_columns(model_table_id: str, columns: Dict[str, Optional[List[Tuple[str, str, str, str]]]]) -> None:
    """The column links of a dbt model: each output column -> the lakehouse columns it derives from (catalog, schema, table, column),
    as dbt_governance traced them. A column that could not be traced (None) marks the model's links not traced; nothing is guessed."""
    rows, untraced = [], any(v is None for v in columns.values())
    for col, leaves in columns.items():
        for cat, sch, tbl, src_col in leaves or []:
            src_id = make_table_id(cat, sch, tbl)
            rows.append((f"dbt:{model_table_id}", src_id, src_col, model_table_id, col))     # a model's own key: its leaves skip models
    with get_db_connection() as conn:
        conn.execute("DELETE FROM lineage_column_edges WHERE target_id = ?", (model_table_id,))
        conn.executemany("INSERT OR IGNORE INTO lineage_column_edges (edge_id, source_id, source_column, target_id, target_column) "
                         "VALUES (?, ?, ?, ?, ?)", rows)
        conn.execute("UPDATE lineage_edges SET columns_traced = ? WHERE target_id = ? AND edge_type = 'TRANSFORMS_TO'",
                     (0 if untraced else 1, model_table_id))


def purge_table(table_id: str) -> None:
    """A dropped table's column links, both ways."""
    with get_db_connection() as conn:
        conn.execute("DELETE FROM lineage_column_edges WHERE source_id = ? OR target_id = ?", (table_id, table_id))


def purge_catalog(catalog: str) -> None:
    """A deleted catalog's column links, both ways."""
    prefix = f"table:{catalog}.".replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with get_db_connection() as conn:
        conn.execute("DELETE FROM lineage_column_edges WHERE source_id LIKE ? ESCAPE '\\' OR target_id LIKE ? ESCAPE '\\'", (prefix, prefix))


def _backfill_column_links() -> int:
    """Once per database: the column links of table links recorded before column lineage existed (their statement is stored)."""
    with get_db_connection() as conn:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return 0
        todo = conn.execute("SELECT DISTINCT target_id, query_text FROM lineage_edges WHERE edge_type = 'TRANSFORMS_TO' "
                            "AND query_text IS NOT NULL AND columns_traced IS NULL").fetchall()
    done = 0
    for target_id, text in todo:
        try:
            for stmt_sql, catalog, schema in _statements_in_scope(text, "warehouse"):
                target, sources, _files = parse_sql_lineage(stmt_sql)
                if target and table_ref(target, catalog, schema)[0] == target_id:
                    record_column_links(stmt_sql, catalog, schema, target_id, [table_ref(x, catalog, schema)[0] for x in sources])
                    done += 1
        except Exception as exc:
            logger.debug(f"column back-fill of {target_id} skipped: {exc}")
    with get_db_connection() as conn:
        conn.execute("PRAGMA user_version = 1")
    return done


def table_columns_lineage(table_id: str, can_read, user: Dict[str, Any]) -> Dict[str, Any]:
    """A table's columns, each with where its data comes from and what is built from it, through every recorded step. Only links
    whose both tables the reader may read; never a statement's text. Pipelines and streams that load the table are named."""
    with get_db_connection() as conn:
        rows = conn.execute("SELECT source_id, source_column, target_id, target_column FROM lineage_column_edges").fetchall()
        incoming = [dict(r) for r in conn.execute("SELECT * FROM lineage_edges WHERE target_id = ?", (table_id,)).fetchall()]
        nodes = {r["id"]: dict(r) for r in conn.execute(
            "SELECT * FROM lineage_nodes WHERE id = ? OR id IN (SELECT source_id FROM lineage_edges WHERE target_id = ?)",
            (table_id, table_id)).fetchall()}
    seen_tables: Dict[str, bool] = {}

    def visible(tid: str) -> bool:
        if tid not in seen_tables:
            seen_tables[tid] = _table_visible(tid, can_read)
        return seen_tables[tid]

    up: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    down: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for s, sc, t, tc in rows:
        if visible(s) and visible(t):
            up.setdefault((t, tc), []).append((s, sc))
            down.setdefault((s, sc), []).append((t, tc))

    def walk(start: Tuple[str, str], graph) -> List[Dict[str, Any]]:
        out, seen, frontier = [], {start}, [start]
        for step in range(1, MAX_COLUMN_STEPS + 1):
            nxt = []
            for here in frontier:
                for there in graph.get(here, []):
                    if there in seen:
                        continue
                    seen.add(there)
                    nxt.append(there)
                    parts = _split_table_id(there[0]) or ("", "", there[0])
                    out.append({"table_id": there[0], "table": ".".join(parts), "column": there[1], "steps": step})
                    if len(out) >= MAX_COLUMN_ENTRIES:
                        return out
            frontier = nxt
            if not frontier:
                break
        return out

    parts = _split_table_id(table_id)
    names = list(local_columns(*parts) or []) if parts else []
    for (t, c) in list(up) + list(down):
        if t == table_id and c not in names:
            names.append(c)
    # columns that come from a file, or from a statement that could not be traced, are not traced
    traced = all(e.get("columns_traced") == 1 for e in incoming if e["edge_type"] in ("TRANSFORMS_TO", "INGESTS_TO"))
    loaders = [e for e in incoming if e["edge_type"] in ("AUTOLOADED_TO", "STREAMED_TO")]
    loaded_by = []
    if loaders:
        graph = visible_graph({"nodes": [n for n in nodes.values()], "edges": loaders}, can_read, user)
        for e in graph["edges"]:
            src = nodes.get(e["source_id"], {})
            loaded_by.append({"kind": "pipeline" if e["edge_type"] == "AUTOLOADED_TO" else "stream", "id": e.get("job_id") or "",
                              "name": src.get("name") or e["source_id"]})
    return {"table_id": table_id, "traced": traced, "loaded_by": loaded_by,
            "columns": [{"name": c, "comes_from": walk((table_id, c), up), "used_by": walk((table_id, c), down)} for c in names]}


def visible_graph(graph: Dict[str, Any], can_read, user: Dict[str, Any]) -> Dict[str, Any]:
    """A lineage answer without the tables its reader may not read and the jobs, saved queries and dashboards they may not see (and
    every edge to them). A text follows the rule of where it comes from: a job's the job, an editor query's the query history (its
    author, admins, power users; an unknown author = only the last two). A table edge stays for everyone, without the text."""
    from web.workflow import load_jobs, may_access
    admin = user.get("role") == "admin"
    jobs = {j["id"] for j in load_jobs() if may_access(j, user)}
    kinds = {str(n.get("id", "")).partition(":")[0] for key in ("nodes", "impacted_nodes") for n in graph.get(key, [])}
    queries, dashboards = set(), set()
    if not admin and "query" in kinds:
        from web.saved_queries import access_level, load_saved_queries
        queries = {q.get("id") for q in load_saved_queries() if access_level(q, user)}
    if not admin and "dashboard" in kinds:
        from web.dashboard_apps import level_for
        from web.dashboards import load_dashboards_store
        dashboards = {d["id"] for d in load_dashboards_store() if level_for(d["id"], user) in ("viewer", "editor", "owner")}
    mine = {"job": jobs, "query": queries, "dashboard": dashboards}

    def foreign(e: Dict[str, Any]) -> bool:          # its text (or job) is not for this reader
        kind = e.get("edge_type")
        if admin or kind in ("AUTOLOADED_TO", "STREAMED_TO", "READ_BY"):      # pipelines and streams (their id is in job_id); READ_BY goes with its node
            return False
        if e.get("job_id"):
            return e["job_id"] not in jobs
        if not e.get("query_text") or kind == "TRAINED_ON" or str(e["target_id"]).startswith("table:dbt_analytics."):
            return False                             # no text, or a description the scanner wrote
        return user.get("role") != "power_user" and not (user.get("username") and e.get("recorded_by") == user["username"])

    def job_seen(n: Dict[str, Any]) -> bool:         # jobs, saved queries and dashboards; one that no longer exists is for admins
        kind, _, rest = str(n.get("id", "")).partition(":")
        return admin or kind not in mine or rest in mine[kind]

    if "edges" in graph:
        files = {e["source_id"] for e in graph["edges"] if foreign(e) and str(e["source_id"]).startswith("file:")}
        edges = [e for e in graph["edges"] if not (foreign(e) and e["source_id"] in files)]
        files -= {e["source_id"] for e in edges}     # a file only somebody else's job or query names
        edges = [{**e, "query_text": None, "job_id": None} if foreign(e) else e for e in edges]
        graph = {**graph, "edges": [{k: v for k, v in e.items() if k != "recorded_by"} for e in edges],
                 "nodes": [n for n in graph["nodes"] if n["id"] not in files]}
    graph = {**graph, **{key: [n for n in graph[key] if job_seen(n)] for key in ("nodes", "impacted_nodes") if key in graph}}

    def seen(n: Dict[str, Any]) -> bool:
        cat = n.get("catalog") or ""
        if str(n.get("id", "")).startswith("table:"):
            cat = cat or str(n["id"])[6:].split(".")[0]
        return not cat or cat == "dbt_analytics" or can_read(cat, n.get("schema_name") or "", n.get("name") or "")
    out = dict(graph)
    for key in ("nodes", "impacted_nodes"):
        if key in out:
            out[key] = [n for n in out[key] if seen(n)]
    hidden = {n["name"] for key in ("nodes", "impacted_nodes") for n in graph.get(key, []) if not seen(n)}
    if "edges" in out:
        ids = {n["id"] for n in out["nodes"]}
        out["edges"] = [e for e in out["edges"] if e["source_id"] in ids and e["target_id"] in ids]
        out["edges"] = [{**e, "query_text": None} if any(h in (e.get("query_text") or "") for h in hidden) else e for e in out["edges"]]
    if "total_nodes" in out:
        out["total_nodes"], out["total_edges"] = len(out["nodes"]), len(out["edges"])
        out["layers"] = {}
        for n in out["nodes"]:
            out["layers"][n.get("layer", "UNKNOWN")] = out["layers"].get(n.get("layer", "UNKNOWN"), 0) + 1
    if "focus_table_id" in out:
        for key, near, far in (("upstream_count", "target_id", "source_id"), ("downstream_count", "source_id", "target_id")):
            found, todo = {out["focus_table_id"]}, [out["focus_table_id"]]
            while todo:
                here = todo.pop()
                new = {e[far] for e in out["edges"] if e[near] == here} - found
                found |= new
                todo += new
            out[key] = len(found) - 1
    if "downstream_impact" in out:
        kept = {n["name"] for n in out["nodes"]}
        out["downstream_impact"] = {k: [x for x in v if x in kept] for k, v in out["downstream_impact"].items()}
    if "total_impacted_count" in out:
        out["total_impacted_count"] = len(out["impacted_nodes"])
    if "summary" in out:
        types = {"tables": "TABLE", "dashboards": "DASHBOARD", "queries": "QUERY", "jobs": "JOB", "models": "MODEL"}
        out["summary"] = {k: sum(n["node_type"] == t for n in out["impacted_nodes"]) for k, t in types.items()}
    return out


def get_table_lineage(schema_name: str, table_name: str, depth: int = 2) -> Dict[str, Any]:
    """
    Returns an upstream and downstream subgraph centered around a specific table.
    Provides immediate context for embedding in the Unity Catalog table details view.
    """
    table_id = make_table_id("warehouse", schema_name, table_name)
    # Also check if flat table ID exists
    with get_db_connection() as conn:
        target_node = conn.execute("SELECT * FROM lineage_nodes WHERE id = ?", (table_id,)).fetchone()
        if not target_node:
            # Try alternate matching
            alt = conn.execute("SELECT * FROM lineage_nodes WHERE name = ? AND schema_name = ?", (table_name, schema_name)).fetchone()
            if not alt:
                alt = conn.execute("SELECT * FROM lineage_nodes WHERE name = ? AND node_type = 'TABLE' LIMIT 1", (table_name,)).fetchone()
            if alt:
                table_id = alt["id"]
                target_node = alt

        if not target_node:
            # Upsert on the fly if table exists in catalog
            layer = infer_medallion_layer(table_name)
            upsert_node(table_id, table_name, "TABLE", layer=layer, schema_name=schema_name)
            target_node = conn.execute("SELECT * FROM lineage_nodes WHERE id = ?", (table_id,)).fetchone()

        all_edges = [dict(e) for e in conn.execute("SELECT * FROM lineage_edges").fetchall()]

    # Upstream Traversal (what feeds this table)
    upstream_node_ids = set()
    upstream_edges = []
    current_level = {table_id}
    for _ in range(depth):
        next_level = set()
        for e in all_edges:
            if e["target_id"] in current_level:
                upstream_node_ids.add(e["source_id"])
                upstream_edges.append(e)
                next_level.add(e["source_id"])
        current_level = next_level

    # Downstream Traversal (what reads from this table)
    downstream_node_ids = set()
    downstream_edges = []
    current_level = {table_id}
    for _ in range(depth):
        next_level = set()
        for e in all_edges:
            if e["source_id"] in current_level:
                downstream_node_ids.add(e["target_id"])
                downstream_edges.append(e)
                next_level.add(e["target_id"])
        current_level = next_level

    subgraph_node_ids = upstream_node_ids | downstream_node_ids | {table_id}
    subgraph_edges = upstream_edges + downstream_edges

    # Deduplicate edges
    seen_edge_ids = set()
    dedup_edges = []
    for e in subgraph_edges:
        if e["id"] not in seen_edge_ids:
            seen_edge_ids.add(e["id"])
            dedup_edges.append(e)

    # Fetch all node details in subgraph
    with get_db_connection() as conn:
        placeholders = ",".join(["?"] * len(subgraph_node_ids))
        nodes_rows = conn.execute(f"SELECT * FROM lineage_nodes WHERE id IN ({placeholders})", list(subgraph_node_ids)).fetchall()
        nodes = []
        for r in nodes_rows:
            d = dict(r)
            if d.get("metadata"):
                try:
                    d["metadata"] = json.loads(d["metadata"])
                except Exception:
                    d["metadata"] = {}
            nodes.append(d)

    return {
        "focus_table_id": table_id,
        "nodes": nodes,
        "edges": dedup_edges,
        "upstream_count": len(upstream_node_ids),
        "downstream_count": len(downstream_node_ids),
        "downstream_impact": {
            "tables": [n["name"] for n in nodes if n["id"] in downstream_node_ids and n["node_type"] == "TABLE"],
            "dashboards": [n["name"] for n in nodes if n["id"] in downstream_node_ids and n["node_type"] == "DASHBOARD"],
            "queries": [n["name"] for n in nodes if n["id"] in downstream_node_ids and n["node_type"] == "QUERY"],
            "jobs": [n["name"] for n in nodes if n["id"] in downstream_node_ids and n["node_type"] == "JOB"],
            "models": [n["name"] for n in nodes if n["id"] in downstream_node_ids and n["node_type"] == "MODEL"],
        }
    }


def get_node_impact_analysis(node_id: str) -> Dict[str, Any]:
    """Calculates downstream blast-radius / impact analysis if a node is modified or dropped."""
    with get_db_connection() as conn:
        all_edges = [dict(e) for e in conn.execute("SELECT * FROM lineage_edges").fetchall()]
        start_node = conn.execute("SELECT * FROM lineage_nodes WHERE id = ?", (node_id,)).fetchone()
        if not start_node:
            return {"error": "Node not found", "impacted_nodes": []}

    downstream_node_ids = set()
    current_level = {node_id}
    while current_level:
        next_level = set()
        for e in all_edges:
            if e["source_id"] in current_level and e["target_id"] not in downstream_node_ids:
                downstream_node_ids.add(e["target_id"])
                next_level.add(e["target_id"])
        current_level = next_level

    with get_db_connection() as conn:
        if downstream_node_ids:
            placeholders = ",".join(["?"] * len(downstream_node_ids))
            impact_nodes = [dict(r) for r in conn.execute(f"SELECT * FROM lineage_nodes WHERE id IN ({placeholders})", list(downstream_node_ids)).fetchall()]
        else:
            impact_nodes = []

    return {
        "source_node": dict(start_node),
        "total_impacted_count": len(impact_nodes),
        "impacted_nodes": impact_nodes,
        "summary": {
            "tables": len([n for n in impact_nodes if n["node_type"] == "TABLE"]),
            "dashboards": len([n for n in impact_nodes if n["node_type"] == "DASHBOARD"]),
            "queries": len([n for n in impact_nodes if n["node_type"] == "QUERY"]),
            "jobs": len([n for n in impact_nodes if n["node_type"] == "JOB"]),
            "models": len([n for n in impact_nodes if n["node_type"] == "MODEL"]),
        }
    }
