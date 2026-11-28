"""
The studio's administration of the supplier portal (router included by web/app.py; design proposals/supplier-portal.md §5):
audiences (one IAM group of kind `audience` per supplier organisation), the approver team (one group of kind `approver_team`) and
supplier accounts (role `external`, passkey-only, invited into exactly one audience with an enrolment link on the PORTAL's
address, `PORTAL_PUBLIC_URL`). Every route here is admin-only.
"""

import asyncio
import logging
import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from web import auth, groups
from web.auth import require_role

logger = logging.getLogger("localspark.portal_admin")

router = APIRouter()
_admin = require_role(["admin"])


def public_url() -> str:
    return (os.getenv("PORTAL_PUBLIC_URL") or "http://localhost:8892").strip().rstrip("/")


def enroll_url(token: str) -> str:
    return f"{public_url()}/?enroll={token}"


def _audit(actor: str, action: str, target: str, detail: Dict[str, Any]) -> None:
    groups._audit(actor, action, target, detail)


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
    g = groups.create_group(name, description, actor)
    try:
        return groups.set_kind(g["id"], "audience", actor)
    except Exception:
        groups.delete_group(g["id"], actor)
        raise


def list_audiences() -> list:
    out = []
    for g in groups.list_groups():
        if g.get("kind") == "audience":
            out.append({**g, "members": [{k: m[k] for k in ("id", "username", "display_name", "is_active")} for m in groups.list_members(g["id"])]})
    return out


def invite(gid: str, username: str, display_name: str, actor: str) -> Dict[str, Any]:
    """A new supplier account (role external, no password) in audience `gid`, and its single-use enrolment link for the portal."""
    from web import webauthn_auth
    _audience(gid)
    u = auth.create_passwordless_user(username, display_name, role="external")
    try:
        groups.add_members(gid, [u["id"]], actor)
        enr = webauthn_auth.issue_enrollment(u["id"], actor)
    except Exception:
        auth.delete_user(u["id"])
        raise
    _audit(actor, "PORTAL_ACCOUNT_INVITE", f"user:{u['username']}", {"audience": gid})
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
    _audit(actor, "PORTAL_ACCOUNT_LINK", f"user:{u['username']}", {})
    return {"enroll_url": enroll_url(enr["token"]), "expires_at": enr.get("expires_at")}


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
