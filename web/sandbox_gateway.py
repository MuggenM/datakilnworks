"""
The only door sandboxed notebook kernels have to data: governed SQL, answered as an Arrow stream.

A kernel presents the token the studio minted for its user (web/sandbox_client.py). Every call re-resolves that user, so a
disabled account or a changed policy applies immediately, and the SQL goes through the same permission check, governance
rewrite and audit as the SQL editor. Kernels never receive a session cookie and every other studio route refuses them
(see the middleware in app.py), so this endpoint cannot be used to widen access.
"""

import asyncio
import io
import json
import logging
import time
from typing import Optional

import jwt
import pyarrow as pa
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from web import sandbox_client
from web.governance import gateway
from web.governance.enforce import GovernanceBlocked

logger = logging.getLogger("localspark.sandbox")
router = APIRouter(prefix="/api/sandbox", tags=["sandbox"])

MAX_ROWS_CEILING = 5_000_000


class SandboxSql(BaseModel):
    sql: str
    max_rows: Optional[int] = None


def _user_from_request(request: Request) -> dict:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sandbox token required.")
    try:
        username = sandbox_client.verify_kernel_token(header[7:].strip())
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired sandbox token. Re-run the cell.")
    from web.auth import get_user_by_username
    user = get_user_by_username(username)
    if not user or user.get("is_active", 1) != 1 or user.get("deleted_at"):
        raise HTTPException(status_code=401, detail="This account is not active.")
    from web import auth, notebook_access
    if not notebook_access.may_run_notebooks(user) or auth.account_expired(user):
        raise HTTPException(status_code=401, detail="This account cannot run notebook code.")
    return dict(user)


def _run(sql: str, user: dict, max_rows: int, client: str = "NOTEBOOK_SANDBOX", record_reads: bool = True):
    """Governed execution on a private cursor; returns (arrow table, masked-column payload). `client` labels the history rows;
    `record_reads` notes the tables for the sandbox's tag carry-over (sandbox_reads: sandboxed kernels only)."""
    from web import app as app_module
    from web.audit import log_query
    from web.app import enforce_sql_permissions
    try:
        enforce_sql_permissions(sql, user, action="READ")
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    gov = gateway.govern_sql(sql, user, client="notebook")
    username = user.get("username", "anonymous")
    if gov.blocked:
        log_query(query_text=sql, duration_ms=0, rows_produced=0, status="FAILED", error_message=gov.blocked,
                  client=client, user=username)
        raise HTTPException(status_code=403 if gov.blocked_by_policy else 400, detail=gov.blocked)
    masked = gateway.masked_columns_payload(gov)
    started = time.perf_counter()
    cur = app_module.get_duckrun_conn().con.cursor()
    try:
        try:
            # Unqualified names (hr.employees) resolve in the default catalog, as they do in a regular notebook kernel.
            cur.execute('USE "warehouse"')
            cur.execute(gov.sql)
            if not cur.description:
                table = pa.table({})
            else:
                batches, rows = [], 0
                reader = cur.to_arrow_reader(65536)   # DuckDB 2.0: the connection has no fetch_record_batch any more
                for batch in reader:
                    batches.append(batch)
                    rows += batch.num_rows
                    if rows > max_rows:
                        raise HTTPException(status_code=413, detail=(
                            f"The result has more than {max_rows:,} rows. Notebook sandboxes hold results in memory: "
                            "filter or aggregate in the query instead."))
                table = pa.Table.from_batches(batches, schema=reader.schema)
        except HTTPException:
            raise
        except Exception as exc:
            from web import scan_pins
            reason = scan_pins.public_text(str(exc))
            log_query(query_text=sql, duration_ms=(time.perf_counter() - started) * 1000, rows_produced=0, status="FAILED",
                      error_message=reason, client=client, user=username)
            raise HTTPException(status_code=400, detail=reason)
    finally:
        cur.close()
    log_query(query_text=sql, duration_ms=(time.perf_counter() - started) * 1000, rows_produced=table.num_rows,
              status="SUCCESS", client=client, user=username, masked_columns=len(masked))
    if not record_reads:
        return table, masked
    try:
        from web import sandbox_reads
        sandbox_reads.record(username, set(gov.tables or []) | set(sandbox_reads.tables_in(sql)))
    except Exception as exc:                  # never fail a read over the record; a missing record copies fewer tags (logged)
        logger.warning(f"could not record the tables read by {username}'s notebook: {exc}")
    return table, masked


_DENIED_WORDS = ("denied", "permission", "not allowed", "no access", "cannot write", "read-only", "requires write")


