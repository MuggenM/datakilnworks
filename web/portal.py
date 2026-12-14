"""
The supplier portal: a second ASGI app (`uvicorn web.portal:portal`, compose service `datakilnworks-portal`) that faces outside
suppliers and mounts ONLY the portal routes (`PORTAL_ROUTES`, checked exactly by scratch/test_portal_surface.py). Design:
proposals/supplier-portal.md.

It reads only what the studio PUBLISHES for it (web/portal_publish.py: the suppliers, their audiences, the released apps and the rules on
them; its WAREHOUSE_DIR is that folder, read-only, with the released copies mounted at .portal), never the studio's own databases, tables
or .metadata, and runs as its own user (uid 29998). When the publication is out of date it closes (_portal_data_age). It never imports web.app: nothing of the studio's 600+ routes can be reached through it. What it writes (its sessions, signed with its own key; sign-in
challenges; the suppliers' passkeys; claimed enrolment links; its audit events) is in its own store, web/portal_state.py. Only `external` accounts are served (`auth.session_user(..., surface="portal")`), and the studio
refuses those, so each process only ever serves its own kind of account. Sessions travel in the portal's own cookie
(`dkw_portal_session`; cookies ignore ports, so on one host the studio's cookie would otherwise reach the portal), never as a
bearer token. There is no password sign-in: a supplier enrols through a single-use link and signs in with a passkey bound to the
portal's own hostname (`WEBAUTHN_RP_ID` / `WEBAUTHN_ORIGINS` of the portal service).

The shared security middlewares (web/http_security.py: security headers with the portal CSP, IP allowlist, CSRF, network policy)
wrap the portal's own gates: PORTAL=off (503 everywhere), the age of the published data, a 64 KB body cap, and default deny for /portal/api/*.
"""

import asyncio
import logging
import os
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from web import auth, http_security

logger = logging.getLogger("localspark.portal")

PORTAL_COOKIE = "dkw_portal_session"
BODY_CAP = 64 * 1024
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "portal")

# The complete list of what the portal mounts: (method, path), plus ("MOUNT", path) for the static files. Anything else is 404.
PORTAL_ROUTES = {
    ("POST", "/portal/api/auth/passkey/options"), ("POST", "/portal/api/auth/passkey/login"),
    ("POST", "/portal/api/auth/enroll/options"), ("POST", "/portal/api/auth/enroll/verify"),
    ("POST", "/portal/api/auth/logout"), ("GET", "/portal/api/me"), ("GET", "/"),
    ("GET", "/portal/api/apps"), ("GET", "/portal/api/apps/{app_id}"),
    ("POST", "/portal/api/apps/{app_id}/widgets/{widget_id}/query"), ("GET", "/portal/api/apps/{app_id}/widgets/{widget_id}/export"),
    ("MOUNT", "/static/portal"),
}
# The sign-in steps answer without a session (each checks its own challenge or single-use link token).
_PUBLIC = {("POST", "/portal/api/auth/passkey/options"), ("POST", "/portal/api/auth/passkey/login"),
           ("POST", "/portal/api/auth/enroll/options"), ("POST", "/portal/api/auth/enroll/verify")}

portal = FastAPI(title="Data Kiln Works supplier portal", docs_url=None, redoc_url=None, openapi_url=None)


def _off() -> bool:
    return os.getenv("PORTAL", "on").strip().lower() in ("off", "0", "false", "no")


def _token(request: Request) -> Optional[str]:
    return request.cookies.get(PORTAL_COOKIE) or None


def portal_user(request: Request) -> Dict[str, Any]:
    """The signed-in supplier behind the portal cookie (a live session of an `external` account), else 401."""
    cached = getattr(request.state, "_dkw_portal_user", None)
    if cached is not None:
        return cached
    user = auth.session_user(_token(request), surface="portal")
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in.")
    request.state._dkw_portal_user = user
    return user


