# App forms that write records — design

Date: 2026-12-28. Status: approved approach (user, 2026-12-28: "yes, run with it"). Earlier design: `proposals/app-write-back.md`
(this document narrows it to what is built now and settles its open questions).

## 1. Intent

Business users maintain small tables themselves: a data-entry form (a budget line, a manual adjustment), a review queue (mark a
row approved, add a comment), a reference list (mappings, targets). Today that needs a notebook. Every change must be checked
with the writer's own rights and be traceable.

User decision (2026-12-27): **dashboards stay read-only; records are written only from an app form.** In this product an app is
a dashboard with pages (`dashboard_apps._is_app`). The split is kept as a rule: the two new block types exist only on a
dashboard that has pages, and no other widget, route or export ever writes.

## 2. Goals, non-goals, anti-goals

Goals
- Two new block (widget) types for app pages: **Form** and **Editable table**.
- Form modes: **insert** (add a row), **update** (change one row by its key), **upsert** (update-or-insert by key), **delete**
  (one row by key; only when the author switches it on, with a confirm step).
- Every write runs as the VIEWER, with the SQL editor's table rights; the author's rights never reach a viewer.
- Server-filled columns (who, when, which app), audit without values, Delta commit metadata naming app / form / user / request.
- "Test as me": check a submission without writing.

Non-goals (v1)
- Free SQL actions, multi-row or multi-table transactions, spreadsheet-style editing, file uploads into a table, approvals,
  daily quotas, writing to a mount other than a writable S3 mount, non-Delta targets.
- Forms in the supplier portal, share links, the embedded view, e-mailed / scheduled exports: never.

Anti-goals (a failure even if it works)
- Any path where a string from the browser or the author becomes SQL that runs with write effect.
- A viewer writing a row they could not see (row filter) or a column that is masked for them.
- A double submit producing two rows; a stale edit silently overwriting someone else's change.
- A form on a plain dashboard (no pages), contrary to the user's decision.

## 3. Approaches considered

- **A. `form` / `editable_table` blocks on app pages only** (picked by the user): reuses the page renderer, the widget dialogs,
  permissions, versions and cloning; a save check refuses them on a dashboard without pages.
- B. A separate Form kind in the Apps catalogue, own list / permissions / page: cleanest split, much more to build, and a form
  cannot sit next to the app's own tables.
- (Rejected earlier) A global `actions` list per app referenced by components, as in the proposal: one more editor for authors;
  the action is kept inside the Form block instead (below).

## 4. The definition (stored on the widget)

A Form block carries its whole action; nothing is stored elsewhere:

```json
{"id": "w_ab12", "type": "form", "title": "Add a budget line", "page": "entry", "width": "col-span-2",
 "form": {
   "target": "warehouse.finance.budget_adjustments",
   "mode": "insert",                       // insert | update | upsert | delete
   "key": ["line_id"],                     // update / upsert / delete only; 1..4 columns
   "fields": [
     {"column": "cost_center", "label": "Cost center", "type": "select", "options": ["CC10", "CC20"], "required": true},
     {"column": "amount", "label": "Amount", "type": "number", "min": -1000000, "max": 1000000, "required": true},
     {"column": "reason", "label": "Reason", "type": "text", "max_length": 500}
   ],
   "fixed": {"submitted_by": "$user", "submitted_at": "$now", "source": "budget app"},
   "own_rows_column": null,                // optional: update / delete only rows where this column = the viewer's username
   "allow_delete": false,                  // mode delete needs true
   "allow_subject_writes": false,          // only an admin sets true (see 6)
   "submit_label": "Save"
 }}
```

An Editable table block = a read query (like a `table` widget, governed as the viewer) plus `"edit_form": "<id of a Form block
on the same app>"` (mode update or upsert) and optionally `"delete_form": "<id of a Form block>"` (mode delete). Each row gets
Edit (and Delete when a delete form is named) that opens / runs that form filled in from the row: the key columns and the
form's field columns must be in the query's result, otherwise the buttons are disabled with the reason. The browser never says
what to do: the form it submits to decides the mode.

