# Scheduled reports with real chart images

Roadmap item 3.7 (`proposals/feature-roadmap-2027-01.md`). Owner decision 2027-01-01: as proposed below, **e-mail only for now**
(Slack / Teams later; their webhooks only show an image from a public address, and the studio is internal).

## Why

People who never open the studio should see the dashboard's charts in their mail on a schedule. Today a scheduled export with format
"PNG" silently sends a CSV (`scheduled_exports.execute_scheduled_export`: "for now, export as CSV instead"), and a widget whose query
fails is skipped without a word while the run reports success.

## What changes

- **Format "Charts in the mail"** (stored value stays `png`, so existing schedules keep working; the dialog's option is renamed and
  offered again): each widget is run as the export's creator, exactly as today (`execute_widget_query(..., principal=owner)`, governed),
  and drawn on the server as a PNG.
- **Renderer** `web/report_charts.py`: matplotlib with the non-interactive `Agg` backend (new dependency: `matplotlib`, which brings
  Pillow; image rebuild), from the widget's type, `x_col` / `y_col` (the same defaults as the browser: first and second column), its rows
  and the dashboard's resolved colours (`dashboard_style.resolve`, accent + palette). Drawn: bar, line, area, pie (donut too), scatter,
  kpi (the first value, large) and table (first 20 rows x 8 columns, cut values marked). Every other type is NOT drawn: the mail lists it
  as "not shown in e-mail: open the dashboard". Values that are not numbers count as missing, never as 0 (the browser's `|| 0` is not
  copied: a picture that shows 0 for a text is wrong). At most 50 categories / 2,000 points per chart (the rest left out and said so in the
  caption); fixed size 1000x500 px at 100 dpi; text from users (titles, labels) is drawn as plain text (matplotlib's math text off).
  Rendering runs in the scheduler's worker, never on the event loop; one widget's failure never stops the others.
- **The mail** (`email_reports.send_dashboard_report`): for this format the charts are INLINE (`multipart/related`, `cid:` images, one
  `<img>` per chart under its escaped title, in the dashboard's widget order) and also attached as PNG files; an "Open the dashboard" link
  at the top (`STUDIO_PUBLIC_URL`, else nothing); below the charts the widgets that are not shown and the ones that failed, by title. The
  old orange "Databricks"-style header colour goes (the accent colour instead). `send_email` gets an optional `inline_images`
  (`[(cid, path)]`), recorded in the delivery history like any mail.
- **Failures are told**: `last_run_status` = `success` | `partial` (some widgets failed) | `failed` (none ran); `last_run_errors` = the
  failed widgets' titles with the error CLASS only (an engine text can quote values); the schedules list shows "2 of 5 widgets could not
  run". CSV / Parquet runs get the same failure accounting.
- **Docs**: manual, README, FEATURE_COMPARISON rows "Reports by email on a schedule" (no more "PNG sends a CSV"), CLAUDE.md, roadmap 3.7.

## Not in scope

Slack / Teams (owner: later), the dashboard's own *Email* dialog (it attaches CSV / Parquet; it could use the same renderer later), PDF,
the other 17 widget types as pictures.

## Approaches considered

1. matplotlib from the widget's rows (chosen): one well-known dependency, no browser, the creator's governed rows as today.
2. Headless Chromium drawing the real ECharts page: identical pictures, but hundreds of MB in the studio image and a browser running as
   the studio with the creator's session.
3. Vega-Lite through `vl-convert`: one Rust wheel, but a second chart grammar to map every widget type onto, and less familiar.

## Left to the builder

Fonts (matplotlib's bundled DejaVu Sans), exact layout and colours of axes and grid, the caption texts.

## Tests

`scratch/test_report_charts.py` (each drawn type gives a valid PNG of the fixed size, other types and empty results are not drawn, text
values are not drawn as 0, the caps, a hostile title stays text, the dashboard's colours are used); the export run end to end with a
local SMTP receiver: inline `cid` images + attachments, escaped titles, the not-shown / failed lists, `partial` status; a browser check of
the dialog option and the schedules list's failure line.
