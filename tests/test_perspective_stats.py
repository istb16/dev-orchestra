"""``perspective_stats``: how often each perspective's findings were kept, as the judge is told (T6)."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List

from helpers import CliCase, run_cli
from test_cast_points import plan_of

from orchestra import perspective_stats, review_consolidation
from orchestra import tasks as tasks_mod
from orchestra import workspace as ws

SNAP = "b" * 64


class TestTheRates(CliCase):
    def reviewed(self, *triaged: str) -> None:
        """One code round of an opus correctness seat and a codex security seat.

        ``triaged`` is ``<perspective>:<triage>`` per finding.
        """
        models = {"correctness": ("claude", "claude-opus-5-1"), "security": ("codex", "recommended-coding")}
        runs = [
            {
                "id": "%s-%s" % (provider, name),
                "provider": provider,
                "model": model,
                "status": "ok",
                "snapshot": SNAP[:12],
                "usage": {},
            }
            for name, (provider, model) in models.items()
        ]
        findings: List[Dict[str, Any]] = []
        for number, entry in enumerate(triaged):
            name, triage = entry.split(":")
            findings.append(
                {
                    "id": "F%d" % number,
                    "key": "k%d" % number,
                    "severity": "medium",
                    "title": "finding %d" % number,
                    "reported_by": ["%s-%s" % (models[name][0], name)],
                    "triage": triage,
                    "triage_set_at": "t1",
                }
            )
        workspace = self.workspace()
        workspace.record_event("review", "ok", {"iteration": 1, "round_id": "r1", "reviewers": runs})
        report = {"iteration": 1, "snapshot": {"sha256": SNAP, "round_id": "r1"}, "findings": findings}
        os.makedirs(workspace.rounds_dir, exist_ok=True)
        ws.write_json(workspace.round_report_path(review_consolidation.round_key(report)), report)
        ws.write_json(workspace.consolidated_json_path, report)

    def test_rates_match_the_scorecard(self):
        self.start()
        self.reviewed(
            "correctness:accepted",
            "correctness:accepted",
            "correctness:rejected",
            "correctness:duplicate",
            "security:accepted",
            *["security:rejected"] * 9,
        )
        members = tasks_mod.members(self.project, self.workspace().container)
        found = perspective_stats.build(members)
        perspective_stats.save(self.workspace(), found)
        stored = ws.read_json(perspective_stats.path_of(self.workspace().container), None)
        self.assertEqual(stored, found)
        self.assertEqual((found["schema"], found["workflows"]), (1, 1))

        code, out, err = run_cli("report", "metrics", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        card = report["perspectives"]["code"]["reviewers"]
        for name, accepted, rejected, rate in (("correctness", 2, 1, 0.67), ("security", 1, 9, 0.1)):
            with self.subTest(perspective=name):
                own = found["perspectives"][name]
                self.assertEqual((own["accepted"], own["rejected"], own["rate"]), (accepted, rejected, rate))
                self.assertEqual((card[name]["accepted"], card[name]["rejected"]), (accepted, rejected))
        self.assertEqual(report["kept_rates"], found["perspectives"])
        # An alias and a full id are one model.
        self.assertEqual(list(found["perspectives"]["correctness"]["per_model"]), ["claude opus"])

        # A low rate is told, and drops nothing: who sits is still the rules' and the judge's.
        self.assertIn(
            "security: 1 accepted, 9 rejected (10% kept)", "\n".join(perspective_stats.table(found))
        )
        self.reply("architect", plan_of("src/auth.py"))
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        (first, _second) = [line for line in self.traced() if line.get("role") == "judge_cast"]
        self.assertIn("security: 1 accepted, 9 rejected (10% kept)", first["prompt_tail"])
        cast = ws.read_json(os.path.join(self.workspace().dir, "cast.json"), {})
        names = [seat["name"] for seat in cast["stages"]["review"]["perspectives"]]
        self.assertIn("security", names)

    def test_nothing_decided_has_no_rate(self):
        self.start()
        self.reviewed("security:needs-triage")
        found = perspective_stats.build(tasks_mod.members(self.project, self.workspace().container))
        self.assertIsNone(found["perspectives"]["security"]["rate"])
        self.assertEqual(perspective_stats.table(found), ["no finding has been accepted or rejected yet"])


if __name__ == "__main__":
    unittest.main()
