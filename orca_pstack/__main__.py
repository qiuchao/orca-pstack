"""Select one verified release per task and run its project commands."""

import argparse
import importlib.util
import json
from pathlib import Path
import sys

from . import releases
from .policy import project_root


def _parser():
    parser = argparse.ArgumentParser(prog="python -B -m orca_pstack", allow_abbrev=False)
    parser.add_argument("--home", type=Path, help="private install and job directory")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "update", "rollback", "doctor", "context", "resolve", "dispatch", "recover"):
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
        if name in ("dispatch", "recover"):
            cmd.add_argument("--execute", action="store_true", help="allow a start or retry")
        if name == "dispatch":
            spec = cmd.add_mutually_exclusive_group(required=True)
            spec.add_argument("--spec")
            spec.add_argument("--spec-file", type=Path, help="UTF-8 brief, or - for stdin")
            cmd.add_argument("--worktree", help="existing Orca selector, defaults to path:<root>")
            cmd.add_argument("--playbook", help="poteto-mode playbook slug")
            cmd.add_argument("--item", type=int)
            cmd.add_argument("--replay-safe", action="store_true")
        if name == "recover":
            cmd.add_argument("--job-id", required=True)
            cmd.add_argument("--cause-changed-for", help="latest Dispatch ID after fixing the cause")
    return parser


def _runtime(release: Path):
    # A distinct package keeps relative imports (policy, dispatch, etc.) in the snapshot.
    name = "_orca_pstack_" + release.name
    spec = importlib.util.spec_from_file_location(name, release / "orca_pstack" / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    return importlib.import_module(name + ".runtime")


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
    result = _runtime(root).run(args, project, root, state_dir)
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
