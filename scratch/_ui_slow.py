"""Shared by the browser scripts: UI_SLOW=<factor> (default 1, CI uses 3) multiplies every fixed sleep and Playwright wait_for_timeout, because a shared CI runner
is several times slower than a workstation. `import _ui_slow` first thing in a script, then `_ui_slow.apply(page)` for each page.

Importing it also makes every page print each request the browser gave up on, with Chromium's own reason (`[net] ... -> net::ERR_...`):
a "Failed to fetch" in the page says nothing about why, and the gate's flaky browser tests needed that answer. Navigation aborts
(net::ERR_ABORTED of a request the page itself replaced) are normal and printed too, marked as such."""
import os
import time

FACTOR = float(os.getenv("UI_SLOW", "1"))
if FACTOR != 1 and not getattr(time, "_ui_slow_patched", False):
    _sleep = time.sleep
    time.sleep = lambda s: _sleep(s * FACTOR)
    time._ui_slow_patched = True


def _log_failed(request):
    try:
        reason = request.failure or "?"
    except Exception:
        reason = "?"
    note = " (normal: the page dropped it)" if "ERR_ABORTED" in str(reason) else ""
    print(f"  [net] {time.strftime('%H:%M:%S')} request failed: {request.method} {request.url[:160]} -> {reason}{note}", flush=True)


def _watch(page):
    if not getattr(page, "_ui_net_watched", False):
        page.on("requestfailed", _log_failed)
        page._ui_net_watched = True
    return page


try:
    from playwright.sync_api._generated import Browser as _Browser, BrowserContext as _Context
    if not getattr(_Context, "_ui_net_patched", False):
        _ctx_new_page, _br_new_page = _Context.new_page, _Browser.new_page
        _Context.new_page = lambda self, *a, **k: _watch(_ctx_new_page(self, *a, **k))
        _Browser.new_page = lambda self, *a, **k: _watch(_br_new_page(self, *a, **k))
        _Context._ui_net_patched = True
except Exception:          # no Playwright here (a script that only uses the helpers): nothing to watch
    pass


def apply(page):
    if FACTOR != 1 and not getattr(page, "_ui_slow_patched", False):
        original = page.wait_for_timeout
        page.wait_for_timeout = lambda ms: original(ms * FACTOR)
        page._ui_slow_patched = True
    return page


def open_studio(page, url, timeout_s=90):
    """The studio page, ready to use: a first load on a busy gate machine (Monaco and the other scripts) took longer than Playwright's
    30 s, and a page.evaluate right after goto found no Alpine yet ("Alpine is not defined"). Waits for both, up to `timeout_s`."""
    page.goto(url, wait_until="networkidle", timeout=timeout_s * 1000)
    page.wait_for_function("() => !!(window.Alpine && Alpine.$data(document.body))", timeout=timeout_s * 1000)
    return page
