"""A report's coverage in words: which unclean state it is in, and what each reader says about it."""

from __future__ import annotations

from typing import Any, Dict

from . import workspace as ws


def snapshot_reviewers(counts: Dict[str, Any], column: str) -> int:
    """One reviewer column, counted over this snapshot's entries.

    Falls back to the table's column for a report written before the scoped
    counts existed: it is the better of the two answers available there, and
    the alternative is reading every such report as a round nobody ran.
    """
    scoped = counts.get("snapshot_reviewers_%s" % column)
    return int((counts.get("reviewers_%s" % column) if scoped is None else scoped) or 0)


def coverage_state(coverage: Dict[str, Any], counts: Dict[str, Any]) -> str:
    """Which unclean state a report's coverage is in, or ``""`` for none.

    * ``round_unverified``: this round handed the change body over as a file.
    * ``withheld``: reviewers ran, and every file of the round was withheld
      from them: they saw names and line counts, no contents.
    * ``no_reviewer``: the mark is carried and no reviewer ran against this
      snapshot. Nothing was inlined this round, because nothing ran.
    * ``none_ok``: reviewers ran against this snapshot and none came back
      ``ok``, so the round cleared nothing and neither would re-snapshotting.
    * ``fix_only``: the round's body was inlined and read, and the mark is
      still carried -- which, since ``_coverage`` clears it for exactly a
      non-incremental round with a reviewer ``ok``, means the body was the fix
      alone.
    """
    this_round = str(coverage.get("round") or "none")
    if this_round == "unverified":
        return "round_unverified"
    if this_round == "withheld":
        return "withheld"
    if str(coverage.get("change") or "none") != "unverified":
        return ""
    if this_round == "none":
        return "no_reviewer"
    if snapshot_reviewers(counts, "ok") == 0:
        return "none_ok"
    return "fix_only"


def unverified_phrase(coverage: Dict[str, Any]) -> str:
    """The mark in words, with the round it started at when there is one.

    The mark carries across a change of base and the round number cannot --
    see ``coverage.unverified_since`` in ``_coverage``. Both readers state the
    mark either way rather than print a round number that is not in the count
    beside it.
    """
    since = coverage.get("unverified_since")
    if ws.is_int(since):
        return "change unverified since round %d" % since
    return "change unverified"


#: ``consolidated.md``'s ``- Coverage:`` line for every state, as ``%(name)s`` templates.
_WORDING: Dict[str, str] = {
    "round_unverified": "- Coverage: round unverified -- the change body (%(size)s chars) was handed over "
    "as a file%(against)s; not a clean review",
    "withheld": "- Coverage: contents withheld -- no reviewer was shown the contents of any file of this "
    "round, only names and line counts",
    "no_reviewer": "- Coverage: %(mark)s -- no reviewer has run against this snapshot; run the round again",
    "none_ok": "- Coverage: %(mark)s -- no reviewer came back ok for this snapshot; run the round again",
    "fix_only": "- Coverage: %(mark)s -- this round inlined the fix only; a round that inlines "
    "the whole change clears it",
}


def coverage_headline(coverage: Dict[str, Any], counts: Dict[str, Any]) -> str:
    """The headline form of the two coverage values.

    An unverified round is the more urgent of the two and is stated on its
    own; a clean round carrying an older mark says what is missing, because
    the answer is not "run it again" -- the same snapshot gives the same
    answer. Each state names the one thing that is missing and nothing else:
    sending a reader to re-snapshot a snapshot that already holds the whole
    change inline points them away from the reviewer they actually lack.
    """
    state = coverage_state(coverage, counts)
    if not state:
        return "- Coverage: round %s, change %s" % (
            str(coverage.get("round") or "none"),
            str(coverage.get("change") or "none"),
        )
    values: Dict[str, Any] = {"mark": unverified_phrase(coverage)}
    if state == "round_unverified":
        chars = coverage.get("change_chars")
        values["size"] = ws.fmt_size(chars)
        # The limit rides along when the round recorded one, because it is
        # configuration: "handed over as a file" says nothing on its own once
        # the reader cannot assume which number decided that.
        limit = coverage.get("inline_chars")
        values["against"] = ""
        if isinstance(limit, int) and limit:
            values["against"] = " (review.context.inline_chars %s)" % ws.fmt_int(limit)
    return _WORDING[state] % values
