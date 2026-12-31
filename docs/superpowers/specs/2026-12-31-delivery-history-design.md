# One delivery history for all channels

Roadmap item 3.8 (`proposals/feature-roadmap-2027-01.md`). Approved by the owner on 2026-12-31 ("yes, run with it").

## Why

An owner cannot tell whether the messages of their alert, quality check, job or export arrived: alerts and quality checks only log a
warning, Slack keeps nothing, and the two histories that exist (e-mail, webhooks) show every user's targets, subjects and the receiving
server's whole answer to any power user.

## Goals

- One log of every send attempt on every channel (e-mail, Slack, Teams, generic webhook), from every source: alert, quality check, job,
  scheduled export, dashboard e-mail, supplier portal, a send by hand.
- Each person sees only the entries of what they own; admins see all.
- Nothing that could carry data: no message text, no subject, no answer of the other server.

## Non-goals

- Retrying failed deliveries (webhooks keep their own retries).
- Changing what or when a feature sends.

## Rules

- **Where it is recorded:** inside the three send functions (`email_reports.send_email` (and through it `send_dashboard_report`),
  `slack_integration.send_notification`, `webhook_alerts.send_webhook`), so a new caller is covered. Each takes a keyword
  `delivery=` = `{source, source_id, owner}`; a call without it is recorded as source `unknown`, and a test scans `web/*.py` and fails
  on a call of these functions that passes none. Recording never changes the send's result; a failure to record is logged.
- **An entry:** id, time (UTC), channel (`email` | `slack` | `teams` | `webhook`; Teams and generic come from the webhook's type),
  target (the e-mail addresses, or the webhook's NAME, never its URL), source, source id (alert id, `<catalog>.<schema>.<table>`, job id,
  export id, dashboard id, release id), owner (account name; none for the portal), outcome (`sent` | `failed`), reason.
- **Reason** (failures only), from a fixed list: `not configured`, `refused by policy`, `timed out`, `connection failed`,
  `sign-in refused`, `HTTP <status>`, `failed (<exception class>)`. Never an exception's text or a response body.
- **Owner per source:** alert = its owner; quality check = the check owner; job = the job's owner; export = its creator;
  dashboard e-mail and a hand send = the sender; portal = none (admins only).
- **Seeing:** `GET /api/deliveries?channel=&source=&source_id=&outcome=&limit=` = admins every entry, everyone else only entries whose
  owner is them. 30 days kept (`DELIVERY_HISTORY_DAYS`), pruned by the cron loop; at most 500 per answer.
- **The old histories:** `GET /api/email/history` and `GET /api/webhooks/history` answer from the new log under the same rule (a power
  user no longer sees others' mails); `email_history.json` and the webhook history file are no longer written. Job runs keep their own
  `notifications` list as today.
- **Store:** `.metadata/deliveries.db` (table `deliveries`, index on time and owner), init step in `web/init.py`.

## Page

- **Message deliveries** in the user menu (built there, not in Settings: Settings is admin-only, and everyone must reach their own):
  a table (time, channel, target, source, outcome, reason; the owner for admins), filters for channel and source, a *failed only*
  switch.
- A **Deliveries** link on an alert, a job and a scheduled export opens the same list filtered to that item.

## Approaches considered

1. Record in the three send functions (chosen): one place per channel, every present and future caller covered; callers only say what
   the message is for.
2. Record in each of the six callers: more places, a new caller is easily missed.
3. A wrapper module that every caller must use instead of the send functions: same coverage as 1, but every call site changes and the
   hand-send routes too.

## Left to the builder

The exact mapping of exceptions to reasons, column widths, and which existing test files are extended.
