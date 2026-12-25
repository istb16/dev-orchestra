"""Work units: a plan split into pieces the implementer runs one at a time, or side by side.

A plan opts in with a ``## Units`` heading holding a fenced ``yaml`` block::

    units:
      - name: parser
        kind: feature
        files: [scripts/orchestrator/cli.py]
        depends_on: []

and a ``### Unit: <name>`` section per unit with its steps. A plan without the
heading is a single run, exactly as before units existed. The serial parts of
a long plan are written the same way, as units chained by ``depends_on``.

Units that may run at the same time -- neither depends on the other, however
indirectly -- must not list overlapping files, so their results can be merged
back without one undoing the other. ``units check`` holds a plan to that, and
to the rest of ``validate``, before anything runs.

The state of each unit is kept in ``execution/units.json``. Every
read-modify-write of it holds ``locked(workspace)``.
"""

from __future__ import annotations

import fnmatch
import os
import re
import unicodedata
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set

from . import approval as approval_mod
from . import miniyaml
from . import plan_text as plan_text_mod
from . import workspace as ws
from .config_common import Implementation

#: What a unit may be. ``integration`` is the one unit that comes last.
KINDS = ("feature", "fix", "refactor", "docs", "test", "ci", "integration")
INTEGRATION = "integration"

#: A unit's name goes into a directory and file names, so it is kept to a slug.
#: Always ``fullmatch``: ``$`` would also match before a trailing newline.
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_UNITS_HEADING = "Units"
_UNIT_HEADING_RE = re.compile(r"^Unit:\s*(\S+)\s*$")
_FILES_HEADING = "Files to Modify"
_STEPS_HEADING = "Implementation Steps"
#: What ``without_units`` renames ``## Units`` to: prose only, no ``units`` command reads it.
PARTS_HEADING = "Parts (one run)"
_STEP_RE = re.compile(r"^(\d+)\.")
#: The second line of a section ``with_units`` generates.
_GENERATED_RE = re.compile(r"Implementation Steps ([0-9, \-]+); files: ")
#: The files a generated line lists; words after them mean it was edited by hand.
_GENERATED_FILES_RE = re.compile(r"[^\s,]+(?:, [^\s,]+)*")
#: A bare file name: a dotfile, or a name with an extension (``units.with_units`` has none), not a version.
_FILE_NAME_RE = re.compile(r"\.[\w-]+|(?!v?[0-9.]+$).*\.[A-Za-z0-9+-]+")
_STEP_RANGE_LIMIT = 1000
_STRING_LIMIT = 200
_GOAL_HEADING = "Goal"
_GLOB_CHARS = "*?["

#: Statuses a unit's record takes in ``units.json``.
PENDING = "pending"
RUNNING = "running"
SUCCEEDED = "succeeded"
MERGED = "merged"
FAILED = "failed"
CANCELLED = "cancelled"
CONFLICTED = "conflicted"

#: ``units merge`` left conflicts for an agent to resolve. The next free code
#: after ``questions.EXIT_QUESTIONS_PENDING``.
EXIT_CONFLICTS = 7


class UnitsError(ValueError):
    """A ``## Units`` block that cannot be read as a list of units."""


class Unit(NamedTuple):
    """One entry of the ``## Units`` block."""

    name: str
    kind: str
    files: List[str]
    depends_on: List[str]


# --------------------------------------------------------------------------- the plan


def _headings(lines: List[str]) -> List["tuple[int, str, int]"]:
    """Each heading outside a code fence as (level, title, line), read as the review reads them."""
    found: List["tuple[int, str, int]"] = []
    for fenced in plan_text_mod.fenced_lines(lines):
        match = None if fenced.part else plan_text_mod.HEADING_TEXT_RE.match(fenced.text)
        if match:
            found.append((len(match.group(1)), plan_text_mod.heading_title(match.group(2)), fenced.number))
    return found


def _sections(plan_text: str) -> List["tuple[int, str, int, int]"]:
    """Each heading outside a code fence as (level, title, start line, end line).

    The end is the line of the next heading of the same level or higher, or
    the end of the text.
    """
    lines = plan_text.splitlines()
    found = _headings(lines)
    sections = []
    for position, (level, title, start) in enumerate(found):
        end = len(lines)
        for later_level, _, later_start in found[position + 1 :]:
            if later_level <= level:
                end = later_start
                break
        sections.append((level, title, start, end))
    return sections


def _body(plan_text: str, level: int, title_matches: Callable[[str], bool]) -> Optional[List[str]]:
    """The lines under the first heading of ``level`` whose title passes ``title_matches``."""
    lines = plan_text.splitlines()
    for found_level, title, start, end in _sections(plan_text):
        if found_level == level and title_matches(title):
            return lines[start + 1 : end]
    return None


