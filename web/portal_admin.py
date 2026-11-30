"""
The studio's administration of the supplier portal (router included by web/app.py; design proposals/supplier-portal.md §5):
audiences (one IAM group of kind `audience` per supplier organisation), the approver team (one group of kind `approver_team`) and
supplier accounts (role `external`, passkey-only, invited into exactly one audience with an enrolment link on the PORTAL's
address, `PORTAL_PUBLIC_URL`). Every route here is admin-only.
"""

import asyncio
import logging
import os
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from web import auth, groups
from web.auth import require_role

logger = logging.getLogger("localspark.portal_admin")

router = APIRouter()
_admin = require_role(["admin"])


def public_url() -> str:
    return (os.getenv("PORTAL_PUBLIC_URL") or "http://localhost:8892").strip().rstrip("/")


def account_seconds() -> int:
    """How long a supplier account lives after its invitation or last renewal: PORTAL_ACCOUNT_MONTHS (default 12)."""
    try:
        months = float(os.getenv("PORTAL_ACCOUNT_MONTHS", "12") or 12)
    except ValueError:
        months = 12.0
    return int(months * 30.44 * 86400)


def _write(sql: str, params: tuple) -> int:
    c = auth.get_db_connection()
    try:
        with c:
            return c.execute(sql, params).rowcount
    finally:
        c.close()


def _set_expiry(user_id: str) -> int:
    exp = int(time.time()) + account_seconds()
    _write("UPDATE users SET expires_at = ?, expiry_noted_at = NULL WHERE id = ?", (exp, user_id))
    return exp


def enroll_url(token: str) -> str:
    return f"{public_url()}/?enroll={token}"


def _audit(actor: Any, event: str, subject: str, detail: Dict[str, Any], audience: Optional[str] = None) -> None:
    from web import portal_store
    portal_store.audit(actor, event, audience=audience, detail=detail or None, subject=subject)