def _view(u: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": u["id"], "username": u["username"], "display_name": u.get("display_name") or u["username"], "role": u["role"]}


def client_address(request: Request) -> str:
    """The caller's address as the IP allowlist sees it: the TCP peer, or X-Forwarded-For only from a trusted proxy (Traefik)."""
    from web import ip_allowlist
    try:
        c = ip_allowlist.resolve_client(request.client.host if request.client else None, dict(request.headers))
        return c.get("text") or "?"
    except Exception:
        return request.client.host if request.client else "?"


def _signin_limiter():
    from web.portal_apps import RateLimiter
    return RateLimiter("PORTAL_SIGNIN_PER_MINUTE", 30, 60)


SIGNIN_LIMITER = _signin_limiter()


# ---------------------------------------------------------------- the portal's own gates (registered first = innermost)

@portal.middleware("http")
async def _portal_signin_rate(request: Request, call_next):
    """The public sign-in steps are limited per client address (PORTAL_SIGNIN_PER_MINUTE, default 30 together): they need no
    session, so before this an anonymous flood could fill the challenge table (security check P1)."""
    if (request.method, request.url.path) in _PUBLIC and not SIGNIN_LIMITER.check(client_address(request)):
        return JSONResponse(status_code=429, content={"detail": "Too many sign-in attempts. Wait a minute and try again."},
                            headers={"Retry-After": "60"})
    return await call_next(request)


@portal.middleware("http")
async def _portal_gate(request: Request, call_next):
    """Default deny for /portal/api/*: everything but the sign-in steps needs a live supplier session."""
    path = request.url.path
    if path.startswith("/portal/api/") and (request.method, path) not in _PUBLIC:
        user = await asyncio.to_thread(auth.session_user, _token(request), "portal")
        if not user:
            return JSONResponse(status_code=401, content={"detail": "Please sign in."})
        request.state._dkw_portal_user = user
    return await call_next(request)


@portal.middleware("http")
async def _portal_body_cap(request: Request, call_next):
    """No portal request needs a large body: anything above 64 KB is refused from its Content-Length before a route reads it, and a
    body without a Content-Length (chunked) is refused outright (uvicorn never delivers more than the declared length)."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        raw = request.headers.get("content-length")
        if raw is None:
            if request.headers.get("transfer-encoding"):
                return JSONResponse(status_code=411, content={"detail": "A Content-Length is required."})
        else:
            try:
                n = int(raw)
            except ValueError:
                n = BODY_CAP + 1
            if n > BODY_CAP:
                return JSONResponse(status_code=413, content={"detail": "The request is too large."})
    return await call_next(request)


@portal.middleware("http")
async def _portal_data_age(request: Request, call_next):
    """The portal answers from what the studio published (web/portal_publish.py). When that is older than PORTAL_DATA_MAX_AGE, missing or
    unreadable, nothing is answered from it: rules and accounts may have changed since. Only signing out still works."""
    path = request.url.path
    if path.startswith("/portal/api/") and path != "/portal/api/auth/logout":
        from web import portal_publish
        if not await asyncio.to_thread(portal_publish.is_current):
            return JSONResponse(status_code=503, content={"detail": "The portal is being updated. Try again in a few minutes."}, headers={"Retry-After": "30"})
    return await call_next(request)


@portal.middleware("http")
async def _portal_off(request: Request, call_next):
    """PORTAL=off (read on every request): the portal answers 503 on every path and serves nothing."""
    if _off():
        return JSONResponse(status_code=503, content={"detail": "The supplier portal is switched off."})
    return await call_next(request)


http_security.install(portal, "portal", cookie_name=PORTAL_COOKIE)


# ---------------------------------------------------------------- sign-in

class EnrollOptionsPayload(BaseModel):
    token: str


class EnrollVerifyPayload(BaseModel):
    token: str
    challenge_id: str
    credential: Dict[str, Any]
    name: str = ""


class PasskeyLoginPayload(BaseModel):
    challenge_id: str
    credential: Dict[str, Any]


def _audit(actor: str, action: str, target: str, detail: Dict[str, Any]) -> None:
    """A governance_audit row, through the portal's outbox (the studio moves it in: the portal does not write the studio's files)."""
    from web import portal_state
    portal_state.outbox_add("governance", {"actor": actor, "action": action, "object": target, "detail": detail})


def _session(u: Dict[str, Any], request: Request, method: str) -> JSONResponse:
    from web import portal_state
    portal_state.outbox_add("login", {"user_id": u["id"]})          # users.last_login_at, set by the studio
    token = auth.create_access_token(u, request=request, method=method)      # an external account: the portal's key and store
    resp = JSONResponse(content={"success": True, "user": _view(u)})
    http_security.set_session_cookie(resp, token, request, cookie_name=PORTAL_COOKIE)
    return resp


def _supplier_or_none(uid: Optional[str]) -> Optional[Dict[str, Any]]:
    u = auth.get_user_by_id(uid) if uid else None
    if not u or u.get("role") != "external" or u.get("is_active", 1) != 1 or u.get("deleted_at") or auth.account_expired(u):
        return None
    return u


def _error(exc) -> HTTPException:
    from web import webauthn_auth
    return HTTPException(status_code=429 if isinstance(exc, webauthn_auth.TooManyChallenges) else 400, detail=str(exc))


def _enrollment_supplier(token: str) -> Dict[str, Any]:
    from web import webauthn_auth
    u = webauthn_auth.enrollment_user(token)
    if u.get("role") != "external":
        raise webauthn_auth.WebAuthnError("This enrolment link is not valid.")
    return u


@portal.post("/portal/api/auth/enroll/options")
async def enroll_options(payload: EnrollOptionsPayload, request: Request):
    """Public (the link's token is the credential): registration options for the supplier account the link belongs to."""
    from web import webauthn_auth
    try:
        u = await asyncio.to_thread(_enrollment_supplier, payload.token)
        out = await asyncio.to_thread(webauthn_auth.registration_options, u, dict(request.headers), True, "enroll", "portal", client_address(request))
    except webauthn_auth.WebAuthnError as exc:
        raise _error(exc)
    return {**out, "username": u["username"], "display_name": u.get("display_name") or u["username"]}


@portal.post("/portal/api/auth/enroll/verify")
async def enroll_verify(payload: EnrollVerifyPayload, request: Request):
    """Registers the supplier's passkey (user verification required), uses up the link and signs them in."""
    from web import webauthn_auth
    try:
        u = await asyncio.to_thread(_enrollment_supplier, payload.token)
        await asyncio.to_thread(webauthn_auth.register_with_link, u, payload.token, payload.challenge_id, payload.credential, payload.name, dict(request.headers))
    except webauthn_auth.WebAuthnError as exc:
        raise _error(exc)
    _audit(u["username"], "PASSKEY_ENROLL_USED", f"user:{u['username']}", {"surface": "portal"})
    return _session(auth.get_user_by_id(u["id"]), request, "passkey enrolment (portal)")


@portal.post("/portal/api/auth/passkey/options")
async def passkey_options(request: Request):
    """Sign-in step 1 (public): a challenge for a discoverable passkey; nothing about any account is revealed."""
    from web import webauthn_auth
    try:
        return await asyncio.to_thread(webauthn_auth.authentication_options, dict(request.headers), None, False, "portal", client_address(request))
    except webauthn_auth.WebAuthnError as exc:
        raise _error(exc)


@portal.post("/portal/api/auth/passkey/login")
async def passkey_login(payload: PasskeyLoginPayload, request: Request):
    """Sign-in step 2: a passkey assertion with user verification of an active supplier account is the whole sign-in."""
    from web import webauthn_auth
    try:
        uid = await asyncio.to_thread(webauthn_auth.finish_authentication, payload.challenge_id, payload.credential, dict(request.headers), None, False, "portal")
    except webauthn_auth.WebAuthnError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    u = _supplier_or_none(uid)
    if not u:
        raise HTTPException(status_code=401, detail="This passkey cannot be used to sign in here.")
    return _session(u, request, "passkey (portal)")


@portal.post("/portal/api/auth/logout")
async def logout(request: Request):
    """Ends the session on the server (a copy of the token stops working too) and clears the cookie."""
    await asyncio.to_thread(auth.end_session, _token(request), "signed out (portal)", "portal")
    resp = JSONResponse(content={"success": True})
    resp.delete_cookie(PORTAL_COOKIE)
    return resp


def _organisation(u: Dict[str, Any]) -> str:
    from web import groups
    gid = groups.audience_of(u)
    g = groups.get_group(gid) if gid else None
    return (g.get("description") or g.get("name")) if g else ""


@portal.get("/portal/api/me")
async def me(request: Request):
    u = portal_user(request)
    return {"authenticated": True, "user": _view(u), "organisation": await asyncio.to_thread(_organisation, u)}


# ---------------------------------------------------------------- released apps (web/portal_apps.py)

class WidgetQueryPayload(BaseModel):
    params: Dict[str, Any] = {}          # the only input: parameter values. A widget's SQL is never sent by the client.


def _session_key(request: Request) -> str:
    import hashlib
    return hashlib.sha256((_token(request) or "").encode()).hexdigest()[:24]


async def _apps_call(fn, *args):
    from web import portal_apps
    try:
        return await asyncio.to_thread(fn, *args)
    except portal_apps.PortalError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


@portal.get("/portal/api/apps")
async def list_apps(request: Request):
    from web import portal_apps
    return {"apps": await _apps_call(portal_apps.visible_apps, portal_user(request))}


@portal.get("/portal/api/apps/{app_id}")
async def get_app(app_id: str, request: Request):
    from web import portal_apps
    return {"app": await _apps_call(portal_apps.get_app, portal_user(request), app_id, _session_key(request))}


@portal.post("/portal/api/apps/{app_id}/widgets/{widget_id}/query")
async def widget_query(app_id: str, widget_id: str, payload: WidgetQueryPayload, request: Request):
    from web import portal_apps
    return await _apps_call(portal_apps.run_widget, portal_user(request), app_id, widget_id, payload.params or {}, _session_key(request))


@portal.get("/portal/api/apps/{app_id}/widgets/{widget_id}/export")
async def widget_export(app_id: str, widget_id: str, request: Request, format: str = "csv", params: str = ""):
    import json as _json
    from fastapi.responses import Response
    from web import portal_apps
    # A GET, so the CSRF gate does not look at it, yet it writes audit rows and spends the hourly export quota: a link on another
    # site (SameSite=Lax sends the cookie on a top-level navigation) must not do that. Same verdict as for a POST; the portal's own
    # download button sends Sec-Fetch-Site: same-origin.
    reason = http_security.csrf_verdict("POST", request.url.path, dict(request.headers), PORTAL_COOKIE in request.cookies)
    if reason:
        raise HTTPException(status_code=403, detail="Downloads start only from the portal itself.")
    try:
        values = _json.loads(params) if params else {}
        if not isinstance(values, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="params must be a JSON object.")
    data, media, filename = await _apps_call(portal_apps.export, portal_user(request), app_id, widget_id, values, format)
    return Response(content=data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- the page

@portal.get("/")
async def index():
    """The viewer page: a static file (no template), plain JS from /static/portal, nothing inline (the portal CSP allows no inline
    script or style and no eval)."""
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


# follow_symlink: chart.min.js in that folder is a link to the studio's own copy in web/static (one file in the repository).
portal.mount("/static/portal", StaticFiles(directory=STATIC_DIR, follow_symlink=True), name="portal-static")