def _yaml_block(lines: List[str]) -> Optional[str]:
    """The first fenced ``yaml`` block in ``lines``, without its fences."""
    inside: Optional[List[str]] = None
    for fenced in plan_text_mod.fenced_lines(lines):
        if inside is None:
            if fenced.part == plan_text_mod.OPEN and fenced.info.lower().split()[:1] in (["yaml"], ["yml"]):
                inside = []
            continue
        if fenced.part == plan_text_mod.CLOSE:
            return "\n".join(inside)
        inside.append(fenced.text)
    return None


class Span(NamedTuple):
    """Where ``## Units`` stands in a plan, as 0-based line indexes (end exclusive)."""

    #: The heading line, and one past the span's last line (the next ``##`` or the end).
    start: int
    end: int
    #: The first yaml block's opening fence, and one past its closing fence; None with no block.
    yaml_start: Optional[int]
    yaml_end: Optional[int]


def _yaml_range(lines: List[str], offset: int) -> Optional["tuple[int, int]"]:
    """The line range of the first fenced ``yaml`` block in ``lines``, fences included."""
    opened: Optional[int] = None
    for fenced in plan_text_mod.fenced_lines(lines):
        if opened is None:
            if fenced.part == plan_text_mod.OPEN and fenced.info.lower().split()[:1] in (["yaml"], ["yml"]):
                opened = fenced.number
            continue
        if fenced.part == plan_text_mod.CLOSE:
            return offset + opened, offset + fenced.number + 1
    return None


def units_span(plan_text: str) -> Optional[Span]:
    """The lines of the plan's ``## Units`` and of its yaml block; None when it has no ``## Units``."""
    lines = plan_text.splitlines()
    for level, title, start, end in _sections(plan_text):
        if level == 2 and title.strip() == _UNITS_HEADING:
            found = _yaml_range(lines[start + 1 : end], start + 1)
            return Span(start, end, found[0] if found else None, found[1] if found else None)
    return None


def units_text(plan_text: str) -> Optional[str]:
    """The exact text of ``## Units``, heading to the line before the next ``##``; None when there is none."""
    span = units_span(plan_text)
    if span is None:
        return None
    return "".join(plan_text.splitlines(keepends=True)[span.start : span.end])


def section_names(plan_text: str, outside_units: bool = True) -> List[str]:
    """The names of the plan's ``### Unit:`` sections, in order.

    With ``outside_units`` those inside the ``## Units`` span are left out.
    """
    span = units_span(plan_text) if outside_units else None
    names: List[str] = []
    for level, title, start, _ in _sections(plan_text):
        match = _UNIT_HEADING_RE.match(title.strip()) if level == 3 else None
        if match and not (span is not None and span.start <= start < span.end):
            names.append(match.group(1))
    return names


def _terminated(line: str) -> str:
    return line if line.endswith(("\n", "\r")) else line + "\n"


def _block(units: Sequence[Unit]) -> str:
    """The fenced yaml block for ``units``, ending in a newline."""
    entries = [
        {"name": unit.name, "kind": unit.kind, "files": list(unit.files), "depends_on": list(unit.depends_on)}
        for unit in units
    ]
    dumped = miniyaml.dumps({"units": entries})
    return "```yaml\n%s%s```\n" % (dumped, "" if dumped.endswith("\n") else "\n")


def _insert_span(plan_text: str, text: str) -> str:
    """``text`` as a new ``## Units``: before ``## Implementation Steps``, else at the end."""
    lines = plan_text.splitlines(keepends=True)
    at = len(lines)
    for level, title, start, _ in _sections(plan_text):
        if level == 2 and title.strip() == _STEPS_HEADING:
            at = start
            break
    before, after = lines[:at], lines[at:]
    if after:
        text = _terminated(text)
    elif before:
        before[-1] = _terminated(before[-1])
        if before[-1].strip():
            before.append("\n")
    return "".join(before) + text + "".join(after)


def with_units(plan_text: str, units: Sequence[Unit], steps_by_name: Dict[str, str]) -> str:
    """The plan with ``units`` as its ``## Units`` block; nothing outside that section changes.

    An existing yaml block is replaced and its prose and ``### Unit:`` sections
    stay. A ``## Units`` with no block gets the block right after its heading.
    A plan with none gets a new section before ``## Implementation Steps``, or
    at the end. A section generated here earlier gets the unit's files as they
    are now and keeps its steps; one written by hand is not touched. A unit
    with no ``### Unit:`` section in the plan gets one at the end of the span:
    "Implementation Steps <steps>; files: <files>".
    """
    block = _block(units)
    have = set(section_names(plan_text, outside_units=False))
    generated = [
        "### Unit: %s\nImplementation Steps %s; files: %s\n\n"
        % (unit.name, steps_by_name.get(unit.name, ""), ", ".join(unit.files))
        for unit in units
        if unit.name not in have
    ]
    span = units_span(plan_text)
    if span is None:
        return _insert_span(plan_text, "## %s\n\n%s\n%s" % (_UNITS_HEADING, block, "".join(generated)))
    lines = plan_text.splitlines(keepends=True)
    _refresh_generated(plan_text, lines, span, units)
    if span.yaml_start is not None and span.yaml_end is not None:
        inner = [*lines[span.start : span.yaml_start], block, *lines[span.yaml_end : span.end]]
    else:
        inner = [_terminated(lines[span.start]), block, "\n", *lines[span.start + 1 : span.end]]
    if generated:
        if inner[-1].strip():
            inner[-1] = _terminated(inner[-1])
            inner.append("\n")
        inner += generated
    return "".join(lines[: span.start] + inner + lines[span.end :])


