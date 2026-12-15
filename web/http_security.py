"""
The HTTP security middlewares shared by the studio (`web.app:app`) and the supplier portal (`web.portal:portal`): the per-user /
per-role network policy, the CSRF origin check, the IP allowlist and the security headers with the Content-Security-Policy. Both
apps call `install(app, surface, cookie_name=...)` once, after registering their own gates, so these wrap them (Starlette runs the
middleware registered last first): security headers outermost, then the IP allowlist, then CSRF, then the network policy.

They were defined inline in app.py; moving them here changed no behaviour for the studio (same order, same answers). A gate that is
wrong for a legitimate portal case gets the narrowest exception, never a weaker gate.
"""

import logging
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from web import auth, sandbox_client

logger = logging.getLogger("localspark.studio")

SURFACES = ("studio", "portal")
_API_PREFIX = {"studio": "/api/", "portal": "/portal/api/"}

# ---------------------------------------------------------------- shared helpers


def request_is_https(request: Optional[Request]) -> bool:
    """https as the browser sees it: the socket itself, or X-Forwarded-Proto from a trusted proxy (the studio runs with
    --no-proxy-headers, so uvicorn never rewrites the scheme by itself)."""
    if request is None:
        return False
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto != "https":
        return False
    from web import ip_allowlist
    try:
        return ip_allowlist.is_trusted_proxy(request.client.host if request.client else None)
    except Exception:
        return False


def cookie_secure(request: Optional[Request], hint: bool = False) -> bool:
    """`Secure` for the session cookie. COOKIE_SECURE=true|false overrides; `auto` (default) = https detected (or `hint`, the SSO
    paths' own https base URL). Behind a proxy that is not in TRUSTED_PROXIES set COOKIE_SECURE=true."""
    env = os.getenv("COOKIE_SECURE", "auto").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return hint or request_is_https(request)


def set_session_cookie(response, token: str, request: Optional[Request], *, cookie_name: str, hint: bool = False) -> None:
    """The session cookie, the same way on both surfaces: HttpOnly, SameSite=Lax, a day, Secure per `cookie_secure`."""
    response.set_cookie(key=cookie_name, value=token, max_age=86400, httponly=True, samesite="lax",
                        secure=cookie_secure(request, hint))


def gate_session_user(request: Request, token: str, surface: str = "studio") -> Optional[Dict[str, Any]]:
    """auth.session_user for the gate middlewares of this surface, computed once per request (several gates ask)."""
    cached = getattr(request.state, "_dkw_gate_user", None)
    if cached is not None and cached[0] == token:
        return cached[1]
    user = auth.session_user(token, surface=surface)
    if user is None and surface == "studio" and (request.headers.get("Authorization") or "") == f"Bearer {token}":
        from web import kernel_api_token          # a notebook kernel's token: MLflow routes only (web/kernel_api_token.py)
        user = kernel_api_token.user_for(token, request.url.path)
    request.state._dkw_gate_user = (token, user)
    return user


# ---------------------------------------------------------------- CSRF

_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_CSRF_EXEMPT = {"/api/auth/saml/acs"}      # the IdP's own cross-site POST (it carries no session cookie anyway: SameSite=Lax)


def _csrf_trusted_hosts() -> set:
    out = set()
    for o in (os.getenv("CSRF_TRUSTED_ORIGINS", "") or "").split(","):
        o = o.strip().lower()
        if o:
            out.add(urlparse(o).netloc if "://" in o else o)
    return out


def csrf_verdict(method: str, path: str, headers: Dict[str, str], has_session_cookie: bool) -> Optional[str]:
    """None = allowed, else the reason a state-changing request is refused as cross-site. Applies only to requests that carry the
    session cookie (bearer-token clients -- SCIM, Delta Sharing, S3 hooks, apps, the sandbox -- cannot be forged by a browser).
    Order: Fetch Metadata (`Sec-Fetch-Site`, every current browser), then `Origin`, then `Referer`; a request with none of them is
    not from a current browser and is let through (SameSite=Lax already keeps the cookie off cross-site POSTs). The expected host
    is the request's own Host header (a proxy that keeps Host -- Traefik does by default -- needs nothing), plus
    CSRF_TRUSTED_ORIGINS."""
    if method.upper() not in _CSRF_METHODS or not has_session_cookie or path in _CSRF_EXEMPT:
        return None
    if os.getenv("CSRF_CHECK", "on").strip().lower() in ("off", "0", "false", "no"):
        return None
    h = {k.lower(): v for k, v in headers.items()}
    site = h.get("sec-fetch-site", "").strip().lower()
    if site in ("same-origin", "none"):
        return None
    host = h.get("host", "").strip().lower()
    allowed = {host} | _csrf_trusted_hosts()
    origin = h.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            return "Origin: null"
        if urlparse(origin.lower()).netloc in allowed:
            return None
        return f"Origin {origin[:100]}"
    referer = h.get("referer", "").strip()
    if referer:
        if urlparse(referer.lower()).netloc in allowed:
            return None
        return "Referer from another site"
    if site in ("same-site", "cross-site"):
        return f"Sec-Fetch-Site: {site}"
    return None


# ---------------------------------------------------------------- headers

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


# ---------------------------------------------------------------- install


