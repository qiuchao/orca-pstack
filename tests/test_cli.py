"""Run the Bot entry against private installations and simulated Orca receipts."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from orca_pstack import __main__ as cli
from test_dispatch import Orca, ROUTES, flag


ROOT = Path(__file__).resolve().parents[1]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class BotCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = ROOT / ".harness" / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name).resolve()
        cls.home = cls.base / "private home"
        cls.command = [sys.executable, "-B", "-m", "orca_pstack", "--home", str(cls.home)]
        install = subprocess.run([*cls.command, "install"], cwd=ROOT, capture_output=True, check=True)
        cls.original = Path(json.loads(install.stdout)["release"])

    def setUp(self):
        self.project = self.base / self._testMethodName
        (self.project / ".git").mkdir(parents=True)
        self.marker = self.project / ".pstack" / "project.json"
        self.models = self.project / ".pstack" / "models.json"
        write(self.marker, {"enabled": True})
        write(self.models, {"roles": {"bug-fix": {"primary": ROUTES[0], "fallbacks": ROUTES[1:]}}})
        self.orca = Orca(self.project)

    def invoke(self, command, *options, rc=0, project=None):
        argv = [command, "--home", self.home, "--project", project or self.project, *options]
        with patch("subprocess.run", self.orca.run), redirect_stdout(io.StringIO()) as output:
            status = cli.main(list(map(str, argv)))
        result = json.loads(output.getvalue())
        self.assertEqual(status, rc, result)
        return result

    def test_disabled_targets_stop_before_release_spec_state_and_orca(self):
        child = self.project / "nested"
        child.mkdir()
        (child / ".git").write_text("gitdir: ../.git/worktrees/nested\n")
        write(self.marker, {"enabled": False})
        self.models.write_text("{")
        with patch.object(cli.releases, "current", side_effect=AssertionError), \
             patch.object(cli.releases, "installed", side_effect=AssertionError), \
             patch("orca_pstack.dispatch.job_release", side_effect=AssertionError):
            for target in (child, self.project):
                for cmd in (("context",), ("doctor",), ("resolve", "--role", "bug-fix"),
                            ("dispatch", "--role", "bug-fix", "--spec-file", "missing", "--execute"),
                            ("recover", "--job-id", "missing", "--execute")):
                    with self.subTest(target=target, command=cmd):
                        self.assertFalse(self.invoke(*cmd, project=target)["enabled"])
        self.assertEqual(self.orca.calls, [])

    def test_switch_project_worktree_and_check_skill_discovery(self):
        nested = self.project / "nested worktree"
        (nested / "src").mkdir(parents=True)
        (nested / ".git").write_text("gitdir: ../.git/worktrees/nested\n")
        self.assertFalse(self.invoke("context", project=nested / "src")["enabled"])
        write(nested / ".pstack/project.json", {"enabled": True})
        rules = nested / "AGENTS.md"
        rules.write_text("Only inspect the requested paths.")
        context = self.invoke("context", project=nested / "src")
        self.assertEqual(context["project"], str(nested))
        self.assertEqual(context["rules"], [str(rules)])
        for name in ("worker", "adapter", "poteto_mode", "agent"):
            self.assertTrue(Path(context[name]).is_relative_to(self.original))
        args = ("resolve", "--role", "bug-fix")
        self.assertEqual(self.invoke(*args)["routes"], ROUTES)
        self.assertNotEqual(self.invoke(*args, project=nested)["routes"], ROUTES)
        for directory in (nested / ".agents/skills", self.base / "user skills"):
            skill = directory / "poteto-mode/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("old")
        report = self.invoke("doctor", "--skills-dir", directory, project=nested)
        self.assertEqual(len(report["discovery_conflicts"]), 2)
        self.assertEqual(len(report["roles"]), 9)
        self.assertEqual(report["roles"]["arena runners"], 3)
        self.assertEqual(self.orca.calls, [])

    def test_preview_and_authorized_start(self):
        brief = self.project / "task.txt"
        brief.write_text("Check the report. 只读。", encoding="utf-8")
        rules = self.project / ".pstack/rules.md"
        rules.write_text("Read only.")
        args = ("dispatch", "--role", "bug-fix", "--spec-file", brief, "--item", 4)
        with patch.object(cli.releases, "current", wraps=cli.releases.current) as current:
            plan = self.invoke(*args)
            current.assert_called_once_with(self.home)
        self.assertEqual(plan["status"], "dry_run")
        self.assertEqual(self.orca.calls, ["show", "installed", "models"])
        self.assertEqual(plan["route"], ROUTES[0])
        start = self.invoke(*args, "--execute", "--release", plan["version"])
        self.assertEqual(start["status"], "ready")
        self.assertEqual(plan["job_id"], start["job_id"])
        self.assertEqual(flag(self.orca.starts[0], "--item"), "4")
        context = self.invoke("context")
        self.assertEqual(self.orca.spec.splitlines()[0], f"Read {context['worker']} before anything else.")
        for text in (context["adapter"], context["poteto_mode"], str(rules), "bug-fix.md", "只读。"):
            self.assertIn(text, self.orca.spec)
        self.assertEqual(self.invoke(*args, "--execute", rc=1)["status"], "duplicate")
        self.assertEqual(len(self.orca.starts), 1)

    def test_disable_during_model_lookup_blocks_initial_start_and_recovery(self):
        self.orca.outcomes = ["failed", "ready"]

        def disable(command, result):
            if command == "models":
                write(self.marker, {"enabled": False})

        args = ("dispatch", "--role", "bug-fix", "--spec", "verify", "--execute")
        self.orca.change = disable
        blocked = self.invoke(*args, rc=1)
        self.assertEqual(self.orca.starts, [])
        self.assertEqual(blocked["attempts"], [])
        write(self.marker, {"enabled": True})
        self.orca.change = lambda *args: None
        started = self.invoke(*args, rc=1)
        self.assertEqual(started["status"], "start_failed")
        self.orca.change = disable
        retry = ("recover", "--job-id", started["job_id"], "--execute")
        self.assertEqual(len(self.invoke(*retry, rc=1)["attempts"]), 1)
        self.assertEqual(len(self.orca.starts), 1)
        write(self.marker, {"enabled": True})
        self.orca.change = lambda *args: None
        self.assertEqual(self.invoke(*retry)["route"], ROUTES[1])

    def test_execution_checks_the_previewed_routes(self):
        args = ("dispatch", "--role", "bug-fix", "--spec", "review")
        write(self.models, {"roles": {"bug-fix": {"primary": ROUTES[0], "fallbacks": []}}})
        preview = self.invoke(*args)
        write(self.models, {"roles": {"bug-fix": {"primary": ROUTES[1], "fallbacks": []}}})
        current = self.invoke(*args)
        self.assertEqual(current["job_id"], preview["job_id"])
        self.assertNotEqual(current.get("preview_id"), preview.get("preview_id"))
        rejected = self.invoke(*args, "--execute", "--preview-id", preview["preview_id"], rc=1)
        self.assertEqual(rejected["reason"], "preview_mismatch")
        self.assertEqual(self.orca.starts, [])
        receipt = self.invoke(*args, "--execute", "--preview-id", current["preview_id"])
        self.assertEqual(receipt["route"], ROUTES[1])
        self.assertEqual(len(self.orca.starts), 1)

    def test_previous_runtime_uses_checked_starts_after_upgrade(self):
        source = self.base / "older source"
        shutil.copytree(self.original, source)
        module = source / "orca_pstack/runtime.py"
        module.write_text('''from .dispatch import dispatch, recover
from .policy import routes

def run(args, project, release, state_dir):
    if args.command == "recover":
        return recover(state_dir=state_dir, job_id=args.job_id, dry_run=not args.execute)
    worker = release / "upstream/pstack/skills/poteto-mode/worker.md"
    return dispatch(project=project, release=release, state_dir=state_dir, worktree="current",
                    spec=f"Read {worker} before anything else.\\nOlder brief",
                    routes=routes(release, project, args.role), dry_run=not args.execute)
''', encoding="utf-8")
        # The original API has no preview parameter or launch-time opt-in check.
        (source / "orca_pstack/dispatch.py").write_text('''def dispatch(**kwargs):
    raise AssertionError("unchecked dispatch")

def recover(**kwargs):
    raise AssertionError("unchecked recovery")
''', encoding="utf-8")
        older = cli.releases.install(source, self.home)
        cli.releases.rollback(self.home)
        args = ("dispatch", "--release", older.name, "--role", "bug-fix", "--spec", "inspect")
        preview = self.invoke(*args)
        self.orca.outcomes = ["failed", "ready"]
        self.invoke(*args, "--execute", "--preview-id", "stale", rc=1)
        self.assertFalse(self.orca.starts)
        job = self.invoke(*args, "--execute", "--preview-id", preview["preview_id"], rc=1)
        self.assertTrue(self.orca.spec.endswith("Older brief"))
        self.orca.change = lambda cmd, row: write(self.marker, {"enabled": False}) if cmd == "models" else None
        recovery = ("recover", "--job-id", job["job_id"], "--execute")
        self.assertEqual(self.invoke(*recovery, rc=1)["status"], "blocked")
        self.assertEqual(len(self.orca.starts), 1)
        self.orca.change = lambda *args: None
        write(self.marker, {"enabled": True})
        retry = self.invoke(*recovery)
        self.assertEqual(retry["version"], older.name)
        self.assertEqual(retry["route"], ROUTES[1])

    def test_exclude_author_and_fail_closed(self):
        args = ("resolve", "--role", "arena cross-judge pool")
        self.assertIn("--author-vendor", self.invoke(*args, rc=1)["reason"])
        result = self.invoke(*args, "--author-vendor", "openai", "--exclude", "google")
        self.assertEqual([r["vendor"] for r in result["routes"]], ["anthropic"])
        self.invoke("context", "--release", "../bad", rc=1)
        self.invoke("dispatch", "--role", "bug-fix", "--spec", "test", "--playbook", "../bad", rc=1)
        self.assertEqual(self.orca.calls, [])

    def test_cancelled_and_unknown_never_restart(self):
        self.orca.outcomes = ["failed", subprocess.TimeoutExpired("orca", 1)]

        def cancelled(command, row):
            if command == "task-list":
                row["tasks"][0]["result"] = "cancelled"

        self.orca.change = cancelled
        for status in ("cancelled", "transport_unknown"):
            job = self.invoke("dispatch", "--role", "bug-fix", "--spec", status, "--execute", rc=1)
            result = self.invoke("recover", "--job-id", job["job_id"], "--execute", rc=1)
            self.assertEqual(result["status"], status)
        self.assertEqual(len(self.orca.starts), 2)

    def test_update_rollback_and_recovery_use_pinned_implementation(self):
        source = self.base / "second source"
        shutil.copytree(self.original, source)
        module = source / "orca_pstack/runtime.py"
        with module.open("a", encoding="utf-8") as stream:
            stream.write("\nbase_run = run\ndef run(*args):\n    return dict(base_run(*args), build=2)\n")
        models = source / "config/models.json"
        config = json.loads(models.read_bytes())
        config["aliases"]["codex"]["effort"] = "low"
        write(models, config)
        updated = subprocess.run([*self.command, "update", "--source", source], cwd=ROOT,
                                 capture_output=True, check=True)
        version = json.loads(updated.stdout)["version"]
        self.assertNotEqual(version, self.original.name)
        try:
            fresh = self.invoke("resolve", "--role", "perf-issue")
            self.assertEqual(fresh["build"], 2)
            self.assertEqual(fresh["routes"][0]["effort"], "low")
            previous = self.invoke("context", "--release", self.original.name)
            self.assertNotIn("build", previous)
            self.orca.outcomes = ["failed", "ready"]
            job = self.invoke("dispatch", "--role", "bug-fix", "--execute", "--spec", "check", rc=1)
            self.assertEqual(job["version"], version)
        finally:
            subprocess.run([*self.command, "rollback"], cwd=ROOT, check=True, capture_output=True)
        self.assertEqual(self.invoke("context")["version"], self.original.name)
        self.models.write_text("{")
        args = ("recover", "--job-id", job["job_id"])
        other = self.base / "other"
        (other / ".git").mkdir(parents=True)
        write(other / ".pstack/project.json", {"enabled": True})
        self.invoke(*args, "--execute", project=other, rc=1)
        with patch.object(cli.releases, "current", side_effect=AssertionError):
            preview = self.invoke(*args, rc=1)
            self.assertEqual(preview["next_route"], ROUTES[1])
            self.assertEqual(len(self.orca.starts), 1)
            retry = self.invoke(*args, "--execute")
        self.assertEqual(retry["build"], 2)
        self.assertEqual(retry["version"], version)
        self.assertEqual(retry["route"], ROUTES[1])
        self.assertEqual(flag(self.orca.starts[1], "--retry-of"), job["dispatch_id"])

    def test_missing_role_in_installed_policy(self):
        source = self.base / "partial source"
        shutil.copytree(self.original, source)
        models = source / "config/models.json"
        config = json.loads(models.read_bytes())
        del config["roles"]["hillclimb"]
        write(models, config)
        cli.releases.install(source, self.home)
        self.addCleanup(cli.releases.rollback, self.home)
        self.assertIn("hillclimb", self.invoke("doctor", rc=1)["reason"])