def _refresh_generated(plan_text: str, lines: List[str], span: Span, units: Sequence[Unit]) -> None:
    """Put each unit's files in the generated line of its section inside ``span``, in ``lines``."""
    files = {unit.name: ", ".join(unit.files) for unit in units}
    for level, title, start, end in _sections(plan_text):
        heading = _UNIT_HEADING_RE.match(title.strip()) if level == 3 else None
        if heading is None or heading.group(1) not in files or not span.start < start < span.end:
            continue
        line = lines[start + 1] if start + 1 < end else ""
        generated = _GENERATED_RE.match(line)
        if generated and _GENERATED_FILES_RE.fullmatch(line[generated.end() :].rstrip("\r\n")):
            ending = line[len(line.rstrip("\r\n")) :]
            lines[start + 1] = generated.group(0) + files[heading.group(1)] + ending


def stale_sections(plan_text: str, units: Sequence[Unit]) -> bool:
    """Whether a generated section of the plan lists other files than its unit in ``units`` does."""
    span = units_span(plan_text)
    if span is None:
        return False
    lines = plan_text.splitlines(keepends=True)
    refreshed = list(lines)
    _refresh_generated(plan_text, refreshed, span, units)
    return refreshed != lines


def without_units(plan_text: str) -> str:
    """The plan as a single run: ``## Units`` loses its yaml block and becomes ``## Parts (one run)``.

    Its prose and ``### Unit:`` sections stay. A plan with no ``## Units`` is returned as it is.
    """
    span = units_span(plan_text)
    if span is None:
        return plan_text
    lines = plan_text.splitlines(keepends=True)
    head = lines[span.start]
    renamed = "## %s%s" % (PARTS_HEADING, head[len(head.rstrip("\r\n")) :])
    rest = lines[span.start + 1 :]
    if span.yaml_start is not None and span.yaml_end is not None:
        base = span.start + 1
        rest = lines[base : span.yaml_start] + lines[span.yaml_end :]
    return "".join([*lines[: span.start], renamed, *rest])


def restore_span(plan_text: str, span_text: str) -> str:
    """The plan with ``span_text``, a ``## Units`` section kept earlier, in place of its own, verbatim.

    A plan with no ``## Units`` gets it where a new one goes.
    """
    span = units_span(plan_text)
    if span is None:
        return _insert_span(plan_text, span_text)
    lines = plan_text.splitlines(keepends=True)
    after = lines[span.end :]
    if after:
        span_text = _terminated(span_text)
    return "".join(lines[: span.start]) + span_text + "".join(after)


def same_split(first: Sequence[Unit], second: Sequence[Unit]) -> bool:
    """Whether two lists of units are one split: same names, kinds, files and dependencies, in any order."""

    def key(units: Sequence[Unit]) -> List["tuple[str, str, tuple[str, ...], tuple[str, ...]]"]:
        return sorted(
            (
                unit.name,
                unit.kind,
                tuple(sorted({normalise(path) for path in unit.files})),
                tuple(sorted(set(unit.depends_on))),
            )
            for unit in units
        )

    return key(first) == key(second)


def only_units_changed(original: str, new: str) -> bool:
    """Whether ``new`` differs from ``original`` only inside ``## Units``.

    - no ``## Units`` before, one after: removing it gives back the original
      (trailing newlines aside, which a new section at the end may add);
    - one before and after: the lines before and after it are the same;
    - one before, none after (a single run): the heading is renamed to
      ``## Parts (one run)`` and the yaml block is gone, nothing else changed;
    - none either way: the text is the same.
    """
    old_lines = original.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    before, after = units_span(original), units_span(new)
    if before is None:
        if after is None:
            return new == original
        if after.yaml_start is None:
            return False
        rest = new_lines[: after.start] + new_lines[after.end :]
        return "".join(rest).rstrip("\r\n") == original.rstrip("\r\n")
    if after is None:
        removed = 0
        rest = old_lines[before.start + 1 :]
        if before.yaml_start is not None and before.yaml_end is not None:
            removed = before.yaml_end - before.yaml_start
            rest = old_lines[before.start + 1 : before.yaml_start] + old_lines[before.yaml_end :]
        if (
            len(new_lines) != len(old_lines) - removed
            or new_lines[: before.start] != old_lines[: before.start]
        ):
            return False
        match = plan_text_mod.HEADING_TEXT_RE.match(new_lines[before.start].rstrip("\r\n"))
        titled = (
            bool(match)
            and len(match.group(1)) == 2
            and plan_text_mod.heading_title(match.group(2)) == PARTS_HEADING
        )
        return titled and new_lines[before.start + 1 :] == rest
    if after.yaml_start is None:
        return False
    return (
        new_lines[: after.start] == old_lines[: before.start]
        and new_lines[after.end :] == old_lines[before.end :]
        and all(section(new, name) == section(original, name) for name in section_names(original))
    )


