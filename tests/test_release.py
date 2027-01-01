"""``release sweep|check|defer|fix-check``.

A sweep here is a real one, its ten seats on ``mock`` and ``othermock``; the
class tables put the findings into a chunk's report themselves, since
``refresh`` reads them from there.
"""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

from helpers import run_cli
from test_fallback import OTHER, script
from test_review_range import RangeCase, finding

from orchestra import cast as cast_mod
from orchestra import (
    execution,
    fix_check,
    fix_states,
    home_state,
    interventions,
    project_store,
    range_review,
    release,
    stage_context,
    stop_kinds,
    sweep_file,
    worktrees,
)
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws

NOTE = "Release it; we fix it next week."
CORRECTNESS = "Reviewer: mock-correctness |"
CALLERS = "Reviewer: mock-callers |"
CROSSED = "Reviewer: mock-cross-change |"

#: ``filtered`` with nothing in it.
ZERO: Dict[str, int] = dict.fromkeys(release.FILTERED, 0)


def answer(verdict: str = "fixed", ids: Sequence[str] = ("F1",), problems: str = "NO_FINDINGS\n") -> str:
    """A fix checker's reply."""
    lines = "".join("- %s: %s -- because\n" % (item, verdict) for item in ids)
    return "## Fix check\n%s\n## New problems\n%s" % (lines, problems)


class ReleaseCase(RangeCase):
    def panel(self, vendors: Sequence[str], **blocks: Any) -> None:
        # One sweep serves many cases here, so its checks must not run out.
        super().panel(vendors, **dict({"budgets": {"fix_check": 50}}, **blocks))

    def sweep(
        self, *found: str, others: Optional[Dict[str, str]] = None, name: str = "", since: str = "v1"
    ) -> Dict[str, Any]:
        """``release sweep --since v1``, its correctness seat reporting ``found``; ``sweep.json``.

        ``others`` is what the seats of other markers report, ``name`` the sweep's ``--name``.
        """
        replies = {CORRECTNESS: "".join(found)} if found else {}
        self.by_marker("sweep_reviewer", {**replies, **(others or {})})
        named = ("--name", name) if name else ()
        code, out, err = run_cli("release", "sweep", "--since", since, *named, "--json")
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        assert isinstance(data, dict)
        self.latest = str(data["release"])
        return data

    #: The name of the last :meth:`sweep`.
    latest = "after-v1"

    def written(self, name: str = "") -> Dict[str, Any]:
        data = ws.read_json(release.sweep_path(self.container(), name or self.latest), {})
        assert isinstance(data, dict)
        return data

    def chunk(self, chunk_id: str = "c01") -> ws.Workspace:
        """The workspace of a chunk of the sweep."""
        name = next(c["workflow"] for c in self.written()["chunks"] if c["id"] == chunk_id)
        return self.made(str(name))

    def triage(
        self,
        status: str,
        *ids: str,
        note: str = "As the finding says.",
        scope: str = "",
        workflow: str = "",
    ) -> None:
        extra = ("--scope", scope) if scope else ()
        where = workflow or self.chunk().workflow
        code, out, err = run_cli(
            "triage", *ids, "--workflow", where, "--status", status, "--note", note, *extra
        )
        self.assertEqual(code, 0, out + err)

    def defer(self, *keys: str) -> None:
        code, out, err = run_cli("release", "defer", *keys, "--note", NOTE)
        self.assertEqual(code, 0, out + err)

    def fix_check(self, commit: str, *keys: str, reply: str = "", expected: int = 0) -> None:
        """``release fix-check`` of ``commit``, the checker answering ``reply`` (fixed when empty)."""
        ids = [key.partition("/")[2] for key in keys]
        self.reply("fix_checker", reply or answer(ids=ids))
        code, out, err = run_cli("release", "fix-check", commit, "--finding", *keys)
        self.assertEqual(code, expected, out + err)

    def check(self, *argv: str) -> Tuple[int, Dict[str, Any]]:
        code, out, err = run_cli("release", "check", *argv, "--json")
        self.assertIn(code, (0, 9), out + err)
        data = json.loads(out)
        assert isinstance(data, dict)
        self.assertEqual(data["ok"], code == 0)
        return code, data

    def assert_ready(self, *argv: str) -> None:
        code, data = self.check(*argv)
        self.assertEqual((code, data["failed_as"], data["detail"]), (0, None, []))

    def assert_fails(self, failed_as: str, *argv: str) -> List[str]:
        """Exit 9 with this step; its details."""
        code, data = self.check(*argv)
        self.assertEqual((code, data["failed_as"]), (9, failed_as), data["detail"])
        self.assertTrue(data["detail"])
        return [str(line) for line in data["detail"]]

    def fix_on(self, branch: str, files: Dict[str, str]) -> str:
        """``files`` committed on a new ``branch`` from the sweep's head, checked out; the commit."""
        self.git("checkout", "-q", "-b", branch, self.head)
        return self.save(files, "fix on %s" % branch)


#: Characters the change of ``lib.py`` does not fit, and the headings of the cross-change round do.
TOO_SMALL = 120

FIXED_LIB = {"lib.py": "def load():\n    return dict()\n"}


