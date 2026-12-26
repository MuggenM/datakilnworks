"""
What the supplier portal may read: the studio PUBLISHES it into a folder of its own (design
docs/superpowers/specs/2026-12-14-portal-published-folder-design.md). The portal's container mounts that folder read-only as its
WAREHOUSE_DIR, plus the released copies at `.portal` and its own store (web/portal_state.py), and nothing else of the studio's.

`DKW_PORTAL_DATA_DIR` (compose: volume `dkw-portal-data`; unset = nothing is published, e.g. in tests that run both apps in one process):
  .metadata/auth.db         supplier accounts, audiences and members, grants on the `portal` catalog, open enrolment links (hash), passkey
                            policy, revoked passkey models, address allowlist, the suppliers' network policies
  .metadata/portal.db       audiences; published datasets (name, columns, downloadable); per dataset the last good build and whether its
                            copy may be served (`portal_copy_state`)
  .metadata/governance.db   the rules version, tags on `portal.*`, the policies on those tags, attributes of audiences and suppliers
  .metadata/dashboards.json the released apps, for the audiences that can see them
  .metadata/catalogs.json   the `portal` catalog
  published.json            time, number and the digest of each file

EVERYTHING HERE IS AN ALLOW-LIST: a table, column or field is in the folder only because it is named below. A new one the portal needs is
added here, after asking what it tells an outsider who can read the whole folder. Leaving out an exemption, a grant or a value can only
make the portal stricter.

`publish()` builds all files as temporary files and renames them into place when every one is ready; a failure changes nothing, not even the
time, so the portal closes by itself after PORTAL_DATA_MAX_AGE seconds (120; `is_current`, the gate in web/portal.py). `start()` runs it in
a thread of the studio: within half a second of a change to one of the studio's files, and every 5 seconds anyway. The studio decides
whether a copy may be served and notes the rules version it was decided under; the portal serves it only under that version
(`published_copy_state`), so two files that do not belong together for a moment are "being updated", never a wrong answer.
"""

import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("localspark.portal_publish")

STAMP = "published.json"
INTERVAL = 5.0                      # seconds between two publications without a change
POLL = 0.5                          # seconds between two looks at the studio's files
CLOCK_SKEW = 60                     # a stamp further in the future than this is not believed
DEFAULT_MAX_AGE = 120

Table = Tuple[str, List[str], List[Dict[str, Any]]]          # (CREATE statement, published columns, rows)


def data_dir() -> Optional[str]:
    """The folder the studio publishes into, or None when nothing is published (or in the portal's own process)."""
    from web.secrets_store import studio_data_readonly
    d = (os.getenv("DKW_PORTAL_DATA_DIR") or "").strip()
    return d if d and not studio_data_readonly() else None


# ---------------------------------------------------------------- the studio side: what is published

