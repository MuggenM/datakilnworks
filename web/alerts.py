import hashlib
import json
import os
import re
import time
import uuid
import sqlite3
import datetime
import asyncio
import logging

import duckdb
from typing import Optional, Dict, Any, List, Union

from web.audit import get_db_connection, WAREHOUSE_DIR
from web.saved_queries import access_level as saved_query_access, get_saved_query
from web.warehouses import apply_warehouse_limits, sync_catalogs_with_duckrun

logger = logging.getLogger("localspark.alerts")

_running_alert_checks = set()


def init_alerts_db():
    """Initializes sql_alerts and alert_evaluations tables in history.db and seeds initial defaults if empty."""
    try:
        with get_db_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sql_alerts (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    query_id TEXT DEFAULT NULL,
                    custom_query TEXT DEFAULT NULL,
                    warehouse_id TEXT DEFAULT 'wh_starter',
                    catalog TEXT DEFAULT 'warehouse',
                    schema_name TEXT DEFAULT 'dbo',
                    target_column TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    threshold_value TEXT NOT NULL,
                    schedule_interval TEXT NOT NULL DEFAULT '5m',
                    notify_on_state_change_only INTEGER NOT NULL DEFAULT 1,
                    is_enabled INTEGER NOT NULL DEFAULT 1,
                    is_muted INTEGER NOT NULL DEFAULT 0,
                    is_shared INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL DEFAULT 'UNKNOWN',
                    last_evaluated_at TEXT DEFAULT NULL,
                    last_value TEXT DEFAULT NULL,
                    last_error TEXT DEFAULT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_user ON sql_alerts(user_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_state ON sql_alerts(state);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_enabled ON sql_alerts(is_enabled);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS alert_evaluations (
                    id TEXT PRIMARY KEY,
                    alert_id TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    evaluated_at TEXT NOT NULL,
                    observed_value TEXT,
                    threshold_value TEXT,
                    state TEXT NOT NULL,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    error_message TEXT DEFAULT NULL,
                    FOREIGN KEY (alert_id) REFERENCES sql_alerts(id) ON DELETE CASCADE
                );
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_evaluations_alert_id 
                ON alert_evaluations(alert_id, evaluated_at DESC);
            """)

            # SHA-256 of the saved query's text when the alert was last saved with it (see _query_text)
            if "saved_query_sha" not in {r[1] for r in conn.execute("PRAGMA table_info(sql_alerts);")}:
                conn.execute("ALTER TABLE sql_alerts ADD COLUMN saved_query_sha TEXT DEFAULT NULL;")
            if "notifications" not in {r[1] for r in conn.execute("PRAGMA table_info(sql_alerts);")}:
                conn.execute("ALTER TABLE sql_alerts ADD COLUMN notifications TEXT DEFAULT NULL;")

            # Check if seeding defaults is needed
            cur = conn.execute("SELECT COUNT(*) FROM sql_alerts;")
            count = cur.fetchone()[0]
            if count == 0:
                _seed_default_alerts(conn)
            _replace_untouched_samples(conn)
    except Exception as e:
        logger.error(f"Failed to initialize alerts database: {e}")


# The seeded sample alerts bring their own made-up DEMO data in the query, so they run on any warehouse (one ends OK, two
# TRIGGERED). Older versions queried demo tables only a development warehouse had (dim_products, silver_employees,
# silver_telemetry); an untouched alert of that version (same name and query) is replaced at start, a changed one is kept.
SAMPLE_ALERTS = {
    "alt_low_stock_watch": {
        "name": "DEMO: Product low stock",
        "description": "DEMO data built into the query: counts products below the reorder level of 25 units.",
        "query": "WITH products AS (SELECT i AS product_id, CAST((i * 37) % 300 AS INTEGER) AS stock_qty FROM range(1, 61) AS t(i)) "
                 "SELECT COUNT(*) AS low_stock_items FROM products WHERE stock_qty < 25;",
        "old": ("Critical Product Low Stock Alert", "SELECT COUNT(*) AS low_stock_items FROM dim_products WHERE stock_qty < 25;"),
    },
    "alt_payroll_cap_monitor": {
        "name": "DEMO: Payroll outlier",
        "description": "DEMO data built into the query: fires when a base salary is above $150,000.",
        "query": "WITH employees AS (SELECT i AS employee_id, CASE WHEN i = 77 THEN 162000 "
                 "ELSE CAST(52000 + ((i * 7919) % 98000) AS INTEGER) END AS salary FROM range(1, 121) AS t(i)) "
                 "SELECT MAX(salary) AS max_salary FROM employees;",
        "old": ("Executive Payroll Outlier Breach", "SELECT MAX(salary) AS max_salary FROM silver_employees;"),
    },
    "alt_sensor_temp_critical": {
        "name": "DEMO: Sensor temperature",
        "description": "DEMO data built into the query: fires when a sensor reads above 85 °C.",
        "query": "WITH readings AS (SELECT i AS reading_id, ROUND(40 + (i * 13) % 45 + (i % 10) / 10.0, 1) AS temp_c FROM range(1, 501) AS t(i)) "
                 "SELECT MAX(temp_c) AS max_temp FROM readings;",
        "old": ("Lakehouse Sensor Temp Critical Spikes", "SELECT MAX(temp_c) AS max_temp FROM silver_telemetry;"),
    },
}
SAMPLE_ALERT_IDS = frozenset(SAMPLE_ALERTS)


def _replace_untouched_samples(conn: sqlite3.Connection) -> None:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for aid, spec in SAMPLE_ALERTS.items():
        old_name, old_query = spec["old"]
        cur = conn.execute(
            "UPDATE sql_alerts SET name = ?, description = ?, custom_query = ?, state = 'UNKNOWN', last_value = NULL, "
            "last_error = NULL, last_evaluated_at = NULL, updated_at = ? WHERE id = ? AND name = ? AND custom_query = ? AND query_id IS NULL",
            (spec["name"], spec["description"], spec["query"], now_str, aid, old_name, old_query))
        if cur.rowcount:
            logger.info("Replaced the old sample alert %s by its DEMO version", aid)


def _seed_default_alerts(conn: sqlite3.Connection):
    """Seeds starter alerts showcasing inventory health, payroll audits, and IoT sensor limits."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    defaults = [
        (
            "alt_low_stock_watch",
            "admin",
            SAMPLE_ALERTS["alt_low_stock_watch"]["name"],
            SAMPLE_ALERTS["alt_low_stock_watch"]["description"],
            None,
            SAMPLE_ALERTS["alt_low_stock_watch"]["query"],
            "wh_starter",
            "warehouse",
            "dbo",
            "low_stock_items",
            ">",
            "0",
            "5m",
            1,
            1,
            0,
            1,
            "UNKNOWN",
            None,
            None,
            None,
            now_str,
            now_str,
        ),
        (
            "alt_payroll_cap_monitor",
            "admin",
            SAMPLE_ALERTS["alt_payroll_cap_monitor"]["name"],
            SAMPLE_ALERTS["alt_payroll_cap_monitor"]["description"],
            None,
            SAMPLE_ALERTS["alt_payroll_cap_monitor"]["query"],
            "wh_starter",
            "warehouse",
            "dbo",
            "max_salary",
            ">",
            "150000",
            "15m",
            1,
            1,
            0,
            1,
            "UNKNOWN",
            None,
            None,
            None,
            now_str,
            now_str,
        ),
        (
            "alt_sensor_temp_critical",
            "admin",
            SAMPLE_ALERTS["alt_sensor_temp_critical"]["name"],
            SAMPLE_ALERTS["alt_sensor_temp_critical"]["description"],
            None,
            SAMPLE_ALERTS["alt_sensor_temp_critical"]["query"],
            "wh_starter",
            "warehouse",
            "dbo",
            "max_temp",
            ">",
            "85.0",
            "1m",
            1,
            1,
            0,
            1,
            "UNKNOWN",
            None,
            None,
            None,
            now_str,
            now_str,
        ),
    ]
    try:
        conn.executemany("""
            INSERT INTO sql_alerts (
                id, user_id, name, description, query_id, custom_query,
                warehouse_id, catalog, schema_name, target_column, operator,
                threshold_value, schedule_interval, notify_on_state_change_only,
                is_enabled, is_muted, is_shared, state, last_evaluated_at,
                last_value, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, defaults)
        logger.info("Successfully seeded default SQL alerts.")
    except Exception as e:
        logger.error(f"Failed to seed default alerts: {e}")


# Initialize tables on import
init_alerts_db()


def evaluate_condition(observed_val: Any, operator: str, threshold: str) -> bool:
    """
    Evaluates observed value against threshold using the specified operator.
    Returns True if the alert condition is BREACHED (trigger state), False otherwise.
    """
    op = (operator or "").strip().lower()

    # Null checks
    if op in ("is_null", "null"):
        return observed_val is None or str(observed_val).strip().lower() in ("none", "null", "nan", "")
    if op in ("is_not_null", "not_null"):
        return observed_val is not None and str(observed_val).strip().lower() not in ("none", "null", "nan", "")

    if observed_val is None:
        return False

    # Attempt numeric comparison
    try:
        obs_num = float(observed_val)
        thresh_num = float(threshold)
        if op in (">", "gt"):
            return obs_num > thresh_num
        elif op in (">=", "gte"):
            return obs_num >= thresh_num
        elif op in ("<", "lt"):
            return obs_num < thresh_num
        elif op in ("<=", "lte"):
            return obs_num <= thresh_num
        elif op in ("==", "=", "eq"):
            return obs_num == thresh_num
        elif op in ("!=", "<>", "neq"):
            return obs_num != thresh_num
    except (ValueError, TypeError):
        pass

    # Fallback to string comparison
    obs_str = str(observed_val).strip()
    thresh_str = str(threshold).strip()
    if op in ("==", "=", "eq"):
        return obs_str.lower() == thresh_str.lower()
    elif op in ("!=", "<>", "neq"):
        return obs_str.lower() != thresh_str.lower()
    elif op in (">", "gt"):
        return obs_str > thresh_str
    elif op in (">=", "gte"):
        return obs_str >= thresh_str
    elif op in ("<", "lt"):
        return obs_str < thresh_str
    elif op in ("<=", "lte"):
        return obs_str <= thresh_str

    return False


class AlertError(ValueError):
    """A refusal whose text can be shown to the caller."""


def access_level(alert: Dict[str, Any], user: Dict[str, Any]) -> Optional[str]:
    """manage (the owner or an admin) | view (shared with everyone) | None."""
    name = user.get("username")
    if user.get("role") == "admin" or (name and name == alert.get("user_id")):
        return "manage"
    return "view" if alert.get("is_shared") else None


NOTIFY_ROLES = ("admin", "power_user")                  # who may make the studio send messages (the same as its send routes)


def _rules(alert: Dict[str, Any]) -> List[Dict[str, str]]:
    raw = alert.get("notifications")
    try:
        return json.loads(raw) if isinstance(raw, str) and raw else (raw or [])
    except ValueError:
        return []


def clean_notifications(rules: Any, user: Dict[str, Any], stored: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    """[{channel: email|slack|webhook, target}] as it is stored; AlertError when invalid, PermissionError for who may not send."""
    out: List[Dict[str, str]] = []
    for rule in rules or []:
        channel, target = str((rule or {}).get("channel") or ""), str((rule or {}).get("target") or "").strip()
        if channel not in ("email", "slack", "webhook") or len(target) > 500 or any(ord(c) < 32 for c in target):
            raise AlertError("A notification needs a channel (email, slack or webhook) and a valid target.")
        if channel == "email":
            addresses = [a.strip() for a in target.split(",") if a.strip()]
            if not addresses or len(addresses) > 20 or any(not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", a) for a in addresses):
                raise AlertError("An email notification needs one to twenty valid addresses.")
            target = ", ".join(addresses)
        elif channel == "webhook" and not target:
            raise AlertError("Choose the webhook to notify.")
        out.append({"channel": channel, "target": target})
    if len(out) > 5:
        raise AlertError("An alert can have at most five notifications.")
    if out and out != (stored or []) and user.get("role") not in NOTIFY_ROLES:
        raise PermissionError("Only administrators and power users can set notifications.")
    return out


def _send_notifications(alert: Dict[str, Any], old_state: str, new_state: str) -> None:
    """One message per rule when the state changes (a first OK is not news), or at every triggered check when asked for. It goes to
    other services, so it carries the name, the state and the condition, never a value or an error text."""
    rules = _rules(alert)
    changed = new_state != old_state and not (new_state == "OK" and old_state not in ("TRIGGERED", "ERROR"))
    if not rules or alert.get("is_muted") or not (changed or (new_state == "TRIGGERED" and not alert.get("notify_on_state_change_only", 1))):
        return
    try:
        allowed = _owner_account(alert.get("user_id")).get("role") in NOTIFY_ROLES
    except AlertError:
        allowed = False
    if not allowed:                          # the owner may not send messages (any more): recorded, nothing sent
        from web import deliveries
        deliveries.record_refused(rules, {"source": "alert", "source_id": alert.get("id", ""), "owner": alert.get("user_id") or ""})
        return
    import html
    title = f"Alert {alert.get('name')}: {new_state}".replace("\n", " ").replace("\r", " ")
    text = (f"Alert '{alert.get('name')}' is {new_state} (it was {old_state}). "
            f"Condition: {alert.get('target_column')} {alert.get('operator')} {alert.get('threshold_value')}.")
    delivery = {"source": "alert", "source_id": alert.get("id", ""), "owner": alert.get("user_id") or ""}
    for rule in rules:
        try:
            if rule["channel"] == "email":
                from web import email_reports
                res = email_reports.send_email([a.strip() for a in rule["target"].split(",")], title, f"<p>{html.escape(text)}</p>", text,
                                               delivery=delivery)
            elif rule["channel"] == "slack":
                from web import slack_integration
                res = slack_integration.send_notification(text, webhook_id=rule["target"] or None, title=title,
                                                          color="#36a64f" if new_state == "OK" else "#d9534f", delivery=delivery)
            else:
                from web import webhook_alerts
                res = webhook_alerts.send_webhook(rule["target"], title, text, data={"alert_id": alert["id"], "state": new_state},
                                                  severity="info" if new_state == "OK" else "error", delivery=delivery)
            if not (res or {}).get("success"):
                logger.warning(f"Alert {alert['id']}: the {rule['channel']} notification was not delivered")
        except Exception as exc:
            logger.warning(f"Alert {alert['id']}: the {rule['channel']} notification failed ({type(exc).__name__})")


def public_view(alert: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    """The alert as `user` may see it. Values and errors are computed with the OWNER's rights (masks, row filters, catalogs), and an
    error can quote data, so someone it is only shared with gets the status without them."""
    manage = access_level(alert, user) == "manage"
    out = {k: v for k, v in alert.items() if k != "saved_query_sha"}
    out["notifications"] = _rules(alert) if manage else []
    if not manage:
        out["last_value"] = out["last_error"] = None
    if "evaluations" in out:
        out["evaluations"] = public_evaluations(out["evaluations"], manage)
    out["can_manage"] = manage
    return out


def public_evaluations(evaluations: List[Dict[str, Any]], manage: bool) -> List[Dict[str, Any]]:
    return evaluations if manage else [{**e, "observed_value": None, "error_message": None} for e in evaluations]


def _owner_account(username: Optional[str]) -> Dict[str, Any]:
    """The account whose rights a check has, resolved at every check. No active studio account (unknown, deactivated, deleted, a
    supplier, a release approver, an internal name such as `system`) means no check, never a fallback identity."""
    from web import auth
    user = auth.get_user_by_username(username) if username else None
    if user is None and username == auth.LOCAL_ADMIN["username"] and not auth.governance_require_auth():
        return dict(auth.LOCAL_ADMIN)          # single-user mode without accounts
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at") or user.get("role") not in ("admin", "power_user", "user"):
        raise AlertError("The alert's owner has no active studio account.")
    return user


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pin_saved_query(query_id: Optional[str], user: Dict[str, Any]) -> Optional[str]:
    """Fingerprint of the saved query `user` is saving an alert with; one they cannot see is refused like one that does not exist."""
    if not query_id:
        return None
    q = get_saved_query(query_id)
    if not q or not saved_query_access(q, user):
        raise AlertError("Saved query not found.")
    return _text_sha(q.get("query_text") or "")


def _query_text(alert: Dict[str, Any], owner: Dict[str, Any]) -> str:
    """The SQL to run. Others may be able to edit a saved query, and a check runs with the alert owner's rights: so the owner must
    still be able to see the query, and its text must be the one the alert was saved with."""
    if not alert.get("query_id"):
        text = alert.get("custom_query")
    else:
        q = get_saved_query(alert["query_id"])
        if not q or not saved_query_access(q, owner):
            raise AlertError("The saved query does not exist or the alert's owner can no longer see it.")
        text = q.get("query_text")
        if _text_sha(text or "") != alert.get("saved_query_sha"):
            raise AlertError("The saved query was changed after this alert was saved. Check its SQL, then edit and save the alert to use it.")
    if not text or not text.strip():
        raise AlertError("The alert has no query.")
    return text


def execute_alert_check(alert_id: str, triggered_by: str = "scheduler", user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Executes an alert query against DuckDB/duckrun, extracts the target column,
    evaluates condition, updates alert state, and records to alert_evaluations.
    """
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM sql_alerts WHERE id = ?;", (alert_id,)).fetchone()
        if not row:
            raise ValueError(f"Alert with ID {alert_id} not found.")
        alert = dict(row)

    start_time = time.perf_counter()
    observed_val = None
    error_msg = None
    new_state = "UNKNOWN"

    try:
        # The check has its owner's rights, as in the SQL editor: catalog access first, then masks and row filters.
        from fastapi import HTTPException
        from web.permissions import enforce_sql_permissions
        owner = _owner_account(alert.get("user_id"))
        query_text = _query_text(alert, owner)
        try:
            enforce_sql_permissions(query_text, owner, action="READ")
        except HTTPException as exc:
            raise AlertError(exc.detail)

        import duckrun
        duck_conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)
        sync_catalogs_with_duckrun(duck_conn)
        apply_warehouse_limits(duck_conn, alert.get("warehouse_id"))

        from web.governance import gateway
        gateway.ensure_masks(duck_conn)
        governed = gateway.govern_sql(query_text, owner, client="alert", con=duck_conn.con.cursor())
        if governed.blocked:
            raise ValueError(f"Blocked by governance: {governed.blocked}")

        rel = duck_conn.sql(governed.sql)
        columns = rel.columns or []
        rows = rel.fetchall()

        if rows and len(rows) > 0:
            first_row = rows[0]
            target_col = (alert.get("target_column") or "").strip().lower()

            col_idx = 0
            if target_col and target_col != "*":
                col_map = {col.lower(): idx for idx, col in enumerate(columns)}
                if target_col in col_map:
                    col_idx = col_map[target_col]
                elif len(columns) > 1:
                    raise AlertError(f"The query has no column '{alert.get('target_column')}'.")

            if col_idx < len(first_row):
                observed_val = first_row[col_idx]
        else:
            observed_val = None

        is_triggered = evaluate_condition(
            observed_val=observed_val,
            operator=alert.get("operator", ">"),
            threshold=alert.get("threshold_value", "0")
        )
        new_state = "TRIGGERED" if is_triggered else "OK"

    except Exception as e:
        # A sample alert whose demo table is missing is expected noise; it still
        # ends in state ERROR with the message, only the log level drops.
        expected = (alert_id in SAMPLE_ALERT_IDS and isinstance(e, duckdb.CatalogException)
                    and "does not exist" in str(e))
        # A refusal is the state to show, not a fault of the studio, and it repeats at every check.
        expected = expected or isinstance(e, AlertError)
        (logger.debug if expected else logger.error)(f"Error executing alert check {alert_id}: {e}")
        error_msg = str(e)
        new_state = "ERROR"

    duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    observed_str = str(observed_val) if observed_val is not None else None

    # Update sql_alerts state
    eval_id = f"aev_{uuid.uuid4().hex[:12]}"
    with get_db_connection() as conn:
        conn.execute("""
            UPDATE sql_alerts SET
                state = ?,
                last_evaluated_at = ?,
                last_value = ?,
                last_error = ?,
                updated_at = ?
            WHERE id = ?;
        """, (new_state, now_str, observed_str, error_msg, now_str, alert_id))

        # Insert into alert_evaluations
        conn.execute("""
            INSERT INTO alert_evaluations (
                id, alert_id, user_id, evaluated_at, observed_value, threshold_value, state, duration_ms, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, (
            eval_id,
            alert_id,
            user_id or alert.get("user_id", "admin"),
            now_str,
            observed_str,
            str(alert.get("threshold_value", "")),
            new_state,
            duration_ms,
            error_msg
        ))

        # Prune older evaluations (keep last 100 per alert)
        conn.execute("""
            DELETE FROM alert_evaluations
            WHERE alert_id = ? AND id NOT IN (
                SELECT id FROM alert_evaluations WHERE alert_id = ? ORDER BY evaluated_at DESC LIMIT 100
            );
        """, (alert_id, alert_id))

    try:
        _send_notifications(alert, alert.get("state") or "UNKNOWN", new_state)
    except Exception as exc:
        logger.warning(f"Alert {alert_id}: notifications failed ({type(exc).__name__})")

    return {
        "evaluation_id": eval_id,
        "alert_id": alert_id,
        "name": alert.get("name"),
        "state": new_state,
        "observed_value": observed_str,
        "threshold_value": str(alert.get("threshold_value", "")),
        "operator": alert.get("operator"),
        "duration_ms": duration_ms,
        "evaluated_at": now_str,
        "error": error_msg
    }


def is_alert_due(alert: Dict[str, Any], now: datetime.datetime) -> bool:
    """Determines whether an alert is due for execution based on schedule_interval."""
    last_eval_str = alert.get("last_evaluated_at")
    if not last_eval_str:
        return True

    try:
        last_eval = datetime.datetime.fromisoformat(last_eval_str)
    except Exception:
        try:
            last_eval = datetime.datetime.strptime(last_eval_str, "%Y-%m-%d %H:%M:%S")
        except Exception:
            return True

    interval_str = (alert.get("schedule_interval") or "5m").strip().lower()

    seconds = None
    if interval_str.endswith("s"):
        try:
            seconds = int(interval_str[:-1])
        except ValueError:
            pass
    elif interval_str.endswith("m"):
        try:
            seconds = int(interval_str[:-1]) * 60
        except ValueError:
            pass
    elif interval_str.endswith("h"):
        try:
            seconds = int(interval_str[:-1]) * 3600
        except ValueError:
            pass
    elif interval_str.endswith("d"):
        try:
            seconds = int(interval_str[:-1]) * 86400
        except ValueError:
            pass
    elif interval_str.isdigit():
        seconds = int(interval_str)

    if seconds is not None:
        return (now - last_eval).total_seconds() >= seconds

    # Cron evaluation if 5 space-separated parts
    parts = interval_str.split()
    if len(parts) == 5:
        try:
            from croniter import croniter
            itr = croniter(interval_str, last_eval)
            next_time = itr.get_next(datetime.datetime)
            return now >= next_time
        except Exception as e:
            logger.warning(f"Failed to evaluate cron for alert {alert.get('id')}: {e}")

    # Fallback to 5 minutes
    return (now - last_eval).total_seconds() >= 300


async def alerts_scheduler_loop():
    """Background asyncio worker that periodically evaluates due enabled alerts."""
    logger.info("Starting LocalSpark SQL alerts background scheduler loop...")
    while True:
        try:
            now = datetime.datetime.now()
            alerts = []
            with get_db_connection() as conn:
                cur = conn.execute("SELECT * FROM sql_alerts WHERE is_enabled = 1;")
                alerts = [dict(r) for r in cur.fetchall()]

            for alert in alerts:
                alert_id = alert["id"]
                if alert_id in _running_alert_checks:
                    continue

                if is_alert_due(alert, now):
                    _running_alert_checks.add(alert_id)
                    asyncio.create_task(_run_alert_check_async(alert_id))

        except Exception as e:
            logger.error(f"Error in alerts scheduler loop: {e}")

        await asyncio.sleep(15)


async def _run_alert_check_async(alert_id: str):
    """Executes an alert check in a thread executor to avoid blocking asyncio event loop."""
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, execute_alert_check, alert_id, "scheduler")
    except Exception as e:
        logger.error(f"Async evaluation of alert {alert_id} failed: {e}")
    finally:
        _running_alert_checks.discard(alert_id)


# --- CRUD Functions ---

def get_alerts(
    user: Dict[str, Any],
    state_filter: Optional[str] = None,
    search: Optional[str] = None
) -> List[Dict[str, Any]]:
    """The alerts `user` (the session's account) can see, as they may see them: their own, the shared ones, and for an admin all."""
    with get_db_connection() as conn:
        query = "SELECT * FROM sql_alerts WHERE (user_id = ? OR is_shared = 1 OR ?)"
        params: List[Any] = [user.get("username"), user.get("role") == "admin"]

        if state_filter and state_filter.lower() != "all":
            sf = state_filter.strip().upper()
            if sf == "MUTED":
                query += " AND is_muted = 1"
            elif sf == "TRIGGERED":
                query += " AND state = 'TRIGGERED' AND is_muted = 0"
            elif sf == "OK":
                query += " AND state = 'OK'"
            elif sf == "ERROR":
                query += " AND state = 'ERROR'"

        if search and search.strip():
            kw = f"%{search.strip().lower()}%"
            query += " AND (LOWER(name) LIKE ? OR LOWER(description) LIKE ? OR LOWER(target_column) LIKE ?)"
            params.extend([kw, kw, kw])

        query += " ORDER BY CASE WHEN state = 'TRIGGERED' AND is_muted = 0 THEN 0 ELSE 1 END, updated_at DESC;"
        cur = conn.execute(query, params)
        return [public_view(dict(r), user) for r in cur.fetchall()]


def get_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    """A single alert and its last 20 evaluations, as stored: check access_level and return public_view to a caller."""
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM sql_alerts WHERE id = ?;", (alert_id,)).fetchone()
        if not row:
            return None
        alert = dict(row)
        evals_cur = conn.execute(
            "SELECT * FROM alert_evaluations WHERE alert_id = ? ORDER BY evaluated_at DESC LIMIT 20;",
            (alert_id,)
        )
        alert["evaluations"] = [dict(r) for r in evals_cur.fetchall()]
        return alert


def create_alert(data: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    """Creates an alert owned by `user` (the session's account, never a name from the request)."""
    user_id = user["username"]
    alert_id = f"alt_{uuid.uuid4().hex[:8]}"
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    name = (data.get("name") or "Untitled Alert").strip()
    description = (data.get("description") or "").strip()
    query_id = data.get("query_id") or None
    custom_query = (data.get("custom_query") or "").strip() if not query_id else None
    warehouse_id = data.get("warehouse_id") or "wh_starter"
    catalog = data.get("catalog") or "warehouse"
    schema_name = data.get("schema_name") or "dbo"
    target_column = (data.get("target_column") or "count").strip()
    operator = (data.get("operator") or ">").strip()
    threshold_value = str(data.get("threshold_value", "0")).strip()
    schedule_interval = (data.get("schedule_interval") or "5m").strip()
    notify_change_only = 1 if data.get("notify_on_state_change_only", True) else 0
    is_enabled = 1 if data.get("is_enabled", True) else 0
    is_muted = 1 if data.get("is_muted", False) else 0
    is_shared = 1 if data.get("is_shared", True) else 0
    query_sha = _pin_saved_query(query_id, user)
    notifications = json.dumps(clean_notifications(data.get("notifications"), user))

    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO sql_alerts (
                id, user_id, name, description, query_id, custom_query,
                warehouse_id, catalog, schema_name, target_column, operator,
                threshold_value, schedule_interval, notify_on_state_change_only,
                is_enabled, is_muted, is_shared, state, last_evaluated_at,
                last_value, last_error, created_at, updated_at, saved_query_sha, notifications
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'UNKNOWN', NULL, NULL, NULL, ?, ?, ?, ?);
        """, (
            alert_id, user_id, name, description, query_id, custom_query,
            warehouse_id, catalog, schema_name, target_column, operator,
            threshold_value, schedule_interval, notify_change_only,
            is_enabled, is_muted, is_shared, now_str, now_str, query_sha, notifications
        ))

    # Trigger first evaluation immediately in background
    asyncio.create_task(_run_alert_check_async(alert_id))

    return get_alert(alert_id) or {"id": alert_id}


def update_alert(alert_id: str, data: Dict[str, Any], user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Updates an alert (the caller checked that `user` may manage it). The owner never changes: an admin's edit still runs with the
    owner's rights. Only a change that names the saved query accepts that query's current text."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM sql_alerts WHERE id = ?;", (alert_id,)).fetchone()
        if not row:
            return None

        name = (data.get("name") if "name" in data else row["name"]).strip()
        description = (data.get("description") if "description" in data else row["description"]).strip()
        query_id = data.get("query_id") if "query_id" in data else row["query_id"]
        query_sha = _pin_saved_query(query_id, user) if "query_id" in data else row["saved_query_sha"]
        custom_query = (data.get("custom_query") if "custom_query" in data else row["custom_query"])
        if custom_query is not None:
            custom_query = custom_query.strip()
        target_column = (data.get("target_column") if "target_column" in data else row["target_column"]).strip()
        operator = (data.get("operator") if "operator" in data else row["operator"]).strip()
        threshold_value = str(data.get("threshold_value") if "threshold_value" in data else row["threshold_value"]).strip()
        schedule_interval = (data.get("schedule_interval") if "schedule_interval" in data else row["schedule_interval"]).strip()
        
        notify_change_only = row["notify_on_state_change_only"]
        if "notify_on_state_change_only" in data:
            notify_change_only = 1 if data["notify_on_state_change_only"] else 0
            
        notifications = row["notifications"]
        if data.get("notifications") is not None:
            notifications = json.dumps(clean_notifications(data["notifications"], user, _rules(dict(row))))

        is_enabled = row["is_enabled"]
        if "is_enabled" in data:
            is_enabled = 1 if data["is_enabled"] else 0

        is_muted = row["is_muted"]
        if "is_muted" in data:
            is_muted = 1 if data["is_muted"] else 0

        is_shared = row["is_shared"]
        if "is_shared" in data:
            is_shared = 1 if data["is_shared"] else 0

        conn.execute("""
            UPDATE sql_alerts SET
                name = ?, description = ?, query_id = ?, custom_query = ?,
                target_column = ?, operator = ?, threshold_value = ?,
                schedule_interval = ?, notify_on_state_change_only = ?,
                is_enabled = ?, is_muted = ?, is_shared = ?, updated_at = ?, saved_query_sha = ?, notifications = ?
            WHERE id = ?;
        """, (
            name, description, query_id, custom_query,
            target_column, operator, threshold_value,
            schedule_interval, notify_change_only,
            is_enabled, is_muted, is_shared, now_str, query_sha, notifications, alert_id
        ))

    return get_alert(alert_id)


def delete_alert(alert_id: str) -> bool:
    """Deletes an alert and its evaluation history."""
    with get_db_connection() as conn:
        conn.execute("DELETE FROM alert_evaluations WHERE alert_id = ?;", (alert_id,))
        cur = conn.execute("DELETE FROM sql_alerts WHERE id = ?;", (alert_id,))
        return cur.rowcount > 0


def toggle_mute_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    """Toggles muted status for an alert."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_connection() as conn:
        row = conn.execute("SELECT is_muted FROM sql_alerts WHERE id = ?;", (alert_id,)).fetchone()
        if not row:
            return None
        new_muted = 0 if row["is_muted"] == 1 else 1
        conn.execute(
            "UPDATE sql_alerts SET is_muted = ?, updated_at = ? WHERE id = ?;",
            (new_muted, now_str, alert_id)
        )
    return get_alert(alert_id)


def toggle_enable_alert(alert_id: str) -> Optional[Dict[str, Any]]:
    """Toggles enabled/disabled status for an alert."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_connection() as conn:
        row = conn.execute("SELECT is_enabled FROM sql_alerts WHERE id = ?;", (alert_id,)).fetchone()
        if not row:
            return None
        new_enabled = 0 if row["is_enabled"] == 1 else 1
        conn.execute(
            "UPDATE sql_alerts SET is_enabled = ?, updated_at = ? WHERE id = ?;",
            (new_enabled, now_str, alert_id)
        )
    return get_alert(alert_id)


def get_alert_evaluations(alert_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Fetches chronological evaluation history for an alert."""
    with get_db_connection() as conn:
        cur = conn.execute(
            "SELECT * FROM alert_evaluations WHERE alert_id = ? ORDER BY evaluated_at DESC LIMIT ?;",
            (alert_id, limit)
        )
        return [dict(r) for r in cur.fetchall()]


def get_alerts_summary(user: Dict[str, Any]) -> Dict[str, Any]:
    """Counts and the triggered alerts for the bell, over the alerts `user` can see (as in get_alerts)."""
    visible = (user.get("username"), user.get("role") == "admin")
    with get_db_connection() as conn:
        cur = conn.execute("""
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN state = 'TRIGGERED' AND is_muted = 0 THEN 1 ELSE 0 END) as triggered,
                SUM(CASE WHEN state = 'OK' THEN 1 ELSE 0 END) as ok,
                SUM(CASE WHEN is_muted = 1 THEN 1 ELSE 0 END) as muted,
                SUM(CASE WHEN state = 'ERROR' THEN 1 ELSE 0 END) as error
            FROM sql_alerts
            WHERE (user_id = ? OR is_shared = 1 OR ?) AND is_enabled = 1;
        """, visible)
        row = cur.fetchone()

        triggered_cur = conn.execute("""
            SELECT id, user_id, is_shared, name, target_column, operator, threshold_value, last_value, last_evaluated_at, state
            FROM sql_alerts
            WHERE (user_id = ? OR is_shared = 1 OR ?) AND state = 'TRIGGERED' AND is_muted = 0 AND is_enabled = 1
            ORDER BY updated_at DESC
            LIMIT 10;
        """, visible)
        recent_triggered = [public_view(dict(r), user) for r in triggered_cur.fetchall()]

        return {
            "total": (row["total"] or 0) if row else 0,
            "triggered": (row["triggered"] or 0) if row else 0,
            "ok": (row["ok"] or 0) if row else 0,
            "muted": (row["muted"] or 0) if row else 0,
            "error": (row["error"] or 0) if row else 0,
            "recent_triggered": recent_triggered
        }
