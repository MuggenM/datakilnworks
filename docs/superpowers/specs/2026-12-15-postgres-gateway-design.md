# Postgres gateway: read-only SQL for psql, Python scripts and DBeaver

Status: design, waiting for approval (2026-12-15). Earlier work: `proposals/postgres-wire-gateway.md` (proposal and the trial of two
protocol libraries on 2026-12-14).

## Why

Users want to read lakehouse data from the tools they already have: `psql`, Python scripts (psycopg, pandas) and DBeaver. These speak the
PostgreSQL wire protocol. Today the only way to reach the data from outside the studio is the HTTP API. A direct DuckDB connection would
bypass every rule (catalog rights, masks, row filters, file checks).

## Goals

- `psql`, psycopg 3 and DBeaver (Postgres JDBC driver) connect, sign in as a real DKW user and run read queries.
- Every query goes through the same checks as the SQL editor: catalog and table rights, masks, row filters, file and Delta log checks, the
  query history.
- A user sees in table listings (`\dt`, DBeaver's navigator) only the catalogs, tables and columns they may read.
- Reuse what exists: account checks, IP allowlist and network policies, sign-in throttling, the governance gateway, the audit log.
- The most secure form we can build: refuse rather than guess, and keep the code that reads untrusted bytes away from keys and data.

## Non-goals (v1)

- Writes of any kind: no INSERT, UPDATE, DELETE, MERGE, CREATE, DROP, COPY, ATTACH, nothing that changes a table, a file or a setting.
- Metabase and Superset (their catalogue queries are a separate step, decided after this one).
- Passwords over this port, SCRAM, client certificates, Kerberos.
- COPY protocol, LISTEN/NOTIFY, replication, server-side cursors that outlive a transaction.
- Helm / Kubernetes: Compose only in v1.
- Running on a compute node or a Ray pool: queries run in the studio, on a connection of their own.

## Anti-goals (a failure even if it works)

- Any way to change lakehouse data through this port.
- A table, column or catalog name the user may not read showing up anywhere (listing, error text, column list).
- Code that reads bytes from the internet running in a process that holds keys, accounts or the warehouse.
- A password or token in a log, the query history or an error message.
- A client that refuses encryption getting as far as sending a credential.

## Approaches considered

1. **A listener inside the studio process.** It was the first plan. It is simple, but the code that parses bytes from strangers would
   run as root in the process that holds every key and the warehouse. A bug before sign-in would be a bug in the studio.
2. **A separate gateway container that holds nothing, in front of a studio route (chosen).** A small Python service `pg-gateway` speaks
   the protocol. It runs as its own unprivileged user, without data, keys or accounts. It forwards each step to the studio over an
   internal network, as the notebook sandbox does with `/api/sandbox/sql`. All decisions (token, account, address, rights, governance)
   are made in the studio by the code that already makes them. A bug in the protocol code then reaches only an empty container that can
   talk to one studio route with a token.
3. **riffq (Rust core) as the protocol layer.** Rejected by the trial: it lets a client in with its password while it refuses
   encryption, a cancel never reaches our code, it adds a 286 MB Rust build, and its catalogue cannot be limited per user.

**Python, not Rust** (user's question, 2026-12-15): the security decisions are Python code that exists, Python already rules out memory
errors, DuckDB does the heavy work, and a second language and toolchain add more to review and keep updated than they save.

## The parts

### 1. Personal access tokens (`web/access_tokens.py`, table `access_tokens` in auth.db)

The only credential this port accepts. A token proves the person signed in to the studio, with their second factor, when making it.

- Format `dkw_pat_` + `secrets.token_urlsafe(32)`. Stored: SHA-256 only, plus the first 4 characters after the prefix to tell tokens
  apart. Shown once.
- Columns: id, user_id, name, token_hash, hint, scope (`sql_read`, the only one in v1), created_at, expires_at (required), last_used_at,
  last_used_address (masked to /24 or /48), revoked_at, revoked_reason.
- Making one: `POST /api/auth/tokens` from a signed-in studio session, **after re-authentication** (the existing `_verify_reauth`:
  password or a fresh passkey assertion), with a name and an expiry of 1 to 365 days (default 90). At most 10 live tokens per user.
  An OIDC or SAML account has no DKW password: without a passkey it re-authenticates by a session that signed in through its provider
  less than 10 minutes ago (the provider did the second factor) (builder's call, see the end).
- Own list and revoke: `GET /api/auth/tokens`, `DELETE /api/auth/tokens/{id}`. Admin: `GET /api/users/{id}/tokens`,
  `POST /api/users/{id}/tokens/revoke`.
- **A token is usable only while all of this holds, checked at sign-in AND at every query**: not revoked or expired; the account active,
  not deleted, not expired (`account_expired`); role admin, power_user or user (never external or release_approver); no
  `must_change_password`; MFA policy state not `overdue` (`mfa_policy.user_status`); the gateway enabled.
- Revoked automatically (reason recorded): password reset by an admin, MFA reset by an admin, deactivation, deletion, role change to a
  role that may not have tokens. A user's own password change does not revoke them (they are a separate credential), but the token
  list says when each was made.
- Audit (`governance_audit`): `TOKEN_CREATE`, `TOKEN_REVOKE` (who, which token id, never the token). `last_used_at` is written at most
  once a minute.
- UI: user menu > *Access tokens* (make, list, revoke, the connection line for psql shown with the token once); IAM > a user's tokens
  (list, revoke all).

### 2. The gateway container (`pg_gateway/`, Compose service `pg-gateway`, profile `pg`, off by default)

- Python 3.11 asyncio, standard library `ssl`; the image is the studio's (code COPYed like `sandbox/`, `model_runner/`), started with
  `python -I`.
- Runs as uid 29996 (reserved like the portal's and dbt's: `kernel_isolation.uid_for` never hands it out), `cap_drop: ALL`,
  `no-new-privileges`, read-only root, tmpfs `/tmp`, pids and memory limits, rotated json-file logs.
- Mounts only: its TLS folder (volume `pg-gateway-tls`) and the gateway token (volume `pg-gateway-token`, read-only, written by the
  studio, 0640 group 29996). No warehouse, notebooks, keys, accounts or Docker socket.
- Networks: `pg-net` (internal: the studio and the gateway only) for its calls to the studio, plus the published port. Port
  `PG_WIRE_PORT` (5433) published on `PG_WIRE_BIND` (default `127.0.0.1`). Exposing it further is the operator's decision (on the VPS:
  the user's, through NetBird; never a Docker-published port to the internet there).
- It keeps no state but open connections. Everything it knows about a session is the studio's session id and the cancel key.

**What it does, in order, for every connection**
1. Counts: at most `PG_WIRE_MAX_CONNECTIONS` (50) in total and 10 per address, else the connection is closed at once.
2. Asks the studio whether the address may connect at all (`POST /api/pgwire/admit` with the raw peer address): the IP allowlist,
   global rules. Refused = closed before anything is read.
3. Reads the first message within 10 s, at most 10 KB. Accepted: `SSLRequest` (answer `S`, then TLS), a direct TLS hello with ALPN
   `postgresql` (newer clients), or `CancelRequest`. `GSSENCRequest` gets `N`. **Anything else, including a plain `StartupMessage`, gets
   an error "this server requires encryption (sslmode=require)" and is closed. No credential is ever read without TLS.**
4. TLS 1.2 or newer (1.3 preferred), certificate from `PG_WIRE_TLS_CERT` / `PG_WIRE_TLS_KEY`, or a self-signed one made on first start
   (its SHA-256 fingerprint is shown in the studio's settings so a client can pin it with `sslmode=verify-ca`).
5. `StartupMessage` protocol 3.0 within 10 s: `user`, `database` (= the DKW catalog), `application_name` kept; other parameters ignored.
6. Asks for a password (`AuthenticationCleartextPassword`, inside TLS), reads it within 30 s, at most 1 KB, and sends user, token,
   catalog, application name and the raw peer address to `POST /api/pgwire/login`. The studio answers with a session id or a refusal.
   A refusal is always the same text ("password authentication failed for user ...") whatever the cause; the cause goes to the audit.
7. Serves the session (next part) until the client ends it, the studio ends it, or it is idle for `PG_WIRE_IDLE_MINUTES` (30).

**Limits on every message after sign-in**: at most 1 MB per message, a query text at most 256 KB, at most 100 prepared statements and
100 portals per session, a client that sends nothing for the idle time or reads results too slowly (send buffer full for 60 s) is
disconnected. Every refusal closes the connection with an `ErrorResponse`; nothing is echoed back from the client's bytes except the
user name in the sign-in error, as Postgres does.

**Protocol subset** (enough for psql 13-17, psycopg 3 and pgjdbc 42.x):
- Simple query (`Query`): one statement per message; several statements in one message are refused (psql sends one at a time).
- Extended query: `Parse`, `Bind`, `Describe` (statement and portal), `Execute` with a row limit (`PortalSuspended`, which DBeaver's fetch
  size uses), `Sync`, `Close`, `Flush`.
- Parameters: text and binary formats for bool, int2/4/8, float4/8, numeric, text/varchar, date, timestamp(tz), uuid, bytea; anything
  else is refused with the type's name.
- Results: text format, and binary format for the same types when the client asks for it (pgjdbc does for some types).
- `CancelRequest` with the session's cancel key: forwarded to `POST /api/pgwire/cancel`.
- `Terminate`.
- `ParameterStatus` at start: `server_version` (a fixed `16.0 (Data Kiln Works)`), `server_encoding` and `client_encoding` UTF8,
  `DateStyle` ISO, `TimeZone` UTC, `integer_datetimes` on, `standard_conforming_strings` on, `application_name`.

### 3. The studio side (`web/pg_wire.py`, routes `/api/pgwire/*`)

**Who may call these routes.** Only the gateway: every request carries the gateway token (file in `pg-gateway-token`, made by the studio
at start, 0640, compared in constant time). The routes are on `_PUBLIC_API` (they carry their own token, like `/api/sandbox/sql`), and
nothing else accepts that token. A personal access token is accepted ONLY by `/api/pgwire/login`, never as a bearer token on any other
route: a stolen token does not open the HTTP API.

**Addresses.** `ip_allowlist.check_request` gets a third kind of caller next to the browser and the sandbox: for `/api/pgwire/*` with a
valid gateway token it judges the client address the gateway reports, not the gateway's own address, with the same `decide`, the same
`record` and the same monitor/enforce modes. After sign-in `check_user_network` (per-user and per-role network policies) runs on that
address at login and at every query.

**Sign-in** (`/api/pgwire/login`): `login_throttle.retry_after` / `record_failure` / `record_success` per (user, address) and per address
(the same counters as the web sign-in, so guessing through either port counts against both); token lookup by hash; the token checks of
part 1; the token's user must equal the startup `user` (case-insensitive); the catalog must exist and be readable
(`permissions.can_user_access_catalog`), the default catalog `warehouse` when none is named. A refusal takes the same time whatever the
cause (a dummy hash comparison, as the password sign-in does). Audited `PG_LOGIN` / `PG_LOGIN_REFUSED` (reason class, address, token id,
never the token).

**A session** (in memory in the studio, `PG_WIRE_SESSIONS_PER_USER` 5): its own DuckDB connection, opened `read_only=True` by duckrun,
with only the catalogs the user may read attached read-only (`sync_catalogs_with_duckrun` filtered by `can_user_access_catalog`), masks
installed (`gateway.ensure_masks`), `USE <catalog>.dbo`, `SET threads` / `SET memory_limit` from `PG_WIRE_QUERY_THREADS` (4) and
`PG_WIRE_QUERY_MEMORY` (1GB). Every call runs in a worker thread, never on the event loop and never on the shared connection. A
session ends on `Terminate`, idle time, token revocation (noticed at the next query; `revoke` also ends open sessions at once), or an
admin ending it.

**A query** (`/api/pgwire/query`), in this order, each step reused:
1. The token and account checks of part 1 and the network policy, again.
2. Parameters bound as typed SQL literals into the text (sqlglot replaces each `$n` placeholder; nothing is pasted as text), so every
   later step sees the final statement.
3. Session statements answered without running anything: `BEGIN`, `START TRANSACTION`, `COMMIT`, `END`, `ROLLBACK` (accepted: every
   statement reads one snapshot of its own, documented), `SET` of a short list of client parameters (`extra_float_digits`,
   `application_name`, `client_encoding` UTF8 only, `DateStyle` ISO only, `TimeZone`, `search_path`, `statement_timeout`,
   `SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`), `SHOW` of the reported parameters, `DISCARD ALL`, `DEALLOCATE`. Any other SET is
   refused.
4. **Read-only rule** (`web/pg_readonly.py`, sqlglot, fail closed): exactly one statement, of kind SELECT / WITH ... SELECT / VALUES /
   TABLE / SHOW / DESCRIBE / EXPLAIN (not EXPLAIN ANALYZE); not parsable = refused. No table function outside the governance gateway's
   own allow-list, no `SELECT ... INTO`, no DuckDB `CALL`, `PRAGMA`, `ATTACH`, `INSTALL`, `LOAD`, `EXPORT`, `COPY`, secrets.
5. Catalogue queries go to the catalogue (part 4); everything else continues here.
6. `permissions.enforce_sql_permissions(sql, user, action="READ", default_catalog=<session catalog>)`.
7. `gateway.govern_sql(sql, user, client="POSTGRES_WIRE", con=<session cursor>)` without `copy_to` (so `COPY ... TO` is refused there
   too); blocked = refused; run `result.sql`, never the user's text; engine errors through `scan_pins.public_text`.
8. Run with a timer that interrupts after `PG_WIRE_QUERY_TIMEOUT` (300 s; `statement_timeout` from the client may only lower it); a
   cancel interrupts too.
9. Results stream back to the gateway as Arrow IPC batches (column names and types first), at most `PG_WIRE_MAX_ROWS` (1,000,000) and
   `PG_WIRE_MAX_RESULT_MB` (1024); above that the query fails with a clear message, not a silently cut result.
10. `audit.log_query(text=<user's text>, client="POSTGRES_WIRE", user=..., executed_by="pg-gateway", masked_columns=...)`.

The database itself is the last line: even if a rule above missed something, the connection and every attached catalog are read-only, so
DuckDB refuses a write.

### 4. The per-user catalogue (`web/pg_catalog.py`)

Listings must show only what the user may read, and DuckDB's own `pg_catalog` does not support what psql and DBeaver ask. So a listing is
answered from a **catalogue connection of the session**: an in-memory DuckDB holding empty tables with the exact columns and types of
every table the user may read (`permissions.table_reader(user)`: catalog grants and table / schema grants), and nothing else. A name the
user may not read cannot be listed because it is not there.

- A query is a catalogue query when it names only `pg_catalog.*`, `information_schema.*` or the functions below, and no lakehouse table.
  Mixed queries are refused.
- Compatibility for the queries the three clients send, as DuckDB macros and views on the catalogue connection: `pg_get_userbyid`,
  `pg_table_is_visible`, `format_type`, `obj_description`, `col_description`, `pg_get_expr`, `current_schemas`, `version()`,
  `pg_database` (= the readable catalogs), `pg_roles` (only the session's own user), `pg_settings` (the reported parameters), plus
  sqlglot rewrites for Postgres syntax DuckDB does not parse (`OPERATOR(pg_catalog.~)`, `COLLATE pg_catalog.default`, `::regclass`
  casts of names).
- The set is fixed by recording the real queries of psql 13 to 17 (`\l`, `\dn`, `\dt`, `\dv`, `\d <table>`, `\df` empty), psycopg 3, and
  pgjdbc 42.7 `DatabaseMetaData` (getCatalogs, getSchemas, getTables, getColumns, getPrimaryKeys empty, getTypeInfo) and DBeaver's
  navigator, kept as fixtures in the tests. A catalogue query outside what is supported fails with a clear message; it never falls
  through to the real catalogs.
- Built at sign-in and again when the governance version or the user's grants change (checked at each catalogue query).
- Column names are shown as the user sees them; a masked column is listed (its name is not secret to someone who may read the table) with
  the type the masked result has.

## Settings (all optional)

`PG_WIRE` (off), `PG_WIRE_PORT` (5433), `PG_WIRE_BIND` (127.0.0.1), `PG_WIRE_TLS_CERT` / `PG_WIRE_TLS_KEY`, `PG_WIRE_MAX_CONNECTIONS`
(50), `PG_WIRE_SESSIONS_PER_USER` (5), `PG_WIRE_IDLE_MINUTES` (30), `PG_WIRE_QUERY_TIMEOUT` (300), `PG_WIRE_MAX_ROWS` (1,000,000),
`PG_WIRE_MAX_RESULT_MB` (1024), `PG_WIRE_QUERY_THREADS` (4), `PG_WIRE_QUERY_MEMORY` (1GB), `PG_WIRE_TOKEN_MAX_DAYS` (365). With `PG_WIRE`
off the studio routes answer 404, tokens can still be made and revoked but not used, and the gateway refuses every connection.

Admin screen (Settings > *Postgres access*): on/off state, port, certificate fingerprint, open sessions (user, address masked, client,
since, last query time) with *End session*.

## Reused, not rebuilt

| Need | Existing code |
| --- | --- |
| Address rules | `ip_allowlist.check_request` / `decide` / `record`, `check_user_network` |
| Guessing limits | `login_throttle` |
| Account state | the checks of `auth.session_user` (active, deleted, expired, role), `mfa_policy.user_status` |
| Re-authentication to make a token | `_verify_reauth` (password or passkey) |
| Catalog and table rights | `permissions.can_user_access_catalog`, `enforce_sql_permissions`, `table_reader`, `table_access` |
| Masks, row filters, file and log checks | `gateway.govern_sql`, `ensure_masks`, `scan_pins` |
| Catalogs on a connection of its own | `sync_catalogs_with_duckrun`, the portal's per-query connection pattern |
| Query history and audit | `audit.log_query`, `governance_audit` |
| A service that holds nothing and calls one studio route with a token | the notebook sandbox (`sandbox_gateway`) and the model runner |
| Compose lockdown | the portal's and model runner's service settings and their compose tests |

## Tests (each failing first on the code before it)

- `scratch/test_access_tokens.py` (TestClient): making needs re-authentication; shown once, only the hash stored; expiry required and
  capped; every refusal case of part 1 at sign-in and at a later query (revoked, expired, deactivated, deleted, role change, admin
  password reset, MFA overdue, must_change_password); a token is refused as a bearer token on every other `/api` route (walks the
  OpenAPI schema like `test_api_auth_gate.py`); audit rows without the token.
- `scratch/test_pg_wire.py` (in the image: a studio in-process + the gateway as a subprocess, real clients psql, psycopg 3, pg8000):
  - sign-in: a good token; wrong token, other user's token, password, no TLS (`sslmode=disable` refused before the password message is
    read, checked on the bytes), throttling after failures, IP allowlist enforce, a network policy;
  - read-only: a list of about 40 statements that write or reach outside (INSERT, UPDATE, DELETE, MERGE, CREATE TABLE AS, DROP, ALTER,
    COPY TO/FROM, ATTACH, INSTALL, LOAD, EXPORT, PRAGMA, CALL, SET of a DuckDB setting, CREATE SECRET, two statements in one message,
    a write hidden in a CTE, `SELECT ... INTO`, a bind parameter carrying `'); DROP ...`): every one refused and every table unchanged;
  - governance parity: a masked column, a row filter, a catalog without a grant, a table-level grant: the same rows and values as the SQL
    editor for the same user;
  - listings: `\dt`, `\d`, `\l` and the pgjdbc metadata queries show exactly the readable tables and columns; a name the user may not read
    appears nowhere in any answer or error;
  - limits: oversized message, too many connections, slow client, query timeout, a working cancel, row and size caps, idle end;
  - history: every user query in history as `POSTGRES_WIRE`, the token nowhere in history, logs or errors.
- `scratch/test_pg_jdbc.py` (host): pgjdbc 42.7 (pinned by SHA-256, run in a Temurin container): connect with SSL, DatabaseMetaData
  calls, a query with fetch size 50 (portal suspension), binary parameters.
- `scratch/test_pg_gateway_compose.py` (host): the service's lockdown in `docker compose config` (user, capabilities, read-only root,
  mounts, networks, the port bound to 127.0.0.1 by default), like `test_portal_compose.py`.
- `scratch/verify_access_tokens_ui.py`: making, copying once, revoking, an admin revoking a user's tokens; zero CSP violations.
- Hand test after deploy: DBeaver connects to the VPS through NetBird with a token, browses the navigator, runs a query on a masked table.

## Calls made while writing this (check them)

- A separate gateway container (approach 2) instead of a listener inside the studio (approach 1, which the user first agreed to).
- Tokens only for admin, power_user and user; never for suppliers or release approvers.
- OIDC / SAML accounts re-authenticate for a token by a provider sign-in of less than 10 minutes ago.
- `BEGIN` / `COMMIT` / `ROLLBACK` accepted without a real transaction (each statement reads its own snapshot): DBeaver and pgjdbc send them.
- Catalogue queries are not written to the query history (only listings, they would fill it); user queries all are.
- The port listens on 127.0.0.1 by default; wider exposure is the operator's decision.

## Left to the builder

The exact layout of the gateway's protocol module, how Arrow batches are framed between studio and gateway, the exact list of
catalogue compatibility functions (driven by the recorded client queries), the UI wording.

## Open after v1

Metabase / Superset catalogue support; Helm; running queries on a warehouse's compute node; Delta Sharing-style per-token IP rules.
