"""Metric views (design: docs/superpowers/specs/2026-12-31-metric-views-design.md).

A metric view defines a number once: a source (one table, or a table plus many-to-one joins), measures (one aggregate expression each, or
a ratio of two), dimensions (columns or expressions, date grains) and an optional fixed filter. It lives in `semantics.db` (table
`metric_views`) under a name `catalog.schema.name`, and is queried with
    SELECT region, MEASURE(revenue) FROM warehouse.sales.revenue_metrics WHERE ... GROUP BY ALL
`expand()` turns such a query block into the plain aggregate query at the top of `enforce.govern`, so every grant, mask and row filter
applies to it exactly as to the same query written by hand; it checks READ on every source table itself, because the catalog fence of the
callers only saw the metric view's own name. Someone who cannot read every source table is told the metric view does not exist.
No DuckDB here except metadata reads (columns of the sources) on the caller's cursor."""
import json
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.metric_views")

MAX_ITEMS = 50
GRAINS = ("day", "week", "month", "quarter", "year")
OK_JOIN_KINDS = ("many_to_one", "one_to_one")
_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_DATE_TYPES = re.compile(r"^(DATE|TIMESTAMP.*)$", re.I)
_BAD_FUNCS = ("read_", "delta_", "iceberg_", "parquet_", "duckdb_", "pragma_", "glob", "query", "table_changes", "getenv", "ai_",
              "predict", "vector_search", "measure", "getvariable", "sniff_", "which_secret")
_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {"sig": None, "views": {}}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_views (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '', source TEXT NOT NULL,
    joins TEXT NOT NULL DEFAULT '[]', filter TEXT NOT NULL DEFAULT '', measures TEXT NOT NULL DEFAULT '[]',
    dimensions TEXT NOT NULL DEFAULT '[]', updated_by TEXT, updated_at TEXT);
"""


class MetricViewError(ValueError):
    """A refused definition or query: the text is safe to show the user."""


def _db_path() -> str:
    return os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), ".metadata", "semantics.db")


def _conn():
    """semantics.db, opened here without importing web.semantics: governance calls this module for every statement, and
    web.semantics imports web.auth (which refuses to load in a process without an admin account)."""
    import sqlite3
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    return c


def _split(ref: str) -> Tuple[str, str, str]:
    c, s, t = ref.split(".")
    return c, s, t


def _sem():
    from web import semantics
    return semantics


def init_metric_views_db() -> None:
    _conn().close()


# ---------------------------------------------------------------- reading the store

def _row(r) -> Dict[str, Any]:
    return {"id": r["id"], "name": r["ref"], "description": r["description"], "source": r["source"],
            "joins": json.loads(r["joins"] or "[]"), "filter": r["filter"], "measures": json.loads(r["measures"] or "[]"),
            "dimensions": json.loads(r["dimensions"] or "[]"), "updated_by": r["updated_by"], "updated_at": r["updated_at"]}


def _sig():
    try:
        st = os.stat(_db_path())
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def all_views() -> Dict[str, Dict[str, Any]]:
    """Every metric view by name, reloaded only when semantics.db changed (every governed statement asks)."""
    sig = _sig()
    if sig is None:
        return {}
    with _LOCK:
        if _CACHE["sig"] == sig:
            return _CACHE["views"]
    c = _conn()
    try:
        views = {r["ref"]: _row(r) for r in c.execute("SELECT * FROM metric_views").fetchall()}
    finally:
        c.close()
    with _LOCK:
        _CACHE.update(sig=_sig(), views=views)
    return views


def tables_of(view: Dict[str, Any]) -> List[str]:
    return [view["source"]] + [j["right_table"] for j in view["joins"]]


def visible_for(user: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The metric views `user` may see: every table they read is readable for them."""
    from web.permissions import table_reader
    can_read = table_reader(user)
    return [v for _, v in sorted(all_views().items())
            if all(can_read(*_split(t)) for t in tables_of(v))]


# ---------------------------------------------------------------- checking a definition