**Where rows to change come from** (builder check, my call): `update` and `delete` forms are used ONLY from an Editable table
(they need the row, and `before`, to catch a change made meanwhile); on a page of their own they render as "Open this form
from its table". A standalone form is `insert` or `upsert`; a standalone upsert by a typed key sets the values without a stale
check (that is what update-or-insert means), while an upsert opened from an Editable table sends `before` and is checked like
an update. `allow_delete` only confirms that a `delete` form is intended.

Field types: `text` (max_length <= 10,000, default 500), `number` (min / max), `integer`, `date`, `datetime`, `boolean`,
`select` (fixed `options`, 1..200; an options QUERY is out of v1). Each type must fit the column's Delta type (text -> string;
number -> float/double/decimal/integer columns; integer -> integer columns; date -> date; datetime -> timestamp;
boolean -> boolean; select -> string or a number column whose options all parse). Fixed values: `$user`, `$now`, `$app`
(dashboard id), `$form` (widget id), or a literal (string / number / boolean, max 500 chars) fitting the column.

## 5. Save-time rules (`validate_spec` / `clean_widget`, every save, clone, sample clone and version restore)

- `form` and `editable_table` only on a dashboard with pages (else `SpecError`: "Forms belong in an app: add a page first").
- Target: a three-part name of an existing Delta table in a local catalog or a writable S3 mount (`autoloader.resolve_target`;
  read-only mounts, OneLake, Postgres mounts refused); never the `portal` catalog or a reserved schema.
- Columns: every field / key / fixed / own-rows column exists in the table's Delta schema (case-insensitive, stored as the
  table's spelling); no column twice across fields + fixed; key columns not in fields of an update form (keys are not edited);
  a NOT NULL column (Delta `nullable: false`) of an insert / upsert form must be a required field, a key or fixed.
- The SAVING user must have WRITE on the target (`table_access.can_access_table(user, c, s, t, "WRITE")`) for every form that is
  new or whose `form` part changed; unchanged forms keep working when someone else edits other blocks. This grants viewers
  nothing; it only stops pointing a form at a table its author could never write.
- Clone (app or sample): forms whose target the cloner cannot write are LEFT OUT of the copy (and an Editable table pointing at
  them loses its buttons); the answer lists them. Version restore compares each form with the CURRENT version: a form that
  differs from the current one is checked against the restorer's rights (refused = 400 naming it).
- `allow_subject_writes: true` only when the saver is an admin (a non-admin save keeps an existing true, never sets it).
- Mode `delete` needs `allow_delete: true`; at most 20 form blocks per app; 50 fields per form.
- Portal: `portal_apps.validate_portal_app` already refuses types outside kpi/table/bar/line/text, so an app with a form cannot
  be released to a supplier audience; an app already released refuses a form on save (`_portal_rule`). The studio preview of a
  released app (`portal_previews`) never renders forms.

## 6. The write (`web/app_forms.py`, `POST /api/dashboard-apps/{id}/forms/{widget_id}/submit[?dry_run=1]`)

Body: `{"values": {...}, "key": {...}, "before": {...}, "request_id": "<uuid4>"}` (JSON only, <= 256 KB). The client never
sends a table, column list, mode or SQL; everything comes from the SAVED definition of the widget.

Steps, in order (each refusal is audited `APP_WRITE_REFUSED` with the reason class, never values):

1. Signed-in session (`get_current_user`); role `external` never (the studio refuses it already); a kernel / sandbox / app data
   token never (the route is not under `/api/sandbox` or `/api/2.0/mlflow`; purpose tokens are refused by `session_user`).
