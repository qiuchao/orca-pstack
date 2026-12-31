import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orca_pstack.policy import ROLES, project_root, routes


RELEASE = Path(__file__).resolve().parents[1]
FEATURE = "feature, refactoring"
PANELS = ("arena runners", "arena cross-judge pool", "interrogate reviewers")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class PolicyTest(unittest.TestCase):
    def setUp(self):
        scratch = RELEASE / ".harness" / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / ".git").mkdir()
        self.marker = self.root / ".pstack" / "project.json"
        self.local = self.root / ".pstack" / "models.json"
        write(self.marker, {"enabled": True})

    def test_nearest_git_root_wins_even_if_disabled(self):
        inner = self.root / "child"
        deep = inner / "src"
        deep.mkdir(parents=True)
        marker = inner / ".pstack" / "project.json"
        write(marker, {"enabled": False})
        self.assertEqual(project_root(deep), self.root)
        (inner / ".git").mkdir()
        self.assertIsNone(project_root(deep))
        write(marker, {"enabled": True})
        self.assertEqual(project_root(deep), inner)
        with self.assertRaisesRegex(ValueError, "enabled project root"):
            routes(RELEASE, deep, FEATURE)

    def test_worktree_without_marker_never_inherits_parent(self):
        other = self.root / "worktree"
        (other / "src").mkdir(parents=True)
        (other / ".git").write_text("gitdir: ../.git/worktrees/other\n", encoding="utf-8")
        self.assertIsNone(project_root(other / "src"))
        write(other / ".pstack" / "project.json", {"enabled": True})
        self.assertEqual(project_root(other / "src"), other)
        self.assertTrue(routes(RELEASE, other, FEATURE))

    def test_plain_folder_only_opts_in_itself(self):
        # The scratch directory itself lives inside a checkout. Hide its Git markers.
        with patch.object(Path, "lstat", side_effect=FileNotFoundError):
            self.assertEqual(project_root(self.root), self.root)
            self.assertIsNone(project_root(self.root / ".pstack"))
            self.assertIsNone(project_root(self.root / "missing"))

    def test_recheck_before_reading_any_models(self):
        root = project_root(self.root)
        self.marker.write_text('{"enabled": false}', encoding="utf-8")
        reads = []
        read = Path.read_text

        def record(path, *args, **kwargs):
            reads.append(path)
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", record):
            self.assertIsNone(project_root(root))
            with self.assertRaisesRegex(ValueError, "enabled project root"):
                routes(self.root, root, FEATURE)
        self.assertEqual(reads, [self.marker, self.marker])

    def test_invalid_marker_is_diagnosed(self):
        write(self.marker, {})
        self.assertIsNone(project_root(self.root))
        for raw in ('{"enabled":1}', '{"enabled":"true"}', '{"enabled":null}',
                    '{"enabled":false,"enabled":true}', '{"enabled":true,"other":NaN}', '[]', '{'):
            with self.subTest(raw=raw):
                self.marker.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "project.json"):
                    project_root(self.root)

    def test_project_files_must_belong_to_root(self):
        other = self.root / "other" / ".pstack"
        resolve = Path.resolve

        def redirected(path):
            return other / path.name if path == target else resolve(path)

        for target in (self.marker, self.local):
            with self.subTest(target=target), patch.object(Path, "resolve", redirected):
                with self.assertRaisesRegex(ValueError, "expected a file in this project"):
                    routes(RELEASE, self.root, FEATURE)

    def test_public_config_covers_upstream_roles_and_ordered_backups(self):
        expected = {FEATURE, "bug-fix", "perf-issue", "hillclimb", "judgment and prose",
                    "swarm workers", *PANELS}
        self.assertCountEqual(ROLES, expected)
        config = json.loads((RELEASE / "config" / "models.json").read_text(encoding="utf-8"))
        for role in ROLES:
            seats = config["roles"][role].get("seats", {"0": {}})
            if role in PANELS:
                self.assertGreaterEqual(len(seats), 2)
            for seat in range(len(seats)):
                with self.subTest(role=role, seat=seat):
                    ordered = routes(RELEASE, self.root, role, seat)
                    self.assertGreaterEqual(len(ordered), 2)
                    for entry in ordered:
                        self.assertEqual(set(entry), {"agent", "model", "effort", "vendor"})
                        self.assertTrue(all(isinstance(s, str) and s for s in entry.values()))
                    blocked = (ordered[0]["vendor"].upper(),)
                    remaining = routes(RELEASE, self.root, role, seat, blocked)
                    self.assertEqual(remaining, ordered[1:])

    def test_alias_and_role_overrides_do_not_leak_between_projects(self):
        base = routes(RELEASE, self.root, FEATURE)
        other = self.root / "other"
        (other / ".git").mkdir(parents=True)
        write(other / ".pstack" / "project.json", {"enabled": True})
        write(self.local, {
            "aliases": {"codex": {"model": "another-model"}},
            "roles": {FEATURE: {"primary": {"effort": "low"}, "fallbacks": ["gemini"]}},
        })
        changed = routes(RELEASE, self.root, FEATURE)
        self.assertEqual(changed, [base[0] | {"model": "another-model", "effort": "low"}, base[2]])
        self.assertEqual(routes(RELEASE, self.root, "bug-fix")[0]["model"], "another-model")
        self.assertEqual(routes(RELEASE, other, FEATURE), base)
        write(self.local, {"roles": {FEATURE: {"fallbacks": []}}})
        self.assertEqual(routes(RELEASE, self.root, FEATURE), base[:1])

    def test_sparse_seat_patch_retains_other_seats_and_fields(self):
        for role in PANELS:
            with self.subTest(role=role):
                first = routes(RELEASE, self.root, role, 0)
                second = routes(RELEASE, self.root, role, 1)
                write(self.local, {"roles": {role: {"seats": {
                    "1": {"primary": {"effort": "low"}, "fallbacks": [second[-1]]},
                }}}})
                self.assertEqual(routes(RELEASE, self.root, role, 0), first)
                self.assertEqual(routes(RELEASE, self.root, role, 1),
                                 [second[0] | {"effort": "low"}, second[-1]])

    def test_exclude_author_and_used_vendor_or_report_exhaustion(self):
        role = "arena cross-judge pool"
        ordered = routes(RELEASE, self.root, role)
        exclude = (ordered[0]["vendor"], ordered[1]["vendor"])
        self.assertEqual(routes(RELEASE, self.root, role, excluded=exclude), ordered[2:])
        with self.assertRaisesRegex(ValueError, "no eligible candidate"):
            routes(RELEASE, self.root, role, excluded=tuple(e["vendor"] for e in ordered))

    def test_exclude_agent_model_or_every_alias_of_a_vendor(self):
        base = routes(RELEASE, self.root, FEATURE)
        exclude = (base[0]["agent"], base[1]["model"])
        self.assertEqual(routes(RELEASE, self.root, FEATURE, excluded=exclude), base[2:])
        alternate = base[0] | {"agent": "another-agent", "model": "another-model"}
        write(self.local, {
            "aliases": {"alternate": alternate},
            "roles": {FEATURE: {"fallbacks": ["alternate", "claude"]}},
        })
        self.assertEqual(routes(RELEASE, self.root, FEATURE, excluded=("openai",)), [base[1]])

    def test_seat_exhaustion_does_not_borrow_from_another_seat(self):
        role = "interrogate reviewers"
        write(self.local, {"roles": {role: {"seats": {"0": {"fallbacks": []}}}}})
        with self.assertRaisesRegex(ValueError, "no eligible candidate"):
            routes(RELEASE, self.root, role, 0, ("openai",))
        self.assertTrue(routes(RELEASE, self.root, role, 1, ("openai",)))

    def test_invalid_request(self):
        for role, seat in (("feature", 0), (FEATURE, 1), (FEATURE, True), (PANELS[0], -1),
                           (PANELS[0], 99), (PANELS[0], "0")):
            with self.subTest(role=role, seat=seat), self.assertRaises(ValueError):
                routes(RELEASE, self.root, role, seat)
        for excluded in ("openai", (None,), (" ",)):
            with self.subTest(excluded=excluded), self.assertRaises(ValueError):
                routes(RELEASE, self.root, FEATURE, excluded=excluded)

    def test_reject_malformed_models_even_in_other_roles(self):
        for bad in (
            {"unexpected": True}, {"roles": {"retired": {}}}, {"aliases": []},
            {"aliases": {"broken": {"model": "partial"}}},
            {"aliases": {"codex": {"vendor": " "}}},
            {"roles": {FEATURE: {"fallbacks": "codex"}}},
            {"roles": {FEATURE: {"fallbacks": ["unknown"]}}},
            {"roles": {FEATURE: {"primary": {"effort": 1}}}},
            {"roles": {FEATURE: {"primary": {"extra": True}}}},
            {"roles": {FEATURE: {"seats": {}}}},
            {"roles": {PANELS[0]: {"seats": []}}},
            {"roles": {PANELS[0]: {"seats": {"01": {}}}}},
            {"roles": {PANELS[0]: {"seats": {"9": {"primary": "codex"}}}}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                write(self.local, bad)
                routes(RELEASE, self.root, "bug-fix")

    def test_duplicate_keys_candidates_and_panel_primaries(self):
        self.local.write_text('{"roles":{},"roles":{}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            routes(RELEASE, self.root, FEATURE)
        for role, bad in (
            (FEATURE, {"fallbacks": ["codex"]}),
            (FEATURE, {"fallbacks": ["claude", "claude"]}),
            (PANELS[0], {"seats": {"1": {"primary": "codex", "fallbacks": ["gemini"]}}}),
        ):
            write(self.local, {"roles": {role: bad}})
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "duplicate"):
                routes(RELEASE, self.root, role)

    def test_required_release_and_optional_project_files(self):
        path = self.root / "config" / "models.json"
        with self.assertRaisesRegex(ValueError, "models.json"):
            routes(self.root, self.root, FEATURE)
        route = {"agent": "custom", "model": "custom/model", "effort": "low", "vendor": "example"}
        write(path, {"roles": {FEATURE: {"primary": route}}})
        self.assertEqual(routes(self.root, self.root, FEATURE), [route])
        write(self.local, {"roles": {FEATURE: {"primary": {"effort": "high"}}}})
        self.assertEqual(routes(self.root, self.root, FEATURE), [route | {"effort": "high"}])
        path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "models.json"):
            routes(self.root, self.root, FEATURE)
