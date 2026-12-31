"""Project commands executed from the task's verified release."""

from pathlib import Path
import re
import sys

from .dispatch import dispatch, finish, recover
from .lifecycle import begin
from .policy import project_root, routes, seat_counts


CHECKED_DISPATCH = True
TASK_WORKSPACES = 2
_WORKFLOWS = {
    "feature, refactoring": "poteto-mode/playbooks/feature.md",
    "bug-fix": "poteto-mode/playbooks/bug-fix.md",
    "perf-issue": "poteto-mode/playbooks/perf-issue.md",
    "hillclimb": "poteto-mode/playbooks/hillclimb.md",
    "judgment and prose": "poteto-mode/SKILL.md",
    "arena runners": "arena/SKILL.md",
    "arena cross-judge pool": "arena/SKILL.md",
    "swarm workers": "swarm/SKILL.md",
    "interrogate reviewers": "interrogate/SKILL.md",
}


def _context(project, release):
    package = release / "upstream" / "pstack"
    mode = package / "skills" / "poteto-mode"
    paths = {
        "adapter": release / "adapters" / "orca" / "runtime.md",
        "poteto_mode": mode / "SKILL.md",
        "worker": mode / "worker.md",
        "agent": package / "agents" / "poteto-agent.md",
    }
    for path in paths.values():
        if not path.is_file():
            raise ValueError(f"Missing workflow file: {path}")
    rules = []
    for path in (project / "AGENTS.md", project / ".pstack" / "rules.md"):
        if path.is_file():
            if path.resolve() != path:
                raise ValueError(f"Project rule redirects outside its location: {path}")
            rules.append(str(path))
    return {**{name: str(path) for name, path in paths.items()}, "rules": rules}


def _doctor(project, release, extra_dirs):
    roles = seat_counts(release, project)
    skills = release / "upstream" / "pstack" / "skills"
    directories = [project / name / "skills" for name in (".agents", ".claude", ".codex", ".cursor")]
    conflicts = set()
    for directory in [*directories, *extra_dirs]:
        if directory.is_dir():
            for entry in directory.iterdir():
                if (skills / entry.name / "SKILL.md").is_file() and (entry / "SKILL.md").is_file():
                    conflicts.add(str(entry.absolute()))
    return {"roles": roles, "discovery_conflicts": sorted(conflicts)}


def _kickoff(args, project, release, context):
    skills = release / "upstream" / "pstack" / "skills"
    workflow = skills / _WORKFLOWS[args.role]
    if args.playbook is not None:
        if not re.fullmatch("[a-z0-9-]+", args.playbook):
            raise ValueError("Expected a playbook slug")
        workflow = skills / "poteto-mode" / "playbooks" / (args.playbook + ".md")
    if not workflow.is_file():
        raise ValueError(f"Missing workflow: {workflow}")
    if args.spec_file == Path("-"):
        brief = sys.stdin.buffer.read().decode("utf-8-sig")
    elif args.spec_file:
        brief = args.spec_file.read_text(encoding="utf-8-sig")
    else:
        brief = args.spec
    if not brief.strip():
        raise ValueError("Expected a task brief")
    instructions = [
        f"Read {context['worker']} before anything else.",
        f"Read the Orca adapter at {context['adapter']}.",
        f"Read poteto-mode at {context['poteto_mode']}.",
        *(f"Read project rules at {path}." for path in context["rules"]),
        ("Work only in the temporary Orca checkout where you started. The coordinator owns teardown."
         if args.task else f"Work in {project}. Follow applicable local rules for every edited path."),
        f"Role {args.role}, seat {args.seat}. Follow {workflow}.",
    ]
    if args.role not in ("interrogate reviewers", "swarm workers"):
        instructions.append(f"Use the delegate instructions at {context['agent']}.")
    instructions.extend([
        "Use the model and effort selected by Orca for this attempt. Stay within the authorized scope.",
        "Report changed paths, checks, exit codes, evidence and remaining gaps to the coordinator.",
        "", brief,
    ])
    return "\n".join(instructions)


def run(args, project: Path, release: Path, state_dir: Path) -> dict:
    if project_root(project) != project:
        raise ValueError("Project opt-in changed")
    if args.command == "begin":
        return begin(project, release, state_dir, args.task, dry_run=not args.execute)
    if args.command == "finish":
        return finish(project, release, state_dir, args.task, dry_run=not args.execute,
                      accepted_head=args.accepted_head, preview_id=args.preview_id)
    if args.command == "recover":
        return recover(state_dir=state_dir, job_id=args.job_id, dry_run=not args.execute,
                       cause_changed_for=args.cause_changed_for)
    context = _context(project, release)
    if args.command == "context":
        return context
    if args.command == "doctor":
        return {**context, **_doctor(project, release, args.skills_dir)}

    excluded = tuple(args.exclude)
    if args.author_vendor is not None:
        excluded += (args.author_vendor,)
    elif args.role == "arena cross-judge pool":
        raise ValueError("Cross-judge selection requires --author-vendor")
    candidates = routes(release, project, args.role, args.seat, excluded)
    if args.command == "resolve":
        return {"role": args.role, "seat": args.seat, "routes": candidates}
    spec = _kickoff(args, project, release, context)
    return dispatch(project=project, release=release, routes=candidates, spec=spec, task=args.task,
                    worktree=args.worktree or f"path:{project}", state_dir=state_dir,
                    replay_safe=args.replay_safe, dry_run=not args.execute, item=args.item,
                    preview_id=args.preview_id)
