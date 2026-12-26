"""
What a supplier sees on the portal (proposals/supplier-portal.md §9): dashboard apps (web/dashboard_apps.py) released to their audience,
whose widgets read ONLY that audience's released copies.

* An app is released by an admin (`set_app_audiences`, studio route `PUT /api/portal/apps/{id}`): the dashboard record gets
  `portal: {"audiences": [gid, ...]}`. Widget SQL names datasets as `ds.<dataset name>`; `rewrite_ds` turns that into
  `portal.<audience slug>.<name>` with sqlglot, so one app definition serves several audiences.
* `validate_portal_app` (at release AND at every query): widget types kpi/table/bar/line/text, one read-only SELECT per widget, every
  table a `ds.<name>` dataset of every audience of the app (or a CTE of the query, never one named `ds`), no table functions, no
  file-reading functions, no time travel; select parameters only with fixed options (no options query, no identifiers).
* An app is visible to an audience only while every dataset it reads is `published` for it; a stale copy answers 503 ("being
  updated"), never the old copy. The client never sends SQL: only the widget id and parameter values (bound as typed literals).
* The viewer's principal is the supplier account itself (Principal.from_user), so the audience's schema grant on `portal.<slug>` and
  any policy on the copy's propagated tags apply again on read. Each query opens a fresh DuckDB connection in a worker thread with
  only the `portal` catalog attached, interrupted after PORTAL_QUERY_TIMEOUT seconds (30). Limits: 5,000 rows per widget result
  (1,000,000 per export), 60 queries a minute and 20 exports an hour per user. Results are cached by the governance fingerprint
  and the copies' build, so a rebuilt copy never serves an old result.
* Downloads only for `downloadable` datasets; CSV and Excel cells starting with = + - @ tab or CR get a leading ' (formula
  injection); every download is audited.
"""

import csv
import datetime
import decimal
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from web import portal_store

logger = logging.getLogger("localspark.portal_apps")

WIDGET_TYPES = ("kpi", "table", "bar", "line", "text")
MAX_ROWS = 5000
MAX_EXPORT_ROWS = 1_000_000
DEFAULT_XLSX_MAX_ROWS = 100_000     # an Excel file is built in memory (PORTAL_XLSX_MAX_ROWS); CSV / Parquet go to MAX_EXPORT_ROWS
_EXPORTING: set = set()             # suppliers with a download running: one at a time each (security check P3)
_EXPORTING_LOCK = threading.Lock()


def xlsx_max_rows() -> int:
    try:
        return max(1, int(os.getenv("PORTAL_XLSX_MAX_ROWS", str(DEFAULT_XLSX_MAX_ROWS))))
    except ValueError:
        return DEFAULT_XLSX_MAX_ROWS
CACHE_TTL = 120
EXPORT_FORMATS = {"csv": "text/csv; charset=utf-8", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  "parquet": "application/octet-stream"}
_FILE_FN = re.compile(r"^(read_\w+|\w+_scan|glob|query|query_table|sniff_csv|parquet_\w+|iceberg_\w+|delta_\w+|getenv|current_setting|load_aws_credentials)$")
_ESCAPE = ("=", "+", "-", "@", "\t", "\r")


class PortalError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ---------------------------------------------------------------- rate limits