class Sweep(ReleaseCase):
    def test_one_vendor_refused(self):
        self.panel(("mock",))
        code, out, err = run_cli("release", "sweep", "--since", "v1")
        self.assertEqual(code, 2, out + err)
        self.assertIn(cast_mod.NEEDS_TWO_VENDORS, err)
        self.assertEqual(workflow_mod.names(self.container()), [])
        self.assertEqual(self.traced(), [])

    def test_casts_per_workflow(self):
        data = self.sweep()
        self.assertEqual([chunk["id"] for chunk in data["chunks"]], ["c01", "x"])
        for chunk_id, names in (
            ("c01", ("correctness", "callers", "security", "docs")),
            ("x", ("cross-change",)),
        ):
            with self.subTest(chunk=chunk_id):
                cast = cast_mod.load(self.chunk(chunk_id), self.store())
                self.assertEqual(
                    [(seat["name"], seat["provider"]) for seat in cast_mod.seats(cast, "review")],
                    [(name, vendor) for name in names for vendor in ("mock", OTHER)],
                )
        self.assertEqual(len(self.traced()), 10)
        self.assertEqual(data["vendors"], ["mock", OTHER])
        self.assertEqual([chunk["coverage"] for chunk in data["chunks"]], ["complete", "complete"])
        self.assert_removed(self.head)

    def test_the_run_count_comes_first_and_the_cost_is_recorded(self):
        """Question 9: no cap; the size is said before anything runs."""
        self.by_marker("sweep_reviewer", {})
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_COST_USD": "0.5"}):
            code, out, err = run_cli("release", "sweep", "--since", "v1")
        self.assertEqual(code, 0, out + err)
        self.assertIn("release sweep after-v1: 1 chunk(s), 10 reviewer run(s)", err)
        self.assertEqual(self.written()["cost_usd"], 5.0)

    def merged(self, branch: str, number: int, files: Dict[str, str]) -> None:
        """A pull request merged as GitHub does it."""
        self.git("checkout", "-q", "-b", branch)
        self.save(files, "work on %s" % branch)
        self.git("checkout", "-q", "-")
        message = "Merge pull request #%d from someone/%s" % (number, branch)
        self.git("merge", "-q", "--no-ff", "-m", message, "-m", "Title of %s" % branch, branch)

    def test_cross_change_gets_contract_bodies(self):
        self.save({"store.py": "def save():\n    return {}\n"}, "store")
        self.git("tag", "-f", "v1")
        self.merged("a", 7, {"loader.py": "def read_all():\n    return {'added': 1}\n"})
        self.merged("b", 8, {"store.py": "def save():\n    return ['listed']\n"})
        self.head = self.sha("HEAD")
        data = self.sweep()
        self.assertEqual(
            [(pr["pr"], pr["title"], pr["files"]) for pr in data["prs"]],
            [(8, "Title of b", ["store.py"]), (7, "Title of a", ["loader.py"])],
        )
        crossed = self.chunk("x")
        text = ws.read_text(os.path.join(crossed.reviews_dir, "snapshot.md"))
        for piece in ("#7", "#8", "read_all", "return {'added': 1}", "return {}", "return ['listed']"):
            with self.subTest(piece=piece):
                self.assertIn(piece, text)
        meta = crossed.read_snapshot_meta()
        self.assertEqual((meta["base_commit"], meta["head"]), (self.sha("v1"), self.head))
        self.assertEqual((meta["kind"], meta["cut"]), ("cross-change", {"prs": [], "contracts": []}))

    def test_a_range_with_no_merge_lists_its_commits(self):
        self.save({"b.py": "X = 1\n"}, "add b")
        self.head = self.save({"c.py": "X = 1\n", "d.py": "X = 1\n"}, "add c and d (#9)")
        data = self.sweep()
        self.assertEqual(
            [(pr["pr"], pr["title"], pr["files"]) for pr in data["prs"]],
            [
                (None, "add c and d (#9)", ["c.py", "d.py"]),
                (None, "add b", ["b.py"]),
                (None, "change load", ["lib.py"]),
            ],
        )
        self.assert_ready()

    def test_a_merge_that_names_no_pull_request(self):
        self.git("checkout", "-q", "-b", "side")
        self.save({"b.py": "X = 1\n"}, "add b")
        self.git("checkout", "-q", "-")
        self.git("merge", "-q", "--no-ff", "-m", "Merge branch side", "side")
        (found,) = release.pull_requests(self.project, self.sha("v1"), self.sha("HEAD"))
        self.assertEqual((found["pr"], found["title"], found["files"]), (None, "Merge branch side", ["b.py"]))

    def test_a_rename_and_a_deletion_are_reviewed(self):
        self.save({"old.py": "VALUE = 1\n" * 20, "gone.py": "GONE = 1\n"}, "two files")
        self.git("tag", "-f", "v1")
        self.git("mv", "old.py", "new.py")
        self.git("rm", "-q", "gone.py")
        self.git("commit", "-qm", "rename one, delete the other")
        prompts: List[str] = []
        with self.looking(lambda _cwd, prompt: prompts.append(prompt)):
            self.sweep()
        shown = [prompt for prompt in prompts if CORRECTNESS in prompt]
        self.assertTrue(shown)
        for prompt in shown:
            for piece in ("rename from old.py", "rename to new.py", "deleted file mode", "-GONE = 1"):
                self.assertIn(piece, prompt)
        self.assert_ready()

    def test_what_the_users_own_exclude_withheld_is_said(self):
        self.save({"app.py": "print(1)\n"}, "change app")
        self.panel(("mock", OTHER), review={"exclude": ["app.py"]})
        said = "not reviewed, withheld (your review.exclude, or not read): app.py (app.py)"
        code, out, err = run_cli("release", "sweep", "--since", "v1")
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)
        self.assertEqual(self.written()["withheld"], ["app.py (app.py)"])
        code, out, err = run_cli("release", "check")
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)
        self.assertEqual(self.check()[1]["withheld"], ["app.py (app.py)"])

    def test_a_release_of_withheld_files_alone_can_be_checked(self):
        self.git("tag", "-f", "v1")
        self.save({"package-lock.json": "{}\n"}, "bump")
        prompts: List[str] = []
        with self.looking(lambda _cwd, prompt: prompts.append(prompt)):
            self.sweep()
        self.assertTrue(any("package-lock.json" in prompt for prompt in prompts))
        (chunk, _cross) = self.written()["chunks"]
        self.assertEqual((chunk["module"], chunk["coverage"]), (range_review.ALL_WITHHELD, "withheld"))
        self.assert_ready()
        self.assertEqual(self.check()[1]["withheld"], ["package-lock.json (package-lock.json)"])

    def test_a_signed_commit_is_listed_whatever_git_shows_of_signatures(self):
        self.git("config", "log.showSignature", "true")
        plain = self.git("cat-file", "commit", "HEAD").stdout
        head, body = plain.split("\n\n", 1)
        block = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
        self.write("signed", "%s\n%s\n\n%s" % (head, block, body))
        commit = self.git("hash-object", "-t", "commit", "-w", "signed").stdout.strip()
        (found,) = release.pull_requests(self.project, self.sha("v1"), commit)
        self.assertEqual((found["merge_sha"], found["files"]), (commit, ["lib.py"]))

    def test_an_inventory_over_the_limit_is_handed_over_inside_the_worktree(self):
        self.panel(("mock", OTHER), review={"context": {"max_chars": 100000, "inline_chars": 20}})
        held: List[bytes] = []

        def look(cwd: str, prompt: str) -> None:
            if CROSSED not in prompt:
                return
            for path in filter(os.path.isabs, prompt.split()):
                if os.path.basename(path) == "review-target.diff":
                    root = os.path.realpath(cwd)
                    self.assertEqual(os.path.commonpath([root, os.path.realpath(path)]), root)
                    with open(path, "rb") as handle:
                        held.append(handle.read())

        with self.looking(look):
            self.sweep()
        with open(self.chunk("x").snapshot_path, "rb") as handle:
            self.assertEqual(set(held), {handle.read()})

    def test_the_inventory_names_the_uses_in_another_chunk_and_keeps_them_first(self):
        def item(symbol: str) -> Dict[str, Any]:
            return {
                "symbol": symbol,
                "kind": "function",
                "change": "body",
                "path": "a/x.py",
                "start": 1,
                "end": 2,
                "after_text": "x" * 300,
            }

        scope = {
            "status": "ok",
            "changed": [item("load"), item("save")],
            "entries": [{"symbol": "load", "site": "a/x.py:9"}, {"symbol": "save", "site": "b/y.py:3"}],
        }
        chunks = [("c01", ["a/x.py"], scope), ("c02", ["b/y.py"], {"status": "ok"})]
        text, cut = release.inventory([], chunks, 0)
        self.assertEqual(cut["contracts"], [])
        self.assertEqual(text.count("Used from another chunk: "), 1)
        self.assertIn("Used from another chunk: b/y.py:3\n", text)
        self.assertNotIn("a/x.py:9", text)
        text, cut = release.inventory([], chunks, 700)
        self.assertIn("Used from another chunk: b/y.py:3\n", text)
        self.assertEqual(cut["contracts"], ["load"])

    def test_a_use_the_scope_cut_for_size_is_a_use(self):
        """It is named and ranks its contract first; a cut that only counts more sites names none."""

        def item(symbol: str) -> Dict[str, Any]:
            return {"symbol": symbol, "kind": "function", "change": "body", "path": "a/x.py"}

        scope = {
            "status": "ok",
            "changed": [item("load"), item("save")],
            "entries": [],
            "cut": [
                {"symbol": "save", "site": "b/y.py:3", "why": "caller", "chars": 9, "reason": "budget"},
                {"symbol": "load", "term": "load", "more_sites": 4, "reason": "per-term cap 50"},
            ],
        }
        chunks = [("c01", ["a/x.py"], scope), ("c02", ["b/y.py"], {"status": "ok"})]
        text, _ = release.inventory([], chunks, 0)
        self.assertEqual(text.count("Used from another chunk: "), 1)
        self.assertIn("Used from another chunk: b/y.py:3\n", text)
        self.assertLess(text.index("`save`"), text.index("`load`"))

    def test_a_module_name_with_a_control_character_is_not_echoed(self):
        chunks = [range_review.Chunk("sub\x1b[2J", ["lib.py"], 1, False)]
        with mock.patch.object(range_review, "chunks_of", return_value=chunks):
            code, out, err = run_cli("release", "sweep", "--since", "v1")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("\x1b", out + err)
        self.assertIn("(sub\\x1b[2J)", out)

    def test_the_inventory_names_what_it_cut(self):
        def item(symbol: str, change: str) -> Dict[str, Any]:
            return {
                "symbol": symbol,
                "kind": "function",
                "change": change,
                "path": "lib.py",
                "start": 1,
                "end": 2,
                "after_text": "x" * 300,
            }

        scope = {
            "status": "ok",
            "changed": [item("altered", "body"), item("resigned", "signature")],
            "added": [item("brand_new", "added")],
        }
        prs = [{"pr": 1, "title": "One", "files": ["lib.py"], "merge_sha": "a" * 40}]
        text, cut = release.inventory(prs, [("c01", ["lib.py"], scope)], 700)
        self.assertLessEqual(len(text), 700)
        self.assertIn("resigned", text)
        self.assertEqual(cut, {"prs": [], "contracts": ["altered", "brand_new"]})
        nothing = {"prs": [], "contracts": []}
        self.assertEqual(release.inventory(prs, [("c01", ["lib.py"], scope)], 0)[1], nothing)
        self.assertEqual(release.inventory(prs, [], 30)[1], {"prs": ["#1"], "contracts": []})

    def test_what_the_cross_change_round_did_not_see_is_said(self):
        """It fails no step: the inventory is bounded, and coverage cannot be deferred."""
        cut = {"prs": ["#7"], "contracts": ["load", "save"]}
        said = "the cross-change round did not see 2 contract(s) and 1 pull request(s)"
        with mock.patch.object(release, "inventory", return_value=("# Merged in this range\n", cut)):
            code, out, err = run_cli("release", "sweep", "--since", "v1")
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)
        code, out, err = run_cli("release", "check")
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)
        self.assertEqual(self.check()[1]["cross_change_cut"], cut)
        self.save({"new.py": "X = 1\n"}, "after the sweep")
        code, out, err = run_cli("release", "check")
        self.assertEqual((code, out), (9, ""))
        self.assertIn(said, err)

    def test_a_scope_stop_during_a_review_ends_the_sweep(self):
        lines = "".join("VALUE_%03d = %d\n" % (n, n) for n in range(100))
        self.head = self.save({"a/x.py": lines, "b/y.py": lines}, "two modules")
        self.limit(3000)
        calls = self.stopped_in_first_run("release", "sweep", "--since", "v1")
        self.assertEqual(calls, [])
        self.assertEqual(workflow_mod.names(self.container()), ["sweep-%s-c01" % self.head[:12]])
        self.assertFalse(os.path.exists(release.sweep_path(self.container(), "after-v1")))


