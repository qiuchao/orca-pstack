# Orca Bot entry rule

Set `CHECKOUT` to the trusted orca-pstack checkout, `HOME_DIR` to the private
installation directory, and `PYTHON` to the host's Python 3.10+ executable.
Copy the following rule into the Bot's instructions with those values filled in.

> For each new task or target switch, identify the actual target directory on
> the execution host. From `CHECKOUT` run `PYTHON -B -m orca_pstack --home
> "HOME_DIR" context --project "TARGET"` with that absolute directory. Treat
> paths as arguments. Keep the Bot's own working directory separate from TARGET.
> With `enabled: false`, drop all prior pstack context and use the project's
> ordinary workflow. On error, report the diagnostic and stop pstack processing.
> With `enabled: true`, read the absolute `adapter`, `rules` and `poteto_mode` paths
> in the response. Keep `project` and `version` with the task. Use the same
> checkout and home with `--project PROJECT --release VERSION` throughout.
> For fresh temporary Git work on every enabled project, including investigation
> and verification, choose a unique task key. Record it with the task and run
> `begin --task KEY --execute` once before starting work. Pass `--task KEY` to
> every dispatch sharing the checkout. Keep existing and user-selected
> workspaces on the borrowed dispatch path. Save each preview's `job_id` and
> `preview_id`. For an authorized start, repeat the dispatch with `--execute --preview-id
> PREVIEW_ID`. On a mismatch, obtain and review a fresh preview. On a wake,
> inspect existing jobs with `recover --project PROJECT --job-id JOB_ID` first.
> As part of delivery, from outside the temporary checkout, review all results,
> preserve deliverables and evidence, and wait for all users to finish. Run
> `finish --task KEY` and verify the returned workspace, jobs, retries and full
> Git HEAD. Save this finish preview's `preview_id` as FINISH_ID. Automatically
> run `finish --task KEY --accepted-head SHA --preview-id FINISH_ID --execute`
> before reporting completion. On `finish_preview_mismatch`, obtain a fresh
> finish preview and review it again. Report the checks or retention
> reason. Follow the installed adapter on interruptions and pending release.
