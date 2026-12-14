# Production Deployment Guide

How to run Data Kiln Works for a team. The Helm chart is described in [`deploy/helm/README.md`](deploy/helm/README.md), the optional
Traefik proxy in [`deploy/traefik/README.md`](deploy/traefik/README.md), and every setting in the manual (`/docs/`, *Security Settings*).

## Know the limits first

- **The studio runs as exactly one process, in one container or pod.** Its metadata is in SQLite files on the shared volume, and the
  scheduler and background loops run inside it. Several replicas, a rolling update or an autoscaler on it can damage data and run jobs
  twice. Give it more memory and CPU instead, and add compute nodes for queries. It is therefore not highly available: an update or a
  crash means a short interruption.
- **Put the metadata on a disk with reliable file locking.** SQLite does not work safely on most network file systems (NFS, SMB) or on an
  object store mounted as a folder. Tables themselves can also be in S3-compatible storage, through a mount.
- **Administrators and power users are trusted with the data platform.** dbt runs as the system, so whoever may change dbt models can read
  every table dbt can. Only admins' notebook kernels run in the studio container (as their own Linux user, without access to keys or settings);
  they can read and change the table files of every catalog. Everyone else's notebooks, scheduled notebook jobs included, run in the
  notebook sandbox and reach tables, MLflow and `/Volumes` files only through the studio with their own rights
  (`GOVERNANCE_NOTEBOOK_EXECUTION=admin_local`, the default). When the `notebook-sandbox` service is not running, non-admins cannot run
  notebook code at all; the Helm chart has no sandbox, so there only admins run notebooks unless you set the variable to `exempt`
  (which gives every user without a masking policy a kernel that can read every catalog's files).
- What CI tests: the image, the Compose services' tests and the Helm chart on a single-node kind cluster (install, sign-in, a query, a pod
  restart, an upgrade, an uninstall). Larger clusters, other storage classes and Let's Encrypt are not tested. Measure with your own data
  before you choose sizes.

## Choose how to run it

| | Docker Compose | Kubernetes (Helm) |
| --- | --- | --- |
| Good for | one server | an existing cluster |
| Studio, compute nodes, initialisation | yes | yes |
| Supplier portal | yes (`datakilnworks-portal`) | optional (`portal.enabled`) |
| Notebook sandbox | yes | not included: users under a policy cannot run notebooks |
| Stopping idle compute containers | yes, through `container-controller`, the only service with the Docker socket | not included |

### Docker Compose

1. Copy `.env.example` to `.env` (mode 600). Set `INIT_ADMIN_USERNAME` and `INIT_ADMIN_PASSWORD_HASH`; create the hash with
   `python -m web.auth hash-password` in the image and keep it in single quotes, because Compose changes values with a `$`.
2. Keep the dbt project in its own repository and point `DBT_PROJECT_HOST_DIR` to its checkout.
3. Start it with `docker compose up -d` and read `docker compose logs datakilnworks-init` if the studio does not start.
4. Put an HTTPS reverse proxy in front, for example with `docker compose --profile proxy up -d`.

By default Compose publishes the studio and portal ports on every address of the server, **and Docker-published ports bypass firewalls
such as ufw**. Behind a proxy, remove the published ports in `docker-compose.override.yml` (`ports: !reset []`). The Compose file also
mounts `./web` and starts the studio with `--reload`, which suits development: in production override the command without `--reload`,
and update as described below. To leave services out, name the ones you want:
`docker compose up -d datakilnworks-studio datakilnworks-portal notebook-sandbox`.

### Kubernetes

Build the image, push it to your registry and install the chart as described in [`deploy/helm/README.md`](deploy/helm/README.md). Render
it with `helm template` and review it for your cluster first. A `ReadWriteOnce` warehouse volume keeps the compute nodes and the portal on
the studio's node. Spreading them needs `ReadWriteMany` storage; check its file locking (see the limits above).

## Security checklist

- [ ] **HTTPS only.** `COOKIE_SECURE=true`, or `auto` with the proxy in `TRUSTED_PROXIES`. List only your proxy there: its
      `X-Forwarded-For` decides which address the IP rules and the sign-in throttle see.
- [ ] **Not on the internet unless it has to be.** Use a VPN or the IP allowlist (*Users & IAM > Network access*).
- [ ] `GOVERNANCE_REQUIRE_AUTH` is `true` (the default). `false` is single-user mode: everyone who reaches the studio is an administrator.
- [ ] Change the bootstrap password, then remove the hash from the environment. Use MFA or passkeys, and require MFA for local and LDAP
      accounts with the two-factor policy. Single sign-on accounts use their provider's.
