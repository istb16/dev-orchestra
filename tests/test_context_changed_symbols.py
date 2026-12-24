"""``context.changed_symbols``: what a diff did to each Python symbol (T5 PR 1, 1.1)."""

from __future__ import annotations

import difflib
import unittest
from typing import Any, Dict, List, Tuple

from helpers import IsolatedCase, has_git

from orchestra import context, review, review_scope
from orchestra import workspace as ws

METHODS = (
    "class Box:\n    size = 1\n\n    def get(self):\n        return %d\n\n"
    "    def put(self):\n        return 2\n"
)


def changes(before: str, after: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """``([(symbol, change)], [added symbol])`` between two sources, through a diff of them."""
    lines = difflib.unified_diff(
        before.splitlines(True), after.splitlines(True), "a/m.py" if before else "/dev/null", "b/m.py"
    )
    sides = context.changed_sides("diff --git a/m.py b/m.py\n" + "".join(lines), ["m.py"])["m.py"]
    changed, added = context.changed_symbols(before, after, sides)
    return [(entry["symbol"], entry["change"]) for entry in changed], [entry["symbol"] for entry in added]


class ChangedSymbols(unittest.TestCase):
    def test_branches(self):
        function = "def f(a):\n    return a\n"
        nested = "def outer():\n    def inner():\n        return %d\n    return inner\n"
        cases: List[Tuple[str, str, str, List[Tuple[str, str]], List[str]]] = [
            ("a decorator", function, "@cache\n" + function, [("f", "signature")], []),
            ("the return type", function, function.replace("(a)", "(a) -> int"), [("f", "signature")], []),
            ("an argument", function, function.replace("(a)", "(a, b)"), [("f", "signature")], []),
            ("the bases", "class A:\n    x = 1\n", "class A(B):\n    x = 1\n", [("A", "signature")], []),
            ("the body", function, function.replace("return a", "return -a"), [("f", "body")], []),
            ("a nested function only", nested % 1, nested % 2, [("outer.inner", "body")], []),
            ("a method only", METHODS % 1, METHODS % 3, [("Box.get", "body")], []),
            (
                "a line of the class's own",
                METHODS % 1,
                (METHODS % 1).replace("size = 1", "size = 9"),
                [("Box", "body")],
                [],
            ),
            ("a module name", "LIMIT = 1\nREST = 2\n", "LIMIT = 5\nREST = 2\n", [("LIMIT", "name")], []),
            ("a module name removed", "LIMIT = 1\nREST = 2\n", "REST = 2\n", [("LIMIT", "removed")], []),
            ("a function removed", function + "\n\nX = 1\n", "X = 1\n", [("f", "removed")], []),
            ("a function added", function, function + "\n\ndef g():\n    pass\n", [], ["g"]),
            ("a new file", "", function, [], ["f"]),
        ]
        for name, before, after, changed, added in cases:
            with self.subTest(name=name):
                self.assertEqual(changes(before, after), (changed, added))

    def test_a_source_that_does_not_parse_raises(self):
        with self.assertRaises(SyntaxError):
            changes("def f(:\n    pass\n", "def f():\n    pass\n")


@unittest.skipUnless(has_git(), "git is required")
class InTheScope(IsolatedCase):
    """The branches that need a repository, read from the scope a snapshot freezes."""

    def scope(self, before: Dict[str, str], after: Dict[str, str]) -> Dict[str, Any]:
        self.init_git_repo()
        for path, text in before.items():
            self.write(path, text)
        self.commit_all("base")
        for path, text in after.items():
            self.write(path, text)
        return self.frozen()

    def frozen(self) -> Dict[str, Any]:
        workspace = self.cli_workspace()
        review.create_snapshot(workspace, scope=review.ScopeRequest(30_000, review.DEFAULT_EXCLUDE))
        found = ws.read_json(workspace.scope_path, {}) or {}
        self.assertEqual(found.get("status"), "ok", found)
        return found

    def test_a_rename_is_compared_with_its_old_path(self):
        body = "".join("def f%d():\n    return %d\n\n\n" % (n, n) for n in range(12))
        self.init_git_repo()
        self.write("old.py", body)
        self.commit_all("base")
        self.git("mv", "old.py", "new.py")
        self.write("new.py", body.replace("def f3():\n    return 3", "def f3():\n    return 30"))
        found = self.frozen()
        self.assertEqual(
            [(e["path"], e["symbol"], e["change"]) for e in found["changed"]], [("new.py", "f3", "body")]
        )
        self.assertEqual(found["added"], [])

    def test_an_unparsable_file_is_skipped_by_name(self):
        found = self.scope({"m.py": "def f():\n    pass\n"}, {"m.py": "def f(:\n    pass\n"})
        self.assertEqual(found["skipped"], [{"path": "m.py", "reason": "syntax error"}])
        self.assertEqual(found["changed"], [])

    def test_init_maps_to_class(self):
        self.assertEqual(review_scope.terms_for({"symbol": "Foo.__init__"}), ["Foo"])
        source = "class Foo:\n    def __init__(self%s):\n        self.ready = True\n"
        found = self.scope(
            {"foo.py": source % "", "use.py": "def use(foo):\n    return Foo()\n"},
            {"foo.py": source % ", size"},
        )
        self.assertEqual([(e["symbol"], e["terms"]) for e in found["changed"]], [("Foo.__init__", ["Foo"])])
        self.assertEqual([(e["site"], e["via"]) for e in found["entries"]], [("use.py:2", "call")])


if __name__ == "__main__":
    unittest.main()
