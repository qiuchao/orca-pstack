"""Coordinator-owned temporary Orca workspaces."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

from . import _dispatch_cli as cli
from ._dispatch_cli import Refused
from .releases import LockTimeout, _locked, _mode


def record_path(state_dir, project, task):
    if not isinstance(task, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", task):
        raise Refused("invalid_task_key")
    key = sha256(json.dumps([str(project), task]).encode()).hexdigest()
    return state_dir.resolve() / f"task-{key}.json"


@contextmanager
def guard(path, dry_run):
    if dry_run:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with _locked(path.parent, path.stem + ".lock"):
            yield
    except LockTimeout as exc:
        raise Refused("task_lock_timeout") from exc


def save(path, record):
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".task-") as temp:
        staged = Path(temp) / "record.json"
        with staged.open("wb") as stream:
            stream.write(json.dumps(record).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)


def load(path, project, release, task):
    if path.resolve() != path:
        raise Refused("redirected_task_record")
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        raise Refused("no_creation_record") from None
    if (not isinstance(record, dict) or not isinstance(record.get("jobs"), list)
            or not isinstance(record.get("phase"), str)):
        raise Refused("invalid_task_record")
    if (record.get("project"), record.get("release"), record.get("task")) != (
            str(project), str(release), task):
        raise Refused("task_scope_changed")
    return record


def _git(root, *args, stdin=None):
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
            cwd=root, capture_output=True, timeout=30, input=stdin,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("git_unavailable") from None
    if proc.returncode or proc.stderr:
        raise Refused("git_check_failed:" + args[0])
    return proc.stdout.decode("utf-8").rstrip("\n")


def _worktrees(project):
    raw = _git(project, "worktree", "list", "--porcelain", "-z")
    if not raw.endswith("\0\0"):
        raise Refused("invalid_git_inventory")
    rows = []
    for block in raw[:-2].split("\0\0"):
        row = {}
        for field in block.split("\0"):
            key, _, value = field.partition(" ")
            row[key] = value
        if not Path(row.get("worktree", "")).is_absolute():
            raise Refused("invalid_git_inventory")
        rows.append(row)
    return rows


def _local(project):
    status = cli._read(project, "status")
    runtime = cli._object(status, "runtime")
    caller = cli._object(status, "caller")
    if (cli._object(status, "target").get("kind") != "local" or runtime.get("reachable") is not True
            or "worktree.remove-branch-policy.v1" not in runtime.get("capabilities", [])):
        raise Refused("local_branch_retention_unconfirmed")
    if caller.get("live") is not True or not caller.get("orcaSessionId"):
        raise Refused("coordinator_unconfirmed")
    return caller["orcaSessionId"]


def _identity(tree):
    instance = tree.get("instanceId")
    key = f"wt2:local:{instance}"
    selector = "identity:" + key
    if (not instance or tree["identity"].get("instanceId") != instance
            or tree["identity"].get("key") != key or tree.get("hostId") != "local"
            or tree["identity"].get("executionHostId") != "local"
            or ("address" in tree and tree["address"].get("worktree") != selector)
            or tree.get("isArchived") is not False or tree.get("isBare") is not False
            or not tree.get("repoId") or tree.get("taskFolderMembers")
            or not Path(tree["path"]).is_absolute() or tree["id"] != tree["repoId"] + "::" + tree["path"]):
        raise Refused("workspace_identity_unconfirmed")
    return dict(id=tree["id"], selector=selector, path=tree["path"], repo=tree["repoId"])


def _creation(tree, record):
    target = _identity(tree)
    provenance = cli._object(tree, "cliProvenance")
    if (not re.fullmatch("pstack-[0-9a-f]{20}", record["name"])
            or provenance.get("kind") != "created-by-cli" or target["repo"] != record["source"]["repo"]
            or tree.get("baseRef") != record["base"] or tree.get("displayName") != record["name"]
            or tree.get("branch") != "refs/heads/" + record["name"]
            or tree.get("isMainWorktree") is not False):
        raise Refused("creation_mismatch")
    return dict(target, branch=tree["branch"], created=tree["createdAt"], owner=tree.get("botOwner"),
                provenance=provenance, status=tree.get("workspaceStatus"))


def _file_id(path):
    info = path.stat()
    if not info.st_ino:
        raise Refused("filesystem_identity_unknown")
    return [info.st_dev, info.st_ino]


def _source(project, selector):
    tree = cli.worktree(project, selector)
    source = _identity(tree)
    root, common, head = _git(project, "rev-parse", "--path-format=absolute", "--show-toplevel",
                              "--git-common-dir", "HEAD").splitlines()
    if Path(source["path"]) != project or Path(root) != project or head != tree["head"]:
        raise Refused("project_identity_changed")
    return dict(source, common=str(Path(common).resolve(strict=True)), repo_id=_file_id(Path(common)),
                caller=_local(project)), head


def check_source(project, record):
    source = record["source"]
    if _source(project, source["selector"])[0] != source:
        raise Refused("project_or_coordinator_changed")


def _checkout(project, record, tree):
    target = _creation(tree, record)
    path = Path(target["path"])
    branch = target["branch"]
    if (target != record["creation"] or project.is_relative_to(path) or path.resolve(strict=True) != path
            or tree.get("isPinned") is not False or tree.get("isUnread") is not False
            or tree.get("comment") or tree.get("childWorktreeIds") != [] or tree.get("parentWorktreeId")
            or any(value for key, value in tree.items() if key.startswith("linked"))
            or tree.get("workspaceLineage") or tree.get("orchestrationProvenance")):
        raise Refused("workspace_changed_or_claimed")
    rows = _worktrees(project)
    matches = [row for row in rows if Path(row["worktree"]).resolve() == path or row.get("branch") == branch]
    if len(matches) != 1 or matches[0] is rows[0]:
        raise Refused("main_or_shared_worktree")
    row = matches[0]
    if "locked" in row or "prunable" in row:
        raise Refused("locked_or_prunable_worktree")
    root, common, admin, head = _git(path, "rev-parse", "--path-format=absolute", "--show-toplevel",
                                    "--git-common-dir", "--git-dir", "HEAD").splitlines()
    if (Path(row["worktree"]) != path or row.get("branch") != branch or row.get("HEAD") != head
            or Path(root) != path or Path(common).resolve(strict=True) != Path(record["source"]["common"])
            or Path(admin).resolve(strict=True).parent != Path(common) / "worktrees"
            or not stat.S_ISREG(_mode(path / ".git"))
            or Path((Path(admin) / "gitdir").read_text(encoding="utf-8").strip()) != path / ".git"
            or tree.get("head") != head or _git(path, "symbolic-ref", "HEAD") != branch):
        raise Refused("git_identity_changed")
    return dict(target, admin=admin, directory_id=_file_id(path), admin_id=_file_id(Path(admin)),
                gitfile_id=_file_id(path / ".git")), head


def validate(project, record):
    if "gitfile_id" not in record.get("workspace", {}):
        raise Refused("missing_creation_identity")
    check_source(project, record)
    target = record["workspace"]
    actual, head = _checkout(project, record, cli.worktree(project, target["selector"]))
    if actual != target:
        raise Refused("workspace_changed")
    return head


def begin(project, release, state_dir, task, *, dry_run=True):
    """Reserve before creating. Never adopt an existing checkout based on its name."""
    try:
        if type(dry_run) is not bool:
            raise Refused("invalid_options")
        cli.require_project(project)
        path = record_path(state_dir, project, task)
        with guard(path, dry_run):
            if not path.exists():
                source, base = _source(project, f"path:{project}")
                if dry_run:
                    return dict(ok=True, status="dry_run", task=task, source=source, base=base)
                name = "pstack-" + secrets.token_hex(10)
                record = dict(task=task, project=str(project), release=str(release), source=source,
                              name=name, base=base, phase="creating", jobs=[])
                save(path, record)
                receipt = cli._read(project, "worktree", "create", "--repo", "id:" + source["repo"],
                                    "--no-parent", "--setup", "skip", "--base-branch", base,
                                    "--branch", name, "--name", name)
                tree = cli._object(receipt, "worktree")
                record["creation"] = _creation(tree, record)
                # Persist the checkout and admin identities with the creation receipt.
                # A restart may verify this evidence but cannot supply missing IDs.
                workspace, head = _checkout(project, record, tree)
                if head != base:
                    raise Refused("unexpected_base")
                record.update(phase="created", workspace=workspace)
                save(path, record)
            record = load(path, project, release, task)
            if record["phase"] == "created" and not dry_run:
                if validate(project, record) != record["base"]:
                    raise Refused("unexpected_base")
                try:
                    shell = _initial_shell(project, record["workspace"])
                except Refused:
                    # A missing fingerprint disallows any live terminal at finish.
                    shell = None
                record.update(phase="open", shell=shell)
                save(path, record)
            if record["phase"] != "open":
                raise Refused("task_" + record["phase"])
            head = validate(project, record)
            return dict(ok=True, status="open", task=task, workspace=record["workspace"], head=head,
                        evidence=str(path))
    except Refused as exc:
        return dict(ok=False, status="blocked", reason=str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return dict(ok=False, status="blocked", reason="invalid_task_state_or_path")


def _inventory(project, command, key, *args):
    result = cli._read(project, *command, *args)
    scope = cli._object(result, "hostScope")
    if ("local" not in scope["hostIds"] or "local" in scope.get("omittedHostIds", [])
            or result.get("truncated") is not False):
        raise Refused("incomplete_" + key)
    rows = cli._rows(result, key)
    if result.get("totalCount", len(rows)) != len(rows):
        raise Refused("incomplete_" + key)
    return rows


def _initial_shell(project, target, *, record=None):
    # Orca creates a first shell even with --setup skip. Recognize only an
    # untouched prompt, and pin the original terminal incarnation and output.
    rows = _inventory(project, ("terminal", "list"), "terminals", "--worktree", target["selector"])
    if not rows:
        return None
    term = rows[0]
    if record is not None and (not record["shell"] or term.get("handle") != record["shell"]["handle"]
                               or term.get("incarnationId") != record["shell"]["incarnation"]):
        raise Refused("terminal_in_use")
    if (len(rows) != 1 or term.get("worktreeId") != target["id"] or term.get("branch") != target["branch"]
            or term.get("executionHostId") != "local" or term.get("verdict") != "live"
            or not term.get("incarnationId") or term.get("orphaned") is not False
            or term.get("title") != Path(target["path"]).name or term.get("agentWait")
            or not 0 <= term["lastOutputAt"] - target["created"] <= 10000):
        raise Refused("terminal_in_use")
    screen = cli._object(cli._read(project, "terminal", "read", "--terminal", term["handle"], "--screen"),
                         "terminal")
    tail = screen.get("tail")
    if (screen.get("handle") != term["handle"] or screen.get("source") != "screen"
            or screen.get("status") != "running" or screen.get("draft") or screen.get("limited") is not False
            or screen.get("truncated") is not False or screen.get("latestCursor") != "0"
            or not isinstance(tail, list) or len(tail) != 1 or not tail[0].endswith((">", "$", "%", "#"))
            or Path(target["path"]).name not in tail[0] or tail[0] != term["preview"]):
        raise Refused("terminal_activity")
    return dict(handle=term["handle"], incarnation=term["incarnationId"], output=term["lastOutputAt"],
                prompt=sha256(tail[0].encode()).hexdigest())


def _visible(project, target):
    rows = _inventory(project, ("worktree", "ps"), "worktrees", "--limit", "10000")
    return [row for row in rows if row.get("worktreeId") == target["id"]
            or row.get("identity", {}).get("key") == target["selector"][9:]
            or Path(row["path"]).resolve().is_relative_to(Path(target["path"]))
            or (row.get("repoId") == target["repo"] and row.get("branch") == target["branch"])]


def _idle(project, record):
    target = record["workspace"]
    rows = _visible(project, target)
    if len(rows) != 1:
        raise Refused("workspace_hidden_or_shared")
    row = rows[0]
    if (row.get("workspaceKind") != "git" or row.get("hostId") != "local"
            or row.get("worktreeId") != target["id"] or row.get("path") != target["path"]
            or row.get("repoId") != target["repo"] or row.get("branch") != target["branch"]
            or row.get("address", {}).get("worktree") != target["selector"]
            or row.get("cliCreated") is not True or row.get("isMainWorktree") is not False
            or row.get("defaultBranch") is not False or row.get("isPinned") is not False
            or row.get("isActive") is not False or row.get("unread") is not False
            or row.get("agents") != [] or row.get("childWorktreeIds") != []
            or row.get("unverifiableTerminalCount") != 0):
        raise Refused("workspace_in_use_or_claimed")
    if _inventory(project, ("agent", "list"), "agents", "--worktree", target["selector"]):
        raise Refused("agent_in_use")
    shell = _initial_shell(project, target, record=record)
    if (shell and shell != record["shell"] or row.get("liveTerminalCount") != int(bool(shell))
            or row.get("hasAttachedPty") is not bool(shell)
            or row.get("terminalVerdict") != ("live" if shell else "none")
            or row.get("status") != ("active" if shell else "inactive")):
        raise Refused("terminal_in_use")


def _check_disk(root, tracked):
    # Git can omit a nested .git directory or gitfile even with --ignored.
    # Compare the actual files with the index after the last status call.
    directories = [root]
    try:
        while directories:
            directory = directories.pop()
            if not stat.S_ISDIR(_mode(directory)) or directory.resolve(strict=True) != directory:
                raise Refused("redirected_directory")
            for entry in directory.iterdir():
                mode = _mode(entry)
                if entry.name.casefold() == ".git":
                    if directory != root or not stat.S_ISREG(mode):
                        raise Refused("nested_repository")
                elif stat.S_ISDIR(mode):
                    directories.append(entry)
                elif not stat.S_ISREG(mode) or entry not in tracked:
                    raise Refused("unexpected_disk_entry")
                else:
                    tracked.remove(entry)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Refused("workspace_scan_failed") from exc
    if tracked:
        raise Refused("missing_tracked_files")


def _clean(record, head, *, final=False):
    target = record["workspace"]
    root = Path(target["path"])
    if head != record["accepted_head"] or _git(root, "rev-parse", target["branch"]) != head:
        raise Refused("unaccepted_commit")
    if Path.cwd().resolve().is_relative_to(root) or Path(record["release"]).is_relative_to(root):
        raise Refused("caller_inside_workspace")
    admin = Path(target["admin"])
    # These refs and their logs disappear with the linked checkout. Even a
    # ref pointing at the base can have an otherwise unreachable prior tip.
    if (not _absent(admin / "reftable") or not _absent(admin / "logs" / "refs")
            or (not _absent(admin / "refs") and any((admin / "refs").iterdir()))):
        raise Refused("private_worktree_refs_or_logs")
    if any(entry.name.endswith(".lock") or entry.name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START", "rebase-merge", "rebase-apply",
            "sequencer", "locked") for entry in admin.iterdir()):
        raise Refused("git_operation_in_progress")
    tracked = set()
    for line in _git(root, "ls-files", "-v", "--stage", "-z").split("\0"):
        if line.startswith("H 160000 "):
            raise Refused("submodule_checkout")
        if line and not line.startswith("H "):
            raise Refused("hidden_index_changes")
        if line:
            tracked.add(root / line.partition("\t")[2])
    commits = _git(root, "reflog", "show", "--format=%H", "HEAD")
    if _git(root, "rev-list", "--stdin", "--not", "--branches", "--tags", "--remotes",
            "--max-count=1", stdin=commits.encode()):
        raise Refused("unreferenced_commit")
    changes = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching",
                   "--ignore-submodules=none")
    if changes:
        raise Refused({"!!": "ignored_files", "??": "untracked_files"}.get(changes[:2], "uncommitted_changes"))
    if final and validate(Path(record["project"]), record) != head:
        raise Refused("delivery_changed")
    _check_disk(root, tracked)


def _workers(project, run=None):
    args = ["orchestration", "worker-list", "--full", "--limit", "100"]
    if run:
        args += ["--run", run]
    cursors = set()
    count = 0
    cursor = None
    while True:
        result = cli._read(project, *args, *(["--cursor", cursor] if cursor else []))
        scope = result["scope"]
        if not run and scope["source"] == "bound":
            # A Bot often sees just its Run. Ask for every local Run explicitly.
            runs = cli._read(project, "orchestration", "run-list", "--limit", "100")
            ids = [row["id"] for row in cli._rows(runs, "runs")]
            if runs.get("nextCursor") or scope.get("run") not in ids:
                raise Refused("incomplete_run_inventory")
            for run_id in ids:
                yield from _workers(project, run_id)
            return
        if scope.get("source") != ("flag" if run else "all") or scope.get("run") != run:
            raise Refused("incomplete_worker_scope")
        page = result["page"]
        rows = cli._rows(result, "workers")
        count += len(rows)
        yield from rows
        cursor = page.get("nextCursor")
        if page.get("hasMore") is False and not cursor and count == page["total"]:
            return
        if not cursor or cursor in cursors or page.get("hasMore") is not True:
            raise Refused("incomplete_worker_inventory")
        cursors.add(cursor)


def check_workers(project, target, pending):
    for row in _workers(project):
        projection = row["projection"]
        resource = row.get("resource") or {}
        if target["id"] not in (projection["workspace"]["id"], resource.get("worktreeId")):
            continue
        dispatch = row["dispatchId"]
        if dispatch not in pending:
            raise Refused("shared_workspace:" + dispatch)
        run, task, status = pending.pop(dispatch)
        if ((row["runId"], row["taskId"], row["dispatchStatus"]) != (run, task, status)
                or (projection["runId"], projection["taskId"], projection["dispatchId"]) != (run, task, dispatch)
                or projection["host"].get("kind") != "local" or projection["host"].get("id") != "local"
                or projection["workspace"]["id"] != target["id"] or row.get("coordinatedFrom")
                or projection["liveness"].get("verdict") != "exited" or projection["nextAction"]["kind"] != "none"
                or row.get("terminalState") != "released" or resource.get("worktreeId") != target["id"]
                or resource.get("ownerDispatchId") != dispatch or resource.get("releaseState") != "released"
                or resource.get("ownershipState") != "released" or resource.get("retainedReason")
                or resource.get("releaseError") or projection["resource"].get("state") != "released"):
            raise Refused("worker_exit_or_release_unconfirmed:" + dispatch)
    if pending:
        raise Refused("missing_worker:" + next(iter(pending)))


def _absent(path):
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return True
    return False


def _postcheck(project, record):
    target = record["workspace"]
    path = Path(target["path"])
    checks = dict(orca=None, git=None, disk=None, branch_preserved=None)
    try:
        checks["disk"] = _absent(path)
    except OSError:
        pass
    try:
        checks["git"] = (all(Path(row["worktree"]) != path for row in _worktrees(project))
                         and _absent(target["admin"]))
        checks["branch_preserved"] = _git(project, "rev-parse", target["branch"]) == record["accepted_head"]
    except (OSError, Refused):
        pass
    try:
        try:
            cli.worktree(project, target["selector"])
        except Refused as exc:
            if str(exc) != "selector_not_found":
                raise
            checks["orca"] = not _visible(project, target)
        else:
            checks["orca"] = False
    except (OSError, Refused):
        pass
    return checks


def _review(project, record, path, head, inspect_jobs):
    pending, jobs = inspect_jobs(record)
    check_workers(project, record["workspace"], pending)
    _idle(project, record)
    scope = [str(path), record["project"], record["release"], record["task"], record["source"],
             record["workspace"], head, record["jobs"], jobs]
    return sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest(), jobs


def close(project, record, path, accepted_head, preview_id, dry_run, inspect_jobs):
    phase = record["phase"]
    if phase not in ("open", "removing", "removed"):
        raise Refused("task_" + phase)
    if phase == "removed":
        return dict(ok=True, status="removed", checks=record["checks"])
    target = record["workspace"]
    if path.is_relative_to(Path(target["path"])):
        raise Refused("state_inside_workspace")
    checks = None
    if phase == "removing":
        check_source(project, record)
        checks = _postcheck(project, record)
        if checks == dict(orca=False, git=False, disk=False, branch_preserved=True):
            checks = None
    if checks is None:
        head = validate(project, record)
        if not dry_run and accepted_head != head:
            raise Refused("accepted_head_required_or_changed")
        if phase == "removing" and record["accepted_head"] != head:
            raise Refused("delivery_changed")
        record["accepted_head"] = accepted_head or head
        _clean(record, head)
        proposal, jobs = _review(project, record, path, head, inspect_jobs)
        if dry_run:
            return dict(ok=True, status="dry_run", head=head, jobs=record["jobs"], workspace=target,
                        job_details=jobs, preview_id=proposal)
        if proposal != preview_id:
            raise Refused("finish_preview_mismatch")
        record.update(phase="removing", accepted_preview=proposal)
        save(path, record)
        # A crash after the reservation is recoverable from the exact identity.
        if _review(project, record, path, head, inspect_jobs)[0] != proposal:
            raise Refused("finish_preview_mismatch")
        _clean(record, validate(project, record), final=True)
        try:
            cli._read(project, "worktree", "rm", "--worktree", target["selector"])
        except Refused as exc:
            record["rm_error"] = str(exc)
        checks = _postcheck(project, record)
    if not all(checks.values()):
        record["checks"] = checks
        if not dry_run:
            save(path, record)
        return dict(ok=False, status="unconfirmed", checks=checks,
                    reason=record.get("rm_error", "partial_or_pending_removal"))
    if not dry_run:
        record.update(phase="removed", checks=checks)
        save(path, record)
    return dict(ok=True, status="removed", checks=checks)