- [ ] Keys are apart from the data (`DKW_SECRETS_DIR` and `DKW_COMPUTE_SECRETS_DIR` in Compose, the `keys` volume in Helm).
- [ ] The supplier portal sees only what the studio publishes for it: in Compose it mounts `dkw-portal-data` and `warehouse/.portal` (both read-only) and its own `dkw-portal-state`, and runs as user 29998; keep it that way in an override (no `warehouse`, `dkw-secrets` or `dkw-compute-secrets` mount and no other user on the portal). `dkw-portal-data` needs no backup.
- [ ] Compute nodes have no published ports. Only administrators can set the address of a SQL warehouse's compute node.
- [ ] Restricted data is in its own catalog, and masks and row filters are tested with *Preview as user*. Every user and power user can read and
      change the default `warehouse` catalog.
- [ ] `NOTEBOOK_KERNEL_ISOLATION` is `on` (the default). Keep the `model-runner` service as Compose defines it (no network, no
      volumes but its socket and token): loading a model file runs the code inside it, and notebook users can write those files.
- [ ] Nothing but `container-controller` has the Docker socket. Leave that service out if you do not need it.
- [ ] Supplier portal: its own host name, `PORTAL_PUBLIC_URL` and `PORTAL_RP_ID` set before the first invitation (passkeys belong to that
      host name). Set `PORTAL=off` when you do not use it.
- [ ] Supplier portal on the internet: keep the Compose lockdown of `datakilnworks-portal` (no capabilities, its own user, read-only root and code,
      only the published folder and the released copies, rotated logs; `scratch/test_portal_compose.py` checks it) and add a rate limit at your
      proxy too (the portal limits sign-in steps per address itself, `PORTAL_SIGNIN_PER_MINUTE`). Keep the studio's own host on an
      internal network: the global IP allowlist applies to both, so lock the studio down at the proxy, not with that list.
- [ ] On Kubernetes, `networkPolicy.enabled` with a network plugin that enforces it.

## Backups

For Compose, `deploy/backup/` makes a checked, encrypted backup every night and restores it: see `deploy/backup/README.md`. By hand or on
Kubernetes, back up **all** of these, from the same moment:

| What | Compose | Helm |
| --- | --- | --- |
| Tables, volumes and metadata, including `.metadata` and `.portal` | `./warehouse` | `warehouse` volume |
| Keys and accounts | volumes `dkw-secrets`, `dkw-compute-secrets` and `dkw-portal-state` (the supplier portal's key, sessions and passkeys) | `keys` volume and the Secret |
| Notebooks | `./notebooks` | `notebooks` volume |
| dbt project | its own repository | its own repository |
| Settings | `.env` and `docker-compose.override.yml` | your values file |

- **Stop the studio, portal and compute nodes first, or use a storage snapshot that covers the volumes at one moment.** A plain copy of a SQLite
  database in use can be damaged.
- Keep the key backup apart from the data backup and protect it: together they open everything. **Without the keys, stored
  credentials, authenticator apps and all sessions are lost**, and without `auth.db` so are the accounts.
- Delta time travel is not a backup: `VACUUM` removes old versions.
- **Test a restore** in a separate place, without the production network: restored jobs, streams and notifications start again.

## Updates

1. Read the changes and make a backup.
2. Compose: `git pull --ff-only`, `docker compose build`, then `docker compose up -d`. Helm: push a new image tag and run `helm upgrade`.
3. The init step upgrades the databases before the studio starts. There is no downgrade: to go back, restore the backup with
   the old version.
4. Check `/readyz`, sign in, run a query and look at the jobs.

## Monitoring

- `/healthz` shows that the process is running and `/readyz` that it is ready. Neither needs a sign-in or returns data.
- The studio logs to standard output. There is no Prometheus endpoint. Watch the container's memory, restarts and free disk space with your
  own tools. The portal logs warnings and errors, including the reason a passkey was refused.
- Set notifications on important jobs and alerts. They come from the studio, so **also watch `/readyz` from outside**.

## Sizing

Start small and measure. Each SQL warehouse has its own threads and memory limit; a compute container's memory limit must be above it.
`computeNodes` in the chart's values has working examples. Large scans need memory on the compute node, while the studio also
runs notebooks, jobs and queries when no compute node answers. Compact tables with many small files with an *Optimize* job task.

## Problems

| Problem | What to check |
| --- | --- |
| The studio does not start | `docker compose logs datakilnworks-init`, or `kubectl logs <pod> -c init` |
| `SecretMovedError` | The keys volume or `DKW_SECRETS_DIR` is missing. Mount it again; do **not** create new keys. |
| Everyone seems to have the same address | Put the proxy in `TRUSTED_PROXIES`. |
| Sign-in does not stay active | HTTPS and `COOKIE_SECURE` do not match. |
| Queries run in the studio | The warehouse's compute node does not answer, or its token differs. |
| You are locked out by a policy | `MFA_POLICY_OVERRIDE=off` or `IP_ALLOWLIST_OVERRIDE=off`, restart, correct the policy, and remove the variable again. |