def _call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except groups.MembershipConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (groups.GroupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _audience(gid: str) -> Dict[str, Any]:
    g = groups.get_group(gid)
    if not g or g.get("kind") != "audience":
        raise LookupError("Audience not found.")
    return g


# ---------------------------------------------------------------- audiences

def create_audience(name: str, description: str, actor: str) -> Dict[str, Any]:
    """The audience group, its fixed schema `portal.<slug>` (a folder in the portal catalog) and the group's SELECT on that schema."""
    from web import portal_store, warehouses
    portal_store.init_portal_db()
    portal_store.ensure_portal_catalog()
    if portal_store.audience_by_slug(portal_store.slug_for_name(name)):
        raise ValueError(f"An audience with the schema name '{portal_store.slug_for_name(name)}' already exists; choose another name.")
    g = groups.create_group(name, description, actor)
    try:
        g = groups.set_kind(g["id"], "audience", actor)
        slug = portal_store.register_audience(g["id"], name)
        warehouses.create_catalog_schema(portal_store.CATALOG_ID, slug)
        groups.grant("schema", f"{portal_store.CATALOG_ID}.{slug}", f"group:{g['id']}", "SELECT", actor)
    except Exception:
        portal_store.forget_audience(g["id"])
        groups.delete_group(g["id"], actor, portal_cleanup=True)
        raise
    _audit(actor, "audience_created", f"group:{g['name']}", {"name": g["name"], "schema": slug}, audience=g["id"])
    return {**g, "slug": slug}


def list_audiences() -> list:
    from web import portal_store
    out = []
    for g in groups.list_groups():
        if g.get("kind") == "audience":
            out.append({**g, "slug": portal_store.audience_slug(g["id"]), "members": [{k: m[k] for k in ("id", "username", "display_name", "is_active")} for m in groups.list_members(g["id"])]})
    return out


def invite(gid: str, username: str, display_name: str, actor: str) -> Dict[str, Any]:
    """A new supplier account (role external, no password) in audience `gid`, and its single-use enrolment link for the portal."""
    from web import webauthn_auth
    _audience(gid)
    u = auth.create_passwordless_user(username, display_name, role="external")
    try:
        groups.add_members(gid, [u["id"]], actor)
        _set_expiry(u["id"])
        enr = webauthn_auth.issue_enrollment(u["id"], actor)
    except Exception:
        auth.delete_user(u["id"])
        raise
    _audit(actor, "account_invited", f"user:{u['username']}", {"user": u["username"]}, audience=gid)
    u = auth.get_user_by_id(u["id"])
    return {"user": u, "enroll_url": enroll_url(enr["token"]), "expires_at": enr.get("expires_at")}


def new_link(user_id: str, actor: str) -> Dict[str, Any]:
    """A fresh enrolment link for a supplier account (recovery, or the first link expired); it replaces an earlier unused one."""
    from web import webauthn_auth
    u = auth.get_user_by_id(user_id)
    if not u or u.get("deleted_at"):
        raise LookupError("User not found.")
    if u.get("role") != "external":
        raise ValueError("Enrolment links for the portal are only for supplier accounts.")
    enr = webauthn_auth.issue_enrollment(u["id"], actor)
    _audit(actor, "account_link_issued", f"user:{u['username']}", {"user": u["username"]}, audience=groups.audience_of(u))
    return {"enroll_url": enroll_url(enr["token"]), "expires_at": enr.get("expires_at")}


def renew(user_id: str, actor: str) -> int:
    """Renews a supplier account for another PORTAL_ACCOUNT_MONTHS from now; returns the new `expires_at`."""
    u = auth.get_user_by_id(user_id)
    if not u or u.get("deleted_at"):
        raise LookupError("User not found.")
    if u.get("role") != "external":
        raise ValueError("Only supplier accounts expire and are renewed.")
    exp = _set_expiry(user_id)
    _audit(actor, "account_renewed", f"user:{u['username']}", {"user": u["username"], "expires_at": exp}, audience=groups.audience_of(u))
    return exp


def portal_lifecycle_tick() -> list:
    """Supplier accounts whose expiry has passed and was not noted yet: every session revoked, one audit row each. Sign-in is refused
    anyway (auth.account_expired); this ends what is open and records it once. Returns the usernames handled."""
    now = int(time.time())
    c = auth.get_db_connection()
    try:
        rows = c.execute("""SELECT id, username FROM users WHERE role = 'external' AND expires_at IS NOT NULL AND expires_at <= ?
                            AND expiry_noted_at IS NULL AND deleted_at IS NULL""", (now,)).fetchall()
    finally:
        c.close()
    done = []
    for r in rows:
        if not _write("UPDATE users SET expiry_noted_at = ? WHERE id = ? AND expiry_noted_at IS NULL", (now, r["id"])):
            continue                                           # another process noted it first
        auth.revoke_user_sessions(r["id"], "account expired")
        _audit("system", "account_expired", f"user:{r['username']}", {"user": r["username"]}, audience=groups.audience_of({"id": r["id"]}))
        done.append(r["username"])
    return done


async def portal_lifecycle_loop(interval_seconds: int = 300):
    """Started in app.py's startup_event: notes expired supplier accounts every few minutes (in a worker thread)."""
    while True:
        try:
            await asyncio.to_thread(portal_lifecycle_tick)
        except Exception as exc:
            logger.warning(f"portal lifecycle tick failed: {exc}")
        await asyncio.sleep(interval_seconds)


def in_approver_team(user: Dict[str, Any]) -> bool:
    team = groups.approver_team_id()
    return bool(team and user and team in groups.group_ids_for(user))


def delete_audience(gid: str, actor: Any) -> None:
    """Ends an organisation's access at once: every copy dropped and its release withdrawn (managed job removed), the members' sessions
    revoked and their accounts deactivated (kept for the audit trail), the group deleted (its grants go with it), the schema removed."""
    import shutil
    from web import portal_build, portal_store
    g = _audience(gid)
    actor_name = actor.get("username") if isinstance(actor, dict) else str(actor)
    for ds in portal_store.list_datasets(gid):
        if ds["state"] != "withdrawn":
            with portal_build.COPY_LOCK:                        # no build writes the copy back
                portal_build.drop_copy(ds, actor, "audience deleted")
                c = portal_store._conn()
                try:
                    with c:
                        c.execute("UPDATE portal_datasets SET state = 'withdrawn', updated_at = ? WHERE id = ?", (int(time.time()), ds["id"]))
                finally:
                    c.close()
        portal_build.delete_job(ds["id"])
    for m in groups.list_members(gid):
        auth.update_user(m["id"], is_active=False)          # revokes the sessions too
        auth.revoke_user_sessions(m["id"], "audience deleted")
    slug = portal_store.audience_slug(gid)
    groups.delete_group(gid, actor_name, portal_cleanup=True)
    if slug:
        d = os.path.join(portal_store.catalog_path(), slug)
        if os.path.isdir(d) and not os.path.islink(d):
            shutil.rmtree(d)
        portal_store.forget_audience(gid)
    _audit(actor, "audience_deleted", f"group:{g['name']}", {"name": g["name"]}, audience=gid)


def set_approver_team(gid: str, actor: str) -> Dict[str, Any]:
    return groups.set_kind(gid, "approver_team", actor)


# ---------------------------------------------------------------- routes

class AudiencePayload(BaseModel):
    name: str
    description: str = ""


class InvitePayload(BaseModel):
    username: str
    display_name: str = ""


class ApproverTeamPayload(BaseModel):
    group_id: str


@router.post("/api/portal/audiences")
async def create_audience_endpoint(payload: AudiencePayload, current_user: Dict[str, Any] = Depends(_admin)):
    return {"audience": await asyncio.to_thread(_call, create_audience, payload.name, payload.description, current_user["username"])}


@router.get("/api/portal/audiences")
async def list_audiences_endpoint(current_user: Dict[str, Any] = Depends(_admin)):
    return {"audiences": await asyncio.to_thread(list_audiences)}


@router.post("/api/portal/audiences/{gid}/invite")
async def invite_endpoint(gid: str, payload: InvitePayload, current_user: Dict[str, Any] = Depends(_admin)):
    return await asyncio.to_thread(_call, invite, gid, payload.username, payload.display_name, current_user["username"])


@router.post("/api/portal/users/{user_id}/link")
async def link_endpoint(user_id: str, current_user: Dict[str, Any] = Depends(_admin)):
    return await asyncio.to_thread(_call, new_link, user_id, current_user["username"])


@router.put("/api/portal/approver-team")
async def approver_team_endpoint(payload: ApproverTeamPayload, current_user: Dict[str, Any] = Depends(_admin)):
    return {"team": await asyncio.to_thread(_call, set_approver_team, payload.group_id, current_user["username"])}


@router.post("/api/portal/users/{user_id}/renew")
async def renew_endpoint(user_id: str, current_user: Dict[str, Any] = Depends(_admin)):
    return {"expires_at": await asyncio.to_thread(_call, renew, user_id, current_user["username"])}


# ---------------------------------------------------------------- the approver team's review (filled in by the release flow)

def _release_call(fn, *args):
    from web import portal_release
    try:
        return fn(*args)
    except portal_release.ReleaseForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except portal_release.ReleaseConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


async def _team_only(user: Dict[str, Any]) -> None:
    if not await asyncio.to_thread(in_approver_team, user):
        raise HTTPException(status_code=403, detail="Only members of the approver team review releases.")


class GdprPayload(BaseModel):
    gdpr_ref: str = ""


class ReasonPayload(BaseModel):
    reason: str = ""


@router.get("/api/portal/review")
async def review_list_endpoint(current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_release
    await _team_only(current_user)
    return {"releases": await asyncio.to_thread(portal_release.review_list)}


@router.get("/api/portal/review/{dataset_id}")
async def review_detail_endpoint(dataset_id: str, current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_release
    await _team_only(current_user)
    return await asyncio.to_thread(_release_call, portal_release.review_detail, dataset_id)


@router.post("/api/portal/review/{dataset_id}/approve")
async def approve_endpoint(dataset_id: str, payload: GdprPayload, current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_release
    return {"dataset": await asyncio.to_thread(_release_call, portal_release.approve, dataset_id, current_user, payload.gdpr_ref)}


@router.post("/api/portal/review/{dataset_id}/reject")
async def reject_endpoint(dataset_id: str, payload: ReasonPayload, current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_release
    return {"dataset": await asyncio.to_thread(_release_call, portal_release.reject, dataset_id, current_user, payload.reason)}


@router.post("/api/portal/datasets/{dataset_id}/submit")
async def submit_endpoint(dataset_id: str, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_release
    return {"dataset": await asyncio.to_thread(_release_call, portal_release.submit, dataset_id, current_user)}


@router.post("/api/portal/datasets/{dataset_id}/withdraw")
async def withdraw_endpoint(dataset_id: str, payload: ReasonPayload, current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    """Admins and members of the approver team (portal_release.withdraw checks)."""
    from web import portal_release
    if current_user.get("role") not in ("admin", "release_approver") and not await asyncio.to_thread(in_approver_team, current_user):
        raise HTTPException(status_code=403, detail="Only administrators and the approver team withdraw releases.")
    return {"dataset": await asyncio.to_thread(_release_call, portal_release.withdraw, dataset_id, current_user, payload.reason)}


# ---------------------------------------------------------------- datasets (admins prepare them)

class DatasetPayload(BaseModel):
    name: Optional[str] = None
    audience_group_id: Optional[str] = None
    source_sql: Optional[str] = None
    columns: Optional[list] = None
    row_cap: Optional[int] = None
    schedule: Optional[str] = None
    downloadable: Optional[bool] = None


@router.get("/api/portal/datasets")
async def list_datasets_endpoint(audience: Optional[str] = None, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_store
    return {"datasets": await asyncio.to_thread(portal_store.list_datasets, audience)}


@router.post("/api/portal/datasets")
async def create_dataset_endpoint(payload: DatasetPayload, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_store
    raw = {k: v for k, v in payload.model_dump().items() if v is not None}
    return {"dataset": await asyncio.to_thread(_call, portal_store.create_dataset, raw, current_user)}


@router.get("/api/portal/datasets/{dataset_id}")
async def get_dataset_endpoint(dataset_id: str, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_store
    d = await asyncio.to_thread(portal_store.get_dataset, dataset_id)
    if not d:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return {"dataset": d}


@router.put("/api/portal/datasets/{dataset_id}")
async def update_dataset_endpoint(dataset_id: str, payload: DatasetPayload, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_store
    raw = {k: v for k, v in payload.model_dump().items() if v is not None and k != "audience_group_id"}
    return {"dataset": await asyncio.to_thread(_call, portal_store.update_dataset, dataset_id, raw, current_user)}


@router.delete("/api/portal/audiences/{gid}")
async def delete_audience_endpoint(gid: str, current_user: Dict[str, Any] = Depends(_admin)):
    await asyncio.to_thread(_call, delete_audience, gid, current_user)
    return {"success": True}


# ---------------------------------------------------------------- the approver team's notification channel

class ChannelPayload(BaseModel):
    kind: str
    target: str
    enabled: bool = True


@router.get("/api/portal/channel")
async def get_channel_endpoint(current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_notify
    return {"channel": await asyncio.to_thread(portal_notify.get_channel)}


@router.put("/api/portal/channel")
async def set_channel_endpoint(payload: ChannelPayload, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_notify
    return {"channel": await asyncio.to_thread(_call, portal_notify.set_channel, payload.kind, payload.target, payload.enabled, current_user)}


# ---------------------------------------------------------------- releasing an app (a dashboard app) to audiences

class AppAudiencesPayload(BaseModel):
    audiences: list = []


@router.get("/api/portal/apps")
async def list_portal_apps_endpoint(current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_apps
    return {"apps": await asyncio.to_thread(portal_apps.list_portal_apps)}


@router.put("/api/portal/apps/{dashboard_id}")
async def set_app_audiences_endpoint(dashboard_id: str, payload: AppAudiencesPayload, current_user: Dict[str, Any] = Depends(_admin)):
    from web import portal_apps
    return {"app": await asyncio.to_thread(_call, portal_apps.set_app_audiences, dashboard_id, payload.audiences, current_user)}


# ---------------------------------------------------------------- reports (admins and the approver team)

async def _reporter(user: Dict[str, Any]) -> None:
    if user.get("role") != "admin" and not await asyncio.to_thread(in_approver_team, user):
        raise HTTPException(status_code=403, detail="Reports are for administrators and the approver team.")


def _csv(data: bytes, name: str):
    from fastapi.responses import Response
    return Response(content=data, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@router.get("/api/portal/reports/audiences")
async def report_audiences(format: str = "", current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_reports
    await _reporter(current_user)
    if format == "csv":
        return _csv(await asyncio.to_thread(portal_reports.audiences_csv), "portal_audiences")
    return {"audiences": await asyncio.to_thread(portal_reports.audiences)}


@router.get("/api/portal/reports/datasets/{dataset_id}")
async def report_dataset(dataset_id: str, format: str = "", current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_reports
    await _reporter(current_user)
    if format == "csv":
        return _csv(await asyncio.to_thread(_call, portal_reports.dataset_csv, dataset_id), f"portal_dataset_{dataset_id}")
    return await asyncio.to_thread(_call, portal_reports.dataset_report, dataset_id)


@router.get("/api/portal/reports/downloads")
async def report_downloads(request: Request, audience: Optional[str] = None, format: str = "",
                           current_user: Dict[str, Any] = Depends(auth.get_current_user)):
    from web import portal_reports
    await _reporter(current_user)

    def num(name: str) -> Optional[int]:
        v = request.query_params.get(name)
        try:
            return int(v) if v not in (None, "") else None
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} is a unix time in seconds.")
    frm, to = num("from"), num("to")
    if format == "csv":
        return _csv(await asyncio.to_thread(portal_reports.downloads_csv, frm, to, audience), "portal_downloads")
    return await asyncio.to_thread(portal_reports.downloads, frm, to, audience)