def valid_name(name: str) -> bool:
    """Whether ``name`` is a unit name: a slug, ``[a-z0-9][a-z0-9_-]*``, and nothing after it."""
    return bool(_NAME_RE.fullmatch(name))


def parse(plan_text: str) -> List[Unit]:
    """The units of a plan, in the order it lists them; [] when it has no ``## Units``.

    Raises ``UnitsError`` for a block that is not a list of units: each entry
    needs a slug ``name``, a known ``kind`` and a non-empty list of ``files``.
    """
    body = _body(plan_text, 2, lambda title: title.strip() == _UNITS_HEADING)
    if body is None:
        return []
    block = _yaml_block(body)
    if block is None:
        raise UnitsError("## Units has no fenced yaml block")
    try:
        data = miniyaml.loads(block)
    except Exception as exc:  # the subset's YamlError, JSON's or PyYAML's own
        raise UnitsError("## Units: %s" % " ".join(str(exc).split())) from None
    entries = data.get("units") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise UnitsError("## Units: the block must hold units: with at least one entry")
    units: List[Unit] = []
    for index, entry in enumerate(entries):
        label = "units[%d]" % index
        if not isinstance(entry, dict):
            raise UnitsError("%s: must be a mapping" % label)
        name = entry.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise UnitsError("%s: name must match [a-z0-9][a-z0-9_-]* (got %r)" % (label, name))
        kind = entry.get("kind")
        if kind not in KINDS:
            raise UnitsError("%s: kind must be one of %s (got %r)" % (name, "|".join(KINDS), kind))
        files = entry.get("files")
        if not (isinstance(files, list) and files and all(isinstance(f, str) and f.strip() for f in files)):
            raise UnitsError("%s: files must be a non-empty list of paths or globs" % name)
        depends = entry.get("depends_on")
        if depends is None:
            depends = []
        if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends):
            raise UnitsError("%s: depends_on must be a list of unit names" % name)
        units.append(Unit(name, kind, [normalise(f) for f in files], list(depends)))
    return units


def section(plan_text: str, name: str) -> str:
    """The text of ``### Unit: <name>``, heading included; "" when there is none."""
    lines = plan_text.splitlines()
    for level, title, start, end in _sections(plan_text):
        match = _UNIT_HEADING_RE.match(title.strip()) if level == 3 else None
        if match and match.group(1) == name:
            return "\n".join(lines[start:end]).strip() + "\n"
    return ""


def goal(plan_text: str) -> str:
    """The text under the plan's ``## Goal``; "" when there is none."""
    body = _body(plan_text, 2, lambda title: title.strip() == _GOAL_HEADING) or []
    return "\n".join(body).strip()


def header(unit: Unit, plan_text: str, checks_skipped: bool, unit_tests: str = "worktree") -> str:
    """What the CLI puts in front of a unit's prompt: the unit, its files and its plan section.

    ``unit_tests`` is ``implementation.unit_tests``; ``checks_skipped`` wins
    over it, being the stricter of the two.
    """
    if checks_skipped:
        # A link failed: run in this worktree, the checks would miss the environment.
        checks = "Do not run checks; they run after the merge."
    elif unit_tests == "after_merge":
        checks = (
            "Do not run the tests: write the code and its tests, run lint and type checks only, "
            'and report the tests as "not run". This overrides the request\'s instruction to run '
            "tests; they run once on the merged tree."
        )
    else:
        checks = "Run your checks before you finish."
    lines = [
        "# Work unit: %s (%s)" % (unit.name, unit.kind),
        "",
        "This run implements one unit of the plan, and only that unit.",
        "Its files: %s" % ", ".join(unit.files),
        checks,
        "",
        section(plan_text, unit.name).rstrip(),
        "",
        "---",
        "",
    ]
    return "\n".join(lines) + "\n"


def _demoted(plan_text: str) -> str:
    """A unit's own plan without its ``## Units``, every heading below ``### Unit:``.

    Moved down by as many levels as put its top heading at level 4, so no
    heading of it ends the ``### Unit:`` section it goes under.
    """
    lines = plan_text.splitlines()
    units_at = [
        (start, end)
        for level, title, start, end in _sections(plan_text)
        if level == 2 and title.strip() == _UNITS_HEADING
    ]
    if units_at:
        start, end = units_at[0]
        lines = lines[:start] + lines[end:]
    kept = "\n".join(lines)
    levels = [level for level, _, _, _ in _sections(kept)]
    shift = max(0, 4 - min(levels)) if levels else 0
    out: List[str] = []
    headings = {index for _, _, index in _headings(lines)}
    for index, line in enumerate(lines):
        match = plan_text_mod.HEADING_TEXT_RE.match(line) if index in headings else None
        if match:
            hashes = match.group(1)
            line = line[: match.start(1)] + "#" * min(len(hashes) + shift, 6) + line[match.end(1) :]
        out.append(line)
    return "\n".join(out).strip() + "\n"