class RealBugs(ReleaseCase):
    def counted(
        self, findings: Sequence[Dict[str, Any]], pre_existing: Sequence[Dict[str, Any]] = ()
    ) -> Tuple[Dict[str, int], int]:
        """``filtered`` and ``real_bugs`` with the first chunk's report holding these."""
        workspace = self.chunk()
        report = ws.read_json(workspace.consolidated_json_path, {}) or {}
        base = {"file": "lib.py", "line": "1", "severity": "high", "category": "correctness"}
        report["findings"] = [dict(base, id="F%d" % n, **f) for n, f in enumerate(findings, 1)]
        report["pre_existing"] = [dict(base, id="P%d" % n, **f) for n, f in enumerate(pre_existing, 1)]
        ws.write_json(workspace.consolidated_json_path, report)
        data = release.refresh(stage_context.open_context(self.project), self.written())
        self.assertEqual(self.written()["filtered"], data["filtered"])
        return data["filtered"], data["real_bugs"]

    def test_each_filtered_class_and_their_order(self):
        self.sweep()
        found = self.counted(
            [
                {"triage": "accepted"},
                {"triage": "accepted", "severity": "medium"},
                {"triage": "needs-triage"},
                {"triage": "pre-existing"},
                {"triage": "rejected"},
                {"triage": "accepted", "severity": "low"},
                {"triage": "accepted", "category": "docs-style"},
            ],
            [{}],
        )
        self.assertEqual(found, (dict.fromkeys(release.FILTERED, 1), 2))

        # The order of the classes, on the same sweep: each call puts its own findings in the report.
        low: Dict[str, Any] = {"severity": "low"}
        for fields, klass in (
            (dict(low, triage="needs-triage"), "untriaged"),
            (dict(low, triage="pre-existing"), "outside_range"),
            (dict(low, triage="rejected"), "rejected"),
            (dict(low, triage="needs-investigation"), "rejected"),
            (dict(low, triage="duplicate"), "rejected"),
            (dict(low, triage="accepted", category="docs-style", forced="no failing input"), "low"),
            ({"triage": "accepted", "category": "docs-style"}, "docs_style"),
            ({"triage": "accepted", "category": "Pre-Existing "}, "pre_existing"),
            ({"triage": "accepted", "category": "pre_existing", "severity": "medium"}, "pre_existing"),
            (dict(low, triage="accepted", category="pre-existing"), "low"),
            ({"triage": "needs-triage", "category": "pre-existing"}, "untriaged"),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.counted([fields]), ({**ZERO, klass: 1}, 0))
        with self.subTest(fields="a pre-existing note"):
            noted = self.counted([], [{"triage": "needs-triage"}])
            self.assertEqual(noted, (dict(ZERO, pre_existing=1), 0))

    def test_in_range_change_breaking_unchanged_caller_counted(self):
        """The blame hint is shown, and decides nothing."""
        self.sweep(finding(file="app.py", line="3", problem="it prints a list now"))
        self.triage("accepted", "F1")
        data = self.written()
        (found,) = data["findings"]
        self.assertEqual(found["blame_hint"], {"commit": self.base, "before_base": True})
        self.assertEqual((found["key"], found["class"], data["real_bugs"]), ("c01/F1", "counted", 1))

    def test_metrics_reads_rewritten_sweep(self):
        self.assertEqual(self.sweep(finding())["real_bugs"], 0)

        def measured() -> List[Dict[str, Any]]:
            code, out, err = run_cli("report", "metrics", "--json")
            self.assertEqual(code, 0, out + err)
            return json.loads(out)["real_bugs"]["releases"]

        self.assertEqual(measured(), [{"release": "after-v1", "real_bugs": 0, "cost_usd": 0.0}])
        self.triage("accepted", "F1")
        self.assertEqual(measured(), [{"release": "after-v1", "real_bugs": 1, "cost_usd": 0.0}])