def _connect_ro(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only = ON")
    c.execute("BEGIN")                                        # every SELECT of this connection sees the same state
    return c


def _table(c: sqlite3.Connection, name: str, columns: List[str], where: str = "0", params: tuple = (),
           change: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None) -> Table:
    """One table with the studio's own schema, holding only `columns` of the rows `where` selects."""
    ddl = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    if ddl is None:
        raise RuntimeError(f"the table {name} does not exist")
    info = c.execute(f'PRAGMA table_info("{name}")').fetchall()
    known = {r["name"] for r in info}
    missing = [x for x in columns if x not in known]
    if missing:
        raise RuntimeError(f"the table {name} has no column {', '.join(missing)}")
    rows = [dict(r) for r in c.execute(f'SELECT {", ".join(columns)} FROM "{name}" WHERE {where} ORDER BY {", ".join(columns[:2])}', params)] if columns else []
    if change:
        rows = [change(r) for r in rows]
    # a column that must have a value but is not published gets an empty one
    blanks = {r["name"]: (0 if "INT" in (r["type"] or "").upper() else "") for r in info
              if r["notnull"] and r["dflt_value"] is None and r["name"] not in columns}
    return ddl["sql"], list(columns) + list(blanks), [{**r, **blanks} for r in rows]


def _marks(values) -> str:
    return ",".join("?" * len(values)) or "NULL"


def _only_cidrs(text: Optional[str]) -> str:
    return json.dumps([{"cidr": e["cidr"] if isinstance(e, dict) else e} for e in json.loads(text or "[]")])


def _auth(c: sqlite3.Connection, now: int) -> Tuple[Dict[str, Table], Dict[str, str], List[str]]:
    """The tables of auth.db, the suppliers ({id: username}) and the audiences' group ids."""
    suppliers = {r["id"]: r["username"] for r in c.execute("SELECT id, username FROM users WHERE role = 'external' AND deleted_at IS NULL")}
    audiences = [r["id"] for r in c.execute("SELECT id FROM user_groups WHERE kind = 'audience' ORDER BY id")]
    sup, aud = tuple(suppliers), tuple(audiences)
    out = {
        "users": _table(c, "users", ["id", "username", "display_name", "role", "is_active", "created_at", "auth_source", "password_changed_at",
                                     "passwordless", "expires_at"], "role = 'external' AND deleted_at IS NULL"),
        "user_groups": _table(c, "user_groups", ["id", "name", "description", "kind"], "kind = 'audience'"),
        "user_group_members": _table(c, "user_group_members", ["group_id", "user_id"],
                                     f"group_id IN ({_marks(aud)}) AND user_id IN ({_marks(sup)})", aud + sup),
        "resource_grants": _table(c, "resource_grants", ["id", "resource_type", "resource_id", "principal_type", "principal_id", "permission"],
                                  f"resource_type IN ('schema', 'table') AND resource_id LIKE 'portal.%' AND principal_type = 'group' AND principal_id IN ({_marks(aud)})", aud),
        "catalog_permissions": _table(c, "catalog_permissions", []),
        "webauthn_credentials": _table(c, "webauthn_credentials", []),         # the suppliers' own are in the portal's store
        "webauthn_enrollments": _table(c, "webauthn_enrollments", ["id", "user_id", "expires", "created_at"],
                                       f"used_at IS NULL AND expires >= ? AND user_id IN ({_marks(sup)})", (now,) + sup),
        "webauthn_policy": _table(c, "webauthn_policy", ["id", "mode", "allowed", "roots_pem", "hardware_roles"], "1", (),
                                  lambda r: {**r, "hardware_roles": json.dumps([x for x in json.loads(r["hardware_roles"] or "[]") if x == "external"])}),
        "fido_mds_entries": _table(c, "fido_mds_entries", ["aaguid", "status", "revoked"], "revoked = 1"),
        "ip_allowlist": _table(c, "ip_allowlist", ["id", "mode", "rules", "trusted_proxies"], "id = 1", (),
                               lambda r: {**r, "rules": _only_cidrs(r["rules"]), "trusted_proxies": _only_cidrs(r["trusted_proxies"])}),
        "network_policies": _table(c, "network_policies", ["id", "principal_type", "principal_id", "rules"],
                                   f"principal_type = 'user' AND principal_id IN ({_marks(sup)})", sup,
                                   lambda r: {**r, "rules": _only_cidrs(r["rules"])}),
    }
    return out, suppliers, audiences


_COLUMN_GRANT_TAG = "sql_grant_column"                        # its value is the source column's full name (web/column_grants.py)


def _tag_value(key: str, value: Optional[str]) -> Optional[str]:
    """A column grant's tag names a source table: the portal only compares it, so it gets a digest, the same on the tag and the policy."""
    if key == _COLUMN_GRANT_TAG and value:
        return "c:" + hashlib.sha256(value.encode()).hexdigest()[:32]
    return value


def _governance(c: sqlite3.Connection, suppliers: Dict[str, str], audiences: List[str]) -> Dict[str, Table]:
    names, aud = tuple(suppliers.values()), tuple(audiences)
    keys = tuple(r[0] for r in c.execute("SELECT DISTINCT tag_key FROM object_tags WHERE catalog = 'portal' AND orphaned = 0 ORDER BY 1"))

    def policy(r: Dict[str, Any]) -> Dict[str, Any]:
        keep = lambda col, allowed: json.dumps([x for x in json.loads(r[col] or "[]") if x in allowed])
        return {**r, "tag_value": _tag_value(r["tag_key"], r["tag_value"]), "except_roles": keep("except_roles", ("external",)),
                "except_users": keep("except_users", names), "except_groups": keep("except_groups", aud)}
    common = ["id", "tag_key", "tag_value", "except_roles", "except_users", "except_groups", "priority", "enabled"]
    on_keys = f"enabled = 1 AND tag_key IN ({_marks(keys)})"

    def policies(name: str, own: List[str]) -> Table:
        ddl, cols, rows = _table(c, name, common + own, on_keys, keys, policy)
        return ddl, cols, [{**r, "name": r["id"]} for r in rows]                        # the names are the studio's own words
    return {
        "governance_meta": _table(c, "governance_meta", ["key", "value"], "key IN ('version', 'portal_copy_bumps')"),
        "tag_definitions": _table(c, "tag_definitions", ["tag_key"], f"tag_key IN ({_marks(keys)})", keys),
        "object_tags": _table(c, "object_tags", ["id", "catalog", "schema_name", "table_name", "column_name", "tag_key", "tag_value", "source"],
                              "catalog = 'portal' AND orphaned = 0", (), lambda r: {**r, "tag_value": _tag_value(r["tag_key"], r["tag_value"])}),
        "masking_policies": policies("masking_policies", ["mask_type", "mask_expr", "applies_to_types"]),
        "row_policies": policies("row_policies", ["filter_column", "filter_mode", "attribute_key", "filter_expr"]),
        "principal_attributes": _table(c, "principal_attributes", ["id", "principal_type", "principal_value", "attribute_key", "attribute_value"],
                                       f"(principal_type = 'group' AND principal_value IN ({_marks(aud)})) OR (principal_type = 'user' AND principal_value IN ({_marks(names)})) "
                                       "OR (principal_type = 'role' AND principal_value = 'external')", aud + names),
    }


_COPY_STATE_DDL = "CREATE TABLE portal_copy_state (dataset_id TEXT PRIMARY KEY, state TEXT NOT NULL, rules_version INTEGER NOT NULL)"


def _portal_db(c: sqlite3.Connection, audiences: List[str], states: Dict[str, str], version: int) -> Dict[str, Table]:
    aud, ds = tuple(audiences), tuple(states)
    return {
        "portal_audiences": _table(c, "portal_audiences", ["group_id", "slug", "created_at"], f"group_id IN ({_marks(aud)})", aud),
        "portal_datasets": _table(c, "portal_datasets", ["id", "name", "audience_group_id", "columns", "downloadable", "state"],
                                  f"state = 'published' AND id IN ({_marks(ds)})", ds),
        "portal_builds": _table(c, "portal_builds", ["id", "dataset_id", "started_at", "finished_at", "status"],
                                f"id IN (SELECT MAX(id) FROM portal_builds WHERE status = 'ok' AND dataset_id IN ({_marks(ds)}) GROUP BY dataset_id)", ds),
        "portal_copy_state": (_COPY_STATE_DDL, ["dataset_id", "state", "rules_version"],
                              [{"dataset_id": d, "state": s, "rules_version": version} for d, s in sorted(states.items())]),
    }


_APP_FIELDS = ("id", "name", "description", "pages")
_PARAM_FIELDS = ("id", "type", "label", "required", "default", "options")
_WIDGET_FIELDS = ("id", "type", "title", "page", "width", "x_col", "y_col", "unit", "markdown", "query")


def _style(d: Dict[str, Any], org: Any) -> Dict[str, Any]:
    """The colours the portal draws the app's charts with: only the resolved accent and palette, never the stored setting."""
    from web import dashboard_style
    c = dashboard_style.resolve(d, org)
    return {"accent": c["accent"], "palette": c["palette"]}


def _apps() -> List[Dict[str, Any]]:
    """The released apps that pass the portal's own checks, each for the audiences that can see it now. Queries read `ds.` datasets only."""
    from web import dashboards, portal_apps
    if not os.path.exists(dashboards.DASHBOARDS_FILE):
        return []
    with open(dashboards.DASHBOARDS_FILE, encoding="utf-8") as f:
        stored = json.load(f).get("dashboards", [])           # not load_dashboards_store: it answers with the samples when the file is unreadable
    from web import dashboard_style
    org = dashboard_style.org_style()
    out = []
    for d in stored:
        auds = [g for g in (d.get("portal") or {}).get("audiences") or [] if portal_apps._visible(d, g)]
        if not auds:
            continue
        try:
            portal_apps.validate_portal_app(d)
        except ValueError:
            continue
        widgets = [{k: w[k] for k in _WIDGET_FIELDS if w.get(k) is not None and not (k == "query" and w.get("type") == "text")} for w in d.get("widgets") or []]
        out.append({**{k: d[k] for k in _APP_FIELDS if k in d}, "pages": [{"id": p.get("id"), "title": p.get("title")} for p in d.get("pages") or []],
                    "parameters": [{k: p[k] for k in _PARAM_FIELDS if k in p} for p in d.get("parameters") or []], "filters": [], "widgets": widgets,
                    "portal": {"audiences": auds}, "style": _style(d, org)})
    return out


def collect() -> Dict[str, Any]:
    """Everything that is published, as {file: {table: Table}} for the databases and {file: JSON value} for the others."""
    from web import auth, fido_mds, groups, ip_allowlist, portal_build, portal_store
    from web.governance import store
    ip_allowlist.init_db()                                    # tables their modules make on first use
    fido_mds.init_db()
    groups._conn().close()
    store.init_governance_db()
    portal_store.init_portal_db()
    now = int(time.time())
    version = store.get_version()                              # BEFORE the copy states: a rule that changes meanwhile makes them not match
    states = {ds["id"]: portal_build.copy_state(ds) for ds in portal_store.list_datasets() if ds["state"] == "published"}
    apps = _apps()
    a = _connect_ro(auth.AUTH_DB_FILE)
    g = _connect_ro(store.GOV_DB_PATH)
    p = _connect_ro(portal_store.db_path())
    try:
        accounts, suppliers, audiences = _auth(a, now)
        return {"auth.db": accounts, "governance.db": _governance(g, suppliers, audiences), "portal.db": _portal_db(p, audiences, states, version),
                "dashboards.json": {"dashboards": apps},
                "catalogs.json": {"catalogs": [{"id": portal_store.CATALOG_ID, "name": "Released data", "path": portal_store.catalog_path(), "is_default": False, "read_only": True}]}}
    finally:
        for c in (a, g, p):
            c.close()


# ---------------------------------------------------------------- the studio side: writing it

def _write_sqlite(path: str, tables: Dict[str, Table]) -> None:
    c = sqlite3.connect(path)
    try:
        with c:
            for name, (ddl, cols, rows) in tables.items():
                c.execute(ddl)
                for r in rows:
                    c.execute(f'INSERT INTO "{name}" ({", ".join(cols)}) VALUES ({_marks(cols)})', [r[x] for x in cols])
    finally:
        c.close()


def _write_json(path: str, value: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, sort_keys=True)


def _read_stamp(root: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(root, STAMP), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


# The order the files are renamed in: the rules first. Between two renames the rules versions do not match and the portal answers 503.
_ORDER = ("governance.db", "auth.db", "portal.db", "catalogs.json", "dashboards.json")


def publish() -> Dict[str, Any]:
    """Writes the folder; only files whose content changed are replaced, the stamp always. Raises on any failure, having changed nothing."""
    root = data_dir()
    if not root:
        return {"published": False}
    from web.kernel_isolation import share_with_portal
    meta = os.path.join(root, ".metadata")
    for d in (root, meta, os.path.join(root, ".portal")):     # .portal: where the copies are mounted in the portal's container
        os.makedirs(d, mode=0o750, exist_ok=True)
        share_with_portal(d, 0o750)
    lock = open(os.open(os.path.join(root, ".publish.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")
    tmp: List[Tuple[str, str]] = []
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)                       # the init container and the studio (or its --reload successor)
        for d in (root, meta):                                 # left by a process that was killed while publishing
            for f in os.listdir(d):
                if ".tmp-" in f:
                    os.remove(os.path.join(d, f))
        data = collect()
        last = _read_stamp(root)
        have = last.get("files") if isinstance(last.get("files"), dict) else {}
        files = {name: _digest(data[name]) for name in _ORDER}
        changed = [n for n in _ORDER if have.get(n) != files[n] or not os.path.isfile(os.path.join(meta, n))]

        def prepare(dst: str, write: Callable, value: Any) -> None:
            t = f"{dst}.tmp-{uuid.uuid4().hex[:8]}"
            tmp.append((t, dst))
            write(t, value)
            share_with_portal(t, 0o640)
        for n in changed:
            prepare(os.path.join(meta, n), _write_sqlite if n.endswith(".db") else _write_json, data[n])
        number = last.get("number")
        prepare(os.path.join(root, STAMP), _write_json, {"at": time.time(), "number": (number if isinstance(number, int) else 0) + 1, "files": files})
        while tmp:
            os.replace(*tmp[0])
            tmp.pop(0)
        return {"published": True, "changed": changed}
    finally:
        for t, _ in tmp:
            try:
                os.remove(t)
            except OSError:
                pass
        lock.close()


def publish_at_start() -> None:
    """The init container's step: the portal's container, which starts next, finds its folder and mount points. A failure is only logged (the
    studio must start, and publishes again itself); until then the portal answers "being updated"."""
    try:
        publish()
    except Exception as exc:
        logger.error(f"the supplier portal's data could not be published: {type(exc).__name__}: {exc}", exc_info=True)


_thread: Optional[threading.Thread] = None


def _signature() -> tuple:
    """Changes whenever one of the files a publication is made from does."""
    from web import auth, brand_customization, dashboards, portal_store
    from web.governance import store
    out = []
    for p in (auth.AUTH_DB_FILE, store.GOV_DB_PATH, portal_store.db_path(), dashboards.DASHBOARDS_FILE, brand_customization.BRAND_CONFIG_FILE):
        for q in (p, p + "-wal"):
            try:
                st = os.stat(q)
                out.append((st.st_ino, st.st_size, st.st_mtime_ns))
            except OSError:
                out.append(None)
    return tuple(out)


def _loop() -> None:
    seen, done, warned = None, 0.0, 0.0
    while True:
        try:
            now = _signature()                                 # taken before the publication: a change during it starts another one
            if now != seen or time.monotonic() - done >= INTERVAL:
                publish()
                seen, done = now, time.monotonic()
        except Exception as exc:
            seen, done = None, time.monotonic()
            if time.monotonic() - warned > 60 or not warned:
                warned = time.monotonic()
                logger.error(f"the supplier portal's data could not be published; the portal closes when the last publication is {DEFAULT_MAX_AGE} s old: "
                             f"{type(exc).__name__}: {exc}", exc_info=True)
            time.sleep(1)
        time.sleep(POLL)


def start() -> None:
    """Starts the publisher (once per process; a thread, so neither a slow request nor the event loop can delay it into closing the portal)."""
    global _thread
    if data_dir() and (_thread is None or not _thread.is_alive()):
        _thread = threading.Thread(target=_loop, name="portal-publish", daemon=True)
        _thread.start()


# ---------------------------------------------------------------- the portal side

def max_age() -> float:
    try:
        return max(10.0, float(os.getenv("PORTAL_DATA_MAX_AGE", str(DEFAULT_MAX_AGE))))
    except ValueError:
        return float(DEFAULT_MAX_AGE)


def is_current() -> bool:
    """May the portal answer from its data? Always in a process that reads the studio's own files (both apps in one test process); in the
    portal's container (DKW_STUDIO_DATA_READONLY) only while the publication is there, readable and younger than PORTAL_DATA_MAX_AGE."""
    from web.secrets_store import studio_data_readonly
    if not studio_data_readonly():
        return True
    at = _read_stamp(os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")).get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return False
    return -CLOCK_SKEW <= time.time() - at <= max_age()


def published_copy_state(dataset: Dict[str, Any]) -> str:
    """portal_build.copy_state for the portal's process: the studio's answer, if it was given under the rules version in force here."""
    from web import portal_store
    from web.governance import store
    c = portal_store._conn()
    try:
        r = c.execute("SELECT state, rules_version FROM portal_copy_state WHERE dataset_id = ?", (dataset["id"],)).fetchone()
    finally:
        c.close()
    if r is None or not os.path.isdir(os.path.join(portal_store.copy_location(dataset), "_delta_log")):
        return "missing"
    if r["state"] == "ok" and r["rules_version"] != store.get_version():
        return "stale"
    return r["state"]
