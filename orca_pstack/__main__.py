"""Select one verified release per task and run its project commands."""

import argparse
from functools import partial
import importlib.util
import json
from pathlib import Path
import runpy
import sys

from . import releases
from .policy import project_root


def _parser():
    parser = argparse.ArgumentParser(prog="python -B -m orca_pstack", allow_abbrev=False)
    parser.add_argument("--home", type=Path, help="private install and job directory")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "update", "rollback", "doctor", "context", "resolve",
                 "begin", "dispatch", "recover", "finish"):
        cmd = commands.add_parser(name, allow_abbrev=False)
        cmd.add_argument("--home", type=Path, default=argparse.SUPPRESS)
        if name in ("install", "update"):
            cmd.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
        if name in ("install", "update", "rollback"):
            continue
        cmd.add_argument("--project", required=True, type=Path, help="target directory")
        if name != "recover":
            cmd.add_argument("--release", help="installed version ID from context")
        if name == "doctor":
            cmd.add_argument("--skills-dir", action="append", default=[], type=Path)
        if name in ("resolve", "dispatch"):
            cmd.add_argument("--role", required=True)
            cmd.add_argument("--seat", type=int, default=0)
            cmd.add_argument("--exclude", action="append", default=[], help="vendor, agent or model ID")
            cmd.add_argument("--author-vendor", help="required for a cross-judge")
        if name in ("begin", "dispatch", "recover", "finish"):
            cmd.add_argument("--execute", action="store_true", help="apply the operation")
        if name in ("begin", "finish"):
            cmd.add_argument("--task", required=True, help="unique coordinator task key")
        if name == "finish":
            cmd.add_argument("--accepted-head", help="full commit ID accepted for delivery")
            cmd.add_argument("--preview-id", help="reviewed finish preview, required for removal")
        if name == "dispatch":
            cmd.add_argument("--preview-id", help="require the reviewed dispatch preview")
            spec = cmd.add_mutually_exclusive_group(required=True)
            spec.add_argument("--spec")
            spec.add_argument("--spec-file", type=Path, help="UTF-8 brief, or - for stdin")
            target = cmd.add_mutually_exclusive_group()
            target.add_argument("--worktree", help="existing Orca selector, defaults to path:<root>")
            target.add_argument("--task", help="join the temporary workspace opened by begin")
            cmd.add_argument("--playbook", help="poteto-mode playbook slug")
            cmd.add_argument("--item", type=int)
            cmd.add_argument("--replay-safe", action="store_true")
        if name == "recover":
            cmd.add_argument("--job-id", required=True)
            cmd.add_argument("--cause-changed-for", help="latest Dispatch ID after fixing the cause")
    return parser


def _runtime(release: Path, args):
    # A distinct package keeps relative imports (policy, dispatch, etc.) in the snapshot.
    name = "_orca_pstack_" + release.name
    spec = importlib.util.spec_from_file_location(name, release / "orca_pstack" / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    # Use a per-invocation namespace so concurrent previews never share a binding.
    runtime = runpy.run_module(name + ".runtime")
    if getattr(args, "task", None) is not None and runtime.get("TASK_WORKSPACES") != 2:
        raise ValueError("This release lacks creation identity or finish preview checks")
    if args.command in ("dispatch", "recover") and not runtime.get("CHECKED_DISPATCH"):
        # Older snapshots own their workflow and spec but lack the launch checks.
        from .dispatch import dispatch, recover

        runtime["dispatch"] = partial(dispatch, preview_id=getattr(args, "preview_id", None))
        runtime["recover"] = recover
    return runtime["run"]


def run(args) -> dict:
    if args.command in ("install", "update", "rollback"):
        home = args.home or Path.home() / ".orca-pstack"
        if args.command == "rollback":
            root = releases.rollback(home)
        else:
            root = releases.install(args.source, home)
        return {"ok": True, "status": args.command, "release": str(root), "version": root.name}

    project = project_root(args.project)
    if project is None:
        return {"ok": True, "enabled": False, "status": "disabled"}
    home = (args.home or Path.home() / ".orca-pstack").absolute()
    state_dir = home / "jobs"
    if args.command == "recover":
        from .dispatch import job_release

        pinned = job_release(state_dir, args.job_id, project)
        root = releases.installed(home, pinned.name)
        if root.resolve() != pinned:
            raise ValueError("Recovery requires the original installation home")
    elif args.release is not None:
        root = releases.installed(home, args.release)
    else:
        root = releases.current(home)
    run_workflow = _runtime(root, args)
    result = run_workflow(args, project, root, state_dir)
    return {
        "ok": True, "enabled": True, "project": str(project),
        "release": str(root), "version": root.name, **result,
    }


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = run(args)
    except (OSError, ValueError, ImportError) as exc:
        result = {"ok": False, "status": "error", "reason": str(exc)}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
