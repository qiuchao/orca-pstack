import io
import json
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
        temp = ROOT / ".harness/tmp"
        temp.mkdir(parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=temp)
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