def join(parts: Sequence["tuple[str, str]"]) -> str:
    """One plan from per-unit plans, given as (name, plan text) in the order they go in.

    Each part's ``## Units`` must hold just its own unit. The joined plan's
    ``## Goal`` and ``## Files to Modify`` hold each part's, under the part's
    name, so ``goal`` and ``warnings`` read them as they read any plan; its
    ``## Units`` lists them all, and each part follows under ``### Unit: <name>``.
    Raises ``UnitsError`` for a part that cannot be read so.
    """
    entries: List[Dict[str, Any]] = []
    bodies: List[str] = []
    goals: List[str] = []
    file_lists: List[str] = []
    for name, plan_text in parts:
        found = parse(plan_text)
        if [unit.name for unit in found] != [name]:
            listed = ", ".join(unit.name for unit in found) or "no unit"
            raise UnitsError(
                "%s: its plan's ## Units must hold the one unit %s, not %s" % (name, name, listed)
            )
        unit = found[0]
        entries.append(
            {"name": unit.name, "kind": unit.kind, "files": unit.files, "depends_on": unit.depends_on}
        )
        bodies.append("### Unit: %s\n\n%s" % (name, _demoted(plan_text)))
        # Moved down as the part's body is, so no heading of it is taken for a unit's.
        part_goal = goal(plan_text)
        if part_goal:
            goals.append("### %s\n\n%s" % (name, _demoted(part_goal)))
        part_files = "\n".join(_files_body(plan_text)).strip()
        if part_files:
            file_lists.append("### %s\n\n%s" % (name, _demoted(part_files)))
    shared = ""
    if goals:
        shared += "## %s\n\n%s\n" % (_GOAL_HEADING, "\n".join(goals))
    if file_lists:
        shared += "## %s\n\n%s\n" % (_FILES_HEADING, "\n".join(file_lists))
    block = miniyaml.dumps({"units": entries})
    return "# Plan\n\n%s## %s\n\n```yaml\n%s```\n\n%s" % (shared, _UNITS_HEADING, block, "\n".join(bodies))


def _files_body(plan_text: str) -> List[str]:
    """The lines under ``## Files to Modify``."""
    return _body(plan_text, 2, lambda title: title.strip() == _FILES_HEADING) or []


def listed_files(plan_text: str) -> List[str]:
    """The backticked paths under ``## Files to Modify``."""
    return [normalise(path) for line in _files_body(plan_text) for path in re.findall(r"`([^`\s]+)`", line)]


def literal_listed_files(plan_text: str) -> List[str]:
    """``listed_files`` without the globs and directories: the entries that each name one file."""
    return [entry for entry in listed_files(plan_text) if not is_glob(entry) and not entry.endswith("/")]


def plan_step_numbers(plan_text: str) -> Set[int]:
    """The numbers of the top-level numbered items directly under ``## Implementation Steps``.

    Items under a ``###`` subsection, and lines in a code fence, are not counted.
    """
    lines = plan_text.splitlines()
    body: List[str] = []
    for level, title, start, end in _sections(plan_text):
        if level == 2 and title.strip() == _STEPS_HEADING:
            body = lines[start + 1 : end]
            break
    numbers: Set[int] = set()
    for fenced in plan_text_mod.fenced_lines(body):
        if fenced.part:
            continue
        if plan_text_mod.HEADING_TEXT_RE.match(fenced.text):
            break
        match = _STEP_RE.match(fenced.text)
        if match:
            numbers.add(int(match.group(1)))
    return numbers


def parse_steps(value: str) -> List[int]:
    """The step numbers in "1-3, 5": each item is ``n`` or ``a-b`` with ``a <= b``; no repeats.

    Raises ``ValueError`` for anything else, and for a range of over 1000 numbers.
    """
    found: List[int] = []
    for item in value.split(","):
        item = item.strip()
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", item)
        if not match:
            raise ValueError("steps: cannot read %r" % item)
        low = int(match.group(1))
        high = int(match.group(2)) if match.group(2) is not None else low
        if high < low or high - low >= _STEP_RANGE_LIMIT:
            raise ValueError("steps: bad range %r" % item)
        found.extend(number for number in range(low, high + 1) if number not in found)
    return found


# --------------------------------------------------------------------------- checks


def clean_string(value: Any) -> bool:
    """Whether ``value`` is safe in a plan: one line, no backtick, no leading ``#``, <= 200 chars.

    One line means no control character and no line or paragraph separator
    anywhere, a trailing newline included.
    """
    if not isinstance(value, str) or len(value) > _STRING_LIMIT:
        return False
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in value):
        return False
    return len(value.splitlines()) <= 1 and "`" not in value and not value.lstrip().startswith("#")


