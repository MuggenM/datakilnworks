# Dashboard colours Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An organisation-wide accent colour and chart palette, overridable per dashboard, applied to dashboard charts in the studio, the embedded view and the supplier portal.

**Architecture:** A new module `web/dashboard_style.py` validates and resolves styles (dashboard's own, else the organisation's in
`brand_config.json` key `dashboard_style`, else the built-in Default). The dashboard GET returns the resolved `colors`; the portal's
published app carries the resolved `style`; the three renderers read colours from there instead of literals.

**Tech Stack:** FastAPI, Alpine.js + ECharts (studio, embed), plain JS + Chart.js (portal).

**Spec:** `docs/superpowers/specs/2026-12-26-dashboard-colours-design.md`

## Global Constraints

- A style is `{"preset": "<name>"}` or `{"accent": "#rrggbb", "palette": ["#rrggbb", ...]}` (1..8 palette entries); anything else = 400. Values lower-cased.
- Presets: `default`, `ocean`, `earth`, `high_contrast`. `default` = accent `#6366f1` and today's 15-colour pie list (from `renderChart`), so an untouched install looks exactly as now.
- Resolution: dashboard style, else organisation style, else Default.
- Contrast below 3:1 against `#ffffff` or against `#0f172a` = accepted, answered with `warnings` (one text per colour).
- Never CSS or HTML from a style value; colours go into chart options only. The browser checks `^#[0-9a-f]{6}$` again before use.
- Organisation style: admin only to change. Dashboard style: whoever has editor level (`dashboard_apps.require_level(..., "editor")`).
- No "Databricks" in anything shown.

## Review Focus

1. `#ABCDEF` → stored `#abcdef`; `#abc`, `red`, `#12345g`, `#ffffff; background:url(x)`, a number, 9 palette entries → 400.
2. A dashboard with its own style keeps it when the organisation style changes; one without follows the change.
3. An unknown preset name or an extra key (`{"preset": "ocean", "accent": "#000000"}`) → 400.
4. A dashboard without any style and no organisation style → exactly today's colours (accent `#6366f1`, the 15-colour list).
5. Changing only the organisation style republishes the portal's data (the publisher's change signature includes `brand_config.json`).

---

### Task 1: Styles: validation, resolution, routes, publication

**Files:**
- Create: `web/dashboard_style.py`, `scratch/test_dashboard_style.py`
- Modify: `web/dashboard_apps.py` (route), `web/app.py` (GET dashboard adds `colors`; org routes), `web/portal_publish.py` (`_apps` adds `style`; `_signature` adds `brand_config.json`), `ci/plan.json` (`{"name": "dashboard_style", "extras": ""}`), `web/governance/ALLOWLIST.md` only if the lint asks

**Interfaces:**
- Produces: `PRESETS: Dict[str, Dict[str, Any]]`, `DEFAULT = PRESETS["default"]`;
  `clean_style(value: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]` (None for `None`/`{}` = use the fallback; raises `ValueError` with a user-safe text);
  `org_style() -> Optional[Dict]`, `set_org_style(value) -> List[str]` (warnings);
  `resolve(dashboard: Dict) -> Dict[str, Any]` = `{"accent": "#rrggbb", "palette": [...], "source": "dashboard"|"organisation"|"default"}`.
- Produces routes: `GET /api/dashboard-style` (signed in: `{"style", "colors", "presets"}`), `PUT /api/dashboard-style` (admin, body `{"style": ...}`, answers `{"success", "warnings", "colors"}`),
  `PUT /api/dashboards/{id}/style` (editor, same body/answer; stored as `dashboard["style"]`, removed when None).
- Produces: `GET /api/dashboards/{id}` answer gains `colors` (= `resolve(dashboard)`); published app gains `style` = `{"accent", "palette"}`.

- [ ] **Step 1: Write the failing tests** in `scratch/test_dashboard_style.py` (throwaway warehouse, TestClient; users `admin`, `ed` (editor of dashboard D via `dashboard_apps` grant), `vi` (viewer)):
  - `valid`: `clean_style({"accent": "#ABCDEF", "palette": ["#112233"]})[0] == {"accent": "#abcdef", "palette": ["#112233"]}`; `clean_style({"preset": "ocean"})[0] == {"preset": "ocean"}`; `clean_style(None)[0] is None`.
  - `refused` (Review Focus 1, 3): each of `{"accent": "#abc", "palette": ["#112233"]}`, `{"accent": "red", ...}`, `{"accent": "#12345g", ...}`, `{"accent": "#ffffff; background:url(x)", ...}`, `{"accent": 5, ...}`, palette of 9, palette `[]`, `{"preset": "nope"}`, `{"preset": "ocean", "accent": "#000000"}`, `{"x": 1}`, `"ocean"` raises ValueError.
  - `warnings`: `clean_style({"accent": "#ffff00", "palette": ["#0f172a"]})[1]` has 2 entries (yellow on white, navy on dark).
  - `default` (Review Focus 4): `resolve({})` == `{"accent": "#6366f1", "palette": <the 15 colours of renderChart>, "source": "default"}`.
  - `precedence` (Review Focus 2): after `PUT /api/dashboard-style` (admin) `{"style": {"preset": "earth"}}`, D (no own style) resolves to earth with source `organisation`; after `PUT /api/dashboards/D/style` (ed) `{"style": {"preset": "ocean"}}` D resolves ocean / `dashboard`; changing the org style again leaves D ocean; `{"style": null}` returns D to the org style.
  - `rights`: `vi` PUT D's style → 403; `ed` PUT org style → 403; `vi` GET `/api/dashboards/D` has `colors`.
  - `published`: D released to a portal audience isn't needed: call `portal_publish._apps` on a dashboard dict monkeypatched in (or a released sample as `test_portal_publish.py` does) and check its `style` == `{"accent", "palette"}` of `resolve`; `portal_publish._signature()` changes after `set_org_style` (Review Focus 5).

