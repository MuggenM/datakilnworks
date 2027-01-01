"""Routes of the LLM gateway (web/llm_gateway.py): one's own usage, everyone's for admins, and the limits per role (admin)."""
import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException

from web import llm_gateway
from web.auth import get_current_user

router = APIRouter(tags=["llm"])


def _admin(user: Dict[str, Any]) -> None:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can do this.")


@router.get("/api/llm/usage")
async def llm_usage(days: int = 7, all: int = 0, user: Dict[str, Any] = Depends(get_current_user)):
    """LLM calls summed by day, feature, provider and model: the caller's own; `all=1` (admins) everyone's, by user too."""
    if days not in (1, 7, 30):
        raise HTTPException(status_code=400, detail="days must be 1, 7 or 30")
    if all:
        _admin(user)
    name = user.get("username") or "-"
    out = await asyncio.to_thread(llm_gateway.usage, None if all else name, days)
    role_limits = llm_gateway._role_limits(await asyncio.to_thread(llm_gateway.limits), user.get("role") or "user")
    out["today"] = {"tokens": await asyncio.to_thread(llm_gateway.tokens_today, name), "limit": role_limits["tokens_per_day"],
                    "calls_per_minute": role_limits["calls_per_minute"], "providers": role_limits["providers"]}
    return out


@router.get("/api/llm/limits")
async def llm_limits(user: Dict[str, Any] = Depends(get_current_user)):
    _admin(user)
    return {"limits": await asyncio.to_thread(llm_gateway.limits), "features": list(llm_gateway.FEATURES),
            "interactive": sorted(llm_gateway.INTERACTIVE), "providers": list(llm_gateway.PROVIDERS), "roles": list(llm_gateway.ROLES)}


@router.put("/api/llm/limits")
async def llm_limits_save(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(get_current_user)):
    _admin(user)
    try:
        clean = llm_gateway.clean_limits(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    def save():
        from web import llm_settings
        from web.governance import store
        llm_settings.save_llm_config({"llm_limits": clean}, updated_by=user.get("username") or "admin")
        store.init_governance_db()
        conn = store.get_db()
        try:
            store.write_audit(conn, user.get("username") or "unknown", "LLM_LIMITS_SAVE", "llm_limits", {"roles": sorted(clean["roles"])})
            conn.commit()
        finally:
            conn.close()
    await asyncio.to_thread(save)
    return {"limits": clean}
