"""Real private Git checkouts behind a simulated local Orca CLI."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from orca_pstack import __main__ as cli, dispatch, lifecycle, releases
from test_dispatch import Orca, ROUTES, TARGET, flag


ROOT = Path(__file__).resolve().parents[1]
RUN = subprocess.run


def git(root, *args):
    return RUN(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "-c",
                "commit.gpgSign=false", *args], cwd=root, check=True, capture_output=True,
               env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).stdout.decode().strip()


def tree(root, instance):
    key = "wt2:local:" + instance
    return dict(id="repo::" + root.as_posix(), hostId="local", repoId="repo", instanceId=instance,
                identity=dict(executionHostId="local", key=key, instanceId=instance),
                address=dict(environment="local", worktree="identity:" + key), path=root.as_posix(),
                isArchived=False, isBare=False, isMainWorktree=False, isUnread=False, isPinned=False,
                childWorktreeIds=[], createdAt=100, head=git(root, "rev-parse", "HEAD"))


class Host:
    def __init__(self, project):
        self.project = project
        self.source = tree(project, "original")
        self.source["isMainWorktree"] = True
        self.created = self.removed = 0
        self.jobs = {}
        self.workers = []
        self.agents = []
        self.terminals = []
        self.change = lambda cmd, result: None
        self.outcomes = ["ready"]
        self.finished = True
        self.registered = False
        self.owner = "orca_session_id:bot"

    def run(self, argv, **kwargs):
        if argv[0] == "git":
            return RUN(argv, **kwargs)
        assert Path(kwargs["cwd"]) == self.project and argv[-3:] == ["--environment", "local", "--json"]
        assert "--force" not in argv and "--delete-branch" not in argv and "--run-hooks" not in argv
        cmd = argv[1:3]
        selector = flag(argv, "--worktree")
        result = dict(truncated=False, hostScope=dict(hostIds=["local"]))
        if cmd[0] == "status":
            result.update(target=dict(kind="local"), caller=dict(live=True, orcaSessionId=self.owner),
                          runtime=dict(reachable=True, capabilities=["worktree.remove-branch-policy.v1"]))
        elif cmd == ["worktree", "create"]:
            self.created += 1
            assert flag(argv, "--repo") == "id:repo" and flag(argv, "--setup") == "skip"
            name = flag(argv, "--name")
            self.root = self.project.parent / name
            base = flag(argv, "--base-branch")
            git(self.project, "worktree", "add", "-b", flag(argv, "--branch"), self.root, base)
            self.target = dict(tree(self.root, "example"), displayName=name, branch="refs/heads/" + name,
                               cliProvenance=dict(kind="created-by-cli"), baseRef=base)
            self.registered = True
            result["worktree"] = self.target.copy()
            result["worktree"].pop("address")
        elif cmd == ["worktree", "show"]:
            if selector in ("path:" + str(self.project), self.source["address"]["worktree"]):
                result["worktree"] = self.source.copy()
            elif selector == TARGET and self.registered:
                result["worktree"] = self.target.copy()
            else:
                return subprocess.CompletedProcess(argv, 1, b'{"ok":false,"error":{"code":"selector_not_found"}}')
        elif cmd == ["worktree", "ps"]:
            row = dict(self.target, worktreeId=self.target["id"], workspaceKind="git", isActive=False,
                       cliCreated=True, defaultBranch=False, liveTerminalCount=len(self.terminals), unread=False,
                       hasAttachedPty=bool(self.terminals), unverifiableTerminalCount=0, agents=self.agents,
                       status="active" if self.terminals else "inactive",
                       terminalVerdict="live" if self.terminals else "none")
            result["worktrees"] = [row] if self.registered else []
        elif cmd == ["worktree", "rm"]:
            assert argv[3:-3] == ["--worktree", TARGET] and self.registered
            self.removed += 1
            git(self.project, "worktree", "remove", self.root)
            self.registered = False
            result.update(removed=True, branchDeleted=False)
        elif cmd == ["orchestration", "worker-list"]:
            result.update(scope=dict(source="all"), workers=list(self.workers),
                          page=dict(total=len(self.workers), hasMore=False))
        elif cmd == ["terminal", "list"]:
            assert selector == TARGET
            result["terminals"] = self.terminals
        elif cmd == ["agent", "list"]:
            assert selector == TARGET
            result["agents"] = self.agents
        elif cmd == ["terminal", "read"]:
            result["terminal"] = dict(handle="shell", status="running", latestCursor="0", source="screen",
                                      truncated=False, limited=False, tail=[self.terminals[0]["preview"]])
        else:
            return self.worker(argv, kwargs)
        self.change(" ".join(cmd), result)
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(ok=True, result=result)).encode())

    def worker(self, argv, kwargs):
        command = argv[2]
        if command in ("installed", "models"):
            return Orca(self.project).run(argv, **kwargs)
        key = flag(argv, "--task") or flag(argv, "--dispatch") or flag(argv, "--run")
        if not key:
            key = f"task_{len(self.jobs)}"
            self.jobs[key] = Orca(self.project)
            self.jobs[key].outcomes = self.outcomes
        name = key.split("_")[1]
        job = self.jobs["task_" + name]
        ids = {"task_" + name: "task_demo", "run_" + name: "run_demo"}
        if command == "worker-show":
            ids[key] = job.current()
        local = [ids.get(a, a) for a in argv]
        if "--retry-of" in local:
            local[local.index("--retry-of") + 1] = job.current()
        response = job.run(local, **kwargs)
        data = response.stdout.decode().replace("repo::test", self.target["id"]).replace(
            "task_demo", "task_" + name).replace("run_demo", "run_" + name).replace("ctx_", f"ctx_{name}_")
        result = json.loads(data)["result"]
        if command == "worker-start":
            ids = {k: result[k] for k in ("runId", "taskId", "dispatchId")}
            projection = dict(ids, workspace=dict(id=self.target["id"]), host=dict(kind="local", id="local"),
                              liveness=dict(verdict="exited"), nextAction=dict(kind="none"),
                              resource=dict(state="released"))
            self.workers.append(dict(ids, projection=projection, terminalState="released",
                                     dispatchStatus="failed" if job.stopped else "completed",
                                     resource=dict(worktreeId=self.target["id"], ownerDispatchId=ids["dispatchId"],
                                                   ownershipState="released", releaseState="released")))
        elif self.finished and not job.stopped:
            if command == "task-list":
                result["tasks"][0].update(status="completed", result="succeeded")
            else:
                result["dispatch"].update(status="completed")
                if command == "worker-show":
                    result["projection"].update(liveness=dict(verdict="exited"), resource=dict(state="released"))
                    result["observation"] = dict(status="exited")
        self.change(command, result)
        reply = dict(result=result, ok=response.returncode == 0)
        return subprocess.CompletedProcess(argv, response.returncode, json.dumps(reply).encode())


class LifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = ROOT / ".harness/tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        base = tempfile.TemporaryDirectory(dir=tmp)
        cls.addClassCleanup(base.cleanup)
        cls.base = Path(base.name).resolve()
        cls.home = cls.base / "home"
        cls.release = releases.install(ROOT, cls.home)

    def setUp(self):
        self.project = self.base / self._testMethodName
        self.project.mkdir()
        git(self.project, "init")
        (self.project / ".gitignore").write_text("cache/\n")
        (self.project / "src").mkdir()
        (self.project / "src/a").write_text("outer\n")
        git(self.project, "add", "--", ".gitignore", "src/a")
        git(self.project, "commit", "-m", "base")
        self.marker = self.project / ".pstack/project.json"
        self.marker.parent.mkdir()
        self.marker.write_text('{"enabled":true}')
        (self.marker.parent / "models.json").write_text(json.dumps(
            {"roles": {"bug-fix": {"primary": ROUTES[0], "fallbacks": ROUTES[1:]}}}))
        self.host = Host(self.project)
        self.head = self.host.source["head"]
        self.state = self.home / "jobs"
        self.params = self.project, self.release, self.state, "ticket-1"
        self.record = lifecycle.record_path(self.state, self.project, "ticket-1")
        self.preview_id = None
        process = patch("subprocess.run", side_effect=self.host.run)
        process.start()
        self.addCleanup(process.stop)

    def begin(self):
        result = lifecycle.begin(*self.params, dry_run=False)
        self.assertEqual(result["status"], "open", result)
        self.root = self.host.root
        self.preview_id = dispatch.finish(*self.params)["preview_id"]

    def finish(self, **options):
        reviewed = dict(dry_run=False, accepted_head=self.head, preview_id=self.preview_id)
        return dispatch.finish(*self.params, **{**reviewed, **options})

    def invoke(self, command, *options, rc=0):
        args = [command, "--home", str(self.home), "--project", str(self.project), *options]
        if command != "recover":
            args.extend(["--task", "ticket-1", "--release", self.release.name])
        with redirect_stdout(io.StringIO()) as output:
            value = cli.main(args)
        result = json.loads(output.getvalue())
        self.assertEqual(value, rc, result)
        return result

    def test_installed_bot_workflow_multiple_workers(self):
        self.assertEqual(self.invoke("begin")["status"], "dry_run")
        self.assertFalse(self.record.exists())
        self.invoke("begin", "--execute")
        before = self.record.read_bytes()
        args = ("dispatch", "--role", "bug-fix", "--spec", "verify")
        plan = self.invoke(*args)
        self.assertEqual(before, self.record.read_bytes())
        self.assertEqual(plan["workspace"]["selector"], TARGET)
        first = self.invoke(*args, "--execute", "--preview-id", plan["preview_id"])
        self.assertIn("temporary Orca checkout", self.host.jobs["task_0"].spec)
        self.invoke("dispatch", "--role", "bug-fix", "--spec", "investigate", "--execute")
        before = self.record.read_bytes()
        self.assertEqual(self.invoke("recover", "--job-id", first["job_id"])["status"], "completed")
        preview = self.invoke("finish")
        self.assertEqual(len(preview["jobs"]), 2)
        self.assertEqual(before, self.record.read_bytes())
        self.assertEqual(self.host.removed, 0)
        self.host.workers[1]["terminalState"] = "retained"
        self.assertIn("release_unconfirmed", self.finish()["reason"])
        self.host.workers[1]["terminalState"] = "released"
        result = self.invoke("finish", "--accepted-head", self.head, "--preview-id", preview["preview_id"],
                             "--execute")
        self.assertEqual(result["checks"], dict(disk=True, git=True, orca=True, branch_preserved=True))
        self.assertEqual(self.invoke("recover", "--job-id", first["job_id"])["cleanup"], "removed")
        self.assertEqual(self.host.removed, 1)
        self.assertFalse(self.host.root.exists())
        self.assertEqual(git(self.project, "rev-parse", self.host.target["branch"]), self.head)

    def test_recoverable_retry_and_dormant_process(self):
        self.begin()
        self.host.outcomes = ["failed", "ready"]
        job = self.invoke("dispatch", "--role", "bug-fix", "--spec", "work", "--execute", rc=1)
        self.assertEqual(job["status"], "start_failed")
        self.assertEqual(self.finish()["reason"], "unfinished_job:start_failed")
        retry = self.invoke("recover", "--job-id", job["job_id"], "--execute")
        self.assertEqual(len(retry["attempts"]), 2)
        self.host.finished = False
        self.assertEqual(self.finish()["reason"], "unfinished_job:running")
        self.host.finished = True
        prior = self.host.workers[0]["projection"]["liveness"]
        prior["verdict"] = "unverifiable"
        self.assertIn("unconfirmed", self.finish()["reason"])
        self.assertEqual(self.host.removed, 0)
        prior["verdict"] = "exited"
        preview = self.invoke("finish")
        attempts = preview["job_details"][job["job_id"]]["attempts"]
        self.assertEqual(attempts, [retry["attempts"][0], dict(retry["attempts"][1], failure_count=1)])
        self.invoke("recover", "--job-id", job["job_id"], "--execute")
        self.assertEqual(self.finish(preview_id=preview["preview_id"])["reason"], "finish_preview_mismatch")
        self.assertEqual(self.host.removed, 0)
        self.assertEqual(self.finish(preview_id=self.invoke("finish")["preview_id"])["status"], "removed")
        self.assertEqual(self.host.created, 1)

    def test_concurrent_begin_finish_and_repeated_finish(self):
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.begin(), range(2)))
            results = list(pool.map(lambda _: self.finish(), range(2)))
        self.assertEqual([result["status"] for result in results], ["removed", "removed"])
        self.assertEqual(self.finish()["status"], "removed")
        self.assertEqual((self.host.created, self.host.removed), (1, 1))
        self.assertTrue(self.project.exists())

    def test_concurrent_finish_waits_for_slow_removal(self):
        self.begin()
        removing = Barrier(2, timeout=60)

        def slow_reply(command, result):
            if command == "worktree rm":
                removing.wait()
                # Exceed the Windows CRT's built-in ten lock attempts.
                time.sleep(11)

        self.host.change = slow_reply
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.finish)
            removing.wait()
            start = time.monotonic()
            second = self.finish()
            waited = time.monotonic() - start
        self.assertEqual(self.host.removed, 1)
        self.assertEqual(first.result()["status"], "removed")
        self.assertEqual(second["status"], "removed", f"waited {waited:.3f}s, {second}")
        self.assertGreater(waited, 10)
        self.assertEqual(second["checks"], first.result()["checks"])

    def test_task_lock_timeout_preserves_state_until_retry(self):
        self.begin()
        before = self.record.read_bytes()
        with lifecycle.guard(self.record, False), patch.object(releases, "_LOCK_TIMEOUT", 0.2):
            start = time.monotonic()
            result = self.finish()
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual(result["reason"], "task_lock_timeout")
            self.assert_retained(result)
            self.assertEqual(self.record.read_bytes(), before)
        self.assertEqual(self.finish()["status"], "removed")
        self.assertEqual(self.host.removed, 1)

    def test_dirty_untracked_ignored_and_locked(self):
        self.begin()
        self.assertEqual(self.finish(accepted_head=None)["reason"], "accepted_head_required_or_changed")
        git(self.project, "worktree", "lock", self.root)
        self.assertIn("locked", self.finish()["reason"])
        git(self.project, "worktree", "unlock", self.root)
        (self.root / "cache").mkdir()
        (self.root / "cache/data").write_text("preserve")
        self.assertEqual(self.finish()["reason"], "ignored_files")
        (self.root / "file").write_text("preserve")
        self.assertEqual(self.finish()["reason"], "untracked_files")
        (self.root / ".gitignore").write_text("cache/\nmore/\n")
        self.assertEqual(self.finish()["reason"], "uncommitted_changes")
        git(self.root, "update-index", "--assume-unchanged", ".gitignore")
        self.assertEqual(self.finish()["reason"], "hidden_index_changes")
        self.assertEqual(self.host.removed, 0)

    def test_only_accepted_commits_survive_on_branch(self):
        self.begin()
        git(self.root, "commit", "--allow-empty", "-m", "delivery")
        head = self.host.target["head"] = git(self.root, "rev-parse", "HEAD")
        self.assertIn("accepted_head", self.finish()["reason"])
        self.assertEqual(self.finish(accepted_head=head)["reason"], "finish_preview_mismatch")
        result = self.finish(accepted_head=head, preview_id=self.invoke("finish")["preview_id"])
        self.assertEqual(result["status"], "removed", result)
        self.assertEqual(git(self.project, "rev-parse", self.host.target["branch"]), head)

    def test_orphan_commit_and_git_identity_drift(self):
        self.begin()
        git(self.root, "commit", "--allow-empty", "-m", "orphan")
        git(self.root, "reset", "--soft", "HEAD^")
        self.assertEqual(self.finish()["reason"], "unreferenced_commit")
        git(self.root, "switch", "--detach")
        self.assertEqual(self.finish()["status"], "retained")
        self.assertEqual(self.host.removed, 0)

    def test_no_creation_authority_and_unknown_creation(self):
        self.assertEqual(self.finish()["reason"], "no_creation_record")

        def lost(command, result):
            if command == "worktree create":
                raise subprocess.TimeoutExpired("orca", 1)

        self.host.change = lost
        result = lifecycle.begin(*self.params, dry_run=False)
        self.assertEqual(result["reason"], "cli_timeout")
        self.assertEqual(lifecycle.begin(*self.params, dry_run=False)["reason"], "task_creating")
        self.assertEqual(self.finish()["reason"], "task_creating")
        self.assertEqual((self.host.created, self.host.removed), (1, 0))

    def test_project_owner_host_path_and_instance_are_pinned(self):
        self.begin()
        self.host.owner = "orca_session_id:other"
        self.assertIn("coordinator_changed", self.finish()["reason"])
        self.host.owner = "orca_session_id:bot"
        for change in (dict(isMainWorktree=True), dict(hostId="remote"), dict(repoId="different"),
                       dict(instanceId="replacement"), dict(path=str(self.project)), dict(branch="refs/heads/new"),
                       dict(cliProvenance={}), dict(isPinned=True), dict(botOwner={"how": "adopted"}),
                       dict(childWorktreeIds=["child"]), dict(linkedPR=123)):
            with self.subTest(change=change), patch.dict(self.host.target, change):
                self.assertEqual(self.finish()["status"], "retained")
        self.marker.write_text('{"enabled":false}')
        self.assertEqual(self.finish()["reason"], "project_not_enabled")
        self.assertEqual(self.host.removed, 0)

    def test_incomplete_inventory_active_chat_and_unrelated_worker(self):
        self.begin()
        self.host.agents.append({"state": "done"})
        self.assertIn("in_use", self.finish()["reason"])
        self.host.agents.clear()
        self.host.terminals.append({"worktreeId": self.host.target["id"]})
        self.assertIn("terminal", self.finish()["reason"])
        self.host.terminals.clear()
        self.host.change = lambda cmd, result: result.update(truncated=True) if cmd == "worktree ps" else None
        self.assertEqual(self.finish()["reason"], "incomplete_worktrees")
        self.host.change = lambda cmd, result: None
        self.host.workers.append(dict(projection=dict(workspace=dict(id=self.host.target["id"])),
                                      dispatchId="ctx_other"))
        self.assertEqual(self.finish()["reason"], "shared_workspace:ctx_other")
        self.assertEqual(self.host.removed, 0)

    def test_only_original_untouched_shell_is_eligible(self):
        def startup(cmd, result):
            if cmd == "worktree create":
                target = self.host.target
                self.host.terminals.append(dict(worktreeId=target["id"], executionHostId="local", verdict="live",
                                                branch=target["branch"], orphaned=False, incarnationId="initial",
                                                handle="shell", lastOutputAt=200, title=self.host.root.name,
                                                preview=f"PS {self.host.root}>"))
        self.host.change = startup
        self.begin()
        shell = self.host.terminals[0]
        for change in (dict(incarnationId="replaced"), dict(lastOutputAt=300), dict(preview="working")):
            with self.subTest(change=change), patch.dict(shell, change):
                self.assertEqual(self.finish()["status"], "retained")
        self.assertEqual(self.host.removed, 0)
        self.assertEqual(self.finish()["status"], "removed")

    def test_recheck_right_before_rm_and_safe_retry(self):
        self.begin()
        scans = []

        def takeover(cmd, result):
            if cmd == "worktree ps":
                scans.append(cmd)
                if len(scans) == 2:
                    self.host.target["isPinned"] = True

        self.host.change = takeover
        self.assertEqual(self.finish()["status"], "retained")
        self.assertEqual(self.host.removed, 0)
        self.host.target["isPinned"] = False
        self.assertEqual(self.finish()["status"], "removed")

    def test_interrupted_after_rm_only_reconciles(self):
        self.begin()

        def interrupt(cmd, result):
            if cmd == "worktree rm":
                raise KeyboardInterrupt

        self.host.change = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.finish()
        self.assertEqual(json.loads(self.record.read_bytes())["phase"], "removing")
        self.assertEqual(self.finish()["status"], "removed")
        self.assertEqual(self.host.removed, 1)

    def test_partial_removal_does_not_touch_replacement_directory(self):
        self.begin()

        def replace(cmd, result):
            if cmd == "worktree rm":
                self.root.mkdir()
                (self.root / "new").write_text("keep")
                raise subprocess.TimeoutExpired("orca", 1)

        self.host.change = replace
        result = self.finish()
        self.assertFalse(result["checks"]["disk"])
        self.assertTrue(result["checks"]["git"] and result["checks"]["orca"])
        self.assertEqual(self.finish()["status"], "unconfirmed")
        self.assertEqual((self.root / "new").read_text(), "keep")
        self.assertEqual(self.host.removed, 1)

    def test_stale_orca_registration_checks_git_and_disk(self):
        self.begin()

        def stale(cmd, result):
            if cmd == "worktree rm":
                self.host.registered = True

        self.host.change = stale
        result = self.finish()
        self.assertEqual(result["checks"], dict(orca=False, git=True, disk=True, branch_preserved=True))
        self.assertEqual(self.finish()["status"], "unconfirmed")
        self.host.registered = False
        self.assertEqual(self.finish()["status"], "removed")
        self.assertEqual(self.host.removed, 1)

    def assert_retained(self, result):
        self.assertEqual(self.host.removed, 0, result)
        self.assertEqual(result["status"], "retained", result)
        self.assertTrue(self.host.root.is_dir())

    def nested_history(self, *init_args):
        self.begin()
        src = self.root / "src"
        git(src, "init", *init_args)
        for text in ("private", "outer"):
            (src / "a").write_text(text + "\n")
            git(src, "add", "--", "a")
            git(src, "commit", "-m", text)
        self.assertEqual(git(self.root, "status", "--porcelain", "--ignored=matching", "-uall"), "")
        self.assert_retained(self.finish())
        self.assertEqual(git(src, "show", "HEAD^:a"), "private")

    def test_risk_nested_git_directory(self):
        self.nested_history()

    def test_risk_nested_gitfile(self):
        self.nested_history("--separate-git-dir", self.base / "nested-git")

    def test_risk_private_ref(self):
        self.begin()
        git(self.root, "switch", "--detach")
        git(self.root, "commit", "--allow-empty", "-m", "private")
        oid = git(self.root, "rev-parse", "HEAD")
        git(self.root, "update-ref", "refs/worktree/wip", "HEAD")
        git(self.root, "switch", self.root.name)
        self.assert_retained(self.finish())
        self.assertEqual(git(self.root, "rev-parse", "refs/worktree/wip"), oid)
        self.assertEqual(git(self.root, "show", "-s", "--format=%s", oid), "private")

    def test_risk_private_reflog(self):
        self.begin()
        oid = git(self.root, "commit-tree", "HEAD^{tree}", "-m", "log only")
        git(self.root, "update-ref", "--create-reflog", "refs/worktree/wip", oid)
        git(self.root, "update-ref", "refs/worktree/wip", "HEAD")
        self.assertNotIn(oid, git(self.root, "reflog", "show", "--format=%H", "HEAD"))
        self.assert_retained(self.finish())
        self.assertEqual(git(self.root, "rev-parse", "refs/worktree/wip@{1}"), oid)
        self.assertEqual(git(self.root, "show", "-s", "--format=%s", oid), "log only")

    def test_risk_stale_finish_after_new_job(self):
        self.begin()
        preview = self.invoke("finish")
        self.assertEqual(preview["jobs"], [])
        job = self.invoke("dispatch", "--role", "bug-fix", "--spec", "verify", "--execute")
        self.assertEqual(self.invoke("recover", "--job-id", job["job_id"])["status"], "completed")
        args = ("finish", "--accepted-head", preview["head"], "--execute")
        for extra in ((), ("--preview-id", preview["preview_id"])):
            refused = self.invoke(*args, *extra, rc=1)
            self.assert_retained(refused)
            self.assertEqual(refused["reason"], "finish_preview_mismatch")
        fresh = self.invoke("finish")
        self.assertEqual(fresh["head"], preview["head"])
        self.assertEqual(fresh["jobs"], [job["job_id"]])
        self.assertNotEqual(fresh["preview_id"], preview["preview_id"])
        for _ in range(2):
            self.assertEqual(self.invoke(*args, "--preview-id", fresh["preview_id"])["status"], "removed")
        self.assertEqual(self.host.removed, 1)

    def test_risk_active_descendant(self):
        self.begin()
        child = dict(path=str(self.root / "src"), workspaceKind="folder", isActive=True,
                     worktreeId="child", agents=[dict(state="working")])

        def nested(cmd, result):
            if cmd == "worktree ps":
                result["worktrees"].append(child)

        self.host.change = nested
        self.assert_retained(self.finish())
        self.assertTrue((self.root / "src/a").is_file())
        self.assertEqual(child["agents"], [dict(state="working")])

    def test_risk_replacement_after_create_interruption(self):
        save = lifecycle.save

        def interrupt(path, record):
            save(path, record)
            if record["phase"] == "created":
                raise KeyboardInterrupt

        with patch.object(lifecycle, "save", interrupt), self.assertRaises(KeyboardInterrupt):
            lifecycle.begin(*self.params, dry_run=False)
        root = self.host.root
        original = root.rename(self.base / "original-checkout")
        shutil.copytree(original, root)
        self.assertNotEqual(root.stat().st_ino, original.stat().st_ino)
        result = lifecycle.begin(*self.params, dry_run=False)
        self.assertEqual(result["status"], "blocked", result)
        self.assert_retained(self.finish())
        self.assertEqual(self.host.created, 1)
        self.assertEqual(git(root, "rev-parse", "HEAD"), self.head)

    def test_risk_ignored_file_after_final_status(self):
        self.begin()
        run_git = lifecycle._git
        late = self.root / "cache/data"

        def writer(root, *args, **kwargs):
            result = run_git(root, *args, **kwargs)
            if args[0] == "status" and json.loads(self.record.read_bytes())["phase"] == "removing":
                late.parent.mkdir(exist_ok=True)
                late.write_text("keep")
            return result

        with patch.object(lifecycle, "_git", writer):
            self.assert_retained(self.finish())
        self.assertEqual(late.read_text(), "keep")

    def test_missing_creation_identity_cannot_be_backfilled(self):
        self.begin()
        record = json.loads(self.record.read_bytes())
        del record["workspace"]["gitfile_id"]
        lifecycle.save(self.record, record)
        self.assertEqual(self.finish()["reason"], "missing_creation_identity")
        del record["workspace"]
        record["phase"] = "created"
        lifecycle.save(self.record, record)
        self.assertEqual(lifecycle.begin(*self.params, dry_run=False)["reason"], "missing_creation_identity")
        self.assertEqual(self.host.removed, 0)
        self.assertEqual(self.host.created, 1)

    def test_incomplete_disk_scan_keeps_checkout(self):
        self.begin()
        original = Path.iterdir

        def inaccessible(path):
            if path == self.root / "src":
                raise PermissionError
            return original(path)

        with patch.object(Path, "iterdir", inaccessible):
            result = self.finish()
        self.assert_retained(result)
        self.assertEqual(result["reason"], "workspace_scan_failed")
        self.assertEqual((self.root / "src/a").read_text(), "outer\n")

    def test_workspace_scan_refuses_directory_link(self):
        self.begin()
        linked = self.root / "outside"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(self.project), str(linked))
        else:
            linked.symlink_to(self.project, target_is_directory=True)
        with self.assertRaisesRegex(lifecycle.Refused, "workspace_scan_failed"):
            lifecycle._check_disk(self.root, {self.root / "src/a", self.root / ".gitignore"})
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.host.removed, 0)

    def test_risk_gitfile_replaced_after_final_status(self):
        self.begin()
        run_git = lifecycle._git
        gitfile = self.root / ".git"

        def replace(root, *args, **kwargs):
            result = run_git(root, *args, **kwargs)
            if args[0] == "status" and json.loads(self.record.read_bytes())["phase"] == "removing":
                original = gitfile.rename(self.base / "original-gitfile")
                shutil.copyfile(original, gitfile)
            return result

        with patch.object(lifecycle, "_git", replace):
            result = self.finish()
        self.assert_retained(result)
        self.assertEqual(result["reason"], "workspace_changed")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.head)
