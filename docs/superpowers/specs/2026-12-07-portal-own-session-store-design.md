# The supplier portal gets its own session key and store (design, 2026-12-07)

Follows the portal security check (finding P2, remaining part). Approach chosen by the user: option 2 of three
(1 = own key only, 2 = own key + own store + studio data read-only, 3 = thin portal behind an internal studio API).

## Why
A code-execution bug in the portal process must not become the studio's. After the compose lockdown (967cd60) the portal still
held the studio's secrets volume read-write: `jwt_secret` (sign any studio session) and `auth.db` (give `admin` a passkey or a
password), plus `.metadata` read-write (jobs, dashboards, masks, warehouse addresses). Any of these is a way into the studio.

## Goals
- The portal signs and checks its sessions with its OWN key; it never reads the studio's `jwt_secret` (or any other studio key).
- Everything the portal writes lives in its own store: sessions, sign-in challenges, the suppliers' passkeys, claimed enrolment
  links, and an outbox for its audit events and sign-in times.
- The portal reads the studio's accounts (`auth.db`) and `.metadata` READ-ONLY (mount and SQLite `mode=ro`).
- The studio keeps full control: it reads and writes the portal store (ends supplier sessions on deactivation, expiry, audience
  deletion, password/passkey resets), and moves the outbox into `portal_audit` / `governance_audit` / `users.last_login_at`.

## Non-goals
- No change for studio users (their sessions, passkeys and challenges stay in `auth.db`).
- The portal still runs as root (no capabilities); a non-root uid is a later small step.
- No change to what suppliers see or do.

## Design
- **Layout.** `DKW_ACCOUNTS_DIR` (new) holds `auth.db`; compose puts it in the subfolder `accounts` of the `dkw-secrets` volume.
  `secret_path("auth.db")` moves an existing `auth.db` from `DKW_SECRETS_DIR` (or `.metadata`) there once, with the same
  copy-check-marker rules as the earlier secrets move. `DKW_PORTAL_STATE_DIR` (new, volume `dkw-portal-state`) holds
  `portal_jwt_secret` and `portal_auth.db`. Unset, both fall back to the old places (tests, plain runs).
- **Mounts (compose).** Portal: the `accounts` subpath of `dkw-secrets` read-only, `dkw-portal-state` read-write, the whole
  warehouse read-only (`.metadata` too), compute keys read-only; no `dkw-secrets` otherwise. Studio and init: both volumes
  read-write. Helm: the same through subPaths of the `keys` PVC.
- **Routing by data, not by process** (so tests can run both apps in one process): sessions and credentials of `external`
  accounts and challenges of surface `portal` go to the portal store; everything else to `auth.db`. Tokens of `external`
  accounts are signed with the portal key; `session_user(surface=...)` checks with that surface's key only.
  `revoke_all` ends a user's sessions in both stores.
- **Enrolment links** stay issued by the studio in `auth.db`; for a supplier the portal records the claim in its own table
  (`enrollment_claims`), and a link counts as used when either place says so.
- **Read-only switch.** `DKW_STUDIO_DATA_READONLY=true` (set on the portal service) opens `auth.db`, `portal.db` and
  `governance.db` with `mode=ro` and skips their schema set-up: a missed write fails loudly instead of silently working.
- **Outbox.** `portal_store.audit` with an `external` actor, the portal's `PASSKEY_ENROLL_USED` and the supplier's sign-in
  time are written to `portal_auth.db.outbox`; the studio's `portal_watch_tick` (every 15 s) and the reports move them in one
  transaction (portal.db with the portal store attached), keeping the original time. Reports can lag up to 15 s.
- **Upgrade.** The init step (and studio start) moves existing supplier passkeys from `auth.db` into the portal store and drops
  supplier session rows from `auth.db` (their tokens are signed with the old key anyway): suppliers sign in again once, with
  the passkey they have.

## Tests
- `scratch/test_portal_state.py` (new): auth.db move, keys apart (a token signed with the studio key is refused by the portal),
  rows in the right store, studio revocation ends portal sessions, outbox ingest (once, original time), the upgrade of an old
  supplier passkey, a portal flow under `DKW_STUDIO_DATA_READONLY` that changes no studio file, a portal process that never
  creates or reads a studio key.
- `scratch/test_portal_compose.py`: the new mounts; `scratch/verify_portal_ui.py`: the portal runs with them (read-only
  `.metadata` and accounts, no studio secrets) through the whole supplier flow.
- Existing: `test_portal_surface`, `test_portal_viewer`, `test_webauthn`, `test_secrets_volume`, `test_portal_*`.
