"""``consolidated.md``: the consolidated report as Markdown, from the data ``review_consolidation`` builds."""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from . import context as context_mod
from . import workspace as ws
from .review_coverage import coverage_headline


def _reviewer_lines(counts: Dict[str, Any]) -> List[str]:
    """The table's tally, and this snapshot's when the two differ.

    A single unnamed "Reviewers: 2 ok / 2 total" beside a coverage line about
    this snapshot is the report describing two snapshots at once -- on a
    snapshot not every entry ran against, the table's tally is not its own. When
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
        "Mark a confirmed one with `triage <ID> --status duplicate`, a plan's with",
        "`triage --design <ID> --status duplicate`.",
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
    off. ``consolidated.md`` walks a block this way.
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