class Triage(ReleaseCase):
    def test_json_is_one_document(self):
        self.sweep(finding(), finding(file="app.py", line="3", problem="the greeting is printed twice over"))
        name = self.chunk().workflow
        code, out, err = run_cli(
            "triage", "F1", "--workflow", name, "--status", "accepted", "--note", "Fix it.", "--json"
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            json.loads(out), {"workflow": name, "ids": ["F1"], "status": "accepted", "note": "Fix it."}
        )
        self.assertIn("after-v1: 1 real bug(s) so far", err)
        self.assertIn("c01/F2: the line was last written", err)

    def test_an_older_sweep_proposes_its_findings_by_its_name(self):
        """``release defer`` and ``fix-check`` take a key with no name for the latest sweep's."""

        def allowed(workflow: str) -> List[Tuple[str, Any]]:
            code, out, err = run_cli("status", "--workflow", workflow, "--json")
            self.assertEqual(code, 0, out + err)
            return [(entry["command"], entry["args"]) for entry in json.loads(out)["next"]["allowed"]]

        def both_of(key: str) -> List[Tuple[str, Any]]:
            return [("release fix-check", {"ids": [key]}), ("release defer", {"ids": [key]})]

        both, named = both_of("c01/F1"), both_of("after-v1:c01/F1")
        self.sweep(finding())
        older = self.chunk().workflow
        self.triage("accepted", "F1")
        self.assertEqual(allowed(older), both)
        newer = str(self.sweep(finding(), name="second")["chunks"][0]["workflow"])
        self.triage("accepted", "F1", workflow=newer)
        self.assertEqual(allowed(newer), both)
        with self.subTest(next="written before the newer sweep"):
            self.assertEqual(allowed(older), named)
        self.triage("accepted", "F1", workflow=older)
        with self.subTest(next="written after it"):
            self.assertEqual(allowed(older), named)

    def test_the_sweep_of_another_tag_is_reached_with_since(self):
        older = str(self.sweep(finding(), name="a-first")["chunks"][0]["workflow"])
        self.sweep(finding(), name="b-second", since="v0")
        self.triage("accepted", "F1", workflow=older)
        code, out, err = run_cli("status", "--workflow", older, "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            [(entry["command"], entry["args"]) for entry in json.loads(out)["next"]["allowed"]],
            [
                ("release fix-check", {"ids": ["c01/F1"], "since": "v1"}),
                ("release defer", {"ids": ["c01/F1"], "since": "v1"}),
            ],
        )
        commit = self.fix_on("fix", FIXED_LIB)
        self.reply("fix_checker", answer())
        with self.subTest(command="fix-check"):
            code, out, err = run_cli("release", "fix-check", commit, "--finding", "c01/F1", "--since", "v1")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(ws.read_jsonl(self.made(older).interventions_path), [])
            self.assert_ready("--since", "v1")
        with self.subTest(command="defer"):
            self.assert_fails("open-blocking", self.head, "--since", "v1")
            code, out, err = run_cli("release", "defer", "c01/F1", "--since", "v1", "--note", NOTE)
            self.assertEqual(code, 0, out + err)
            self.assert_ready(self.head, "--since", "v1")
        with self.subTest(since="a tag with no sweep"):
            self.git("tag", "v2", self.head)
            code, out, err = run_cli("release", "defer", "c01/F1", "--since", "v2", "--note", NOTE)
            self.assertEqual(code, 2, out + err)
            self.assertIn("no sweep since v2", err)


class SweptAgain(ReleaseCase):
    """What an earlier sweep from the same commit left open."""

    OPEN = "after-v1:c01/F1 (accepted)"

    def again(self, *found: str) -> Dict[str, Any]:
        """A sweep with an accepted high finding, an unrelated commit, and a second sweep."""
        self.sweep(finding())
        self.triage("accepted", "F1")
        self.head = self.save({"other.py": "X = 1\n"}, "unrelated")
        return self.sweep(*found)

    def test_it_still_blocks_and_keeps_its_count(self):
        data = self.again()
        self.assertEqual((data["release"], data["real_bugs"]), ("after-v1-2", 0))
        self.assertEqual(self.written("after-v1")["real_bugs"], 1)
        self.assertEqual(self.assert_fails("open-blocking"), [self.OPEN])
        self.defer("after-v1:c01/F1")
        self.assert_ready()

    def test_its_fix_is_checked_by_its_name(self):
        self.again()
        commit = self.fix_on("fix", FIXED_LIB)
        self.sweep()
        self.assertEqual(self.assert_fails("open-blocking"), [self.OPEN])
        self.reply("fix_checker", answer())
        code, out, err = run_cli("release", "fix-check", commit, "--finding", "after-v1:c01/F1")
        self.assertEqual(code, 0, out + err)
        older = str(self.written("after-v1")["chunks"][0]["workflow"])
        self.assertEqual(ws.read_jsonl(self.made(older).interventions_path), [])
        self.assert_ready()

    def test_its_fix_may_come_after_the_later_sweep(self):
        self.again()
        commit = self.fix_on("fix", FIXED_LIB)
        self.reply("fix_checker", answer())
        code, out, err = run_cli("release", "fix-check", commit, "--finding", "after-v1:c01/F1")
        self.assertEqual(code, 0, out + err)
        self.assert_ready()

    def test_a_name_is_taken_once_a_sweep_has_it(self):
        container = self.workspace().container
        self.assertEqual(sweep_file.reserve(container, "r"), "r")
        self.assertEqual(sweep_file.reserve(container, "r"), "r-2")

    def test_one_found_again_is_held_once(self):
        data = self.again(finding())
        self.triage("accepted", "F1", workflow=str(data["chunks"][0]["workflow"]))
        self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (accepted)"])
        self.defer("c01/F1")
        self.assert_ready()

    def test_an_untriaged_one_blocks_too(self):
        self.sweep(finding())
        self.sweep()
        (line,) = self.assert_fails("open-blocking")
        self.assertTrue(line.startswith("after-v1:c01/F1 ("), line)

    def test_a_sweep_that_is_not_of_the_candidate_is_said_and_blocks_nothing(self):
        self.sweep(finding())
        self.git("checkout", "-q", "-b", "side", "v1")
        self.head = self.save({"side.py": "X = 1\n"}, "beside the first sweep")
        self.sweep()
        code, data = self.check()
        self.assertEqual(code, 0, data)
        self.assertEqual(len(data["earlier"]), 1)
        self.assertIn("it left open c01/F1", data["earlier"][0])
        self.assertIn(data["earlier"][0], "".join(run_cli("release", "check")[1:]))

    def test_the_findings_of_two_sweeps_are_not_taken_together(self):
        self.again(finding())
        code, out, err = run_cli("release", "defer", "c01/F1", "after-v1:c01/F1", "--note", NOTE)
        self.assertEqual(code, 2, out + err)
        self.assertIn("several sweeps", err)
        code, out, err = run_cli("release", "defer", "nowhere:c01/F1", "--note", NOTE)
        self.assertEqual(code, 2, out + err)


