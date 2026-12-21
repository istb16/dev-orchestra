"""``docs/v2/baseline-1.6.0.md`` against its evidence file (T3 plan section 8).

No git here: the shas are compared as text, and ``scripts/check_baseline.py``
checks them against the history in CI.
"""

from __future__ import annotations

import csv
import os
import re
import unittest
from typing import Dict, List

from helpers import REPO_ROOT

DOC = os.path.join(REPO_ROOT, "docs", "v2", "baseline-1.6.0.md")
EVIDENCE = os.path.join(REPO_ROOT, "docs", "v2", "baseline-1.6.0-evidence.tsv")

IDS = ["451-%d" % n for n in range(1, 20)] + ["454-%d" % n for n in range(1, 4)]
SEVERITIES = {"high", "medium", "low"}
CATEGORIES = {"correctness", "security", "concurrency", "performance", "docs-style", "pre-existing"}
NOT_COUNTED = {"pre-existing", "docs-style"}
SHA = re.compile(r"\A[0-9a-f]{40}\Z")
SHORT = re.compile(r"`([0-9a-f]{10})`")


def _cells(line: str) -> List[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def doc_rows() -> List[Dict[str, str]]:
    """The rows of the document's list, keyed by its header."""
    with open(DOC, encoding="utf-8") as handle:
        lines = handle.read().split("## The list", 1)[1].splitlines()
    table = [line for line in lines if line.startswith("|")]
    header = _cells(table[0])
    return [dict(zip(header, _cells(line), strict=True)) for line in table[2:]]


def doc_totals() -> Dict[str, int]:
    with open(DOC, encoding="utf-8") as handle:
        section = handle.read().split("## Totals", 1)[1].split("##", 1)[0]
    totals = {}
    for line in section.splitlines():
        cells = _cells(line) if line.startswith("|") else []
        if len(cells) == 2 and cells[1].isdigit():
            totals[cells[0]] = int(cells[1])
    return totals


def evidence_rows() -> List[Dict[str, str]]:
    with open(EVIDENCE, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


class TestTheList(unittest.TestCase):
    def setUp(self):
        self.rows = doc_rows()

    def test_the_22_ids_in_order(self):
        self.assertEqual([row["ID"] for row in self.rows], IDS)

    def test_severities_and_categories_are_from_the_allowed_sets(self):
        for row in self.rows:
            with self.subTest(row=row["ID"]):
                self.assertIn(row["Severity"], SEVERITIES)
                self.assertIn(row["Category (7.4)"], CATEGORIES)
                self.assertIn(row["Counts under 7.4"], ("yes", "no"))

    def test_counts_under_7_4_follows_the_definition(self):
        # Every introducing merge is inside the range (check_baseline holds that).
        for row in self.rows:
            with self.subTest(row=row["ID"]):
                counts = row["Severity"] in ("high", "medium") and row["Category (7.4)"] not in NOT_COUNTED
                self.assertEqual(row["Counts under 7.4"], "yes" if counts else "no")

    def test_the_totals_equal_the_rows(self):
        totals = doc_totals()
        self.assertEqual(totals["Listed"], len(self.rows))
        counted = sum(row["Counts under 7.4"] == "yes" for row in self.rows)
        self.assertEqual(totals["Counts under 7.4"], counted)
        in_range = [key for key in totals if key.startswith("Introduced inside")]
        self.assertEqual(len(in_range), 1)
        self.assertEqual(totals[in_range[0]], len(self.rows))

    def test_each_location_names_a_file_and_line(self):
        for row in self.rows:
            with self.subTest(row=row["ID"]):
                self.assertRegex(row["Location (at the fix's parent)"], r"\A`[\w./-]+:\d+`\Z")


class TestTheEvidence(unittest.TestCase):
    def setUp(self):
        self.doc = {row["ID"]: row for row in doc_rows()}
        self.evidence = evidence_rows()

    def test_one_line_per_id_in_order(self):
        self.assertEqual([row["id"] for row in self.evidence], IDS)

    def test_every_sha_is_full_and_every_subject_is_there(self):
        for row in self.evidence:
            with self.subTest(row=row["id"]):
                for key in ("evidence_sha", "introducing_merge", "fix_merge"):
                    self.assertRegex(row[key], SHA)
                self.assertTrue(row["evidence_subject"].strip())
                self.assertIn(row["method"], ("blame", "log -L"))

    def test_the_document_and_the_file_agree(self):
        for row in self.evidence:
            with self.subTest(row=row["id"]):
                doc = self.doc[row["id"]]
                introduced = doc["Introduced by (PR, merge sha)"]
                self.assertEqual(introduced.split()[0], row["introduced_by"])
                self.assertEqual(SHORT.findall(introduced), [row["introducing_merge"][:10]])
                range_shas = SHORT.findall(doc["Introducing range"].replace("^..", "` `"))
                self.assertEqual(range_shas, [row["introducing_merge"][:10]] * 2)
                self.assertEqual(doc["Fix PR"], row["fix_pr"])
                self.assertEqual(doc["Location (at the fix's parent)"], "`%s`" % row["location"])

    def test_a_followed_row_names_the_file_the_code_first_lived_in(self):
        for row in self.evidence:
            with self.subTest(row=row["id"]):
                self.assertEqual(bool(row["followed_from"]), row["method"] == "log -L")

    def test_each_fix_pr_has_one_merge(self):
        merges: Dict[str, set] = {}
        for row in self.evidence:
            merges.setdefault(row["fix_pr"], set()).add(row["fix_merge"])
        self.assertEqual(set(merges), {"#453", "#455"})
        self.assertTrue(all(len(found) == 1 for found in merges.values()))


if __name__ == "__main__":
    unittest.main()
