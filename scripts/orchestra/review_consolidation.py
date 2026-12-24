"""Consolidating the reports: dedup, triage, the fix brief, the round records."""

from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

from . import context as context_mod
from . import workspace as ws
from .review_common import (
    OUTSIDE_RANGE,
    PRE_EXISTING_CATEGORIES,
    PRE_EXISTING_TRIAGED_SEVERITIES,
    SEVERITIES,
    SEVERITY_RANK,
    TRIAGE_STATUSES,
    accepted_findings,
)
from .review_coverage import coverage_headline
from .review_fanout import ReviewerRun
from .review_parsing import _HEADER_MARKER, parse_findings
from .review_snapshot import ReviewError, snapshot_stamp

# --------------------------------------------------------------------------- consolidation

#: A code finding's triage fields beside ``triage`` and ``triage_note`` (T4,
#: ``triage --scope/--not``): carried and dropped with them.
TRIAGE_EXTRA = ("triage_note_sha256", "triage_scope", "triage_not")

_WORD_RE = re.compile(r"[a-z0-9]+")


def _fingerprint(text: str) -> str:
    return " ".join(_WORD_RE.findall((text or "").lower()))


def finding_key(finding: Dict[str, Any]) -> str:
    """A stable identity for one finding, independent of its position."""
    return "%s|%s" % (finding.get("file", ""), _fingerprint(finding.get("problem", ""))[:200])


def _line_number(value: str) -> Optional[int]:
    match = re.search(r"\d+", value or "")
    return int(match.group(0)) if match else None


