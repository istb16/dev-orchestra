"""The callers scope of a code round: ``reviews/review-scope.json`` and its prompt block.

``ExactScope`` compares the whole file with
``tests/fixtures/scope/<case>/expected.json``. The ids git gives a run stand
there as ``<before>``, ``<after>`` and ``<diff>``, checked against the
snapshot's own, and ``<rendered>`` is the length of the block as rendered.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List, Sequence, Tuple
from unittest import mock

from helpers import IsolatedCase, fixture_text, has_git
from test_review_pipeline2 import recorded_prompts
from test_stages_review import ReviewCase

from orchestra import review, review_scope
from orchestra import workspace as ws

#: ``review.scope.max_chars`` as it ships.
MAX_CHARS = 30_000


class ScopeCase(IsolatedCase):
    """A committed base, a change to it, and the scope the change's snapshot freezes."""

    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.init_git_repo()
        self.work = self.cli_workspace()

    def lay(self, files: Dict[str, str]) -> None:
        for path, text in files.items():
            self.write(path, text)

    def base(self, files: Dict[str, str]) -> None:
        self.lay(files)
        self.commit_all("base")

    def snapshot(self, max_chars: int = MAX_CHARS, **options: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """``(review-scope.json, the snapshot's metadata)`` of the working tree; ``exclude`` is trusted."""
        trusted = options.get("exclude", review.DEFAULT_EXCLUDE)
        meta = review.create_snapshot(self.work, scope=review.ScopeRequest(max_chars, trusted), **options)
        return ws.read_json(self.work.scope_path, {}) or {}, meta

    def scope(
        self, before: Dict[str, str], after: Dict[str, str], max_chars: int = MAX_CHARS, **options: Any
    ) -> Dict[str, Any]:
        self.base(before)
        self.lay(after)
        found, _ = self.snapshot(max_chars, **options)
        self.assertEqual(found.get("status"), "ok", found)
        return found


def sites(found: Dict[str, Any], why: str = "caller") -> List[str]:
    return [entry["site"] for entry in found["entries"] if entry["why"] == why]


class UserSettings(ScopeCase):
    def test_grep_column_loses_no_importer(self):
        self.git("config", "grep.column", "true")
        found = self.scope(
            {"lib.py": "def load():\n    return 1\n", "app.py": "from lib import load\n"},
            {"lib.py": "def load(name):\n    return 1\n"},
        )
        self.assertEqual(sites(found, "importer"), ["app.py:1"])


class ExactScope(ScopeCase):
    """1a to 1g."""

    def assert_exact(
        self, case: str, before: Dict[str, str], after: Dict[str, str], max_chars: int = MAX_CHARS
    ) -> Dict[str, Any]:
        self.base(before)
        self.lay(after)
        found, meta = self.snapshot(max_chars)
        shown = dict(found)
        for key, real, name in (
            ("before", meta["base_commit"], "<before>"),
            ("after", meta["tree"], "<after>"),
            ("sha256", meta["sha256"], "<diff>"),
            ("used_chars", len(review_scope.render(found)), "<rendered>"),
        ):
            self.assertEqual(found.get(key), real, key)
            shown[key] = name
        self.maxDiff = None
        self.assertEqual(shown, json.loads(fixture_text("scope", os.path.join(case, "expected.json"))))
        self.assertLessEqual(found["used_chars"], max_chars)
        return found

    def test_signature_change(self):
        self.assert_exact(
            "signature_change",
            {
                "src/store.py": "def save(data):\n    return data\n",
                "src/cli.py": "from src.store import save\n\n\ndef main():\n    return save(1)\n",
            },
            {"src/store.py": "def save(data, kind):\n    return data\n"},
        )

    def test_removed_symbol(self):
        self.assert_exact(
            "removed_symbol",
            {
                "src/store.py": "def load():\n    return 1\n\n\ndef save():\n    return 2\n",
                "src/cli.py": "from src import store\n\n\ndef main():\n    return store.load()\n",
            },
            {"src/store.py": "def save():\n    return 2\n"},
        )

    def test_method_change_attribute_caller(self):
        grid = "class Grid:\n    def x(self):\n        return %d\n\n    def y(self):\n        return 2\n"
        self.assert_exact(
            "method_change_attribute_caller",
            {
                "src/grid.py": grid % 1,
                "src/app.py": "from src.grid import Grid\n\n\ndef main(grid):\n    return grid.x()\n",
            },
            {"src/grid.py": grid % 3},
        )

    def test_doc_mention_of_flag_key_and_symbol(self):
        """A flag and a dotted key anywhere in a doc; a record key and a symbol only in backticks."""
        guide = (
            "# Guide\n\nUse --new-flag to start.\nThe key review.scope bounds it.\n"
            "The field `used_chars` says how much.\nCall `parse` first, and parse nothing else.\n"
            "A word: used_chars.\n"
        )
        self.assert_exact(
            "doc_mention_of_flag_key_and_symbol",
            {"src/cli.py": "def parse(add):\n    pass\n", "docs/guide.md": guide},
            {
                "src/cli.py": 'def parse(add):\n    add("--new-flag")\n    add("review.scope")\n'
                '    add("used_chars")\n'
            },
        )

    def test_common_word_capped_and_cut_named(self):
        """The cap is 3 here so the whole file can be read; at 50, ``test_short_name_caller_bounded``."""
        files = {"src/c%d.py" % n: "def c%d(job):\n    return job.run()\n" % n for n in range(1, 6)}
        files["src/job.py"] = "def run():\n    return 1\n"
        with mock.patch.object(review_scope, "SITES_PER_TERM", 3):
            found = self.assert_exact(
                "common_word_capped_and_cut_named", files, {"src/job.py": "def run():\n    return 2\n"}
            )
        self.assertIn("Cut for size", review_scope.render(found))
        self.assertIn("2 more sites of run", review_scope.render(found))

    def test_truncation_lists_cut_names(self):
        found = self.assert_exact(
            "truncation_lists_cut_names",
            {
                "src/sum.py": "def total(a):\n    return a\n",
                "src/big.py": "def big():\n" + "    total(1)\n" * 40,
                "src/small.py": "def small():\n    return total(1)\n",
            },
            {"src/sum.py": "def total(a, b):\n    return a\n"},
            max_chars=500,
        )
        block = review_scope.render(found)
        self.assertIn("src/big.py:2 (total)", block.splitlines()[-1])
        self.assertIn("### src/small.py:2 small (caller, via call; 2 lines)", block)

    def test_test_sites_ranked_last(self):
        self.assert_exact(
            "test_sites_ranked_last",
            {
                "src/choose.py": "def pick(a):\n    return a\n",
                "src/app.py": "def app(mod):\n    return mod.pick(1)\n",
                "src/zeta.py": "from src.choose import pick\n\n\ndef zeta():\n    return pick(1)\n",
                "docs/use.md": "Call `pick` with two.\n",
                "tests/test_choose.py": (
                    "from src.choose import pick\n\n\ndef test_pick():\n    assert pick(1)\n"
                ),
            },
            {"src/choose.py": "def pick(a, b):\n    return a\n"},
        )


class Scope(ScopeCase):
    def test_unchanged_call_in_edited_caller_kept(self):
        """An edited file's call outside its hunk is a site; the diff already shows one on a context line."""
        lines = [""] * 50
        lines[0], lines[2], lines[3] = "from lib import save", "LIMIT = 1", "SAVER = save"
        lines[48], lines[49] = "def late():", "    return save(1)"
        caller = "\n".join(lines) + "\n"
        found = self.scope(
            {"lib.py": "def save(a):\n    return a\n", "caller.py": caller},
            {
                "lib.py": "def save(a, b):\n    return a\n",
                "caller.py": caller.replace("LIMIT = 1", "LIMIT = 2"),
            },
        )
        self.assertEqual([entry["site"] for entry in found["entries"]], ["caller.py:50"])

    def test_incremental_round_before_side(self):
        """Round 2 compares with round 1's tree: round 1's addition is no change, the fix's removal is."""
        lib = "def keep():\n    return 1\n\n\ndef gone():\n    return 2\n"
        fresh = "\n\ndef fresh():\n    return 3\n"
        self.base({"lib.py": lib, "user.py": "def user(lib):\n    return lib.gone() + lib.fresh()\n"})
        self.write("lib.py", lib + fresh)
        first, meta = self.snapshot()
        self.assertEqual([entry["symbol"] for entry in first["added"]], ["fresh"])
        self.assertEqual((first["changed"], first["entries"]), ([], []))
        ws.write_json(
            self.work.consolidated_json_path,
            {
                "iteration": 1,
                "snapshot": {"sha256": meta["sha256"]},
                "findings": [{"id": "F1", "severity": "high", "triage": "accepted"}],
            },
        )
        self.write("lib.py", "def keep():\n    return 1\n" + fresh)
        second, meta2 = self.snapshot()
        self.assertEqual(meta2["scope"], "fix")
        self.assertEqual(second["before"], meta["tree"])
        self.assertEqual([(e["symbol"], e["change"]) for e in second["changed"]], [("gone", "removed")])
        self.assertEqual(second["added"], [])
        self.assertEqual(sites(second), ["user.py:2"])

    #: What each file that must not be read holds beside the searched names.
    HIDDEN = "never-shown-line"

    def test_secret_and_exclude_on_each_grep(self):
        code = "from lib import store\nstore.save(1)  # %s\n" % self.HIDDEN
        prose = "Call `save` with --limit, from store. %s\n" % self.HIDDEN
        secret = {
            ".npmrc": prose,
            "app.tfvars": prose,
            "conf/credentials_loader.py": code,
            "credentials.txt": prose,
            "token_store.md": prose,
        }
        found = self.scope(
            {
                **secret,
                "vendor/x.py": code,
                "lib/store.py": "def save(a):\n    return a\n",
                "app.py": "from lib import store\n\n\ndef app():\n    return store.save(1)\n",
                "docs/use.md": "Call `save` with --limit.\n",
            },
            {"lib/store.py": 'def save(a, b):\n    return b("--limit")\n'},
            exclude=["vendor/*"],
        )
        for why, expected in (
            ("caller", ["app.py:5"]),
            ("importer", ["app.py:1"]),
            ("doc-mention", ["docs/use.md:1", "docs/use.md:1"]),  # the flag, then the symbol
        ):
            with self.subTest(grep=why):
                self.assertEqual(sites(found, why), expected)
        self.assertEqual([entry["path"] for entry in found["skipped"]], sorted(secret))
        self.assertEqual({entry["reason"] for entry in found["skipped"]}, {review_scope.SECRET_PATH})
        block = review_scope.render(found)
        for path in [*secret, "vendor/x.py"]:
            with self.subTest(path=path):
                self.assertNotIn(path, block)
        self.assertNotIn(self.HIDDEN, block)
        frozen = ws.read_text(self.work.scope_path)
        self.assertNotIn(self.HIDDEN, frozen)
        self.assertNotIn("vendor/x.py", frozen)

    def test_what_only_the_project_excludes_is_searched_and_named(self):
        """A branch's own ``review.exclude`` cannot hide the caller it broke."""
        caller = "def %s(lib):\n    return lib.save(1)\n"
        self.base(
            {
                "lib.py": "def save(a):\n    return a\n",
                "hidden/user.py": caller % "user",
                "vendor/x.py": caller % "x",
                "own/y.py": caller % "y",
            }
        )
        self.lay({"lib.py": "def save(a, b):\n    return a\n"})
        review.create_snapshot(
            self.work,
            exclude=["hidden/*", "vendor/*"],
            scope=review.ScopeRequest(MAX_CHARS, ["vendor/*"], ["own/*"]),
        )
        found = ws.read_json(self.work.scope_path, {}) or {}
        self.assertEqual(sites(found), ["hidden/user.py:2"])
        # It was read, so it is not ``skipped``; the change did not touch it.
        self.assertEqual(found["skipped"], [])
        self.assertEqual(found[review_scope.EXCLUDED], [{"path": "hidden/user.py", "changed": False}])
        block = review_scope.render(found)
        said = "Named by the project's own review.exclude, searched here all the same: hidden/user.py"
        self.assertIn(said, block.splitlines())
        self.assertIn(said, review_scope.render(found, "/x/review-scope.json").splitlines())
        for path in ("vendor/x.py", "own/y.py"):
            with self.subTest(path=path):
                self.assertNotIn(path, block)

    def test_the_changed_project_excluded_path_is_named_first(self):
        """More unchanged ones than are shown do not push it out; one with no site is not named at all."""
        caller = "def %s(lib):\n    return lib.save(1)\n"
        unchanged = ["hidden/a%02d.py" % n for n in range(review_scope.EXCLUDED_SHOWN + 2)]
        self.base(
            {
                "lib.py": "def save(a):\n    return a\n",
                "hidden/quiet.py": "QUIET = 1\n",
                "hidden/z.py": caller % "z",
                **dict.fromkeys(unchanged, caller % "a"),
            }
        )
        self.lay({"lib.py": "def save(a, b):\n    return a\n", "hidden/z.py": caller % "zz"})
        review.create_snapshot(self.work, exclude=["hidden/*"], scope=review.ScopeRequest(MAX_CHARS, []))
        found = ws.read_json(self.work.scope_path, {}) or {}
        self.assertEqual(
            found[review_scope.EXCLUDED],
            [{"path": "hidden/z.py", "changed": True}, *({"path": p, "changed": False} for p in unchanged)],
        )
        self.assertEqual(found["skipped"], [])
        (line,) = [text for text in review_scope.render(found).splitlines() if text.startswith("Named by")]
        self.assertIn("all the same: hidden/z.py (changed, withheld from the diff), hidden/a00.py, ", line)
        self.assertTrue(line.endswith("; and 3 more in review-scope.json"), line)
        # With no room for the block, the one line left still says how many there are.
        adopted = review_scope.adopt(found, {"sha256": found["sha256"]}, 0, self.work.scope_path)
        block = review_scope.render(adopted)
        self.assertIn(self.work.scope_path, block)
        self.assertIn(review_scope.POINTER_EXCLUDED % (len(unchanged) + 1), block)

    def test_an_overshoot_is_given_back(self):
        """Fewer cuts bring longer names into the list shown: the last sites kept go until it fits."""
        caller = "def user(lib):\n    return lib.save(1)\n"
        files = ["a%02d.py" % n for n in range(12)] + ["z%s%02d.py" % ("long" * 15, n) for n in range(25)]
        found = self.scope(
            {"lib.py": "def save(a):\n    return a\n", **dict.fromkeys(files, caller)},
            {"lib.py": "def save(a, b):\n    return a\n"},
        )
        order = ["%s:2" % path for path in files]
        self.assertEqual(sites(found), order)
        self.assertGreater(len(order), review_scope.CUT_SHOWN)
        none_kept = dict(found, entries=[], cut=[review_scope._cut_entry(e) for e in found["entries"]])
        bare = len(review_scope.render(none_kept))
        gave_back = []
        for budget in range(bare, bare + 1500, 50):
            with (
                self.subTest(budget=budget),
                mock.patch.object(review_scope, "_cut_entry", wraps=review_scope._cut_entry) as cutting,
            ):
                adopted = review_scope.adopt(found, {"sha256": found["sha256"]}, budget, "x.json")
                self.assertNotIn(review_scope.POINTER, adopted)
                self.assertLessEqual(len(review_scope.render(adopted)), budget)
                self.assertEqual(adopted["used_chars"], len(review_scope.render(adopted)))
                self.assertEqual(len(adopted["entries"]) + len(adopted["cut"]), len(order))
                # What was given back is cut ahead of what never fitted.
                self.assertEqual([e["site"] for e in [*adopted["entries"], *adopted["cut"]]], order)
                # One call per entry, and one more per entry given back.
                if cutting.call_count > len(order):
                    gave_back.append(budget)
        self.assertTrue(gave_back, "no budget made the first pass overshoot")

    def test_used_chars_is_the_length_shown(self):
        """At every budget; a block that does not fit without a site is one line that names the file."""
        files = {"use%d.py" % n: "def use%d(lib):\n    return lib.save(%d)\n" % (n, n) for n in range(1, 6)}
        found = self.scope(
            {"lib.py": "def save(a):\n    return a\n", **files},
            {"lib.py": "def save(a, b):\n    return a\n"},
        )
        total = len(found["entries"])
        self.assertEqual(total, 5)
        pointed = []
        for budget in (0, 1, 60, 150, 250, 300, 400, 500, MAX_CHARS):
            with self.subTest(budget=budget):
                path = self.work.scope_path
                adopted = review_scope.adopt(found, {"sha256": found["sha256"]}, budget, path)
                block = review_scope.render(adopted)
                self.assertEqual(adopted["used_chars"], len(block))
                self.assertEqual(len(adopted["entries"]) + len(adopted["cut"]), total)
                self.assertTrue(adopted["changed"])
                if adopted.get(review_scope.POINTER):
                    pointed.append(budget)
                    self.assertEqual(adopted["entries"], [])
                    self.assertEqual(block, review_scope.POINTER_LINE % (path, 1, total, ""))
                else:
                    self.assertLessEqual(len(block), budget)
        self.assertIn(0, pointed)
        self.assertNotIn(MAX_CHARS, pointed)
        self.assertNotIn(review_scope.POINTER, found)

    def test_text_redacted(self):
        planted = "abcdefghijklmnop1234"
        found = self.scope(
            {
                "lib.py": "def save(a):\n    return a\n",
                "app.py": 'def app(lib):\n    api_key = "%s"\n    return lib.save(api_key)\n' % planted,
            },
            {"lib.py": "def save(a, b):\n    return a\n"},
        )
        self.assertEqual(sites(found), ["app.py:3"])
        for where, text in (
            ("file", ws.read_text(self.work.scope_path)),
            ("prompt", review_scope.render(found)),
        ):
            with self.subTest(where=where):
                self.assertNotIn(planted, text)
                self.assertIn("[redacted]", text)

    def test_terms_file_not_argv(self):
        """A term that looks like an option is searched for, and is never one of git's arguments."""
        terms = ["-n", "--open-files-in-pager=x"]
        self.base({"flags.txt": "-n = 1\nother\n--open-files-in-pager=x\n"})
        repo = review_scope._Repo(self.project, ws.write_tree(self.project), [], ".ai")
        calls: List[List[str]] = []
        real = ws.git_bytes

        def spy(args: Sequence[str], *rest: Any, **kwargs: Any) -> Any:
            calls.append(list(args))
            return real(args, *rest, **kwargs)

        with mock.patch.object(ws, "git_bytes", spy):
            hits = repo.grep_terms(terms, ["."])
        self.assertEqual(
            [(hit.path, hit.line, hit.text) for hit in hits],
            [("flags.txt", 1, "-n = 1"), ("flags.txt", 3, "--open-files-in-pager=x")],
        )
        (argv,) = [args for args in calls if "grep" in args]
        self.assertFalse([args for args in calls if terms[1] in args])
        if ws.no_attributes(self.project):
            self.assertEqual(len(calls), 1, "no git call for each file hit")
        # The one ``-n`` is grep's own line numbers; the terms are behind ``-f``, in a file since removed.
        self.assertEqual((argv.count("-n"), argv.count("-f")), (1, 1))
        self.assertFalse(os.path.exists(argv[argv.index("-f") + 1]))

    def test_short_name_caller_bounded(self):
        grid = "class Grid:\n    def x(self):\n        return %d\n"

        def callers(first: int, last: int) -> Dict[str, str]:
            return {"s%02d.py" % n: "def s%02d(g):\n    return g.x()\n" % n for n in range(first, last)}

        found = self.scope({"grid.py": grid % 1, **callers(0, 3)}, {"grid.py": grid % 2})
        self.assertEqual((sites(found), found["cut"]), (["s00.py:2", "s01.py:2", "s02.py:2"], []))
        found = self.scope(callers(3, 80), {"grid.py": grid % 3})
        self.assertEqual(len(sites(found)), 50)
        self.assertEqual(
            found["cut"], [{"symbol": "Grid.x", "term": "x", "more_sites": 30, "reason": "per-term cap 50"}]
        )

    def test_importers(self):
        found = self.scope(
            {
                "pkg/__init__.py": "",
                "pkg/store.py": "def a():\n    return 1\n",
                "pkg/near.py": "from .store import a\n",
                "one.py": "from pkg import store\n",
                "two.py": "import pkg.store\n",
                "other.py": "from pkg import restore\nimport restore\n",
            },
            {"pkg/store.py": "def a():\n    return 2\n"},
        )
        importers = [entry for entry in found["entries"] if entry["why"] == "importer"]
        self.assertEqual(
            [(entry["site"], entry["rank"]) for entry in importers],
            [("one.py:1", 2), ("pkg/near.py:1", 2), ("two.py:1", 2)],
        )
        self.assertFalse([entry for entry in found["entries"] if entry["site"].startswith("other.py")])

    def test_non_python_hunk_header_names(self):
        body = "function load(path) {\n  const a = 1;\n  const b = 2;\n  const c = 3;\n  const d = 4;\n"
        found = self.scope(
            {"lib.js": body + "  return a;\n}\n", "app.js": "load('x');\n"},
            {"lib.js": body + "  return b;\n}\n"},
        )
        self.assertEqual([entry["terms"] for entry in found["changed"]], [["load"]])
        self.assertIn("app.js:1", sites(found))


class ScopeInARound(ReviewCase):
    """The scope as ``review`` takes it."""

    def setUp(self) -> None:
        super().setUp()
        self.write("lib.py", "def save(a):\n    return a\n")
        self.write("user.py", "def user(lib):\n    return lib.save(1)\n")
        self.commit_all("lib")
        self.starts_here()
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.change("lib.py", "def save(a, b):\n    return a\n")

    def frozen(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().scope_path, {}) or {}

    def test_scope_failure_does_not_abort_round(self):
        self.run_tests()
        failing = mock.patch.object(
            review_scope, "compute", side_effect=review_scope.ScopeError("git grep failed: boom")
        )
        with failing, recorded_prompts() as found:
            code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.frozen()["status"], "failed")
        prompts = found.of("code_reviewer")
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIn("Callers scope missing: ScopeError: git grep failed: boom", prompt)
        self.assertEqual(len(self.report()["reviewers"]), 3)

    def test_a_project_exclude_does_not_hide_a_caller(self):
        self.write(".dev-orchestra.yaml", "version: 2\nreview:\n  exclude:\n    - user.py\n")
        self.run_tests()
        with recorded_prompts() as found:
            code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertIn("user.py:2", sites(self.frozen()))
        for prompt in found.of("code_reviewer"):
            self.assertIn("### user.py:2", prompt)
            self.assertIn("project's own review.exclude, searched here all the same: user.py", prompt)

    def test_a_global_exclude_leaves_a_path_out(self):
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"design": {"max_iterations": 2}, "exclude": ["user.py"]},
        )
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.frozen()["entries"], self.frozen()["skipped"]), ([], []))

    def test_scope_with_incremental_and_context_off(self):
        """The scope needs neither incremental rounds nor surrounding context: its tree is always written."""
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={
                "design": {"max_iterations": 2},
                "incremental_rounds": False,
                "context": {"surrounding": "none"},
            },
        )
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        found = self.frozen()
        self.assertTrue(ws.is_tree_id(found["after"]))
        self.assertEqual(found["status"], "ok")
        self.assertIn("user.py:2", sites(found))


if __name__ == "__main__":
    unittest.main()
