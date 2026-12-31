import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from orca_pstack import releases
from scripts import sync_upstream as sync


ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
EXECUTABLE = "scripts/example.sh"


def upstream():
    plugin = b'{"name":"pstack","license":"MIT","version":"1.0.0"}'
    return {
        "plugin.json": plugin,
        ".cursor-plugin/plugin.json": plugin,
        "LICENSE": (ROOT / releases.UPSTREAM / "LICENSE").read_bytes(),
        "agents/poteto-agent.md": b"name: poteto-agent\n",
        "agents/comment-sicko.md": b"name: comment-sicko\n",
        "skills/poteto-mode/SKILL.md": b"name: poteto-mode\n",
        "skills/poteto-mode/worker.md": b"Worker\n",
        "skills/poteto-mode/playbooks/feature.md": b"### Feature\n",
        "skills/poteto-mode/playbooks/bug-fix.md": b"### Bug fix\n",
        EXECUTABLE: b"#!/bin/sh\n",
        "asset": b"\x00\x01\xff\r\n",
    }


def archive(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.comment = COMMIT.encode()
        z.writestr(f"plugins-{COMMIT}/other/plugin.json", b"{}")
        for name, content in files.items():
            entry = zipfile.ZipInfo(f"plugins-{COMMIT}/pstack/{name}")
            entry.filename = entry.orig_filename  # Keep even invalid Windows separators on disk.
            entry.external_attr = (0o100755 if name == EXECUTABLE else 0o100644) << 16
            z.writestr(entry, content)
    data.seek(0)
    return data


class Sandbox(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".harness" / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(work.cleanup)
        self.source = Path(work.name) / "source"
        self.source.mkdir()
        self.files = upstream()
        self.lock = releases.upstream_lock(self.files, COMMIT, [EXECUTABLE])
        sync.publish(self.source, self.files, self.lock)


class SourceTests(Sandbox):
    def test_vendored_tree_matches_lock_offline(self):
        lock = releases.verify_upstream(ROOT)
        self.assertRegex(lock["tree"], r"^[a-f0-9]{40}$")

    def test_sync_keeps_only_pstack_and_checks_requested_commit(self):
        with patch.object(sync, "urlopen", return_value=archive(self.files)) as fetch:
            self.assertEqual(sync.fetch(COMMIT), (self.files, self.lock))
            fetch.assert_called_once_with(
                f"https://codeload.github.com/cursor/plugins/zip/{COMMIT}", timeout=60
            )
        with patch.object(sync, "urlopen", return_value=archive(self.files)):
            with self.assertRaisesRegex(ValueError, "requested commit"):
                sync.fetch("b" * 40)
        with self.assertRaises(ValueError):
            sync.fetch("HEAD")

    def test_sync_rejects_unsafe_or_ambiguous_archive_entries(self):
        for name in ("../other", "/other", "C:other", "a\\b", ".git/config", "nul.txt", "ASSET"):
            with self.subTest(name=name), patch.object(
                sync, "urlopen", return_value=archive({**self.files, name: b"x"})
            ):
                with self.assertRaises(ValueError):
                    sync.fetch(COMMIT)

    def test_reject_incompatible_upstream_even_before_locking(self):
        for name, value in (
            ("LICENSE", b""), ("plugin.json", b"{}"), (".cursor-plugin/plugin.json", b"[]"),
            ("skills/poteto-mode/worker.md", b""),
            ("skills/poteto-mode/playbooks/feature.md", b"### Renamed"),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                releases.upstream_lock({**self.files, name: value}, COMMIT, [])

    def test_source_edits_block_verify_and_sync(self):
        script = self.source / releases.UPSTREAM / EXECUTABLE
        script.write_bytes(self.files[EXECUTABLE].replace(b"\n", b"\r\n"))
        with self.assertRaises(ValueError):
            releases.verify_upstream(self.source)
        with self.assertRaises(ValueError):
            sync.publish(self.source, self.files, self.lock)
        self.assertIn(b"\r\n", script.read_bytes())

    def test_lock_binds_commit_tree_and_modes(self):
        for key, value in (("commit", "b" * 40), ("tree", "c" * 40), ("executables", [])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                (self.source / releases.LOCK).write_text(json.dumps({**self.lock, key: value}))
                releases.verify_upstream(self.source)

    def test_interrupted_sync_restores_old_tree_before_retry(self):
        files = {**self.files, "added": b"new"}
        lock = releases.upstream_lock(files, "b" * 40, [EXECUTABLE])
        with patch.object(sync.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            sync.publish(self.source, files, lock)
        self.assertEqual(releases.verify_upstream(self.source), self.lock)
        sync.publish(self.source, files, lock)
        self.assertEqual(releases.verify_upstream(self.source), lock)


class ReleaseTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.home = self.source.parent / "test home"
        for name, data in {
            "LICENSE": b"License\n",
            "orca_pstack/__init__.py": b"",
            "orca_pstack/__main__.py": b"raise AssertionError('must never run')\n",
            "orca_pstack/releases.py": b"# example\n",
            "orca_pstack/runtime.py": b"# runtime\n",
            "orca_pstack/policy.py": b"# policy\n",
            "orca_pstack/dispatch.py": b"# dispatch\n",
            "orca_pstack/_dispatch_cli.py": b"# cli\n",
            "orca_pstack/lifecycle.py": b"# lifecycle\n",
            "orca_pstack/__pycache__/local.pyc": b"cache",
            "config/defaults.json": b"{}",
            "config/models.json": b"{}",
            "adapters/orca/guide.md": b"Original",
            "adapters/orca/runtime.md": b"Runtime",
            "adapters/orca/bot.md": b"Bot",
            "ignored/local.txt": b"outside release",
        }.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.guide = self.source / "adapters/orca/guide.md"
        self.config = self.source / "config/defaults.json"

    def test_offline_install_retains_exact_files_and_excludes_caches(self):
        with self.assertRaises(FileNotFoundError):
            releases.current(self.home)
        with patch("socket.create_connection", side_effect=AssertionError):
            self.assertIsNone(releases.verify(self.source))
            root = releases.install(self.source, self.home)
            self.assertEqual(releases.current(self.home), root)
            self.assertIsNone(releases.verify(root))
        self.assertEqual(root.parent, self.home / "versions")
        self.assertRegex(root.name, r"^[a-f0-9]{64}$")
        for path in self.source.rglob("*"):
            if not path.is_file():
                continue
            installed = root / path.relative_to(self.source)
            if path.suffix in (".pyc", ".txt"):
                self.assertFalse(installed.exists())
            else:
                self.assertEqual(installed.read_bytes(), path.read_bytes())
        if os.name != "nt":
            self.assertTrue(os.access(root / releases.UPSTREAM / EXECUTABLE, os.X_OK))

    def test_update_pins_whole_release_and_rollback_skips_repeat_installs(self):
        first = releases.install(self.source, self.home)
        self.guide.write_bytes(b"New guide")
        second = releases.install(self.source, self.home)
        self.config.write_bytes(b'{"mode":"custom"}')
        third = releases.install(self.source, self.home)
        (self.source / "orca_pstack/__init__.py").write_bytes(b"x = 2\n")
        fourth = releases.install(self.source, self.home)
        self.assertEqual(len({first, second, third, fourth}), 4)
        self.assertEqual((first / "adapters/orca/guide.md").read_bytes(), b"Original")
        self.assertEqual((second / "config/defaults.json").read_bytes(), b"{}")
        self.assertEqual(releases.install(self.source, self.home), fourth)
        for expected in (third, second, first):
            self.assertEqual(releases.rollback(self.home), expected)
            self.assertEqual(releases.current(self.home), expected)
        with self.assertRaisesRegex(ValueError, "No earlier"):
            releases.rollback(self.home)
        self.assertEqual(releases.current(self.home), first)
        self.assertTrue(fourth.is_dir())

    def test_incompatible_source_fails_before_publishing(self):
        first = releases.install(self.source, self.home)
        for name, bad in (
            ("config/defaults.json", b"{"),
            ("orca_pstack/__main__.py", b"bad ="),
            ("upstream/pstack/asset", b"edited"),
        ):
            path = self.source / name
            original = path.read_bytes()
            path.write_bytes(bad)
            with self.subTest(name=name), self.assertRaises(ValueError):
                releases.install(self.source, self.home)
            path.write_bytes(original)
        for guide in self.guide.parent.iterdir():
            guide.unlink()
        with self.assertRaisesRegex(ValueError, "Empty release component"):
            releases.install(self.source, self.home)
        self.assertEqual(releases.current(self.home), first)
        self.assertEqual(list(first.parent.iterdir()), [first])

    def test_missing_runtime_files_never_activate_or_advance_history(self):
        first = releases.install(self.source, self.home)
        self.guide.write_bytes(b"Updated")
        second = releases.install(self.source, self.home)
        state = self.home / "state.json"
        history = state.read_bytes()
        for name in ("orca_pstack/runtime.py", "adapters/orca/runtime.md", "adapters/orca/bot.md",
                     "orca_pstack/policy.py", "orca_pstack/dispatch.py", "orca_pstack/_dispatch_cli.py",
                     "orca_pstack/lifecycle.py", "config/models.json"):
            entry = self.source / name
            original = entry.read_bytes()
            entry.unlink()
            for target in (self.home, self.home.parent / "new install"):
                with self.subTest(name=name, target=target), self.assertRaisesRegex(ValueError, name):
                    releases.install(self.source, target)
            entry.write_bytes(original)
        self.assertEqual(state.read_bytes(), history)
        self.assertEqual(releases.current(self.home), second)
        self.assertEqual(releases.install(self.source, self.home), second)
        self.assertEqual(releases.rollback(self.home), first)

    def test_corrupt_installed_content_blocks_reuse_and_rollback(self):
        first = releases.install(self.source, self.home)
        (first / "adapters/orca/guide.md").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            releases.current(self.home)
        with self.assertRaises(ValueError):
            releases.install(self.source, self.home)
        self.guide.write_bytes(b"new")
        second = releases.install(self.source, self.home)
        with self.assertRaises(ValueError):
            releases.rollback(self.home)
        self.assertEqual(releases.current(self.home), second)

    def test_failed_install_or_pointer_write_is_retryable(self):
        first = releases.install(self.source, self.home)
        self.guide.write_bytes(b"new")
        with patch.object(releases, "_write", side_effect=OSError), self.assertRaises(OSError):
            releases.install(self.source, self.home)
        self.assertEqual(list(first.parent.iterdir()), [first])
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            releases.install(self.source, self.home)
        self.assertEqual(releases.current(self.home), first)
        second = releases.install(self.source, self.home)
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            releases.rollback(self.home)
        self.assertEqual(releases.current(self.home), second)
        self.assertEqual(releases.rollback(self.home), first)

    def test_invalid_history_blocks_traversal_and_replacement(self):
        releases.install(self.source, self.home)
        state = self.home / "state.json"
        for data in (b'{"history":["../source"]}', b"{", b'{"history":[false]}'):
            state.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                releases.current(self.home)
            with self.assertRaises(ValueError):
                releases.install(self.source, self.home)
            self.assertEqual(state.read_bytes(), data)

    def test_refuse_linked_release_files(self):
        link = self.source / "config/linked-directory"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(self.guide.parent), str(link))
        else:
            link.symlink_to(self.guide.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Links"):
            releases.install(self.source, self.home)
        self.assertFalse(self.home.exists())

    def test_lock_error_other_than_contention_propagates(self):
        self.home.mkdir()
        operation = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        error = OSError(errno.EBADF, "bad descriptor")
        with patch(operation, side_effect=error) as lock, self.assertRaises(OSError) as caught:
            with releases._locked(self.home):
                self.fail("Entered the critical section without the lock")
        self.assertIs(caught.exception, error)
        lock.assert_called_once()

    def test_lock_released_on_exception_and_process_exit(self):
        self.home.mkdir()
        code = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from orca_pstack.releases import _locked\n"
            "with _locked(Path(sys.argv[1])):\n"
            "    os._exit(17)\n"
        )
        child = subprocess.run([sys.executable, "-B", "-c", code, str(self.home)],
                               cwd=ROOT, capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 17, child.stderr)
        with patch.object(releases, "_LOCK_TIMEOUT", 1):
            with self.assertRaises(KeyboardInterrupt), releases._locked(self.home):
                raise KeyboardInterrupt
            with releases._locked(self.home):
                self.assertTrue((self.home / ".release.lock").is_file())

    def test_competing_processes_keep_both_installations(self):
        second = self.source.parent / "second"
        shutil.copytree(self.source, second)
        (second / "adapters/orca/guide.md").write_bytes(b"Another guide")
        code = (
            "from orca_pstack.releases import install\n"
            "from pathlib import Path\n"
            "import sys\n"
            "print(install(Path(sys.argv[1]), Path(sys.argv[2])).name)"
        )
        children = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", code, str(source), str(self.home)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for source in (self.source, second)
        ]
        results = [child.communicate(timeout=30) for child in children]
        self.assertEqual([child.returncode for child in children], [0, 0], results)
        installed = {stdout.strip() for stdout, _ in results}
        self.assertEqual(len(installed), 2)
        self.assertEqual({releases.current(self.home).name, releases.rollback(self.home).name}, installed)
