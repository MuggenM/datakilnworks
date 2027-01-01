"""
Scheduled Exports - Automatically export dashboard data on a recurring schedule.

Supports exporting dashboard widgets to CSV, Parquet, or PNG on daily, weekly,
monthly intervals or custom cron expressions.
"""

import os
import threading
import re
import json
import time
import uuid
import hashlib
from typing import Dict, Any, List, Optional
from datetime import datetime, timedelta
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
METADATA_DIR = os.path.join(WAREHOUSE_DIR, ".metadata")
EXPORTS_DIR = os.path.join(WAREHOUSE_DIR, "exports")
SCHEDULED_EXPORTS_FILE = os.path.join(METADATA_DIR, "scheduled_exports.json")

# Ensure exports directory exists
os.makedirs(EXPORTS_DIR, exist_ok=True)

# Global scheduler instance
scheduler = None

# {schedule_id: {dashboard_id, widget_ids, format, frequency, enabled, created_at, created_by, last_run, next_run}}
SCHEDULED_EXPORTS = {}


import logging
logger = logging.getLogger("localspark.scheduled_exports")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def init_scheduler():
    """Initialize the background scheduler."""
    global scheduler
    if scheduler is None:
        scheduler = BackgroundScheduler()
        scheduler.start()
        load_schedules()
        # Restore all enabled schedules
        for schedule_id, schedule in SCHEDULED_EXPORTS.items():
            if schedule.get("enabled", True):
                _add_job_to_scheduler(schedule_id, schedule)


def shutdown_scheduler():
    """Shutdown the scheduler."""
    global scheduler
    if scheduler:
        scheduler.shutdown()
        scheduler = None


def load_schedules():
    """Load scheduled exports from file."""
    global SCHEDULED_EXPORTS
    if os.path.exists(SCHEDULED_EXPORTS_FILE):
        try:
            with open(SCHEDULED_EXPORTS_FILE, "r") as f:
                SCHEDULED_EXPORTS = json.load(f)
        except Exception as e:
            print(f"Error loading scheduled exports: {e}")
            SCHEDULED_EXPORTS = {}
    return SCHEDULED_EXPORTS


def save_schedules():
    """Save scheduled exports to file."""
    try:
        with open(SCHEDULED_EXPORTS_FILE, "w") as f:
            json.dump(SCHEDULED_EXPORTS, f, indent=2)
    except Exception as e:
        print(f"Error saving scheduled exports: {e}")


_RUN_LOCK = threading.Lock()


def _save_run(schedule_id: str, schedule: Dict[str, Any]) -> None:
    """Store a run's results (last_* and next_run) into the schedules AS THEY ARE NOW. Every list request reloads the file and
    replaces SCHEDULED_EXPORTS, so the dict a run holds can be stale: saving the global wrote a reloaded copy without the run's
    results (the list kept showing no run), and saving the run's copy would undo changes made meanwhile."""
    with _RUN_LOCK:
        current = load_schedules().get(schedule_id)
        if current is None:          # deleted while it ran
            return
        current.update({k: v for k, v in schedule.items() if k.startswith("last_") or k == "next_run"})
        save_schedules()


