# Continuous integration

`.github/workflows/ci.yml` runs only when asked (Actions > CI > Run workflow): the check before main is the local gate, `ci/run_local.py --gate` (below). Everything it does can be reproduced locally.

| Job | What it checks | Locally |
| --- | --- | --- |
| **Static checks** | Python compiles; every place that runs SQL is governed (`scratch/test_governance_coverage.py`); `shellcheck` on `ci/*.sh` and `ci/services/` scripts; both Compose files are valid (default and `proxy` profile); `helm lint` and `helm template` (default values, the smoke-test values, ingress + network policy); the rendered manifests validate against Kubernetes 1.30 schemas (kubeconform) | `python scratch/test_governance_coverage.py`, `docker compose config -q`, `helm lint deploy/helm/datakilnworks --set-string secrets.initAdminPasswordHash=x` |
| **test_\*** (one job each) | A test script in the **freshly built image** (`scratch/test_<name>.py`), in a throwaway container with a throwaway warehouse; an entry with `"services"` runs on the services stack below (`CI_SERVICES`) | `docker build -t localspark-lakehouse-notebook . && ci/run_test.sh <name>` (add `CI_MOUNT_SOURCES=1` to use your working tree instead of the image's copy) |
| **browser \<name\>** | A Playwright script that starts its own throwaway studio (and MinIO / Traefik where needed) and drives the UI with Chromium | `pip install playwright && playwright install chromium && python scratch/verify_<name>.py` |
| **host test_\<name\>** | A test entry with `"host": true` (`test_ldap_tls`): runs on the runner with `/usr/bin/python3`, starts and removes its own containers | `/usr/bin/python3 scratch/test_<name>.py` |
| **kind** | The Helm chart on a real Kubernetes cluster, see below | `ci/kind-smoke.sh` |
| **Supply chain** (own workflow, `supply-chain.yml`: weekly with a cache-less rebuild, and on request) | Known vulnerabilities in the built image: Python packages with pip-audit, OS and other packages with Trivy (HIGH/CRITICAL that have a fix). Fails on anything not listed, with a reason, in `ci/pip-audit-ignore.txt` / `ci/trivyignore`. Dependabot (`.github/dependabot.yml`) proposes the updates weekly | `ci/pip_audit.sh`, `ci/trivy_scan.sh` (env `IMAGE`, `DOCKER_NETWORK`, `DOCKER_SOCKET_PATH` for rootless Docker) |

## Running the jobs on this machine (`ci/run_local.py`)

`ci/run_local.py` runs the static checks, the tests in the image, the host tests and the browser tests of `ci/plan.json` here instead
of on GitHub, a few at a time.

**The local gate is the check before main.** GitHub's CI no longer runs on a push or a pull request, only when asked (Actions > CI >
Run workflow, or `gh workflow run ci.yml --ref <branch>`); the supply-chain workflow still runs weekly.

```bash
ci/run_local.py --gate             # the committed tree of HEAD: clean checkout, image built from it, every job incl. supply chain
ci/run_local.py --gate origin/dependabot/pip/...   # the same for another branch (a Dependabot pull request)
ci/run_local.py --gate --list      # the jobs that still have to pass for that tree
ci/run_local.py --check HEAD       # exit 0 when that tree has passed
```

- It tests the **commit**, never uncommitted changes: a clean checkout (`git worktree`, `ci/.local/gate-src`, removed afterwards)
  builds `localspark-lakehouse-notebook` and runs all 157 jobs from it.
- Results are kept per **git tree** in `ci/.local/gate/<tree>.json`: running `--gate` again for the same tree runs only the jobs that
  have not passed (a flaky one, or after Ctrl+C), and `<tree>.passed` is written once every job has passed. A merge of development
  into main with nothing else has the same tree, so it counts as tested. A new commit is a new tree: everything runs again.
- A merge to main (or a pull request to it) is safe when `ci/run_local.py --check <branch>` says it passed.
- **On another machine** (more cores: ~20 minutes for all 157 jobs): `ci/gate_remote.py [branch]` gates what ORIGIN has (push
  first; it refuses when your branch differs), on the SSH host in `--host`, `DKW_GATE_HOST` or `ci/.local/gate-host`. It clones the
  repository there on the first run (`--dir`, default `~/datakilnworks-ci`), starts the gate detached and prints its output until
  it ends (exit 0 = passed; Ctrl+C leaves it running). Also `--detach`, `--follow`, `--status`, `--check`. The records stay on
  that machine. Default `-j 10` (at most 3 browser tests among them).
