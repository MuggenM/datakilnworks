# Temporary download links for volume files

Roadmap item 4 (`proposals/feature-roadmap-2027-01.md`, 3.4). Owner decision 2026-12-31: the link works for **anyone who has it**
(no sign-in), with the rules below.

## Intent

Hand one volume file to someone quickly (a supplier, a colleague without a DKW account, a script) without giving them the catalog or
the file browser. Today a download needs a signed-in session that may read the catalog.

## Goals

- *Copy link* next to *Download* in the Volumes Explorer: a link that downloads that one file until it expires or is revoked.
- Every use re-checks what the creator's own download would check, plus that the file is still the one the link was made for.
- Every creation and every use is audited; a user sees and revokes their links, an admin sees and revokes everyone's.

## Non-goals

- Links to folders, several files, or anything but a volume file (tables, query results, notebooks).
- Upload links.
- Links that stay valid after the file changes (a new version needs a new link).
- Passwords or e-mail delivery on a link (the creator hands the link over themselves).

## Anti-goals

- A link that reveals a path, a catalog layout or anything but the file's own name.
- A link that keeps working for a creator who lost access, was deactivated or deleted.
- Data leaving past masking or row filters: a person under such a policy cannot make links.

## Rules

- **Who may create:** a signed-in user who may read the volume (`_volume_for(..., "READ")`), whose role is in `VOLUME_LINK_ROLES`
  (default `admin,power_user`; `user` can be added), and who is not a governance subject (`gateway.is_subject`: a masking policy or row
  filter applies to them). `external` and `release_approver` never.
- **Lifetime:** chosen at creation, 1 hour to `VOLUME_LINK_MAX_HOURS` (default 24, cap 168). Uses: at most `VOLUME_LINK_MAX_USES`
  (default 100) per link. Live links per user: at most 20 (`VOLUME_LINK_MAX_PER_USER`). `VOLUME_LINKS=off` turns the feature off
  (creation refused, every link answers "does not work").
- **The link:** `<STUDIO_PUBLIC_URL or the request's origin>/files/<token>`, token = `secrets.token_urlsafe(32)`. Only its SHA-256 is
  stored; the link is shown once (copy it then). The path is outside `/api/`, so the API's default deny does not apply; it is a GET
  that answers only the file (`application/octet-stream`, `Content-Disposition: attachment` with the file's own name, `nosniff`,
  `no-store`, `Referrer-Policy: no-referrer`), never a page.
- **Every use checks:** the token exists, is not revoked or expired and has uses left; the feature is on; the creator's account is
  active and not deleted, its role still in `VOLUME_LINK_ROLES`, it is still not a governance subject and may still read the volume
  (the volume still exists); the file opens through the same O_NOFOLLOW chain as the download (`open_volume_file`) and has the same
  inode, size and modification time as at creation (a replaced or changed file is not served). Any failure answers the same 404 "This
  link does not work: it expired, was revoked, or the file changed." (no reason that tells an outsider anything). The use count is
  raised in the same SQLite transaction that checks it (no race past the limit).
- **Abuse:** wrong tokens are counted per client address (`ip_allowlist.resolve_client`); 30 misses in 10 minutes = 429 for that
  address. The IP allowlist applies as to every route.
- **Audit:** `VOLUME_LINK_CREATE` (creator, volume, path, expiry), `VOLUME_LINK_USE` (link id, client address, bytes) BEFORE the first
  byte (no audit row = 500, nothing sent, like the download), `VOLUME_LINK_REVOKE` (who, link id). Never the token.
- **Management:** `GET /api/volume-links` (own; an admin may pass `all=1`), `POST /api/volume-links/{id}/revoke` (creator or admin).
  Deleting a volume or file does not need to touch links: the next use fails the file check.

## Approaches

1. **Random token in a store (chosen).** Revoking, use counts, per-user lists and audit by link id all need a record anyway; the
   token is only a lookup key, and only its hash is kept.
2. **HMAC-signed link with no store** (like Delta Sharing's file links). Nothing to store, but no use limit, no list, and revoking
   needs a store after all.
3. **Short-lived presigned URL to the file on disk.** Not possible: files are served by the studio only (the warehouse is never
   exposed), and it would skip the creator re-check.

## Calls I made (the builder may revise)

- File identity = inode + size + mtime_ns (ctime also moves on a permission change, which does not change the bytes).
- The store is `.metadata/volume_links.db` (own init step).
- The UI: *Copy link* on each file row (only where allowed), a dialog with the lifetime and the link in a copyable code block shown
  once, and a *Links* button in the Volumes view listing the user's links (an admin can switch to everyone's) with uses, expiry and
  *Revoke*.
