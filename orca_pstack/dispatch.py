"""Durable, bounded dispatch of pinned pstack routes through Orca."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from . import _dispatch_cli as cli
from . import lifecycle
from ._dispatch_cli import Refused


_FINAL = {"cancelled", "completed", "task_failed", "circuit_broken", "external_effects"}
_SUCCESS = {"dry_run", "ready", "running", "completed"}
_LIMIT = 3


def _result(job, status, **extra):
    last = job["attempts"][-1] if job.get("attempts") else {}
    return {
        "ok": status in _SUCCESS, "status": status, "job_id": job.get("job_id"),
        "run_id": job.get("run_id"), "task_id": job.get("task_id"),
        "dispatch_id": last.get("dispatch_id"), "attempts": job.get("attempts", []),
        "route": last.get("route"),
        **extra,
    }


def _load(path, key):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT data FROM jobs WHERE id = ?", (key,)).fetchone()
    if row is None:
        return None
    job = json.loads(row[0])
    if not isinstance(job, dict) or job.get("job_id") != key or not job.get("attempts"):
        raise Refused("invalid_record")
    try:
        attempts = job["attempts"]
        if len(attempts) > _LIMIT or not isinstance(job["replay_safe"], bool):
            raise Refused("invalid_record")
        previous = None
        for attempt in attempts:
            if (attempt["route"] != job["routes"][attempt["index"]]
                    or attempt["retry_of"] != previous):
                raise Refused("invalid_record")
            previous = attempt.get("dispatch_id")
    except (IndexError, KeyError, TypeError):
        raise Refused("invalid_record") from None
    return job


def job_release(state_dir: Path, job_id: str, project: Path) -> Path:
    """Look up a recovery snapshot before loading its dispatch implementation."""
    try:
        job = _load(state_dir.resolve() / "dispatch.sqlite3", job_id)
    except (sqlite3.Error, Refused) as exc:
        raise ValueError("Invalid dispatch state") from exc
    if not job or job.get("project") != str(project) or not isinstance(job.get("release"), str):
        raise ValueError("Job not found in this project")
    return Path(job["release"])


def _save(path, job):
    # A short compare-and-swap transaction precedes every mutation. Never hold
    # SQLite's write lock while a CLI is running or an operator is deciding.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    revision = job.get("revision", 0)
    job["revision"] = revision + 1
    data = json.dumps(job, ensure_ascii=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, rev INTEGER, data TEXT)")
        if revision:
            cursor = db.execute("UPDATE jobs SET rev = ?, data = ? WHERE id = ? AND rev = ?",
                                (revision + 1, data, job["job_id"], revision))
        else:
            cursor = db.execute("INSERT OR IGNORE INTO jobs VALUES (?, 1, ?)", (job["job_id"], data))
        if cursor.rowcount != 1:
            raise Refused("concurrent_update")


def _worker_digest(release, spec):
    match = re.match(r"Read ([^\r\n]+) before anything else\.(?:\r?\n|$)", spec)
    if not match or not Path(match[1]).is_absolute():
        raise Refused("worker_instruction_required")
    worker = Path(match[1]).resolve()
    if worker.name != "worker.md" or not worker.is_relative_to(release) or not worker.is_file():
        raise Refused("worker_outside_release")
    return sha256(worker.read_bytes()).hexdigest()


def _routes(routes):
    if not isinstance(routes, list) or not routes:
        raise Refused("missing_routes")
    result = []
    for row in routes:
        if not isinstance(row, dict):
            raise Refused("invalid_route")
        route = {key: row.get(key) for key in ("agent", "model", "effort", "vendor")}
        for key, value in route.items():
            if key == "effort" and value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch(r"(?!-)[^\s\x00]+", value):
                raise Refused("invalid_route_" + key)
        if any(row["agent"] == route["agent"] and row["model"] == route["model"] for row in result):
            raise Refused("duplicate_route")
        result.append(route)
    return result


def _bounds(max_checks, interval, dry_run, minimum):
    if (type(max_checks) is not int or not minimum <= max_checks <= 20
            or type(interval) not in (int, float) or not 0 <= interval <= 60
            or type(dry_run) is not bool):
        raise Refused("invalid_options")


def _start(path, job, index, spec=None):
    cli.require_project(Path(job["project"]))
    previous = job["attempts"][-1]["dispatch_id"] if job["attempts"] else None
    attempt = {"index": index, "retry_of": previous, "route": job["routes"][index]}
    reservation = dict(job, attempts=[*job["attempts"], attempt], status="transport_unknown")
    if "task" in job:
        # Join and reserve under the same lock as finish. The committed
        # reservation blocks removal while worker-start is in flight.
        record_path = Path(job["record"])
        with lifecycle.guard(record_path, False):
            record = lifecycle.load(record_path, Path(job["project"]), Path(job["release"]), job["task"])
            if record["phase"] != "open" or record["workspace"] != job["workspace"]:
                raise Refused("task_workspace_changed")
            lifecycle.validate(Path(job["project"]), record)
            if job["job_id"] not in record["jobs"]:
                record["jobs"].append(job["job_id"])
                lifecycle.save(record_path, record)
            _save(path, reservation)
    else:
        _save(path, reservation)
    try:
        status = cli.start(reservation, spec)
    except cli.ProjectDisabled:
        # Only a local refusal proves that no request left this process.
        if previous:
            job["revision"] = reservation["revision"]
            _save(path, job)
        else:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("DELETE FROM jobs WHERE id = ? AND rev = ?",
                           (job["job_id"], reservation["revision"]))
        raise
    except Refused as exc:
        attempt["reason"] = str(exc)
        status = "transport_unknown"
    job.update(reservation)
    attempt["receipt"] = status
    job["status"] = status
    _save(path, job)
    return status


def _digest(spec):
    return sha256(spec.encode("utf-8")).hexdigest()


def _classify(job, *, finishing=False):
    task, show, dispatch = cli.inspect(job)
    worker, record = show["worker"], show["dispatch"]
    attempt = job["attempts"][-1]
    if not isinstance(task.get("spec"), str) or _digest(task["spec"]) != job["spec_hash"]:
        raise Refused("task_spec_mismatch")
    if _worker_digest(Path(job["release"]), task["spec"]) != job["worker_hash"]:
        raise Refused("worker_changed")
    observation = show.get("observation") or {}
    projection = show.get("projection") or {}
    if not isinstance(observation, dict) or not isinstance(projection, dict):
        raise Refused("malformed_observation")
    evidence = (worker, show, record, observation, projection, record.get("lastFailure"))
    if (task.get("result") in ("cancelled", "canceled") or task.get("status") == "cancelled"
            or any(isinstance(obj, dict) and obj.get("closedBy") == "user" for obj in evidence)
            or dispatch.get("termination_reason") in ("cancelled", "user_closed")):
        return "cancelled"
    count = dispatch.get("failure_count")
    if type(count) is not int or count < 0:
        raise Refused("invalid_failure_count")
    attempt["failure_count"] = count
    if count >= _LIMIT or dispatch.get("status") == "circuit_broken":
        return "circuit_broken"
    if task.get("status") == "failed":
        return "task_failed"
    if task.get("status") == "completed" and dispatch.get("status") == "completed":
        if finishing and (observation.get("agentWait") or show.get("handedOnTo") or record.get("followedBy")
                          or projection.get("attention", {}).get("requiresAction")
                          or worker.get("keepOpen") or worker.get("startOptions", {}).get("keepOpen")
                          or projection.get("liveness", {}).get("verdict") != "exited"
                          or projection.get("resource", {}).get("state") != "released"
                          or observation.get("status") in ("live", "unverifiable")
                          or worker.get("helperStopError") or worker.get("helperWarning")):
            raise Refused("worker_still_in_use:" + dispatch["id"])
        return "completed"
    liveness = projection.get("liveness")
    verdict = liveness.get("verdict") if isinstance(liveness, dict) else None
    if observation.get("agentWait") or show.get("handedOnTo") or record.get("followedBy"):
        return "needs_attention"
    if (task.get("status") == dispatch.get("status") == "dispatched"
            and worker.get("state") == "ready" and verdict == "live"
            and observation.get("status") == "live"):
        return "running"
    if (dispatch.get("status") != "failed" or task.get("status") != "ready"
            or task.get("result") is not None or worker.get("state") not in ("failed", "ready")
            or dispatch.get("termination_reason") not in (None, "exited", "lost")):
        return "unsettled"
    if verdict != "exited" or observation.get("status") != "exited":
        return "exit_unconfirmed"
    action = projection.get("nextAction")
    if action is not None and (not isinstance(action, dict) or action.get("kind") not in ("none", "retry")):
        return "needs_attention"
    if len(job["attempts"]) >= _LIMIT:
        return "circuit_broken"
    if count != len(job["attempts"]):
        raise Refused("inconsistent_failure_count")
    if "effects" not in worker:
        return "effects_unknown"
    effects = (attempt["effects"], cli.effects(worker, job["workspace"]["id"]))
    for unsafe in ("external_effects", "effects_unknown"):
        if unsafe in effects:
            return unsafe
    if attempt["receipt"] == "ready" or worker.get("stage") == "input_accepted" or "accepted" in effects:
        return "interrupted" if job["replay_safe"] else "replay_unsafe"
    if (worker["state"] == "failed" and attempt.get("failed_stage") == "agent_readiness"
            and worker.get("stage") == "agent_readiness"):
        return "start_failed"
    return "needs_attention"


def _validate_target(job):
    project = Path(job["project"])
    cli.require_project(project)
    if "task" in job:
        record = lifecycle.load(Path(job["record"]), project, Path(job["release"]), job["task"])
        if (record["phase"] != "open" or job["job_id"] not in record["jobs"]
                or record["workspace"] != job["workspace"]):
            raise Refused("task_workspace_unavailable")
        lifecycle.validate(project, record)
        return
    target = job["workspace"]
    if cli.workspace(Path(job["project"]), target["selector"]) != target:
        raise Refused("workspace_changed")


def _monitor(path, job, dry_run, max_checks, interval, cause_changed_for):
    status = job["status"]
    if status in _FINAL:
        return _result(job, status)
    last = job["attempts"][-1]
    if status == "transport_unknown":
        if last.get("inspect_only"):
            observed = _classify(job)
            return _result(job, observed if observed in _FINAL else status, observed=observed)
        if last.get("request_id"):
            return _result(job, status, request_state=cli.request_state(job, last["request_id"]))
        return _result(job, status)
    for check in range(max_checks):
        if check:
            time.sleep(interval)
        status = _classify(job)
        last["observation"] = status
        if status == "running":
            continue
        if status not in ("start_failed", "interrupted"):
            break
        index = last["index"]
        if cause_changed_for is not None and cause_changed_for != last["dispatch_id"]:
            raise Refused("stale_cause_confirmation")
        # Retrying the same primary requires new evidence scoped to this attempt.
        # Changing provider/model is itself a change for an agent readiness error.
        if status == "interrupted" and not cause_changed_for:
            return _result(job, status, reason="cause_change_required")
        repeat = index == 0 and cause_changed_for and len(job["attempts"]) == 1
        first = 0 if repeat else index + 1
        if first >= len(job["routes"]):
            return _result(job, status, reason="routes_exhausted")
        _validate_target(job)
        index = cli.available(job, range(first, len(job["routes"])))
        if dry_run:
            return _result(job, status, next_route=job["routes"][index])
        latest = _classify(job)
        if latest != status:
            if latest in _FINAL:
                status = latest
                break
            raise Refused("attempt_changed")
        status = _start(path, job, index)
        cause_changed_for = None
        if status not in ("ready", "start_failed"):
            break
        last = job["attempts"][-1]
    if status in _FINAL and not dry_run:
        job["status"] = status
        _save(path, job)
    return _result(job, status)


def dispatch(*, project: Path, release: Path, routes: list[dict], spec: str,
             worktree: str, state_dir: Path, replay_safe: bool = False, dry_run: bool = True,
             max_checks: int = 0, interval: float = 2, item: int | None = None,
             preview_id: str | None = None, task: str | None = None) -> dict:
    """Preflight or submit once. Use recover() for further observations or retries."""
    job = {}
    try:
        _bounds(max_checks, interval, dry_run, 0)
        if (type(replay_safe) is not bool or not isinstance(spec, str) or "\x00" in spec
                or (item is not None and (type(item) is not int or item <= 0))):
            raise Refused("invalid_options")
        project = project.resolve(strict=True)
        cli.require_project(project)
        release = release.resolve(strict=True)
        if not release.is_dir():
            raise Refused("invalid_directory")
        path = state_dir.resolve() / "dispatch.sqlite3"
        identity = [str(project), spec]
        if task is not None:
            record_path = lifecycle.record_path(state_dir, project, task)
            identity.append(task)
        key = _digest(json.dumps(identity))
        job = {"job_id": key, "project": str(project), "release": str(release),
               "worker_hash": _worker_digest(release, spec), "spec_hash": _digest(spec),
               "routes": _routes(routes), "replay_safe": replay_safe, "item": item, "attempts": []}
        existing = _load(path, key)
        if existing:
            return _result(existing, "duplicate", previous_status=existing["status"])
        if task is None:
            job["workspace"] = cli.workspace(project, worktree)
        else:
            record = lifecycle.load(record_path, project, release, task)
            if record["phase"] != "open":
                raise Refused("task_not_open")
            lifecycle.validate(project, record)
            job.update(task=task, record=str(record_path), workspace=record["workspace"])
        index = cli.available(job, range(len(routes)))
        cli.require_project(project)
        # Bind the full proposal without making a new job identity on config changes.
        proposal = _digest(json.dumps([job, index, str(path), max_checks, interval], sort_keys=True))
        if preview_id is not None and preview_id != proposal:
            raise Refused("preview_mismatch")
        if dry_run:
            return _result(job, "dry_run", route=job["routes"][index], workspace=job["workspace"],
                           routes=job["routes"], preview_id=proposal)
        status = _start(path, job, index, spec)
        if not max_checks or status not in ("ready", "start_failed"):
            return _result(job, status)
        return _monitor(path, job, False, max_checks, interval, None)
    except Refused as exc:
        return _result(job, "blocked", reason=str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return _result(job, "blocked", reason="state_or_path_error")


def _settled(state_dir, record):
    pending = {}
    jobs = {}
    for key in record["jobs"]:
        job = _load(state_dir / "dispatch.sqlite3", key)
        if not job or any(job.get(field) != record[field] for field in ("project", "release", "task", "workspace")):
            raise Refused("unconfirmed_job:" + key)
        if job["status"] not in ("completed", "ready"):
            raise Refused("unfinished_job:" + job["status"])
        status = _classify(job, finishing=True)
        if status != "completed":
            raise Refused("unfinished_job:" + status)
        jobs[key] = {field: job[field] for field in ("run_id", "task_id", "status", "revision", "attempts")}
        for attempt in job["attempts"]:
            dispatch_id = attempt["dispatch_id"]
            if dispatch_id in pending:
                raise Refused("duplicate_dispatch")
            outcome = "completed" if attempt is job["attempts"][-1] else "failed"
            pending[dispatch_id] = (job["run_id"], job["task_id"], outcome)
    return pending, jobs


def finish(project: Path, release: Path, state_dir: Path, task: str, *,
           dry_run=True, accepted_head=None, preview_id=None) -> dict:
    """The coordinator accepts all jobs together, once, outside the checkout."""
    try:
        if type(dry_run) is not bool:
            raise Refused("invalid_options")
        cli.require_project(project)
        path = lifecycle.record_path(state_dir, project, task)
        with lifecycle.guard(path, dry_run):
            record = lifecycle.load(path, project, release, task)
            result = lifecycle.close(project, record, path, accepted_head, preview_id, dry_run,
                                     lambda rec: _settled(path.parent, rec))
            return dict(result, task=task, evidence=str(path))
    except Refused as exc:
        return dict(ok=False, status="retained", reason=str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return dict(ok=False, status="retained", reason="invalid_state_or_inventory")


def recover(*, state_dir: Path, job_id: str, dry_run: bool = True, max_checks: int = 1,
            interval: float = 2, cause_changed_for: str | None = None) -> dict:
    """Observe a stored job, optionally applying safe retries on the same Task."""
    job = {}
    try:
        _bounds(max_checks, interval, dry_run, 1)
        path = state_dir.resolve() / "dispatch.sqlite3"
        job = _load(path, job_id)
        if job is None:
            return _result({}, "blocked", reason="job_not_found")
        if "task" in job:
            record_path = lifecycle.record_path(state_dir, job["project"], job["task"])
            if str(record_path) != job["record"]:
                raise Refused("task_scope_changed")
            record = lifecycle.load(record_path, Path(job["project"]), Path(job["release"]), job["task"])
            if record["phase"] == "removed" and job_id in record["jobs"]:
                cli.require_project(Path(job["project"]))
                return _result(job, "completed", cleanup="removed")
        _validate_target(job)
        return _monitor(path, job, dry_run, max_checks, interval, cause_changed_for)
    except Refused as exc:
        return _result(job, "blocked", reason=str(exc))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return _result(job, "blocked", reason="state_or_path_error")