class RateLimiter:
    """At most `limit` events per `window` seconds per key (in memory, per process)."""

    def __init__(self, env: str, default: int, window: int):
        self.env, self.default, self.window = env, default, window
        self._events: Dict[str, deque] = {}
        self._lock = threading.Lock()

    def limit(self) -> int:
        try:
            return max(1, int(os.getenv(self.env, str(self.default))))
        except ValueError:
            return self.default

    def check(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            q = self._events.setdefault(key, deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit():
                return False
            q.append(now)
            if len(self._events) > 10000:
                self._events = {k: v for k, v in self._events.items() if v}
            return True

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


QUERY_LIMITER = RateLimiter("PORTAL_QUERIES_PER_MINUTE", 60, 60)
EXPORT_LIMITER = RateLimiter("PORTAL_EXPORTS_PER_HOUR", 20, 3600)


def query_timeout() -> float:
    try:
        return max(1.0, float(os.getenv("PORTAL_QUERY_TIMEOUT", "30")))
    except ValueError:
        return 30.0


# ---------------------------------------------------------------- validation and rewriting

def _parse_one(sql: str):
    import sqlglot
    from sqlglot import exp
    try:
        stmts = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except Exception:
        raise ValueError("The widget query does not parse.")
    if len(stmts) != 1 or not isinstance(stmts[0], exp.Query):
        raise ValueError("A widget query is one read-only SELECT.")
    return stmts[0]


def _probe_sql(sql: str, parameters: List[Dict[str, Any]]) -> str:
    from web import dashboard_apps
    return dashboard_apps.bind_sql(sql, dashboard_apps.known_names(parameters))


def referenced_datasets(sql: str) -> List[str]:
    """The dataset names a (parameter-free) widget query reads as `ds.<name>`, after it passed the checks of `_check_sql`."""
    from sqlglot import exp
    stmt = _parse_one(sql)
    return sorted({t.name.lower() for t in stmt.find_all(exp.Table) if (t.db or "").lower() == "ds" and not t.catalog})


def _check_sql(sql: str, allowed: set) -> List[str]:
    """Raises ValueError unless every table of the query is `ds.<name>` with name in `allowed`, or a CTE of the query."""
    from sqlglot import exp
    stmt = _parse_one(sql)
    for node in stmt.walk():
        if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Merge, exp.Command, exp.Pragma)):
            raise ValueError("A widget query is one read-only SELECT.")
        if isinstance(node, exp.Func):
            name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if _FILE_FN.match(name):
                raise ValueError(f"The function {name} is not allowed in a portal app.")
    ctes = set()
    for cte in stmt.find_all(exp.CTE):
        alias = (cte.alias_or_name or "").lower()
        if alias == "ds":
            raise ValueError("A CTE may not be named ds.")
        ctes.add(alias)
    used = []
    for t in stmt.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            raise ValueError("Table functions are not allowed in a portal app; read the datasets as ds.<name>.")
        if t.args.get("version") is not None or t.args.get("when") is not None:
            raise ValueError("Time travel (VERSION / TIMESTAMP AS OF) is not available on the portal.")
        cat, db, name = (t.catalog or "").lower(), (t.db or "").lower(), (t.name or "").lower()
        if not cat and not db and name in ctes:
            continue
        if cat or db != "ds":
            raise ValueError(f"A portal app reads only its datasets as ds.<name>, not {'.'.join(p for p in (cat, db, name) if p)}.")
        if name not in allowed:
            raise ValueError(f"ds.{name} is not a dataset of every audience this app is released to.")
        used.append(name)
    if not used:
        raise ValueError("A widget query must read at least one dataset (ds.<name>).")
    return sorted(set(used))


def _audience_dataset_names(gid: str) -> set:
    return {d["name"] for d in portal_store.list_datasets(gid) if d["state"] != "withdrawn"}


def validate_portal_app(dash: Dict[str, Any]) -> None:
    """ValueError unless the dashboard may be shown on the portal to every audience in `dash["portal"]["audiences"]`."""
    from web import groups
    auds = list(((dash.get("portal") or {}).get("audiences")) or [])
    allowed: Optional[set] = None
    for gid in auds:
        g = groups.get_group(gid)
        if not g or g.get("kind") != "audience":
            raise ValueError("An app is released to audiences only.")
        names = _audience_dataset_names(gid)
        allowed = names if allowed is None else allowed & names
    allowed = allowed or set()
    params = dash.get("parameters") or []
    for p in params:
        if p.get("options_query") or p.get("as_identifier"):
            raise ValueError(f"Parameter '{p.get('id')}': on the portal a choice has fixed options (no options query, no table names).")
    if not dash.get("pages"):
        raise ValueError("A portal app needs at least one page.")
    for w in dash.get("widgets") or []:
        if w.get("type") not in WIDGET_TYPES:
            raise ValueError(f"Widget '{w.get('title')}': the portal shows {', '.join(WIDGET_TYPES)} widgets only.")
        if w.get("type") == "text":
            continue
        _check_sql(_probe_sql(w.get("query") or "", params), allowed)