2. The dashboard has pages, the widget is a form on it, the caller is at least viewer (`require_level`; 404 otherwise).
3. Rate limit: 30 submits per minute per (user, form) (in memory; 429).
4. Idempotency: `request_id` must be a UUID; `(dashboard, widget, user, request_id)` already recorded -> the stored answer is
   returned and nothing is written (`.metadata/app_forms.db`, table `form_requests`, kept 7 days, pruned by the cron loop).
5. Rights: viewer WRITE on the target (`can_access_table`), and READ.
6. Governance: masked columns of the viewer (`policies.masks_for_table`) — any field, key, own-rows column masked = refused
   ("a masked column cannot be written"); row filters (`row_filters.filters_for_table`) or masks applying to the viewer make the
   viewer a subject: refused unless the form has `allow_subject_writes`, and then
   - update / delete / upsert-of-existing: the row must be VISIBLE to the viewer: a governed count
     (`govern_sql` as the viewer, client `app_form`) of `SELECT count(*) FROM <target> WHERE <key = literal ...>` must equal the
     ungoverned count (1);
   - insert / upsert-as-insert: the new row must satisfy every filter predicate, checked on a private in-memory DuckDB over a
     one-row VALUES relation with the table's types;
   - update / upsert-of-existing: the CHANGED row (current row with the new values applied) must satisfy every filter predicate
     too, by the same check: a change that moves a row outside the viewer's slice is refused ("this change would move the row
     outside the rows you may see"). User decision 2026-12-28 (review queues therefore filter on owner / region, not status).
7. Values: unknown field names refused; each value parsed to the field type (no coercion beyond parsing: "12" for a number is
   fine, "12abc" is not; NaN / infinity refused; text stripped of NUL, length checked; select value must be one of the options);
   required fields present; fixed values computed by the server (a client value for a fixed column is refused).
