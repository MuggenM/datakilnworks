# Your own dashboard colours (design, 2026-12-26)

Roadmap item 7 (`proposals/feature-roadmap-2026-12.md`). Approved by the user ("yes, run with it").

## Why

A dashboard released to a supplier or embedded elsewhere should look like the organisation's, not like the tool's. Today the colours
are fixed and differ per place: studio bar/line charts are one indigo (`renderChart` in `index.html`), pies a fixed 15-colour list, the
embedded view (`templates/embed.html`) uses ECharts' defaults, the supplier portal (`static/portal/portal.js`) sets no colours (Chart.js
defaults). A company colour setting existed and was removed because nothing read it.

## What the user gets

- **Organisation default**: Platform Settings > Branding gets a *Dashboard colours* card: an accent colour and a chart palette, chosen
  from presets (Default, Ocean, Earth, High contrast) or typed as up to 8 colours of their own. Admin only.
- **Per dashboard**: the dashboard's settings get *Colours*: "Use the organisation's colours" (default) or its own preset or colours.
  Whoever may edit the dashboard sets it.
- **Applied**: bar, line and area charts with one series use the accent colour; pies, donuts and charts with several series use the
  palette in order. The same in the studio, the embedded view and the supplier portal. Light and dark mode keep their own text, grid and
  tooltip colours.
- **Readability**: a colour with contrast below 3:1 against the light (#ffffff) or the dark (#0f172a) background is accepted with a
  warning shown on save (the answer carries `warnings`).

## Rules

- A style is data: `{"preset": "<name>"}` or `{"accent": "#rrggbb", "palette": ["#rrggbb", ...]}` (1..8 palette entries), validated on
  save; anything else (other keys, other formats, CSS text, names like `red`) is refused with 400. Values are lower-cased.
- Resolution: dashboard style, else organisation style, else the built-in Default (today's colours: accent `#6366f1` and the current
  pie list), so an untouched install looks exactly as now.
- The portal only reads the published folder: the resolved colours go into each published app as `style` (`{accent, palette}`, an
  allow-listed field in `portal_publish._apps`), so the portal needs no organisation setting of its own. A change of either setting is
  published like any other change.
- The page never builds CSS or HTML from a style value: colours go into chart options only (and the accent into `style.setProperty`
  of a CSS variable at most, after the same `#rrggbb` check in the browser).
- A dashboard's own style is kept on version restore like the rest of the dashboard; cloning copies it.

## Approaches

1. **Per dashboard + organisation default** (chosen): one setting covers most needs, an app for one supplier can still differ.
2. Per dashboard only: every dashboard set by hand; no house style.
3. Organisation only: one setting, but every app looks the same.

## Non-goals

Page backgrounds, fonts, per-widget colours, the studio's own UI colours, colours of Ask Data / MLflow charts.

## Left to the builder

Preset colour values (readable in both modes), where the per-dashboard choice sits in the existing dashboard settings dialog, the store
of the organisation setting (`brand_customization`'s config is fine).