def _alias(ref: str) -> str:
    return ref.split(".")[2]


def _columns(con, ref: str) -> Dict[str, str]:
    from web.governance import catalog_meta
    return {c["column"].lower(): str(c["type"]) for c in catalog_meta.list_columns(con, *_split(ref))}


def _parse_expr(text: str, what: str):
    import sqlglot
    from sqlglot import exp
    text = _sem().clean_text(text, 2000, what, required=True)
    try:
        node = sqlglot.parse_one(text, read="duckdb")
    except Exception as exc:
        raise MetricViewError(f"{what} could not be read: {str(exc).splitlines()[0][:160]}")
    stars = [st for st in node.find_all(exp.Star) if not isinstance(st.parent, exp.Count)] if node is not None else []
    if node is None or isinstance(node, (exp.Query, exp.Command)) or node.find(exp.Select, exp.Subquery, exp.Table, exp.Window) or stars:
        raise MetricViewError(f"{what} must be one expression over columns, without a subquery, a table, a window or * (count(*) is fine)")
    for f in node.find_all(exp.Func):
        name = (f.name if isinstance(f, exp.Anonymous) else f.sql_name() or "").lower()
        if name.startswith(_BAD_FUNCS):
            raise MetricViewError(f"{what} may not call {name}()")
    return node


def _qualify(node, tables: Dict[str, Dict[str, str]], source_alias: str, what: str):
    """Checks every column against the tables (bare = the source) and writes each with its table, so a joined table with a column of
    the same name can never make it ambiguous."""
    from sqlglot import exp
    for col in list(node.find_all(exp.Column)):
        table = (col.table or source_alias).lower()
        if table not in tables:
            raise MetricViewError(f"{what}: {col.table} is not the source or a joined table")
        if col.name.lower() not in tables[table]:
            raise MetricViewError(f"{what}: column {col.name} does not exist in {table}")
        col.set("table", exp.to_identifier(table))
        col.set("db", None)
        col.set("catalog", None)
    return node


def _clean_name(value: Any, what: str) -> str:
    s = str(value or "").strip().lower()
    if not _NAME.match(s):
        raise MetricViewError(f"{what} must be a lower-case name ([a-z_][a-z0-9_]*)")
    return s