def generated_steps(section_text: str) -> Optional[str]:
    """The steps a generated section names ("Implementation Steps 1-2; files: ..."); None otherwise."""
    lines = section_text.splitlines()
    match = _GENERATED_RE.match(lines[1]) if len(lines) > 1 else None
    return match.group(1) if match else None


def safe_path(path: str) -> bool:
    """Whether ``path`` is repo-relative: no absolute or drive prefix, no ``~``, no ``..`` segment."""
    if not isinstance(path, str) or not path.strip() or "~" in path:
        return False
    text = normalise(path)
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return False
    return ".." not in text.split("/")


def in_scope(
    path: str, plan_text: str, architect_units: Sequence[Unit], known_files: Optional[Sequence[str]]
) -> bool:
    """Whether a judge may name ``path``: it is repo-relative and the plan already authorises it.

    Authorised is one of: (a) a literal entry of Files to Modify, equal after
    ``normalise``; (b) a literal short entry there (``config.py``) that the
    path ends with after a ``/``, the path is one of ``known_files``, and it
    is the only one of them that so ends; (c) an entry of the architect's own
    units, equal, globs included. A listed glob or directory authorises no new
    path, and a short entry that several known files end with authorises none.
    """
    if not safe_path(path):
        return False
    wanted = normalise(path)
    if any(normalise(entry) == wanted for unit in architect_units for entry in unit.files):
        return True
    listed = literal_listed_files(plan_text)
    if wanted in listed:
        return True
    if known_files is None or wanted not in known_files:
        return False
    for entry in listed:
        if not ends_with_short_name(wanted, entry):
            continue
        if [known for known in known_files if known == entry or ends_with_short_name(known, entry)] == [
            wanted
        ]:
            return True
    return False


def looks_like_file(entry: str) -> bool:
    """Whether a backticked ``entry`` reads as a path, not as a function (``parse_answer``) or an option.

    It has a ``/``, an extension, or is a dotfile. A file with neither
    (``Makefile``) cannot be told from a name by its text alone.
    """
    if entry.startswith("-") or entry.endswith(")"):
        return False
    return "/" in entry or bool(_FILE_NAME_RE.fullmatch(entry))


def ends_with_short_name(path: str, entry: str) -> bool:
    """Whether ``entry`` is a short name (no ``/``: ``config.py``) that ``path`` ends with after a ``/``.

    ``src/config.py`` ends with ``config.py``; ``src/xconfig.py`` does not.
    """
    return "/" not in entry and path.endswith("/" + entry)


def normalise(path: str) -> str:
    """A ``files`` entry with forward slashes and no leading ``./``."""
    text = path.strip().replace("\\", "/")
    return text[2:] if text.startswith("./") else text


def is_glob(pattern: str) -> bool:
    return any(char in pattern for char in _GLOB_CHARS)


def _literal_prefix(pattern: str) -> str:
    """What a glob's matches all start with: its text up to the first wildcard."""
    positions = [pattern.index(char) for char in _GLOB_CHARS if char in pattern]
    return pattern[: min(positions)] if positions else pattern


def overlaps(first: str, second: str) -> bool:
    """Whether two entries of ``files`` may name the same file.

    Equal paths, a glob matching the other path, or two globs one of whose
    fixed prefixes starts the other's. ``fnmatch``'s ``*`` crosses ``/``, so a
    prefix compared as text is what decides. A path may name a directory, so
    a path under it, or a glob whose fixed prefix is under it, may name the
    same file.
    """
    if first == second:
        return True
    first_glob, second_glob = is_glob(first), is_glob(second)
    if first_glob and fnmatch.fnmatchcase(second, first):
        return True
    if second_glob and fnmatch.fnmatchcase(first, second):
        return True
    if first_glob and second_glob:
        a, b = _literal_prefix(first), _literal_prefix(second)
        return a.startswith(b) or b.startswith(a)
    if not first_glob and not second_glob:
        a, b = first.rstrip("/") + "/", second.rstrip("/") + "/"
        return a.startswith(b) or b.startswith(a)
    pattern, path = (first, second) if first_glob else (second, first)
    return _literal_prefix(pattern).startswith(path.rstrip("/") + "/")


def known_files(root: str) -> Optional[List[str]]:
    """The repository's files, tracked and untracked-not-ignored, ``/``-separated; None when git failed.

    A directory git lists on its own, with a trailing ``/``, is a nested
    repository; it is left out.
    """
    code, out, _ = ws.git_bytes(["ls-files", "--cached", "--others", "--exclude-standard", "-z"], root)
    if code != 0:
        return None
    return sorted({os.fsdecode(raw) for raw in out.split(b"\0") if raw and not raw.endswith(b"/")})