def _same_locus(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Same file, and line numbers within 10 of each other -- or neither has one.

    A finding without a line number is about the file as a whole, which is
    not the same as being at every line in it: it used to match any finding
    in its file, and so absorbed a finding 300 lines away. Two without one
    are at the same place -- a design finding names a plan section as its
    file and has no line -- but one with a line and one without are not, and
    such a pair is left to ``duplicate_candidates`` to suggest.
    """
    if left.get("file") != right.get("file"):
        return False
    lnum, rnum = _line_number(left.get("line", "")), _line_number(right.get("line", ""))
    if lnum is None or rnum is None:
        return lnum is None and rnum is None
    return abs(lnum - rnum) <= 10


def _reporters(finding: Dict[str, Any]) -> set:
    """Who reported a finding: a parsed one's reviewer, or a merged one's list."""
    return set(finding.get("reported_by") or [finding.get("reviewer", "unknown")])


def are_duplicates(left: Dict[str, Any], right: Dict[str, Any], threshold: float = 0.72) -> bool:
    """Two findings are the same issue when they sit at the same place and say the same thing.

    Never two from one reviewer, for the reason ``duplicate_candidates`` never
    pairs them: reviewers are told not to report an issue twice, so two of
    theirs are two issues, and merging them loses one.
    """
    if _reporters(left) & _reporters(right):
        return False
    if not _same_locus(left, right):
        return False
    left_text = _fingerprint("%s %s" % (left.get("problem", ""), left.get("recommended_fix", "")))
    right_text = _fingerprint("%s %s" % (right.get("problem", ""), right.get("recommended_fix", "")))
    if not left_text or not right_text:
        return False
    if left.get("category") == right.get("category") and left_text == right_text:
        return True
    return difflib.SequenceMatcher(None, left_text, right_text).ratio() >= threshold


_BACKTICK_RE = re.compile(r"`([^`]{2,120})`")
_CODEISH_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+"
)
_STOPWORDS = frozenset(
    "the a an and or of to in on for with without any is are be it this that not no".split()
)


def code_tokens(finding: Dict[str, Any]) -> set:
    """Identifier-ish tokens a finding points at.

    Two reviewers describing the same bug rarely use the same prose, but they
    almost always quote the same code. That makes the quoted code a much better
    similarity signal than the wording -- good enough to *suggest* a duplicate,
    not good enough to merge on, because distinct bugs in one expression quote
    it identically too.
    """
    text = " ".join(str(finding.get(field, "")) for field in ("evidence", "problem", "recommended_fix"))
    tokens = set()
    for span in _BACKTICK_RE.findall(text):
        for token in _CODEISH_RE.findall(span):
            tokens.add(token.lower())
        bare = span.strip().lower()
        if bare and " " not in bare and len(bare) > 2:
            tokens.add(bare)
    for token in _CODEISH_RE.findall(text):
        tokens.add(token.lower())
    return {token for token in tokens if token not in _STOPWORDS}


def duplicate_candidates(findings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Cross-reviewer findings that may be the same issue, for the orchestrator.

    Only pairs from *different* reviewers are considered: reviewers are told not
    to report the same issue twice, so two findings from one reviewer are two
    issues by construction.
    """
    token_sets = [code_tokens(finding) for finding in findings]
    frequency: Dict[str, int] = {}
    for tokens in token_sets:
        for token in tokens:
            frequency[token] = frequency.get(token, 0) + 1

    pairs: List[Dict[str, Any]] = []
    for index, left in enumerate(findings):
        for offset, right in enumerate(findings[index + 1 :], start=index + 1):
            if left.get("file") != right.get("file"):
                continue
            if set(left.get("reported_by", [])) & set(right.get("reported_by", [])):
                continue
            shared = token_sets[index] & token_sets[offset]
            if not shared:
                continue
            # A token only these two findings mention is far stronger evidence
            # than one every finding in the file quotes, so rank by the rarest
            # match and let the orchestrator work down the list.
            pairs.append(
                {
                    "ids": [left["id"], right["id"]],
                    "file": left.get("file"),
                    "shared_code": sorted(shared, key=lambda token: (frequency[token], token))[:6],
                    "specificity": min(frequency[token] for token in shared),
                }
            )
    pairs.sort(key=lambda pair: (pair["specificity"], pair["ids"]))
    return pairs


#: What a tests finding forced to low says about it.
TESTS_FORCED = "tests: no failing input and wrong result"

#: The categories :func:`apply_tests_rule` reads.
_TESTS_CATEGORIES = ("tests", "test")

#: What stands in for an answer without being one.
_PLACEHOLDERS = ("n/a", "na", "none", "-", "tbd", "unknown")


def _concrete(value: Any) -> bool:
    """Whether a field of a tests finding says something: three characters, and no placeholder."""
    text = str(value or "").strip().strip("`").strip()
    if len(text) < 3 or text.lower() in _PLACEHOLDERS:
        return False
    return not (text.startswith("<") and text.endswith(">"))


def apply_tests_rule(findings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``findings``, each tests finding with no concrete failing input and wrong result made low.

    A tests finding that names neither describes a test somebody could write,
    not a fault somebody has. What the reviewer reported is kept in
    ``severity_reported``. For code findings only: a plan has no code yet to
    give a wrong result.
    """
    ruled: List[Dict[str, Any]] = []
    for finding in findings:
        category = str(finding.get("category") or "").strip().lower()
        if category in _TESTS_CATEGORIES and not (
            _concrete(finding.get("failing_input")) and _concrete(finding.get("wrong_result"))
        ):
            finding = dict(
                finding, severity="low", severity_reported=finding.get("severity"), forced=TESTS_FORCED
            )
        ruled.append(finding)
    return ruled


def consolidate_findings(findings: Sequence[Dict[str, Any]], threshold: float = 0.72) -> List[Dict[str, Any]]:
    """Merge duplicate findings across reviewers, keeping the strongest wording."""
    merged: List[Dict[str, Any]] = []
    for finding in sorted(findings, key=lambda f: SEVERITY_RANK.get(f.get("severity", "medium"), 2)):
        for existing in merged:
            if are_duplicates(existing, finding, threshold):
                _absorb(existing, finding)
                break
        else:
            entry = dict(finding)
            entry["reported_by"] = [finding.get("reviewer", "unknown")]
            entry["duplicate_count"] = 1
            entry.pop("reviewer", None)
            merged.append(entry)

    merged.sort(key=lambda f: (SEVERITY_RANK.get(f.get("severity", "medium"), 2), f.get("file", "")))
    for index, entry in enumerate(merged, 1):
        entry["id"] = "F%d" % index
        entry.setdefault("triage", "needs-triage")
        entry.setdefault("triage_note", "")
    return merged


#: What ``merged_reports`` keeps of each report a merged finding came from.
_REPORT_FIELDS = ("severity", "category", "line", "problem", "impact", "evidence", "recommended_fix")

#: What a ``tests`` finding is asked for beside them: kept only where the reviewer wrote it.
_TESTS_FIELDS = ("failing_input", "wrong_result")


def _report_record(finding: Dict[str, Any], reviewer: str) -> Dict[str, Any]:
    record: Dict[str, Any] = {"reviewer": reviewer}
    record.update({field: finding.get(field, "") for field in _REPORT_FIELDS})
    record.update({field: finding[field] for field in _TESTS_FIELDS if finding.get(field)})
    return record


def _absorb(target: Dict[str, Any], other: Dict[str, Any]) -> None:
    """Fold ``other`` into ``target``: the highest severity, the longest of each text.

    Each report as its reviewer wrote it is kept in ``merged_reports``, the
    first one included, because the longest-of-each-field result is no one
    report: a field the other wording had is otherwise gone.
    """
    if "merged_reports" not in target:
        target["merged_reports"] = [_report_record(target, target["reported_by"][0])]
    reviewer = other.get("reviewer", "unknown")
    target["merged_reports"].append(_report_record(other, reviewer))
    target["reported_by"].append(reviewer)
    # How many reviewers agree, which is what the count is read as. A reviewer
    # is never merged with itself, so this is also the number of reports.
    target["duplicate_count"] = len(target["reported_by"])
    if SEVERITY_RANK.get(other.get("severity", "medium"), 2) < SEVERITY_RANK.get(
        target.get("severity", "medium"), 2
    ):
        target["severity"] = other["severity"]
    for field in ("problem", "impact", "evidence", "recommended_fix", *_TESTS_FIELDS):
        if len(other.get(field, "")) > len(target.get(field, "")):
            target[field] = other[field]


_REPORT_SNAPSHOT_RE = re.compile(r"^-\s*Snapshot:\s*(\S+)\s*$", re.MULTILINE | re.IGNORECASE)


def report_snapshot(text: str) -> str:
    """The snapshot stamp ``run_reviews`` wrote into a report header."""
    match = _REPORT_SNAPSHOT_RE.search(text.partition(_HEADER_MARKER)[0])
    return match.group(1) if match else ""


def read_reports(
    workspace: ws.Workspace,
    reviewer_ids: Sequence[str],
    expected_snapshot: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Parse reviewer reports, skipping any written against another snapshot.

    Returns ``(findings, stale_reviewer_ids)``. Without the staleness check a
    re-consolidation silently mixes a previous round's findings into the current
    one, handing the fixer issues that were already fixed.
    """
    findings: List[Dict[str, Any]] = []
    stale: List[str] = []
    for reviewer_id in reviewer_ids:
        # No isfile pre-check: it can miss a report mid-rename (#358), and an
        # absent report reads as "", which yields no findings anyway.
        text = ws.read_text(workspace.reviewer_report_path(reviewer_id))
        if expected_snapshot:
            stamped = report_snapshot(text)
            if stamped and stamped != expected_snapshot:
                stale.append(reviewer_id)
                continue
        findings.extend(parse_findings(text, reviewer_id))
    return findings, stale


def collect_reports(
    workspace: ws.Workspace,
    reviewer_ids: Sequence[str],
    expected_snapshot: Optional[str] = None,
) -> List[Dict[str, Any]]:
    return read_reports(workspace, reviewer_ids, expected_snapshot)[0]


def review_lineage(workspace: ws.Workspace, workflow: str = "") -> str:
    """What makes a round a continuation of the last one rather than a new one.

    The round counter lives in the consolidated report, which is per project
    and outlives any one change. On its own that made the counter count
    *snapshots ever taken here*: a second branch, with an unrelated change,
    opened at round 3 and was refused -- and ``budget reset``, which says in
    so many words that this is now a fresh workflow, did not help, because the
    one counter that stopped the work was not in the ledger it resets.

    Three things identify the review, and a change in any of them starts the
    count again:

    * the workflow, so ``budget reset`` and the idle reset mean what they say
    * the branch, because another branch is another change
    * the base, because ``--base`` is the other way of saying which change

    The coverage mark is carried on the first two alone -- the same key is not
    right for both questions, and ``coverage_lineage`` says why.
    """
    meta = workspace.read_snapshot_meta()
    return "|".join([workflow or "", _branch(workspace.root), str(meta.get("base") or "")])


def coverage_lineage(lineage: str) -> str:
    """The part of ``review_lineage`` the unverified mark carries on.

    Everything but the base: the workflow and the branch. The base is "the
    other way of saying which change", which is exactly why it cannot gate the
    mark. Narrowing the diff with ``--base`` makes the *round* smaller; it does
    not make the change reviewed, so keying the carry on it would let the mark
    be dropped by the first thing a reader reaches for when they see one.

    The round counter still keys on the base -- a review of a different base is
    a different review to count -- so this takes the full key apart rather than
    being built beside it: there is one construction of the key, and this is a
    view of it.

    What that costs, and is accepted: a second, unrelated change on the same
    branch inherits the mark until a non-incremental snapshot is reviewed
    inline. That is the cautious direction for this to fail in, and
    ``review snapshot --full`` is the way out of it.
    """
    return "|".join(lineage.split("|")[:2])


def _branch(root: str) -> str:
    """The current branch, or "" when git cannot name one.

    A detached HEAD has no name to key on, so it keys on nothing and the
    counter behaves as it did before: carrying on is the cautious direction
    for a loop guard to fail in.
    """
    code, out, _ = ws.git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    name = out.strip() if code == 0 else ""
    return "" if name in ("", "HEAD") else name


def next_iteration(workspace: ws.Workspace, lineage: str = "", current_sha: Optional[str] = None) -> int:
    """Derive the review round from what is on disk.

    The iteration budget only stops a review->fix->re-review loop if the counter
    actually advances, so it must not depend on the caller passing a number: a
    new snapshot is a new round, and re-running against the same snapshot (after
    a reviewer failed, say) stays in the current one.

    ``current_sha`` names the snapshot this round *would* take, for a caller
    that has to know the round before it is allowed to write one. Left out, the
    snapshot on disk is the one being asked about.

    A round belonging to a different review starts at one. See
    ``review_lineage`` for what "different" means and why it has to.
    """
    previous = ws.read_json(workspace.consolidated_json_path, {}) or {}
    if not previous:
        return 1
    if lineage and str(previous.get("lineage") or "") != lineage:
        return 1
    recorded = int(previous.get("iteration", 0) or 0)
    previous_sha = str((previous.get("snapshot") or {}).get("sha256") or "")
    if current_sha is None:
        current_sha = str(workspace.read_snapshot_meta().get("sha256") or "")
    if previous_sha and current_sha and previous_sha == current_sha:
        return max(recorded, 1)
    return recorded + 1


def build_consolidation(
    workspace: ws.Workspace,
    runs: Sequence[Dict[str, Any]],
    findings: Sequence[Dict[str, Any]],
    iteration: int = 1,
    lineage: str = "",
    completed_round: Optional[str] = None,
    unreviewed_round: Optional[str] = None,
    blocking: Sequence[str] = (),
) -> Dict[str, Any]:
    """``consolidation_from`` the snapshot on disk and the last report written."""
    meta = workspace.read_snapshot_meta()
    last = ws.read_json(workspace.consolidated_json_path, {}) or {}
    return consolidation_from(
        meta,
        last,
        runs,
        findings,
        iteration,
        lineage,
        completed_round=completed_round,
        unreviewed_round=unreviewed_round,
        blocking=blocking,
    )


def consolidation_from(
    meta: Dict[str, Any],
    last: Dict[str, Any],
    runs: Sequence[Dict[str, Any]],
    findings: Sequence[Dict[str, Any]],
    iteration: int = 1,
    lineage: str = "",
    completed_round: Optional[str] = None,
    unreviewed_round: Optional[str] = None,
    blocking: Sequence[str] = (),
) -> Dict[str, Any]:
    """The round's report: consolidated findings, counts, and its coverage.

    ``completed_round`` is the round whose reviewers have all returned, passed
    only by the caller that ran them -- for a design round only once one of
    them returned a review, for a code round whenever it ran, since nothing
    is approved over a code round. Without it the report keeps the
    round the previous report named: the snapshot's metadata names a round as
    soon as it starts, and a re-consolidation during it -- or after it failed
    -- must not claim findings nobody has reported yet.

    ``unreviewed_round`` is the design round that ran to the end with no
    reviewer's review in it. It is not a round the findings belong to, but it
    is not one still running either: ``design approve`` may go ahead over it,
    where a running round has to be waited for.

    ``runs`` is the reviewer table, which by design holds entries that did not
    run this round -- see ``_merge_runs``. Coverage, ``snapshot.over_budget``
    and the ``snapshot_`` reviewer counts are all derived from the subset
    stamped with this snapshot, so that one report describes one snapshot; see
    ``_coverage`` for what the two coverage values mean, why one round's answer
    is not the whole change's, and ``coverage_lineage`` for the key the whole
    change's answer carries on.

    ``blocking`` is ``review.blocking_severities``: a pre-existing finding at
    one of them stays in triage (``_split_pre_existing``). A design round --
    a snapshot of ``strategy: plan`` -- sets nothing apart.
    """
    # Keyed by content, never by id: ids are positional (F1..Fn, severity
    # ordered) and get reassigned every round, so an id-keyed lookup silently
    # drops a decision -- or applies it to a different finding -- as soon as the
    # finding set changes, which is exactly what fixing things does.
    previous = _previous_by_key(last)
    if meta.get("strategy") == "plan":
        consolidated, pre_existing = consolidate_findings(findings), []
    else:
        merged = consolidate_findings(apply_tests_rule(findings))
        consolidated, pre_existing = _split_pre_existing(merged, previous, blocking)
    for index, entry in enumerate(consolidated, 1):
        entry["id"] = "F%d" % index
    for entry in consolidated:
        entry["key"] = finding_key(entry)
        old = _prior_triage(entry, previous)
        if old:
            entry["triage"] = old.get("triage", entry["triage"])
            entry["triage_note"] = old.get("triage_note", "")
            for key in TRIAGE_EXTRA:
                if key in old:
                    entry[key] = old[key]
            # Carried with the decision it marks, and only where there is one:
            # its absence is what tells a rebuilt default from a decision.
            if old.get("triage_set_at"):
                entry["triage_set_at"] = old.get("triage_set_at")
    candidates = duplicate_candidates(consolidated)
    by_id = {entry["id"]: entry for entry in consolidated}
    for pair in candidates:
        for finding_id in pair["ids"]:
            other = [other_id for other_id in pair["ids"] if other_id != finding_id]
            by_id[finding_id].setdefault("possible_duplicates", []).extend(other)
    current = _current_runs(runs, meta)
    counts = _counts(consolidated, runs, current)
    counts["duplicate_candidates"] = len(candidates)
    snapshot = {
        "sha256": meta.get("sha256"),
        "files": meta.get("files", []),
        # Read off this snapshot's reviewer entries rather than off the
        # snapshot's own metadata: which limit was in force and whether
        # --force was given are facts about the run. See ``BuiltPrompt``.
        "over_budget": any(run.get("over_budget") for run in current),
        "budget_chars": _budget_chars(current),
    }
    # Only from a snapshot that recorded them: a report without a scope is
    # what tells ``review_loop.round_scope`` to look at the snapshot instead.
    for key in ("scope", "recheck"):
        if key in meta:
            snapshot[key] = meta[key]
    # What ``review_tests`` judges the round by, kept with its findings: the
    # snapshot on disk moves on when the next round is taken, and a verdict
    # read off it would be about that round instead.
    if "tested_tree" in meta:
        snapshot["tested_tree"] = meta["tested_tree"]
        snapshot["taken_at"] = meta.get("generated_at")
    # The round these findings belong to: the last one that got as far as a
    # report, which is what a design approval is given over and what the
    # archived copy of this report is filed under.
    round_id = completed_round or (last.get("snapshot") or {}).get("round_id")
    if round_id:
        snapshot["round_id"] = round_id
    # Kept across a re-consolidation of that same round, and only of it: the
    # snapshot moves on the moment the next round starts.
    ended = unreviewed_round
    if ended is None and completed_round is None:
        ended = (last.get("snapshot") or {}).get("unreviewed_round")
    if ended and ended == meta.get("round_id"):
        snapshot["unreviewed_round"] = ended
    data = {
        "generated_at": ws.utcnow(),
        "iteration": iteration,
        #: Which review this round belongs to. Recorded so the next round can
        #: tell a re-review from an unrelated change that happens to share a
        #: project directory.
        "lineage": lineage,
        "snapshot": snapshot,
        "coverage": _coverage(runs, meta, iteration, lineage, last),
    }
    surrounding = _surrounding(current)
    if surrounding is not None:
        data["surrounding"] = surrounding
    # The risk judge's record of this round, kept across a rebuild of it and
    # only of it: a new round sets its own, or none under ``rules``.
    if round_id and "risk_judge" in last and (last.get("snapshot") or {}).get("round_id") == round_id:
        data["risk_judge"] = last["risk_judge"]
    data.update(
        {
            "reviewers": list(runs),
            "counts": counts,
            "duplicate_candidates": candidates,
            "findings": consolidated,
            "pre_existing": _number_pre_existing(pre_existing),
        }
    )
    return data


def _split_pre_existing(
    merged: Sequence[Dict[str, Any]],
    previous: Optional[Dict[str, Dict[str, Any]]] = None,
    blocking: Sequence[str] = (),
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``(normal, pre_existing)``: the merged findings to triage, and those that were there before.

    Run on the findings already merged, so one issue reported by two
    reviewers is one entry, on one side. An entry is set apart only when
    every report merged into it says "pre-existing" and its severity is
    below both critical and high and ``blocking``. One reviewer's free-text
    label, which the reviewed diff can steer, must not take a finding the
    loop blocks on out of its decision. Nor is one the last report may
    already hold and has not rejected (``_open_match``): on a fix-only round
    the original change's bug looks pre-existing beside the fix, and setting
    it apart would drop its ``accepted`` and call the round clean with the
    bug still in.

    Kept in triage is all such a finding gets. Whether it carries an earlier
    decision is ``_prior_triage``'s question, answered by wording alone: one
    that only stands near an earlier finding is a new report, ``needs-triage``.
    """
    previous = previous or {}
    held = set(PRE_EXISTING_TRIAGED_SEVERITIES) | {str(s).strip().lower() for s in blocking}
    normal: List[Dict[str, Any]] = []
    pre_existing: List[Dict[str, Any]] = []
    for entry in merged:
        reports = _reports_of(entry)
        labelled = all(
            str(report.get("category") or "").strip().lower() in PRE_EXISTING_CATEGORIES for report in reports
        )
        severity = str(entry.get("severity") or "medium").strip().lower()
        if not labelled or severity in held:
            normal.append(entry)
        elif any(_open_match(dict(report, file=entry.get("file", "")), previous) for report in reports):
            normal.append(entry)
        else:
            pre_existing.append(entry)
    return normal, pre_existing


def _reports_of(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each report merged into ``entry`` as its reviewer wrote it; ``entry`` itself for one report."""
    reports = [report for report in entry.get("merged_reports") or [] if isinstance(report, dict)]
    return reports or [entry]


def _open_match(finding: Dict[str, Any], previous: Dict[str, Dict[str, Any]]) -> bool:
    """Whether the last report may hold this finding and has not rejected it.

    By wording first: one whose wording the last report rejected is not
    looked for elsewhere, even beside a finding it did not reject. Then by
    place, since a reviewer seldom repeats its words between rounds: the same
    file, and line numbers on both within 10 of each other. Two findings
    without a line share no more than a file, so they are not taken for the
    same one here.
    """
    old = previous.get(finding_key(finding))
    if old is not None:
        return old.get("triage") != "rejected"
    for entry in previous.values():
        if entry.get("triage") != "rejected" and _near(finding, entry):
            return True
    return False


def _near(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Same file, and line numbers on both within 10 of each other."""
    if left.get("file") != right.get("file"):
        return False
    lnum, rnum = _line_number(left.get("line", "")), _line_number(right.get("line", ""))
    return lnum is not None and rnum is not None and abs(lnum - rnum) <= 10


def report_keys(entry: Dict[str, Any]) -> List[str]:
    """The key of each report merged into ``entry``: a re-report may use any of their wordings."""
    return [
        finding_key({"file": entry.get("file", ""), "problem": report.get("problem", "")})
        for report in entry.get("merged_reports") or []
        if isinstance(report, dict)
    ]


def _prior_triage(entry: Dict[str, Any], previous: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The earlier finding whose triage ``entry`` carries, or None for ``needs-triage``.

    Every report merged into the entry is looked up by its wording -- the
    entry's own, longest wording is one of them:

    - Only decisions that are not rejections: the entry carries one, its own
      wording's first. A report recognised in its own words keeps that
      finding's triage when another reviewer's new wording is merged with it,
      so an accepted bug re-reported on a fix-only round still blocks.
    - Only rejections, and every report recognised: still rejected.
    - A rejection beside anything else -- a report in new words, or a
      decision that is not a rejection: ``needs-triage``. The other report
      may be a different, real issue at the same place, and taking the
      merged entry as rejected would let the loop skip it; triage decides.
    """
    # ``merged_reports`` holds every report, the one the entry's own wording
    # came from included; an entry never merged is its own one report.
    own = previous.get(entry["key"])
    found = [previous.get(key) for key in report_keys(entry) or [entry["key"]]]
    known = [match for match in found if match is not None]
    rejected = [match for match in known if match.get("triage") == "rejected"]
    kept = [match for match in known if match.get("triage") != "rejected"]
    if kept and not rejected:
        return own if own in kept else kept[0]
    if rejected and not kept and len(known) == len(found):
        return own if own in rejected else rejected[0]
    return None


def _previous_by_key(last: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The last report's findings by ``finding_key``, for carrying their triage.

    A merged finding is keyed on its longest wording, so the wording of each
    report merged into it is a key to it too: a reviewer re-reporting it may
    use any of them. A finding's own key wins over another's merged wording.
    """
    entries = [entry for entry in last.get("findings") or [] if isinstance(entry, dict)]
    previous = {finding_key(entry): entry for entry in entries}
    for entry in entries:
        for key in report_keys(entry):
            previous.setdefault(key, entry)
    return previous


def _number_pre_existing(merged: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The merged findings set apart as pre-existing, ids ``P1..Pn`` and no triage.

    They are not the change's to fix, so they are kept out of ``findings`` --
    and with it out of the counts, the signature, the fix brief and the loop --
    and listed for the user to file as follow-ups.
    """
    merged = list(merged)
    for index, entry in enumerate(merged, 1):
        entry["id"] = "P%d" % index
        entry["key"] = finding_key(entry)
        entry.pop("triage", None)
        entry.pop("triage_note", None)
        for key in TRIAGE_EXTRA:
            entry.pop(key, None)
    return merged


def _surrounding(current: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The context this snapshot's reviewers were shown, if any of them were.

    ``shared`` only when every current entry carries the same record: after
    ``--only`` with a different setting, "shown to every reviewer" would be a
    claim about reviewers who were shown something else. A ``null`` under
    ``by_reviewer`` is an entry that built its prompt with the setting off --
    an entry that fell over before building one has no stamp, is not
    current, and so is not here at all. None when no entry carries one: a
    round with the setting off, a design round, a report from before it.
    """
    records = {str(run.get("id")): run.get("surrounding") for run in current}
    if not any(isinstance(record, dict) for record in records.values()):
        return None
    values = list(records.values())
    if all(isinstance(record, dict) for record in values) and all(record == values[0] for record in values):
        return {"shared": True, **cast(Dict[str, Any], values[0])}
    by_reviewer = {key: (record if isinstance(record, dict) else None) for key, record in records.items()}
    return {"shared": False, "by_reviewer": by_reviewer}


def _coverage(
    runs: Sequence[Dict[str, Any]],
    meta: Dict[str, Any],
    iteration: int,
    lineage: str,
    last: Dict[str, Any],
) -> Dict[str, Any]:
    """What was actually put in front of a reviewer -- this round, and overall.

    The definitions below are the ones in the Coverage section of
    ``references/reviews.md``, in the same words, with the same keys and the
    same values.

    ``coverage.round`` -- whether **this round's change body**
    (``review-target.diff``, or ``review-target.md`` for a design round; on an
    incremental round that diff is the fix alone) was inlined whole into every
    reviewer's prompt this round.

    * ``complete``: inlined for every reviewer. **Says nothing about the whole
      change.** On an incremental round it means "the fix was shown in full".
    * ``unverified``: handed to one or more reviewers as a file.
    * ``none``: no reviewer ran against this snapshot (none configured, none
      run since it was taken, or every entry predates this version).

    ``coverage.change`` -- **the whole change under review**.

    * ``unverified``: this workflow and branch (``coverage_lineage``) has a
      round whose ``round`` was ``unverified``, and since then no
      non-incremental snapshot (empty ``incremental_from``) has been reviewed
      with ``round: complete`` and at least one reviewer of *that* snapshot
      ``ok``.
    * ``complete``: that has happened, or no round was ever unverified.
    * ``none``: nothing on this workflow and branch has been reviewed yet.

    ``coverage.unverified_since`` -- the round number ``change: unverified``
    started at, when that number is one of *this* count's. ``null`` otherwise,
    which includes an ``unverified`` change whose mark was carried across a
    lineage change: the mark is what the carry is for and it survives, the
    number is not and does not. ``next_iteration`` restarts the count at 1 on a
    lineage change, so a number from the previous lineage would name a round
    the current count does not have -- ``iteration 1/2`` beside "since round
    3". Read the mark from ``change``, never from this being set.

    ``coverage.change_chars`` -- how many characters this round's change body
    was, as the runs recorded it (``null`` when no run did).

    The two are separate because an incremental round inlines only the fix.
    Judging the whole change by what *this* round inlined would let a fix-only
    round launder a partial one: accept the finding, fix it, inline the fix,
    NO_FINDINGS, clean -- with four fifths of the change still unread by
    anyone. So the unverified mark carries forward until a round shows the
    whole change to somebody.

    Every value above is derived from the entries stamped with *this*
    snapshot. The reviewer table is not that set: ``_merge_runs`` keeps a
    reviewer that did not run this time so the table stays complete, and
    ``review consolidate`` starts from the previous round's table -- so
    deriving coverage from all of it would answer for a snapshot nobody has
    read. ``read_reports`` already discards a report by its stamp; this is the
    same check on the entry that report came with.
    """
    current = _current_runs(runs, meta)
    # Entries with no delivery are left out rather than guessed at: a run that
    # fell over before its prompt was built, and every round recorded before
    # this version, genuinely have no answer to give.
    deliveries = [str(run.get("delivery") or "") for run in current if run.get("delivery")]
    if "file" in deliveries:
        this_round = "unverified"
    elif deliveries:
        this_round = "complete"
    else:
        this_round = "none"

    carried_mark, carried_since = _carried_unverified(lineage, last)

    # This snapshot's reviewers, not the table's: an entry from an earlier
    # round coming back ``ok`` is not somebody reading this change.
    reviewers_ok = sum(1 for run in current if run.get("status") == "ok")
    if this_round == "unverified":
        unverified = True
        unverified_since = iteration if carried_since is None else carried_since
    elif this_round == "complete" and not meta.get("incremental_from") and reviewers_ok >= 1:
        # Somebody read the whole change in full. Nothing else clears this --
        # an incremental round, a round every reviewer failed, and a round
        # with no reviewers all leave the mark where it was.
        unverified = False
        unverified_since = None
    else:
        unverified = carried_mark
        unverified_since = carried_since if carried_mark else None

    if unverified:
        change = "unverified"
    elif this_round == "none" and not carried_mark:
        change = "none"
    else:
        change = "complete"

    change_chars, inline_chars = _measured_chars(current)
    return {
        "round": this_round,
        "change": change,
        "unverified_since": unverified_since,
        "change_chars": change_chars,
        # The limit the size beside it was measured against. ``null`` where
        # ``change_chars`` is, and for a round recorded before the limit was
        # configurable -- the answer was 120,000 then, but nothing wrote it
        # down and this will not invent it.
        "inline_chars": inline_chars,
    }


def _carried_unverified(lineage: str, last: Dict[str, Any]) -> Tuple[bool, Any]:
    """The unverified mark the previous report carries into this round, and the round it started at.

    Carried on the lineage minus its base -- see ``coverage_lineage`` for why
    the base is the one part of the key that must not gate it. The mark and
    the round number it started at are carried separately: the mark is the
    safety property and survives a change of base, the round number belongs
    to a count that a lineage change restarts and is dropped with it.
    """
    carry_key = coverage_lineage(lineage)
    carried_mark = False
    carried_since = None
    previous = last.get("coverage")
    if isinstance(previous, dict) and (
        not carry_key or coverage_lineage(str(last.get("lineage") or "")) == carry_key
    ):
        since = previous.get("unverified_since")
        numbered = ws.is_int(since)
        # Read from ``change``, so a mark already carried without a number
        # carries on; ``unverified_since`` alone would drop it at the next
        # round.
        carried_mark = numbered or str(previous.get("change") or "") == "unverified"
        # The condition ``next_iteration`` restarts the count on, and the only
        # one under which the carried number still names a round of it. An
        # empty lineage says nothing, there as here, and continues the count.
        if numbered and not (lineage and str(last.get("lineage") or "") != lineage):
            carried_since = since
    return carried_mark, carried_since


def _measured_chars(current: Sequence[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    """``(change_chars, inline_chars)`` of this snapshot's round, or ``(None, None)`` when no run measured it.

    Both numbers come off the entry that decided the mark -- the first one
    handed a file when there is one, any measured entry otherwise. The limit
    is no longer one number per round: ``--only`` re-runs a reviewer and
    ``_merge_runs`` puts the fresh entry ahead of the retained ones, so one
    snapshot's entries can carry limits from two configurations. Reading the
    pair off one entry, and that the one whose delivery made the round
    unverified, keeps it one round's two numbers and never one round's size
    against another's limit -- a line naming a limit the size beside it does
    not exceed contradicts itself.
    """
    measured = [run for run in current if run.get("delivery")]
    decided = next(
        (run for run in measured if str(run.get("delivery")) == "file"),
        measured[0] if measured else None,
    )
    if decided is None:
        return None, None
    return int(decided.get("change_chars") or 0), int(decided.get("inline_chars") or 0) or None


def _budget_chars(current: Sequence[Dict[str, Any]]) -> Optional[int]:
    """What ``review.context.max_chars`` measured this round, per the runs.

    Not ``coverage.change_chars``, which is the body a reviewer was handed: on
    the design path the budget counted the plan and the request together and
    the body handed over was the plan alone. A report that printed the second
    number beside "over review.context.max_chars" would contradict itself.
    ``None`` when no run recorded one -- the same answer coverage gives.
    """
    for run in current:
        chars = run.get("budget_chars")
        if ws.is_int(chars) and chars:
            return chars
    return None


def _current_runs(runs: Sequence[Dict[str, Any]], meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The entries stamped with this snapshot -- the only ones it is judged on.

    The reviewer table is not that set: ``_merge_runs`` keeps a reviewer that
    did not run this time so the table stays complete. Coverage and the
    ``snapshot_`` counts both read this subset, so that the coverage line and
    the tally printed beside it describe the same snapshot.
    """
    return [run for run in runs if str(run.get("snapshot") or "") == snapshot_stamp(meta)]


def _counts(
    findings: Sequence[Dict[str, Any]],
    runs: Sequence[Dict[str, Any]],
    current: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Finding and reviewer tallies -- the reviewers counted twice, by design.

    ``reviewers_*`` is the whole table, which deliberately outlives the round;
    ``snapshot_reviewers_*`` is the subset stamped with the snapshot this
    report is about, the set ``_coverage`` answers from. They differ after
    ``--only``, and on a snapshot nobody has run against, and quoting one where
    the other is meant makes one report describe two snapshots. Both are named
    so neither can be read as the other; ``snapshot_reviewers`` reads the one
    that goes with a coverage value.
    """
    by_severity = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        by_severity[finding.get("severity", "medium")] = (
            by_severity.get(finding.get("severity", "medium"), 0) + 1
        )
    counts = {
        "findings_total": len(findings),
        "by_severity": by_severity,
        "duplicates_merged": sum(max(0, f.get("duplicate_count", 1) - 1) for f in findings),
    }
    for prefix, entries in (("", runs), ("snapshot_", current)):
        counts[prefix + "reviewers_total"] = len(entries)
        counts[prefix + "reviewers_ok"] = sum(1 for run in entries if run.get("status") == "ok")
        # Each reviewer lands in exactly one of the three, so the columns still
        # sum to the total. Counting "not ok" as failed would have put a
        # partial reviewer in two of them at once.
        counts[prefix + "reviewers_partial"] = sum(1 for run in entries if run.get("status") == "partial")
        counts[prefix + "reviewers_failed"] = sum(
            1 for run in entries if run.get("status") not in ("ok", "partial")
        )
    return counts


def _over_budget_line(snapshot: Dict[str, Any]) -> str:
    """That this round only ran because a human said so.

    It says who, because that is the part a reader of the report cannot see
    anywhere else: the orchestrator is told not to reach for ``--force``, so a
    round carrying this mark was a person's decision and the report has to
    name it as one. The size is the one the budget measured, recorded beside
    the flag it decided -- not ``coverage.change_chars``, which answers the
    other question this line is not about. See ``_budget_chars``.
    """
    chars = snapshot.get("budget_chars")
    return "- Change: %s chars, over review.context.max_chars -- reviewed only because --force was given" % (
        ws.fmt_size(chars)
    )


def _reviewer_lines(counts: Dict[str, Any]) -> List[str]:
    """The table's tally, and this snapshot's when the two differ.

    A single unnamed "Reviewers: 2 ok / 2 total" beside a coverage line about
    this snapshot is the report describing two snapshots at once -- the table
    outlives the round on purpose (``_merge_runs``), so after ``--only``, or on
    a snapshot nobody has run against, its tally is not this snapshot's. When
    the totals match, so do the sets: the scoped entries are a subset of the
    table, so one line says both. A report from before the scoped counts has
    only the one tally, and gets the line it always had.
    """
    lines = ["- Reviewers: %s" % _tally(counts, "")]
    scoped = counts.get("snapshot_reviewers_total")
    if scoped is not None and scoped != counts.get("reviewers_total"):
        lines.append("- Reviewers of this snapshot: %s" % _tally(counts, "snapshot_"))
    return lines


def _tally(counts: Dict[str, Any], prefix: str) -> str:
    line = "%s ok / %s total" % (
        counts.get(prefix + "reviewers_ok"),
        counts.get(prefix + "reviewers_total"),
    )
    partial = int(counts.get(prefix + "reviewers_partial") or 0)
    return line + (", %d partial" % partial if partial else "")


def render_consolidation(data: Dict[str, Any]) -> str:
    lines = _summary_lines(data)
    lines += _reviewer_table(data.get("reviewers", []))
    surrounding = data.get("surrounding")
    if isinstance(surrounding, dict):
        lines += _surrounding_section(surrounding)
    lines += _duplicates_section(data.get("duplicate_candidates") or [])
    lines += ["", "## Findings", ""]
    if not data.get("findings"):
        lines.append("No findings were reported.")
    for finding in data.get("findings", []):
        lines += _finding_block(finding)
    lines += _pre_existing_section(data.get("pre_existing") or [])
    return "\n".join(lines).rstrip() + "\n"


#: The longest problem a brief line shows, ``...`` included.
BRIEF_PROBLEM_CHARS = 140


def _one_line(text: Any, limit: int = BRIEF_PROBLEM_CHARS) -> str:
    """The first line of ``text``, cut to ``limit`` characters.

    Ends in ``...`` (ASCII, so any console prints it) when anything was left
    out, a later line included.
    """
    lines = str(text or "").strip().splitlines()
    first = lines[0].strip() if lines else ""
    if len(first) > limit or len(lines) > 1:
        first = first[: limit - 3].rstrip() + "..."
    return first


def brief_findings(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One short entry per finding: where it is, who saw it, and its problem in one line."""
    return [
        {
            "id": finding.get("id"),
            "severity": finding.get("severity"),
            "category": finding.get("category", "general"),
            "file": finding.get("file"),
            "line": finding.get("line"),
            "reported_by": list(finding.get("reported_by", [])),
            "triage": finding.get("triage", "needs-triage"),
            "problem": _one_line(finding.get("problem", "")),
            "possible_duplicates": list(dict.fromkeys(finding.get("possible_duplicates", []))),
        }
        for finding in data.get("findings", [])
    ]


def shown_duplicate_candidates(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The duplicate pairs whose findings are all in ``data["findings"]``.

    A view narrowed by ``--accepted`` or by ids would otherwise point triage
    at a finding it does not show.
    """
    shown = {finding.get("id") for finding in data.get("findings", [])}
    return [pair for pair in data.get("duplicate_candidates") or [] if set(pair.get("ids", [])) <= shown]


def render_brief(data: Dict[str, Any], command: str = "review show") -> str:
    """The report's head and one line per finding, for triage to pick from.

    Evidence and fixes are left out: ``<command> <id>`` prints a finding in
    full. ``consolidated.md`` is still the whole report.
    """
    lines = _summary_lines(data)
    shown = len(data.get("findings", []))
    total = (data.get("counts") or {}).get("findings_total")
    if isinstance(total, int) and shown != total:
        # The head counts the whole report; a narrowed view says how much of it is listed.
        lines.append("- Shown: %d of %d finding(s)" % (shown, total))
    candidates = shown_duplicate_candidates(data)
    if candidates:
        lines += ["", "## Possible duplicates (confirm during triage)", ""]
        lines += ["- %s  (%s)" % (" ~ ".join(pair["ids"]), pair.get("file", "?")) for pair in candidates]
    lines += ["", "## Findings", ""]
    entries = brief_findings(data)
    if not entries:
        lines.append("No findings were reported.")
    for entry in entries:
        line = entry.get("line")
        lines.append(
            "%s  %s  %s:%s  [%s]  %s  %s"
            % (
                entry["id"],
                str(entry.get("severity") or "medium").upper(),
                entry.get("file") or "?",
                "n/a" if line in (None, "") else line,
                ", ".join(entry["reported_by"]),
                entry["triage"],
                entry["problem"],
            )
        )
    if entries:
        lines += ["", "Full finding: %s <id> [<id> ...]" % command]
    return "\n".join(lines).rstrip() + "\n"


def render_findings(data: Dict[str, Any], ids: Sequence[str]) -> str:
    """The full block of each finding in ``ids``, in report order."""
    wanted = set(ids)
    lines: List[str] = []
    for finding in data.get("findings", []):
        if finding.get("id") in wanted:
            lines += _finding_block(finding)
    return "\n".join(lines).rstrip() + "\n"


def _pre_existing_section(findings: Sequence[Dict[str, Any]]) -> List[str]:
    """Problems that were there before the change, or nothing when there are none."""
    if not findings:
        return []
    lines = [
        "",
        "## Pre-existing, not triaged",
        "",
        "Reported as there before this change and not made worse by it. Not part of",
        "triage or the fix brief: file a follow-up for any worth fixing.",
        "",
    ]
    for finding in findings:
        lines += [
            "### %s [%s]" % (finding.get("id", "?"), str(finding.get("severity") or "medium").upper()),
            "",
            "- Location: `%s`:%s" % (finding.get("file", "?"), finding.get("line", "n/a")),
            "- Reported by: %s" % ", ".join(finding.get("reported_by", [])),
            "- Problem: %s" % finding.get("problem", ""),
            "- Impact: %s" % finding.get("impact", ""),
            *_labelled("- ", "Recommended fix", finding.get("recommended_fix", "")),
            "",
        ]
    return lines


def _summary_lines(data: Dict[str, Any]) -> List[str]:
    """The report's head: the round, its tallies, and what was measured about it."""
    counts = data.get("counts", {})
    lines = [
        "# Consolidated review",
        "",
        "- Generated: %s" % data.get("generated_at"),
        "- Iteration: %s" % data.get("iteration"),
        "- Snapshot: %s" % str(data.get("snapshot", {}).get("sha256", ""))[:12],
    ]
    lines += _reviewer_lines(counts)
    # Left out rather than reported as "none": a report written before this
    # version recorded no coverage at all, and a line saying so would claim it
    # had been measured and found empty.
    coverage = data.get("coverage")
    if isinstance(coverage, dict):
        lines.append(coverage_headline(coverage, counts))
    # Only when recorded, for the reason coverage is: a report from before the
    # setting, or with it off, measured nothing about context.
    surrounding = data.get("surrounding")
    if isinstance(surrounding, dict):
        lines.append(_surrounding_line(surrounding))
    # Only when it happened. A line on every report saying a round was *not*
    # over budget would bury the one round that was, and every report written
    # before this existed would be claiming something nobody measured.
    snapshot = data.get("snapshot") or {}
    if snapshot.get("over_budget"):
        lines.append(_over_budget_line(snapshot))
    lines.append(
        "- Findings: %s (%s duplicate report(s) merged)"
        % (counts.get("findings_total"), counts.get("duplicates_merged"))
    )
    # Only when there are some: a report from before the category, or a round
    # without one, has nothing to say about it.
    pre_existing = data.get("pre_existing") or []
    if pre_existing:
        lines.append("- Pre-existing (not triaged): %d" % len(pre_existing))
    return lines


def _reviewer_table(runs: Sequence[Dict[str, Any]]) -> List[str]:
    """The Reviewers section: one line per entry in the reviewer table."""
    lines = ["", "## Reviewers", ""]
    for run in runs:
        status = run.get("status")
        mark = "ok" if status == "ok" else ("PARTIAL" if status == "partial" else "FAILED")
        lines.append(
            "- %s [%s] %s / %s / %s -- %s"
            % (
                mark,
                run.get("role"),
                run.get("id"),
                run.get("provider"),
                run.get("model") or "unknown model",
                (run.get("error") or "%s finding(s)" % run.get("findings", 0)),
            )
        )
    return lines


def _duplicates_section(candidates: Sequence[Dict[str, Any]]) -> List[str]:
    """The possible duplicates for triage to confirm, or nothing when there are none."""
    if not candidates:
        return []
    lines = [
        "",
        "## Possible duplicates (confirm during triage)",
        "",
        "Different reviewers quoting the same code. Auto-merge stays conservative on",
        "purpose -- collapsing two distinct bugs hides one -- so these are suggestions.",
        "Mark a confirmed one with `review triage <id> --status duplicate`.",
        "",
    ]
    for pair in candidates:
        lines.append(
            "- %s  (`%s`, shared: %s)"
            % (
                " ~ ".join(pair["ids"]),
                pair.get("file", "?"),
                ", ".join("`%s`" % c for c in pair["shared_code"]),
            )
        )
    return lines


def _finding_block(finding: Dict[str, Any]) -> List[str]:
    """One finding, as its own subsection."""
    forced = []
    if finding.get("forced"):
        forced = ["- Severity forced from %s (%s)" % (finding.get("severity_reported"), finding["forced"])]
    concrete = [
        "- %s: %s" % (label, finding[key])
        for label, key in (("Failing input", "failing_input"), ("Wrong result", "wrong_result"))
        if finding.get(key)
    ]
    return [
        "### %s [%s] %s" % (finding["id"], finding["severity"].upper(), finding.get("category", "general")),
        "",
        "- Location: `%s`:%s" % (finding.get("file", "?"), finding.get("line", "n/a")),
        "- Reported by: %s" % ", ".join(finding.get("reported_by", [])),
        "- Possible duplicate of: %s"
        % (", ".join(dict.fromkeys(finding.get("possible_duplicates", []))) or "none"),
        "- Triage: %s%s"
        % (finding.get("triage", "needs-triage"), _note_suffix(finding.get("triage_note", ""))),
        *forced,
        *concrete,
        "- Problem: %s" % finding.get("problem", ""),
        "- Impact: %s" % finding.get("impact", ""),
        *_labelled("- ", "Evidence", finding.get("evidence", "")),
        *_labelled("- ", "Recommended fix", finding.get("recommended_fix", "")),
        *_merged_report_lines(finding),
        "",
    ]


def _merged_report_lines(finding: Dict[str, Any]) -> List[str]:
    """Each report a merged finding came from, in its own words. Nothing for one report."""
    reports = [entry for entry in finding.get("merged_reports") or [] if isinstance(entry, dict)]
    if not reports:
        return []
    lines = ["- Merged from:"]
    for entry in reports:
        lines.append(
            "  - %s (%s, line %s): %s"
            % (entry.get("reviewer"), entry.get("severity"), entry.get("line") or "n/a", entry.get("problem"))
        )
        fix = str(entry.get("recommended_fix") or "").strip()
        if fix:
            lines += _labelled("    ", "Fix", fix)
    return lines


def _labelled(prefix: str, label: str, value: Any) -> List[str]:
    """``<prefix><label>: <value>`` as markdown lines.

    A value of several lines -- code in a fence, as Evidence and a fix may
    hold -- goes on the lines below the label, indented as far as the text
    after ``prefix``. That keeps it inside the list item: at column 0 the
    code ends the list, and its closing fence opens a new block that swallows
    the rest of the document.
    """
    text = str(value or "")
    if "\n" not in text:
        return ["%s%s: %s" % (prefix, label, text)]
    indent = " " * len(prefix)
    return ["%s%s:" % (prefix, label)] + [indent + line if line.strip() else "" for line in text.splitlines()]


def surrounding_records(block: Dict[str, Any]) -> List[Tuple[str, Any]]:
    """``(reviewer id, record)`` for every record a surrounding block holds.

    One ``("", block)`` when the block is shared. Otherwise one pair per
    reviewer, whose record is None where that reviewer ran with the setting
    off. ``consolidated.md`` and ``review status`` both walk a block this way.
    """
    if block.get("shared") is False:
        return list((block.get("by_reviewer") or {}).items())
    return [("", block)]


def listed(record: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    """The mappings under ``record[key]``, and nothing else that list holds."""
    return [entry for entry in record.get(key) or [] if isinstance(entry, dict)]


def _surrounding_line(block: Dict[str, Any]) -> str:
    """The headline form of the context this snapshot's reviewers were shown."""
    if block.get("shared") is False:
        parts = []
        for reviewer_id, record in surrounding_records(block):
            if isinstance(record, dict):
                parts.append("%s: %s" % (reviewer_id, context_mod.brief(record)))
            else:
                parts.append("%s: none" % reviewer_id)
        return "- Surrounding context: differs by reviewer -- %s" % "; ".join(parts)
    return "- Surrounding context: enclosing -- %s" % context_mod.summary(block)


def _surrounding_section(block: Dict[str, Any]) -> List[str]:
    """Every symbol shown, every one left out, and every file not extracted, by name.

    Only when there is a name to give. A reviewer that fell over before its
    prompt was built is not here: the Reviewers table already says it failed.
    """
    if block.get("shared") is False:
        records = surrounding_records(block)
        if not any(
            isinstance(record, dict)
            and (record.get("adopted") or record.get("trimmed") or record.get("skipped"))
            for _, record in records
        ):
            return []
        lines = ["", "## Surrounding context"]
        for reviewer_id, record in records:
            lines += ["", "### %s" % reviewer_id, ""]
            if not isinstance(record, dict):
                lines.append("None (ran with review.context.surrounding none).")
            else:
                lines += _surrounding_names(record, "Shown")
        return lines
    if not (block.get("adopted") or block.get("trimmed") or block.get("skipped")):
        return []
    return ["", "## Surrounding context", "", *_surrounding_names(block, "Shown to every reviewer")]


def _surrounding_names(record: Dict[str, Any], shown: str) -> List[str]:
    lines: List[str] = []
    adopted = listed(record, "adopted")
    trimmed = listed(record, "trimmed")
    if adopted:
        lines.append(
            "%s (%d symbol(s), %s chars):"
            % (shown, len(adopted), ws.fmt_int(int(record.get("adopted_chars") or 0)))
        )
        lines += ["- %s" % context_mod.describe(c) for c in adopted]
    else:
        lines.append("Nothing adopted (%s)." % (record.get("reason") or "no budget"))
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for candidate in trimmed:
        groups.setdefault(str(candidate.get("reason") or "budget"), []).append(candidate)
    for reason, members in groups.items():
        lines += ["", "Left out (%s):" % reason]
        lines += ["- %s" % context_mod.describe(c) for c in members]
    skipped = listed(record, "skipped")
    if skipped:
        lines += ["", "Not extracted (%d file(s)):" % len(skipped)]
        lines += ["- `%s` -- %s" % (entry.get("path"), entry.get("reason") or "?") for entry in skipped]
    return lines


def _note_suffix(note: str) -> str:
    return " (%s)" % note if note else ""


#: ``findings_signature`` of a round that found nothing.
NO_FINDINGS_SIGNATURE = "no-findings"


def findings_signature(data: Dict[str, Any]) -> str:
    """A stable fingerprint of a round's outcome.

    Two rounds with the same signature mean the fix changed nothing the
    reviewers can see, which is a reason to stop that arrives sooner and more
    accurately than an iteration budget.
    """
    keys = sorted(
        finding.get("key") or finding_key(finding)
        for finding in data.get("findings", [])
        if finding.get("triage") not in ("rejected", "duplicate")
    )
    if not keys:
        return NO_FINDINGS_SIGNATURE
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()[:16]


def set_triage(
    data: Dict[str, Any],
    finding_id: str,
    status: str,
    note: str = "",
    scope: Optional[Sequence[str]] = None,
    not_: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Record a triage decision on ``finding_id``.

    With ``scope`` or ``not_`` given -- lists, possibly empty; the CLI gives
    both for an ``accepted`` code finding and neither otherwise (T4) -- the
    finding also keeps ``triage_note_sha256`` (of the note's UTF-8 bytes),
    ``triage_scope`` and ``triage_not``. With both None it drops any it had.
    """
    # ``pre-existing`` is a range's alone, which the gate decides (``stage_gate``).
    if status not in (*TRIAGE_STATUSES, OUTSIDE_RANGE):
        raise ReviewError(
            "unknown triage status %r (expected one of %s)" % (status, ", ".join(TRIAGE_STATUSES))
        )
    for finding in data.get("findings", []):
        if finding.get("id") == finding_id:
            finding["triage"] = status
            finding["triage_note"] = note
            for key in TRIAGE_EXTRA:
                finding.pop(key, None)
            if scope is not None or not_ is not None:
                finding["triage_note_sha256"] = hashlib.sha256(note.encode("utf-8")).hexdigest()
                finding["triage_scope"] = list(scope or [])
                finding["triage_not"] = list(not_ or [])
            # Written with every decision, ``needs-triage`` included: a rebuilt
            # report defaults a finding to ``needs-triage`` too, and only this
            # says the owner put it back there rather than never deciding.
            finding["triage_set_at"] = ws.utcnow()
            return data
    raise ReviewError("no finding with id %r" % finding_id)


def round_key(data: Dict[str, Any]) -> Tuple[str, str]:
    """The round a consolidated report belongs to: ``(sha12, round_id)``.

    The sha alone does not name a round. Freezing the same plan or the same
    tree again repeats it, and the round id is what tells the two rounds
    apart. The surrounding-context side of a measured pair is deliberately
    not part of it: the pair reads one freeze twice and is one round.

    Taken from the report's content, never its file name, so the archive and
    the live report of one round compare equal. ``("", "")`` for a report
    written before anything was frozen.
    """
    snapshot = data.get("snapshot")
    # A mangled entry is no round, rather than a crash in every reader of the archive.
    if not isinstance(snapshot, dict):
        return "", ""
    sha = str(snapshot.get("sha256") or "")
    if not sha:
        return "", ""
    return snapshot_stamp(snapshot), str(snapshot.get("round_id") or "")


def update_consolidation(
    workspace: ws.Workspace, change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]
) -> Optional[Dict[str, Any]]:
    """Read the live report, let ``change`` decide what replaces it, and save
    that, all under the report's lock. Returns what was saved.

    ``change`` is given the report on disk (empty when there is none) and
    returns the report to save -- that one, changed, or a new one built while
    the lock is held -- or None to save nothing. Whatever it raises leaves the
    report as it was.

    Two writers that each read the report, changed their copy and wrote it
    back lost whichever decision was written first: two ``review triage``
    calls side by side, or a triage made while a round was being built. The
    lock is not re-entrant, so ``change`` must not call this again.
    """
    with ws.file_lock(workspace.consolidated_json_path):
        data = ws.read_json(workspace.consolidated_json_path, {}) or {}
        updated = change(data)
        if updated is not None:
            save_consolidation(workspace, updated)
    return updated


def save_consolidation(workspace: ws.Workspace, data: Dict[str, Any]) -> str:
    """Write the live report and its round's archived copy; return the copy's path.

    Unlocked: a caller that read the report first saves through
    :func:`update_consolidation` instead.

    The live report is what everything downstream reads, and the next round
    replaces it. The copy under ``rounds/`` is the same record kept after
    that, overwritten only by a later write to the same round -- a re-run,
    a re-consolidation, a triage. Only the json is archived: the markdown is
    a rendering of it.

    A report with no snapshot sha gets no copy and ``""`` back. It was written
    before anything was frozen, so there is no round it could belong to, and
    no reviewer event will ever ask for it. Nor does one built for another
    round than its own -- see ``_built_for_another_round``.
    """
    ws.write_json(workspace.consolidated_json_path, data)
    ws.write_text(workspace.consolidated_md_path, render_consolidation(data))
    if not (data.get("snapshot") or {}).get("sha256"):
        return ""
    if _built_for_another_round(workspace, data):
        return ""
    path = workspace.round_report_path(round_key(data))
    ws.write_json(path, data)
    return path


def _built_for_another_round(workspace: ws.Workspace, data: Dict[str, Any]) -> bool:
    """Whether a report was built after the current freeze under an older round's id.

    A design round no reviewer returned a review for, and a re-consolidation
    before the round's reviewers are back, keep the round id of the last
    report (see ``consolidation_from``) over the current freeze's content.
    When the same plan or tree was frozen again, that is the older round's
    key, and filing the report under it would replace that round's findings
    and triage. A report built before the freeze -- the previous round's,
    triaged since -- is still its own round's.
    """
    meta = workspace.read_snapshot_meta()
    current = str(meta.get("round_id") or "")
    if not current or str((data.get("snapshot") or {}).get("round_id") or "") == current:
        return False
    return str(data.get("generated_at") or "") >= str(meta.get("generated_at") or "")


def recorded_rounds(workspace: ws.Workspace) -> List[Dict[str, Any]]:
    """Every round's report this workspace still has, one per round.

    The archived copies and the live report, which wins where both name one
    round: it is the same record, and the live one is what ``review status``
    shows. A workflow from before the archive existed has only the live
    report, and is read as one round. A live report built for another round
    than its own is no round's, and is left out rather than standing in for
    the round whose id it carries. Each entry is a copy of the report with
    ``live`` added.
    """
    rounds: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for path in ws.list_files(workspace.rounds_dir, ".json"):
        data = ws.read_json(path, None)
        if isinstance(data, dict) and round_key(data)[0]:
            rounds[round_key(data)] = dict(data, live=False)
    live = ws.read_json(workspace.consolidated_json_path, None)
    if isinstance(live, dict) and live and not _built_for_another_round(workspace, live):
        rounds[round_key(live)] = dict(live, live=True)
    return list(rounds.values())


def unresolved_blocking(
    data: Dict[str, Any], severities: Sequence[str] = ("critical", "high")
) -> List[Dict[str, Any]]:
    """Findings that should block completion: accepted or untriaged and severe."""
    blocking = []
    for finding in data.get("findings", []):
        if finding.get("severity") not in severities:
            continue
        if finding.get("triage") in ("rejected", "duplicate"):
            continue
        blocking.append(finding)
    return blocking


def render_fix_brief(data: Dict[str, Any], title: str = "Fix these accepted findings") -> str:
    """The prompt payload handed to the Review Fixer: accepted findings only.

    Every line here is billed twice: once as the reviewer's output and again
    as the fixer's input. So a field that is empty is omitted rather than sent
    as a label with nothing after it, and who reported a finding is dropped --
    the fixer's job is the same whoever noticed.

    ``title`` is the one thing a design brief needs to say differently: the
    findings are about a plan, so what is being asked for is a revision rather
    than a fix, and every item below the heading reads the same either way.
    """
    findings = accepted_findings(data)
    if not findings:
        return "No accepted findings. Nothing to fix.\n"
    lines = ["# %s" % title, ""]
    for finding in findings:
        lines += [
            "## %s [%s] %s:%s"
            % (
                finding["id"],
                finding["severity"].upper(),
                finding.get("file", "?"),
                finding.get("line", "n/a"),
            ),
            "",
        ]
        for label, key in (
            ("Category", "category"),
            ("Failing input", "failing_input"),
            ("Wrong result", "wrong_result"),
            ("Problem", "problem"),
            ("Impact", "impact"),
            ("Evidence", "evidence"),
            ("Fix", "recommended_fix"),
        ):
            value = str(finding.get(key) or "").strip()
            if value:
                lines += _labelled("- ", label, value)
        lines.append("")
    return "\n".join(lines)


def summarise_runs(runs: Sequence[ReviewerRun]) -> Tuple[int, int, int]:
    """``(ok, failed, partial)`` -- three columns that sum to ``len(runs)``.

    Partial is its own column rather than a kind of failure. The reviewer ran,
    and its findings are real; what is missing is the guarantee that it saw
    the whole change. Folding it into ``failed`` would have counted it twice
    against a total that has not changed.
    """
    ok = sum(1 for run in runs if run.status == "ok")
    partial = sum(1 for run in runs if run.status == "partial")
    return ok, len(runs) - ok - partial, partial
