"""The top-level keys of every command's ``--json`` output (#242).

The compatibility promise lets a key be added but never removed or renamed,
so each command is held to the keys it prints today as a subset: a new key
passes, a missing one fails. The commands are the ones cli.md lists between
its ``json-commands`` markers, and a command added there without keys here
fails too. references/json.md documents each command's keys, and is held to
the same list: every key here is in its table, and every key its table says
is always printed is here.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from helpers import REPO_ROOT, IsolatedCase, has_git, run_cli
from test_units import plan

from orchestrator import acceptance as acceptance_mod
from orchestrator import approval as approval_mod
from orchestrator import config as config_mod
from orchestrator import jobs as jobs_mod
from orchestrator import project_guide
from orchestrator import project_metrics as pm
from orchestrator import project_store as store
from orchestrator import review as review_mod
from orchestrator import units as units_mod
from orchestrator import workspace as ws
from orchestrator import worktrees as worktrees_mod

FINDING = """## Finding
- Severity: high
- File: app.py
- Line: 2
- Category: correctness
- Problem: subtraction was used where addition was intended
- Impact: every caller gets the wrong total
- Evidence: return a - b
- Recommended fix: restore the addition
"""

JOB_ID = "implementer-1"

PAST = "2020-01-01T00:00:00Z"
#: The keys of each ``project show`` task's ``metrics`` (#440).
METRICS_KEYS = sorted(
    [
        "cost_usd",
        "from_copy",
        "priced",
        "reviewers",
        "reviewers_complete",
        "run_time_complete",
        "run_time_seconds",
        "send_backs",
        "tokens",
        "tokens_complete",
        "unread",
        "workflows",
    ]
)
EARLIER = "2019-01-01T00:00:00Z"


def project_task(decision: Optional[Dict[str, Any]], *workflows: Dict[str, Any]) -> Dict[str, Any]:
    """A task's record in a Project's ``state.json``."""
    return {"workflows": list(workflows), "decision": decision, "decision_history": [], "results": []}


#: What every ``project task`` decision command prints (#437).
DECISION_KEYS = [
    "active_released",
    "decision",
    "dependents",
    "notes",
    "previous_state",
    "project",
    "state",
    "steps",
    "task",
]


# Command -> (the arguments after it, the keys its object holds). For a
# command that prints a list or a mapping keyed by name, the keys are those
# of each entry, as LISTS and MAPPINGS below say.
KEYS: Dict[str, Tuple[List[str], List[str]]] = {
    "config show": ([], ["config", "global", "preset", "project", "providers", "reviewer_origins", "source"]),
    "config validate": ([], ["problems", "valid", "warnings"]),
    "config suggest-roles": (
        [],
        ["files", "notes", "root", "skipped", "source", "suggestions", "truncated", "written"],
    ),
    "model list": (
        [],
        ["adapter_error", "families", "fallback_updated", "installed", "models", "origin", "version"],
    ),
    "reviewer list": ([], ["id", "model", "origin", "provider", "role"]),
    "doctor": (
        ["--fast"],
        [
            "antigravity",
            "config",
            "design_panel_source",
            "design_reviewers",
            "language",
            "notes",
            "platform",
            "problems",
            "providers",
            "reviewers",
            "roles",
            "user_providers",
        ],
    ),
    "hooks status": (
        [],
        [
            "error",
            "events",
            "hooks_disabled",
            "plugin_root",
            "python",
            "reasons",
            "relay",
            "settings_path",
            "status",
        ],
    ),
    "run": (
        ["implementer", "--prompt", "go"],
        [
            "answered",
            "duration_seconds",
            "exit_code",
            "model",
            "output",
            "session_id",
            "stage",
            "stalled",
            "status",
            "timed_out",
        ],
    ),
    "review snapshot": (
        [],
        [
            "base",
            "base_commit",
            "bytes",
            "change_chars",
            "changed_paths",
            "condition_paths",
            "empty",
            "exclude_patterns",
            "files",
            "full_diff",
            "generated_at",
            "head",
            "incremental_from",
            "instruction_changes",
            "lines_added",
            "lines_deleted",
            "max_chars",
            "over_context",
            "recheck",
            "round_id",
            "scope",
            "sha256",
            "strategy",
            "tree",
            "untracked_included",
            "withheld",
        ],
    ),
    "review run": ([], ["counts", "failed", "ok", "optimization", "partial", "reviewers"]),
    "review consolidate": (
        [],
        [
            "counts",
            "coverage",
            "duplicate_candidates",
            "findings",
            "generated_at",
            "iteration",
            "lineage",
            "pre_existing",
            "reviewers",
            "snapshot",
        ],
    ),
    "review show": (
        [],
        [
            "counts",
            "coverage",
            "duplicate_candidates",
            "findings",
            "generated_at",
            "iteration",
            "lineage",
            "pre_existing",
            "reviewers",
            "snapshot",
        ],
    ),
    "review status": (
        [],
        [
            "accepted_count",
            "blocking",
            "blocking_count",
            "counts",
            "coverage",
            "final_fix",
            "final_fix_pending",
            "iteration",
            "iteration_budget_exhausted",
            "max_iterations",
            "max_review_iterations",
            "next_review",
            "over_budget",
            "re_review_recommended",
            "reviewers_partial",
            "round_scope",
            "wanted",
            "whole_change_recheck",
        ],
    ),
    "design approve": (
        [],
        [
            "already_approved",
            "approved_at",
            "decisions_sha256",
            "design_round",
            "open_findings",
            "open_findings_of_current_plan",
            "plan",
            "sha256",
            "workflow",
        ],
    ),
    "design questions show": (
        [],
        ["decisions_file", "mode", "pending", "questions", "rounds", "state", "workflow"],
    ),
    "state show": ([], ["events", "ledger", "runs", "updated_at", "version"]),
    "jobs list": ([], ["id", "output_file", "stage", "started_at", "status"]),
    "jobs show": ([JOB_ID], ["id", "output_file", "stage", "started_at", "status"]),
    "jobs wait": ([JOB_ID], ["id", "output_file", "stage", "started_at", "status"]),
    "budget show": (
        [],
        [
            "budgets",
            "in_flight",
            "passes",
            "runtime",
            "runtime_remaining_seconds",
            "signatures",
            "stalls",
            "started_at",
            "tokens",
            "total_delegated_runs",
        ],
    ),
    "tokens show": ([], ["by_label", "by_stage", "complete", "priced", "totals"]),
    "optimization report": (
        [],
        [
            "always_escalated",
            "architect_revisions",
            "billed_per_round",
            "billed_tokens",
            "by_context",
            "conditional",
            "design_billed_per_round",
            "design_billed_tokens",
            "design_measured_runs",
            "design_refused",
            "design_relevance",
            "design_reviewer_runs",
            "design_rounds",
            "design_tool_output_chars",
            "design_tool_output_chars_per_run",
            "design_tool_output_reported_runs",
            "design_tool_reported_runs",
            "design_tool_uses",
            "design_tool_uses_per_run",
            "escalated",
            "escalation_patterns",
            "estimated_saving",
            "gates",
            "levels",
            "measured_runs",
            "paired",
            "panel_reduced",
            "ran",
            "re_review",
            "refused",
            "refused_by",
            "relevance",
            "reviewer_runs",
            "rounds",
            "rounds_without_a_test_result",
            "scorecard",
            "tiers",
            "tool_output_chars",
            "tool_output_chars_per_run",
            "tool_output_reported_runs",
            "tool_reported_runs",
            "tool_uses",
            "tool_uses_per_run",
        ],
    ),
    "progress record": (["test", "--signature", "1 failed"], ["repeats", "stage", "stop"]),
    "workflow list": ([], ["current", "workflows"]),
    "workflow show": ([], ["also_active", "container", "dir", "origin", "root", "workflow"]),
    "workflow accept": (
        [],
        ["accepted_at", "head", "note", "replaced", "reviewed", "tested", "tree", "workflow"],
    ),
    # The loop passes the accepted tree as the revision, so it matches.
    "workflow check-accepted": (
        [],
        ["accepted_at", "accepted_tree", "files", "matches", "rev", "rev_tree", "workflow"],
    ),
    "status": (
        [],
        [
            "abandoned_stages",
            "acceptance",
            "also_active",
            "budgets",
            "design_approval",
            "design_questions",
            "design_review",
            "implementation",
            "in_flight",
            "instructions",
            "optimization",
            "progress",
            "reasons",
            "review",
            "runtime",
            "runtime_remaining_seconds",
            "stalls",
            "tiers",
            "tokens",
            "total_delegated_runs",
            "units_judge",
            "verdict",
            "workflow",
        ],
    ),
    "summary": (
        [],
        [
            "acceptance",
            "counts",
            "design_counts",
            "instructions",
            "models",
            "resume",
            "reviewers",
            "skipped",
            "stages",
            "tokens",
        ],
    ),
    "project init": (
        ["demo"],
        [
            "created_at",
            "definition_dir",
            "definitions_in_workspace",
            "project",
            "project_file",
            "state_dir",
            "title",
        ],
    ),
    "project task new": (
        ["t1", "--project", "demo"],
        ["depends_on", "project", "task", "task_file", "title", "undefined_dependencies"],
    ),
    "project list": ([], ["definitions_dir", "definitions_in_workspace", "projects"]),
    "project show": (
        ["--project", "demo"],
        [
            "active",
            "definition_dir",
            "drift",
            "next",
            "outcomes",
            "project",
            "state_file",
            "status",
            "tasks",
            "title",
            "unreadable",
            "waiting_on_human",
        ],
    ),
    # The workflow id is this workspace's, filled in by the test.
    "project task link": (
        ["t1", "--project", "demo"],
        ["active", "base_commit", "notes", "project", "state", "task", "workflow"],
    ),
    "project task report": (
        ["t1", "--project", "demo", "--summary", "done"],
        ["active_released", "notes", "project", "result", "task", "workflow"],
    ),
    # The decisions (#437), each on a task the test sets up by hand just before.
    "project task confirm": (["t3", "--project", "demo"], DECISION_KEYS),
    "project task accept": (["t1", "--project", "demo"], DECISION_KEYS),
    "project task send-back": (["t4", "--project", "demo", "--note", "again"], DECISION_KEYS),
    "project task hold": (["t5", "--project", "demo", "--note", "wait"], DECISION_KEYS),
    "project task resume": (["t5", "--project", "demo"], DECISION_KEYS),
    "project task reject": (["t6", "--project", "demo", "--note", "not needed"], DECISION_KEYS),
    "project task start": (
        ["t2", "--project", "demo"],
        [
            "active",
            "base_commit",
            "first_start",
            "n",
            "notes",
            "project",
            "send_back",
            "steps",
            "task",
            "workflow",
        ],
    ),
    "agent list": ([], ["agents", "fast", "notes"]),
    "agent show": (["role:architect"], ["agent", "fast", "notes"]),
    # Last: the plan with units they need replaces the approved one.
    "units status": ([], ["failed", "plan_sha256", "ready", "unit_tests", "units", "units_judge"]),
    "units merge": (["one"], ["files", "outside_files", "status", "unit"]),
}

# `review show --brief --json`: its own small object, and each finding entry.
BRIEF_KEYS = ["counts", "duplicate_candidates", "findings", "iteration", "pre_existing_count"]
BRIEF_FINDING_KEYS = [
    "category",
    "file",
    "id",
    "line",
    "possible_duplicates",
    "problem",
    "reported_by",
    "severity",
    "triage",
]

# A list of entries, or a mapping of name to entry: the keys are each entry's.
LISTS = ("reviewer list", "jobs list")
MAPPINGS = ("model list",)

JSON_COMMANDS = re.compile(r"<!-- json-commands: start -->(.*?)<!-- json-commands: end -->", re.DOTALL)


def documented() -> List[str]:
    text = (pathlib.Path(REPO_ROOT) / "references" / "cli.md").read_text(encoding="utf-8")
    match = JSON_COMMANDS.search(text)
    assert match is not None
    return re.findall(r"`([a-z -]+)`", match.group(1))


SECTION = re.compile(r"^### `([a-z -]+)`\n(.*?)(?=^#{2,3} |\Z)", re.MULTILINE | re.DOTALL)
ROW = re.compile(r"^\| `(\w+)` \| [^|]* \| (.*) \|$", re.MULTILINE)


def documented_shapes() -> Dict[str, Tuple[str, Dict[str, bool]]]:
    """json.md: command -> (the first word under its heading, key -> always printed).

    A key whose meaning starts with "Only" is printed only then.
    """
    text = (pathlib.Path(REPO_ROOT) / "references" / "json.md").read_text(encoding="utf-8")
    shapes: Dict[str, Tuple[str, Dict[str, bool]]] = {}
    for name, body in SECTION.findall(text):
        rows = {key: not meaning.startswith("Only") for key, meaning in ROW.findall(body)}
        shapes[name] = (body.split(None, 1)[0].rstrip(".,:"), rows)
    return shapes


class TestTheListIsCovered(unittest.TestCase):
    def test_every_documented_json_command_has_its_keys_here(self):
        self.assertEqual(sorted(documented()), sorted(KEYS))

    def test_the_json_reference_has_the_keys_here(self):
        shapes = documented_shapes()
        self.assertEqual(sorted(shapes), sorted(KEYS))
        for name, (_, keys) in KEYS.items():
            shape, rows = shapes[name]
            with self.subTest(command=name):
                expected = "List" if name in LISTS else "Mapping" if name in MAPPINGS else "Object"
                self.assertEqual(shape, expected)
                self.assertEqual(sorted(set(keys) - set(rows)), [], "printed, not in references/json.md")
                always = sorted(key for key, present in rows.items() if present)
                self.assertEqual(
                    sorted(set(always) - set(keys)), [], "documented as always printed, not here"
                )

    def test_the_json_reference_lists_the_brief_shape(self):
        text = (pathlib.Path(REPO_ROOT) / "references" / "json.md").read_text(encoding="utf-8")
        body = dict(SECTION.findall(text))["review show"]
        for key in BRIEF_KEYS + BRIEF_FINDING_KEYS:
            with self.subTest(key=key):
                self.assertIn("`%s`" % key, body)
        finding = {"id": "F1", "severity": "high", "file": "app.py", "line": 2, "problem": "p"}
        entries = review_mod.brief_findings({"findings": [finding]})
        self.assertEqual(sorted(entries[0]), BRIEF_FINDING_KEYS)


@unittest.skipUnless(has_git(), "git is required for review snapshot")
class TestJsonTopLevelKeys(IsolatedCase):
    """One cheap state in which every command has something to print."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(mock_dir)
        with open(os.path.join(mock_dir, "review.txt"), "w", encoding="utf-8") as handle:
            handle.write(FINDING)
        os.environ["DEV_ORCHESTRA_MOCK_DIR"] = mock_dir
        run_cli("config", "setup", "--defaults")
        for reviewer in ("claude-general", "codex-general", "claude-security", "claude-test"):
            run_cli("reviewer", "remove", reviewer)
        run_cli("reviewer", "add", "--provider", "mock", "--id", "m1", "--role", "general")
        run_cli("config", "set", "implementer.provider", "mock")
        workspace = self.cli_workspace()
        job = {
            "id": JOB_ID,
            "stage": "implementer",
            "status": "succeeded",
            "started_at": ws.utcnow(),
            "output_file": jobs_mod.output_path(workspace, JOB_ID),
        }
        jobs_mod.write_job(workspace, job)
        self.plan_path = workspace.plan_path

    def add_finished_unit(self, result: str = "") -> None:
        """A plan with unit ``one``, succeeded, for `units merge`.

        Its result changed nothing, or with ``result`` wrote that into
        ``app.py``; the working tree is left as it was.
        """
        workspace = self.cli_workspace()
        text = plan([{"name": "one", "files": ["app.py"]}])
        ws.write_text(self.plan_path, text)
        with units_mod.locked(workspace):
            state = units_mod.load_state(workspace)
            state["plan_sha256"] = approval_mod.plan_digest(text)
            units_mod.save_state(workspace, state)
        excludes = worktrees_mod.excludes(workspace)
        tree = ws.write_tree(self.project, excludes)
        changed = tree
        if result:
            before = ws.read_text(os.path.join(self.project, "app.py"))
            self.write("app.py", result)
            changed = ws.write_tree(self.project, excludes)
            self.write("app.py", before)
        self.assertTrue(tree and changed)
        record = {"status": units_mod.SUCCEEDED, "base_tree": tree, "result_tree": changed, "links": []}
        units_mod.update(workspace, "one", record)

    def project_paths(self) -> store.Paths:
        return store.locate(config_mod.load(self.project, validate_result=False))

    def project_state(self, tasks: Dict[str, Any]) -> None:
        """Project ``demo``'s ``state.json``, by hand: each task starts where its command needs it."""

        def mutate(state: Dict[str, Any]) -> None:
            state["tasks"].update(tasks)

        store.update_state(self.project_paths(), "demo", mutate)

    def add_ready_task_t2(self) -> None:
        """Task ``t2``, confirmed after an older workflow, so the dirty ``app.py`` does not stop a start.

        ``t2`` reads ``ready``: its ``demo.t2-1`` predates the decision, so it is
        not "not started yet", and its missing folder is drift. That does not
        change the exit code.
        """
        store.write_task(self.project_paths(), "demo", "t2", "t2")
        older = {"id": "demo.t2-1", "started_at": EARLIER, "current": True}
        self.project_state({"t2": project_task({"kind": "confirmed", "at": PAST}, older)})

    def set_up_decision(self, name: str) -> None:
        """The task a decision command (#437) is run on, in the state it takes."""
        paths = self.project_paths()
        if name == "project task confirm":
            store.write_task(paths, "demo", "t3", "t3")
        elif name == "project task accept":
            # t1 was reported just before, by `project task report`: accept its tree.
            code, _, err = run_cli("workflow", "accept", "--note", "yes")
            self.assertEqual(code, 0, err)
        elif name == "project task send-back":
            store.write_task(paths, "demo", "t4", "t4")
            reported = {"id": "demo.t4-1", "started_at": PAST, "current": True, "reported_at": PAST}
            self.project_state({"t4": project_task({"kind": "confirmed", "at": PAST}, reported)})
        elif name == "project task hold":
            store.write_task(paths, "demo", "t5", "t5")
            self.project_state({"t5": project_task({"kind": "confirmed", "at": PAST})})
        elif name == "project task reject":
            store.write_task(paths, "demo", "t6", "t6")

    def entries(self, name: str, payload: Any) -> List[Any]:
        if name in LISTS:
            self.assertIsInstance(payload, list)
            return payload
        if name in MAPPINGS:
            self.assertIsInstance(payload, dict)
            return list(payload.values())
        return [payload]

    def test_each_command_keeps_its_keys(self):
        # In this order: review run reads the snapshot, consolidate the run.
        for name, (arguments, keys) in KEYS.items():
            if name == "design approve":
                # Only now: a plan waiting for approval would stop `run`.
                ws.write_text(self.plan_path, "# Plan\n")
            if name == "units status":
                self.add_finished_unit()
            if name == "workflow check-accepted":
                entry = acceptance_mod.entry_of(self.cli_workspace().read_state())
                self.assertIsNotNone(entry, "workflow accept recorded nothing")
                arguments = [str((entry or {}).get("tree"))]
            if name == "project task link":
                self.project_state({"t1": project_task({"kind": "confirmed", "at": PAST})})
                arguments = [*arguments[:1], self.cli_workspace().workflow, *arguments[1:]]
            if name == "project task start":
                self.add_ready_task_t2()
            self.set_up_decision(name)
            with self.subTest(command=name):
                code, out, err = run_cli(*name.split(), *arguments, "--json")
                self.assertEqual(code, 0, err)
                entries = self.entries(name, json.loads(out))
                self.assertTrue(entries, "nothing to check")
                if name == "project show":
                    tasks = entries[0]["tasks"]
                    self.assertTrue(tasks)
                    for task in tasks:
                        self.assertIn("changed_since_confirmed", task)
                        self.assertEqual(sorted(task["metrics"]), METRICS_KEYS)
                        self.assertEqual(sorted(task["metrics"]["tokens"]), sorted(pm.TOKEN_FIELDS))
                    self.assertEqual(sorted(entries[0]["outcomes"]), ["accepted", "rejected", "success_rate"])
                if name == "project task report":
                    self.assertIn("run_time", entries[0]["result"])
                    self.assertIn("reviewer_runs", entries[0]["result"])
                for entry in entries:
                    self.assertIsInstance(entry, dict)
                    missing = sorted(set(keys) - set(entry))
                    self.assertEqual(missing, [], "%s --json lost %s" % (name, ", ".join(missing)))

    def test_units_merge_conflicted_and_resolved_keep_their_keys(self):
        self.add_finished_unit(result="unit\n")
        self.write("app.py", "main\n")
        code, out, err = run_cli("units", "merge", "one", "--json")
        self.assertEqual(code, units_mod.EXIT_CONFLICTS, err)
        payload = json.loads(out)
        self.assertEqual(sorted({"brief", "conflicts", "outside_files", "status", "unit"} - set(payload)), [])
        self.assertEqual((payload["status"], payload["conflicts"]), (units_mod.CONFLICTED, ["app.py"]))
        self.write("app.py", "resolved\n")
        code, out, err = run_cli("units", "merge", "one", "--resolved", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(sorted({"resolved_files", "status", "unit"} - set(payload)), [])
        self.assertEqual(payload["resolved_files"], ["app.py"])

    def test_jobs_wait_with_several_ids_lists_them(self):
        workspace = self.cli_workspace()
        other = JOB_ID + "-2"
        jobs_mod.write_job(
            workspace,
            {
                "id": other,
                "stage": "implementer",
                "status": "succeeded",
                "started_at": ws.utcnow(),
                "output_file": jobs_mod.output_path(workspace, other),
            },
        )
        code, out, err = run_cli("jobs", "wait", JOB_ID, other, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(sorted(payload), ["jobs"])
        self.assertEqual([job["id"] for job in payload["jobs"]], [JOB_ID, other])
        for job in payload["jobs"]:
            missing = sorted(set(KEYS["jobs wait"][1]) - set(job))
            self.assertEqual(missing, [], "jobs wait --json lost %s" % ", ".join(missing))

    def test_tier_and_re_review_keys(self):
        reason = "light: 1 file, none high-risk"
        choice = {"tier": "light", "source": "auto", "reason": reason, "cause": "light"}
        self.cli_workspace().record_event("implementer", "ok", {"tier": "light", "tier_choice": choice})
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        tiers = json.loads(out)["tiers"]
        self.assertEqual(sorted(tiers), ["implementer", "review_fixer"])
        self.assertEqual(sorted(tiers["implementer"]), ["cause", "reason", "source", "tier"])
        self.assertEqual(tiers["implementer"]["cause"], "light")
        self.assertIsNone(tiers["review_fixer"])
        code, out, err = run_cli("optimization", "report", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(sorted(report["re_review"]), sorted(report["relevance"]))
        self.assertEqual(sorted(report["tiers"]), ["implementer", "review_fixer"])
        for stage, group in report["tiers"].items():
            with self.subTest(stage=stage):
                self.assertEqual(
                    sorted(group),
                    ["by_source", "by_tier", "light_failed", "retried_on_role_model", "runs"],
                )
                self.assertEqual(sorted(group["by_source"]), ["auto", "explicit", "off"])

    def acceptance_of(self, command: str) -> Any:
        code, out, err = run_cli(command, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["acceptance"]

    def test_acceptance_keys_and_values(self):
        for command in ("status", "summary"):
            self.assertIsNone(self.acceptance_of(command), command)

        code, out, err = run_cli("workflow", "accept", "--json")
        self.assertEqual(code, 0, err)
        accepted = json.loads(out)
        entry_keys = {"tree", "head", "accepted_at", "note", "reviewed", "tested"}
        self.assertEqual(set(accepted), entry_keys | {"workflow", "replaced"})
        relation_keys = {"state", "tree", "files", "orchestrator_files"}

        code, out, err = run_cli("workflow", "check-accepted", accepted["tree"], "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            set(json.loads(out)),
            {"matches", "rev", "rev_tree", "accepted_tree", "accepted_at", "files", "workflow"},
        )

        def values(command: str) -> Tuple[Any, Any]:
            info = self.acceptance_of(command)
            self.assertIsInstance(info, dict, command)
            self.assertEqual(
                set(info), entry_keys | {"matches_working_tree", "changed_since", "dirty_submodules"}
            )
            self.assertEqual(info["tree"], accepted["tree"], command)
            self.assertEqual(info["dirty_submodules"], [], command)
            for key in ("reviewed", "tested"):
                self.assertEqual(set(info[key]), relation_keys, "%s %s" % (command, key))
            return info["matches_working_tree"], info["changed_since"]

        for command in ("status", "summary"):
            with self.subTest(command=command, case="matching"):
                self.assertEqual(values(command), (True, []))
        code, out, err = run_cli("summary", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["stages"][acceptance_mod.STAGE], "accepted")
        code, out, err = run_cli("summary")
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"accepted\s+tree")
        self.write("app.py", "def add(a, b):\n    return a * b\n")
        for command in ("status", "summary"):
            with self.subTest(command=command, case="changed"):
                self.assertEqual(values(command), (False, ["app.py"]))
        with mock.patch.object(acceptance_mod, "diff_paths", return_value=None):
            for command in ("status", "summary"):
                with self.subTest(command=command, case="git failure"):
                    self.assertEqual(values(command), (None, None))

    def status_json(self) -> Dict[str, Any]:
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn(project_guide.GUIDE, out)
        return json.loads(out)

    def test_status_json_is_the_same_with_a_project(self):
        """The Project line (#438) is text only: ``--json`` neither gains it nor reads a Project."""
        varying = ("runtime", "runtime_remaining_seconds")
        before = {key: value for key, value in self.status_json().items() if key not in varying}
        code, _, err = run_cli("project", "init", "demo")
        self.assertEqual(code, 0, err)
        after = {key: value for key, value in self.status_json().items() if key not in varying}
        self.assertEqual(after, before)
        with mock.patch.object(project_guide, "status_line", side_effect=RuntimeError("read")):
            self.status_json()

    def test_project_json_carries_no_pointer(self):
        """``project init``, ``show`` and ``task start`` keep their keys, and no ``references/project.md``."""
        for name in ("project init", "project show", "project task start"):
            if name == "project task start":
                self.add_ready_task_t2()
            with self.subTest(command=name):
                code, out, err = run_cli(*name.split(), *KEYS[name][0], "--json")
                self.assertEqual(code, 0, err)
                self.assertNotIn(project_guide.GUIDE, out)
                self.assertEqual(sorted(json.loads(out)), sorted(KEYS[name][1]))

    def test_model_list_names_every_built_in_provider(self):
        payload = json.loads(run_cli("model", "list", "--json")[1])
        for name in ("agy", "claude", "codex", "mock"):
            with self.subTest(provider=name):
                self.assertIn(name, payload)


if __name__ == "__main__":
    unittest.main()