def named_files(entry: str, files: Sequence[str]) -> Set[str]:
    """The ``files`` an entry of ``files`` names: those a glob matches, or a path and the files under it.

    Text alone cannot tell a directory from a file; the files that exist can.
    ``.`` names the whole tree.
    """
    if is_glob(entry):
        return {path for path in files if fnmatch.fnmatchcase(path, entry)}
    directory = entry.rstrip("/")
    prefix = "" if directory in ("", ".") else directory + "/"
    return {path for path in files if path == entry or path.startswith(prefix)}


def _cycle(units: Sequence[Unit]) -> List[str]:
    """One dependency cycle as the names along it, first name repeated at the end; [] when none."""
    depends = {unit.name: list(unit.depends_on) for unit in units}
    state: Dict[str, int] = {}  # 1 = on the path, 2 = done
    path: List[str] = []

    def visit(name: str) -> List[str]:
        state[name] = 1
        path.append(name)
        for dep in depends.get(name, []):
            if dep not in depends:
                continue
            if state.get(dep) == 1:
                return [*path[path.index(dep) :], dep]
            if not state.get(dep):
                found = visit(dep)
                if found:
                    return found
        path.pop()
        state[name] = 2
        return []

    for unit in units:
        if not state.get(unit.name):
            found = visit(unit.name)
            if found:
                return found
    return []


def ancestors(units: Sequence[Unit]) -> Dict[str, Set[str]]:
    """Every unit's transitive dependencies. Assumes no cycle and no unknown name."""
    depends = {unit.name: unit.depends_on for unit in units}
    found: Dict[str, Set[str]] = {}

    def of(name: str) -> Set[str]:
        if name not in found:
            found[name] = set()
            for dep in depends.get(name, []):
                found[name] |= {dep} | of(dep)
        return found[name]

    for unit in units:
        of(unit.name)
    return found


def validate(
    units: Sequence[Unit],
    hub_paths: Sequence[str],
    plan_text: Optional[str] = None,
    known_files: Optional[Sequence[str]] = None,
) -> List[str]:
    """Why ``units`` cannot be run; empty means they can.

    With ``plan_text``, each unit also needs its ``### Unit:`` section. With
    ``known_files``, the repository's files, an entry also stands for the
    files it names (``named_files``): two entries naming a common file
    overlap, and so does an entry naming a hub file. The text rules still
    apply, for files that do not exist yet.
    """
    problems: List[str] = []
    names = [unit.name for unit in units]
    seen: Set[str] = set()
    for name in names:
        if name in seen:
            problems.append("duplicate unit name %r" % name)
        seen.add(name)
    for unit in units:
        for dep in unit.depends_on:
            if dep not in seen:
                problems.append("%s: depends on unknown unit %r" % (unit.name, dep))
            elif dep == unit.name:
                problems.append("%s: depends on itself" % unit.name)
        if plan_text is not None and not section(plan_text, unit.name):
            problems.append("%s: the plan has no ### Unit: %s section" % (unit.name, unit.name))
    if problems:
        return problems
    cycle = _cycle(units)
    if cycle:
        return ["dependency cycle: %s" % " -> ".join(cycle)]

    named: Dict["tuple[str, str]", Set[str]] = {}
    if known_files is not None:
        named = {(unit.name, path): named_files(path, known_files) for unit in units for path in unit.files}

    def clashes(first: Unit, a: str, second: Unit, b: str) -> bool:
        if overlaps(a, b):
            return True
        return bool(named) and bool(named[(first.name, a)] & named[(second.name, b)])

    above = ancestors(units)
    for index, first in enumerate(units):
        for second in units[index + 1 :]:
            if first.name in above[second.name] or second.name in above[first.name]:
                continue
            for a in first.files:
                clash = [b for b in second.files if clashes(first, a, second, b)]
                if clash:
                    problems.append(
                        "%s and %s may run in parallel but both list %s%s"
                        % (first.name, second.name, a, "" if clash == [a] else " (%s)" % ", ".join(clash))
                    )

    integration = [unit for unit in units if unit.kind == INTEGRATION]
    if len(integration) > 1:
        problems.append("more than one integration unit: %s" % ", ".join(unit.name for unit in integration))
    elif integration:
        last = integration[0]
        missing = [name for name in names if name != last.name and name not in above[last.name]]
        if missing:
            problems.append(
                "%s: an integration unit must depend on every other unit, and does not on %s"
                % (last.name, ", ".join(missing))
            )

    if len(units) >= 2:
        for unit in units:
            if unit.kind == INTEGRATION:
                continue
            for path in unit.files:
                hubs = [hub for hub in hub_paths if overlaps(path, hub)]
                if hubs:
                    problems.append(
                        "%s: %s is a hub file (implementation.hub_paths: %s); "
                        "only the integration unit may list it" % (unit.name, path, ", ".join(hubs))
                    )
                    continue
                held = sorted(
                    found
                    for found in named.get((unit.name, path), set())
                    if any(overlaps(found, hub) for hub in hub_paths)
                )
                if held:
                    problems.append(
                        "%s: %s holds hub file %s (implementation.hub_paths); "
                        "only the integration unit may list it" % (unit.name, path, ", ".join(held))
                    )
    return problems