class Check(ReleaseCase):
    """Each precondition of the five steps."""

    def test_a_scope_stop_refuses_it_before_git(self):
        home_state.record_stop(self.store(), "ref", "w", ["HEAD moved"])
        with (
            mock.patch.object(ws, "git", side_effect=AssertionError("git was asked")) as text,
            mock.patch.object(ws, "git_bytes", side_effect=AssertionError("git was asked")) as raw,
        ):
            code, out, err = run_cli("release", "check")
        self.assertEqual((code, out), (10, ""), err)
        self.assertEqual((text.call_count, raw.call_count), (0, 0))

    def test_a_report_edited_by_hand_fails(self):
        self.sweep(finding(severity="critical"))
        self.triage("accepted", "F1")
        self.defer("c01/F1")
        self.assert_ready()
        workspace = self.chunk()
        with open(workspace.consolidated_json_path, "rb") as handle:
            whole = handle.read()

        def removed(report: Dict[str, Any]) -> None:
            report["findings"] = []

        def lowered(report: Dict[str, Any]) -> None:
            report["findings"][0]["severity"] = "low"

        def unknown(report: Dict[str, Any]) -> None:
            report["findings"][0]["triage"] = "looked-at"

        edits: Sequence[Callable[[Dict[str, Any]], None]] = (removed, lowered, unknown)
        for edit in edits:
            with self.subTest(edit=edit.__name__):
                report = json.loads(whole)
                edit(report)
                with open(workspace.consolidated_json_path, "w", encoding="utf-8") as handle:
                    json.dump(report, handle)
                (line,) = self.assert_fails("failed")
                self.assertIn("%s: its records do not verify" % workspace.workflow, line)
                with open(workspace.consolidated_json_path, "wb") as handle:
                    handle.write(whole)
                self.assert_ready()

    def test_a_hand_edit_a_triage_took_in_fails(self):
        """The triage records the edit and writes the report again, so the records verify."""
        self.sweep(finding(severity="critical"))
        workspace = self.chunk()
        report = ws.read_json(workspace.consolidated_json_path, {}) or {}
        report["findings"][0]["severity"] = "low"
        with open(workspace.consolidated_json_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        self.triage("accepted", "F1")
        self.assertTrue(release._verified(workspace))
        (line,) = self.assert_fails("failed")
        self.assertIn("reviews/consolidated.json was edited by hand: run release sweep again", line)
        self.assertTrue(line.startswith(workspace.workflow), line)

    def test_a_chunk_is_the_one_its_workflow_was_made_as(self):
        first = self.sweep()
        second = self.sweep(name="second")
        self.assert_ready()
        path = release.sweep_path(self.container(), "after-v1")
        os.remove(release.sweep_path(self.container(), "second"))
        data = self.written("after-v1")
        one, cross = data["chunks"]
        self.assertEqual((one["workflow"], cross["id"]), (first["chunks"][0]["workflow"], "x"))
        for name, chunks in (
            ("a duplicate id", [one, dict(cross, id="c01")]),
            ("swapped ids", [dict(one, id="x"), dict(cross, id="c01")]),
            ("a workflow listed twice", [one, dict(one, id="c02"), cross]),
            ("a workflow of another sweep", [second["chunks"][0], cross]),
        ):
            with self.subTest(case=name):
                ws.write_json(path, dict(data, chunks=chunks))
                self.assert_fails("failed")
        ws.write_json(path, data)
        self.assert_ready()

    def test_each_perspective_needs_two_vendors(self):
        with self.subTest(seat="failed"):
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "Reviewer: mock-docs |"}):
                self.sweep()
            (line,) = self.assert_fails("failed")
            self.assertIn("reviewed on one vendor only: docs", line)
        with self.subTest(seat="fell back onto the other vendor"):
            # One at a time, in the cast's order: the failure is the first seat's.
            self.panel(("mock", OTHER), review={"parallel": False})
            script(self, {"mock": ["auth"]})
            self.sweep()
            report = ws.read_json(self.chunk().consolidated_json_path, {}) or {}
            moved = next(run for run in report["reviewers"] if run["id"] == "mock-correctness")
            self.assertEqual((moved["provider"], moved["status"]), (OTHER, "ok"))
            (line,) = self.assert_fails("failed")
            self.assertIn("reviewed on one vendor only: correctness", line)
        with self.subTest(seat="every one on its own vendor"):
            self.sweep()
            self.assert_ready()

    def test_exit_table(self):
        with self.subTest(failed_as="missing"):
            self.assert_fails("missing")
        with self.subTest(failed_as="failed"):
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "-docs | Role"}):
                self.sweep(finding())
            self.assertIn("no review from docs", " ".join(self.assert_fails("failed")))
        with self.subTest(failed_as="partial"):
            self.limit(TOO_SMALL)
            self.sweep(finding())
            self.assert_fails("partial")
        self.panel(("mock", OTHER))
        self.sweep(finding())
        with self.subTest(failed_as="untriaged"):
            self.assertEqual(self.assert_fails("untriaged"), ["c01/F1"])
        self.triage("accepted", "F1")
        with self.subTest(failed_as="open-blocking"):
            self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (accepted)"])
        self.defer("c01/F1")
        with self.subTest(failed_as=None):
            self.assert_ready()
        with self.subTest(failed_as="stale"):
            later = self.save({"new.py": "X = 1\n"}, "after the sweep")
            self.assertIn(later[:12], " ".join(self.assert_fails("stale")))
            self.assert_ready(self.head)

    def test_the_text_names_the_step(self):
        code, out, err = run_cli("release", "check")
        self.assertEqual((code, out), (9, ""))
        self.assertIn("release check: step 1 fails: missing", err)

    def test_first_failing_step_wins(self):
        self.sweep(finding())
        self.fix_on("later", {"new.py": "X = 1\n"})
        self.assert_fails("stale")
        self.git("checkout", "-q", self.head)
        self.limit(TOO_SMALL)
        self.sweep(finding())
        self.triage("accepted", "F1")
        self.assert_fails("partial")

    def test_stale_negatives(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        self.git("checkout", "-q", "-b", "side", "v1")
        side = self.save({"side.py": "X = 1\n"}, "beside the sweep")
        self.assertIn("is not in the candidate", self.assert_fails("stale", side)[0])
        problem = finding(problem="the fix drops the cache", severity="low")
        for name, files, reply, said in (
            ("unchecked", FIXED_LIB, None, "no fix check names it"),
            ("unfixed", FIXED_LIB, answer("not-fixed"), "is not fixed"),
            ("problems", FIXED_LIB, answer(problems=problem), "found new problems"),
            ("outside", {**FIXED_LIB, "app.py": "print(1)\n"}, answer(), "outside its findings' scope"),
        ):
            with self.subTest(case=name):
                commit = self.fix_on(name, files)
                if reply is not None:
                    self.fix_check(commit, "c01/F1", reply=reply)
                self.assertIn(said, " ".join(self.assert_fails("stale")))

    def test_merged_fix_branch_passes(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        self.git("checkout", "-q", "-b", "trunk", self.head)
        self.git("checkout", "-q", "-b", "fix")
        self.save({"lib.py": "def load():\n    return None\n"}, "one")
        self.save(FIXED_LIB, "two")
        self.git("checkout", "-q", "trunk")
        self.git("merge", "-q", "--no-ff", "-m", "Merge the fix", "fix")
        self.fix_check(self.sha("HEAD"), "c01/F1")
        self.assertEqual(len(self.written()["fix_checks"]), 1)
        self.assert_ready()

    def test_one_commit_that_fixes_two_chunks_needs_both_checks(self):
        lines = "".join("VALUE_%03d = %d\n" % (n, n) for n in range(100))
        files = {"a/x.py": lines, "b/y.py": lines}
        self.head = self.save(files, "two modules")
        self.limit(3000)
        replies = {"diff --git a/%s b/%s" % (path, path): finding(file=path) for path in files}
        data = self.sweep(others=replies)
        keys: List[List[str]] = []
        for module in ("a", "b"):
            (chunk,) = [c for c in data["chunks"] if c["module"] == module]
            report = ws.read_json(self.made(chunk["workflow"]).consolidated_json_path, {}) or {}
            ids = [str(f["id"]) for f in report["findings"]]
            self.assertTrue(ids)
            self.triage("accepted", *ids, workflow=chunk["workflow"])
            keys.append(["%s/%s" % (chunk["id"], name) for name in ids])
        fixed = lines.replace("VALUE_000 = 0", "VALUE_000 = 1")
        commit = self.fix_on("fix", dict.fromkeys(files, fixed))
        self.fix_check(commit, *keys[0])
        self.assertIn("outside its findings' scope", self.assert_fails("stale")[0])
        self.fix_check(commit, *keys[1])
        self.assert_ready()

    def records_dir(self) -> str:
        return os.path.join(self.chunk().execution_dir, "fix-checks")

    def test_forged_fix_record_ignored(self):
        self.sweep(finding(), finding(line="2", problem="a second thing, elsewhere in the same file"))
        self.triage("accepted", "F1", "F2")
        with self.subTest(forged="written by hand"):
            path = os.path.join(self.records_dir(), "%s.json" % self.head[:12])
            os.makedirs(self.records_dir())
            ws.write_json(
                path,
                {
                    "release": "after-v1",
                    "sweep_head": self.head,
                    "commit": self.head,
                    "status": "ok",
                    "findings": ["c01/F1", "c01/F2"],
                    "verdicts": [{"finding": f, "answer": "fixed", "why": ""} for f in ("F1", "F2")],
                    "new_findings": [],
                },
            )
            self.assertEqual(len(self.assert_fails("open-blocking")), 2)
            os.remove(path)
        with self.subTest(forged="its answers edited"):
            commit = self.fix_on("fix", FIXED_LIB)
            self.fix_check(commit, "c01/F2", reply=answer("not-fixed", ("F2",)))
            self.fix_check(commit, "c01/F1")
            first = os.path.join(self.records_dir(), "%s.json" % commit[:12])
            record = ws.read_json(first, {}) or {}
            self.assertEqual(record["findings"], ["c01/F2"])
            record["verdicts"][0]["answer"] = "fixed"
            ws.write_json(first, record)
            # The edit alone leaves the workflow's records unverified, and none of them counts: no fix
            # check clears the commit, and of the sweep's own head the workflow itself fails.
            self.assert_fails("stale")
            self.assertIn("its records do not verify", self.assert_fails("failed", self.head)[0])
            # Were it verified, the ledger's sha256 of the record still tells.
            with mock.patch.object(release, "_verified", return_value=True):
                self.assertEqual(self.assert_fails("open-blocking"), ["c01/F2 (accepted)"])

    def test_fix_record_ancestry(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        fixed = self.fix_on("fixed", FIXED_LIB)
        self.fix_check(fixed, "c01/F1")
        self.assert_ready(fixed)
        self.assert_fails("open-blocking", self.head)
        unrelated = self.fix_on("unrelated", {"other.py": "X = 1\n"})
        self.assert_fails("stale", unrelated)

    def test_fixed_without_touching_cited_stays_blocking(self):
        self.sweep(finding())
        self.triage("accepted", "F1", scope="app.py")
        commit = self.fix_on("elsewhere", {"app.py": "print({})\n"})
        self.fix_check(commit, "c01/F1")
        self.assert_fails("open-blocking")
        self.defer("c01/F1")
        self.assert_ready()

    def test_a_fix_of_a_file_whose_name_reads_as_a_glob_clears_its_finding(self):
        """``app/[id]/page.py`` is itself, cited and changed; ``app/i/page.py`` is another file."""
        path = "app/[id]/page.py"
        self.head = self.save({path: "PAGE = 1\n", "app/i/page.py": "PAGE = 1\n"}, "bracketed route")
        self.sweep(finding(file=path))
        self.triage("accepted", "F1")
        with self.subTest(fix="of the other file"):
            commit = self.fix_on("other", {"app/i/page.py": "PAGE = 2\n"})
            self.fix_check(commit, "c01/F1")
            self.assertIn("outside its findings' scope", self.assert_fails("stale")[0])
        with self.subTest(fix="of the cited file"):
            commit = self.fix_on("cited", {path: "PAGE = 2\n"})
            self.fix_check(commit, "c01/F1")
            self.assert_ready()

    def test_a_category_of_pre_existing_blocks_as_its_triage_says(self):
        self.sweep(finding(category="pre-existing"))
        self.triage("accepted", "F1")
        self.assertEqual(self.written()["real_bugs"], 0)
        self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (accepted)"])

    def test_pre_existing_or_rejected_high_blocks_until_defer(self):
        for status in ("pre-existing", "rejected"):
            with self.subTest(status=status):
                self.sweep(finding())
                self.triage(status, "F1")
                self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (%s)" % status])
                self.defer("c01/F1")
                self.assert_ready()

    def test_a_duplicate_blocks_unless_its_primary_does_or_is_deferred(self):
        """Question 4, both sides."""
        self.sweep(
            finding(problem="load gives a list"),
            finding(file="app.py", line="3", problem="the greeting is printed twice over"),
        )
        # The report's order is by severity, then file: app.py is F1.
        self.triage("accepted", "F2")
        with self.subTest(primary="names none"):
            self.triage("duplicate", "F1", note="Seen this one before.")
            self.assertIn("c01/F1 (duplicate", " ".join(self.assert_fails("open-blocking")))
        with self.subTest(primary="itself blocking"):
            self.triage("duplicate", "F1", note="The same as F2.")
            self.assertEqual(self.assert_fails("open-blocking"), ["c01/F2 (accepted)"])
        with self.subTest(primary="deferred"):
            self.defer("c01/F2")
            self.assert_ready()
        with self.subTest(primary="deferred, and not named"):
            self.triage("duplicate", "F1", note="Seen this one before.")
            self.assertEqual(len(self.assert_fails("open-blocking")), 1)

    def test_a_duplicate_with_no_named_primary_takes_the_pair_the_report_found(self):
        """The possible duplicates of another reviewer: what quotes ``lib.py`` too, far enough away."""
        other = "nobody closes the handle once the loop is over"
        with self.subTest(primary="blocking"):
            self.sweep(finding(), others={CALLERS: finding(line="40", problem=other)})
            report = ws.read_json(self.chunk().consolidated_json_path, {}) or {}
            self.assertEqual([f["possible_duplicates"] for f in report["findings"]], [["F2"], ["F1"]])
            self.triage("accepted", "F1")
            self.triage("duplicate", "F2", note="Seen this one before.")
            self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (accepted)"])
        with self.subTest(primary="not blocking, and a blocking one of its id in another chunk"):
            self.sweep(
                finding(),
                others={
                    CALLERS: finding(line="40", problem=other, severity="medium"),
                    CROSSED: finding() + finding(file="app.py", line="3", problem=other),
                },
            )
            report = ws.read_json(self.chunk().consolidated_json_path, {}) or {}
            self.assertEqual(
                [(f["severity"], f["possible_duplicates"]) for f in report["findings"]],
                [("high", ["F2"]), ("medium", ["F1"])],
            )
            self.triage("duplicate", "F1", note="Seen this one before.")
            self.triage("accepted", "F2")
            self.triage("accepted", "F1", "F2", workflow=self.chunk("x").workflow)
            lines = self.assert_fails("open-blocking")
            self.assertEqual(lines[1:], ["x/F1 (accepted)", "x/F2 (accepted)"])
            self.assertTrue(lines[0].startswith("c01/F1 (duplicate"), lines[0])

    def test_open_fix_check_step(self):
        self.sweep()
        self.start()
        workspace = self.workspace()

        def stop(base: Optional[str]) -> None:
            state = workspace.read_state()
            state["fix_stop"] = {"kind": "fix-check", "report": "x/fix-check.md", "round": 1}
            workspace.write_state(state)
            workflow_mod.write_task(workspace.dir, workflow_mod.own_task(workspace.workflow), "own", base)

        self.git("checkout", "-q", "-b", "side", "v1")
        side = self.save({"side.py": "X = 1\n"}, "beside the sweep")
        self.git("checkout", "-q", "-")
        stop(side)
        self.assert_ready()  # not in the candidate's history: no part of it
        # A base before the tag says nothing: the task may have been merged after it.
        for name, base in (("before the tag", self.first), ("none recorded", None), ("in range", self.head)):
            with self.subTest(base=name):
                stop(base)
                lines = self.assert_fails("open-fix-check")
                self.assertIn(workspace.workflow, lines[0])
                self.assertIn("stop clear", lines[-1])
        code, out, err = run_cli("stop", "clear", "--note", "I read the report: go on.")
        self.assertEqual(code, 0, out + err)
        self.assert_ready()

    def test_a_fix_stop_in_a_tasks_worktree_counts(self):
        """A Project's tasks keep their workflows in worktrees of their own."""
        self.sweep()
        root = os.path.join(self.tmp, "task")
        self.git("worktree", "add", "-q", "-b", "task", root, self.head)
        apart = ws.Workspace(root, workflow="orders.schema-1")
        apart.write_state({"fix_stop": {"kind": "fix-check", "report": "x/fix-check.md", "round": 1}})
        run = {"workflow": apart.workflow, "root": root, "container": apart.container}
        record = {"schema": project_store.SCHEMA, "id": "orders", "tasks": {"schema": {"runs": [run]}}}
        ws.write_json(project_store.locate(self.project).record_path("orders"), record)
        lines = self.assert_fails("open-fix-check")
        self.assertIn("orders.schema-1 (in ", lines[0])
        with mock.patch.object(project_store, "locate", side_effect=project_store.ProjectError("no config")):
            self.assertEqual(
                self.assert_fails("open-fix-check"), ["the Projects could not be read: no config"]
            )
        path = project_store.locate(self.project).record_path("orders")
        ws.write_text(path, "{")
        self.assertIn("is damaged", self.assert_fails("open-fix-check")[0])
        ws.write_json(path, record)
        apart.write_state({})
        self.assert_ready()

    def test_a_fix_stop_taken_out_of_the_state_still_counts(self):
        """Its pin in the home is left: ``drive status`` and ``release check`` name it alike."""
        self.sweep()
        self.start()
        workspace = self.workspace()
        stop = {"kind": "fix-check", "report": "x/fix-check.md", "round": 1}
        home_state.record_gate(self.store(), workspace.workflow, stop_kinds.FIX_STOP, stop)
        workspace.write_state(dict(workspace.read_state(), fix_stop=None))
        self.assertIn(workspace.workflow, self.assert_fails("open-fix-check")[0])
        code, out, err = run_cli("drive", "status", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual([held["workflow"] for held in json.loads(out)["fix_stops"]], [workspace.workflow])
        code, out, err = run_cli("stop", "clear", "--note", "I read the report: go on.")
        self.assertEqual(code, 0, out + err)
        self.assert_ready()

    def test_a_fix_stop_holds_no_other_command(self):
        """``release check`` answers for itself, and a range review goes on."""
        self.start()
        workspace = self.workspace()
        state = workspace.read_state()
        state["fix_stop"] = {"kind": "fix-check", "report": "x/fix-check.md", "round": 1}
        workspace.write_state(state)
        self.assert_fails("missing")
        self.range()

    def test_sweep_json_tamper_ignored(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        path = release.sweep_path(self.container(), "after-v1")
        data = self.written()
        data.update(
            real_bugs=0,
            findings=[],
            deferred=[{"key": "c01/F1", "seq": 1, "workflow": self.chunk().workflow}],
            fix_checks=[{"commit": self.head, "findings": ["c01/F1"], "answers": {"c01/F1": "fixed"}}],
        )
        ws.write_json(path, data)
        self.assertEqual(self.assert_fails("open-blocking"), ["c01/F1 (accepted)"])
        listed = data["chunks"]
        with self.subTest(removed="the cross-change round"):
            ws.write_json(path, dict(data, chunks=[chunk for chunk in listed if chunk["id"] != "x"]))
            self.assertEqual(self.assert_fails("failed"), ["the sweep has no cross-change round"])
        with self.subTest(removed="a chunk"):
            # It takes its files out of what was reviewed.
            ws.write_json(path, dict(data, chunks=[chunk for chunk in listed if chunk["id"] != "c01"]))
            self.assert_fails("partial")

    def test_candidate_is_tag_falls_back(self):
        code, data = self.check("v1")
        self.assertEqual((code, data["since"], data["failed_as"]), (9, "v0", "missing"))
        self.assertEqual(self.check()[1]["since"], "v1")

    def test_exit_2_cases(self):
        for argv in (("nowhere",), ("--since", "nowhere"), ("--since=-x",), ("v0",), ("v0", "--since", "v1")):
            with self.subTest(argv=argv):
                code, out, err = run_cli("release", "check", *argv)
                self.assertEqual(code, 2, out + err)
        self.assertEqual(run_cli("release", "check", "--output=x")[0], 2)


class FixCheck(ReleaseCase):
    def test_release_fix_check_inert_at_commit(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        commit = self.fix_on("fix", FIXED_LIB)
        self.write("lib.py", "# the user's own edit\n")
        seen: List[Tuple[str, bytes]] = []

        def look(cwd: str, _prompt: str) -> None:
            with open(os.path.join(cwd, "lib.py"), "rb") as handle:
                seen.append((os.path.realpath(cwd), handle.read().replace(b"\r\n", b"\n")))

        with self.looking(look):
            self.fix_check(commit, "c01/F1")
        inert = os.path.realpath(worktrees.inert_location(self.project, commit))
        self.assertEqual(seen, [(inert, FIXED_LIB["lib.py"].encode("utf-8"))])
        path = os.path.join(self.chunk().execution_dir, "fix-checks", "%s.json" % commit[:12])
        record = ws.read_json(path, {}) or {}
        self.assertEqual(record["checked_tree"], self.sha("%s^{tree}" % commit))
        self.assertEqual((record["commit"], record["stop"]), (commit, None))
        self.assert_removed(commit)
        with open(os.path.join(self.project, "lib.py"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "# the user's own edit\n")

    @contextlib.contextmanager
    def nothing_deferred(self) -> Iterator[None]:
        before = len(ws.read_jsonl(self.chunk().approvals_path))
        yield
        self.assertEqual(len(ws.read_jsonl(self.chunk().approvals_path)), before)

    def test_defer_refusals(self):
        self.sweep(finding(), finding(file="app.py", severity="low", problem="a small thing"))
        self.triage("accepted", "F1", "F2")
        key = "c01/F1"
        for name, argv in (
            ("no note", (key,)),
            ("two lines", (key, "--note", "one\ntwo")),
            ("unknown", ("c01/F9", "--note", NOTE)),
            ("no such chunk", ("c09/F1", "--note", NOTE)),
            ("not a key", ("F1", "--note", NOTE)),
            ("low", ("c01/F2", "--note", NOTE)),
            ("one of two is low", (key, "c01/F2", "--note", NOTE)),
            ("a key in the note", (key, "--note", "it is sk-" + "a" * 24)),
        ):
            with self.subTest(case=name), self.nothing_deferred():
                code, out, err = run_cli("release", "defer", *argv)
                self.assertEqual(code, 2, out + err)
        with self.subTest(case="a launched role"), self.nothing_deferred():
            with mock.patch.dict(os.environ, {execution.DELEGATED_ENV: "1"}):
                self.assertEqual(run_cli("release", "defer", key, "--note", NOTE)[0], 2)
        for status in ("needs-investigation", "duplicate"):
            self.triage(status, "F1")
            with self.subTest(case=status), self.nothing_deferred():
                self.assertEqual(run_cli("release", "defer", key, "--note", NOTE)[0], 2)

    def test_the_deferral_record(self):
        self.sweep(finding())
        self.triage("rejected", "F1")
        self.defer("c01/F1")
        line = ws.read_jsonl(self.chunk().approvals_path)[-1]
        expected = {
            "gate": "release_defer",
            "finding": "c01/F1",
            "severity": "high",
            "triage": "rejected",
            "release": "after-v1",
            "sweep_head": self.head,
            "note": NOTE,
        }
        self.assertEqual({name: line.get(name) for name in expected}, expected)
        self.assertEqual([entry["key"] for entry in self.written()["deferred"]], ["c01/F1"])
        # A deferral has these fields and no other: it can overwrite nothing of the line's own.
        fields: Dict[str, Any] = {name: expected[name] for name in interventions.Deferral._fields}
        interventions.Deferral(**fields)
        with self.assertRaises(TypeError):
            interventions.Deferral(**dict(fields, by="somebody"))

    def test_a_check_that_is_not_made(self):
        """Exit 1 when every run fails, 3 with the budget spent: no stop is set, and no finding cleared."""
        self.panel(("mock", OTHER), budgets={"fix_check": 1})
        self.sweep(finding())
        self.triage("accepted", "F1")
        commit = self.fix_on("fix", FIXED_LIB)
        chunk = self.chunk()
        owed = {"iteration": 1, "findings": ["F1"], "changed": ["lib.py"]}
        self.start()
        task = self.workspace()
        task.write_state(dict(task.read_state(), **{fix_states.OWED: owed}))
        for status, name, expected in (
            (fix_check.FAILED, "%s.json" % commit[:12], 1),
            (fix_check.BUDGET_SPENT, "%s-2.json" % commit[:12], 3),
        ):
            with self.subTest(status=status):
                with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
                    self.fix_check(commit, "c01/F1", expected=expected)
                record = ws.read_json(os.path.join(chunk.execution_dir, "fix-checks", name), {}) or {}
                self.assertEqual((record["status"], record["stop"]), (status, None))
                self.assertNotIn("fix_stop", chunk.read_state())
                self.assertEqual(task.read_state()[fix_states.OWED], owed)
                self.assertIn("no fix check names it", self.assert_fails("stale")[0])
                self.assertEqual(self.assert_fails("open-blocking", self.head), ["c01/F1 (accepted)"])

    def test_the_check_of_a_commit_sets_no_stop(self):
        commit = fix_check.Commit("a" * 40, self.project, "b" * 40, "after-v1", self.head, ["c01/F1"])
        for status, human, kind in (
            (fix_check.OK, [], None),
            (fix_check.OK, ["F1 not-fixed"], "fix-check"),
            (fix_check.FAILED, [], "unreviewed-fix"),
            (fix_check.BUDGET_SPENT, [], "unreviewed-fix"),
            (fix_check.CONFLICTS, [], None),
        ):
            with self.subTest(status=status, human=human):
                data = {"status": status, "to_human": human}
                self.assertEqual(fix_check._stop_kind(data, None), kind)
                self.assertIsNone(fix_check._stop_kind(data, commit))

    def test_fix_check_runs_in_chunk_workflow(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        workspace = self.chunk()
        proposed = (ws.read_json(workspace.next_path, {}) or {})["allowed"]
        self.assertEqual([entry["command"] for entry in proposed], ["release fix-check", "release defer"])
        commit = self.fix_on("fix", FIXED_LIB)
        self.fix_check(commit, "c01/F1")
        kinds = [line.get("kind") for line in ws.read_jsonl(workspace.interventions_path)]
        self.assertEqual(kinds, [])
        events = [e for e in workspace.read_state()["events"] if e.get("stage") == "fix_check"]
        self.assertEqual(len(events), 1)
        path = os.path.join(workspace.execution_dir, "fix-checks", "%s.json" % commit[:12])
        self.assertEqual(events[0]["record_sha256"], home_state.file_sha256(path))
        record = ws.read_json(path, {}) or {}
        self.assertEqual(record["budget"], {"used": 1, "limit": 50})
        seat = cast_mod.seats(cast_mod.load(workspace, self.store()), "fix_check")[0]
        self.assertEqual(record["seat"]["provider"], seat["provider"])
        self.assertNotIn("fix_stop", workspace.read_state())
        self.assertFalse(os.path.exists(self.workspace().state_path))

    def test_a_scope_stop_during_the_check_ends_it(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        self.head = self.fix_on("fix", FIXED_LIB)  # the commit whose worktree is left
        before = self.written()
        self.reply("fix_checker", answer())
        calls = self.stopped_in_first_run("release", "fix-check", self.head, "--finding", "c01/F1")
        self.assertEqual(calls, [])
        self.assertEqual(self.written(), before)

    def test_fix_check_refusals(self):
        self.sweep(finding())
        commit = self.fix_on("fix", FIXED_LIB)
        before = len(self.traced())
        with self.subTest(case="not accepted"):
            self.fix_check(commit, "c01/F1", expected=2)
        self.triage("accepted", "F1")
        for name, ref in (("the sweep's own head", self.head), ("before it", "v1"), ("no commit", "nowhere")):
            with self.subTest(case=name):
                self.fix_check(ref, "c01/F1", expected=2)
        self.assertEqual(len(self.traced()), before)

    def test_a_finding_of_the_cross_change_round_has_no_checker(self):
        self.sweep(others={CROSSED: finding()})
        self.triage("accepted", "F1", workflow=self.chunk("x").workflow)
        commit = self.fix_on("fix", FIXED_LIB)
        before = len(self.traced())
        code, out, err = run_cli("release", "fix-check", commit, "--finding", "x/F1")
        self.assertEqual(code, 2, out + err)
        self.assertIn("the findings of the cross-change round have no fix checker: sweep again", err)
        self.assertEqual(len(self.traced()), before)

    def test_the_commands_classes_are_known(self):
        for name in ("review range", "release sweep", "release check", "release defer", "release fix-check"):
            self.assertIsNotNone(interventions.command_class(name), name)


if __name__ == "__main__":
    unittest.main()
