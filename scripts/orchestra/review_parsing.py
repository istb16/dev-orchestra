"""Reading a reviewer's report into findings."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .review_common import SEVERITIES

# --------------------------------------------------------------------------- parsing

_FIELD_RE = re.compile(
    r"^\s*(?:[-*+]\s*)?\*{0,2}(severity|file|line|lines|category|problem|impact|evidence|"
    r"recommended fix|recommendation|fix|failing input|wrong result)\*{0,2}\s*[:\uff1a]\s*(.*)$",
    re.IGNORECASE,
)
#: A finding header. Models reach for every emphasis style there is, so accept
#: ``## Finding``, ``**Finding 2**``, ``Finding 3:`` and bare ``Finding``. Being
#: strict here would read a report full of findings as zero, which is
#: indistinguishable from a clean review -- the worst way for this to fail.
_HEADER_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?\*{0,2}finding\b[^:\uff1a]{0,40}?\*{0,2}\s*[:\uff1a]?\s*$", re.IGNORECASE
)
_SEVERITY_LINE_RE = re.compile(r"^\s*(?:[-*+]\s*)?\*{0,2}severity\*{0,2}\s*[:\uff1a]", re.IGNORECASE)
_PLACE_LINE_RE = re.compile(r"^\s*(?:[-*+]\s*)?\*{0,2}(?:file|lines?)\*{0,2}\s*[:\uff1a]", re.IGNORECASE)
_NO_FINDINGS_RE = re.compile(r"^\s*\*{0,2}NO_FINDINGS\*{0,2}\s*$", re.MULTILINE)
_FIELD_ALIASES = {
    "lines": "line",
    "recommendation": "recommended_fix",
    "fix": "recommended_fix",
    "recommended fix": "recommended_fix",
}


def parse_findings(text: str, reviewer_id: str) -> List[Dict[str, Any]]:
    """Parse a reviewer report into structured findings. Tolerant by design."""
    if not text:
        return []
    blocks = _split_blocks(_strip_report_header(text))
    findings: List[Dict[str, Any]] = []
    for block in blocks:
        finding = _parse_block(block)
        if not finding:
            continue
        finding["reviewer"] = reviewer_id
        findings.append(finding)
    return findings


def _split_blocks(body: str) -> List[List[str]]:
    """Split a report body into per-finding line blocks.

    Headers are preferred, but a report that lost its headers entirely is still
    recoverable: each ``Severity:`` line starts a finding, since the required
    schema puts exactly one at the top of every block. One header over several
    findings is split the same way.

    A line inside a fenced block is code, never a header or a ``Severity:``
    line: ``finding = parse(x)`` there would otherwise cut the block in two and
    drop everything after it.
    """
    lines = body.splitlines()
    blocks = _split_on(lines, _HEADER_RE, keep_marker=False)
    if blocks:
        return [part for block in blocks for part in _split_headed(block)]
    return _split_on(lines, _SEVERITY_LINE_RE, keep_marker=True)


def _split_headed(block: List[str]) -> List[List[str]]:
    """``block`` cut at each ``Severity:`` line after its first that starts a finding of its own.

    What makes no finding stays with the one before it, so nothing of it is
    lost; so does one whose severity is no known word, as in quoted code, or
    that names no problem of its own. A ``File:`` or ``Line:`` right above the
    cut, blank lines aside, goes with what follows, unless that names a file
    itself or the finding above would be left with none.
    """
    if sum(1 for line in block if _SEVERITY_LINE_RE.match(line)) < 2:
        return [block]
    parts = _split_on(block, _SEVERITY_LINE_RE, keep_marker=True)
    found = [block[: len(block) - sum(map(len, parts[1:]))]]
    for part in parts[1:]:
        own = _parse_block(part) if _known_severity(part[0]) else None
        if own and own["problem"] and _parse_block(found[-1]):
            before = found[-1]
            cut = len(before)
            while cut and (not before[cut - 1].strip() or _PLACE_LINE_RE.match(before[cut - 1])):
                cut -= 1
            above = _parse_block(before[:cut])
            if own["file"] or not (above and above["file"]):
                cut = len(before)
            found[-1:] = [before[:cut], [*before[cut:], *part]]
        else:
            found[-1].extend(part)
    return found


def _known_severity(line: str) -> bool:
    word = _severity_word(_field_text(line))
    return bool(word) and (word.startswith(SEVERITIES) or word in _OTHER_SEVERITIES)


def _split_on(lines: List[str], marker: "re.Pattern[str]", keep_marker: bool) -> List[List[str]]:
    """Blocks starting at each line ``marker`` matches outside a fence."""
    blocks: List[List[str]] = []
    current: Optional[List[str]] = None
    closers = _Closers(lines)
    closer = -1
    for index, line in enumerate(lines):
        if index > closer:
            if marker.match(line):
                current = []
                blocks.append(current)
                if not keep_marker:
                    continue
            opener = _fence_opener(_field_text(line))
            if opener:
                closer = closers.after(index + 1, opener)
        if current is not None:
            current.append(line)
    return blocks


#: Code spans, and ``**`` between two words or before a name (``2**53``, ``**kwargs``): not emphasis.
_CODE_RE = re.compile(r"`[^`]*`|(?<=[\w)\]])\*\*(?=[\w(])")
_EMPHASIS_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")


def _unbold(text: str) -> str:
    """``text`` without its bold marks, the ``**`` of code kept: it goes to the fixer as it stands."""
    code: List[str] = []

    def put_by(match: "re.Match[str]") -> str:
        code.append(match.group(0))
        return "\0%d\0" % (len(code) - 1)

    plain = _EMPHASIS_RE.sub(r"\1", _CODE_RE.sub(put_by, text))
    return re.sub(r"\0(\d+)\0", lambda match: code[int(match.group(1))], plain)


def _labelled(line: str) -> Tuple[str, str]:
    """The label ``line`` begins with, lower case, or "", and its text.

    Models bold the labels in several ways (``**Severity:** high`` and
    ``**Severity**: high``); the label is found with every mark dropped.
    """
    match = _FIELD_RE.match(line.replace("**", ""))
    if not match:
        return "", _unbold(line).strip()
    after = re.split("[:\uff1a]", line, maxsplit=1)[1]
    label = line[: len(line) - len(after)]
    if label.count("**") % 2:  # the label's own bold ends after the colon, or with the line
        after = (
            after.replace("**", "", 1)
            if after.lstrip().startswith("**")
            else after.rstrip().removesuffix("**")
        )
    return match.group(1).lower(), _unbold(after).strip()


def _field_text(line: str) -> str:
    """``line`` as ``_parse_block`` reads it: without emphasis or a label."""
    return _labelled(line)[1]


def unparsed_report_warning(text: str, parsed: Sequence[Dict[str, Any]]) -> str:
    """Describe a report that produced nothing but does not claim to be clean.

    A reviewer must either report findings in the required shape or say
    ``NO_FINDINGS``. Anything else means the report could not be read, and that
    must never be reported to the orchestrator as "no problems found". Nor may
    one that says both: a ``Severity:`` line, or text under a finding's header,
    nothing was read from.
    """
    if parsed:
        return ""
    body = _strip_report_header(text or "")
    if _NO_FINDINGS_RE.search(body):
        lines = body.splitlines()
        headed = [line for block in _split_on(lines, _HEADER_RE, keep_marker=False) for line in block]
        unread = any(line.strip() and not _NO_FINDINGS_RE.match(line) for line in headed)
        if unread or _split_on(lines, _SEVERITY_LINE_RE, keep_marker=True):
            return "report says NO_FINDINGS and also holds a finding that could not be parsed"
        return ""
    if not body.strip():
        return "report was empty (no findings and no NO_FINDINGS)"
    return (
        "report could not be parsed: no findings in the required format and no "
        "NO_FINDINGS -- treat this reviewer as failed, not clean"
    )


#: Separates the header this skill writes from the reviewer's own body.
HEADER_MARKER = "\n---\n"


def _strip_report_header(text: str) -> str:
    head, sep, tail = text.partition(HEADER_MARKER)
    if sep and head.lstrip().startswith("# Review"):
        return tail
    return text


def _parse_block(lines: List[str]) -> Optional[Dict[str, Any]]:
    fields: Dict[str, List[str]] = {}
    key: Optional[str] = None
    # The fence being read through, the index of the line that closes it, and
    # how far its lines are indented. Inside a fence nothing is a label and
    # nothing is a heading: ``# comment`` and ``fix: ...`` are code there.
    fence = ""
    closers = _Closers(lines)
    closer = -1
    indent = 0
    for index, raw_line in enumerate(lines):
        if key and fence:
            if index == closer:
                fields[key].append(raw_line.strip())
                fence = ""
            else:
                fields[key].append(_dedent(raw_line.rstrip(), indent))
            continue
        label, text = _labelled(raw_line)
        if label:
            key = _FIELD_ALIASES.get(label, label)
            fields.setdefault(key, [])
        elif not key or not text or text.startswith("#"):
            continue
        if text:
            fields[key].append(text)
        opener = _fence_opener(text)
        if opener:
            # A fence nobody closes is read as ordinary lines: swallowing the
            # rest of the finding would lose more than the fence protects.
            closer = closers.after(index + 1, opener)
            if closer >= 0:
                fence, indent = opener, _indent_of(lines[closer])
    if not fields:
        return None
    finding: Dict[str, Any] = {
        "severity": _normalise_severity(_join(fields.get("severity"))),
        "file": normalise_path(_join(fields.get("file"))),
        "line": _join(fields.get("line")) or "n/a",
        "category": (_join(fields.get("category")) or "general").lower(),
        "problem": _join(fields.get("problem")),
        "impact": _join(fields.get("impact")),
        "evidence": _join_lines(fields.get("evidence")),
        "recommended_fix": _join_lines(fields.get("recommended_fix")),
    }
    if not finding["problem"] and not finding["evidence"]:
        return None
    # Asked of tests findings only (``review_consolidation.apply_tests_rule``).
    for label, name in (("failing input", "failing_input"), ("wrong result", "wrong_result")):
        value = _join(fields.get(label))
        if value:
            finding[name] = value
    return finding


#: The opening line of a fenced code block: three or more backticks or tildes,
#: then an optional info string such as ``python``.
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def _fence_opener(text: str) -> str:
    """The fence ``text`` opens, or "" when it opens none."""
    match = _FENCE_RE.match(text)
    if not match:
        return ""
    fence, info = match.groups()
    # A backtick fence's info string cannot hold a backtick, so a line that
    # opens and closes inline code with three backticks opens no fence.
    if fence[0] == "`" and "`" in info:
        return ""
    return fence


def _closing_line(lines: List[str], start: int, fence: str) -> int:
    """The index of the line that closes ``fence``, or -1.

    Only the same character closes a fence, at least as many of it, and with
    nothing else on the line, so a ``~~~`` inside a backtick fence is code.
    """
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if len(stripped) >= len(fence) and stripped == fence[0] * len(stripped):
            return index
    return -1


class _Closers:
    """:func:`_closing_line` for openers met in order, scanning each stretch
    of ``lines`` once per kind of fence.

    Looking ahead from every opener read to the end of the report for each
    one nobody closes, so a report of many unclosed openers -- reviewer
    output, which the diff under review can steer -- took quadratic time. The
    same lines close a fence of one character and length wherever it opens,
    so the last answer for each kind is kept: an opener after it is closed by
    the same line, or by none when none was found.
    """

    def __init__(self, lines: List[str]) -> None:
        self.lines = lines
        #: (character, length) -> (where the scan began, what it found).
        self.found: Dict[Tuple[str, int], Tuple[int, int]] = {}

    def after(self, start: int, fence: str) -> int:
        kind = (fence[0], len(fence))
        known = self.found.get(kind)
        if known is not None:
            begun, index = known
            if start >= begun and (index < 0 or index >= start):
                return index
        index = _closing_line(self.lines, start, fence)
        self.found[kind] = (start, index)
        return index


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def _dedent(line: str, indent: int) -> str:
    """``line`` without the indentation the whole fence shares."""
    return line[min(indent, _indent_of(line)) :]


def _join(values: Optional[List[str]]) -> str:
    if not values:
        return ""
    return " ".join(part for part in (value.strip() for value in values) if part).strip()


def _join_lines(values: Optional[List[str]]) -> str:
    """A field that may hold code, with its line breaks kept.

    Evidence and a fix quote code, and the fix brief hands that code to the
    fixer: joined into one line, its shape -- and with it its meaning -- is gone.
    """
    if not values:
        return ""
    return "\n".join(value.rstrip() for value in values).strip("\n")


#: What reviewers write in place of the four names.
_OTHER_SEVERITIES = {
    **dict.fromkeys(("blocker", "blocking", "p0", "severe"), "critical"),
    **dict.fromkeys(("major", "p1"), "high"),
    **dict.fromkeys(("", "moderate", "p2"), "medium"),
    **dict.fromkeys(("minor", "nit", "nitpick", "info", "informational", "style", "trivial", "p3"), "low"),
}


def _severity_word(value: str) -> str:
    return re.sub(r"^[\W_]+|[\W_]+$", "", (value or "").lower())


def _normalise_severity(value: str) -> str:
    """One of ``SEVERITIES``. A value that names none of them is ``high``: taken as less, a finding
    the reviewer may have meant to block would pass the gates unread."""
    lowered = _severity_word(value)
    for severity in SEVERITIES:
        if lowered.startswith(severity):
            return severity
    return _OTHER_SEVERITIES.get(lowered, "high")


def normalise_path(value: str) -> str:
    path = (value or "").strip().strip("`").replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path