- The kind cluster test (`ci/kind-smoke.sh`) is part of the gate where it can run: `kind`, `kubectl` and `helm` found (PATH or `~/.local/bin`)
  and Docker that is not rootless (the second machine has them). Elsewhere a change to `deploy/helm/` or `ci/kind-*` gets a note: gate it with
  `ci/gate_remote.py`, or run GitHub's CI.

```bash
ci/run_local.py                    # everything: static, tests, host, ui (hours, not GitHub's ~40 minutes)
ci/run_local.py -k notebook -k csp # only the jobs whose name matches (regular expressions)
ci/run_local.py --only ui -j 4     # one kind, four at a time
ci/run_local.py --failed           # again what failed in the last run
ci/run_local.py --build            # build the image first (after a Dockerfile / requirements / shim change)
ci/run_local.py --list             # what would run and what each job holds
ci/run_local.py -j 10 --ui-jobs 3  # a bigger machine: 10 at once, at most 3 browser tests among them (the default)
```

- It tests the **working tree**: image tests mount `web/`, `docs/`, `model_runner/` and `pg_gateway/` (`CI_MOUNT_SOURCES=1`), the
  browser tests mount `web/` themselves. The image is `localspark-lakehouse-notebook` (the dev stack's tag); it warns when that image
  is older than the Dockerfile, the requirements or the shim.
- Two jobs that publish the same host port (six browser tests use 8117) or both use the services stack never run together; the
  others run side by side (`-j`, default 3), a new one only while `--min-free-gb` (4) of memory is free or nothing else runs.
- Time limits as on GitHub. A job past its limit, or every job on Ctrl+C, is stopped with its processes, its containers and
  networks (the names its script spells out, new since the run began) and the services stack it held.
- Logs: `ci/.local/<time>/` (git-ignored; `ci/.local/last`): one file per job, `results.json`, `summary.txt`, `versions.txt`.
- Not run unless asked: the kind job (`--only kind`, or `--gate`; only where kind can run: not on rootless Docker), the supply-chain scans
  (`--only supply` or `--gate`).
- `DOCKER_NETWORK` defaults to `datakilnworks_default` when it exists (a plain `docker run` here has no internet); `UI_SLOW` as in CI.
- Browser tests use CI's pinned Playwright (`ci/requirements-ui.txt`), set up once in `ci/.local/ui-python` (a venv, or a
  `--target` folder where Python has no venv module): this machine's own Playwright 1.60 made `notebook_editor_ui` fail about every
  other run. On a fresh Ubuntu machine Chromium also needs its system libraries once:
  `sudo ci/.local/ui-python/venv/bin/python -m playwright install-deps chromium`.
  Without them it has few fonts, the page lays out differently and `dashboard_apps_ui`'s chart click misses.
- A failed browser test runs once more (`--ui-retries`, default 1); one that passes then counts as passed but is listed under
  "passed on the second try" with the failed try's log (`<name>.try1.log`). On a busy machine a few failed now and then with
  `Failed to fetch` or an empty page, which a second run never showed; cause not found yet.
- At most `--ui-jobs` (3) browser tests run at once: their fixed waits time out on a busy machine (6 of 31 failed at `-j 10`).
- With rootful Docker the test containers leave root-owned files in the gate's checkout; the runner removes it through a container.
- Its own test: `python3 ci/test_run_local.py` (static job).

The lists live in `ci/plan.json` (`tests` with optional extra pip packages, `ui`). Add a test there and it runs in its own job. A test script must exit
non-zero on failure and must not need anything outside the container, except services of the stack below (named in the entry's
`"services"`). Tests that need the Docker socket stay out of CI for now; each says how to run it in its docstring.

## Backend services for tests (`ci/services/`)

Tests that need a real outside service get it from one compose stack, `ci/services/docker-compose.yml` (design:
`proposals/ci-services.md`), with one profile per service. Only test data lives there: every login is a dummy value;
generated values (tokens, keys) go to the gitignored `ci/services/out/<profile>.env`.