8. Write with delta-rs on the table location (`resolve_target`, `storage_options` for S3) as ONE commit with
   `CommitProperties(custom_metadata={"dkw.app": id, "dkw.form": wid, "dkw.user": username, "dkw.request": request_id})`:
   - insert: `write_deltalake(mode="append")` of a one-row Arrow table in the table's schema (columns not given = null);
   - update: load `DeltaTable`, count rows matching the key on THAT snapshot (pyarrow dataset filter, typed); must be exactly 1
     (0 = "the row no longer exists", >1 = "the key matches several rows"); predicate = the key equalities AND, for every
     field column, `col IS NOT DISTINCT FROM <before value>` (the values the viewer's form was filled with) AND the own-rows
     condition; `dt.update(new_values=..., predicate=...)`; `num_updated_rows` 0 = "someone else changed this row, reload";
   - upsert: `dt.merge(source=<one row>, predicate="t.k = s.k ...")` `.when_matched_update(fields)`
     `.when_not_matched_insert_all()`; key matching > 1 row refused before;
   - delete: like update without new values, `dt.delete(predicate)`.
   Predicate literals are built by one function per Delta type (strings: single quotes doubled; numbers from the parsed Python
   value; dates / timestamps as `CAST('<iso>' AS DATE|TIMESTAMP)`; booleans true/false); identifiers double-quoted from the
   table's own column names. A delta-rs commit conflict = 409 "someone else changed the table, try again", never a blind retry.
9. Record `form_requests` (answer), audit `APP_WRITE` `{app, form, mode, table, rows, version, request_id}`, answer
   `{success, rows, version, message}`.

Dry run (`?dry_run=1`, "Test as me"): steps 1-7 and the row counts of step 8, nothing written, nothing recorded for
idempotency, audited as `APP_WRITE_DRY_RUN`.

`web/governance/ALLOWLIST.md` rows: the private DuckDB of step 6 (filter check of a constructed row) and the delta-rs writer
(statements built from a validated declaration; returns counts only). The governed count goes through the gateway.

`GET /api/dashboard-apps/{id}/forms/{widget_id}` (viewer): what the renderer needs — fields (label, type, required, limits,
options), mode, whether the viewer may submit and, if not, the reason (no WRITE, masked column, filtered without
`allow_subject_writes`); never the target's other columns or the fixed values' literals.

## 7. UI

- Widget dialogs (Add widget / Edit widget): types "Form" and "Editable table" offered only when the dashboard has pages.
  Form editor: target table (text, with a "Load columns" button that lists the table's columns and types via the existing table
  details route), mode, key columns, a field row per column (column, label, type, required, limits, options one per line),
  fixed columns (column + `$user` / `$now` / `$app` / `$form` / literal), own-rows column, allow delete; "Test as me" sends the
  form's current test values as a dry run. Editable table: its query (Monaco SQL box like other widgets) and the form it edits.
- Viewer: the Form renders typed inputs (text, number, date, datetime-local, checkbox, select), Submit (label from the
  definition), the server's messages inline; disabled with the reason when the viewer may not submit. Every label, option and
  message is set with `x-text` / values, never HTML. A request id is made when the form opens and renewed after a success, so a
  double click sends the same id. After a success: a toast with the new version and every block of the app whose query names
  the target table is reloaded (the existing per-widget refresh).
- Results cache: a successful write drops every cached widget result whose query names the target table
  (`dashboards.execute_widget_query`'s 5-minute cache is keyed by query, parameters and fingerprint, not table version), and an
  Editable table's own query is never cached (a stale row would make the next edit a false conflict).
- Editable table: the table widget plus a last column with Edit / Delete; Edit opens the form in a dialog pre-filled (key
  shown read-only), sending `before`; Delete asks first.
- Plain dashboards (no pages), the embedded view, share links and e-mailed / scheduled exports skip these blocks (embed shows
  "This form is only available in the studio"; exports leave them out).

## 8. Testing

`scratch/test_app_forms.py` (throwaway warehouse, TestClient, real Delta tables):
- Save rules: form on a dashboard without pages refused; unknown column; type mismatch; NOT NULL column left out; update form
  without key; delete without `allow_delete`; target in a read-only mount / `portal` / missing; author without WRITE refused;
  a non-admin cannot set `allow_subject_writes`; an unchanged form survives another user's save; clone and version restore
  re-checked.
- Hostile values: `'); DROP TABLE`, quotes, `$user` as a value, unicode, 10,001-char text, NaN / inf, wrong types, extra
  fields, a client value for a fixed column, select value outside the options: refused or stored exactly as typed.
- Rights: viewer without WRITE refused; table MODIFY grant, schema MODIFY grant, group grant allow; SELECT-only refused; an
  editor-level dashboard user with no table rights refused; the author's rights irrelevant; a purpose token refused.
- Governance: masked field / key column refused; row-filtered viewer refused by default; with `allow_subject_writes` can update
  only visible rows and insert only rows inside the filter; exempt viewer writes.
- Integrity: update of a missing row / a duplicated key refused with no commit; stale `before` = conflict, no change; same
  `request_id` twice = one commit, same answer; upsert inserts then updates; delete removes one row; commit metadata carries
  app, form, user, request; audit rows have no values; dry run writes nothing.
- Abuse: 31st submit in a minute = 429; 300 KB body refused; non-JSON refused; cross-site POST refused by the CSRF gate.

`scratch/verify_app_forms_ui.py` (Playwright, throwaway studio `afui`): author builds a Form and an Editable table in the widget
dialogs, Test as me, a viewer submits, the table block shows the new row, a double click makes one row, Edit changes the row,
a stale edit says reload, a viewer without WRITE sees the form disabled with the reason, an XSS string is stored and shown as
text, no page errors, both themes readable; the embedded view shows no form.

## 9. Left to the builder

Exact dialog layout and wording; the module split between `web/app_forms.py` and `web/dashboard_apps.py`; how the renderer finds
the blocks reading the target (a word match on the table name in each query is acceptable); the rate-limit structure.