def rewrite_ds(sql: str, audience_slug: str) -> str:
    """`ds.<name>` -> `portal.<audience slug>.<name>`; nothing else changes."""
    import sqlglot
    from sqlglot import exp
    stmt = sqlglot.parse_one(sql, read="duckdb")
    for t in stmt.find_all(exp.Table):
        if (t.db or "").lower() == "ds" and not t.catalog:
            t.set("catalog", exp.to_identifier(portal_store.CATALOG_ID))
            t.set("db", exp.to_identifier(audience_slug))
    return stmt.sql(dialect="duckdb")


# ---------------------------------------------------------------- the studio side: releasing an app

def set_app_audiences(dashboard_id: str, audiences: List[str], actor: Dict[str, Any]) -> Dict[str, Any]:
    from web.dashboards import load_dashboards_store, save_dashboards_store
    store = load_dashboards_store()
    d = next((x for x in store if x["id"] == dashboard_id), None)
    if not d:
        raise LookupError("App not found.")
    auds = list(dict.fromkeys(str(a) for a in audiences or []))
    before = list((d.get("portal") or {}).get("audiences") or [])
    cand = dict(d, portal={"audiences": auds})
    if auds:
        validate_portal_app(cand)
        d["portal"] = {"audiences": auds}
    else:
        d.pop("portal", None)
    save_dashboards_store(store)
    detail = {"app": dashboard_id, "name": d.get("name")}
    for gid in [a for a in auds if a not in before]:
        portal_store.audit(actor, "app_released", audience=gid, detail=detail)
    for gid in [a for a in before if a not in auds]:
        portal_store.audit(actor, "app_unreleased", audience=gid, detail=detail)
    return {"id": d["id"], "name": d.get("name"), "portal": d.get("portal")}


def remove_audience_everywhere(gid: str, actor: Any) -> None:
    """A deleted audience is taken off every app (called by groups.delete_group): one left behind fails
    `validate_portal_app`, so the app's other audiences got no data."""
    from web.dashboards import load_dashboards_store, save_dashboards_store
    store = load_dashboards_store()
    changed = [d for d in store if gid in ((d.get("portal") or {}).get("audiences") or [])]
    if not changed:
        return
    for d in changed:
        left = [a for a in d["portal"]["audiences"] if a != gid]
        if left:
            d["portal"] = {"audiences": left}
        else:
            d.pop("portal")
    save_dashboards_store(store)
    for d in changed:
        portal_store.audit(actor, "app_unreleased", audience=gid, detail={"app": d["id"], "name": d.get("name")})