async def _write(sql: str, user: dict) -> pa.Table:
    """A statement that is not a plain query: the SQL editor's own path (web/app.py run_sql_as), as this user, labelled
    NOTEBOOK_SANDBOX. Returns a one-row table (rows_affected, message); refusals and errors become 403 / 400."""
    from web import app as app_module
    res = await app_module.run_sql_as(app_module.QueryRequest(query=sql, catalog="warehouse"), user, client="NOTEBOOK_SANDBOX")
    if not res.get("success"):
        detail = str(res.get("error") or "The statement failed.")
        status = 403 if res.get("governance_blocked") or any(w in detail.lower() for w in _DENIED_WORDS) else 400
        raise HTTPException(status_code=status, detail=detail)
    rows = res.get("row_count")
    if rows is None:
        rows = len(res.get("data") or res.get("rows") or [])
    return pa.table({"rows_affected": pa.array([int(rows or 0)], pa.int64()),
                     "message": pa.array([str(res.get("message") or "OK")], pa.string())})


@router.post("/sql")
async def sandbox_sql(payload: SandboxSql, request: Request):
    user = _user_from_request(request)
    max_rows = min(payload.max_rows or MAX_ROWS_CEILING, MAX_ROWS_CEILING)
    from web.permissions import _plain_query
    if not _plain_query(payload.sql):
        table, masked = await _write(payload.sql, user), []
    else:
        table, masked = await asyncio.to_thread(_run, payload.sql, user, max_rows)
    return arrow_response(table, masked)


def arrow_response(table: pa.Table, masked) -> Response:
    sink = io.BytesIO()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    # Header values must be latin-1; the names come from the catalog, so escape rather than trust them.
    header = json.dumps([f"{m['table']}.{m['column']}:{m['mask']}" for m in masked], ensure_ascii=True)[:4000]
    return Response(content=sink.getvalue(), media_type="application/vnd.apache.arrow.stream",
                    headers={"X-Masked-Columns": header})


def kernel_read(sql: str, user: dict, max_rows: Optional[int]) -> Response:
    """POST /api/kernel/sql (app.py): one READING statement for a local notebook kernel, as the kernel's owner, governed like the SQL
    editor. Local kernels have no bucket credentials (they never get the studio's keys), so their reads of bucket tables come here
    (web/kernel_time_travel.py). Never a write: those stay with the kernel's own connection, or the SQL editor."""
    from web import pg_readonly
    from web.permissions import _plain_query
    try:
        kind = pg_readonly.classify(sql)
    except pg_readonly.ReadOnlyError as exc:
        raise HTTPException(status_code=400, detail=f"Only one reading query can go to the studio from a notebook: {exc}")
    if getattr(kind, "kind", None) not in (None, "query") or not _plain_query(sql):
        raise HTTPException(status_code=400, detail="Only one reading query (SELECT) can go to the studio from a notebook.")
    table, masked = _run(sql, user, min(max_rows or MAX_ROWS_CEILING, MAX_ROWS_CEILING), client="NOTEBOOK_KERNEL")
    # (reads are recorded as on the sandbox door: a sandboxed kernel can reach /api/kernel/ too, and its later
    # saveAsTable copies the tags of what it read)
    return arrow_response(table, masked)


@router.post("/tables/write")
async def sandbox_table_write(request: Request, catalog: str = "warehouse", schema: str = "", table: str = "", mode: str = "error_if_exists"):
    """A DataFrame from a sandboxed kernel (Arrow IPC stream body) written to catalog.schema.table as the kernel's user
    (web/sandbox_writes.py). 413 over SANDBOX_WRITE_MAX_MB, checked from Content-Length first and again while reading."""
    from web import sandbox_writes
    user = _user_from_request(request)
    limit = sandbox_writes.max_bytes()
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    too_big = HTTPException(status_code=413, detail=f"The DataFrame is too large to write from a notebook (over {limit // (1024 * 1024)} MB): "
                                                    "write it in parts with mode('append'), or with SQL.")
    # An oversized body is read to its end and dropped before the 413: answering while the kernel is still sending resets the
    # connection, and the cell would show "Connection reset" instead of the reason. Nothing above the limit is kept.
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size <= limit and declared <= limit:
            chunks.append(chunk)
        else:
            chunks = []
    if size > limit or declared > limit:
        raise too_big
    for value, what in ((schema, "schema"), (table, "table")):
        if not value:
            raise HTTPException(status_code=400, detail=f"Invalid {what} name: it is empty.")
    sandbox_writes._clean(catalog or "warehouse", "catalog"), sandbox_writes._clean(schema, "schema"), sandbox_writes._clean(table, "table")
    try:
        data = pa.ipc.open_stream(b"".join(chunks)).read_all()
    except Exception:
        raise HTTPException(status_code=400, detail="The body is not an Arrow IPC stream.")
    result = await asyncio.to_thread(sandbox_writes.write_dataframe, user, catalog, schema, table, mode, data)
    try:
        from web import app as app_module
        await asyncio.to_thread(app_module.refresh_shared_conn)   # waits for a write that holds the shared connection: the editor sees it at once
    except Exception:
        pass
    return result
