# Automatic backups for a Compose deployment (design, 2026-12-14)

Status: approved 2026-12-14, built; not installed anywhere yet.

## Why
`PRODUCTION_DEPLOYMENT.md` says what to back up, but nothing does it: a backup exists only when somebody makes one by hand, with the
services stopped. A failed disk, a mistaken delete or a bad update on any other day loses everything since then.

## Goals
- A backup every night without anyone thinking of it; at most one day of work is lost.
- Everything in it comes from one moment, and it was checked before it counts as a backup.
- A copy is kept off the server. Whoever gets hold of that copy cannot read it.
- A backup that fails or does not run is noticed the same day.
- A restore that is written down and has been tried.

## Non-goals
- Going back to any minute (Delta time travel covers small mistakes in tables).
- A backup button in the studio: it would need rights over the server that the studio must not have.
- Kubernetes: volume snapshots are the platform's job there.
- Data in external storage (S3, Azure, OneLake mounts): only the mount settings are included.

## Approaches
How to get everything from one moment:

1. **Freeze briefly** (recommended): copy while running, `docker compose pause` the services that write, copy only what changed since,
   `unpause`. Expected to take a few seconds. Nothing restarts: sessions, notebook kernels and jobs go on where they were. The copy is what
   a power cut would leave; SQLite, DuckDB and Delta are made to recover from that, and the check below proves it for each backup.
2. Stop the services: the simplest and cleanest copy, but every night it ends running notebooks, jobs and streams and gives a minute or
   more of downtime.
3. Copy while running with each database's own backup function: no interruption, but tables, accounts and rules come from different
   moments, and every new kind of file needs its own rule. A forgotten one shows only at a restore.

How to send it off the server: the script only leaves a finished, encrypted file in a folder. An existing transfer (rsync, rclone, a
storage client) takes it from there. The script therefore needs no address or login of the other side.

## Design

### What is in it
| In | Left out (and why) |
|---|---|
| `warehouse` (tables, volumes, `.metadata`, `.portal`, MLflow files) | `.metadata/scan_pins` (temporary links, made again) |
| `notebooks`, `dbt_project` | dbt `target/` and `logs/` (made again) |
| volumes `dkw-secrets`, `dkw-compute-secrets`, `dkw-portal-state`, `sandbox-state` (files in sandbox homes) | `dkw-portal-data` (published again every few seconds); tokens between containers and sockets (made again) |
| `.env`, `docker-compose.override.yml` | the code and the image (git; the commit is in the manifest) |
| `manifest.json`: time, commit, number of tables, size and SHA-256 of each part | |

### The nightly run
`deploy/backup/backup.sh`, run as root by a systemd timer, with its settings in a root-only file outside the repository.

1. Take a lock (two runs never overlap). Stop early with an error when the disk has less room than three times the data.
2. Copy everything to a root-only staging folder while the services run.
3. Pause the services that write (studio, portal, sandbox, and compute nodes if they run), copy the differences, unpause. Databases are
   compared by content, not by time. **The unpause always happens**: on an error, on a signal, and through a separate systemd timer
   set before the pause that unpauses after 60 seconds even if the script was killed.
4. Check the staging copy in a container of the installed image without network: every SQLite database passes `integrity_check`, the
   DuckDB file opens, every Delta table's log is readable and names only files that are there, and the keys and `auth.db` are present. The
   number of tables goes into the report.
5. Pack and encrypt with `age` for a **public** key. The server never holds the private key, so it can make backups but not open them.
   The file gets its final name only when complete (`dkw-backup_<date>_<time>.tar.gz.age`).
6. Remove local backups older than `KEEP_DAYS` (14), but never the newest good one. Remove the staging folder.
7. Report success to a monitoring address; report a failure at once. No report by the expected time is also an alarm.

A failed check keeps the file only as `...-FAILED-CHECK` (one damaged table must not mean that there is no backup at all), reports a failure
and does not remove older backups.

### Before an update
The same script with `--label before-<commit>` replaces the hand-made backup before an update. An update keeps the services stopped anyway,
so this run skips the pause. Labelled backups are removed only by hand.

### Restoring
`deploy/backup/restore.sh <file> <private key file> <target folder>`:
- unpacks into a **new** folder and checks the SHA-256 values and the same points as step 4; it never writes over a running deployment;
- with `--try` starts the studio on that copy **without network** (no mail, stream or job can reach anything), checks `/readyz`, the number
  of accounts and tables, and removes it all again;
- putting it in place of the live data stays a written procedure with stopped services, in `PRODUCTION_DEPLOYMENT.md`.

A `--try` with a real backup is part of delivery, and after that every three months. It runs where the private key is, not on the server.

### The private key
Without it no backup can be opened. It belongs in two places off the server, one of them not depending on the server (paper or a USB stick).
A password manager hosted on the same server does not count as the only place.

## What stays possible
- Work since the last night is lost; run the script by hand before something risky.
- Whoever controls the server can make false backups and, if the transfer login may overwrite, damage the stored ones. The storage side must
  prevent that with its own snapshots or versions.
- Old encrypted copies stay readable for whoever has the private key, including data deleted in the studio since. The off-server side needs
  its own limit on age.

## Tests
- `scratch/test_backup_restore.py` (on the host, in CI, a throwaway Compose project): rows are written during the backup; the restored copy
  passes every check and matches one moment; killing the script during the pause leaves the services running; a damaged database or a missing
  data file gives an error and no final file; old files go and the newest stays; the server side cannot open its own backup.
- On the server: the length of the pause, the proxy still routing after it, and one real `--try` elsewhere.

## Delivery
1. Scripts, systemd units and tests; documentation.
2. Install on the server (separate approval), one run by hand, look at the pause.
3. `--try` of that backup off the server, then switch the timer on.