def _release_status(dash: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Per audience the app is released to: does its supplier see it (`_visible`, and the portal would run its queries), and if not,
    which datasets it waits for or what is wrong."""
    problem = ""
    try:
        validate_portal_app(dash)
    except ValueError as e:
        problem = str(e)
    out = []
    for gid in (dash.get("portal") or {}).get("audiences") or []:
        ds = _datasets_of(dash, gid)
        out.append({"audience": gid, "visible": not problem and _visible(dash, gid), "datasets": sorted(ds),
                    "waiting": [{"name": n, "state": d["state"] if d else "missing"} for n, d in sorted(ds.items()) if not d or d["state"] != "published"],
                    "problem": problem or ("" if ds else "No widget reads a dataset yet.")})
    return out


def list_portal_apps() -> List[Dict[str, Any]]:
    """Every app (a dashboard with pages) that is or can be released, with its audiences and what each of them sees."""
    from web.dashboards import load_dashboards_store
    return [{"id": d["id"], "name": d.get("name"), "audiences": (d.get("portal") or {}).get("audiences", []), "status": _release_status(d) if d.get("portal") else []}
            for d in load_dashboards_store() if d.get("pages") or d.get("portal")]


# ---------------------------------------------------------------- the studio side: previewing ds. widgets

def reads_datasets(dash: Optional[Dict[str, Any]], query: str) -> bool:
    """Is this studio widget query a portal one (some table is `ds.<name>`)? A warehouse may have a schema of its own called `ds`:
    then only a released app's queries are."""
    if not dash or not re.search(r'\bds"?\s*\.', query or "", re.I):
        return False
    if not dash.get("portal") and os.path.isdir(os.path.join(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse"), "ds")):
        return False
    import sqlglot
    from sqlglot import exp
    try:
        stmts = sqlglot.parse(_probe_sql(query, dash.get("parameters") or []), read="duckdb")
    except Exception:
        return False
    return any((t.db or "").lower() == "ds" and not t.catalog for s in stmts if s is not None for t in s.find_all(exp.Table))


def preview_audience(dash: Dict[str, Any], wanted: Optional[str] = None) -> Tuple[Optional[str], List[Dict[str, str]]]:
    """(the audience a preview is shown for, every audience to choose from). Without a choice: one the app is released to, else the
    one that has most of the app's datasets. An unknown choice is None, never another audience."""
    from web import groups
    auds = [{"id": g["id"], "name": g["name"]} for g in groups.list_groups() if g.get("kind") == "audience"]
    ids = [a["id"] for a in auds]
    if wanted:
        return (wanted if wanted in ids else None), auds
    released = [g for g in (dash.get("portal") or {}).get("audiences") or [] if g in ids]
    if released or not ids:
        return (released[0] if released else None), auds
    return max(ids, key=lambda gid: sum(1 for d in _datasets_of(dash, gid).values() if d and d["state"] != "withdrawn")), auds


def preview_info(dash: Dict[str, Any], user: Any, wanted: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """What the studio's audience picker needs; None for anyone but an admin and for an app without ds. widgets."""
    if not isinstance(user, dict) or user.get("role") != "admin" or \
            not any(w.get("type") != "text" and reads_datasets(dash, w.get("query") or "") for w in dash.get("widgets") or []):
        return None
    gid, auds = preview_audience(dash, wanted)
    return {"audience": gid, "audiences": auds}


def _preview_sql(user: Any, dash: Dict[str, Any], widget: Dict[str, Any], params: Optional[Dict[str, Any]], wanted: Optional[str]):
    """(query to run, as-of time) or PortalError / ValueError with a text for the author."""
    from web import dashboard_apps, portal_build
    if not isinstance(user, dict) or user.get("role") != "admin":
        raise PortalError(403, "This widget shows supplier portal data (ds.); only an administrator can preview it in the studio.")
    gid, auds = preview_audience(dash, wanted)
    slug = portal_store.audience_slug(gid) if gid else None
    if not gid or not slug:
        raise PortalError(404, "Choose an existing audience to preview this widget." if auds else "There is no audience yet to preview this widget for.")
    name = next(a["name"] for a in auds if a["id"] == gid)
    declared, query = dash.get("parameters") or [], widget.get("query") or ""
    if widget.get("type") == "text":                                # validation skips a text block's query, so it must never run
        raise PortalError(400, "A text block has no query.")
    datasets = _datasets_of(dict(dash, widgets=[widget]), gid)
    for n, ds in sorted(datasets.items()):
        if ds is None:
            raise PortalError(404, f"The audience {name} has no dataset named {n}.")
        if ds["state"] != "published":
            raise PortalError(404, f"No preview: ds.{n} is not published for {name} (it is {ds['state'].replace('_', ' ')}).")
    validate_portal_app(dict(dash, widgets=[widget], portal={"audiences": [gid]}))      # what a release and every portal query check
    for ds in datasets.values():
        if portal_build.copy_state(ds) != "ok":
            raise PortalError(503, "This data is being updated. Try again in a few minutes.")
    literals = dashboard_apps.resolve_values(None, declared, params or {}, user) if declared else {}
    builds = [portal_build._builds(d["id"], ok_only=True) for d in datasets.values()]
    return (rewrite_ds(dashboard_apps.bind_sql(query, literals) if declared else query, slug),
            min((b or {}).get("finished_at") or 0 for b in builds) or None)


def preview_widget(user: Any, dash: Dict[str, Any], widget: Dict[str, Any], params: Optional[Dict[str, Any]] = None,
                   wanted: Optional[str] = None) -> Dict[str, Any]:
    """A ds. widget in the studio (the result shape of dashboards.execute_widget_query): admins only, under the admin's OWN rights
    and policies (nothing is read that they could not read anyway), from the published copies only, with the portal's checks, row
    limit and timeout. Not a supplier's view: no portal audit row, the query is in the studio's history like any widget's."""
    from web.governance import gateway
    from web.audit import log_query
    query = widget.get("query") or ""
    out: Dict[str, Any] = {"success": False, "query_id": None, "query_executed": query, "columns": [], "rows": [], "row_count": 0,
                           "elapsed_ms": 0, "error": None, "from_cache": False, "masked_columns": [], "portal_preview": True}
    start = time.perf_counter()
    try:
        sql, as_of = _preview_sql(user, dash, widget, params, wanted)
        raw, gov = _govern(user, sql)
        table = _execute(raw, gov, MAX_ROWS)
    except (PortalError, ValueError) as exc:
        return dict(out, error=str(exc))
    rows = [{k: _json_value(v) for k, v in r.items()} for r in table.slice(0, MAX_ROWS).to_pylist()]
    ms = round((time.perf_counter() - start) * 1000, 2)
    qid = log_query(query_text=query, duration_ms=ms, rows_produced=len(rows), status="SUCCESS", client="DASHBOARD")
    return dict(out, success=True, query_id=qid, columns=[{"name": f.name, "type": str(f.type)} for f in table.schema], rows=rows,
                row_count=len(rows), elapsed_ms=ms, truncated=table.num_rows > MAX_ROWS, as_of=as_of,
                masked_columns=gateway.masked_columns_payload(gov))


# ---------------------------------------------------------------- the portal side

def _dash(app_id: str) -> Optional[Dict[str, Any]]:
    from web.dashboards import load_dashboards_store
    return next((x for x in load_dashboards_store() if x["id"] == app_id), None)


def _audience(user: Dict[str, Any]) -> Tuple[str, str]:
    from web import groups
    gid = groups.audience_of(user)
    slug = portal_store.audience_slug(gid) if gid else None
    if not gid or not slug:
        raise PortalError(404, "Nothing is released to you.")
    return gid, slug


def _datasets_of(dash: Dict[str, Any], gid: str) -> Dict[str, Dict[str, Any]]:
    # a withdrawn name can be used again: the dataset in use counts, a withdrawn one only when there is no other (for its state)
    by_name = {d["name"]: d for d in sorted(portal_store.list_datasets(gid), key=lambda d: d["state"] != "withdrawn")}
    names = set()
    for w in dash.get("widgets") or []:
        if w.get("type") != "text":
            try:
                names |= set(referenced_datasets(_probe_sql(w.get("query") or "", dash.get("parameters") or [])))
            except ValueError:
                continue
    return {n: by_name.get(n) for n in names}


def _visible(dash: Optional[Dict[str, Any]], gid: str) -> bool:
    if not dash or gid not in ((dash.get("portal") or {}).get("audiences") or []):
        return False
    ds = _datasets_of(dash, gid)
    return bool(ds) and all(d is not None and d["state"] == "published" for d in ds.values())


def _public_app(dash: Dict[str, Any], gid: Optional[str] = None) -> Dict[str, Any]:
    """The app as the portal page gets it: layout, labels and parameter choices; never a query."""
    params = [{k: p.get(k) for k in ("id", "type", "label", "required", "default", "options") if k in p} for p in dash.get("parameters") or []]
    by_name = _datasets_of(dash, gid) if gid else {}
    widgets = []
    for w in dash.get("widgets") or []:
        pw = {k: w.get(k) for k in ("id", "type", "title", "page", "width", "x_col", "y_col", "unit", "markdown") if w.get(k) is not None}
        if w.get("type") != "text" and gid:
            try:
                names = referenced_datasets(_probe_sql(w.get("query") or "", dash.get("parameters") or []))
                pw["downloadable"] = bool(names) and all((by_name.get(n) or {}).get("downloadable") for n in names)
            except ValueError:
                pw["downloadable"] = False
        widgets.append(pw)
    from web import dashboard_style
    # a published app carries its resolved colours; only the studio (no published folder) still resolves them here. The portal itself
    # never reads the studio's setting (its folder is read-only): an app published without colours gets the Default.
    from web import secrets_store
    colours = dashboard_style.published_colours(dash.get("style"))
    if not colours:
        colours = dashboard_style.resolve(dash, None) if secrets_store.studio_data_readonly() else dashboard_style.resolve(dash)
    return {"id": dash["id"], "name": dash.get("name"), "description": dash.get("description") or "",
            "pages": [{"id": p.get("id"), "title": p.get("title")} for p in dash.get("pages") or []], "parameters": params, "widgets": widgets,
            "style": {"accent": colours["accent"], "palette": colours["palette"]}}


def visible_apps(user: Dict[str, Any]) -> List[Dict[str, Any]]:
    from web.dashboards import load_dashboards_store
    try:
        gid, _ = _audience(user)
    except PortalError:
        return []
    return [{"id": d["id"], "name": d.get("name"), "description": d.get("description") or ""}
            for d in load_dashboards_store() if _visible(d, gid)]


_seen_lock = threading.Lock()
_seen: set = set()


def _once(kind: str, session: str, app_id: str, widget_id: str = "") -> bool:
    key = (kind, session, app_id, widget_id)
    with _seen_lock:
        if key in _seen:
            return False
        if len(_seen) > 50000:
            _seen.clear()
        _seen.add(key)
        return True


def get_app(user: Dict[str, Any], app_id: str, session: str = "") -> Dict[str, Any]:
    gid, _ = _audience(user)
    dash = _dash(app_id)
    if not _visible(dash, gid):
        raise PortalError(404, "App not found.")
    if _once("view", session, app_id):
        portal_store.audit(user, "app_view", audience=gid, detail={"app": app_id})
    return _public_app(dash, gid)


_cache_lock = threading.Lock()
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        _cache.pop(key, None)
        return None


def _cache_put(key: str, value: Dict[str, Any]) -> None:
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time() + CACHE_TTL, value)


_EMPTY_DIR = os.path.join(tempfile.gettempdir(), "dkw_portal_query", "warehouse")


def _connection():
    """A fresh connection with only the `portal` catalog attached (read-only), governance masks installed."""
    import duckrun
    from web.governance import gateway
    os.makedirs(_EMPTY_DIR, exist_ok=True)
    conn = duckrun.connect(_EMPTY_DIR, read_only=True)
    raw = getattr(conn, "con", conn)
    # duckrun sizes DuckDB by the HOST (85% of its RAM, a thread per core), not by the portal's container: a few queries then
    # exceeded the container's memory and process limits. Each query gets PORTAL_QUERY_THREADS (4) and PORTAL_QUERY_MEMORY (512MB).
    threads = max(1, min(64, int(os.getenv("PORTAL_QUERY_THREADS", "4") or 4)))
    memory = os.getenv("PORTAL_QUERY_MEMORY", "512MB").strip()
    if not re.fullmatch(r"\d+(\.\d+)?\s*(KB|MB|GB|KiB|MiB|GiB)", memory, re.I):
        memory = "512MB"
    raw.execute(f"SET threads = {threads}")
    raw.execute(f"SET memory_limit = '{memory}'")
    conn.attach(portal_store.catalog_path(), name=portal_store.CATALOG_ID, read_only=True)
    gateway.ensure_masks(conn)
    return conn


def _json_value(v: Any) -> Any:
    if isinstance(v, (datetime.date, datetime.datetime, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, bytes):
        return None
    if isinstance(v, float) and v != v:
        return None
    return v


def _prepare(user: Dict[str, Any], app_id: str, widget_id: str, params: Optional[Dict[str, Any]]):
    """Checks visibility, the widget, the query (again) and the copies; returns everything needed to run it."""
    from web import dashboard_apps, portal_build
    gid, slug = _audience(user)
    dash = _dash(app_id)
    if not _visible(dash, gid):
        raise PortalError(404, "App not found.")
    w = next((x for x in dash.get("widgets") or [] if x.get("id") == widget_id), None)
    if not w:
        raise PortalError(404, "Widget not found.")
    if w.get("type") == "text":
        return gid, dash, w, None, None, {}
    try:
        validate_portal_app(dash)                                 # again at query time: the stored app may have changed since
    except ValueError as exc:
        raise PortalError(400, f"This widget cannot be shown: {exc}")
    by_name = _datasets_of(dash, gid)                          # the app's datasets (all published: _visible)
    datasets = {n: by_name[n] for n in referenced_datasets(_probe_sql(w.get("query") or "", dash.get("parameters") or []))}   # this widget's
    for ds in datasets.values():
        if portal_build.copy_state(ds) != "ok":
            raise PortalError(503, "This data is being updated. Try again in a few minutes.")
    declared = dash.get("parameters") or []
    try:
        literals = dashboard_apps.resolve_values(None, declared, params or {}, user) if declared else {}
    except dashboard_apps.ParamError as exc:
        raise PortalError(400, str(exc))
    sql = rewrite_ds(dashboard_apps.bind_sql(w.get("query") or "", literals) if declared else (w.get("query") or ""), slug)
    builds = {n: portal_build._builds(d["id"], ok_only=True) for n, d in datasets.items()}
    return gid, dash, w, sql, datasets, builds


def _govern(user: Dict[str, Any], sql: str):
    """Permission check and governance rewrite as the viewer, on a fresh connection; nothing runs yet."""
    from fastapi import HTTPException
    from web import permissions
    from web.governance import gateway
    from web.governance.policies import Principal
    try:
        permissions.enforce_sql_permissions(sql, user, action="READ")
    except HTTPException as exc:
        raise PortalError(403, str(exc.detail))
    conn = _connection()
    raw = getattr(conn, "con", conn)
    gov = gateway.govern_sql(sql, Principal.from_user(user), client="portal", con=raw.cursor())
    if gov.blocked:
        raw.close()
        raise PortalError(403, "This data is not available to you.")
    return raw, gov


def _execute(raw, gov, limit: int):
    timer = threading.Timer(query_timeout(), raw.interrupt)
    timer.start()
    try:
        return raw.sql(f"SELECT * FROM ({gov.sql.strip().rstrip(';')}) AS _w LIMIT {limit + 1}").to_arrow_table()
    except Exception as exc:
        if "interrupt" in str(exc).lower():
            raise PortalError(504, "The query took too long and was stopped.")
        logger.warning(f"portal widget query failed: {exc}")
        raise PortalError(400, "The widget's query failed.")
    finally:
        timer.cancel()
        try:
            raw.close()
        except Exception:
            pass


def run_widget(user: Dict[str, Any], app_id: str, widget_id: str, params: Optional[Dict[str, Any]], session: str = "") -> Dict[str, Any]:
    from web.governance import gateway
    if not QUERY_LIMITER.check(user["id"]):
        raise PortalError(429, "Too many requests. Wait a minute and try again.")
    gid, dash, w, sql, datasets, builds = _prepare(user, app_id, widget_id, params)
    if sql is None:
        return {"columns": [], "rows": [], "row_count": 0, "truncated": False, "as_of": None}
    as_of = min((b or {}).get("finished_at") or 0 for b in builds.values()) or None
    raw, gov = _govern(user, sql)
    # Keyed by the governed SQL, the masks/row filters it was computed under and the copies' builds: a colleague under other
    # predicates, or a rebuilt copy, never gets this result.
    key = hashlib.sha256(json.dumps([app_id, widget_id, gov.sql, gateway.fingerprint(gov),
                                     sorted((n, (b or {}).get("id")) for n, b in builds.items())]).encode()).hexdigest()
    cached = _cache_get(key)
    if cached is None:
        table = _execute(raw, gov, MAX_ROWS)
        truncated = table.num_rows > MAX_ROWS
        table = table.slice(0, MAX_ROWS)
        cached = {"columns": [{"name": f.name, "type": str(f.type)} for f in table.schema],
                  "rows": [{k: _json_value(v) for k, v in r.items()} for r in table.to_pylist()],
                  "row_count": table.num_rows, "truncated": truncated, "as_of": as_of}
        _cache_put(key, cached)
    else:
        raw.close()
    if _once("query", session, app_id, widget_id):
        portal_store.audit(user, "widget_query", audience=gid, detail={"app": app_id, "widget": widget_id})
    return cached


def escape_cell(v: Any) -> Any:
    """A spreadsheet must never read a downloaded value as a formula: text starting with = + - @ tab or CR gets a leading '."""
    if isinstance(v, str) and v.startswith(_ESCAPE):
        return "'" + v
    return v


def export(user: Dict[str, Any], app_id: str, widget_id: str, params: Optional[Dict[str, Any]], fmt: str) -> Tuple[bytes, str, str]:
    fmt = (fmt or "").lower()
    if fmt not in EXPORT_FORMATS:
        raise PortalError(400, "Download as csv, xlsx or parquet.")
    gid, dash, w, sql, datasets, builds = _prepare(user, app_id, widget_id, params)
    if sql is None:
        raise PortalError(400, "A text block has nothing to download.")
    if not all(d.get("downloadable") for d in datasets.values()):
        raise PortalError(403, "This data is not released for download.")
    with _EXPORTING_LOCK:
        if user["id"] in _EXPORTING:
            raise PortalError(429, "A download is already running. Wait for it to finish.")
        _EXPORTING.add(user["id"])
    try:
        return _export_locked(user, app_id, widget_id, fmt, gid, dash, w, sql, datasets)
    finally:
        with _EXPORTING_LOCK:
            _EXPORTING.discard(user["id"])


def _export_locked(user, app_id, widget_id, fmt, gid, dash, w, sql, datasets) -> Tuple[bytes, str, str]:
    if not EXPORT_LIMITER.check(user["id"]):
        raise PortalError(429, "Too many downloads. Try again later.")
    cap = xlsx_max_rows() if fmt == "xlsx" else MAX_EXPORT_ROWS
    raw, gov = _govern(user, sql)
    table = _execute(raw, gov, cap)
    if fmt == "xlsx" and table.num_rows > cap:
        raise PortalError(413, f"Too many rows for an Excel file (more than {cap:,}). Download CSV or Parquet instead.")
    table = table.slice(0, cap)
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{dash.get('name') or 'app'}_{w.get('title') or widget_id}")[:80]
    if fmt == "parquet":
        import pyarrow.parquet as pq
        buf = io.BytesIO()
        pq.write_table(table, buf)
        data = buf.getvalue()
    elif fmt == "csv":
        buf = io.StringIO()
        wr = csv.writer(buf)
        wr.writerow([escape_cell(c) for c in table.column_names])
        for r in table.to_pylist():
            wr.writerow([escape_cell(_json_value(r[c])) for c in table.column_names])
        data = buf.getvalue().encode("utf-8")
    else:
        import openpyxl
        from openpyxl.cell import WriteOnlyCell
        wb = openpyxl.Workbook(write_only=True)          # rows are streamed to the file, not kept as cell objects in memory
        ws = wb.create_sheet()

        def cells(values):
            out = []
            for v in values:
                cell = WriteOnlyCell(ws, value=v)
                if isinstance(v, str):
                    cell.data_type = "s"                 # never a formula, whatever the text
                out.append(cell)
            return out
        ws.append(cells([escape_cell(c) for c in table.column_names]))
        for batch in table.to_batches(max_chunksize=10_000):
            for r in batch.to_pylist():
                ws.append(cells([escape_cell(_json_value(r[c])) for c in table.column_names]))
        buf = io.BytesIO()
        wb.save(buf)
        data = buf.getvalue()
    for n, d in datasets.items():
        portal_store.audit(user, "export", audience=gid, dataset=d["id"], detail={"app": app_id, "widget": widget_id, "format": fmt, "rows": table.num_rows})
    return data, EXPORT_FORMATS[fmt], f"{name}.{fmt}"