- [ ] **Step 2: Run, expect FAIL**: `CI_MOUNT_SOURCES=1 DOCKER_NETWORK=datakilnworks_default ci/run_test.sh dashboard_style` → `No module named web.dashboard_style`.

- [ ] **Step 3: Implement** the module, the routes and the two publisher changes. Org style stored through `brand_customization.load_config` / `save_config` under `dashboard_style`. Preset values: pick accent + 6–8 palette colours each, every colour >= 3:1 against both backgrounds except where the preset says otherwise (`high_contrast` ≥ 4.5:1 against both).

- [ ] **Step 4: Run, expect PASS**; also `dashboard_apps`, `portal_publish`, `portal_viewer` tests and the governance lint.

- [ ] **Step 5: Commit** `feat(dashboards): organisation and per-dashboard colours`.

### Task 2: Colours in the three renderers, the two dialogs, docs

**Files:**
- Modify: `web/templates/index.html` (`renderChart`, a *Colours* toolbar button + dialog beside `edit-params`, a *Dashboard colours* card on the Branding tab), `web/templates/embed.html` (`renderChart`), `web/static/portal/portal.js`
- Create: `scratch/verify_dashboard_colours_ui.py` (throwaway studio `dcui` on 8153 via `_ui_studio.self_started`; `ci/plan.json` ui entry)
- Modify: `scratch/verify_portal_ui.py` (one check), `README.md`, `docs/index.html`, `CLAUDE.md`, `FEATURE_COMPARISON.md`, `proposals/feature-roadmap-2026-12.md` (item 7 done)

**Interfaces:**
- Consumes: Task 1's routes and `colors` / `style` fields.
- Produces testids: `dash-colours` (toolbar button), `dash-colours-dialog`, `colours-source` (select: `org` | preset names | `custom`), `colours-accent`, `colours-palette` (text: comma-separated hex), `colours-save`, `colours-warnings`; Branding card `org-colours` with the same inner testids prefixed `org-`.

- [ ] **Step 1: Write the failing browser test**: setup creates a dashboard with a bar widget and a pie widget over `range()` data. Checks:
  bar series colour (from `echarts.getInstanceByDom(...).getOption().series[0].itemStyle.color`) == `#6366f1` before anything is set; admin sets the organisation preset `earth` on the Branding tab → after reload the bar uses earth's accent and the pie's `color` option == earth's palette; the dashboard's dialog sets custom `#123456` / `#123456, #abcdef` → bar `#123456`; typing `red` shows the refusal and saves nothing; `#ffff00` saves and shows a warning in `colours-warnings`; the embedded view (`/embed/dashboard/<id>`) draws its bar in `#123456`; light and dark mode text of both dialogs ≥ 4.5 contrast; no page errors.
  In `verify_portal_ui.py`: the released app's bar dataset (`Chart.getChart(canvas).data.datasets[0].backgroundColor`) equals the published accent.

- [ ] **Step 2: Run, expect FAIL**: `timeout 900 env DOCKER_NETWORK=datakilnworks_default /usr/bin/python3 scratch/verify_dashboard_colours_ui.py`.

- [ ] **Step 3: Implement**: renderers take `colors.accent` / `colors.palette` (studio: `this.currentDashboard.colors`; embed: the `colors` of its dashboard GET; portal: the app's `style`) with the Default as fallback and a `^#[0-9a-f]{6}$` filter; area chart gradient from the accent; dialogs save through Task 1's routes and show `warnings`.

- [ ] **Step 4: Run, expect PASS**; also `verify_portal_ui.py`, `verify_dashboard_apps_ui.py`, `verify_csp_ui.py`.

- [ ] **Step 5: Docs and commit**: README (dashboards bullet), manual (dashboards section: Colours dialog, Branding card, where it applies), CLAUDE.md (a dashboard-colours paragraph: module, rules, routes, publication allow-list field, tests), FEATURE_COMPARISON.md (dashboard themes row), roadmap item 7 done. Commit `feat(ui): dashboard colours in the studio, embedded view and portal` and push.
