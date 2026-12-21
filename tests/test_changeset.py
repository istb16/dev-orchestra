"""``changeset.classify``: the kinds of a change set, in order (T4 plan, 1.2; T-P5)."""

from __future__ import annotations

import os
import sys
import unittest

from helpers import IsolatedCase, has_git, mock_writing
from test_stages_build import PLAN, ImplementCase

from orchestra import changeset, home_state
from orchestra import workspace as ws

FILES = {"lib.py": "a = 1\n", "app.py": "b = 1\n", "run.sh": "echo hi\n"}


class Named:
    """A protected set of one name, folded."""

    def reason(self, path: str) -> str:
        return "test" if path.casefold() == "secret.cfg" else ""


class ClassifyCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.init_git_repo()
        for name, text in FILES.items():
            self.write(name, text)
        self.base = self.tree()

    def tree(self) -> str:
        written = ws.write_tree_or_error(self.project, [])
        self.assertTrue(written.tree, written.error)
        return str(written.tree)

    def classify(self, kind: str, **sets: changeset.PathSet) -> changeset.Classified:
        return changeset.classify(
            self.project, self.project, self.base, self.tree(), [], [], Named(), kind, **sets
        )

    def kind_of(self, found: changeset.Classified) -> str:
        return found.hit[0] if found.hit else ""

    def path(self, name: str) -> str:
        return os.path.join(self.project, name)


class TestKinds(ClassifyCase):
    def test_modify_and_add_pass_with_no_set(self):
        self.write("lib.py", "a = 2\n")
        self.write("new.py", "c = 1\n")
        found = self.classify("implement")
        self.assertIsNone(found.hit)
        self.assertEqual(sorted(found.changed), ["lib.py", "new.py"])

    def test_protected_even_in_scope(self):
        self.write("Secret.cfg", "x\n")
        found = self.classify("fix", allowed=changeset.PathSet.of(["Secret.cfg"]))
        self.assertEqual(self.kind_of(found), "protected")

    def test_fix_stops_on_a_rename(self):
        os.replace(self.path("lib.py"), self.path("lib2.py"))
        found = self.classify("fix", allowed=changeset.PathSet.of(["lib.py", "lib2.py"]))
        self.assertEqual(found.hit, ("rename", ["lib.py renamed to lib2.py"]))

    def test_fix_stops_on_a_delete(self):
        os.remove(self.path("app.py"))
        found = self.classify("fix", allowed=changeset.PathSet.of(["app.py"]))
        self.assertEqual(found.hit, ("delete", ["app.py deleted"]))

    @unittest.skipUnless(sys.platform != "win32", "POSIX modes")
    def test_fix_stops_on_a_mode_change(self):
        os.chmod(self.path("run.sh"), 0o755)
        found = self.classify("fix", allowed=changeset.PathSet.of(["run.sh"]))
        self.assertEqual(self.kind_of(found), "mode")

    def test_implement_passes_rename_and_delete_inside_the_set(self):
        os.replace(self.path("lib.py"), self.path("lib2.py"))
        os.remove(self.path("app.py"))
        inside = changeset.PathSet.of(["lib.py", "lib2.py", "app.py"])
        self.assertIsNone(self.classify("implement", approved=inside).hit)
        self.assertIsNone(self.classify("unit", approved=inside).hit)
        found = self.classify("implement", approved=changeset.PathSet.of(["lib.py", "app.py"]))
        self.assertEqual(self.kind_of(found), "outside-plan")
        assert found.hit is not None
        self.assertTrue(any("lib2.py" in line for line in found.hit[1]), found.hit)

    @unittest.skipUnless(sys.platform != "win32", "POSIX modes")
    def test_a_mode_change_outside_the_set_is_outside_plan(self):
        os.chmod(self.path("run.sh"), 0o755)
        outside = self.classify("implement", approved=changeset.PathSet.of(["lib.py"]))
        self.assertEqual(self.kind_of(outside), "outside-plan")
        self.assertIsNone(self.classify("implement", approved=changeset.PathSet.of(["run.sh"])).hit)

    def test_fix_rejects_out_of_scope_modify_and_add(self):
        self.write("lib.py", "a = 2\n")
        self.write("app.py", "b = 2\n")
        self.write("config.yml", "k: v\n")
        found = self.classify("fix", allowed=changeset.PathSet.of(["lib.py"]))
        self.assertIsNone(found.hit)
        self.assertEqual(
            sorted((change.path, change.kind) for change in found.rejected),
            [("app.py", "modify"), ("config.yml", "add")],
        )

    def test_a_new_link(self):
        try:
            os.symlink("lib.py", self.path("link.py"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assertEqual(self.classify("implement").hit, ("symlink", ["link.py is a link"]))

    def test_an_unreadable_tree(self):
        found = changeset.classify(self.project, self.project, self.base, "0" * 40, [], [], Named(), "fix")
        self.assertEqual(self.kind_of(found), "unreadable")

    def test_an_unknown_run_kind(self):
        with self.assertRaises(ValueError):
            self.classify("deploy")


class TestPathSet(unittest.TestCase):
    def test_globs_dirs_and_literals(self):
        """``*`` crosses ``/``; a directory matches by prefix; a literal by equality."""
        found = changeset.PathSet.of(["src/*.py", "docs/", "lib.py", "./x.py"])
        self.assertEqual(found.literal, ("lib.py", "x.py"))
        for path, covered in (
            ("src/a.py", True),
            ("src/sub/b.py", True),
            ("srcx/a.py", False),
            ("docs/x/y.md", True),
            ("docsx.md", False),
            ("lib.py", True),
            ("lib.pyc", False),
        ):
            with self.subTest(path=path):
                self.assertEqual(found.covers(path), covered)

    def test_a_literal_folds_case_only_where_the_filesystem_does(self):
        self.assertEqual(changeset.PathSet.of(["Lib.py"]).covers("lib.py"), changeset.case_folding())


class TestRefWinsOverOutsidePlan(ImplementCase):
    def test_ref_wins_over_outside_plan(self):
        """T-P5: a commit plus an out-of-plan edit in one run is a ``ref`` stop, and one stop only."""
        self.approve(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n", "other.py": "y\n"}, commit=True)
        with self.git_spy() as spy, mock_writing():
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assert_stopped("ref", spy)


class TestStopKinds(unittest.TestCase):
    def test_home_state_records_each_change_set_kind(self):
        self.assertEqual(home_state.STOP_KINDS, ("ref", "workflow", "survivor", *changeset.KINDS))
        self.assertNotIn("denied", home_state.STOP_KINDS)


if __name__ == "__main__":
    unittest.main()
