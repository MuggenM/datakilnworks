# The supplier portal reads only a published folder (design, 2026-12-14)

Follows `2026-12-07-portal-own-session-store-design.md` (own key and store). Status: approved 2026-12-14, built. Where building it led to a
different answer than first written, the text below says what was built.

## Why
The portal faces outside suppliers. It can no longer change the studio's data or sign a studio session, but its process still runs as root
and can read the whole warehouse, `.metadata` and the accounts database. It should be able to read only what suppliers may see plus what
it needs to check them, so that a fault in it exposes nothing else. This comes before the portal is opened to the internet.

## Goals
- The portal container has three data mounts: the published folder (read-only), the released copies (read-only), its own store (read-write).
- The published folder holds no table, history, studio account, password hash, source query or internal user name.
- The portal runs as its own user without root rights.
- What suppliers see and do stays the same.
- Out-of-date rules are never used for long: without a working studio the portal closes by itself.

## Non-goals
- Opening the portal to the internet (a separate decision, after a new security check).
- Changes to releases, approvals, builds or reports.
- The portal's network access (DuckDB still downloads its Delta extension).

## Approaches
1. **Published folder** (chosen by the user): the studio writes a reduced copy of what the portal needs.
2. Mount only the needed files: less work, but the accounts database with all password hashes and every dashboard query stay readable.
3. The portal asks the studio over an internal API: holds almost nothing, but opens a path from the portal to the studio and adds a
   dependency on it for every click.

## Design

### The folder
New volume `dkw-portal-data`. The studio and the init container write it, the portal mounts it read-only as its `WAREHOUSE_DIR`. It has
the layout the portal already reads, so the portal's code paths stay as they are. Everything is an allow-list: a new table or column is
not published until somebody adds it.

| File | Holds | Left out |
|---|---|---|
| `auth.db` | supplier accounts (no password hash, no second-factor secret), audiences and their members, grants on the `portal` catalog, suppliers' open enrolment links (hash), passkey policy, revoked passkey models, IP allowlist, network policies for suppliers | studio users, other groups and grants, sessions, SCIM, LDAP |
| `portal.db` | audiences; datasets that are published (name, columns, downloadable, state); for each the last good build and whether the copy may be served | source queries, drafts, profiles, audit, notification channel |
| `governance.db` | rules version; tags on `portal.*`; the policies on those tags; attributes of audiences and suppliers | all other tags, policies and attributes, the governance audit; exemptions of studio users and groups (leaving one out can only make a rule stricter) |
| `dashboards.json` | released apps, without owner and sharing | every other dashboard |
| `catalogs.json` | the `portal` catalog | every other catalog |
| `published.json` | time and number of this publication | |

The copies stay where they are (`$WAREHOUSE_DIR/.portal`) and are mounted read-only on their own.

### Publishing (`web/portal_publish.py`)
- `publish()` builds every file as a temporary file from a consistent read of the studio's databases, and renames them into place when all
  are ready. A failure changes nothing, not even the time.
- It runs in the init step and in a thread of the studio: every 5 seconds (it writes only what changed, and always the time), and within
  half a second of a change to one of the files it reads (accounts, rules, portal, dashboards). Watching the files replaced hooks at each
  place that changes one: no such place can be forgotten.
- Policies are published under their id instead of their name, exemptions of studio users and groups are left out, and the value of a
  column grant's tag (a source column's full name) as a digest.
- The studio decides whether a copy may be served (`copy_state`) and publishes the answer with the rules version it was decided for. The
  portal serves it only when that version equals the one in the published `governance.db`. While two files do not match for a moment, the
  answer is the existing "This data is being updated".

### Ending access
- Deactivating, expiring or removing a supplier ends their sessions in the portal's store directly, as today.
- A sign-in in the moment before the next publication gets a session that ends with that publication, because every request checks the
  account again.
- Withdrawing a dataset removes its copy directly, as today: its data is gone at once, its app from the list about a second later.

### Out-of-date data
When `published.json` is older than `PORTAL_DATA_MAX_AGE` (120 seconds), missing or unreadable, every `/portal/api/` call except sign-out
answers 503 "The portal is being updated. Try again in a few minutes." A studio restart during an update stays below that; a longer studio
outage closes the portal until the studio is back.

### Its own user
- User and group 29998, never given to a notebook kernel (those start at 20001; 29999 is dbt's).
- The published folder and `.portal` are readable by that group and closed to the others; kernels cannot read either, as today.
- The portal's store stays root's and is shared with that group (folder 3770, database 0660, key 0640); the init step changes an existing
  one. First planned as belonging to the portal's user: but the previous version's portal is root without the right to open other users'
  files, so going back would have failed. The sticky folder keeps the portal from replacing root's files with links the studio would follow.
- The existing lockdown stays (no capabilities, read-only root, no new privileges). The temporary folders belong to the new user.
- Helm: the same mounts, user and `runAsNonRoot`.

### Removed from the portal
The warehouse mount, the accounts mount (`DKW_ACCOUNTS_DIR`) and the read-only switch's use on the studio's own databases.

### Upgrade and way back
Suppliers keep their passkeys and sessions. Nothing in the studio's data changes, so going back is starting the previous version; its
portal runs as root and can still read its store.

## Found while building it
- A supplier under any masking or row filter policy saw no data: the check of the files behind a query writes a list below `.metadata`,
  which the portal only has read-only. The portal now checks a copy without writing (`scan_pins._released_copy`).
- A network policy for a supplier's account was never enforced on the portal: its gate looked the session up as the studio does.

## Tests
- New `scratch/test_portal_publish.py`: a studio full of marker values (users, hashes, source queries, history, other dashboards, tags,
  policies) publishes, and no marker is in any byte of the folder; changes arrive; failed publications keep the old files and the portal
  closes after the limit; version mismatch is 503; a deactivated supplier is out at once; masks and row filters give the same rows as before;
  every gate (allowlist, network policy, revoked model, expiry) refuses the same requests as before.
- `scratch/test_portal_compose.py` and `test_portal_helm.py`: exactly these mounts, not root.
- `scratch/verify_portal_ui.py`: the whole supplier flow with the portal running so, and a look from inside the container: no other
  table, no `.metadata`, no write outside its store.
- The existing portal, passkey and session tests stay green.

## Calls made here (say so if one is wrong)
- 5 seconds between publications, 120 seconds until the portal closes.
- A studio outage longer than that also closes the portal.
- Supplier names and audience names are in the folder: the portal shows them and needs them for its checks.
