"""
The governance gateway: rewrites a user's SQL so masked columns can never be read, and refuses statements that could
bypass masking. Every path that runs user-controlled SQL on behalf of a principal must go through
`rewrite_for_principal` (see scratch/test_governance_coverage.py for the lint that enforces this).

How masking works (mask at scan)
  Each physical table scan of a table with masked columns is replaced by
      (SELECT * REPLACE (<mask> AS "col", ...) FROM <original table>) AS <original alias>
  so filters, joins, aggregates, ORDER BY and SELECT * only ever see masked values, and there is no
  "WHERE ssn = ..." oracle. Views are inlined recursively, path-based scans (delta_scan('/warehouse/hr/employees'))
  are mapped back to their table, and CTE/derived-table names are told apart from real tables with sqlglot's scope
  analysis.

Fail closed
  If a principal is subject to any masking policy and a statement cannot be parsed or resolved, or is not on the
  allowlist, it is blocked with an explanation. It is never executed unmasked.

Other guarantees (independent of masking policies, for non-admin principals)
  * File functions only accept literal paths inside the warehouse's tables/volumes/exports; `.metadata` (secrets, auth
    DB) and arbitrary paths are refused, since reading `.metadata/jwt_secret` would allow forging admin sessions.
"""

import hashlib
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from web import remote_logs, scan_pins
from web.governance import catalog_meta, policies, row_filters, store, tags
from web.governance.policies import MaskSpec, Principal
from web.governance.row_filters import RowFilterSpec

logging.getLogger("sqlglot").setLevel(logging.ERROR)
logger = logging.getLogger("localspark.governance")

MAX_VIEW_DEPTH = 10
SYSTEM_CATALOGS = ("system", "temp")

# Table functions a masked principal may use. Anything else (query(), query_table(), glob(), read_text(), ...) is refused.
ALLOWED_TABLE_FUNCS = {"range", "generate_series", "unnest", "generate_subscripts", "duckdb_tables", "duckdb_columns",
                       "duckdb_views", "duckdb_schemas", "duckdb_databases", "values"}
FILE_SCAN_FUNCS = {"delta_scan", "read_parquet", "parquet_scan", "read_csv", "read_csv_auto", "read_json", "read_json_auto",
                   "read_ndjson", "read_ndjson_auto", "iceberg_scan", "read_text", "read_blob", "parquet_metadata"}
# Scans that expose a table's *columns* (rewritable by masking). The rest read raw bytes/metadata and are refused on masked tables.
COLUMN_SCAN_FUNCS = {"delta_scan", "read_parquet", "parquet_scan", "read_csv", "read_csv_auto", "read_json", "read_json_auto",
                     "read_ndjson", "read_ndjson_auto"}
# Table functions any non-admin may use: the ones above, engine metadata and pure generators. Everything else is refused, because
# most other table functions open files or databases by name (sqlite_scan, glob, sniff_csv, parquet_schema, query, ...).
SANDBOX_TABLE_FUNCS = ALLOWED_TABLE_FUNCS | {"json_each", "json_tree", "repeat", "repeat_row", "summary", "duckdb_functions", "duckdb_types",
                                            "duckdb_settings", "duckdb_keywords", "duckdb_constraints", "duckdb_indexes", "duckdb_sequences",
                                            "duckdb_extensions", "pragma_table_info", "pragma_version", "pragma_database_size", "generate_date_array",
                                            "explode", "posexplode", "flatten"}
_FILE_EXT = re.compile(r"\.(parquet|csv|tsv|json|jsonl|ndjson|txt|gz|zst)(\?.*)?$", re.IGNORECASE)
_EXPLAIN = re.compile(r"^\s*(EXPLAIN(?:\s+ANALYZE)?)\s+(.*)$", re.IGNORECASE | re.DOTALL)


class GovernanceBlocked(Exception):
    """Raised by callers that prefer exceptions; carries the user-facing reason."""


@dataclass
class MaskedColumn:
    table: str
    column: str
    policy_id: str
    policy_name: str
    mask_type: str


@dataclass
class RowFilterApplied:
    table: str
    policy_id: str
    policy_name: str
    filter_column: str
    predicate_digest: str                       # non-reversible: distinguishes different resolved predicates for caching


@dataclass
class RewriteResult:
    sql: str                                   # SQL to execute (== the input when nothing changed)
    original_sql: str = ""
    changed: bool = False
    masked: List[MaskedColumn] = field(default_factory=list)
    blocked: Optional[str] = None              # when set the statement must NOT be executed
    blocked_by_policy: bool = True              # False: `blocked` is a plain error (a time-travel reference), not a refusal
    tables: List[str] = field(default_factory=list)
    exempt_reads: List[MaskedColumn] = field(default_factory=list)  # columns the principal is exempt from (audited)
    row_filtered: List[RowFilterApplied] = field(default_factory=list)
    row_filter_exempt_reads: List[RowFilterApplied] = field(default_factory=list)  # unfiltered reads (audited)
    outputs: List[Any] = field(default_factory=list)   # COPY ... TO targets (scan_pins.Output): finish_outputs() after a success

    def finish_outputs(self) -> None:
        """Moves what COPY ... TO wrote to its place. Call once, after the statement succeeded."""
        todo, self.outputs = self.outputs, []
        for out in todo:
            out.finish()

    def discard_outputs(self) -> None:
        todo, self.outputs = self.outputs, []
        for out in todo:
            out.discard()

    @property
    def masked_tables(self) -> List[str]:
        return sorted({m.table for m in self.masked})

    @property
    def row_filtered_tables(self) -> List[str]:
        return sorted({r.table for r in self.row_filtered})


class _Block(Exception):
    """Internal: unwinds the rewrite with a reason."""


# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

def enforcement_mode() -> str:
    """`enforce` (default) | `audit` (compute and log, never change/block) | `off`."""
    mode = os.getenv("GOVERNANCE_ENFORCEMENT", "enforce").strip().lower()
    return mode if mode in ("enforce", "audit", "off") else "enforce"