def install(app, surface: str, *, cookie_name: str) -> None:
    """Registers the shared middlewares on `app`, in the order that makes `_security_headers` the outermost. Call it after the
    app's own gates."""
    if surface not in SURFACES:
        raise ValueError(f"unknown surface {surface!r}")
    prefix = _API_PREFIX[surface]
    # What a request may still do while its own account is blocked by a per-user/role network policy: see it and sign out.
    network_allowed = {"/api/auth/logout", "/api/auth/me"} if surface == "studio" else {"/portal/api/auth/logout", "/portal/api/me"}

    @app.middleware("http")
    async def _network_policy_gate(request: Request, call_next):
        """
        Per-user or per-role network policy (web/ip_allowlist.py), on top of the global allowlist below. Unlike that one, this can
        only ever apply to an authenticated session: there is no identity yet to check a per-user policy against for the login page
        itself, an SSO callback or /docs, so those stay governed by the global allowlist alone. Only ever gates the API, mirroring
        `_must_change_password_gate` (including its staleness check) so the page shell can still load and the account holder can
        see why they are blocked and sign out; a direct API call cannot skip it either.
        """
        path = request.url.path
        if not path.startswith(prefix) or path in network_allowed or path.startswith("/api/sandbox/"):
            return await call_next(request)
        token = request.cookies.get(cookie_name)
        if token:
            user = gate_session_user(request, token, surface)
            if user:
                from web import ip_allowlist
                try:
                    ok, policy, client = ip_allowlist.check_user_network(user, request.client.host if request.client else None, dict(request.headers))
                except Exception as exc:                        # a bug here must not lock everybody out; it is logged loudly
                    logger.error(f"per-user network policy check failed, letting the request through: {exc}", exc_info=True)
                    return await call_next(request)
                if not ok:
                    ip_allowlist.record("block", client, request.method, path, source="network_policy",
                                        principal=f"{policy['principal_type']}:{policy['principal_id']}")
                    return JSONResponse(status_code=403, content={
                        "detail": "Your account's network policy does not allow access from your current address.",
                        "ip_blocked": True, "your_address": client.get("text", "")})
        return await call_next(request)

    @app.middleware("http")
    async def _csrf_origin_gate(request: Request, call_next):
        """Refuses cross-site state-changing requests made with the session cookie (CSRF), beyond what SameSite=Lax already blocks:
        a sibling subdomain counts as same-site for Lax, but not as same-origin here. See csrf_verdict."""
        why = csrf_verdict(request.method, request.url.path, dict(request.headers), cookie_name in request.cookies)
        if why:
            logger.warning(f"CSRF: refused {request.method} {request.url.path} ({why})")
            return JSONResponse(status_code=403, content={"detail": "Cross-site request refused. Reload the page and try again.", "csrf": True})
        return await call_next(request)

    @app.middleware("http")
    async def _ip_allowlist_gate(request: Request, call_next):
        """
        Per-deployment IP allowlist (web/ip_allowlist.py). Registered after the other gates so it runs first: an address outside the
        rules gets a 403 before login, SSO callbacks, the UI shell or /docs are served. Off by default; `monitor` only records what
        would have been refused.
        """
        from web import ip_allowlist
        try:
            peer = request.client.host if request.client else None
            pg_gateway = False
            if request.url.path.startswith("/api/pgwire/"):
                from web import pg_wire
                pg_gateway = pg_wire.gateway_request_ok(request.headers)
            verdict, client, why = ip_allowlist.check_request(peer, dict(request.headers), request.url.path,
                                                              sandbox_peer=sandbox_client.is_sandbox_peer(peer), pg_gateway=pg_gateway)
        except Exception as exc:                                   # a bug here must not lock everybody out; it is logged loudly
            logger.error(f"IP allowlist check failed, letting the request through: {exc}", exc_info=True)
            return await call_next(request)
        if verdict == "allow":
            return await call_next(request)
        ip_allowlist.record(verdict, client, request.method, request.url.path)
        if verdict == "would_block":
            return await call_next(request)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/portal/api/"):
            return JSONResponse(status_code=403, content={"detail": "Access from your network address is not allowed.", "ip_blocked": True, "your_address": client["text"]})
        import html as _html                      # the address can be a raw X-Forwarded-For hop (security check P6): always escaped
        return HTMLResponse(status_code=403, content=f"<!doctype html><title>Access denied</title><body style='font-family:sans-serif;margin:3rem'><h2>Access denied</h2><p>This Data Kiln Works Studio only accepts connections from approved networks. Your address is <code>{_html.escape(client.get('text') or 'unknown')}</code>.</p><p>Ask an administrator to add it.</p></body>")

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        """Baseline browser hardening on every response, including the gates' own refusals (registered last, so it wraps them).
        `setdefault`: a route that sets its own (web/apps.py: CSP, frame-ancestors) keeps it. HSTS only over https.
        Every HTML response gets a Content-Security-Policy (web/csp.py) whose script nonce is the one the template rendered
        (`request.state.csp_nonce`, made here before the route runs)."""
        from web import csp
        request.state.csp_nonce = csp.new_nonce()
        resp = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        name = csp.header_name()
        if name and (resp.headers.get("content-type") or "").startswith("text/html") \
                and "content-security-policy" not in resp.headers and "content-security-policy-report-only" not in resp.headers:
            resp.headers[name] = csp.policy_for(request.url.path, request.state.csp_nonce, surface)
        if request_is_https(request):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp
