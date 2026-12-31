# Native Orca dispatch and recovery

Use Python 3.10+ with the coordinator's Orca CLI and a private, durable local state directory. The API targets an **existing local Orca workspace**. Set `project` to its root and `worktree` to `current` or its existing selector. For a Bot whose current workspace differs from the target, pass the exact selector from the workspace address. The backend checks `worktree show` against the resolved root, pins the returned address and ID, and uses `--environment local` on every command. Paired servers, SSH execution, missing execution-host evidence, cross-host retry and creation selectors are outside this API. A coordinator placing remote work needs the remote checkout, host-specific catalog and an accessible release there.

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

Use the same `state_dir` across processes and restarts for a given project. SQLite stores job records in `dispatch.sqlite3`. The resolved project root and exact spec determine the job ID. Changing routes or the replay flag preserves that ID. Records contain the pinned routes, paths, hashes of the spec and worker file, Item, attempt IDs and receipts reduced to recovery evidence. Keep the directory private and outside version control.

Each start first commits a reservation with status `transport_unknown`. Concurrent writers compete on one unique job ID and record revision. Only the winner can invoke Orca. A crash during the CLI call leaves the reservation in place for manual reconciliation. A separate database or edited spec creates a separate identity, so use the original job for recovery. Reopening a cancelled or circuit-broken Task requires explicit user direction and the owning coordinator's Orca recovery workflow.
