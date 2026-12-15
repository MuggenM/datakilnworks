"""The per-user catalogue of the Postgres gateway (design docs/superpowers/specs/2026-12-15-postgres-gateway-design.md, part 4).

Listings (psql's \\dt, a JDBC driver's DatabaseMetaData, DBeaver's navigator) are answered from a catalogue connection of the session: an
in-memory DuckDB holding EMPTY tables with the columns and types of exactly the tables the user may read in the session's catalog, as the
user sees them (masks applied), and nothing else. A name the user may not read cannot be listed, because it is not there. DuckDB's own
`pg_catalog` views then describe those tables; this module adds what Postgres clients need and DuckDB lacks:

- `rewrite(sql)`: the client's Postgres SQL, parsed by sqlglot, made DuckDB's: `pg_catalog.` prefixes of functions dropped,
  `OPERATOR(pg_catalog.op)` as the operator, `'name'::regclass` / `::regtype` / `::regnamespace` / `::regproc` resolved, `COLLATE
  pg_catalog.default` dropped, `session_user` / `current_user` / `version()` as literals, and catalog relations that DuckDB lacks or that
  must say less (pg_database, pg_roles, pg_settings, ...) read from this module's own views (`_COMPAT`).
- the session's views and macros, made at build time on the catalogue connection only.

The recorded client statements (scratch/fixtures/pg_clients.json, from psql 13-17, psycopg 3, pg8000, pgjdbc 42.7.15) are the
supported set; anything else that fails fails with a clear error and never falls through to the real catalogs."""
import logging
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("localspark.pg_catalog")

VERSION_TEXT = "PostgreSQL 16.0 (Data Kiln Works) on x86_64-pc-linux-gnu, compiled by Data Kiln Works, 64-bit"
CATALOG_SCHEMAS = {"pg_catalog", "information_schema"}
# Functions whose use makes a query a catalogue query (besides any pg_* / duckdb_* one).
CATALOG_FUNCS = {"current_schemas", "format_type", "obj_description", "col_description", "shobj_description", "has_table_privilege",
                 "has_schema_privilege", "has_database_privilege", "to_regclass", "array_upper", "current_setting"}


# ------------------------------------------------------------------ what counts as a catalogue query

