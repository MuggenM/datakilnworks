# Automatic backups (Docker Compose)

`backup.sh` makes one encrypted file with everything a deployment needs to come back: the warehouse, notebooks, dbt project, accounts, keys,
the portal's store, files in sandbox homes, `.env` and `docker-compose.override.yml`. It copies while the services run, pauses them for the
last differences, checks the copy (databases, Delta tables, keys, accounts) and encrypts it for a public key. The server cannot open its own
backups. Design: `docs/superpowers/specs/2026-12-14-automatic-backups-design.md`.

Not included: data in external storage (S3, Azure, OneLake mounts), what the studio makes again by itself, the code (git) and the image.

## Set up
1. On **another** computer: `age-keygen -o dkw-backup-key.txt`. Keep this private key in two places, one of them not depending on the
   server (paper, a USB stick). **Without it no backup can be opened.**
2. On the server: install `age`, then
   ```bash
   install -m 600 deploy/backup/backup.conf.example /etc/dkw-backup.conf    # fill in RECIPIENT (the age1... line), BACKUP_DIR, PING_URL
   mkdir -p -m 700 /var/backups/datakilnworks
   deploy/backup/backup.sh                                                  # the first one by hand: look at "paused for"
   ```
3. Let something send `BACKUP_DIR` off the server, and limit on the other side how long files stay. Protect them there with snapshots or
   versions: whoever controls the server may be able to overwrite what it sent.
4. Try a restore (below). Only then:
   ```bash
   cp deploy/backup/dkw-backup.{service,timer} /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now dkw-backup.timer
   ```
   The service file expects the deployment in `/opt/datakilnworks`. Log: `journalctl -u dkw-backup`.

## Before an update
Stop the services, then `deploy/backup/backup.sh --label before-<commit>`. Labelled files are never removed automatically.

## When it fails
- Every failure is reported to `PING_URL`. The log names the cause.
- A file `...-FAILED-CHECK.tar.gz.age` is a copy in which the check found a problem. The log names the file or table. It may be damaged in the
  running deployment too, so look there first. Good older backups are not removed while this lasts.
- The services never stay paused: a separate timer resumes them after `PAUSE_LIMIT` seconds, also when the script was killed.

## Restore
On a computer with the private key, Docker and the studio image of the same version (the commit is in `manifest.json`):
```bash
deploy/backup/restore.sh dkw-backup_2026-12-14_024500.tar.gz.age dkw-backup-key.txt ./restored --try
```
It opens the backup in a new folder, compares every file with the list made at the time, and with `--try` starts a studio on a copy of it
without any network. Do this every three months. The folder then holds every key and account in plain form: remove it afterwards (as root).

Putting it in place of a lost deployment, as root on the server:
1. Clone the repository in the deployment's folder, check out the commit of `manifest.json` and put back the two files of `settings/`.
2. `docker compose build`, then `docker compose create` (makes the containers and volumes, starts nothing; add `--profile pg` when the gateway ran).
3. With the services stopped, copy `data/warehouse`, `data/notebooks` and `data/dbt_project` to their folders, and `data/secrets`,
   `data/compute-secrets`, `data/portal-state`, `data/sandbox-state` and `data/pg-gateway-tls` (only when the Postgres gateway ran) into the
   volumes `dkw-secrets`, `dkw-compute-secrets`, `dkw-portal-state`, `sandbox-state` and `pg-gateway-tls`, with owners and rights:
   `rsync -aH --numeric-ids --delete`. Without `pg-gateway-tls` the gateway makes a new certificate that every client must trust again.
   A container named in `EXTRA_CONTAINERS` (an S3 server, say) is in `data/extra/<container>/<folder>`: create it again, stopped, and copy
   each folder into the volume or folder it mounts there (`/data` = `data`, `/var/lib/x` = `var_lib_x`) the same way.
4. **Schedules, streams and notifications start again with the studio.** If the old server still runs, stop it first.
5. Start the services, check `/readyz`, sign in, run a query.