def _add_job_to_scheduler(schedule_id: str, schedule: Dict[str, Any]):
    """Add a job to the APScheduler."""
    if not scheduler:
        return

    frequency = schedule.get("frequency", "daily")

    try:
        # Remove existing job if it exists
        if scheduler.get_job(schedule_id):
            scheduler.remove_job(schedule_id)

        # Parse frequency and create trigger
        if frequency == "hourly":
            trigger = IntervalTrigger(hours=1)
        elif frequency == "daily":
            trigger = CronTrigger(hour=schedule.get("hour", 0), minute=schedule.get("minute", 0))
        elif frequency == "weekly":
            trigger = CronTrigger(
                day_of_week=schedule.get("day_of_week", 0),
                hour=schedule.get("hour", 0),
                minute=schedule.get("minute", 0)
            )
        elif frequency == "monthly":
            trigger = CronTrigger(
                day=schedule.get("day_of_month", 1),
                hour=schedule.get("hour", 0),
                minute=schedule.get("minute", 0)
            )
        elif frequency == "custom" and schedule.get("cron_expression"):
            # Parse cron expression (minute hour day month day_of_week)
            parts = schedule["cron_expression"].split()
            if len(parts) == 5:
                trigger = CronTrigger(
                    minute=parts[0],
                    hour=parts[1],
                    day=parts[2],
                    month=parts[3],
                    day_of_week=parts[4]
                )
            else:
                print(f"Invalid cron expression for schedule {schedule_id}")
                return
        else:
            trigger = CronTrigger(hour=0, minute=0)  # Default to daily at midnight

        # Add job to scheduler
        scheduler.add_job(
            func=execute_scheduled_export,
            trigger=trigger,
            id=schedule_id,
            args=[schedule_id],
            replace_existing=True
        )

        # Update next_run time
        job = scheduler.get_job(schedule_id)
        if job and job.next_run_time:
            schedule["next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
            save_schedules()

    except Exception as e:
        print(f"Error adding job to scheduler: {e}")


def execute_scheduled_export(schedule_id: str):
    """Execute a scheduled export."""
    load_schedules()

    if schedule_id not in SCHEDULED_EXPORTS:
        print(f"Schedule {schedule_id} not found")
        return

    schedule = SCHEDULED_EXPORTS[schedule_id]

    if not schedule.get("enabled", True):
        print(f"Schedule {schedule_id} is disabled")
        return

    try:
        # Import here to avoid circular dependency
        from web.dashboards import load_dashboards_store, execute_widget_query
        import duckrun

        dashboard_id = schedule["dashboard_id"]
        export_format = schedule.get("format", "csv")
        widget_ids = schedule.get("widget_ids", [])

        # Load dashboard
        dashboards = load_dashboards_store()
        dashboard = None
        for d in dashboards:
            if d["id"] == dashboard_id:
                dashboard = d
                break

        if not dashboard:
            print(f"Dashboard {dashboard_id} not found")
            return

        # Get database connection
        conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)   # duckrun has no get_connection(); exports never ran before
        from web.governance import gateway
        gateway.ensure_masks(conn)
        # Exports run as the schedule's owner (role resolved now): a masked owner gets masked files.
        # The full account, not just a governance identity: the catalog rules need it. No active account or no access = no export.
        from web.alerts import _owner_account
        from web.dashboard_apps import require_level
        owner = _owner_account(schedule.get("created_by"))
        require_level(dashboard_id, owner, "viewer")

        # Create export directory for this run
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        export_dir = os.path.join(EXPORTS_DIR, schedule_id, timestamp)
        os.makedirs(export_dir, exist_ok=True)

        exported_files = []
        charts, not_shown, failed = [], [], []          # png: drawn charts in widget order, widgets not drawn, widgets that could not run
        colors = None
        if export_format == "png":
            from web import dashboard_style
            colors = dashboard_style.resolve(dashboard)

        # Export each widget
        widgets_to_export = [w for w in dashboard.get("widgets", []) if not widget_ids or w["id"] in widget_ids]
        attempted = 0

        for n, widget in enumerate(widgets_to_export, 1):
            title = str(widget.get("title") or widget.get("id") or f"widget {n}")
            query = widget.get("query", "")
            if not query:
                continue                    # a text block: nothing to export
            attempted += 1
            try:
                result = execute_widget_query(conn, query, principal=owner)
                if not result or not result.get("success"):
                    # never the engine's text: it can quote values (and the mail goes to other people)
                    kind = "refused by governance" if (result or {}).get("governance_blocked") else "the query failed"
                    failed.append({"title": title, "error": kind})
                    continue
                stem = f"{n:02d}_" + (_SAFE_NAME.sub("_", title).strip("._-")[:60] or str(widget.get("id") or "widget"))

                if export_format == "csv":
                    filepath = os.path.join(export_dir, f"{stem}.csv")
                    _export_to_csv(result, filepath)
                    exported_files.append(filepath)

                elif export_format == "parquet":
                    filepath = os.path.join(export_dir, f"{stem}.parquet")
                    _export_to_parquet(result, filepath)
                    exported_files.append(filepath)

                elif export_format == "png":
                    from web import report_charts
                    drawn = report_charts.render(widget, result, colors)
                    if drawn.png is None:
                        not_shown.append(title)
                        continue
                    filepath = os.path.join(export_dir, f"{stem}.png")
                    with open(filepath, "wb") as f:
                        f.write(drawn.png)
                    exported_files.append(filepath)
                    charts.append({"title": title, "path": filepath, "caption": drawn.caption})

            except Exception as e:
                failed.append({"title": title, "error": type(e).__name__})
                logger.warning("scheduled export %s: widget %s failed (%s)", schedule_id, widget.get("id"), type(e).__name__, exc_info=True)

        # Update last run info
        schedule["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        schedule["last_run_status"] = "failed" if attempted and len(failed) == attempted else "partial" if failed else "success"
        schedule["last_run_errors"] = failed
        schedule["last_run_widgets"] = attempted
        schedule["last_run_files"] = len(exported_files)
        schedule["last_export_dir"] = export_dir

        # Send email if enabled
        from web.alerts import NOTIFY_ROLES
        if schedule.get("email_enabled") and schedule.get("email_recipients") and owner.get("role") not in NOTIFY_ROLES:
            schedule["last_email_status"] = "refused"       # the creator's role now, not when it was saved
            from web import deliveries
            deliveries.record("email", ", ".join(schedule.get("email_recipients") or []), {"source": "export", "source_id": schedule_id,
                              "owner": owner.get("username", "")}, False, deliveries.REFUSED)
            schedule["last_email_error"] = "Not sent: only an administrator's or power user's export sends e-mail."
        elif schedule.get("email_enabled") and schedule.get("email_recipients"):
            try:
                from web.email_reports import send_dashboard_report

                email_result = send_dashboard_report(
                    dashboard_id=dashboard_id,
                    dashboard_name=dashboard.get("name", "Dashboard"),
                    recipients=schedule["email_recipients"],
                    include_attachments=True,
                    attachment_format=export_format,
                    export_dir=export_dir,
                    custom_message=schedule.get("email_message"),
                    cc=schedule.get("email_cc"),
                    delivery={"source": "export", "source_id": schedule_id, "owner": owner.get("username", "")},
                    attachments=exported_files or None,
                    charts=charts if export_format == "png" else None,
                    not_shown=not_shown,
                    failed=[f["title"] for f in failed],
                    accent=(colors or {}).get("accent"),
                )

                if email_result.get("success"):
                    schedule["last_email_status"] = "sent"
                    print(f"Email sent successfully for schedule {schedule_id}")
                else:
                    schedule["last_email_status"] = "failed"
                    schedule["last_email_error"] = email_result.get("error", "Unknown error")
                    print(f"Failed to send email for schedule {schedule_id}: {email_result.get('error')}")

            except Exception as e:
                schedule["last_email_status"] = "error"
                schedule["last_email_error"] = str(e)
                print(f"Error sending email for schedule {schedule_id}: {e}")

        # Update next run time
        if scheduler:
            job = scheduler.get_job(schedule_id)
            if job and job.next_run_time:
                schedule["next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")

        _save_run(schedule_id, schedule)

        print(f"Successfully exported {len(exported_files)} files for schedule {schedule_id}")

    except Exception as e:
        print(f"Error executing scheduled export {schedule_id}: {e}")
        schedule["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        schedule["last_run_status"] = "error"
        schedule["last_run_error"] = str(e)
        _save_run(schedule_id, schedule)


def _export_to_csv(result: Dict[str, Any], filepath: str):
    """Export query result to CSV."""
    import csv

    rows = result.get("rows", [])
    if not rows:
        return

    with open(filepath, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def _export_to_parquet(result: Dict[str, Any], filepath: str):
    """Export query result to Parquet."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = result.get("rows", [])
    if not rows:
        return

    # Convert rows to Arrow table
    table = pa.Table.from_pylist(rows)
    pq.write_table(table, filepath)


def create_schedule(
    dashboard_id: str,
    name: str,
    frequency: str,
    format: str = "csv",
    widget_ids: Optional[List[str]] = None,
    created_by: str = "admin",
    hour: int = 0,
    minute: int = 0,
    day_of_week: int = 0,
    day_of_month: int = 1,
    cron_expression: Optional[str] = None,
    enabled: bool = True,
    email_enabled: bool = False,
    email_recipients: Optional[List[str]] = None,
    email_cc: Optional[List[str]] = None,
    email_message: Optional[str] = None
) -> str:
    """Create a new scheduled export."""
    load_schedules()

    schedule_id = f"schedule_{uuid.uuid4().hex[:12]}"

    schedule = {
        "id": schedule_id,
        "dashboard_id": dashboard_id,
        "name": name,
        "frequency": frequency,
        "format": format,
        "widget_ids": widget_ids or [],
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "created_by": created_by,
        "enabled": enabled,
        "hour": hour,
        "minute": minute,
        "day_of_week": day_of_week,
        "day_of_month": day_of_month,
        "cron_expression": cron_expression,
        "email_enabled": email_enabled,
        "email_recipients": email_recipients or [],
        "email_cc": email_cc or [],
        "email_message": email_message,
        "last_run": None,
        "last_run_status": None,
        "last_run_files": 0,
        "next_run": None
    }

    SCHEDULED_EXPORTS[schedule_id] = schedule
    save_schedules()

    if enabled and scheduler:
        _add_job_to_scheduler(schedule_id, schedule)

    return schedule_id


def list_schedules(dashboard_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """List all scheduled exports, optionally filtered by dashboard."""
    load_schedules()

    schedules = list(SCHEDULED_EXPORTS.values())

    if dashboard_id:
        schedules = [s for s in schedules if s["dashboard_id"] == dashboard_id]

    return sorted(schedules, key=lambda x: x["created_at"], reverse=True)


def get_schedule(schedule_id: str) -> Optional[Dict[str, Any]]:
    """Get a specific scheduled export."""
    load_schedules()
    return SCHEDULED_EXPORTS.get(schedule_id)


def update_schedule(
    schedule_id: str,
    name: Optional[str] = None,
    frequency: Optional[str] = None,
    format: Optional[str] = None,
    widget_ids: Optional[List[str]] = None,
    enabled: Optional[bool] = None,
    hour: Optional[int] = None,
    minute: Optional[int] = None,
    day_of_week: Optional[int] = None,
    day_of_month: Optional[int] = None,
    cron_expression: Optional[str] = None,
    email_enabled: Optional[bool] = None,
    email_recipients: Optional[List[str]] = None,
    email_cc: Optional[List[str]] = None,
    email_message: Optional[str] = None
) -> bool:
    """Update a scheduled export."""
    load_schedules()

    if schedule_id not in SCHEDULED_EXPORTS:
        return False

    schedule = SCHEDULED_EXPORTS[schedule_id]

    if name is not None:
        schedule["name"] = name
    if frequency is not None:
        schedule["frequency"] = frequency
    if format is not None:
        schedule["format"] = format
    if widget_ids is not None:
        schedule["widget_ids"] = widget_ids
    if hour is not None:
        schedule["hour"] = hour
    if minute is not None:
        schedule["minute"] = minute
    if day_of_week is not None:
        schedule["day_of_week"] = day_of_week
    if day_of_month is not None:
        schedule["day_of_month"] = day_of_month
    if cron_expression is not None:
        schedule["cron_expression"] = cron_expression
    if email_enabled is not None:
        schedule["email_enabled"] = email_enabled
    if email_recipients is not None:
        schedule["email_recipients"] = email_recipients
    if email_cc is not None:
        schedule["email_cc"] = email_cc
    if email_message is not None:
        schedule["email_message"] = email_message

    if enabled is not None:
        schedule["enabled"] = enabled
        if enabled and scheduler:
            _add_job_to_scheduler(schedule_id, schedule)
        elif not enabled and scheduler:
            if scheduler.get_job(schedule_id):
                scheduler.remove_job(schedule_id)
            schedule["next_run"] = None
    else:
        # Re-add job if schedule parameters changed
        if schedule.get("enabled", True) and scheduler:
            _add_job_to_scheduler(schedule_id, schedule)

    save_schedules()
    return True


def delete_schedule(schedule_id: str) -> bool:
    """Delete a scheduled export."""
    load_schedules()

    if schedule_id not in SCHEDULED_EXPORTS:
        return False

    # Remove from scheduler
    if scheduler and scheduler.get_job(schedule_id):
        scheduler.remove_job(schedule_id)

    del SCHEDULED_EXPORTS[schedule_id]
    save_schedules()
    return True


def trigger_schedule_now(schedule_id: str) -> bool:
    """Manually trigger a scheduled export immediately."""
    load_schedules()

    if schedule_id not in SCHEDULED_EXPORTS:
        return False

    # Execute in background thread
    import threading
    thread = threading.Thread(target=execute_scheduled_export, args=[schedule_id])
    thread.start()

    return True


def get_export_history(schedule_id: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Get export history for a schedule."""
    schedule = get_schedule(schedule_id)

    if not schedule:
        return []

    # List export directories
    schedule_dir = os.path.join(EXPORTS_DIR, schedule_id)

    if not os.path.exists(schedule_dir):
        return []

    history = []

    for entry in sorted(os.listdir(schedule_dir), reverse=True)[:limit]:
        export_dir = os.path.join(schedule_dir, entry)
        if os.path.isdir(export_dir):
            files = [f for f in os.listdir(export_dir) if os.path.isfile(os.path.join(export_dir, f))]
            history.append({
                "timestamp": entry,
                "path": export_dir,
                "file_count": len(files),
                "files": files
            })

    return history
