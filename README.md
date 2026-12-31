# orca-pstack

Run pstack engineering workflows from an Orca Bot with native coding agents.
Projects opt in individually. The checkout includes a pinned copy of the
[official pstack plugin](https://github.com/cursor/plugins/tree/main/pstack).

## Set up the execution host

Use a trusted checkout, Python 3.10+ and a private installation directory.
Run the commands from the checkout root. Installation works offline using the
Python standard library. Dispatch needs an Orca coordinator, a registered local
workspace and an authenticated agent on that host.

**Windows PowerShell**

```powershell
$PStackDir = Join-Path $HOME '.orca-pstack'
python -B -m orca_pstack --home "$PStackDir" install
```

**WSL and macOS**

```sh
PStackDir="$HOME/.orca-pstack"
python3 -B -m orca_pstack --home "$PStackDir" install
```

In WSL, use a Linux checkout, Linux paths and a separate Linux home. Keep the
coordinator and workspace on the same execution host. A workspace addressed
through a paired or remote host needs a local coordinator there. On macOS,
use the local checkout and the Orca CLI from that environment. Use `python3`
in the following examples wherever it names your Python 3.10+ interpreter.

## Connect a Bot and enable a project

1. Add the [entry rule](adapters/orca/bot.md) to the Bot's instructions. Fill
   in the checkout, Python and installation paths. Keep the installation outside
   skill discovery directories. The installer writes only to its private home.
2. Set `TARGET` in your shell to the absolute project directory. Run `context`
   before opting in. Expect `"enabled": false` for ordinary projects. The Bot
   checks each new target before loading any release or consulting Orca.
3. To enable the target, create `.pstack/project.json` containing
   `{"enabled": true}` at its Git root or exact standalone directory. A nested
   repository or linked worktree needs its own marker. Set `enabled` to `false`
   to turn off pstack for that project, including recovery.

```sh
python -B -m orca_pstack --home "$PStackDir" context --project "$TARGET"
python -B -m orca_pstack --home "$PStackDir" doctor --project "$TARGET" --skills-dir "$HOME/.agents/skills"
```

For an enabled target, `doctor` checks the installed snapshot and merged policy.
It reports matching skill folders in the project's `.agents`, `.claude`, `.codex`
and `.cursor` skill directories. Repeat `--skills-dir` for each extra discovery
root. Check Bot instructions, ancestor rules and host plugin settings separately.
Disable obsolete registrations in their owning host and start a fresh session
if it already loaded them. The opt-in check controls this adapter only.

## Preview and start work

Keep the `version` returned by `context` in `VERSION` for this task. Check
the example model IDs against the target agent catalogs and configure the
permitted primary and backups in `.pstack/models.json`. Use `"fallbacks": []`
for a role restricted to one model. See [model configuration](docs/configuration.md).

For fresh Git work the Bot manages one temporary workspace per task by
default, including investigations and verification. Set `TASK` to a unique
coordinator key such as `review-42`. Keep `TARGET` set to the enabled project.
Review the base first. Run the second command when creation is authorized.

```sh
python -B -m orca_pstack --home "$PStackDir" begin --project "$TARGET" --release "$VERSION" --task "$TASK"
python -B -m orca_pstack --home "$PStackDir" begin --project "$TARGET" --release "$VERSION" --task "$TASK" --execute
```

For existing or user-selected workspaces and folder projects, skip `begin`
and `finish` and omit `--task`. These workspaces remain with their owners.

```sh
python -B -m orca_pstack --home "$PStackDir" resolve --project "$TARGET" --release "$VERSION" --role bug-fix
python -B -m orca_pstack --home "$PStackDir" dispatch --project "$TARGET" --release "$VERSION" --task "$TASK" --role bug-fix --spec-file brief.txt
```

Write the goal, scope, permissions and acceptance checks in the UTF-8 brief.
`resolve` lists configured candidates offline. `dispatch` previews the local
workspace and available model, returning `dry_run`. For an existing workspace
with a different Orca address, supply `--worktree` with its exact selector.
Review the selected `route` and the full ordered `routes` including backups.
Save `job_id` for recovery and set `PREVIEW_ID` to the returned `preview_id`.
To authorize that plan, repeat the same command with both execution flags.

```sh
python -B -m orca_pstack --home "$PStackDir" dispatch --project "$TARGET" --release "$VERSION" --task "$TASK" --role bug-fix --spec-file brief.txt --execute --preview-id "$PREVIEW_ID"
```

The live preflight checks availability again. If the requested work, effective
routes, selected model or target changed, review a fresh preview. A direct
`--execute` without a preview ID authorizes the live selection and its backups.
Use `--replay-safe` only when repeating partially completed work is safe.

## Deliver a task

The owning Bot runs this step automatically from outside the temporary
workspace once every worker and retry has settled and exited. Check the
reports and Git changes and save evidence outside the checkout. Run the
first command and review the workspace, `jobs`, `job_details` and full `head`.
Set `ACCEPTED_HEAD` to that commit and `FINISH_ID` to the same finish preview's
`preview_id`. Report-only tasks normally use the original base. The local
branch retains accepted code.

```sh
python -B -m orca_pstack --home "$PStackDir" finish --project "$TARGET" --release "$VERSION" --task "$TASK"
python -B -m orca_pstack --home "$PStackDir" finish --project "$TARGET" --release "$VERSION" --task "$TASK" --accepted-head "$ACCEPTED_HEAD" --preview-id "$FINISH_ID" --execute
```

Check `status`, `checks` and the private task record at `evidence`. A retained
checkout has a `reason` such as an open session, an unaccepted change or
ignored files. On `finish_preview_mismatch`, review a fresh finish preview
even when HEAD is unchanged. Recheck the same task after a pending worker release. See
[workspace ownership and recovery](docs/dispatch.md#temporary-workspaces).

## Recover and upgrade

```sh
python -B -m orca_pstack --home "$PStackDir" recover --project "$TARGET" --job-id "$JOB_ID"
python -B -m orca_pstack --home "$PStackDir" update --source "$NEW_CHECKOUT"
python -B -m orca_pstack --home "$PStackDir" rollback
```

`recover` observes the recorded attempt once. Review `status` and `reason` even
on a nonzero exit. An eligible retry requires `--execute`. Supply
`--cause-changed-for DISPATCH_ID` only after confirming the cause changed.
Reconcile unknown delivery with the original run. Cancellation ends retries.
If the main Bot stops, resume the owning coordinator through Orca and inspect
its saved jobs. The CLI relies on the coordinator for wakeups and task intent.
It can recover recorded worker attempts, while restoring the Bot conversation
or unfinished decisions requires Orca or the operator. [Recovery details](docs/dispatch.md)

`update` installs from a trusted local checkout. `rollback` selects the previous
verified release. Keep the compatible CLI checkout, private job database and
installed versions available for in-flight work. Recovery uses each job's
recorded implementation, paths and model list. Project opt-in is checked afresh.
Review workflow changes before upgrading. [Release checks and upstream sync](docs/releases.md)