def clean(user: Dict[str, Any], con, data: Dict[str, Any], view_id: Optional[int] = None) -> Dict[str, Any]:
    semantics = _sem()
    """The checked definition (expressions as sqlglot writes them back, columns qualified), or MetricViewError / Forbidden."""
    from sqlglot import exp
    from web.governance import catalog_meta
    ref = semantics.table_ref(data.get("name"))
    source = semantics.table_ref(data.get("source"))
    description = semantics.clean_text(data.get("description"), semantics.MAX_DESCRIPTION, "the description")
    tables: Dict[str, Dict[str, str]] = {}
    refs = [source]
    semantics._must_exist(con, [source])
    tables[_alias(source)] = _columns(con, source)
    joins = []
    raw_joins = data.get("joins") or []
    if not isinstance(raw_joins, list) or len(raw_joins) > 10:
        raise MetricViewError("joins must be a list of at most 10")
    for j in raw_joins:
        if not isinstance(j, dict):
            raise MetricViewError("each join names left_table, left_column, right_table, right_column and kind")
        left, right = semantics.table_ref(j.get("left_table")), semantics.table_ref(j.get("right_table"))
        kind = str(j.get("kind") or "many_to_one")
        if kind not in OK_JOIN_KINDS:
            raise MetricViewError("only many-to-one and one-to-one joins: a one-to-many or many-to-many join would count rows twice")
        if left not in refs:
            raise MetricViewError(f"join from {left}: it is not the source or an already joined table")
        if right in refs or _alias(right) in tables:
            raise MetricViewError(f"{right} is joined twice, or has the same table name as another table of the view")
        semantics._must_exist(con, [right])
        lcol, rcol = semantics._ident(j.get("left_column"), "the left column"), semantics._ident(j.get("right_column"), "the right column")
        tables[_alias(right)] = _columns(con, right)
        if lcol not in tables[_alias(left)] or rcol not in tables[_alias(right)]:
            raise MetricViewError(f"join {left}.{lcol} = {right}.{rcol}: a column does not exist")
        refs.append(right)
        joins.append({"left_table": left, "left_column": lcol, "right_table": right, "right_column": rcol, "kind": kind})
    semantics._must_manage(user, [ref] + refs)
    src_alias = _alias(source)

    filt = ""
    if str(data.get("filter") or "").strip():
        node = _parse_expr(data.get("filter"), "the filter")
        if node.find(exp.AggFunc):
            raise MetricViewError("the filter may not aggregate")
        filt = _qualify(node, tables, src_alias, "the filter").sql(dialect="duckdb")

    names: set = set()

    def new_name(value, what):
        n = _clean_name(value, what)
        if n in names:
            raise MetricViewError(f"the name {n} is used twice (measures and dimensions share one set of names)")
        names.add(n)
        return n

    raw_m = data.get("measures") or []
    if not isinstance(raw_m, list) or not raw_m or len(raw_m) > MAX_ITEMS:
        raise MetricViewError(f"a metric view needs 1 to {MAX_ITEMS} measures")
    measures, ratios = [], []
    for m in raw_m:
        if not isinstance(m, dict):
            raise MetricViewError("each measure is an object with name and expr (or ratio)")
        name = new_name(m.get("name"), "a measure's name")
        desc = semantics.clean_text(m.get("description"), semantics.MAX_DESCRIPTION, f"the description of {name}")
        if m.get("ratio"):
            r = m["ratio"] if isinstance(m["ratio"], dict) else {}
            ratios.append({"name": name, "description": desc, "ratio": {"numerator": str(r.get("numerator") or "").strip().lower(),
                                                                         "denominator": str(r.get("denominator") or "").strip().lower()}})
            continue
        node = _parse_expr(m.get("expr"), f"measure {name}")
        aggs = list(node.find_all(exp.AggFunc))
        if not aggs:
            raise MetricViewError(f"measure {name} must aggregate (sum, count, avg, min, max, ...)")
        if any(a is not b and b.find_ancestor(exp.AggFunc) is a for a in aggs for b in a.find_all(exp.AggFunc)):
            raise MetricViewError(f"measure {name} has an aggregate inside an aggregate")
        measures.append({"name": name, "description": desc,
                         "expr": _qualify(node, tables, src_alias, f"measure {name}").sql(dialect="duckdb")})
    plain = {m["name"] for m in measures}
    for r in ratios:
        if r["ratio"]["numerator"] not in plain or r["ratio"]["denominator"] not in plain:
            raise MetricViewError(f"ratio {r['name']} must divide two other measures that are not ratios")
        measures.append(r)

    raw_d = data.get("dimensions") or []
    if not isinstance(raw_d, list) or len(raw_d) > MAX_ITEMS:
        raise MetricViewError(f"at most {MAX_ITEMS} dimensions")
    dims = []
    for d in raw_d:
        if not isinstance(d, dict):
            raise MetricViewError("each dimension is an object with name and expr")
        name = new_name(d.get("name"), "a dimension's name")
        desc = semantics.clean_text(d.get("description"), semantics.MAX_DESCRIPTION, f"the description of {name}")
        node = _parse_expr(d.get("expr") or name, f"dimension {name}")
        if node.find(exp.AggFunc):
            raise MetricViewError(f"dimension {name} may not aggregate")
        node = _qualify(node, tables, src_alias, f"dimension {name}")
        grains = d.get("grains") or []
        if not isinstance(grains, list) or any(g not in GRAINS for g in grains):
            raise MetricViewError(f"grains of {name} must be among {', '.join(GRAINS)}")
        if grains:
            if not isinstance(node, exp.Column) or not _DATE_TYPES.match(tables[node.table.lower()].get(node.name.lower(), "")):
                raise MetricViewError(f"grains need a date or timestamp column ({name})")
            for g in grains:
                new_name(f"{name}_{g}", f"the {g} grain of {name}")
        dims.append({"name": name, "description": desc, "expr": node.sql(dialect="duckdb"), "grains": list(dict.fromkeys(grains))})

    if con is not None and catalog_meta.table_exists(con, *_split(ref)):
        raise MetricViewError(f"{ref} is already a table or view")
    existing = all_views().get(ref)
    if existing and existing["id"] != view_id:
        raise MetricViewError(f"a metric view {ref} exists already")
    return {"name": ref, "description": description, "source": source, "joins": joins, "filter": filt,
            "measures": measures, "dimensions": dims}


