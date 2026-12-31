"""Orca CLI boundary for local workspaces."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .policy import project_root


class Refused(Exception):
    """A check did not provide enough evidence to proceed."""


class ProjectDisabled(Refused):
    """The local opt-in check failed before sending a request."""


def require_project(project: Path):
    try:
        root = project_root(project)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ProjectDisabled("invalid_project_marker") from exc
    if root is None or root != project:
        raise ProjectDisabled("project_not_enabled")


def _executable():
    if os.getenv("ORCA_CLI_COMMAND"):
        return os.environ["ORCA_CLI_COMMAND"]
    if os.getenv("ORCA_DEV_REPO_ROOT"):
        return "orca-dev"
    if sys.platform.startswith("linux") and not os.getenv("ORCA_TERMINAL_HANDLE"):
        return "orca-ide"
    return "orca"


def _call(project, *args, spec=None):
    argv = [_executable(), *args, "--environment", "local", "--json"]
    if os.name == "nt" and argv[0].lower().endswith((".bat", ".cmd")):
        raise Refused("native_cli_required")
    require_project(Path(project))
    try:
        process = subprocess.run(
            argv, cwd=project, input=spec.encode("utf-8") if spec is not None else None,
            capture_output=True, timeout=90 if args[:2] in (
                ("orchestration", "worker-start"), ("worktree", "create"), ("worktree", "rm")) else 30,
        )
        reply = json.loads(process.stdout)
    except subprocess.TimeoutExpired:
        raise Refused("cli_timeout") from None
    except (OSError, ValueError):
        raise Refused("cli_unavailable_or_invalid_json") from None
    if not isinstance(reply, dict):
        raise Refused("invalid_reply")
    return process.returncode, reply


def _read(project, *args):
    rc, reply = _call(project, *args)
    result = reply.get("result")
    if rc or reply.get("ok") is not True or reply.get("error") or not isinstance(result, dict):
        error = reply.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,64}", code):
            code = "read_failed"
        raise Refused(code)
    return result


def _object(parent, key):
    value = parent.get(key)
    if not isinstance(value, dict):
        raise Refused("invalid_" + key)
    return value


def _rows(parent, key):
    rows = parent.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise Refused("invalid_" + key)
    return rows


def worktree(project: Path, selector: str) -> dict:
    if not isinstance(selector, str) or not re.fullmatch(
        r"current|active|(?:identity|id|path|folder|name|issue|branch):[^\r\n\x00]+", selector
    ):
        raise Refused("existing_workspace_required")
    result = _read(project, "worktree", "show", "--worktree", selector)
    tree = _object(result, "worktree")
    address = _object(tree, "address")
    identity = _object(tree, "identity")
    if (tree.get("hostId") != "local" or identity.get("executionHostId") != "local"
            or address.get("environment") != "local"):
        raise Refused("remote_workspace")
    pinned = address.get("worktree")
    if (not isinstance(pinned, str) or not pinned.startswith(("identity:", "id:", "folder:"))
            or not isinstance(tree.get("id"), str) or not tree["id"]):
        raise Refused("workspace_identity_missing")
    if (pinned.startswith("identity:") and pinned[9:] != identity.get("key")
            or pinned.startswith("id:") and pinned[3:] != tree["id"]):
        raise Refused("workspace_identity_mismatch")
    return tree


def workspace(project: Path, selector: str) -> dict:
    tree = worktree(project, selector)
    path = tree.get("path")
    if (not isinstance(path, str) or not Path(path).is_absolute()
            or Path(path).resolve() != project or tree.get("isArchived") or tree.get("isBare")):
        raise Refused("workspace_mismatch")
    return {"id": tree["id"], "selector": tree["address"]["worktree"]}


def available(job, indexes):
    project = job["project"]
    target = ("--worktree", job["workspace"]["selector"])
    agents = _rows(_read(project, "agent", "installed", *target), "agents")
    catalogs = {}
    for index in indexes:
        route = job["routes"][index]
        agent = route["agent"]
        if not any(row.get("id") == agent for row in agents):
            continue
        if agent not in catalogs:
            try:
                result = _read(project, "agent", "models", "--agent", agent, *target)
            except Refused as exc:
                if str(exc) != "capability_unsupported":
                    raise
                catalogs[agent] = []
                continue
            if result.get("agent") != agent:
                raise Refused("agent_mismatch")
            catalogs[agent] = _rows(result, "models")
        for model in catalogs[agent]:
            if model.get("id") != route["model"]:
                continue
            effort = route["effort"]
            if effort is None or (model.get("efforts") and any(
                    e.get("value") == effort for e in _rows(model, "efforts"))):
                return index
    raise Refused("no_available_route")


def _id(value, prefix=""):
    return isinstance(value, str) and re.fullmatch(prefix + r"[A-Za-z0-9_-]{1,128}", value)


def _check_route(data, route):
    if any(data.get(k) != route[k] for k in ("agent", "model", "effort")):
        raise Refused("route_mismatch")


def effects(data, workspace_id):
    """Conservatively distinguish launch bookkeeping from delivered task input."""
    status = "none"
    for key in ("effects", "residualResources"):
        entries = data.get(key, [])
        if not isinstance(entries, list):
            return "effects_unknown"
        for effect in entries:
            if not isinstance(effect, dict):
                return "effects_unknown"
            kind = effect.get("kind")
            if kind == "terminal" and effect.get("role") == "agent":
                continue
            if kind == "worktree" and effect.get("action") == "reused" and effect.get("id") == workspace_id:
                continue
            if kind == "setup" and effect.get("action") == "skip":
                continue
            if kind == "dispatch_input" and effect.get("state") == "accepted":
                status = "accepted"
                continue
            return "external_effects"
    return status


def start(job, spec):
    """Parse the concise worker-start receipt. Keep only correlatable evidence."""
    attempt = job["attempts"][-1]
    route = job["routes"][attempt["index"]]
    args = ["orchestration", "worker-start", "--worktree", job["workspace"]["selector"],
            "--agent", route["agent"], "--model", route["model"]]
    if route["effort"] is not None:
        args += ["--effort", route["effort"]]
    if spec is None:
        args += ["--run", job["run_id"], "--task", job["task_id"],
                 "--retry-of", attempt["retry_of"]]
    else:
        args += ["--spec-file", "-"]
    if job["item"] is not None:
        args += ["--item", str(job["item"])]
    rc, reply = _call(job["project"], *args, spec=spec)
    error = reply.get("error")
    error = error if isinstance(error, dict) else {}
    result = reply.get("result")
    if not isinstance(result, dict):
        result = error
    request = result.get("requestId") or error.get("requestId") or reply.get("requestId")
    if _id(request):
        attempt["request_id"] = request
    run, task, dispatch = (result.get(k) for k in ("runId", "taskId", "dispatchId"))
    if error.get("code") == "circuit_broken" or result.get("state") == "circuit_broken":
        return "circuit_broken"
    if not (_id(run, "run_") and _id(task, "task_") and _id(dispatch, "ctx_")):
        raise Refused("missing_receipt_ids")
    if spec is None and ((job["run_id"], job["task_id"]) != (run, task)
                         or any(a.get("dispatch_id") == dispatch for a in job["attempts"])):
        raise Refused("retry_identity_mismatch")
    job.update(run_id=run, task_id=task)
    attempt["dispatch_id"] = dispatch
    state = result.get("state")
    if result.get("workspace") not in (None, job["workspace"]["id"]):
        raise Refused("workspace_mismatch")
    if any(k in result and result[k] != route[k] for k in ("agent", "model", "effort")):
        raise Refused("route_mismatch")
    if result.get("closedBy") == "user" or result.get("result") == "cancelled":
        return "cancelled"
    attempt["effects"] = effects(result, job["workspace"]["id"])
    if state == "outcome_unknown":
        attempt["inspect_only"] = True
        return "transport_unknown"
    if (state == "failed" and rc == 1 and type(reply.get("ok")) is bool
            and _id(result.get("failedStage")) and not error.get("code")):
        attempt["failed_stage"] = result["failedStage"]
        return "start_failed"
    if (rc or reply.get("ok") is not True or state != "ready" or reply.get("error")
            or result.get("failedStage") or not isinstance(result.get("terminal"), str)
            or not result["terminal"].strip()):
        raise Refused("unconfirmed_start")
    if result.get("workspace") != job["workspace"]["id"]:
        raise Refused("workspace_mismatch")
    _check_route(result, route)
    return "ready"


def request_state(job, request):
    result = _read(job["project"], "orchestration", "request-show", "--request", request, "--full")
    if result.get("requestId") != request or result.get("state") not in ("absent", "pending", "completed"):
        raise Refused("unconfirmed_request")
    return result["state"]


def inspect(job):
    """Read one supervised attempt and its owning task, checking latest last."""
    attempt = job["attempts"][-1]
    run, task, dispatch = job["run_id"], job["task_id"], attempt["dispatch_id"]
    project = job["project"]
    show = _read(project, "orchestration", "worker-show", "--dispatch", dispatch, "--full")
    worker = _object(show, "worker")
    record = _object(show, "dispatch")
    if (record.get("id"), record.get("taskId"), record.get("runId"), worker.get("dispatchId"),
            record.get("retryOfDispatchId")) != (dispatch, task, run, dispatch, attempt["retry_of"]):
        raise Refused("worker_identity_mismatch")
    scope = _object(record, "hostScope")
    if scope.get("kind") != "local" or scope.get("hostId") != "local" or show.get("coordinatedFrom"):
        raise Refused("remote_dispatch")
    if worker.get("worktreeId") != job["workspace"]["id"]:
        raise Refused("workspace_mismatch")
    projection = _object(show, "projection")
    if (projection.get("dispatchId"), projection.get("taskId"), projection.get("runId")) != (dispatch, task, run):
        raise Refused("projection_identity_mismatch")
    host = _object(projection, "host")
    if host.get("kind") != "local" or host.get("id") != "local":
        raise Refused("remote_dispatch")
    if _object(projection, "workspace").get("id") != job["workspace"]["id"]:
        raise Refused("workspace_mismatch")
    options = _object(worker, "startOptions")
    route = job["routes"][attempt["index"]]
    launch = _object(options, "launch")
    _check_route(_object(launch, "requested"), route)
    _check_route(_object(launch, "effective"), route)
    runtime = options.get("runtime")
    if runtime and (not isinstance(runtime, dict) or any(
            runtime.get(k) != route[k] for k in ("model", "effort") if route[k] is not None)):
        raise Refused("runtime_mismatch")
    tasks = _read(project, "orchestration", "task-list", "--run", run, "--full")
    rows = [row for row in _rows(tasks, "tasks") if row.get("id") == task]
    if (tasks.get("runId") != run or tasks.get("legacyReadOnly") or len(rows) != 1
            or rows[0].get("run_id") != run or "result" not in rows[0]
            or rows[0].get("dispatch_id") not in (None, dispatch)):
        raise Refused("task_identity_mismatch")
    latest = _read(project, "orchestration", "dispatch-show", "--task", task, "--full")
    current = _object(latest, "dispatch")
    if (current.get("id"), current.get("run_id"), current.get("task_id"),
            current.get("retry_of_dispatch_id")) != (dispatch, run, task, attempt["retry_of"]):
        raise Refused("stale_dispatch")
    try:
        latest_scope = json.loads(current["host_scope"])
    except (ValueError, TypeError, KeyError):
        raise Refused("invalid_host_scope") from None
    if latest_scope != scope:
        raise Refused("host_scope_changed")
    if (current.get("status") != record.get("status")
            or current.get("failure_count") != record.get("failureCount")
            or current.get("termination_reason") != record.get("terminationReason")):
        raise Refused("inconsistent_dispatch")
    return rows[0], show, current
