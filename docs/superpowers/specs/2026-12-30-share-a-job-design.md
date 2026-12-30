# Share a job (design, 2026-12-30)

Roadmap item 1 of `proposals/feature-roadmap-2027-01.md`. Short design: the owner decided the open question in the conversation.

## Why

Today a job is visible to its owner and admins only (`workflow.may_access`); everyone else, power users too, gets the 404 of an unknown
job. A team cannot let a colleague watch a job or start it again after a failure without making them an admin.

## Goals

- The owner or an admin shares a job with users or groups through the existing Share dialog, with an optional end date
  (`grant_expiry`).
- Two levels (owner decision, 2026-12-30: "view and run only"):
  - **View**: the job, its task graph and settings, its runs with status, times and attempts, the SQL text of its tasks. No task logs, no
    error texts, no notification targets.
  - **Run**: View, plus start (with parameters inside the job's declared rules), cancel and repair, and the task logs and error texts of
    its runs.
- Editing, deleting, pausing, changing notifications and sharing stay with the owner and admins.

## Non-goals and anti-goals

- No edit level. A job runs with its owner's rights; a grantee's change would run with them (this is why there is no Manage).
- A grant never changes whose rights the job runs with, and never lets a grantee read data the owner's run produced beyond what the
  level allows.
- Supplier (`external`) accounts are never grantees.

## Rules

- `groups.RESOURCE_TYPES["job"] = ("VIEW", "RUN")`; resource id = the job id.
- `workflow.access_level(job, user)` = `manage` (owner or admin) | `run` | `view` | None. A job without an owner, a deleted job (runs
  left) and a managed job (`managed_by`: portal builds, self-refreshing views) take no grants: admins only, as today.
- `may_access` keeps meaning manage. Routes: list, get job, list runs, get run = view; run, cancel, repair = run; save, delete = manage;
  grants = manage (`_may_manage_grants`). An unknown job and a job the caller may not see stay the same 404.
- Answers are cut down by level (`workflow.public_job`, `workflow.public_run`): below manage the job has no `notifications`; a run has
  no notification results; at view the tasks' `output`, `output_log` and `error` texts are removed (a status remains). Every answer
  carries `access` so the page knows what to show.
- A run started by a grantee is recorded with who started it (trigger detail) and audited `JOB_RUN_SHARED`; it still runs as the owner.
- Search, lineage (`visible_graph`) and job triggers (`may_follow`: the following job's owner must at least view the upstream job)
  follow View.
- Deleting a job deletes its grants (a later job with the same id must not inherit them); a non-admin still cannot reuse an id that has
  runs.
- Grant and revoke are audited by `groups` (`GRANT_SET`, `GRANT_REVOKE`), as for every other resource.

## The page

- *Share* on an open job for the owner and admins (the existing `shareDlg`, type `job`, levels View / Run).
- The workflows table and list show jobs shared with the caller, marked "shared by <owner>".
- Below manage: the task graph is read-only, no Save / Delete / Pause / settings editing / notifications editing; *Run now*, *Cancel*
  and *Repair* only for Run; at View the task log panes say "Task logs are shown to people who may run this job."

## Approaches

- **View and Run only (chosen).** Nothing runs that the owner did not write.
- View, Run and Manage: a grantee's edit would have to pass both the owner's and the editor's rights, notebook tasks locked: more rules,
  harder to understand. Rejected by the owner.

## Left to the builder

- Exact wording on the page; where the Share button sits next to the existing job buttons.