```bash
ci/services/up.sh ldap            # start profiles from empty volumes, wait for health + seeds; refuses while already up
CI_SERVICES=ldap ci/run_test.sh ldap_auth   # starts them, runs the test on network dkwci_default with their env files, stops them
ci/services/down.sh               # remove everything of project dkwci (idempotent)
bash ci/services/test_services_harness.sh   # tests the stack itself
```

- Project `dkwci`, no published ports: it never touches other containers, networks or ports on the machine.
- `CI_SERVICES` sets `REQUIRE_SERVICES=1` in the test: a service the test cannot reach is a failure, not a skip. Tests
  check reachability with `scratch/_services.require_or_skip` and have no default host for a service they modify.
- A `ci/plan.json` entry names its profiles in `"services"`; CI starts them, and `test_ci_services_wiring` checks the wiring.
- Every service and every test container on the stack runs with **no DNS search domain** (`dns_search: .`,
  `--dns-search .`): Docker copies the host's, and where that domain resolves unknown names (this dev machine's does, to
  an outside host), curl tried `lldap.<domain>` first and connected there instead of to the stack's lldap.
- **Browser scripts on the stack** (`ui` entries with `"services"`): the job starts the profiles (with `"publish"` if
  given), loads their env files and sets `REQUIRE_SERVICES=1`; the script starts its own studio on `dkwci_default`
  through `scratch/_ui_studio.py` (127.0.0.1:8117) and checks a service from INSIDE it (`Studio.require`: the host cannot
  resolve the stack's names). Locally: `ci/services/up.sh git; set -a; . ci/services/out/git.env; set +a;
  /usr/bin/python3 scratch/verify_git_sync_ui.py; ci/services/down.sh`.
- **Start times** (`up.sh` prints them: `dkwci up: <profiles> (<n> s)`), measured on the dev machine with the images
  cached: ldap 5 s, git 9 s, kafka 5 s, azure 4 s, s3 4 s, sftp 4 s, idp 19 s (Keycloak), fabric 12 s, mail 3 s. On
  GitHub's runners add the image pulls; the default limit `CI_SERVICES_TIMEOUT` is 180 s per wait.
- **Dependabot** watches the stack's images (`docker-compose` ecosystem, `/ci/services`, one grouped weekly PR against
  `development`); its PR runs every service test, so merge it only when green.
- `CI_SERVICES_PUBLISH="keycloak:8180:8080" ci/services/up.sh idp` publishes a port for a browser on the host: on 127.0.0.1
  only (the entry format leaves no room for a bind address), the only published port of the stack; a `ui` entry of
  `ci/plan.json` names it in `"publish"`, and the browser job loads the services' env files and sets `REQUIRE_SERVICES=1`.
- `ci/services/out` is mounted read-only at `/services` in the test (the sftp key pair). `CI_TEST_ENV="NAME=value ..."`
  overrides a value of the env files for one run (the harness points `GIT_HOST` at a dead address that way).

| Profile | Services (host names on `dkwci_default`) | Env file | Tests |
| --- | --- | --- | --- |
| `ldap` | `lldap` `v0.6.2-alpine`: users jdoe / asmith / bjones in dkw_engineers / dkw_admins / dkw_analysts, u1 in dkw_analysts, u2 and u3 in no group, group dkw_ops, password `Password123!`, bind `uid=admin,ou=people,dc=example,dc=com` / `adminpassword` | `LLDAP_*` | `ldap_auth`, `group_sync_ldap` |
| `git` | `gitea` 1.22 (rootless): user `ga`, an all-scopes token, empty repos `ga/{dbt-project,notebooks,dbt-pr,nb-pr,dbt-rv,nb-rv,dbt-fg}` | `GIT_HOST`, `TOK` | `git_sync`, `git_pr_mode`, `git_review`, `git_forges` |
| `kafka` | `redpanda`, `redpanda2` (a second cluster), `redpanda-sasl` (SCRAM-SHA-256 user `dkwci`); Schema Registry on `redpanda:8081` | `KAFKA`, `KAFKA2`, `REGISTRY`, `SASL_*` | `streaming`, `stream_ops` |
| `azure` | `azurite` 3.35 (blob, `--skipApiVersionCheck`), the well-known dev account | `AZURITE_HOST` | `autoloader_azure` |
| `s3` | `garage` (Deuxfleurs Garage v1.0.1, region `garage`): key `test`, may create buckets; stands in for GCS too | `TEST_S3_*`, `S3_*`, `GARAGE_ENDPOINT` | `autoloader_gcs`, `autoloader_preview`, `autoloader_target`, `delta_sharing` |
| `mail` | `mailpit` (v1.31.2): SMTP on 1025 (any login, no TLS), HTTP API on 8025 | `SMTP_HOST`, `SMTP_PORT`, `MAILPIT_API` | `notifications_delivery` |
| `fabric` | `entra` (Entra emulator 0.9.0, alias `entra.localhost`), `fabric` (fabric-emulator 0.40.0, lite), `onelake-proxy` (aliases `onelake.dfs/blob.fabric.microsoft.com`); workspace `dkwci`, Lakehouse `lake`, table `orders` | `ENTRA_AUTHORITY`, `FABRIC_*`, `FABRIC_CA_PEM_FILE=/services/fabric/ca.pem` | `onelake_emulator` |
| `idp` | `keycloak` 26.6 (realm `dkw` from `seed/keycloak-realm.json`): alice/alicepw in LakehouseAdmins, bob/bobpw; SAML client `urn:dkw:keycloak-test`, OIDC client `dkw-oidc` (PKCE S256 required) | `KC_URL`, `KC_REALM`, `KC_DESCRIPTOR`, `KC_OIDC_*` | `oidc_keycloak`, browser `saml_keycloak` |
| `sftp` | `sftp` (atmoz/sftp): `user`/`pass`, folder `/upload`, an ed25519 key pair made at every start | `SFTP_HOST`, `SFTP_KEY=/services/sftp/id` | `connections` |

## The cluster smoke test (`ci/kind-smoke.sh`)

Creates a kind cluster, loads the image, installs `deploy/helm/datakilnworks` with `ci/kind-values.yaml` (one compute node, small volumes), and checks:

1. the init container, the studio and the compute node become ready and the three volumes are bound;
2. through the Service: sign in as the bootstrap admin, the forced password change (other API calls are refused until then), SQL on the studio and on the
   **compute node pod**, a table written to the warehouse volume (`ci/smoke_api.py first`, plain HTTP);
3. deleting the studio pod: the **changed password and the table survive** (`ci/smoke_api.py again`);
4. `helm upgrade` with a changed setting: still healthy, the generated compute token is kept;
5. a second release with a broken bootstrap admin stops in the init container (`Init:Error`) with a log that names `INIT_ADMIN_PASSWORD_HASH`, and the studio
   container never starts;
6. `helm uninstall` keeps the data volumes (`helm.sh/resource-policy: keep`).

On failure it prints the pods, events and logs. Needs docker, kind, kubectl, helm and python3; `IMAGE=<tag>` tests another image, `KEEP_CLUSTER=1` keeps the
cluster, `USE_CURRENT_CONTEXT=1 IMAGE_LOADER=<cmd>` uses another cluster (k3s, minikube, ...).

**Status of this test:** it passed on a real kind cluster on GitHub Actions on its first run (September 2026), so the chart has been installed, signed in to, queried, restarted, upgraded and uninstalled on a real cluster there. It cannot be run on the machine it was written on (rootless Docker without cgroup delegation, exhausted inotify limit); since 2026-12-19 it runs in the
local gate on the second machine (kind v0.33.0, kubectl v1.38.0, helm v4.3.3 in `~/.local/bin`, checksums checked; all checks passed there); the HTTP part (`ci/smoke_api.py`) was also run against real containers laid out like the chart. It covers one replica on a single-node kind cluster, not a multi-node or multi-zone setup.


**A real S3 server in tests:** `scratch/garage_up.sh` boots a throwaway single-node Deuxfleurs Garage and prints its endpoint and a generated access key, used
by `scratch/test_autoloader_preview.py`, `scratch/test_autoloader_target.py` and `scratch/verify_autoloader_preview_ui.py` (none of these run in CI; see
their docstrings). `scratch/verify_s3_events_ui.py` is the one exception and still uses MinIO (`cgr.dev/chainguard/minio`, env `MINIO_IMAGE` overrides;
MinIO no longer publishes images on Docker Hub or quay.io), because it tests MinIO's bucket-notification/webhook feature and Garage has no S3
notification API at all.
