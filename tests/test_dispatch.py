"""Exercise the Python API through a simulated Orca process boundary."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from orca_pstack import dispatch as backend
from orca_pstack.dispatch import dispatch, recover


ROUTES = [
    dict(agent="alpha", model="a/one", effort="high", vendor="a"),
    dict(agent="beta", model="b/two", effort="low", vendor="b"),
    dict(agent="beta", model="b/three", effort="high", vendor="b"),
    dict(agent="gamma", model="c/four", effort="medium", vendor="c"),
]
SCOPE = dict(kind="local", hostId="local")
TARGET = "identity:wt2:local:example"


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class Orca:
    def __init__(self, project):
        self.project = project
        self.tree = dict(id="repo::test", hostId="local", path=str(project),
                         identity=dict(executionHostId="local", key=TARGET[9:]),
                         address=dict(environment="local", worktree=TARGET))
        self.starts = []
        self.calls = []
        self.outcomes = ["ready"]
        self.change = lambda command, result: None
        self.stopped = False
        self.spec = None

    def run(self, argv, *, cwd, input, capture_output, timeout):
        assert flag(argv, "--environment") == "local" and "--json" in argv
        assert Path(cwd) == self.project and capture_output and 0 < timeout <= 90
        assert "--on" not in argv
        command = argv[2]
        self.calls.append(command)
        if command in ("installed", "models", "worker-start"):
            assert flag(argv, "--worktree") == TARGET
        if command == "worker-start":
            self.starts.append(argv)
            if input:
                self.spec = input.decode("utf-8")
                self.chain_length = 0
            self.chain_length += 1
            state = self.outcomes[len(self.starts) - 1]
            if isinstance(state, BaseException):
                raise state
            if isinstance(state, tuple):
                return subprocess.CompletedProcess(argv, *state)
            self.stopped = state == "failed"
            result = dict(self.route(), dispatchId=self.current(), taskId="task_demo", runId="run_demo",
                          state=state, terminal="structworker_example", workspace="repo::test")
            if self.stopped:
                result.update(failedStage="agent_readiness", effects=[])
        elif command == "show":
            result = dict(worktree=self.tree)
        elif command == "installed":
            result = dict(agents=[dict(id=k) for k in ("alpha", "beta", "gamma")])
        elif command == "models":
            agent = flag(argv, "--agent")
            result = dict(agent=agent, models=[dict(id=r["model"], efforts=[dict(value=r["effort"])])
                                               for r in ROUTES if r["agent"] == agent])
        elif command == "request-show":
            result = dict(requestId=flag(argv, "--request"), state="absent")
        else:
            result = self.inspect(argv, command)
        self.change(command, result)
        failed = command == "worker-start" and self.stopped
        reply = dict(ok=not failed, result=result)
        return subprocess.CompletedProcess(argv, int(failed), json.dumps(reply).encode())

    def current(self):
        return f"ctx_{len(self.starts)}"

    def route(self):
        return {key: flag(self.starts[-1], "--" + key) for key in ("agent", "model", "effort")}

    def inspect(self, argv, command):
        assert "--full" in argv
        tag = self.current()
        previous = flag(self.starts[-1], "--retry-of")
        status = "failed" if self.stopped else "dispatched"
        count = self.chain_length if self.stopped else self.chain_length - 1
        if command == "task-list":
            assert flag(argv, "--run") == "run_demo"
            task = dict(id="task_demo", run_id="run_demo", dispatch_id=tag, spec=self.spec,
                        status="ready" if self.stopped else "dispatched", result=None)
            return dict(runId="run_demo", tasks=[task])
        if command == "dispatch-show":
            assert flag(argv, "--task") == "task_demo"
            return dict(dispatch=dict(id=tag, task_id="task_demo", run_id="run_demo", status=status,
                                      failure_count=count, retry_of_dispatch_id=previous,
                                      termination_reason=None, host_scope=json.dumps(SCOPE)))
        assert command == "worker-show" and flag(argv, "--dispatch") == tag
        failed_start = self.outcomes[len(self.starts) - 1] == "failed"
        live = "exited" if self.stopped else "live"
        launch = dict(requested=self.route(), effective=self.route())
        worker = dict(state="failed" if failed_start else "ready", dispatchId=tag,
                      stage="agent_readiness" if failed_start else "input_accepted",
                      worktreeId="repo::test", startOptions=dict(launch=launch),
                      effects=[] if failed_start else [dict(kind="dispatch_input", state="accepted")])
        record = dict(id=tag, taskId="task_demo", runId="run_demo", hostScope=SCOPE, status=status,
                      retryOfDispatchId=previous, failureCount=count)
        projection = dict(dispatchId=tag, taskId="task_demo", runId="run_demo",
                          host=dict(kind="local", id="local"), workspace=dict(id="repo::test"),
                          liveness=dict(verdict=live))
        return dict(dispatch=record, worker=worker, observation=dict(status=live), projection=projection)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(".harness/tmp")
        tmp.mkdir(parents=True, exist_ok=True)
        root = tempfile.TemporaryDirectory(dir=tmp)
        self.addCleanup(root.cleanup)
        project = Path(root.name).resolve()
        (project / ".git").mkdir()
        self.marker = project / ".pstack/project.json"
        self.marker.parent.mkdir()
        self.marker.write_text('{"enabled": true}')
        self.worker = project / "release" / "worker.md"
        self.worker.parent.mkdir()
        self.worker.write_text("worker", encoding="utf-8")
        self.args = dict(project=project, release=self.worker.parent, routes=ROUTES,
                         spec=f"Read {self.worker} before anything else.\nCheck 'quoted' 中文",
                         worktree="current", state_dir=project / "state", interval=0)
        self.orca = Orca(project)
        process = patch("orca_pstack._dispatch_cli.subprocess.run", side_effect=self.orca.run)
        process.start()
        self.addCleanup(process.stop)

    def submit(self, **options):
        return dispatch(**{**self.args, "dry_run": False, **options})

    def resume(self, job, **options):
        return recover(state_dir=self.args["state_dir"], job_id=job["job_id"], interval=0,
                       **{"dry_run": False, **options})

    def test_dry_run_is_read_only_and_target_scoped(self):
        result = dispatch(**self.args)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(self.orca.calls, ["show", "installed", "models"])
        self.assertFalse(self.args["state_dir"].exists())

    def test_direct_dispatch_requires_enabled_exact_root(self):
        self.marker.write_text('{"enabled": false}')
        with self.subTest("disabled"):
            self.assertEqual(self.submit()["status"], "blocked")
        self.marker.unlink()
        with self.subTest("missing"):
            self.assertEqual(self.submit()["status"], "blocked")
        self.marker.write_text('{"enabled": true}')
        with self.subTest("subdirectory"):
            self.assertEqual(self.submit(project=self.worker.parent)["status"], "blocked")
        self.assertEqual(self.orca.calls, [])
        self.assertEqual(self.submit()["status"], "ready")

    def test_direct_recovery_rechecks_opt_in_and_preserves_attempts(self):
        self.orca.outcomes = ["failed", "ready"]
        job = self.submit()
        self.orca.calls.clear()
        self.marker.unlink()
        refused = self.resume(job)
        self.assertEqual(self.orca.calls, [])
        self.assertEqual(refused["status"], "blocked")
        self.assertEqual(len(refused["attempts"]), 1)
        self.marker.write_text('{"enabled": true}')
        self.assertEqual(self.resume(job)["status"], "ready")

    def test_disable_during_primary_retry_and_fallback_preflight(self):
        self.orca.outcomes = ["failed", "ready"]
        job = self.submit()

        def disable(command, result):
            if command == "models":
                self.marker.write_text('{"enabled": false}')

        self.orca.change = disable
        for cause in (job["dispatch_id"], None):
            self.marker.write_text('{"enabled": true}')
            refused = self.resume(job, cause_changed_for=cause)
            self.assertEqual(len(self.orca.starts), 1)
            self.assertEqual(refused["status"], "blocked")
            self.assertEqual(len(refused["attempts"]), 1)
        self.orca.change = lambda *args: None
        self.marker.write_text('{"enabled": true}')
        self.assertEqual(self.resume(job)["route"], ROUTES[1])

    def test_disable_after_reservation_leaves_no_phantom_attempt(self):
        self.orca.outcomes = ["failed", "ready"]
        save = backend._save

        def disable(path, job):
            save(path, job)
            if job["status"] == "transport_unknown":
                self.marker.write_text('{"enabled": false}')

        with patch.object(backend, "_save", disable):
            self.assertEqual(self.submit()["attempts"], [])
        self.assertEqual(self.orca.starts, [])
        self.marker.write_text('{"enabled": true}')
        job = self.submit()
        self.assertEqual(job["status"], "start_failed")
        with patch.object(backend, "_save", disable):
            self.assertEqual(len(self.resume(job)["attempts"]), 1)
        self.assertEqual(len(self.orca.starts), 1)
        self.marker.write_text('{"enabled": true}')
        self.assertEqual(self.resume(job)["status"], "ready")

    def test_preview_binds_order_and_live_selection_separately_from_job_id(self):
        preview = dispatch(**self.args)
        self.assertEqual(preview["status"], "dry_run")
        for options in (dict(routes=[ROUTES[0], *reversed(ROUTES[1:])]),
                        dict(item=4), dict(replay_safe=True), dict(spec=self.args["spec"] + "!")):
            rejected = self.submit(preview_id=preview["preview_id"], **options)
            self.assertEqual(rejected["reason"], "preview_mismatch")

        def lose_primary(command, row):
            if command == "models" and row["agent"] == ROUTES[0]["agent"]:
                row["models"] = []

        self.orca.change = lose_primary
        self.assertEqual(self.submit(preview_id=preview["preview_id"])["reason"], "preview_mismatch")
        self.assertEqual(self.orca.starts, [])
        revised = dispatch(**self.args)
        self.assertEqual(revised["job_id"], preview["job_id"])
        self.assertNotEqual(revised["preview_id"], preview["preview_id"])
        self.assertEqual(self.submit(preview_id=revised["preview_id"])["route"], ROUTES[1])
        self.assertEqual(self.submit()["status"], "duplicate")

    def test_target_and_input_rejections(self):
        for args in [dict(spec="Read worker.md before anything else."), dict(routes=[]),
                     dict(routes=[dict(ROUTES[0], model="--on")]), dict(worktree="new-child"),
                     dict(worktree="--on"), dict(max_checks=-1), dict(max_checks=21),
                     dict(interval=float("nan")), dict(replay_safe="yes"), dict(dry_run=0)]:
            with self.subTest(args=args):
                self.assertFalse(self.submit(**args)["ok"])
        for change in [dict(path=str(self.worker.parent)), dict(hostId="ssh:example"),
                       dict(address=dict(environment="paired", worktree=TARGET)), dict(address=None)]:
            with self.subTest(change=change), patch.dict(self.orca.tree, change):
                self.assertFalse(self.submit()["ok"])
        self.assertFalse(self.orca.starts)

    def test_catalog_skips_missing_choices_and_keeps_whole_candidate(self):
        routes = [dict(ROUTES[0], agent="absent"), dict(ROUTES[0], model="unknown"),
                  dict(ROUTES[0], effort="medium"), ROUTES[1]]
        self.assertEqual(self.submit(routes=routes[:-1])["reason"], "no_available_route")
        result = self.submit(routes=routes)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["route"], ROUTES[1])
        self.assertEqual(self.orca.route(), {k: ROUTES[1][k] for k in self.orca.route()})

    def test_spec_over_stdin_and_pinned_job(self):
        with patch.dict(os.environ, ORCA_CLI_COMMAND="cli with spaces"):
            result = self.submit(item=7)
        argv, = self.orca.starts
        self.assertEqual(argv[0], "cli with spaces")
        self.assertEqual(flag(argv, "--spec-file"), "-")
        self.assertEqual(flag(argv, "--item"), "7")
        self.assertNotIn(self.args["spec"], argv)
        self.assertEqual(self.orca.spec, self.args["spec"])
        self.assertEqual(result["task_id"], "task_demo")
        duplicate = self.submit(routes=ROUTES[1:], replay_safe=True)
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(duplicate["route"], ROUTES[0])
        self.assertEqual(len(self.orca.starts), 1)
        db = self.args["state_dir"] / "dispatch.sqlite3"
        self.assertNotIn(b"quoted", db.read_bytes())

    def test_bounded_monitor_and_completion(self):
        result = self.submit(max_checks=2)
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.orca.calls.count("worker-show"), 2)

        def complete(command, result):
            if command == "task-list":
                result["tasks"][0].update(status="completed", result="report")
            if command in ("worker-show", "dispatch-show"):
                result["dispatch"]["status"] = "completed"

        self.orca.change = complete
        self.assertEqual(self.resume(result)["status"], "completed")
        self.orca.change = lambda command, result: None
        self.assertEqual(self.resume(result)["status"], "completed")
        self.assertEqual(len(self.orca.starts), 1)

    def test_bad_start_receipts_fail_closed(self):
        for i, change in enumerate((dict(workspace="other"), dict(model="other"), dict(taskId=None),
                                    dict(runId=""), dict(dispatchId="ctx_"), dict(agent=None),
                                    dict(state="outcome_unknown"), dict(terminal=None), dict(effort="low"))):
            with self.subTest(change=change):
                self.orca.change = lambda command, row: row.update(change) if command == "worker-start" else None
                self.orca.outcomes.append("ready")
                result = self.submit(spec=self.args["spec"] + str(i))
                self.assertEqual(result["status"], "transport_unknown")
                self.assertEqual(self.resume(result)["status"], "transport_unknown")
                self.assertEqual(len(self.orca.starts), i + 1)

    def test_unconfirmed_transport_and_missing_request(self):
        self.orca.outcomes = [subprocess.TimeoutExpired("orca", 1), (1, b"not json"),
                              (1, b'{"ok":false,"error":{"requestId":"req_1"}}')]
        for i in range(3):
            result = self.submit(spec=self.args["spec"] + str(i), replay_safe=True)
            self.assertEqual(result["status"], "transport_unknown")
            resumed = self.resume(result)
            self.assertEqual(resumed["status"], "transport_unknown")
        self.assertEqual(resumed["request_state"], "absent")
        self.assertEqual(len(self.orca.starts), 3)

    def test_crash_after_reservation(self):
        self.orca.outcomes = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.submit()
        result = self.submit()
        self.assertEqual(result["status"], "duplicate")
        self.assertEqual(self.resume(result)["status"], "transport_unknown")
        self.assertEqual(len(self.orca.starts), 1)

    def test_primary_retry_requires_scoped_change_then_fallback(self):
        self.orca.outcomes = ["failed", "failed", "ready"]
        job = self.submit()
        self.assertEqual(job["status"], "start_failed")
        self.assertEqual(self.resume(job, dry_run=True)["next_route"], ROUTES[1])
        self.assertEqual(self.resume(job, cause_changed_for="ctx_old")["reason"], "stale_cause_confirmation")
        result = self.resume(job, cause_changed_for="ctx_1", max_checks=2)
        self.assertEqual(result["status"], "ready")
        self.assertEqual([a["route"] for a in result["attempts"]], [ROUTES[0], ROUTES[0], ROUTES[1]])
        for i, argv in enumerate(self.orca.starts[1:], 1):
            self.assertEqual(flag(argv, "--task"), "task_demo")
            self.assertEqual(flag(argv, "--run"), "run_demo")
            self.assertEqual(flag(argv, "--retry-of"), f"ctx_{i}")
            self.assertNotIn("--spec-file", argv)
            self.assertNotIn("--spec", argv)

    def test_two_backups_and_persistent_breaker(self):
        self.orca.outcomes = ["failed"] * 3
        job = self.submit(max_checks=3)
        self.assertEqual(job["status"], "circuit_broken")
        self.assertEqual([a["route"] for a in job["attempts"]], ROUTES[:3])
        self.assertEqual(self.resume(job)["status"], "circuit_broken")
        self.assertEqual(self.submit()["status"], "duplicate")
        self.assertEqual(len(self.orca.starts), 3)

    def test_failed_or_cancelled_tasks_are_final_even_if_eligible_by_exit(self):
        self.orca.outcomes = ["failed"] * 2
        for i, (value, status) in enumerate((("cancelled", "cancelled"), ("test failed", "task_failed"))):
            def settle(command, row):
                if command == "task-list":
                    row["tasks"][0].update(result=value, status="failed")
            self.orca.change = settle
            result = self.submit(spec=self.args["spec"] + str(i), max_checks=1, replay_safe=True)
            self.assertEqual(result["status"], status)
            self.assertEqual(self.resume(result)["status"], status)
        self.assertEqual(len(self.orca.starts), 2)

    def test_runtime_interruption_requires_both_safe_replay_and_change(self):
        self.orca.outcomes = ["ready"] * 3
        unsafe = self.submit()
        self.orca.stopped = True
        self.assertEqual(self.resume(unsafe, cause_changed_for="ctx_1")["status"], "replay_unsafe")
        safe = self.submit(replay_safe=True, spec=self.args["spec"] + " safe")
        self.orca.stopped = True
        self.assertEqual(self.resume(safe)["status"], "interrupted")
        self.assertEqual(self.resume(safe, cause_changed_for="ctx_2")["status"], "ready")
        self.assertEqual(len(self.orca.starts), 3)

    def test_remote_lost_stale_mismatch_and_external_effects(self):
        self.orca.outcomes = ["failed"]
        result = self.submit(replay_safe=True)
        for command, change, status in (
            ("worker-show", lambda r: r.update(observation=dict(status="live")), "exit_unconfirmed"),
            ("worker-show", lambda r: r["projection"].update(liveness=dict(verdict="unverifiable")), "exit_unconfirmed"),
            ("worker-show", lambda r: r["dispatch"].update(hostScope=dict(kind="remote")), "blocked"),
            ("worker-show", lambda r: r["projection"].update(dispatchId="ctx_other"), "blocked"),
            ("worker-show", lambda r: r["projection"].update(host=dict(kind="paired")), "blocked"),
            ("worker-show", lambda r: r["worker"]["startOptions"]["launch"]["effective"].update(agent="other"), "blocked"),
            ("worker-show", lambda r: r["worker"].update(state="stop_unknown"), "unsettled"),
            ("worker-show", lambda r: r["worker"].update(effects=None), "effects_unknown"),
            ("worker-show", lambda r: r["observation"].update(agentWait={"type": "prompt"}), "needs_attention"),
            ("dispatch-show", lambda r: r["dispatch"].update(id="ctx_newer"), "blocked"),
            ("task-list", lambda r: r["tasks"][0].update(spec="different"), "blocked"),
            ("task-list", lambda r: r["tasks"][0].update(status="blocked"), "unsettled"),
            ("worker-show", lambda r: r["worker"].update(effects=[dict(kind="setup", action="run")]), "external_effects"),
        ):
            with self.subTest(command=command, status=status):
                self.orca.change = lambda name, row: change(row) if name == command else None
                self.assertEqual(self.resume(result)["status"], status)
        self.assertEqual(len(self.orca.starts), 1)

    def test_concurrent_submissions(self):
        reached = threading.Barrier(2, timeout=5)
        self.orca.change = lambda name, row: reached.wait() if name == "models" else None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.submit(), range(2)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(len(self.orca.starts), 1)

    def test_concurrent_recovery(self):
        self.orca.outcomes = ["failed", "ready"]
        job = self.submit()
        reached = threading.Barrier(2, timeout=5)
        self.orca.change = lambda name, row: reached.wait() if name == "dispatch-show" else None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.resume(job), range(2)))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(len(self.orca.starts), 2)

    def test_retry_confirmation_cannot_override_cancellation_race(self):
        self.orca.outcomes = ["failed"]
        job = self.submit()

        def cancel(command, row):
            if command == "task-list" and self.orca.calls.count(command) == 2:
                row["tasks"][0].update(status="failed", result="cancelled")

        self.orca.change = cancel
        result = self.resume(job, cause_changed_for="ctx_1")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(self.orca.starts), 1)

    def test_start_and_show_evidence_are_both_required(self):
        def unsafe(command, row):
            if command == "worker-start":
                row["effects"] = [dict(kind="setup", action="run")]

        self.orca.outcomes = ["failed"]
        self.orca.change = unsafe
        result = self.submit(replay_safe=True, max_checks=1)
        self.assertEqual(result["status"], "external_effects")
        self.assertEqual(len(self.orca.starts), 1)

    def test_recover_refuses_workspace_and_release_drift(self):
        self.orca.outcomes = ["failed"]
        job = self.submit()
        with patch.dict(self.orca.tree, id="other"):
            self.assertEqual(self.resume(job)["reason"], "workspace_changed")
        self.worker.write_text("changed", encoding="utf-8")
        self.assertEqual(self.resume(job)["reason"], "worker_changed")
        self.assertEqual(len(self.orca.starts), 1)

    def test_retry_cannot_adopt_another_task_or_a_prior_dispatch(self):
        self.orca.outcomes = ["failed", "ready"]
        job = self.submit()

        def redirect(command, row):
            if command == "worker-start":
                row["taskId"] = "task_redirected"

        self.orca.change = redirect
        result = self.resume(job)
        self.assertEqual(result["status"], "transport_unknown")
        self.assertEqual(result["task_id"], "task_demo")
        self.assertEqual(result["attempts"][-1]["reason"], "retry_identity_mismatch")
        self.assertEqual(self.resume(job)["status"], "transport_unknown")
        self.assertEqual(len(self.orca.starts), 2)

    def test_preexisting_breaker_and_cli_refusal(self):
        self.orca.outcomes = ["failed", (1, b'{"ok":false,"error":{"code":"circuit_broken"}}')]

        def breaker(command, row):
            if command == "worker-show":
                row["dispatch"]["failureCount"] = 3
            elif command == "dispatch-show":
                row["dispatch"]["failure_count"] = 3

        self.orca.change = breaker
        self.assertEqual(self.submit(max_checks=1)["status"], "circuit_broken")
        second = self.submit(spec=self.args["spec"] + " other")
        self.assertEqual(self.resume(second)["status"], "circuit_broken")
        self.assertEqual(len(self.orca.starts), 2)

    def test_preflight_and_recovery_refuse_invalid_catalog_and_host(self):
        def mismatch(command, row):
            if command == "models":
                row["agent"] = "other"
            if command == "dispatch-show":
                row["dispatch"]["host_scope"] = '{"kind":"paired"}'

        self.orca.change = mismatch
        self.assertEqual(self.submit()["reason"], "agent_mismatch")
        self.orca.change = lambda command, result: None
        self.orca.outcomes = ["failed"]
        job = self.submit()
        self.orca.change = mismatch
        self.assertEqual(self.resume(job)["reason"], "host_scope_changed")
        self.assertEqual(len(self.orca.starts), 1)