def _func_name(f) -> str:
    from sqlglot import exp
    return (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower()


def classify(sql: str) -> str:
    """'catalogue' (names only pg_catalog / information_schema relations or catalogue functions), 'mixed' (those AND a lakehouse
    table: refused) or 'data' (everything else, the governed path)."""
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        try:
            tree = sqlglot.parse_one(sql, read="duckdb")
        except Exception:
            return "data"
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    cat = data = False
    for t in tree.find_all(exp.Table):
        if not t.name:                                           # a table function
            continue
        db, name = (t.db or "").lower(), t.name.lower()
        if db in CATALOG_SCHEMAS or (t.catalog or "").lower() in CATALOG_SCHEMAS:
            cat = True
        elif not db and (name.startswith(("pg_", "duckdb_")) or name in _COMPAT):
            cat = True
        elif not db and name in ctes:
            continue
        else:
            data = True
    for f in tree.find_all(exp.Func):
        if isinstance(f, (exp.SessionUser, exp.CurrentUser, exp.CurrentVersion)):
            cat = True
            continue
        name = _func_name(f)
        if name.startswith(("pg_", "duckdb_")) or name in CATALOG_FUNCS:
            cat = True
    if isinstance(tree, (exp.Show, exp.Describe)):
        cat = True
    return "mixed" if cat and data else "catalogue" if cat else "data"


# ------------------------------------------------------------------ rewriting Postgres catalogue SQL for DuckDB

# Never on the catalogue connection (its own settings, files, the environment): refused even though external access is off there.
_REFUSED_FUNCS = {"getenv", "read_text", "read_blob", "read_csv", "read_csv_auto", "read_json", "read_json_auto", "read_parquet",
                  "parquet_scan", "glob", "delta_scan", "iceberg_scan", "query", "query_table", "which_secret", "pragma_version",
                  "pragma_database_list", "pragma_table_info", "pragma_storage_info", "pragma_metadata_info"}

_OPS = {"=": "EQ", "<>": "NEQ", "!=": "NEQ", "<": "LT", "<=": "LTE", ">": "GT", ">=": "GTE", "||": "DPipe", "+": "Add", "-": "Sub",
        "*": "Mul", "/": "Div", "%": "Mod"}
_BUILTIN_TYPES = {"text": "VARCHAR", "name": "VARCHAR", "oid": "INTEGER", "int2": "SMALLINT", "int4": "INTEGER", "int8": "BIGINT",
                  "bool": "BOOLEAN", "char": "VARCHAR", "bpchar": "VARCHAR", "varchar": "VARCHAR", "float4": "REAL", "float8": "DOUBLE",
                  "_text": "VARCHAR[]", "_int2": "SMALLINT[]", "_int4": "INTEGER[]", "_oid": "INTEGER[]", "int2vector": "SMALLINT[]",
                  "oidvector": "INTEGER[]", "xid": "BIGINT", "regclass": "INTEGER"}


def _type_name(dt) -> str:
    from sqlglot import exp
    if isinstance(dt, exp.ObjectIdentifier):
        return dt.name.lower()
    try:
        return dt.sql("postgres").lower().replace('"', "").split(".")[-1]
    except Exception:
        return ""


def _literal_name(e) -> Optional[str]:
    from sqlglot import exp
    if isinstance(e, exp.Literal) and e.is_string:
        return e.this.split(".")[-1].strip('"')
    return None


def _sub(sql: str):
    import sqlglot
    return sqlglot.parse_one(sql, read="duckdb")


def _rewrite_node(node, ctx: Dict[str, Any]):
    from sqlglot import exp
    if isinstance(node, exp.Dot) and isinstance(node.this, (exp.Identifier, exp.Column)) \
            and node.this.name.lower() in ("pg_catalog", "information_schema") and isinstance(node.expression, exp.Func):
        return node.expression
    if isinstance(node, exp.Operator):
        op = str(node.args.get("operator") or "").split(".")[-1].strip()
        a, b = node.this, node.expression
        if op in _OPS:
            return getattr(exp, _OPS[op])(this=a, expression=b)
        if op == "~":
            return exp.RegexpLike(this=a, expression=b)
        if op == "!~":
            return exp.Not(this=exp.RegexpLike(this=a, expression=b))
        if op == "~*":
            return exp.RegexpILike(this=a, expression=b)
        if op == "!~*":
            return exp.Not(this=exp.RegexpILike(this=a, expression=b))
        if op == "~~":
            return exp.Like(this=a, expression=b)
        if op == "!~~":
            return exp.Not(this=exp.Like(this=a, expression=b))
        if op == "~~*":
            return exp.ILike(this=a, expression=b)
        if op == "!~~*":
            return exp.Not(this=exp.ILike(this=a, expression=b))
        return node
    if isinstance(node, exp.Collate):
        return node.this
    if isinstance(node, exp.Cast):
        t = _type_name(node.args.get("to"))
        lit = _literal_name(node.this)
        if t == "regclass":
            if lit is not None:
                return _sub(f"(SELECT min(oid) FROM pg_catalog.pg_class WHERE relname = {exp.Literal.string(lit).sql()})")
            return node.this
        if t == "regtype":
            if lit is not None:
                return _sub(f"(SELECT min(oid) FROM pg_catalog.pg_type WHERE typname = {exp.Literal.string(lit).sql()})")
            return exp.Anonymous(this="format_type", expressions=[node.this, exp.null()])
        if t == "regnamespace":
            if lit is not None:
                return _sub(f"(SELECT min(oid) FROM pg_catalog.pg_namespace WHERE nspname = {exp.Literal.string(lit).sql()})")
            return exp.Subquery(this=_sub("SELECT min(nspname) FROM pg_catalog.pg_namespace").where(
                exp.EQ(this=exp.column("oid"), expression=node.this.copy())))
        if t in ("regproc", "regprocedure", "regoper", "regoperator", "regconfig", "regdictionary", "regrole", "regcollation"):
            return exp.Cast(this=exp.null(), to=exp.DataType.build("INTEGER"))
        base, arr = (t[:-2], "[]") if t.endswith("[]") else (t, "")
        if base in _BUILTIN_TYPES:
            to = node.args.get("to")
            if not (isinstance(to, exp.DataType) and to.this != exp.DataType.Type.USERDEFINED and not arr):
                return exp.Cast(this=node.this, to=exp.DataType.build(_BUILTIN_TYPES[base] + arr))
        return node
    if isinstance(node, (exp.SessionUser, exp.CurrentUser)):
        return exp.Literal.string(ctx["user"])
    if isinstance(node, exp.CurrentVersion):
        return exp.Literal.string(VERSION_TEXT)
    if isinstance(node, exp.Func):
        fname = _func_name(node)
        if fname.startswith("duckdb_") or fname in _REFUSED_FUNCS:
            raise ValueError(f"the function {fname} is not available here")
        if fname == "current_setting" and node.expressions:
            return exp.Subquery(this=_sub("SELECT min(setting) FROM temp.main.pg_settings").where(
                exp.EQ(this=exp.column("name"), expression=exp.Lower(this=node.expressions[0].copy()))))
    if isinstance(node, exp.Anonymous) and node.name.lower() == "pg_get_expr" and len(node.expressions) > 2:
        return exp.Anonymous(this="pg_get_expr", expressions=node.expressions[:2])
    if isinstance(node, exp.Table) and node.name:
        db = (node.db or "").lower()
        name = node.name.lower()
        if name in _COMPAT and db in ("", "pg_catalog") and not node.catalog:
            return exp.Table(this=exp.to_identifier(name), db=exp.to_identifier("main"), catalog=exp.to_identifier("temp"),
                             alias=node.args.get("alias"))
        if db == "information_schema" and name in _INFO_SCHEMA and not node.catalog:
            return exp.Table(this=exp.to_identifier(f"information_schema_{name}"), db=exp.to_identifier("main"),
                             catalog=exp.to_identifier("temp"), alias=node.args.get("alias") or exp.TableAlias(this=exp.to_identifier(name)))
        if db == "pg_catalog" and isinstance(node.this, exp.Func):
            node.set("db", None)
        return node
    if isinstance(node, exp.ExplodingGenerateSeries):
        return node
    return node


def rewrite(sql: str, user: str) -> str:
    import sqlglot
    tree = sqlglot.parse_one(sql, read="postgres")
    ctx = {"user": user}
    before = None
    for _ in range(8):                         # a replaced node's own children are not visited again in the same pass
        tree = tree.transform(lambda n: _rewrite_node(n, ctx))
        now = tree.sql(dialect="duckdb")
        if now == before:
            break
        before = now
    for t in tree.find_all(sqlglot.exp.Table):           # table functions qualified with pg_catalog (generate_series)
        if (t.db or "").lower() == "pg_catalog" and not t.name:
            t.set("db", None)
        if isinstance(t.this, sqlglot.exp.Func) or not t.name:
            fn = t.this
            name = _func_name(fn) if isinstance(fn, sqlglot.exp.Func) else ""
            if not isinstance(fn, (sqlglot.exp.ExplodingGenerateSeries, sqlglot.exp.GenerateSeries, sqlglot.exp.Unnest)) \
                    and name not in ("generate_series", "unnest", "range", "explode"):
                raise ValueError(f"the table function {name or 'here'} is not available here")
    return tree.sql(dialect="duckdb")


# ------------------------------------------------------------------ the catalogue connection

# Relations read from this module's own views instead of DuckDB's: missing ones (empty, with the columns the recorded clients read) and
# ones that must say less (pg_database = the readable catalogs, pg_roles / pg_user = the session's user, pg_settings = the reported
# parameters) or more (pg_class / pg_namespace / pg_attribute: columns DuckDB lacks).
_EMPTY = {
    "pg_inherits": "inhrelid INTEGER, inhparent INTEGER, inhseqno INTEGER, inhdetachpending BOOLEAN",
    "pg_statistic_ext": "oid INTEGER, stxrelid INTEGER, stxname VARCHAR, stxnamespace INTEGER, stxowner INTEGER, stxstattarget INTEGER, "
                        "stxkeys INTEGER[], stxkind VARCHAR[], stxexprs VARCHAR",
    "pg_publication": "oid INTEGER, pubname VARCHAR, pubowner INTEGER, puballtables BOOLEAN, pubinsert BOOLEAN, pubupdate BOOLEAN, "
                      "pubdelete BOOLEAN, pubtruncate BOOLEAN, pubviaroot BOOLEAN",
    "pg_publication_rel": "oid INTEGER, prpubid INTEGER, prrelid INTEGER, prqual VARCHAR, prattrs INTEGER[]",
    "pg_publication_namespace": "oid INTEGER, pnpubid INTEGER, pnnspid INTEGER",
    "pg_policy": "oid INTEGER, polname VARCHAR, polrelid INTEGER, polcmd VARCHAR, polpermissive BOOLEAN, polroles INTEGER[], "
                 "polqual VARCHAR, polwithcheck VARCHAR",
    "pg_trigger": "oid INTEGER, tgrelid INTEGER, tgparentid INTEGER, tgname VARCHAR, tgfoid INTEGER, tgtype INTEGER, tgenabled VARCHAR, "
                  "tgisinternal BOOLEAN, tgconstrrelid INTEGER, tgconstrindid INTEGER, tgconstraint INTEGER",
    "pg_rewrite": "oid INTEGER, rulename VARCHAR, ev_class INTEGER, ev_type VARCHAR, ev_enabled VARCHAR, is_instead BOOLEAN",
    "pg_partitioned_table": "partrelid INTEGER, partstrat VARCHAR, partnatts INTEGER, partdefid INTEGER",
    "pg_foreign_table": "ftrelid INTEGER, ftserver INTEGER, ftoptions VARCHAR[]",
    "pg_foreign_server": "oid INTEGER, srvname VARCHAR",
    "pg_extension": "oid INTEGER, extname VARCHAR, extowner INTEGER, extnamespace INTEGER, extrelocatable BOOLEAN, extversion VARCHAR",
    "pg_event_trigger": "oid INTEGER, evtname VARCHAR",
    "pg_auth_members": "roleid INTEGER, member INTEGER, grantor INTEGER, admin_option BOOLEAN",
    "pg_shdescription": "objoid INTEGER, classoid INTEGER, description VARCHAR",
    "pg_seclabel": "objoid INTEGER, classoid INTEGER, objsubid INTEGER, provider VARCHAR, label VARCHAR",
    "pg_operator": "oid INTEGER, oprname VARCHAR, oprnamespace INTEGER, oprleft INTEGER, oprright INTEGER, oprresult INTEGER",
    "pg_aggregate": "aggfnoid INTEGER, aggkind VARCHAR",
    "pg_language": "oid INTEGER, lanname VARCHAR",
    "pg_cast": "oid INTEGER, castsource INTEGER, casttarget INTEGER, castfunc INTEGER, castcontext VARCHAR, castmethod VARCHAR",
    "pg_conversion": "oid INTEGER, conname VARCHAR",
    "pg_opclass": "oid INTEGER, opcname VARCHAR, opcmethod INTEGER, opcnamespace INTEGER",
    "pg_stat_activity": "datid INTEGER, datname VARCHAR, pid INTEGER, usename VARCHAR, application_name VARCHAR, state VARCHAR, query VARCHAR",
}
_COMPAT = set(_EMPTY) | {"pg_database", "pg_roles", "pg_user", "pg_authid", "pg_settings"}


# Columns Postgres clients read that DuckDB's own views lack (added only when missing), and rows they must not show.
_EXTRA_COLUMNS = {
    "pg_class": {"relforcerowsecurity": "false", "relrowsecurity": "false", "relispartition": "false", "relpartbound": "NULL::VARCHAR",
                 "reltoastrelid": "0", "relhasoids": "false", "reloptions": "NULL::VARCHAR[]", "relam": "0", "relhasrules": "false",
                 "relhastriggers": "false", "relhasindex": "false", "relchecks": "0", "relreplident": "'d'", "relpersistence": "'p'",
                 "relacl": "NULL::VARCHAR[]", "reltablespace": "0", "relhassubclass": "false", "reloftype": "0"},
    "pg_attribute": {"attisdropped": "false", "attgenerated": "''", "attidentity": "''", "attcompression": "NULL::VARCHAR",
                     "attstattarget": "-1", "attcollation": "0", "attfdwoptions": "NULL::VARCHAR[]", "attoptions": "NULL::VARCHAR[]",
                     "atthasdef": "false", "atthasmissing": "false", "attislocal": "true", "attinhcount": "0", "attacl": "NULL::VARCHAR[]"},
    "pg_namespace": {},
    "pg_index": {"indisreplident": "false", "indnullsnotdistinct": "false", "indisexclusion": "false", "indimmediate": "true",
                 "indisclustered": "false", "indisvalid": "true", "indcheckxmin": "false", "indisready": "true", "indislive": "true",
                 "indexprs": "NULL::VARCHAR", "indpred": "NULL::VARCHAR", "indoption": "NULL::INTEGER[]"},
    "pg_type": {"typarray": "0", "typelem": "0", "typinput": "NULL::INTEGER", "typbasetype": "0", "typtypmod": "-1", "typnotnull": "false",
                "typdefault": "NULL::VARCHAR", "typcollation": "0", "typrelid": "0", "typcategory": "'U'", "typdelim": "','"},
    "pg_constraint": {"conparentid": "0", "conislocal": "true", "confupdtype": "'a'", "confdeltype": "'a'", "confmatchtype": "'s'",
                      "condeferrable": "false", "condeferred": "false", "convalidated": "true"},
    "pg_proc": {"prokind": "'f'", "proretset": "false", "prorettype": "0", "proargtypes": "NULL::INTEGER[]", "proargnames": "NULL::VARCHAR[]",
                "proallargtypes": "NULL::INTEGER[]", "proargmodes": "NULL::VARCHAR[]", "pronargs": "0", "prosecdef": "false",
                "proleakproof": "false", "provolatile": "'v'", "proparallel": "'u'", "proconfig": "NULL::VARCHAR[]", "proacl": "NULL::VARCHAR[]"},
    "pg_description": {},
    "pg_attrdef": {},
    "pg_depend": {},
    "pg_am": {},
    "pg_collation": {},
}
_COMPAT |= set(_EXTRA_COLUMNS)
# information_schema relations with a catalog column: only the session catalog's own rows (not this module's views in `temp`).
_INFO_SCHEMA = {"tables": "table_catalog", "columns": "table_catalog", "schemata": "catalog_name", "views": "table_catalog",
                "table_constraints": "table_catalog", "key_column_usage": "table_catalog", "constraint_column_usage": "table_catalog",
                "referential_constraints": "constraint_catalog", "check_constraints": "constraint_catalog"}
_FILTERS = {"pg_namespace": "WHERE nspname <> 'main' OR oid IN (SELECT relnamespace FROM system.pg_catalog.pg_class)"}


def _q(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _ident(v: str) -> str:
    return '"' + str(v).replace('"', '""') + '"'


def _views(con, user: str, catalog: str, catalogs: Sequence[str], settings: Dict[str, str]) -> None:
    for name, cols in _EMPTY.items():
        names = [c.strip().split()[0] for c in cols.split(",")]
        typed = ", ".join(f"CAST(NULL AS {c.strip().split(None, 1)[1]}) AS {n}" for n, c in zip(names, cols.split(",")))
        con.execute(f"CREATE TEMP VIEW {name} AS SELECT {typed} WHERE false")
    rows = ", ".join(f"({16384 + i}, {_q(c)})" for i, c in enumerate(sorted(set(catalogs))))
    con.execute(f"""CREATE TEMP VIEW pg_database AS SELECT oid, datname, 10 AS datdba, 6 AS encoding, 'c' AS datlocprovider,
        false AS datistemplate, true AS datallowconn, -1 AS datconnlimit, 0 AS datfrozenxid, 0 AS datminmxid, 1663 AS dattablespace,
        'C' AS datcollate, 'C' AS datctype, NULL::VARCHAR AS daticulocale, NULL::VARCHAR AS datlocale, NULL::VARCHAR AS daticurules,
        NULL::VARCHAR AS datcollversion, NULL::VARCHAR[] AS datacl FROM (VALUES {rows}) v(oid, datname)""")
    con.execute(f"""CREATE TEMP VIEW pg_roles AS SELECT 10 AS oid, {_q(user)} AS rolname, false AS rolsuper, false AS rolinherit,
        false AS rolcreaterole, false AS rolcreatedb, true AS rolcanlogin, false AS rolreplication, false AS rolbypassrls,
        -1 AS rolconnlimit, '********' AS rolpassword, NULL::TIMESTAMP AS rolvaliduntil, NULL::VARCHAR[] AS rolconfig""")
    con.execute("CREATE TEMP VIEW pg_authid AS SELECT * FROM temp.main.pg_roles")
    con.execute(f"""CREATE TEMP VIEW pg_user AS SELECT {_q(user)} AS usename, 10 AS usesysid, false AS usecreatedb, false AS usesuper,
        false AS userepl, false AS usebypassrls, '********' AS passwd, NULL::TIMESTAMP AS valuntil, NULL::VARCHAR[] AS useconfig""")
    srows = ", ".join(f"({_q(k)}, {_q(v)})" for k, v in sorted(settings.items()))
    con.execute(f"""CREATE TEMP VIEW pg_settings AS SELECT name, setting, NULL::VARCHAR AS unit, 'Preset Options' AS category,
        '' AS short_desc, '' AS extra_desc, 'internal' AS context, 'string' AS vartype, 'default' AS source, NULL::VARCHAR AS min_val,
        NULL::VARCHAR AS max_val, NULL::VARCHAR[] AS enumvals, setting AS boot_val, setting AS reset_val, false AS pending_restart
        FROM (VALUES {srows}) v(name, setting)""")
    for name, col in _INFO_SCHEMA.items():
        con.execute(f"CREATE TEMP VIEW information_schema_{name} AS SELECT * FROM system.information_schema.{name} "
                    f"WHERE {col} = {_q(catalog)}")
    for name, wanted in _EXTRA_COLUMNS.items():
        have = {r[0] for r in con.execute(f"DESCRIBE system.pg_catalog.{name}").fetchall()}
        extra = "".join(f", {expr} AS {col}" for col, expr in wanted.items() if col not in have)
        where = _FILTERS.get(name, "")
        con.execute(f"CREATE TEMP VIEW {name} AS SELECT *{extra} FROM system.pg_catalog.{name} {where}")
    for macro in (f"pg_get_userbyid(x) AS {_q(user)}", "pg_encoding_to_char(x) AS 'UTF8'", "pg_get_function_result(x) AS NULL::VARCHAR",
                  "pg_get_function_arguments(x) AS NULL::VARCHAR", "pg_get_function_identity_arguments(x) AS NULL::VARCHAR",
                  "pg_get_partkeydef(x) AS NULL::VARCHAR", "pg_relation_size(x) AS 0::BIGINT", "pg_total_relation_size(x) AS 0::BIGINT",
                  "pg_get_indexdef(x) AS NULL::VARCHAR, (x, c, p) AS NULL::VARCHAR", "pg_get_triggerdef(x) AS NULL::VARCHAR", "pg_get_ruledef(x) AS NULL::VARCHAR",
                  "pg_get_statisticsobjdef_columns(x) AS NULL::VARCHAR", "pg_tablespace_location(x) AS ''",
                  "array_upper(a, d) AS len(a)", "array_lower(a, d) AS CASE WHEN len(a) > 0 THEN 1 END",
                  "pg_get_serial_sequence(t, c) AS NULL::VARCHAR", "pg_backend_pid() AS 0",
                  "pg_is_in_recovery() AS false", "quote_ident(x) AS '\"' || replace(x, '\"', '\"\"') || '\"'",
                  "pg_relation_is_publishable(x) AS false", "_pg_expandarray(a) AS {'x': NULL::INTEGER, 'n': NULL::INTEGER}", "txid_current() AS 1::BIGINT", "pg_current_xact_id() AS 1::BIGINT"):
        con.execute(f"CREATE TEMP MACRO {macro}")


def build(catalog: str, user: str, tables: Iterable[Tuple[str, str, List[Tuple[str, str]]]], catalogs: Sequence[str],
          settings: Dict[str, str]):
    """A fresh in-memory DuckDB with `catalog` holding an empty table per (schema, table, [(column, type)]), current schema dbo."""
    import duckdb
    con = duckdb.connect(":memory:", config={"enable_external_access": False, "threads": 1})
    con.execute(f"ATTACH ':memory:' AS {_ident(catalog)}")
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {_ident(catalog)}.dbo")
    for schema, table, cols in tables:
        con.execute(f"CREATE SCHEMA IF NOT EXISTS {_ident(catalog)}.{_ident(schema)}")
        body = ", ".join(f"{_ident(c)} {t}" for c, t in cols) or '"_" INTEGER'
        try:
            con.execute(f"CREATE TABLE {_ident(catalog)}.{_ident(schema)}.{_ident(table)} ({body})")
        except Exception:
            con.execute(f"CREATE TABLE {_ident(catalog)}.{_ident(schema)}.{_ident(table)} "
                        f"({', '.join(f'{_ident(c)} VARCHAR' for c, _t in cols) or chr(34) + '_' + chr(34) + ' INTEGER'})")
    con.execute(f"USE {_ident(catalog)}.dbo")
    _views(con, user, catalog, catalogs, settings)
    return con


# ------------------------------------------------------------------ per session

class Catalogue:
    def __init__(self, key, con):
        self.key, self.con, self.lock = key, con, threading.Lock()


def _readable_tables(session, user: Dict[str, Any]) -> List[Tuple[str, str]]:
    from web import permissions
    can_read = permissions.table_reader(user)
    rows = session.raw.execute(
        "SELECT schema_name, view_name FROM duckdb_views() WHERE database_name = ? AND NOT internal "
        "UNION SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ?", [session.catalog, session.catalog]).fetchall()
    return sorted((s, t) for s, t in rows if s and t and can_read(session.catalog, s, t))


def _columns(session, user: Dict[str, Any], schema: str, table: str) -> List[Tuple[str, str]]:
    """The columns as the user sees them: the governed SELECT * described (a mask can change a type)."""
    from web.governance import gateway
    cur = session.raw.cursor()
    try:
        cur.execute(f"USE {_ident(session.catalog)}.dbo")
        sql = f"SELECT * FROM {_ident(session.catalog)}.{_ident(schema)}.{_ident(table)}"
        result = gateway.govern_sql(sql, user, catalog=session.catalog, client="POSTGRES_WIRE", con=cur)
        if result.blocked:
            return []
        return [(r[0], r[1]) for r in cur.execute(f"DESCRIBE {result.sql}").fetchall()]
    except Exception as exc:
        logger.info(f"Postgres catalogue: no columns for {session.catalog}.{schema}.{table}: {exc}")
        return []
    finally:
        cur.close()


def for_session(session, user: Dict[str, Any], catalogs: Sequence[str]) -> Catalogue:
    """The session's catalogue, rebuilt when the governance rules or what the user may read changed."""
    from web.governance import store
    try:
        version = store.get_version()
    except Exception:
        version = None
    tables = _readable_tables(session, user)
    key = (version, tuple(tables), tuple(sorted(catalogs)), user.get("username"))
    cat = getattr(session, "catalogue", None)
    if cat is not None and cat.key == key:
        return cat
    described = [(s, t, _columns(session, user, s, t)) for s, t in tables]
    settings = {name: value for name, value in session.reported().items()}
    con = build(session.catalog, user["username"], described, catalogs, settings)
    if cat is not None:
        try:
            cat.con.close()
        except Exception:
            pass
    session.catalogue = Catalogue(key, con)
    return session.catalogue


def _native(sql: str, cat: Catalogue) -> str:
    """DuckDB's own SHOW / DESCRIBE: SHOW TABLES and SHOW ALL TABLES from the filtered information_schema (DuckDB's own SHOW TABLES
    would also list this module's temp views), DESCRIBE of one table as sent; anything else is not supported."""
    s = re.sub(r"\s+", " ", sql.strip().rstrip(";").strip()).lower()
    if s == "show tables":
        return ("SELECT table_name AS name FROM temp.main.information_schema_tables WHERE table_schema = current_schema() "
                "ORDER BY 1")
    if s == "show all tables":
        return ("SELECT table_catalog AS database, table_schema AS schema, table_name AS name FROM temp.main.information_schema_tables "
                "ORDER BY 2, 3")
    if re.fullmatch(r'(describe|desc) ("[^"]+"|[a-z0-9_]+)(\.("[^"]+"|[a-z0-9_]+)){0,2}', s):
        return sql
    raise ValueError("only SHOW TABLES, SHOW ALL TABLES and DESCRIBE <table> are supported here")


def run(cat: Catalogue, sql: str, user: str, describe: bool = False, native: bool = False):
    """Runs the statement on the catalogue connection itself and returns it, its result pending (the caller reads it before the next
    statement). Never a cursor: this module's views and macros are TEMP objects, which a cursor (a connection of its own) does not see.
    `native`: DuckDB's own SHOW / DESCRIBE, run as sent."""
    text = _native(sql, cat) if native else rewrite(sql, user)
    if describe:
        text = f"SELECT * FROM ({text}) AS _dkw_describe LIMIT 0"
    cat.con.execute(text)
    return cat.con
