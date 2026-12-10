# Proposal: notebooks import workspace `.py` files

## Context
Notebooks cannot import workspace `.py` files (hand test J1 follow-up, 2026-12-06). This proposal reviews the security of adding it. Today:
- **Admin kernels** run locally as their own uid, start in `/var/lib/dkw-kernels/<uid>` (`web/kernel_launch.py:143`), so the
  notebook's folder is not on `sys.path`.
- **Everyone else** runs in the sandbox (`sandbox/launch_kernel.py`), which has no workspace files; it reaches the studio only
  through checked doors (`web/sandbox_gateway.py`, `sandbox_writes.py`, `sandbox_files.py`).
- On disk the workspace folders are world-readable (`755 root:root`, VPS and local), and the studio's read rule is
  `workspace.can_access_workspace_path` (own `Users/<me>`, `Shared`, admins everything).

## Security concerns
1. **Running someone else's code with your rights (the main one).** Importing executes the file. If an admin notebook imports
   from `Shared/` (writable by every user), any user can put code there that then runs in the ADMIN's kernel: admin rights,
   the admin's MLflow/kernel API token, and the kernel uid's group-write access to the warehouse files. The same holds between
   users in the sandbox (Alice's `Shared/util.py` runs with Bob's token when Bob imports it), less visibly than running a shared
   notebook.
2. **Module shadowing.** A file named like a real module (`json.py`, `pandas.py`, `duckdb.py`) earlier on `sys.path` replaces
   it silently: even a notebook that never meant to import workspace code would run it.
3. **A new door into the sandbox.** A file-fetch route is another way out of the sandbox's isolation: it must re-resolve the
   user from the sandbox token every call and apply the same read rule as the UI, or it leaks other users' private folders.
4. **Paths and files:** `..`, absolute paths, links, non-`.py` files, huge files, non-UTF-8: the usual traversal / DoS cases.
5. **Already there, not new:** the workspace folders are world-readable on disk, so a kernel that runs locally can already
   read every user's notebooks. With the default policy only admins run locally (they may read everything anyway); with
   `GOVERNANCE_NOTEBOOK_EXECUTION=sandbox` power users would run locally too and could read other users' private folders.
   Fixed since: the workspace folder is root-only (0700, `kernel_isolation.lock_workspace` at studio start).

## Safe design
- **Only the notebook's OWNER's own folder is importable, never `Shared/` or another user's folder**: that closes concern 1
  for the admin case and between users (only you can write `Users/<you>`). `Shared` import could come later as an explicit,
  per-import opt-in that names the file.
- **Appended, never prepended, to `sys.path`** (or a dedicated import finder that only handles names not found elsewhere):
  workspace files can never shadow the standard library or installed packages (concern 2). A name that also exists as an
  installed module is not loaded from the workspace.
- **Admin kernels:** the launcher adds the owner's folder (resolved by the studio, passed in the kernelspec env, checked
  `O_NOFOLLOW` like the home dir) to the end of `sys.path`.
- **Sandbox kernels:** a finder in `sandbox/shim.py` that, for a missing top-level module `x`, asks
  `GET /api/sandbox/workspace/py?name=x` with the kernel's token. The route (new `web/sandbox_workspace.py`, in `_PUBLIC_API`
  like the other sandbox routes because it carries its own token) re-resolves the user each call, only serves
  `Users/<that user>/<name>.py` (name `[A-Za-z_][A-Za-z0-9_]*`, no packages/dirs in v1), opens it through `O_NOFOLLOW` dir fds,
  regular file only, UTF-8, ≤ 256 KB, and returns the text (concerns 3, 4). Audited per import (user, file, sha256).
- **Visible:** the shim prints once per module "imported workspace file Users/<me>/x.py" so the code's origin is not hidden.

## Tests (to write first if built)
- `scratch/test_sandbox_doors.py` section: own file served; another user's folder, `Shared`, `..`, link, non-.py, >256 KB,
  bad name, no/expired token all refused; refusal leaks nothing.
- A local-kernel test (`scratch/test_kernel_isolation.py`): `import helpers` from the owner's folder works; a workspace
  `json.py` does not shadow `json`; a file in `Shared` is not importable.
- Sandbox end-to-end with `scratch/sandbox_pair.sh`.

## Status
Proposal only, not built. Estimate: admin kernels a few hours; the sandbox route and import hook about a day.