def _warehouse_dir() -> str:
    return os.path.realpath(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"))


def _secret_dirs() -> List[str]:
    return [os.path.realpath(d) for d in (os.getenv("DKW_SECRETS_DIR", ""), os.getenv("DKW_COMPUTE_SECRETS_DIR", "")) if d.strip()]


def admin_files_fenced() -> bool:
    """Admins' SQL may reach only the warehouse's own files (and GOVERNANCE_ALLOWED_PATHS), never the keys, `.metadata`, other
    processes or the studio's code. `GOVERNANCE_ADMIN_FILES=open` is the break-glass switch (the old behaviour)."""
    return os.getenv("GOVERNANCE_ADMIN_FILES", "").strip().lower() != "open"


def _extra_allowed_paths() -> List[str]:
    raw = os.getenv("GOVERNANCE_ALLOWED_PATHS", "")
    return [os.path.realpath(p) for p in raw.split(os.pathsep) if p.strip()]


# ----------------------------------------------------------------------------
# Path -> table resolution (for delta_scan('...'), read_parquet('...'), 'file.parquet')
# ----------------------------------------------------------------------------

@dataclass
class PathInfo:
    kind: str                                   # table | volume | exports | metadata | outside | remote-unknown | warehouse-other
    identity: Optional[Tuple[str, str, str]] = None


_GLOB = re.compile(r"[*?\[]")


MAX_GLOB_ENTRIES = 200_000


def _glob_may_follow_link(folder: str, pattern: str) -> bool:
    """Whether a wildcard below the folder could reach a symbolic link (DuckDB follows one, kernels can create them). Every entry at
    the pattern's depth counts as a match, so this never depends on how DuckDB matches names; too many entries = yes (refused)."""
    depth = None if "**" in pattern else pattern.count("/") + 1
    todo, seen = [(os.path.realpath(folder), 1)], 0
    while todo:
        here, level = todo.pop()
        try:
            with os.scandir(here) as entries:
                for e in entries:
                    seen += 1
                    if e.is_symlink() or seen > MAX_GLOB_ENTRIES:
                        return True
                    if (depth is None or level < depth) and e.is_dir(follow_symlinks=False):
                        todo.append((e.path, level + 1))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
    return False


def resolve_path(path: str, home_catalog: str) -> PathInfo:
    """Classifies a literal file path: what it is called AND where it really is. A wildcard may only stand for files below a place
    whose name is written out: a table is never identified by the first part of its name, and no link is followed."""
    info = _classify_path(path, home_catalog)
    p = path.strip()
    local = _local_prefix(p)
    if info.kind in ("metadata", "outside", "remote-unknown", "warehouse-other") or _is_remote(p):
        return info
    if _GLOB.search(p):
        static = local if local.endswith(os.sep) else os.path.dirname(local)
        # a backslash escapes the next character in DuckDB's patterns: the folder would not be the one checked here
        if "\\" in p or _glob_may_follow_link(static, p[len(_GLOB.split(p)[0].rpartition("/")[0]):].lstrip("/")):
            return PathInfo("outside")
        local = static
    named, real = os.path.abspath(local), os.path.realpath(local)
    if real != named and _classify_path(real, home_catalog) != _classify_path(named, home_catalog):
        return PathInfo("outside")                            # a link to another table, or from a volume into a table
    return info


def _is_remote(p: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", p)) and not p.lower().startswith("file://")


def _table_parts(parts: List[str], tail: Optional[str]) -> Optional[List[str]]:
    """[schema, table] or [table] of a path's written-out folders; `tail` = the pattern below them (None: no wildcard). A single
    folder can be a schema too, so a wildcard below it may only stand for its own files, never for tables."""
    if tail is not None and (not parts or (len(parts) == 1 and ("/" in tail or "**" in tail))):
        return None
    return parts[:2] or None


def _classify_path(path: str, home_catalog: str) -> PathInfo:
    p = path.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", p):
        scheme, rest = p.split("://", 1)
        if scheme.lower() == "file":
            return _classify_path("/" + rest.lstrip("/"), home_catalog)
        if scheme.lower() in ("s3", "s3a", "s3n"):
            bucket, _, key = rest.partition("/")
            try:
                from web.mounts import load_mounts
                for m in load_mounts():
                    if m.get("enabled", True) and m.get("type") == "s3" and (m.get("config") or {}).get("bucket") == bucket:
                        start, tail = _GLOB.split(key)[0], None
                        if _GLOB.search(key):
                            start = start.rpartition("/")[0]
                            tail = key[len(start):].lstrip("/")
                        found = _table_parts([x for x in start.split("/") if x], tail)
                        cat = m.get("catalog_name", "")
                        if not found or ".." in key.split("/") or "\\" in key:
                            return PathInfo("remote-unknown")
                        return PathInfo("table", (tags.norm(cat), *(tags.norm(x) for x in (["dbo"] + found)[-2:])))
            except Exception:
                pass
        return PathInfo("remote-unknown")

    prefix = _GLOB.split(p)[0]
    if not os.path.isabs(prefix):
        prefix = os.path.join(os.getcwd(), prefix)
    root = _warehouse_dir()
    # Classify by the lexical path (external volumes are symlinks under warehouse/volumes), but never let a symlink
    # smuggle a read of the metadata directory.
    real_target = os.path.realpath(prefix)
    if real_target == os.path.join(root, ".metadata") or real_target.startswith(os.path.join(root, ".metadata") + os.sep):
        return PathInfo("metadata")
    tail = None
    if _GLOB.search(p):                                      # only folders that are written out say what is read
        tail = p[len(_GLOB.split(p)[0].rpartition("/")[0]):].lstrip("/")
        prefix = prefix if prefix.endswith(os.sep) else os.path.dirname(prefix)
        real_target = os.path.realpath(prefix)
    # The supplier portal's released copies (web/portal_store.py, $WAREHOUSE_DIR/.portal/<audience>/<dataset>) are tables of the
    # `portal` catalog: a scan of their files is that table, with that catalog's access rule (_check_portal_read), never a table
    # of the open default catalog. Anything else under .portal (the folder itself, an audience folder, a glob across them) is refused.
    portal_root = os.path.join(root, ".portal")
    for cand in (real_target, os.path.abspath(prefix)):
        if cand == portal_root or cand.startswith(portal_root + os.sep):
            rel = [x for x in os.path.relpath(cand, portal_root).split(os.sep) if x and x != "."]
            if len(rel) >= 2:
                return PathInfo("table", ("portal", tags.norm(rel[0]), tags.norm(rel[1])))
            return PathInfo("metadata")
    real = os.path.abspath(prefix)
    allowed = ["/tmp/uploads"] + _extra_allowed_paths()
    if not any(real_target == a or real_target.startswith(a + os.sep) for a in [root] + allowed):
        return PathInfo("outside")                           # a link (kernels can create them) that leaves the warehouse
    if any(real_target == d or real_target.startswith(d + os.sep) for d in _secret_dirs()):
        return PathInfo("metadata")
    if real != root and not real.startswith(root + os.sep):
        if any(real == a or real.startswith(a + os.sep) for a in allowed):
            return PathInfo("volume")
        return PathInfo("outside")
    if tail is not None:
        # a wildcard in the first component under the warehouse root (`.meta*`, `[.]metadata`, `**`) could expand to .metadata
        if real == root:
            return PathInfo("warehouse-other")
        if ".." in tail.split("/"):
            return PathInfo("outside")
    parts = [x for x in os.path.relpath(real, root).split(os.sep) if x and x != "."]
    if not parts:
        return PathInfo("warehouse-other")
    head = parts[0]
    if head == ".metadata":
        return PathInfo("metadata")
    if head == "volumes":
        return PathInfo("volume")
    if head == "exports":
        return PathInfo("exports")
    if head in ("mlflow", "notebooks"):
        return PathInfo("warehouse-other")
    base, catalog = root, home_catalog
    if head == "catalogs":
        if len(parts) < 3:
            return PathInfo("warehouse-other")
        base, catalog, parts = os.path.join(root, *parts[:2]), parts[1], parts[2:]
    if os.path.isdir(os.path.join(base, parts[0], "_delta_log")):
        found: Optional[List[str]] = parts[:1]               # a table without a schema folder: what follows is its own files
    else:
        found = _table_parts(parts, tail)
        if not found or (head == "catalogs" and len(found) < 2):
            return PathInfo("warehouse-other")
    return PathInfo("table", (tags.norm(catalog), *(tags.norm(x) for x in (["dbo"] + found)[-2:])))


# ----------------------------------------------------------------------------
# Rewrite context
# ----------------------------------------------------------------------------

class _Ctx:
    """Per-call state: metadata lookups (cached), current catalog/schema (tracks USE), accumulated results."""

    def __init__(self, con, principal: Principal, subject: bool, row_subject: bool, sandbox: bool,
                 default_catalog: Optional[str], default_schema: Optional[str], trusted: bool = False):
        self.con = con
        self.trusted = trusted          # server-built SQL (previews, exports): masking applies, file sandbox/allowlists do not
        self.principal = principal
        self.subject = subject          # at least one masking policy applies -> allowlists + masking
        self.row_subject = row_subject  # at least one row filter policy applies -> allowlists + row filtering
        self.sandbox = sandbox          # non-admin: file sandbox applies
        self.fence = False              # an admin: only the warehouse's own files (admin_files_fenced)
        cur = con.execute("SELECT current_database(), current_schema()").fetchone()
        self.session_catalog = tags.norm(cur[0])
        self.home_catalog = self._warehouse_catalog() or self.session_catalog
        self.catalog = tags.norm(default_catalog) if default_catalog else self.session_catalog
        self.schema = tags.norm(default_schema) if default_schema else tags.norm(cur[1])
        self._cols: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        self._views: Optional[Dict[Tuple[str, str, str], str]] = None
        self.masked: List[MaskedColumn] = []
        self.exempt_reads: List[MaskedColumn] = []
        self.row_filtered: List[RowFilterApplied] = []
        self.row_filter_exempt_reads: List[RowFilterApplied] = []
        self.tables: Set[str] = set()
        self.changed = False
        self.pins: Dict[str, str] = {}          # path as written -> the pinned path that is read or written instead (web/scan_pins.py)
        self.out_pins: Dict[str, str] = {}      # the same for COPY ... TO targets (one path can be read AND written)
        self.outputs: List[Any] = []
        self.uses_file_scan = False
        self.use_texts: Dict[int, str] = {}     # USE statements are re-emitted verbatim (sqlglot mangles `USE catalog.schema`)

    def _warehouse_catalog(self) -> Optional[str]:
        """
        The catalog that WAREHOUSE_DIR is attached as. Path scans of `<warehouse>/<schema>/<table>` belong to it no matter
        which catalog the executing session happens to be in (cursors start in memory.main, workers in warehouse).
        """
        name = tags.norm(os.path.basename(os.path.normpath(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")))).replace("-", "_")
        for candidate in (name, "warehouse"):
            try:
                if catalog_meta.catalog_exists(self.con, candidate):
                    return candidate
            except Exception:
                pass
        return None

    def prefetch(self, candidates: List[Tuple[str, str, str]]) -> None:
        """
        Loads the columns of every candidate table in ONE catalog query. duckdb_columns() enumerates all attached catalogs
        (a 300-table Postgres mount costs ~5 ms per call), so per-table lookups would multiply that.
        """
        missing = list({c for c in candidates if c not in self._cols and c[0] not in SYSTEM_CATALOGS})
        if not missing:
            return
        placeholders = ", ".join("(?, ?, ?)" for _ in missing)
        params = [p for c in missing for p in c]
        rows = self.con.execute(
            "SELECT lower(database_name), lower(schema_name), lower(table_name), column_name, data_type, column_index "
            f"FROM duckdb_columns() WHERE (lower(database_name), lower(schema_name), lower(table_name)) IN ({placeholders}) "
            "ORDER BY 1, 2, 3, column_index", params).fetchall()
        for c in missing:
            self._cols[c] = []
        for db, sch, tbl, col, typ, pos in rows:
            self._cols[(db, sch, tbl)].append({"catalog": db, "schema": sch, "table": tbl, "column": col, "type": typ, "position": pos})

    def columns(self, cat: str, sch: str, tbl: str) -> List[Dict[str, Any]]:
        key = (cat, sch, tbl)
        if key not in self._cols:
            self.prefetch([key])
        return self._cols.get(key, [])

    def view_sql(self, cat: str, sch: str, name: str) -> Optional[str]:
        """View definitions are read once per rewrite (one catalog pass) and never cached across queries."""
        if self._views is None:
            rows = self.con.execute(
                "SELECT lower(database_name), lower(schema_name), lower(view_name), sql FROM duckdb_views() WHERE NOT internal").fetchall()
            self._views = {(r[0], r[1], r[2]): r[3] for r in rows}
        return self._views.get((cat, sch, name))


# ----------------------------------------------------------------------------
# Table reference resolution
# ----------------------------------------------------------------------------

def _candidates(tbl: exp.Table, ctx: _Ctx) -> List[Tuple[str, str, str]]:
    """Where DuckDB might look for this reference, in resolution order."""
    name = tags.norm(tbl.name)
    db = tags.norm(tbl.db)
    cat = tags.norm(tbl.catalog)
    if cat and db:
        return [(cat, db, name)]
    if db:
        return [(ctx.catalog, db, name), (db, "main", name), (db, ctx.schema, name), (db, "dbo", name)]
    return [(ctx.catalog, ctx.schema, name), (ctx.catalog, "main", name), (ctx.catalog, "dbo", name)]


def _resolve_identifier(tbl: exp.Table, ctx: _Ctx) -> Optional[Tuple[str, str, str]]:
    """Maps a table reference to (catalog, schema, table) the way DuckDB would; None if it does not exist."""
    for cand in _candidates(tbl, ctx):
        if cand[0] in SYSTEM_CATALOGS:
            return None
        if ctx.columns(*cand):
            return cand
    return None


def _label(ident: Tuple[str, str, str]) -> str:
    return ".".join(ident)


def _looks_like_path(tbl: exp.Table) -> Optional[str]:
    """`FROM 'x.parquet'` / `FROM 's3://b/t'`: a string used as a table name is a file scan."""
    name = tbl.name
    if name and not tbl.db and (_FILE_EXT.search(name) or "://" in name or "/" in name):
        return name
    return None


def _masks_for(ident: Tuple[str, str, str], ctx: _Ctx, principal: Principal) -> List[MaskSpec]:
    cols = ctx.columns(*ident)
    return policies.masks_for_table(ident[0], ident[1], ident[2], cols, principal)


def _record_exempt_reads(ident: Tuple[str, str, str], ctx: _Ctx, specs: List[MaskSpec]) -> None:
    """
    Columns of `ident` that a fully non-exempt principal would lose but this principal reads raw. Includes the mixed
    case (exempt from some policies, masked by others): only the columns still masked are excluded.
    """
    still_masked = {s.column for s in specs}
    for g in _would_mask_for_exempt(ident, ctx):
        if g.column not in still_masked:
            ctx.exempt_reads.append(MaskedColumn(_label(ident), g.column, g.policy_id, g.policy_name, g.mask_type))


def _would_mask_for_exempt(ident: Tuple[str, str, str], ctx: _Ctx) -> List[MaskSpec]:
    """Columns a *non-exempt* principal would lose here (used to audit exempt reads such as admins)."""
    ghost = Principal(username="\u0000audit", role="user")
    return _masks_for(ident, ctx, ghost)


def _row_filters_for(ident: Tuple[str, str, str], ctx: _Ctx, principal: Principal) -> List[RowFilterSpec]:
    return row_filters.filters_for_table(ident[0], ident[1], ident[2], ctx.columns(*ident), principal)


def _record_row_exempt_reads(ident: Tuple[str, str, str], ctx: _Ctx, specs: List[RowFilterSpec]) -> None:
    """Row filters of `ident` a fully non-exempt principal would get but this principal does not (read raw/unfiltered)."""
    still_filtered = {s.policy_id for s in specs}
    for g in _would_filter_for_nonexempt(ident, ctx):
        if g.policy_id not in still_filtered:
            ctx.row_filter_exempt_reads.append(
                RowFilterApplied(_label(ident), g.policy_id, g.policy_name, g.filter_column, _predicate_digest(g.predicate)))


def _would_filter_for_nonexempt(ident: Tuple[str, str, str], ctx: _Ctx) -> List[RowFilterSpec]:
    """Row filters a *non-exempt* principal would get here (used to audit exempt/raw reads such as admins)."""
    ghost = Principal(username="\u0000audit", role="user")
    return _row_filters_for(ident, ctx, ghost)


def _predicate_digest(predicate: str) -> str:
    return hashlib.sha1(predicate.encode()).hexdigest()[:12]


def _build_governed_subquery(source: exp.Expression, specs: List[MaskSpec], row_specs: List[RowFilterSpec],
                             alias: Optional[exp.Expression], default_alias: str) -> exp.Subquery:
    """(SELECT * [REPLACE (mask AS col, ...)] FROM <source> [WHERE (row filter) AND ...]) AS alias"""
    replace_list = ", ".join(f"{s.expression} AS {_quote(s.column)}" for s in specs) if specs else ""
    where_sql = " AND ".join(f"({p.predicate})" for p in row_specs) if row_specs else ""
    # Row filter predicates embed this principal's identity/attribute values as literals, so they are not reusable
    # across principals: only the mask-only shape (principal-independent mask expressions) is worth caching.
    cache_key = replace_list if not where_sql else None
    template = _cache_get(_TEMPLATE_CACHE, cache_key) if cache_key is not None else None
    if template is None:
        select = f"SELECT * REPLACE ({replace_list})" if replace_list else "SELECT *"
        text = select + " FROM __src__" + (f" WHERE {where_sql}" if where_sql else "")
        template = sqlglot.parse_one(text, dialect="duckdb")
        if cache_key is not None:
            _cache_put(_TEMPLATE_CACHE, cache_key, template)
    inner = template.copy()
    inner.find(exp.Table).replace(source)
    tbl_alias = alias if alias is not None else exp.TableAlias(this=exp.to_identifier(default_alias))
    return exp.Subquery(this=inner, alias=tbl_alias)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _record(ctx: _Ctx, ident: Tuple[str, str, str], specs: List[MaskSpec]) -> None:
    for s in specs:
        ctx.masked.append(MaskedColumn(_label(ident), s.column, s.policy_id, s.policy_name, s.mask_type))
    ctx.changed = True


def _record_row(ctx: _Ctx, ident: Tuple[str, str, str], specs: List[RowFilterSpec]) -> None:
    for s in specs:
        ctx.row_filtered.append(RowFilterApplied(_label(ident), s.policy_id, s.policy_name, s.filter_column, _predicate_digest(s.predicate)))
    ctx.changed = True


def _rewrite_table_ref(tbl: exp.Table, ctx: _Ctx, depth: int, stack: Tuple[Tuple[str, str, str], ...]) -> Set[Tuple[str, str, str]]:
    """
    Rewrites one physical table reference in place. Returns the set of table identities masked inside (so a view over
    a Delta path is not masked twice). Raises _Block when the reference cannot be handled safely.
    """
    # -- table functions and string-literal file scans ------------------------------------------------------------
    if not isinstance(tbl.this, exp.Identifier):
        return _rewrite_function_ref(tbl, ctx, depth, stack)

    if tags.norm(tbl.db) in ("information_schema", "pg_catalog") and not tbl.catalog:
        return set()                                        # engine metadata views: names and types, never row values
    ident = _resolve_identifier(tbl, ctx)
    if ident is None and _looks_like_path(tbl):
        # sqlglot cannot tell FROM 'x.parquet' from FROM "x.parquet": a real object of that name wins, else it is a file scan
        return _rewrite_function_ref(tbl, ctx, depth, stack)
    if ident is None:
        # A name we cannot resolve might still resolve for the engine (its default catalog/schema can differ from ours).
        # Refuse when it could be tagged data: a tagged table's name, or any broad (catalog/schema) tag exists.
        if (ctx.subject or ctx.row_subject) and not ctx.trusted and (_name_is_sensitive(tags.norm(tbl.name), ctx) or _broad_tags_exist()):
            raise _Block(f"Could not resolve table '{tbl.sql()}' while governance policies apply; qualify it as catalog.schema.table.")
        return set()
    ctx.tables.add(_label(ident))
    if ctx.subject or ctx.row_subject:
        # Execute exactly what was analysed: pin the reference to its resolved identity so the engine's own default
        # catalog/schema (which differs between the studio cursor, workers and Ray actors) cannot pick another table.
        tbl.set("catalog", exp.to_identifier(ident[0]))
        tbl.set("db", exp.to_identifier(ident[1]))
        ctx.changed = True

    inner_masked: Set[Tuple[str, str, str]] = set()
    alias_node = tbl.args.get("alias")
    default_alias = tags.norm(tbl.name) if not alias_node else None
    source: exp.Expression = tbl
    view_body_replaced = False

    # -- views: mask/filter through their definition -----------------------------------------------------------------
    body_sql = ctx.view_sql(*ident)
    if not ctx.trusted:
        _guard_named_table(body_sql, ctx, ident)
    if body_sql is not None and (ctx.subject or ctx.row_subject):
        if ident in stack or depth >= MAX_VIEW_DEPTH:
            raise _Block(f"View '{_label(ident)}' is too deeply nested or recursive to verify.")
        try:
            created = sqlglot.parse_one(remote_logs.public_text(body_sql), dialect="duckdb")     # (a bucket's table by its address)
            body = created.args.get("expression") if isinstance(created, exp.Create) else None
            if not isinstance(body, exp.Query) or (isinstance(created, exp.Create) and created.this is not None
                                                   and getattr(created.this, "expressions", None)):
                raise ValueError("unsupported view definition")
        except Exception:
            raise _Block(f"View '{_label(ident)}' has a definition that cannot be verified for governance.")
        saved = (ctx.catalog, ctx.schema)
        ctx.catalog, ctx.schema = ident[0], ident[1]
        before_masked, before_rows = len(ctx.masked), len(ctx.row_filtered)
        try:
            body = body.copy()
            inner_masked = _rewrite_query(body, ctx, depth + 1, stack + (ident,))
        finally:
            ctx.catalog, ctx.schema = saved
        if len(ctx.masked) > before_masked or len(ctx.row_filtered) > before_rows:
            plain = tbl.copy()
            plain.set("alias", None)
            source = exp.Subquery(this=body, alias=exp.TableAlias(this=exp.to_identifier(ident[2])))
            view_body_replaced = True

    # -- masks and row filters on the object itself --------------------------------------------------------------
    specs = _masks_for(ident, ctx, ctx.principal) if ident not in inner_masked else []
    row_specs = _row_filters_for(ident, ctx, ctx.principal) if ident not in inner_masked else []
    if ident not in inner_masked:            # (governed inside the view body already: nothing was read raw)
        _record_exempt_reads(ident, ctx, specs)
        _record_row_exempt_reads(ident, ctx, row_specs)
    if not specs and not row_specs:
        if view_body_replaced:
            tbl.replace(_with_alias(source, alias_node))
        return inner_masked | ({ident} if view_body_replaced else set())

    if specs:
        _record(ctx, ident, specs)
    if row_specs:
        _record_row(ctx, ident, row_specs)
    if source is tbl:
        stripped = tbl.copy()
        stripped.set("alias", None)
        source = stripped
    tbl.replace(_build_governed_subquery(source, specs, row_specs, alias_node, default_alias or tags.norm(tbl.name)))
    return inner_masked | {ident}


def _with_alias(subquery: exp.Subquery, alias_node: Optional[exp.Expression]) -> exp.Subquery:
    if alias_node is not None:
        subquery.set("alias", alias_node)
    return subquery


def _broad_tags_exist() -> bool:
    idx = tags.get_index()
    return bool(idx["catalogs"] or idx["schemas"])


def _name_is_sensitive(name: str, ctx: _Ctx) -> bool:
    """True when some table with masked columns for this principal has this bare name."""
    idx = tags.get_index()
    return any(t[2] == name for t in idx["tables"]) or any(t[2] == name for t in idx["columns"])


def _function_name(tbl: exp.Table) -> str:
    node = tbl.this
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    if isinstance(node, exp.Identifier):
        return ""
    return {"ReadParquet": "read_parquet", "ReadCSV": "read_csv", "GenerateSeries": "generate_series", "Unnest": "unnest",
            "Explode": "unnest", "Values": "values"}.get(type(node).__name__, node.sql_name().lower())


def _literal_paths(node: exp.Expression) -> Optional[List[str]]:
    """Paths of a scan's first argument if it is a string literal or a list of string literals; None if computed."""
    if isinstance(node, exp.Literal) and node.is_string:
        return [node.this]
    if isinstance(node, exp.Array) and node.expressions and all(isinstance(e, exp.Literal) and e.is_string for e in node.expressions):
        return [e.this for e in node.expressions]
    return None


def _first_arg(fn: exp.Expression) -> Optional[exp.Expression]:
    if isinstance(fn, exp.Anonymous):
        return fn.expressions[0] if fn.expressions else None
    return fn.this if fn.this is not None else (fn.expressions[0] if fn.expressions else None)


def _check_portal_read(ident: Tuple[str, str, str], principal: Principal) -> None:
    """A file scan of a supplier-portal copy: only an admin, the system, or a principal holding the audience's grant on that schema or
    table (web/table_access.py; for the portal: the audience's own group) may read it. Raises _Block otherwise."""
    if principal.is_system or principal.role == "admin":
        return
    try:
        from web import table_access
        user = {"id": principal.user_id, "username": principal.username, "role": principal.role}
        if principal.user_id and table_access.can_access_table(user, ident[0], ident[1], ident[2], "READ"):
            return
    except Exception:
        pass
    raise _Block("The supplier portal's copies can only be read by the audience they were released to.")


def _check_scan_access(ident: Tuple[str, str, str], ctx: "_Ctx") -> None:
    """Scanning a table's files is reading that table: the same catalog, schema and table rights as naming it."""
    if ident[0] == "portal":
        return _check_portal_read(ident, ctx.principal)
    if not ctx.sandbox or ctx.trusted:
        return
    from web import table_access
    if not table_access.can_access_table(_user_of(ctx.principal), _catalog_id(ident[0], ctx), ident[1], ident[2], "READ"):
        raise _Block(f"Access denied: you cannot read '{_label(ident)}'.")


def _catalog_id(name: str, ctx: "_Ctx") -> str:
    """A path below the warehouse belongs to the default catalog, whatever name WAREHOUSE_DIR is attached as."""
    return "warehouse" if name == ctx.home_catalog else name


def _user_of(principal: Principal) -> Dict[str, Any]:
    if principal.role == "external" and not principal.user_id and len(principal.groups) == 1:
        from web.portal_build import audience_user           # a portal build runs as the audience: a group, not an account
        return audience_user(next(iter(principal.groups)))
    return {"id": principal.user_id, "username": principal.username, "role": principal.role}


def _check_volume_path(path: str, ctx: "_Ctx", action: str) -> None:
    """A path below $WAREHOUSE_DIR/volumes/<catalog>/ needs that catalog's rights; a wildcard may not stand for the catalog."""
    if not ctx.sandbox or ctx.trusted:
        return
    from web.permissions import can_user_access_catalog
    root = os.path.join(_warehouse_dir(), "volumes")
    for cand in {os.path.abspath(_local_prefix(path)), os.path.realpath(_local_prefix(path))}:
        if cand != root and not cand.startswith(root + os.sep):
            continue
        parts = os.path.relpath(cand, root).split(os.sep)
        if parts[0] == "." or (len(parts) == 1 and _GLOB.search(path)):
            raise _Block(f"Name the catalog of the volume instead of using a wildcard for it: '{path}'.")
        if not can_user_access_catalog(_user_of(ctx.principal), parts[0], action=action):
            raise _Block(f"Access denied: you cannot {'change' if action == 'WRITE' else 'read'} files of catalog '{parts[0]}'.")


def _local_prefix(path: str) -> str:
    p = path.strip()
    if p.lower().startswith("file://"):
        p = "/" + p[7:].lstrip("/")
    prefix = _GLOB.split(p)[0]
    return prefix if os.path.isabs(prefix) else os.path.join(os.getcwd(), prefix)


def _pins_apply(ctx: "_Ctx") -> bool:
    return (ctx.sandbox or ctx.fence or ctx.subject or ctx.row_subject) and not ctx.trusted


def _pin_path(path: str, ctx: "_Ctx", delta: bool = False) -> str:
    """The pinned path to read instead of a local one that passed the checks above."""
    if _is_remote(path):
        return path
    if path not in ctx.pins:
        try:
            ctx.pins[path] = scan_pins.pin(path, ["/tmp/uploads"] + _extra_allowed_paths(), delta=delta)
        except scan_pins.PinError as exc:
            raise _Block(str(exc))
    return ctx.pins[path]


def _set_literal(node: exp.Expression, pins: Dict[str, str]) -> None:
    node.set("this", pins.get(node.this, node.this))


def _pin_scan(tbl: exp.Table, fn_name: str, paths: List[str], ctx: "_Ctx") -> None:
    """Replaces the local paths of a file scan by their pins: what DuckDB opens is what was checked."""
    local = [p for p in paths if not _is_remote(p)]
    if fn_name == "delta_scan":
        for p in paths:
            if _is_remote(p) and p not in ctx.pins:           # never read in place, whoever asks: the bucket's writers wrote its log
                try:
                    ctx.pins[p] = remote_logs.mirror(p, ctx.con)
                except scan_pins.PinError as exc:
                    raise _Block(str(exc))
                _set_literal(_first_arg(tbl.this), ctx.pins)
    if fn_name == "iceberg_scan" and ctx.fence:
        raise _Block(ICEBERG_ADMIN_REFUSAL)
    if fn_name == "iceberg_scan" and len(local) < len(paths) and _pins_apply(ctx):
        raise _Block("Iceberg tables cannot be read in SQL: their metadata names files anywhere.")
    if not local or not _pins_apply(ctx):
        return
    if fn_name == "iceberg_scan":
        raise _Block("Iceberg tables in local folders cannot be read: their metadata names files anywhere on the server.")
    for p in local:
        _pin_path(p, ctx, delta=fn_name == "delta_scan")
    if isinstance(tbl.this, exp.Identifier):
        tbl.set("this", exp.to_identifier(ctx.pins[paths[0]], quoted=True))
        return
    fn = tbl.this
    arg = _first_arg(fn)
    for lit in arg.expressions if isinstance(arg, exp.Array) else [arg]:
        _set_literal(lit, ctx.pins)


def _show_own_filenames(tbl: exp.Table, fn_name: str, ctx: "_Ctx") -> None:
    """filename = true shows each file's path: the user's own, not the pin's. (Only for scans nothing is masked in.)"""
    fn = tbl.this
    if isinstance(fn, exp.Identifier) or not ctx.pins or not _pins_apply(ctx):
        return
    if re.search(r"\bfilename\s*(=|:=|=>)\s*(true|1)\b", fn.sql(dialect="duckdb"), re.IGNORECASE):
        alias = tbl.args.get("alias")
        inner = tbl.copy()
        inner.set("alias", None)
        col = "regexp_replace(filename, '/[.]metadata/scan_pins/[0-9a-f]{32}/', '/')"
        sub = sqlglot.parse_one(f"SELECT * REPLACE ({col} AS filename) FROM x", dialect="duckdb")
        sub.find(exp.Table).replace(inner)
        ctx.changed = True
        tbl.replace(exp.Subquery(this=sub, alias=alias.copy() if alias else exp.TableAlias(this=exp.to_identifier(fn_name))))


def _guard_named_table(body_sql: Optional[str], ctx: "_Ctx", ident: Optional[Tuple[str, str, str]] = None, depth: int = 0) -> None:
    """A table read by name is the engine's view over its folder: refuse a folder with links or a log that names files elsewhere. A
    view somebody made is followed to the tables it reads (`ident`: its own name, where its names resolve). A table in a bucket is a
    view over its checked log (web/remote_logs.py)."""
    if not body_sql or remote_logs.direct_scan(body_sql):
        if body_sql:
            raise _Block("This table's Delta log is in a bucket and was not checked; reload the catalog and try again.")
        return
    refused = remote_logs.refusal(body_sql)
    if refused:
        raise _Block(refused)
    m = re.search(r"\bdelta_scan\(\s*'((?:[^']|'')+)'", body_sql, re.IGNORECASE)
    if not m:
        if ident is None:
            return
        if depth >= MAX_VIEW_DEPTH:
            raise _Block(f"View '{_label(ident)}' is too deeply nested to verify.")
        try:
            found = list(sqlglot.parse_one(body_sql, dialect="duckdb").find_all(exp.Table))
        except Exception:
            raise _Block(f"View '{_label(ident)}' has a definition that cannot be verified.")
        saved = (ctx.catalog, ctx.schema)
        ctx.catalog, ctx.schema = ident[0], ident[1]
        try:
            inner = {_resolve_identifier(t, ctx) for t in found if isinstance(t.this, exp.Identifier)} - {None, ident}
            for i in inner:
                _guard_named_table(ctx.view_sql(*i), ctx, i, depth + 1)
        finally:
            ctx.catalog, ctx.schema = saved
        return
    if "/.metadata/remote_logs/" in m.group(1):
        return
    try:
        scan_pins.check_table(os.path.realpath(_warehouse_dir()) + m.group(1)[len(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse").rstrip("/")):]
                              if m.group(1).startswith(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse").rstrip("/") + "/") else m.group(1))
    except scan_pins.PinError as exc:
        raise _Block(str(exc))
    except OSError as exc:
        raise _Block(f"The table's files cannot be checked ({exc.strerror}).")


def _rewrite_function_ref(tbl: exp.Table, ctx: _Ctx, depth: int, stack) -> Set[Tuple[str, str, str]]:
    """Table functions and file scans: sandbox the path, then map it back to a table so masks/row filters still apply."""
    literal_name = _looks_like_path(tbl)
    fn_name = _function_name(tbl) if literal_name is None else "read_parquet" if literal_name.lower().endswith(".parquet") else "read_csv"
    governed = ctx.subject or ctx.row_subject
    if literal_name is None and not isinstance(tbl.this, exp.Identifier) and fn_name not in FILE_SCAN_FUNCS:
        if ctx.fence and not ctx.trusted:
            _fence_table_function(tbl.this, fn_name, ctx)
        if governed and not ctx.trusted and fn_name not in ALLOWED_TABLE_FUNCS:
            raise _Block(f"The table function '{fn_name}' is not available while governance policies apply to you.")
        if ctx.sandbox and not ctx.trusted and fn_name not in SANDBOX_TABLE_FUNCS:
            raise _Block(f"The table function '{fn_name}' is not available for your role.")
        return set()

    ctx.uses_file_scan = True
    if literal_name is not None:
        paths: Optional[List[str]] = [literal_name]
    else:
        arg = _first_arg(tbl.this)
        paths = _literal_paths(arg) if arg is not None else None
    if paths and fn_name == "delta_scan" and literal_name is None:
        # a checked copy of a bucket table's log (web/remote_logs.py; time travel scans it at a version) is that table: map it back to
        # the table's address, so it is governed as the table and read from a copy brought up to date below (_pin_scan)
        arg = _first_arg(tbl.this)
        for lit in (arg.expressions if isinstance(arg, exp.Array) else [arg]):
            url = remote_logs.url_of(lit.this) if isinstance(lit, exp.Literal) and lit.is_string else None
            if url:
                paths = [url if p == lit.this else p for p in paths]
                lit.set("this", url)
                ctx.changed = True
    if paths is None:
        if (ctx.sandbox or governed or ctx.fence) and not ctx.trusted:
            raise _Block(f"'{fn_name}' needs a literal file path; computed paths are not allowed for your role."
                         if not ctx.fence else f"Admins cannot use '{fn_name}' with a computed file path: write the path out.")
        return set()

    idents: Set[Tuple[str, str, str]] = set()
    for path in paths:
        if ctx.fence and not ctx.trusted:
            _fence_path(path, ctx)
        info = resolve_path(path, ctx.home_catalog)
        if info.kind == "metadata" and (ctx.sandbox or governed):
            raise _Block("Access to platform metadata files is not allowed.")
        if info.kind in ("outside", "remote-unknown", "warehouse-other") and (ctx.sandbox or governed) and not ctx.trusted:
            raise _Block(f"Reading '{path}' is not allowed: only warehouse tables, volumes and exports can be scanned.")
        if info.kind == "volume":
            _check_volume_path(path, ctx, "READ")
        if info.kind == "table" and info.identity:
            idents.add(info.identity)
    for ident in idents:
        _check_scan_access(ident, ctx)
    _pin_scan(tbl, fn_name, paths, ctx)
    if not idents:
        _show_own_filenames(tbl, fn_name, ctx)
        return set()
    if len(idents) > 1 and governed and not ctx.trusted:
        raise _Block("A single scan cannot mix files of several tables while governance policies apply.")

    ident = next(iter(idents))
    ctx.tables.add(_label(ident))
    cols = ctx.columns(*ident)
    if not cols:
        # Path looks like a table dir but the table is not registered: treat as sensitive only if it carries tags.
        if governed and tags.table_has_any_tags(*ident):
            raise _Block(f"Cannot verify the columns of '{_label(ident)}' for governance.")
        _show_own_filenames(tbl, fn_name, ctx)
        return set()
    specs = _masks_for(ident, ctx, ctx.principal)
    row_specs = _row_filters_for(ident, ctx, ctx.principal)
    _record_exempt_reads(ident, ctx, specs)
    _record_row_exempt_reads(ident, ctx, row_specs)
    if not specs and not row_specs:
        _show_own_filenames(tbl, fn_name, ctx)
        return set()
    if fn_name not in COLUMN_SCAN_FUNCS:
        labels = ", ".join(s.column for s in specs) or "row filters"
        raise _Block(f"'{fn_name}' cannot read files of '{_label(ident)}': it has masked columns or row filters ({labels}).")
    if specs:
        _record(ctx, ident, specs)
    if row_specs:
        _record_row(ctx, ident, row_specs)
    alias_node = tbl.args.get("alias")
    stripped = tbl.copy()
    stripped.set("alias", None)
    tbl.replace(_build_governed_subquery(stripped, specs, row_specs, alias_node, fn_name if literal_name is None else "scan"))
    return {ident}


# ----------------------------------------------------------------------------
# Statement handling
# ----------------------------------------------------------------------------

def _rewrite_query(root: exp.Expression, ctx: _Ctx, depth: int = 0, stack=()) -> Set[Tuple[str, str, str]]:
    """Rewrites every physical table scan inside a query expression (SELECT / set operation / CTE)."""
    masked_ids: Set[Tuple[str, str, str]] = set()
    refs: List[exp.Table] = []
    for scope in traverse_scope(root):
        for t in scope.tables:
            if not t.db and not t.catalog and isinstance(scope.sources.get(t.name), Scope):
                continue                                   # CTE or derived-table reference, not a physical table
            refs.append(t)
    ctx.prefetch([c for t in refs if isinstance(t.this, exp.Identifier) for c in _candidates(t, ctx)])
    unaliased: List[Tuple[str, str]] = []
    for t in refs:
        had_alias = t.args.get("alias") is not None
        ids = _rewrite_table_ref(t, ctx, depth, stack)
        masked_ids |= ids
        if ids and not had_alias and isinstance(t.this, exp.Identifier):
            unaliased.append((tags.norm(t.name), tags.norm(t.db)))
    # `hr.employees.email` -> `employees.email` now that the table is a subquery named `employees`
    for col in root.find_all(exp.Column):
        if (col.args.get("db") or col.args.get("catalog")) and any(tags.norm(col.table) == n for n, _ in unaliased):
            col.set("db", None)
            col.set("catalog", None)
    return masked_ids


def _forbidden_function(stmt: exp.Expression) -> Optional[str]:
    for fn in stmt.find_all(exp.Anonymous):
        name = fn.name.lower()
        if name.startswith("gov_"):
            return f"The function '{fn.name}' is reserved for the governance layer."
        if name in ("query", "query_table"):
            return f"'{fn.name}' executes SQL from a string and would bypass masking."
    return None


_ALLOWED_ROOTS_SUBJECT = (exp.Query, exp.Describe, exp.Show, exp.Use, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Alter,
                          exp.TruncateTable, exp.Transaction, exp.Commit, exp.Rollback, exp.Copy, exp.Summarize, exp.Pivot,
                          exp.Create, exp.Drop, exp.Set)
_CREATE_KINDS_OK = {"TABLE", "VIEW", "SCHEMA", "SEQUENCE", "INDEX", "TYPE"}
_DROP_KINDS_OK = {"TABLE", "VIEW", "SCHEMA", "SEQUENCE", "INDEX", "TYPE"}
_READ_ONLY_ROOTS = (exp.Update, exp.Delete, exp.Merge, exp.Copy, exp.Summarize, exp.Pivot)


def _gate_sandbox(stmt: exp.Expression, ctx: _Ctx) -> None:
    """Rules for every non-admin principal, with or without masking policies."""
    if not ctx.sandbox or ctx.trusted:
        return
    if isinstance(stmt, (exp.Create, exp.Drop)) and (stmt.args.get("kind") or "").upper() in ("MACRO", "FUNCTION"):
        target = stmt.this.sql(dialect="duckdb").lower() if stmt.this is not None else ""
        if "gov_" in target or target.startswith("memory."):
            raise _Block("The governance mask functions cannot be redefined or dropped.")
    if type(stmt).__name__ in _FORBIDDEN_ROOTS:
        raise _Block(f"{type(stmt).__name__.upper()} is not available for your role.")
    if isinstance(stmt, exp.Command):
        text = stmt.sql(dialect="duckdb")
        if _COMMAND_FORBIDDEN.match(text) or _UNVERIFIED_RISKY.search(text):
            raise _Block("This statement can read files or run SQL from strings and is not available for your role.")
    for fn in stmt.find_all(exp.Func):                        # a file function is only checked as a table: nowhere else
        if not isinstance(fn.parent, exp.Table) and (_func_name(fn) in FILE_SCAN_FUNCS):
            raise _Block(f"'{_func_name(fn)}' can only be used as a table.")
    if isinstance(stmt, exp.Copy):
        writes = _copy_writes(stmt)
        for lit in stmt.args.get("files") or []:
            if not (isinstance(lit, exp.Literal) and lit.is_string):
                raise _Block("COPY needs a literal file path.")
            info = resolve_path(lit.this, ctx.home_catalog)
            if info.kind not in (("volume", "exports") if writes else ("table", "volume", "exports")):
                raise _Block(f"COPY may only {'write to' if writes else 'read'} "
                             f"{'volumes and exports' if writes else 'warehouse tables, volumes and exports'}, not '{lit.this}'.")
            if info.kind == "volume":
                _check_volume_path(lit.this, ctx, "WRITE" if writes else "READ")
            elif info.kind == "table":
                _check_scan_access(info.identity, ctx)


_FENCE_READ_KINDS = ("table", "volume", "exports", "warehouse-other")
_FENCE_WRITE_KINDS = ("volume", "exports")
# DuckDB settings that move where files, extensions and secrets come from, or lift DuckDB's own limits
_FENCE_SETTINGS = re.compile(r"\b(home_directory|extension_directory|extension_directories|secret_directory|temp_directory|"
                             r"allowed_directories|allowed_paths|enable_external_access|allow_unsigned_extensions|"
                             r"allow_community_extensions|lock_configuration|custom_extension_repository|"
                             r"autoinstall_extension_repository)\b", re.IGNORECASE)
_FENCE_EXTENSION = re.compile(r"""^\s*(?:FORCE\s+)?(?:INSTALL|LOAD)\s+(?:"[A-Za-z_][A-Za-z0-9_]*"|'[A-Za-z_][A-Za-z0-9_]*'|[A-Za-z_][A-Za-z0-9_]*)\s*;?\s*$""",
                              re.IGNORECASE)
_FENCE_NO_PATH_PREFIXES = ("duckdb_", "pragma_")
# An Iceberg table's metadata names its files by absolute path, anywhere, and DuckDB follows them: nothing here checks or pins
# them (unlike a Delta log), so Iceberg is refused for admins too; GOVERNANCE_ADMIN_FILES=open is the only way back.
ICEBERG_ADMIN_REFUSAL = ("Admins cannot read Iceberg tables in SQL: their metadata names files anywhere, unchecked. "
                         "Convert the table to Delta, or read its Parquet files directly.")


def _fence_path(path: str, ctx: "_Ctx", write: bool = False) -> None:
    """An admin may name the warehouse's own files and remote storage; any other local path (keys, `.metadata`, /proc, the studio's
    code, a link out of the warehouse) is refused."""
    if _is_remote(path):
        return
    info = resolve_path(path, ctx.home_catalog)
    if info.kind not in (_FENCE_WRITE_KINDS if write else _FENCE_READ_KINDS):
        where = "outside volumes and exports" if write else "outside the warehouse"
        raise _Block(f"Admins cannot {'write' if write else 'read'} files {where} in SQL: '{path}'.")


def _looks_like_connection_string(text: str) -> bool:
    return "=" in text and not text.lstrip().startswith(("/", ".", "~", "file:"))


def _fence_table_function(fn: exp.Expression, fn_name: str, ctx: "_Ctx") -> None:
    """Table functions that are no file scan (sqlite_scan, glob, parquet_schema, postgres_scan, ...): their first argument is a file
    or a connection string; a file must pass the fence, a computed one is refused."""
    if fn_name in SANDBOX_TABLE_FUNCS or fn_name.startswith(_FENCE_NO_PATH_PREFIXES):
        return
    if fn_name.startswith("iceberg"):
        raise _Block(ICEBERG_ADMIN_REFUSAL)
    arg = _first_arg(fn)
    if arg is None:
        return
    paths = _literal_paths(arg)
    if paths is None:
        raise _Block(f"Admins cannot use '{fn_name}' with a computed argument: write the file or connection out.")
    for p in paths:
        if not _looks_like_connection_string(p):
            _fence_path(p, ctx)
            if fn_name != "glob" and not _is_remote(p) and not fn_name.startswith("iceberg"):      # glob only lists names
                _pin_path(p, ctx)
    for lit in arg.expressions if isinstance(arg, exp.Array) else [arg]:
        _set_literal(lit, ctx.pins)


def _gate_admin_fence(stmt: exp.Expression, ctx: "_Ctx") -> None:
    """Statements of a fenced admin: files only inside the warehouse (see _fence_path), no extension from a path or another
    repository, no setting that moves DuckDB's directories or limits, no persistent secret (written into the studio's home)."""
    if not ctx.fence or ctx.trusted:
        return
    text = stmt.sql(dialect="duckdb")
    head = text.lstrip().split(None, 1)[0].upper() if text.strip() else ""
    for fn in stmt.find_all(exp.Func):
        name = (fn.name if isinstance(fn, exp.Anonymous) else fn.sql_name()).lower()
        if name == "getenv":
            raise _Block("Admins cannot read the server's environment in SQL (getenv).")
    if isinstance(stmt, (exp.Set, exp.Pragma)) or head in ("SET", "RESET", "PRAGMA"):
        if _FENCE_SETTINGS.search(text):
            raise _Block("Admins cannot change where DuckDB reads files, extensions or secrets, or lift its limits, in SQL.")
        return
    if isinstance(stmt, exp.Install) or head in ("INSTALL", "LOAD", "FORCE"):
        if not _FENCE_EXTENSION.match(text):
            raise _Block("Admins cannot install or load an extension from a path or another repository in SQL: name a DuckDB extension.")
        return
    if isinstance(stmt, exp.Command) and re.match(r"\s*CREATE\s+(OR\s+REPLACE\s+)?PERSISTENT\s+SECRET\b", text, re.IGNORECASE):
        raise _Block("Admins cannot create a persistent secret in SQL (it would be written into the server's home folder); "
                     "use CREATE SECRET for this session, or a storage mount.")
    if isinstance(stmt, exp.Attach):
        target = stmt.this.this if isinstance(stmt.this, exp.Alias) else stmt.this
        if not (isinstance(target, exp.Literal) and target.is_string):
            raise _Block("Admins cannot ATTACH a computed database: write it out.")
        if re.search(r"\bTYPE\s+'?ICEBERG\b", text, re.IGNORECASE):
            raise _Block(ICEBERG_ADMIN_REFUSAL)
        if re.search(r"\bTYPE\s+'?DELTA\b", text, re.IGNORECASE) or target.this.strip().lower().startswith("delta:"):
            raise _Block("ATTACH of a Delta table is not available (its log would be read unchecked): use delta_scan('...') or a storage mount.")
        if target.this != ":memory:" and not _looks_like_connection_string(target.this):
            _fence_path(target.this, ctx)
        return
    if isinstance(stmt, exp.Copy):
        writes = _copy_writes(stmt)
        for lit in stmt.args.get("files") or []:
            if not (isinstance(lit, exp.Literal) and lit.is_string):
                raise _Block("Admins cannot COPY to or from a computed file: write the path out.")
            _fence_path(lit.this, ctx, write=writes)
        return
    if isinstance(stmt, exp.Command):
        for lit in re.findall(r"'((?:[^']|'')*)'", text):
            if not _looks_like_connection_string(lit) and (lit.startswith(("/", "./", "../", "~", "file:")) or _FILE_EXT.search(lit)):
                _fence_path(lit.replace("''", "'"), ctx, write=head == "EXPORT")


def _func_name(fn: exp.Expression) -> str:
    if isinstance(fn, exp.Anonymous):
        return fn.name.lower()
    return {"ReadParquet": "read_parquet", "ReadCSV": "read_csv"}.get(type(fn).__name__, "")


# Statements that open databases, load code, keep credentials or run text later: never for a non-admin.
_FORBIDDEN_ROOTS = {"Attach", "Detach", "Install", "Export", "Execute", "Prepare", "LoadData"}
_COMMAND_FORBIDDEN = re.compile(r"\s*(ATTACH|DETACH|(FORCE\s+)?INSTALL|LOAD|EXPORT|IMPORT|PREPARE|EXECUTE|CALL|COPY|"
                                r"(CREATE|DROP|ALTER)\s+.*\bSECRET|UPDATE\s+EXTENSIONS)\b", re.IGNORECASE | re.DOTALL)
# SQL that could not be analysed: refused when it contains anything that can reach a file (any call that scans, a path, a file name).
_UNVERIFIED_RISKY = re.compile(r"\b(query|query_table|glob|getenv|sniff_\w+|read_\w+|parquet_\w+|iceberg_\w+|\w+_scan|\w+_attach|\w+_query)\s*\(|\.metadata|"
                               r"\b(attach|copy|install|load|export|import|prepare|execute|secret)\b|"
                               r"'[^']*[/\\][^']*'|\"[^\"]*/[^\"]*\"|"
                               r"\.(parquet|csv|tsv|json|jsonl|ndjson|txt|gz|zst|db|duckdb|sqlite)['\"]", re.IGNORECASE)


def _gate_statement(stmt: exp.Expression, ctx: _Ctx) -> None:
    """Default-deny statement allowlist for principals subject to masking or row filtering."""
    _gate_sandbox(stmt, ctx)
    _gate_admin_fence(stmt, ctx)
    if not (ctx.subject or ctx.row_subject) or ctx.trusted:
        return
    kind = (stmt.args.get("kind") or "").upper() if isinstance(stmt, (exp.Create, exp.Drop, exp.Alter)) else ""
    if isinstance(stmt, exp.Command):
        raise _Block("This statement type is not available while governance policies apply to you.")
    if not isinstance(stmt, _ALLOWED_ROOTS_SUBJECT):
        raise _Block(f"'{type(stmt).__name__.upper()}' statements are not available while governance policies apply to you.")
    if isinstance(stmt, exp.Create) and kind not in _CREATE_KINDS_OK:
        raise _Block(f"CREATE {kind or 'this object'} is not available while governance policies apply to you "
                     "(masks and row filters are defined by governance and cannot be redefined).")
    if isinstance(stmt, exp.Drop) and kind not in _DROP_KINDS_OK:
        raise _Block(f"DROP {kind or 'this object'} is not available while governance policies apply to you.")
    if isinstance(stmt, exp.Set):
        text = stmt.sql(dialect="duckdb").lower()
        if not re.match(r"^set\s+(local\s+|session\s+)?(search_path|schema)\b", text):
            raise _Block("Changing engine settings is not available while governance policies apply to you.")
    if isinstance(stmt, exp.Copy) and _copy_writes(stmt):
        raise _Block("COPY ... TO is not available while governance policies apply to you; use the export feature instead.")


def _pin_copy(stmt: exp.Copy, ctx: _Ctx) -> None:
    """COPY's own files, after the gates: FROM reads pins, TO writes into a pin folder that finish_outputs() moves into place."""
    if not _pins_apply(ctx):
        return
    for lit in stmt.args.get("files") or []:
        if not (isinstance(lit, exp.Literal) and lit.is_string) or _is_remote(lit.this):
            continue
        if _copy_writes(stmt):
            options = tuple(str(p.this.name if hasattr(p.this, "name") else p.this) for p in stmt.args.get("params") or [])
            try:
                out = scan_pins.plan_output(lit.this, ["/tmp/uploads"] + _extra_allowed_paths(), options)
            except scan_pins.PinError as exc:
                raise _Block(str(exc))
            ctx.outputs.append(out)
            ctx.out_pins[lit.this] = out.path
            _set_literal(lit, ctx.out_pins)
        else:
            _pin_path(lit.this, ctx)
            _set_literal(lit, ctx.pins)


def _copy_writes(stmt: exp.Copy) -> bool:
    return not stmt.args.get("kind")          # sqlglot: kind=True means COPY ... FROM (import); falsy means TO


def _apply_use(stmt: exp.Use, ctx: _Ctx) -> None:
    """Tracks `USE db.schema` / `USE schema` so later unqualified names resolve the way DuckDB will resolve them."""
    target = stmt.this
    if target is None:
        return
    parts: List[str] = []
    kind = stmt.args.get("kind")
    kind_name = tags.norm(getattr(kind, "name", "") or "")
    if kind_name and kind_name not in ("database", "schema", "catalog"):
        parts.append(kind_name)             # `USE warehouse.hr` parses as USE WAREHOUSE hr: the "kind" is the catalog
    if isinstance(target, exp.Table):
        for piece in (target.args.get("catalog"), target.args.get("db"), target.this):
            if piece is not None:
                parts.append(tags.norm(getattr(piece, "name", str(piece))))
    else:
        parts.append(tags.norm(getattr(target, "name", str(target))))
    if kind_name == "schema" and len(parts) == 1:
        ctx.schema = parts[0]
        text = f"USE {_quote(parts[0])}"
    elif len(parts) >= 2:
        ctx.catalog, ctx.schema = parts[-2], parts[-1]
        text = f"USE {_quote(parts[-2])}.{_quote(parts[-1])}"
    elif len(parts) == 1:
        text = f"USE {_quote(parts[0])}"
        if catalog_meta.catalog_exists(ctx.con, parts[0]):
            ctx.catalog, ctx.schema = parts[0], "main"
        else:
            ctx.schema = parts[0]
    else:
        return
    ctx.use_texts[id(stmt)] = text


def _query_targets(stmt: exp.Expression) -> List[exp.Expression]:
    """Query expressions inside a statement that we can scope-analyse."""
    if isinstance(stmt, exp.Query):
        return [stmt]
    if isinstance(stmt, (exp.Create, exp.Insert)) and isinstance(stmt.args.get("expression"), exp.Query):
        return [stmt.args["expression"]]
    if isinstance(stmt, exp.Describe) and isinstance(stmt.this, exp.Query):
        return [stmt.this]
    return []


def _referenced_masked(stmt: exp.Expression, ctx: _Ctx) -> List[MaskedColumn]:
    """For statements we do not rewrite: which masked columns would they touch? (over-approximation via find_all)"""
    found: List[MaskedColumn] = []
    for t in stmt.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            continue
        ident = _resolve_identifier(t, ctx)
        if ident is None:
            continue
        for s in _masks_for(ident, ctx, ctx.principal):
            found.append(MaskedColumn(_label(ident), s.column, s.policy_id, s.policy_name, s.mask_type))
    return found


def _referenced_row_filtered(stmt: exp.Expression, ctx: _Ctx) -> List[RowFilterApplied]:
    """For statements we do not rewrite: which row-filtered tables would they touch? (over-approximation via find_all)"""
    found: List[RowFilterApplied] = []
    for t in stmt.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            continue
        ident = _resolve_identifier(t, ctx)
        if ident is None:
            continue
        for s in _row_filters_for(ident, ctx, ctx.principal):
            found.append(RowFilterApplied(_label(ident), s.policy_id, s.policy_name, s.filter_column, _predicate_digest(s.predicate)))
    return found


def _rewrite_statement(stmt: exp.Expression, ctx: _Ctx) -> exp.Expression:
    if isinstance(stmt, exp.Use):
        _apply_use(stmt, ctx)
        return stmt
    bad = _forbidden_function(stmt)
    if bad and (ctx.subject or ctx.row_subject or ctx.sandbox or ctx.fence) and not ctx.trusted:
        if ctx.fence and not (ctx.subject or ctx.row_subject) and "string" in bad:
            raise _Block("Admins cannot run SQL from a string in SQL (query, query_table): write the query out.")
        raise _Block(bad)
    _gate_statement(stmt, ctx)
    if isinstance(stmt, exp.Create) and (stmt.args.get("kind") or "").upper() in ("VIEW", "MACRO", "FUNCTION") and _pins_apply(ctx):
        for t in stmt.find_all(exp.Table):
            if t is not stmt.this and (_looks_like_path(t) and _resolve_identifier(t, ctx) is None if isinstance(t.this, exp.Identifier)
                                       else _function_name(t) in FILE_SCAN_FUNCS):
                raise _Block("A view or macro over files is not allowed: the files would be read unchecked later. Create a table from them instead.")
    if isinstance(stmt, (exp.Insert, exp.Update, exp.Delete, exp.Merge)) and not ctx.trusted:
        target = stmt.this if isinstance(stmt.this, exp.Table) else stmt.this.find(exp.Table) if stmt.this is not None else None
        ident = _resolve_identifier(target, ctx) if target is not None and isinstance(target.this, exp.Identifier) else None
        if ident:
            _guard_named_table(ctx.view_sql(*ident), ctx, ident)     # a rewrite would copy the files its log names into the table
    if isinstance(stmt, exp.Copy):
        _pin_copy(stmt, ctx)

    targets = _query_targets(stmt)
    if targets:
        for q in targets:
            _rewrite_query(q, ctx)
        # CREATE VIEW over governed data would persist masked/unfiltered SQL that depends on internal functions
        if isinstance(stmt, exp.Create) and (stmt.args.get("kind") or "").upper() == "VIEW" and (ctx.masked or ctx.row_filtered):
            raise _Block("Views over masked or row-filtered data cannot be created while governance policies apply to you.")
        return stmt

    # Statements without a rewritable query: refuse when they reach masked or row-filtered tables.
    if isinstance(stmt, exp.Describe):
        return stmt
    not_scoped = isinstance(stmt, (exp.Show, exp.Transaction, exp.Commit, exp.Rollback))
    touched_masked = _referenced_masked(stmt, ctx) if (ctx.subject and not not_scoped) else []
    touched_rows = _referenced_row_filtered(stmt, ctx) if (ctx.row_subject and not not_scoped) else []
    if (touched_masked or touched_rows) and isinstance(stmt, _READ_ONLY_ROOTS + (exp.Create, exp.Alter, exp.Drop, exp.TruncateTable)):
        parts = []
        if touched_masked:
            parts.append(f"columns masked for you ({', '.join(sorted({f'{m.table}.{m.column}' for m in touched_masked})[:6])})")
        if touched_rows:
            parts.append(f"row filters that apply to you ({', '.join(sorted({m.table for m in touched_rows})[:6])})")
        raise _Block(f"{type(stmt).__name__.upper()} cannot be used on tables with {'; '.join(parts)}.")
    # file scans inside non-query statements (e.g. COPY (SELECT ... FROM read_parquet(...))) still need sandboxing
    for t in stmt.find_all(exp.Table):
        if t.this is None:                  # a schema name (CREATE / DROP SCHEMA c.s): no table, no file
            continue
        if not isinstance(t.this, exp.Identifier) or _looks_like_path(t):
            _rewrite_function_ref(t, ctx, 0, ())
    return stmt


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------

_PARSE_CACHE: "OrderedDict[str, List[exp.Expression]]" = OrderedDict()
_PARSE_CACHE_MAX = 256
_TEMPLATE_CACHE: "OrderedDict[str, exp.Expression]" = OrderedDict()


def _splice_pins(sql: str, pins: Dict[str, str]) -> Optional[str]:
    """The user's own text with each pinned path's literal replaced (the rest of the statement stays as written); None when a path
    is not found as a plain literal."""
    out, last, found = [], 0, set()
    for t in sqlglot.tokenize(sql, dialect="duckdb"):
        if t.text in pins and sql[t.start] in "'\"" and sql[t.end] == sql[t.start]:
            q = sql[t.start]
            out.append(sql[last:t.start] + q + pins[t.text].replace(q, q + q) + q)
            last = t.end + 1
            found.add(t.text)
    return "".join(out) + sql[last:] if found == set(pins) else None


def _cache_get(cache: "OrderedDict", key: str):
    hit = cache.get(key)
    if hit is not None:
        cache.move_to_end(key)
    return hit


def _cache_put(cache: "OrderedDict", key: str, value, limit: int = _PARSE_CACHE_MAX) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _split_statements(sql: str) -> List[exp.Expression]:
    """Parses (with an LRU cache: dashboards repeat the same SQL); callers get private copies to mutate."""
    hit = _cache_get(_PARSE_CACHE, sql)
    if hit is None:
        hit = [p for p in sqlglot.parse(sql, dialect="duckdb") if p is not None]
        _cache_put(_PARSE_CACHE, sql, hit)
    return [p.copy() for p in hit]


def _subject_to_policies(principal: Principal) -> bool:
    """True when at least one enabled masking policy applies to this principal (i.e. is not exempt)."""
    return any(not policies.is_exempt(p, principal) for p in policies.enabled_policies())


def _subject_to_row_policies(principal: Principal) -> bool:
    """True when at least one enabled row filter policy applies to this principal (i.e. is not exempt)."""
    return any(not policies.is_exempt(p, principal) for p in row_filters.enabled_row_policies())


def rewrite_for_principal(sql: str, principal: Principal, con, *, default_catalog: Optional[str] = None,
                          default_schema: Optional[str] = None, trusted: bool = False) -> RewriteResult:
    """
    Returns the SQL to execute for `principal`, or a `blocked` reason. `con` is a DuckDB connection/cursor used only for
    metadata lookups (current catalog/schema, columns, view definitions).
    """
    result = RewriteResult(sql=sql, original_sql=sql)
    if not trusted and re.search(r"ai_query_llm", sql or "", re.IGNORECASE):
        # the target of the SQL editor's ai_query rewrite (web/ai_sql.py), reached only through it: for everyone, admins included
        result.blocked = "ai_query_llm is reserved for ai_query; it cannot be called directly"
        return result
    if enforcement_mode() == "off" or principal.is_system:
        return result
    sandbox = principal.role != "admin"
    fence = not sandbox and not trusted and admin_files_fenced()
    tagged_data = tags.has_any_tags()
    # With no tags anywhere nothing can be masked or filtered: skip every catalog lookup (governance functions stay
    # protected via sandbox rules regardless).
    subject = tagged_data and _subject_to_policies(principal)
    row_subject = tagged_data and _subject_to_row_policies(principal)
    audit_exempt = tagged_data and bool(policies.enabled_policies())
    row_audit_exempt = tagged_data and bool(row_filters.enabled_row_policies())
    if not (sandbox or fence or subject or row_subject or audit_exempt or row_audit_exempt):
        return result

    if (sandbox or fence or subject or row_subject) and ".metadata" in remote_logs.without_copies(sql).lower() and not trusted:
        result.blocked = "Access to platform metadata files is not allowed."
        return result

    explain_prefix = ""
    body = sql
    m = _EXPLAIN.match(sql)
    if m:
        explain_prefix, body = m.group(1) + " ", m.group(2)

    try:
        statements = _split_statements(body)
    except Exception as exc:
        return _on_parse_failure(sql, body, principal, subject, row_subject, sandbox or fence, result, exc)

    ctx = _Ctx(con, principal, subject, row_subject, sandbox, default_catalog, default_schema, trusted)
    ctx.fence = fence
    try:
        rewritten = [_rewrite_statement(s, ctx) for s in statements]
    except _Block as blocked:
        for out in ctx.outputs:
            out.discard()
        result.blocked = str(blocked)
        result.tables = sorted(ctx.tables)
        return result
    except Exception as exc:                                   # any bug in the rewriter must fail closed for subjects
        logger.exception("Governance rewrite failed")
        for out in ctx.outputs:
            out.discard()
        if subject or row_subject:
            result.blocked = f"The query could not be verified for governance ({type(exc).__name__}); it was not run."
        elif (sandbox or fence) and not trusted and (ctx.uses_file_scan or ctx.pins or ctx.out_pins or _UNVERIFIED_RISKY.search(sql)):
            result.blocked = _UNVERIFIED_MESSAGE
        return result

    result.tables = sorted(ctx.tables)
    result.masked = ctx.masked
    result.exempt_reads = ctx.exempt_reads
    result.row_filtered = ctx.row_filtered
    result.row_filter_exempt_reads = ctx.row_filter_exempt_reads
    if ctx.changed:
        result.changed = True
        result.sql = explain_prefix + "; ".join(ctx.use_texts.get(id(s)) or s.sql(dialect="duckdb") for s in rewritten)
    elif ctx.pins or ctx.out_pins:
        # (a path that is both read and written cannot be told apart in the text: the statement is written out from its tree)
        spliced = _splice_pins(body, {**ctx.pins, **ctx.out_pins}) if not set(ctx.pins) & set(ctx.out_pins) else None
        result.changed = True
        result.sql = explain_prefix + (spliced if spliced is not None else
                                       "; ".join(ctx.use_texts.get(id(s)) or s.sql(dialect="duckdb") for s in rewritten))
    result.outputs = ctx.outputs
    return result


def _on_parse_failure(sql: str, body: str, principal: Principal, subject: bool, row_subject: bool, sandbox: bool,
                      result: RewriteResult, exc: Exception) -> RewriteResult:
    """Unparseable SQL: refuse when it might touch protected data, otherwise let the engine report the error."""
    lowered = body.lower()
    if (sandbox or subject or row_subject) and ".metadata" in lowered:
        result.blocked = "Access to platform metadata files is not allowed."
    elif (subject or row_subject) and _text_mentions_sensitive(lowered):
        result.blocked = ("The query uses syntax that cannot be verified for governance and mentions tagged data; "
                          "it was not run. Rephrase it using standard SQL.")
    elif sandbox and _UNVERIFIED_RISKY.search(body):
        result.blocked = _UNVERIFIED_MESSAGE
    return result


_UNVERIFIED_MESSAGE = ("The query could not be checked and may reach files; it was not run. Rephrase it using standard SQL.")


def _text_mentions_sensitive(lowered_sql: str) -> bool:
    idx = tags.get_index()
    if idx["catalogs"] or idx["schemas"]:
        return True
    names = {t[2] for t in idx["tables"]} | {t[2] for t in idx["columns"]}
    return any(re.search(rf"\b{re.escape(n)}\b", lowered_sql) for n in names if n) or "delta_scan" in lowered_sql \
        or "read_parquet" in lowered_sql


# ----------------------------------------------------------------------------
# Auditing
# ----------------------------------------------------------------------------

def record_outcome(result: RewriteResult, principal: Principal, *, client: str = "sql") -> None:
    """Writes one aggregated audit row per query that was masked, filtered, blocked, or read raw by an exempt principal."""
    if not (result.masked or result.blocked or result.exempt_reads or result.row_filtered or result.row_filter_exempt_reads):
        return
    from web.secrets_store import studio_data_readonly
    if studio_data_readonly():              # the supplier portal has no governance_audit to write; what suppliers do is in portal_audit (outbox)
        return
    digest = hashlib.sha1(result.original_sql.encode("utf-8", "ignore")).hexdigest()[:12]
    try:
        conn = store.get_db()
        try:
            if result.blocked:
                store.write_audit(conn, principal.username, "QUERY_BLOCKED", None,
                                  {"reason": result.blocked, "query": digest, "client": client, "role": principal.role})
            if result.masked:
                store.write_audit(conn, principal.username, "MASK_APPLIED", None, {
                    "tables": result.masked_tables, "columns": sorted({f"{m.table}.{m.column}" for m in result.masked}),
                    "policies": sorted({m.policy_name for m in result.masked}), "query": digest, "client": client,
                    "role": principal.role})
            if result.exempt_reads:
                store.write_audit(conn, principal.username, "EXEMPT_READ", None, {
                    "columns": sorted({f"{m.table}.{m.column}" for m in result.exempt_reads}),
                    "policies": sorted({m.policy_name for m in result.exempt_reads}), "query": digest, "client": client,
                    "role": principal.role})
            if result.row_filtered:
                store.write_audit(conn, principal.username, "ROW_FILTER_APPLIED", None, {
                    "tables": result.row_filtered_tables, "policies": sorted({m.policy_name for m in result.row_filtered}),
                    "query": digest, "client": client, "role": principal.role})
            if result.row_filter_exempt_reads:
                store.write_audit(conn, principal.username, "ROW_FILTER_EXEMPT_READ", None, {
                    "tables": sorted({m.table for m in result.row_filter_exempt_reads}),
                    "policies": sorted({m.policy_name for m in result.row_filter_exempt_reads}), "query": digest,
                    "client": client, "role": principal.role})
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning(f"Could not write governance audit row: {exc}")


def govern(sql: str, principal: Principal, con, *, default_catalog: Optional[str] = None,
           default_schema: Optional[str] = None, client: str = "sql", trusted: bool = False) -> RewriteResult:
    """
    The call every egress path makes: rewrite + audit + mode handling.
    In `audit` mode nothing is changed or blocked; what would have happened is recorded and the original SQL returned.
    """
    from web import metric_views, time_travel_sql, vector_search_sql
    try:
        # SELECT <dimensions>, MEASURE(m) FROM <metric view> -> the plain aggregate query over its source tables (web/metric_views.py),
        # governed below like the same query written by hand; read rights on every source are checked in the expansion itself
        sql = metric_views.expand(sql, principal, con)
    except metric_views.MetricViewError as exc:
        return RewriteResult(sql=sql, original_sql=sql, blocked=str(exc), blocked_by_policy=False)
    if vector_search_sql.mentions(sql):
        # vector_search(...) -> a plain read of the table limited to the caller's best-matching rows (web/vector_search_sql.py);
        # only the SQL editor and Ask Data's lookup, every other path refuses it
        try:
            sql = vector_search_sql.expand(sql, principal, client)
        except vector_search_sql.VectorSearchError as exc:
            return RewriteResult(sql=sql, original_sql=sql, blocked=str(exc), blocked_by_policy=False)
    try:
        # `t VERSION AS OF n` -> delta_scan(<t's folder>, version => n): governed below like any scan of t's files
        sql = time_travel_sql.expand(sql, con, default_catalog or "warehouse")
    except time_travel_sql.TimeTravelError as exc:
        return RewriteResult(sql=sql, original_sql=sql, blocked=str(exc), blocked_by_policy=False)
    result = rewrite_for_principal(sql, principal, con, default_catalog=default_catalog, default_schema=default_schema,
                                   trusted=trusted)
    record_outcome(result, principal, client=client)
    if enforcement_mode() == "audit":
        result.discard_outputs()
        result.sql, result.blocked, result.changed = sql, None, False
    return result


def masked_relation(catalog: str, schema_name: str, table_name: str, principal: Principal, con) -> str:
    """
    A FROM-clause fragment for endpoints that address a table by name (previews, exports). Returns
    `catalog.schema.table` when nothing is masked, else the masked subquery text. Raises GovernanceBlocked on refusal.
    """
    ident_sql = ".".join(_quote(p) for p in (catalog, schema_name, table_name))
    res = govern(f"SELECT * FROM {ident_sql}", principal, con, client="table-reference", trusted=True)
    if res.blocked:
        raise GovernanceBlocked(res.blocked)
    if not res.changed:
        return ident_sql
    tree = sqlglot.parse_one(res.sql, dialect="duckdb")
    sub = tree.find(exp.Subquery)
    return sub.sql(dialect="duckdb") if sub is not None else ident_sql