def warnings(units: Sequence[Unit], plan_text: str) -> List[str]:
    """Unit files the plan's Files to Modify does not list. Only said, never refused."""
    listed = listed_files(plan_text)
    found: List[str] = []
    for unit in units:
        for path in unit.files:
            if not any(overlaps(path, entry) for entry in listed):
                found.append("%s: %s is not in Files to Modify" % (unit.name, path))
    return found


class Checked(NamedTuple):
    """A plan's units as ``check`` finds them."""

    units: List[Unit]
    #: Why they cannot be run (``validate``); empty means they can.
    problems: List[str]
    #: What is only said (``warnings``); filled only when there are no problems.
    warnings: List[str]


def check(plan_text: str, settings: Implementation, known_files: Optional[Sequence[str]]) -> Checked:
    """The plan's units, why they cannot be run, and what is only said about them.

    Raises ``UnitsError`` as ``parse`` does.
    """
    found = parse(plan_text)
    problems = validate(found, settings.hub_paths, plan_text, known_files)
    return Checked(found, problems, [] if problems else warnings(found, plan_text))


def schedule(units: Sequence[Unit], max_parallel: int) -> List[List[str]]:
    """The units as waves: each wave's units depend only on earlier waves, at most ``max_parallel`` a wave.

    Taken in the plan's order. Assumes ``validate`` found nothing.
    """
    done: Set[str] = set()
    left = list(units)
    waves: List[List[str]] = []
    width = max(int(max_parallel), 1)
    while left:
        ready = [unit for unit in left if all(dep in done for dep in unit.depends_on)][:width]
        if not ready:  # a cycle: validate refuses it, so this only stops a loop
            break
        waves.append([unit.name for unit in ready])
        done.update(unit.name for unit in ready)
        left = [unit for unit in left if unit.name not in done]
    return waves


# --------------------------------------------------------------------------- state


def locked(workspace: ws.Workspace) -> ws.file_lock:
    """Hold the units lock across a read-modify-write of ``units.json``."""
    return ws.file_lock(workspace.units_path)


def load_state(workspace: ws.Workspace) -> Dict[str, Any]:
    """``units.json``: the plan hash it was written for and a record per unit."""
    data = ws.read_json(workspace.units_path, None)
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("units"), dict):
        data["units"] = {}
    data.setdefault("plan_sha256", "")
    return data


def save_state(workspace: ws.Workspace, state: Dict[str, Any]) -> None:
    workspace.ensure()
    ws.write_json(workspace.units_path, state)


def update(workspace: ws.Workspace, name: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``fields`` into unit ``name``'s record under the lock; the record as written."""
    with locked(workspace):
        state = load_state(workspace)
        record = state["units"].setdefault(name, {})
        record.update(fields)
        save_state(workspace, state)
    return dict(record)


def records(state: Dict[str, Any], plan_sha256: str) -> Dict[str, Dict[str, Any]]:
    """The unit records of ``state`` when it was written for this plan, else none."""
    if not plan_sha256 or state.get("plan_sha256") != plan_sha256:
        return {}
    return {name: entry for name, entry in (state.get("units") or {}).items() if isinstance(entry, dict)}


def status_of(entries: Dict[str, Dict[str, Any]], name: str) -> str:
    return str((entries.get(name) or {}).get("status") or PENDING)


def ready(units: Sequence[Unit], entries: Dict[str, Dict[str, Any]]) -> List[str]:
    """The units not yet started whose dependencies are all merged."""
    return [
        unit.name
        for unit in units
        if status_of(entries, unit.name) == PENDING
        and all(status_of(entries, dep) == MERGED for dep in unit.depends_on)
    ]


def runs_in_place(units: Sequence[Unit], state: Dict[str, Any], name: str) -> bool:
    """Whether unit ``name`` runs in the user's tree, with no worktree and no merge.

    So when nothing could run beside it: no other unit is running, and every
    other unit not yet merged depends on it, however indirectly. Not "every
    dependency merged": under that rule the first of two independent units
    would run in place and keep the other from starting.
    """
    entries = {k: v for k, v in (state.get("units") or {}).items() if isinstance(v, dict)}
    above = ancestors(units)
    for unit in units:
        if unit.name == name:
            continue
        status = status_of(entries, unit.name)
        if status == RUNNING:
            return False
        if status != MERGED and name not in above.get(unit.name, set()):
            return False
    return True


def pass_key(workspace: ws.Workspace, stage: str) -> str:
    """What a pass of ``stage`` is keyed on in the ledger (``Ledger.consume``).

    For the implementer, the plan's sha256: under ``design.require_approval``
    the approved plan's, so a new approval is a new pass. For the architect,
    the sha256 of the last approved plan, or "" before any approval: there is
    no plan yet when the per-unit architects run.
    """
    if stage == "architect":
        approved = workspace.read_state().get(approval_mod.STAGE)
        return str(approved.get("sha256") or "") if isinstance(approved, dict) else ""
    return approval_mod.read_plan(workspace)[1]
