# Native Orca dispatch and recovery

Use Python 3.10+ with the coordinator's Orca CLI and a private, durable local state directory. Set `project` to an enabled local project. The backend checks `worktree show` against the resolved root, pins the returned address and ID, and uses `--environment local` on every command. A coordinator placing remote work needs the remote checkout, host-specific catalog and an accessible release there.

## Temporary workspaces

The Bot uses a unique task key for each temporary checkout. Keys start with
an ASCII letter or digit and allow letters, digits, dots, underscores and
hyphens up to 128 characters. Keep the same coordinator session, installation,
release, project and key throughout. The original project supplies opt-in,
policy and rules. Workers run inside the new checkout. For Python callers,
pass `task=key` to dispatch and use `orca_pstack.lifecycle.begin` and
`orca_pstack.dispatch.finish` with `(project, release, state_dir, key)`.
Both default to a read-only preview. [CLI examples](../README.md#preview-and-start-work)

- `begin` with `dry_run=False` reserves the key before calling native
  `worktree create` from the enabled project's HEAD with setup skipped.
  The private `task-*.json` record binds the creation receipt, local caller,
  repository, immutable instance, branch and the filesystem identities of
  the checkout directory, Git file and administrative directory. Reuse the
  same key to resume a recorded creation. Keep older workspaces with missing
  creation evidence for manual review. An unknown creation stays reserved
  for reconciliation with the original Orca receipt.
- `dispatch` joins each job before launch. All retries reuse its workspace.
  A per-task OS lock serializes reservation and finish. A competing writer
  waits up to 180 seconds for the lock, then reports `task_lock_timeout`.
  Retry the same operation after the other writer exits. A missing job or
  uncertain start keeps the checkout. The Bot can also do a task directly
  in the checkout and accept the result with zero dispatched jobs.
- Review the `finish` preview and pass `dry_run=False, accepted_head=sha,
  preview_id=preview["preview_id"]` to accept it. The ID covers the task,
  workspace, HEAD and the full job and retry records shown in `job_details`.
  A missing or stale ID returns `finish_preview_mismatch`. Review the new
  preview before retrying. The runtime checks the live Task,
  Dispatch, exit and release evidence, local worker inventory across Runs,
  workspace activity, terminals and agents. Only an untouched startup shell
  identified at creation can remain open. Keep the checkout for outside
  users, including tools invisible to Orca. A changed branch, orphan commit,
  private worktree ref or log, nested repository or workspace, locked tree,
  pending Git operation or tracked, untracked or ignored changes stop removal.
  The disk scan also retains links, junctions and unreadable directories.
  The Bot reports the reason and resumes the same task when safe.
- The runtime rechecks before calling `worktree rm` with the pinned identity
  on a host supporting branch retention. Keep external writers stopped
  throughout delivery. An external process can still write between the last
  disk scan and native removal. The runtime checks the Orca selector and
  inventory, Git registration, disk and retained branch. After interruption
  retry the same finish. Partial removal stays `unconfirmed` for inspection.
  Completed records answer repeated calls without touching a replacement.
  Consult `orca skills get orca-cli --reference worktrees` for host details.

## Borrowed workspaces

To use a pre-existing workspace, omit the task key. Set `worktree` to
`current` or the existing selector for the project. For a Bot whose current
workspace differs from the target, use the exact selector from its address.
These jobs carry no cleanup authority.

## Integration

```python
from orca_pstack.dispatch import dispatch, recover

# project, release and state_dir are pathlib.Path objects.
# spec already contains the release's absolute worker.md instruction and adapter.
request = dict(project=project, release=release, state_dir=state_dir,
               worktree=selector, routes=routes, spec=spec, replay_safe=False)
plan = dispatch(**request)  # read-only preflight

# Call only when authorized to start this Task.
if plan["status"] == "dry_run":
    receipt = dispatch(**request, dry_run=False, preview_id=plan["preview_id"])
    job_id = receipt["job_id"]
```

- Pass the exact [enabled project root](configuration.md). Both dispatch and recovery check the current opt-in before contacting Orca and again at launch. Closing the project blocks new starts, including retries. Re-enable the same root to resume a recorded attempt with its saved routes.
- Pass an ordered list of authorized routes. Each has `agent`, `model`, `effort` and `vendor`. Use `None` for unspecified effort. Keep each agent/model pair unique. Vendor policy belongs to the caller. The adapter checks the selected workspace's installed agents and their models and effort values, skipping unavailable choices in order. A failed catalog read blocks selection. The CLI receives the selected route as a unit.
- Begin the spec with `Read <absolute path>/worker.md before anything else.` The resolved worker file must belong to `release`. Input travels via UTF-8 stdin and `--spec-file -`. A Bot can pass `item=<positive integer>` to link starts to its Item. [Upstream worker instructions](https://github.com/cursor/plugins/blob/main/pstack/skills/poteto-mode/worker.md)
- Set `replay_safe=True` only for tasks whose partial execution is safe to repeat. Keep it false for writes with external effects, such as sending messages, publishing changes, deployments or billing. This declaration stays fixed for the entire Task.
- Retain `job_id` alongside the coordinator's Task record. `dispatch` defaults to `max_checks=0` and returns after the receipt. On a wake, use the same coordinator and state directory to observe the stored attempt.

```python
view = recover(state_dir=state_dir, job_id=job_id)  # dry_run=True, max_checks=1
# After reviewing the failure and confirming the cause has changed:
result = recover(state_dir=state_dir, job_id=job_id, dry_run=False,
                 cause_changed_for=view["dispatch_id"], max_checks=1)
```

Both calls accept `interval` in seconds (default 2, range 0–60) and at most 20 checks per call. Recovery requires at least one check. A check reads `worker-show`, `task-list` and the latest `dispatch-show` with `--full`. A retry rechecks evidence immediately before reserving the next attempt. Each read has a 30-second timeout and each start a 90-second timeout. The caller receives control at the bound. Orca handles mail and subsequent wakes.

## Authorizing a preview

Review `route` and the full ordered `routes`. Pass the returned `preview_id` to
`dispatch` or use `--execute --preview-id PREVIEW_ID` on the CLI. The preview
fingerprints the job, release, worker, resolved workspace, state location,
routes and live selection, Item, replay setting and monitoring options. A
`preview_mismatch` blocks the start. Preview again and review the new plan.
Calling `dispatch(dry_run=False, ...)` or `--execute` without this ID authorizes
the choices available at execution time. Use `job_id` for duplicate detection
and recovery. A recovery call uses the stored job's authorized route list.

## Decisions

Every result includes `ok`, `status`, `route`, `job_id`, `run_id`, `task_id`, `dispatch_id` and `attempts`. Missing IDs are `None`. Inspect `reason` and the latest attempt's `reason` for refusals. Only the first four statuses below set `ok=True`. Use `completed` for successful Task settlement and read the worker's report for business results.

| Status | Meaning and action |
| --- | --- |
| `dry_run` | Preflight selected a route. |
| `ready` | Start returned a validated ready receipt. |
| `running` | The assignment is active with live execution evidence. Wait for Orca. |
| `completed` | Task and Dispatch both completed. |
| `duplicate` | Reuse the returned job ID with `recover`. |
| `start_failed` | Inspect with `recover`. A safe dry-run retry exposes `next_route`. |
| `interrupted`, `replay_unsafe` | Work received input. Inspect partial effects. Only a replay-safe job with a confirmed changed cause can resume. |
| `transport_unknown` | A start may have landed. Check `request_state` or `observed` when available. Follow the CLI's exact request recovery instructions. Even an absent receipt leaves the outcome uncertain. |
| `unsettled`, `exit_unconfirmed`, `needs_attention` | Check the original worker, its liveness and Orca's requested next action. |
| `external_effects`, `effects_unknown` | Review recorded or possible side effects manually. |
| `cancelled`, `task_failed`, `circuit_broken` | Stop automatic recovery. A worker's failed report settles the Task. The breaker ends the retry chain. |
| `blocked` | Check the reason, including evidence drift, unavailable routes, local state errors or a concurrent operation. |

Retries require matching Run, Task, latest Dispatch, workspace, launch configuration, spec and worker file, a failed attempt with its Task ready, consistent failure counts, and confirmed exit from both observations. A failed `agent_readiness` before input, with only benign launch effects, may move to a different configured route. Passing the exact latest Dispatch ID as `cause_changed_for` attests that the cause changed and permits one repeat of the primary. A later retry advances to the next available backup. Each retry sends `--run`, `--task` and `--retry-of`. The backend stops at three failed attempts or an earlier Orca breaker. Consult the installed version's guidance with `orca skills get orchestration --reference recovery-and-cleanup` and `--reference worker-teardown`.

## State and concurrency

Use the same `state_dir` across processes and restarts for a given project. SQLite stores job records in `dispatch.sqlite3`. The resolved project root, exact spec and optional temporary task key determine the job ID. Changing routes or the replay flag preserves that ID. Records contain the pinned routes, paths, hashes of the spec and worker file, Item, attempt IDs and receipts reduced to recovery evidence. Keep the directory private and outside version control.

Each start first commits a reservation with status `transport_unknown`. Concurrent writers compete on one unique job ID and record revision. Only the winner can invoke Orca. A crash during the CLI call leaves the reservation in place for manual reconciliation. A separate database or edited spec creates a separate identity, so use the original job for recovery. Reopening a cancelled or circuit-broken Task requires explicit user direction and the owning coordinator's Orca recovery workflow.
