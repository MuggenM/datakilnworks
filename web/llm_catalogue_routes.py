"""Routes of the model catalogue (web/llm_catalogue.py), admin only: the LLM servers with what each offers now and which models are
ticked, saving them, and asking one server again. Every server is asked in a worker thread (never on the event loop); one that does
not answer is listed as not reachable with the models stored for it. The addresses are shown to the admin; no answer carries a key."""
import asyncio
from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends, HTTPException

from web import llm_adapters, llm_catalogue, llm_settings
from web.auth import get_current_user

router = APIRouter(tags=["llm"])


def _admin(user: Dict[str, Any]) -> None:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can do this.")


def _listing(server: Dict[str, Any], public: Dict[str, Any]) -> Dict[str, Any]:
    """`public` (a public_servers entry) with the server's own list merged in: every model it offers now (unticked unless stored
    ticked), the stored ones it no longer lists (`offered: false`), `loaded` / `pinned`, and `reachable` / `error`."""
    out = dict(public)
    out["address"] = "" if server["type"] in llm_catalogue.CLOUD_TYPES else (server.get("address") or "")   # admins see it; never a key
    stored = {m["id"]: m for m in public.get("models") or []}
    if server["type"] in llm_catalogue.CLOUD_TYPES:
        now = [{"id": mid, "kind": "chat", "loaded": False, "pinned": False}
               for mid in llm_catalogue.CLOUD_MODELS.get(server["type"], [])]
        out["reachable"], out["error"] = True, ""
    else:
        try:
            now = llm_adapters.adapter(server).models()
            out["reachable"], out["error"] = True, ""
        except llm_adapters.AdapterError as e:
            now, out["reachable"], out["error"] = [], False, str(e)
    models: List[Dict[str, Any]] = []
    seen = set()
    for m in now:
        old = stored.get(m["id"]) or {}
        models.append({"id": m["id"], "kind": old.get("kind") or m.get("kind") or "chat", "ticked": bool(old.get("ticked")),
                       "alias": llm_catalogue.alias_of(server, m["id"]), "loaded": bool(m.get("loaded")),
                       "pinned": bool(m.get("pinned")), "offered": True})
        seen.add(m["id"])
    for mid, old in stored.items():
        if mid not in seen:
            models.append({**old, "loaded": False, "pinned": False, "offered": False if out["reachable"] else None})
    models.sort(key=lambda m: (not m["ticked"], m["id"].lower()))
    out["models"] = models
    return out


async def _servers_view() -> Dict[str, Any]:
    cfg = await asyncio.to_thread(llm_settings.load_llm_config)
    raw = {s["id"]: s for s in llm_catalogue.servers(cfg)}
    public = llm_catalogue.public_servers(cfg)
    have = {s["type"] for s in raw.values()}
    for typ, key_field in llm_catalogue.CLOUD_KEY.items():     # a cloud key set after the servers were saved: offer its models
        if typ not in have and (cfg.get(key_field) or "").strip():
            s = {"id": typ, "name": llm_catalogue.TYPE_NAMES[typ], "type": typ, "machine": "", "prefix": llm_catalogue.DEFAULT_PREFIX[typ],
                 "models": []}
            raw[typ] = s
            public.append({**{k: s[k] for k in ("id", "name", "type", "machine", "prefix")}, "has_key": True, "models": []})
    listed = await asyncio.gather(*(asyncio.to_thread(_listing, raw[p["id"]], p) for p in public))
    return {"servers": list(listed), "default_model": cfg.get("default_model") or "", "fallback_model": cfg.get("fallback_model") or "",
            "types": list(llm_catalogue.TYPES), "type_names": dict(llm_catalogue.TYPE_NAMES), "prefixes": dict(llm_catalogue.DEFAULT_PREFIX)}


@router.get("/api/llm/servers")
async def llm_servers(user: Dict[str, Any] = Depends(get_current_user)):
    _admin(user)
    return await _servers_view()


def _save(payload: Dict[str, Any], user: Dict[str, Any]) -> None:
    current = llm_settings.load_llm_config()
    servers = llm_catalogue.clean_servers(payload.get("servers") or [], llm_catalogue.servers(current))
    chat = {llm_catalogue.alias_of(s, m["id"]) for s in servers for m in s.get("models") or []
            if m.get("ticked") and m.get("kind", "chat") == "chat"}
    for field, label in (("default_model", "default model"), ("fallback_model", "fallback model")):
        name = str(payload.get(field) or "").strip()
        if name and name not in chat:
            raise ValueError(f"the {label} {name} is not a ticked chat model")
    llm_settings.save_llm_config({"llm_servers": payload.get("servers") or [],
                                  "default_model": str(payload.get("default_model") or "").strip(),
                                  "fallback_model": str(payload.get("fallback_model") or "").strip()},
                                 updated_by=user.get("username") or "unknown")
    from web.governance import store
    with store.get_db() as conn:
        store.write_audit(conn, user.get("username") or "unknown", "LLM_SERVERS_SAVE", "llm_servers",
                          {"servers": [s["name"] for s in servers]})


@router.put("/api/llm/servers")
async def save_llm_servers(payload: Dict[str, Any] = Body(...), user: Dict[str, Any] = Depends(get_current_user)):
    _admin(user)
    if not isinstance(payload.get("servers"), list):
        raise HTTPException(status_code=400, detail="servers must be a list")
    try:
        await asyncio.to_thread(_save, payload, user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _servers_view()


@router.post("/api/llm/servers/{server_id}/refresh")
async def refresh_llm_server(server_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    _admin(user)
    cfg = await asyncio.to_thread(llm_settings.load_llm_config)
    raw = {s["id"]: s for s in llm_catalogue.servers(cfg)}
    if server_id not in raw:
        raise HTTPException(status_code=404, detail="No such server.")
    public = next(p for p in llm_catalogue.public_servers(cfg) if p["id"] == server_id)
    return await asyncio.to_thread(_listing, raw[server_id], public)
