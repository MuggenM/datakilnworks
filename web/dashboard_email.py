"""Emailing a dashboard from its Email dialog (POST /api/dashboards/{id}/email).

The widgets are attached as the SENDER's results: each runs through `dashboard_apps.hydrate_widget` (catalog rules, masks and row
filters of that account, the dashboard's declared parameters at their defaults), on its own read-only connection because this runs in a
worker thread (never the shared one). Text widgets and widgets reading supplier portal data (`ds.`) are never attached: portal downloads
have their own rules and audit."""
import logging
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger("localspark.dashboard_email")

WAREHOUSE_DIR = os.getenv("WAREHOUSE_DIR", "/workspace/warehouse")
# A plain address: no spaces or line breaks (they would add headers), no display names, commas or brackets.
_ADDRESS = re.compile(r"^[^@\s,;:<>()\[\]\\\"]+@[^@\s,;:<>()\[\]\\\"]+\.[^@\s,;:<>()\[\]\\\"]+$")
MAX_RECIPIENTS = 50


class DashboardEmailRequest(BaseModel):
    recipients: List[str] = Field(..., min_length=1, max_length=MAX_RECIPIENTS)
    cc: Optional[List[str]] = Field(None, max_length=MAX_RECIPIENTS)
    include_attachments: bool = True
    attachment_format: Literal["csv", "parquet"] = "csv"
    custom_message: Optional[str] = Field(None, max_length=10000)

    @field_validator("recipients", "cc")
    @classmethod
    def _addresses(cls, v):
        for a in v or []:
            if not isinstance(a, str) or len(a) > 254 or not _ADDRESS.match(a):
                raise ValueError(f"not an e-mail address: {str(a)[:80]!r}")
        return v


def _file_name(title: str, fallback: str, used: set, ext: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", title or "").strip("_")[:80] or re.sub(r"[^A-Za-z0-9_-]+", "_", fallback)[:80] or "widget"
    name, n = f"{base}.{ext}", 2
    while name.lower() in used:
        name, n = f"{base}_{n}.{ext}", n + 1
    used.add(name.lower())
    return name


def export_widgets(dashboard: Dict[str, Any], user: Dict[str, Any], fmt: str, out_dir: str) -> List[str]:
    """Files (one per widget with rows) of the dashboard's widgets as `user` sees them, written into out_dir."""
    import duckrun
    import pyarrow as pa
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq
    from web import dashboard_apps, portal_apps
    from web.governance import gateway
    from web.warehouses import sync_catalogs_with_duckrun
    conn = duckrun.connect(WAREHOUSE_DIR, read_only=True)
    files: List[str] = []
    used: set = set()
    try:
        sync_catalogs_with_duckrun(conn)               # the other catalogs, as on the studio's own connection
        gateway.ensure_masks(conn)
        for w in dashboard.get("widgets", []):
            query = w.get("query") or ""
            if w.get("type") in ("text", "form", "editable_table") or not query.strip() or portal_apps.reads_datasets(dashboard, query):
                continue
            try:
                result = dashboard_apps.hydrate_widget(conn, w, {}, user, dashboard.get("parameters") or None)
            except Exception as e:                       # one failing widget does not stop the mail
                logger.warning("dashboard email: widget %s failed: %s", w.get("id"), type(e).__name__)
                continue
            rows = (result.get("rows") or []) if result.get("success") else []
            if not rows:
                continue
            table = pa.Table.from_pylist(rows)
            path = os.path.join(out_dir, _file_name(w.get("title") or "", w.get("id") or "", used, fmt))
            if fmt == "parquet":
                pq.write_table(table, path)
            else:
                pacsv.write_csv(table, path)
            files.append(path)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return files


def send(dashboard: Dict[str, Any], user: Dict[str, Any], req: DashboardEmailRequest) -> Dict[str, Any]:
    """Build the attachments (when asked) and send. Blocking: call it in a worker thread."""
    from web.email_reports import send_dashboard_report
    out_dir = tempfile.mkdtemp(prefix="dashmail_")
    try:
        files = export_widgets(dashboard, user, req.attachment_format, out_dir) if req.include_attachments else []
        result = send_dashboard_report(
            dashboard_id=dashboard["id"], dashboard_name=dashboard.get("name", "Dashboard"), recipients=req.recipients,
            include_attachments=bool(files), attachment_format=req.attachment_format, attachments=files,
            custom_message=req.custom_message or None, cc=req.cc or None,
            delivery={"source": "dashboard_email", "source_id": dashboard["id"], "owner": (user or {}).get("username", "")})
        result["attachments"] = len(files) if result.get("success") else 0
        return result
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