def save(user: Dict[str, Any], con, data: Dict[str, Any], view_id: Optional[int] = None) -> Dict[str, Any]:
    semantics = _sem()
    if view_id is not None:
        old = get_by_id(view_id)
        if not old:
            raise LookupError(view_id)
        semantics._must_manage(user, [old["name"]] + tables_of(old))
    v = clean(user, con, data, view_id)
    vals = (v["name"], v["description"], v["source"], json.dumps(v["joins"]), v["filter"], json.dumps(v["measures"]),
            json.dumps(v["dimensions"]), user.get("username", "unknown"), semantics._now())
    c = _conn()
    try:
        with c:
            if view_id is None:
                cur = c.execute("INSERT INTO metric_views (ref, description, source, joins, filter, measures, dimensions, updated_by, "
                                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", vals)
                view_id = cur.lastrowid
            else:
                c.execute("UPDATE metric_views SET ref=?, description=?, source=?, joins=?, filter=?, measures=?, dimensions=?, "
                          "updated_by=?, updated_at=? WHERE id=?", vals + (view_id,))
    finally:
        c.close()
    semantics._audit(user.get("username", "unknown"), "SEMANTICS_METRIC_VIEW_SAVE", v["name"])
    return get_by_id(view_id)


def get_by_id(view_id: int) -> Optional[Dict[str, Any]]:
    c = _conn()
    try:
        r = c.execute("SELECT * FROM metric_views WHERE id=?", (int(view_id),)).fetchone()
    finally:
        c.close()
    return _row(r) if r else None


def delete(user: Dict[str, Any], view_id: int) -> None:
    semantics = _sem()
    old = get_by_id(view_id)
    if not old:
        raise LookupError(view_id)
    semantics._must_manage(user, [old["name"]] + tables_of(old))
    c = _conn()
    try:
        with c:
            c.execute("DELETE FROM metric_views WHERE id=?", (int(view_id),))
    finally:
        c.close()
    semantics._audit(user.get("username", "unknown"), "SEMANTICS_METRIC_VIEW_DELETE", old["name"])


def purge(prefix: str, exact: bool) -> int:
    """Called by semantics.purge: metric views that live at, or read, a dropped table / schema / catalog."""
    def hit(ref: str) -> bool:
        return ref == prefix if exact else ref.startswith(prefix + ".")
    removed = 0
    c = _conn()
    try:
        with c:
            for r in c.execute("SELECT * FROM metric_views").fetchall():
                v = _row(r)
                if any(hit(t) for t in tables_of(v)) or (not exact and hit(v["name"])):
                    removed += c.execute("DELETE FROM metric_views WHERE id=?", (v["id"],)).rowcount
    finally:
        c.close()
    return removed


# ---------------------------------------------------------------- querying

def mentions(sql: str) -> bool:
    low = (sql or "").lower()
    if "measure" in low:
        return True
    views = all_views()
    return any(v.split(".")[2] in low for v in views)


def _user_of(principal) -> Optional[Dict[str, Any]]:
    """None for the system principal (reads everything); the caller's live account otherwise."""
    if getattr(principal, "is_system", False):
        return None
    from web import auth
    name = getattr(principal, "username", "") or ""
    user = auth.get_user_by_username(name) if name else None
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at"):
        raise MetricViewError("metric views need a signed-in account")
    return user


def _measure_sql(view: Dict[str, Any], name: str) -> str:
    m = next((x for x in view["measures"] if x["name"] == name), None)
    if m is None:
        raise MetricViewError(f"{view['name']} has no measure {name}")
    if m.get("ratio"):
        num, den = _measure_sql(view, m["ratio"]["numerator"]), _measure_sql(view, m["ratio"]["denominator"])
        return f"(({num}) / NULLIF(({den}), 0))"
    return f"({m['expr']})"


def _dims(view: Dict[str, Any]) -> Dict[str, str]:
    out = {}
    for d in view["dimensions"]:
        out[d["name"]] = d["expr"]
        for g in d.get("grains") or []:
            out[f"{d['name']}_{g}"] = f"date_trunc('{g}', {d['expr']})"
    return out


def _rewrite_block(sel, view: Dict[str, Any], alias: str) -> None:
    import sqlglot
    from sqlglot import exp
    vname = view["name"]
    dims = _dims(view)
    for item in sel.expressions:
        if item.find(exp.Star) or isinstance(item, exp.Star):
            raise MetricViewError(f"SELECT * is not available on metric view {vname}: name its dimensions and MEASURE(...)")
    if sel.args.get("distinct"):
        raise MetricViewError(f"DISTINCT is not available on metric view {vname}")
    for key in ("expressions", "where", "having", "group", "order"):
        node = sel.args.get(key)
        for part in (node if isinstance(node, list) else [node]):
            if part is None:
                continue
            for agg in part.find_all(exp.AggFunc):
                raise MetricViewError(f"write MEASURE(<measure>) instead of {agg.sql(dialect='duckdb')} on metric view {vname}")
            if part.find(exp.Window):
                raise MetricViewError(f"window functions are not available on metric view {vname}")
    out_aliases: set = set()

    def measure_of(fn) -> str:
        if len(fn.expressions) != 1 or not isinstance(fn.expressions[0], exp.Column) or fn.expressions[0].table:
            raise MetricViewError("write MEASURE(<measure name>)")
        return fn.expressions[0].name.lower()

    def swap(node, allow_measure: bool, allow_alias: bool):
        def fix(n):
            if isinstance(n, exp.Anonymous) and n.name.lower() == "measure":
                if not allow_measure:
                    raise MetricViewError(f"MEASURE() is not available in WHERE: filter on dimensions, or use HAVING")
                return sqlglot.parse_one(_measure_sql(view, measure_of(n)), read="duckdb")
            if isinstance(n, exp.Column):
                if n.table and n.table.lower() not in (alias, vname.split(".")[2]):
                    raise MetricViewError(f"{n.sql(dialect='duckdb')}: a query on metric view {vname} reads only its dimensions")
                name = n.name.lower()
                if name in dims:
                    return sqlglot.parse_one(dims[name], read="duckdb")
                if allow_alias and not n.table and name in out_aliases:
                    return n
                raise MetricViewError(f"{n.name} is not a dimension of metric view {vname}")
            return n
        return node.transform(fix)

    new_items, has_measure, dim_items = [], False, []
    for item in sel.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(item, exp.Alias):
            name = item.alias
        elif isinstance(inner, exp.Anonymous) and inner.name.lower() == "measure":
            name = measure_of(inner)
        elif isinstance(inner, exp.Column):
            name = inner.name.lower()
        else:
            name = None
        if inner.find(exp.Anonymous) and any(a.name.lower() == "measure" for a in inner.find_all(exp.Anonymous)):
            has_measure = True
        else:
            dim_items.append(name)
        swapped = swap(inner, True, False)
        new_items.append(exp.alias_(swapped, name, quoted=False) if name else swapped)
        if name:
            out_aliases.add(name.lower())
    sel.set("expressions", new_items)
    where = sel.args.get("where")
    conds = []
    if view.get("filter"):
        conds.append(f"({view['filter']})")
    if where is not None:
        conds.append(f"({swap(where.this, False, False).sql(dialect='duckdb')})")
    sel.set("where", exp.Where(this=sqlglot.parse_one(" AND ".join(conds), read="duckdb")) if conds else None)
    group = sel.args.get("group")
    if group is not None and not group.args.get("all"):
        for g in group.expressions:
            if not isinstance(g, exp.Column) or g.name.lower() not in dims:
                raise MetricViewError(f"GROUP BY on metric view {vname} takes ALL or its dimensions")
    sel.set("group", exp.Group(all=True) if dim_items else None)      # the selected dimensions; only measures = one row
    if sel.args.get("having") is not None:
        sel.set("having", exp.Having(this=swap(sel.args["having"].this, True, True)))
    if sel.args.get("order") is not None:
        order = sel.args["order"]
        order.set("expressions", [swap(o, True, True) for o in order.expressions])
    src = exp.to_table(view["source"], dialect="duckdb")
    src.set("alias", exp.TableAlias(this=exp.to_identifier(_alias(view["source"]))))
    sel.set("from_", exp.From(this=src))
    joins = []
    for j in view["joins"]:
        t = exp.to_table(j["right_table"], dialect="duckdb")
        ra, la = _alias(j["right_table"]), _alias(j["left_table"])
        t.set("alias", exp.TableAlias(this=exp.to_identifier(ra)))
        joins.append(exp.Join(this=t, side="LEFT", on=sqlglot.parse_one(f"{la}.{j['left_column']} = {ra}.{j['right_column']}",
                                                                           read="duckdb")))
    sel.set("joins", joins or None)


def expand(sql: str, principal, con=None) -> str:
    """The SQL with every block that reads a metric view rewritten into its aggregate query (unchanged when none is read)."""
    import sqlglot
    from sqlglot import exp
    if not mentions(sql):
        return sql
    views = all_views()
    try:
        trees = [t for t in sqlglot.parse(sql, read="duckdb") if t is not None]
    except Exception:
        return sql                          # not ours to judge: governance refuses or the engine reports it
    user, can_read, changed = None, None, False
    for tree in trees:
        for sel in list(tree.find_all(exp.Select)):
            frm = sel.args.get("from_")
            t = frm.this if frm is not None else None
            if not isinstance(t, exp.Table) or not (t.catalog and t.db) or not isinstance(t.this, exp.Identifier):
                continue
            ref = f"{t.catalog}.{t.db}.{t.name}".lower()
            view = views.get(ref)
            if view is None:
                continue
            if con is not None:
                from web.governance import catalog_meta
                try:
                    if catalog_meta.table_exists(con, *_split(ref)):
                        continue                     # a real table of that name wins
                except Exception:
                    pass
            if can_read is None:
                user = _user_of(principal)
                from web.permissions import table_reader
                can_read = (lambda *a: True) if user is None else table_reader(user)
            if not all(can_read(*_split(x)) for x in tables_of(view)):
                raise MetricViewError(f"metric view {ref} does not exist")
            if not isinstance(tree, exp.Query):
                # tag carry-over and lineage of a write read the user's text, which names only the metric view: the new table
                # would not get its source columns' tags (a masked column could lose its protection)
                raise MetricViewError(f"metric view {ref} can be read only in a query (SELECT); to store a result, write its "
                                      "aggregate over the source tables yourself")
            if sel.args.get("joins"):
                raise MetricViewError(f"a query block on metric view {ref} reads only that view: join its result in a CTE or subquery")
            alias = (t.alias or t.name).lower()
            _rewrite_block(sel, view, alias)
            changed = True
        for fn in tree.find_all(exp.Anonymous):
            if fn.name.lower() == "measure":
                raise MetricViewError("MEASURE() works only in a query on a metric view (FROM catalog.schema.metric_view)")
    if not changed:
        return sql
    return ";\n".join(t.sql(dialect="duckdb") for t in trees)
