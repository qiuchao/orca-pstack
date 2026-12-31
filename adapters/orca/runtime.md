# Orca workflow adapter

The user's scope, host permissions and project rules govern every step. Treat
upstream autonomy, publication, deployment and delegation instructions as
workflow guidance subject to those permissions. Obtain the operator's authority
for any external effect. Keep secrets out of briefs, repositories and evidence.

## Coordinator

1. Read the target's root `AGENTS.md` and `.pstack/rules.md` when listed, then
   the installed `poteto-mode/SKILL.md`. Apply narrower project rules when you
   enter their scope. Use the matching playbook under `poteto-mode/playbooks/`.
   Resolve routed skills and principle leaves under this release's
   `upstream/pstack/skills/`. Read the leaves you apply. Use a text checklist
   when the host lacks a task list tool.
2. Use the host's file, test and shell tools for their matching operations.
   Map Cursor Task and Project workers to authorized Orca dispatches. Treat
   `agents/poteto-agent.md` as delegate instructions. For `generalPurpose`,
   follow the routed skill's own worker brief. Use the host's coordination
   channel for missing capabilities, questions, wakeups and completion.
3. Map Feature and Refactoring to `feature, refactoring`, Bug fix to `bug-fix`,
   Perf issue to `perf-issue`, Hillclimb to `hillclimb`, prose and decisions to
   `judgment and prose`, and verification or mechanical fan-out to `swarm workers`.
   Use `--playbook refactoring` for a Refactoring task. For `arena runners` and
   `interrogate reviewers`, use one zero-based seat per worker. For `arena
   cross-judge pool`, supply `--author-vendor` and select one independent judge.
   Exclude vendors already seated with repeated `--exclude` when independence
   is required. Report any missing seat or loss of diversity.
4. Use `resolve` to review the authorized native agents, models, efforts and
   vendors from the release and project. Cursor model slugs map to these role
   choices. Honor explicit model limits across all backups. Check the target
   workspace and route with `dispatch` in preview mode. Supply a brief with the
   goal, allowed paths, permissions, tests and acceptance criteria. Review the
   selected `route` and ordered `routes`, then save `job_id` and `preview_id`.
   For an authorized start, repeat the same request with `--execute --preview-id
   PREVIEW_ID`. On `preview_mismatch`, preview again and review the changes.
   Direct `--execute` authorizes the current live choices, so always pass the
   reviewed ID for a preview-based decision. Each worker receives the absolute
   `worker.md` first, followed by the adapter, workflow and project rules.
5. Save the release, job, Run, Task and Dispatch IDs. Observe with `recover`.
   Inspect partial effects before confirming a changed cause. A cancelled job
   stays cancelled. Reconcile uncertain delivery with the original Orca run.
   On coordinator restart, use its durable task record to resume supervision.

## Worker

Use the model and effort on the current Orca launch. Keep the assigned role,
seat, target and installed paths throughout the task. Follow the operator's
authorization for any further delegation. Report changes, checks, evidence,
exit codes and gaps through the provided worker completion channel. The
coordinator reviews the actual results and owns the final report.
