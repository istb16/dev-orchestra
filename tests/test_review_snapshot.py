"""The code snapshot's own git calls run nothing the repository names (T5 PR 1)."""

from __future__ import annotations

import os
import sys
import unittest

from helpers import IsolatedCase, has_git

from orchestra import review
from orchestra import workspace as ws


@unittest.skipUnless(has_git(), "git is required")
class Snapshot(IsolatedCase):
    def sentinel(self, name: str) -> "tuple[str, str]":
        """A command that writes a file outside the repository when it runs, and that file's path."""
        path = os.path.join(self.tmp, name).replace(os.sep, "/")
        program = os.path.join(self.tmp, name + ".py").replace(os.sep, "/")
        with open(program, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("open(%r, 'w').close()\n" % path)
        return '"%s" "%s"' % (sys.executable.replace(os.sep, "/"), program), path

    def test_diff_external_not_run(self):
        """``diff.external`` and a textconv driver of the repository write sentinels: neither runs."""
        self.init_git_repo()
        external, external_ran = self.sentinel("external")
        textconv, textconv_ran = self.sentinel("textconv")
        self.write(".gitattributes", "*.py diff=evil\n")
        self.write("app.py", "def f():\n    return 1\n")
        self.commit_all("base")
        self.git("config", "diff.external", external)
        self.git("config", "diff.evil.textconv", textconv)
        self.write("app.py", "def f():\n    return 2\n")
        self.write("new.py", "x = 1\n")
        # The drivers are live: a plain ``git diff`` runs the external one.
        self.git("diff", "HEAD")
        self.assertTrue(os.path.exists(external_ran), "the driver this test relies on does not run")
        os.remove(external_ran)

        workspace = self.cli_workspace()
        scope = review.ScopeRequest(30_000, review.DEFAULT_EXCLUDE)
        review.create_snapshot(workspace, surrounding="enclosing", scope=scope)
        self.assertFalse(os.path.exists(external_ran), "diff.external ran")
        self.assertFalse(os.path.exists(textconv_ran), "the textconv driver ran")
        diff = ws.read_text(workspace.snapshot_path)
        self.assertIn("+    return 2", diff)
        self.assertIn("+x = 1", diff)


if __name__ == "__main__":
    unittest.main()
