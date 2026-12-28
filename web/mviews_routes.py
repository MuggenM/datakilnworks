"""Routes of the self-refreshing views (web/mviews.py): the Refresh tab of a table. Separate from mviews.py because web.auth may only be
imported where an account store exists (mviews is imported by the ingestion target check)."""
import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException

from web import mviews
from web.auth import get_current_user

router = APIRouter(tags=["materialized-views"])


def _visible(user: Dict[str, Any], catalog: str, schema: str, name: str) -> Dict[str, Any]:
    from web import table_access
    view = mviews.get(catalog, schema, name)
    if not view or not table_access.can_access_table(user, view["catalog"], view["schema"], view["name"], "READ"):
        raise HTTPException(status_code=404, detail="Not found")
    return view


def describe(user: Dict[str, Any], catalog: str, schema: str, name: str) -> Dict[str, Any]:
    """What a reader may know (how it refreshes, state, time, rows); the query, its sources and errors only for a manager."""
    view = _visible(user, catalog, schema, name)
    manage = mviews.may_manage(user, view)
    out = {"name": mviews.ref_of(view), "refresh": view["refresh"], "state": view["state"], "paused": view["paused"],
           "last_refresh_at": view["last_refresh_at"], "rows": view["rows"], "owner": view["owner"], "can_manage": manage}
    if manage:
        out.update(query=view["query"], sources=view["sources"], message=view["message"], refreshes=mviews.refreshes(view["id"]))
    elif view["state"] == "failed":
        out["note"] = "The last refresh failed; the view holds the result of the last good one."
    return out


def _act(user: Dict[str, Any], catalog: str, schema: str, name: str, action: str) -> Dict[str, Any]:
    view = _visible(user, catalog, schema, name)
    if not mviews.may_manage(user, view):
        raise HTTPException(status_code=403, detail="Only the view's owner, an admin or a manager of its catalog may do this.")
    if action == "refresh":
        r = mviews.refresh(view["id"], actor=user.get("username") or "?")
        return {"ok": r["ok"], "rows": r["rows"], "state": r["state"], "message": r["message"]}
    mviews.execute_statement({"action": action, "name": [view["catalog"], view["schema"], view["name"]], "if_exists": False},
                             user, view["catalog"])
    if action == "drop":                         # = DROP MATERIALIZED VIEW: definition, refresh job and table together
        return {"ok": True, "dropped": True}
    return {"ok": True, "paused": mviews.get_by_id(view["id"])["paused"]}


async def _http(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except mviews.MviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@router.get("/api/mviews/{catalog}/{schema}/{name}")
async def mview_get(catalog: str, schema: str, name: str, user: Dict[str, Any] = Depends(get_current_user)):
    return await _http(describe, user, catalog, schema, name)


@router.post("/api/mviews/{catalog}/{schema}/{name}/{action}")
async def mview_action(catalog: str, schema: str, name: str, action: str, user: Dict[str, Any] = Depends(get_current_user)):
    if action not in ("refresh", "pause", "resume", "drop"):
        raise HTTPException(status_code=404, detail="Not found")
    return await _http(_act, user, catalog, schema, name, action)
