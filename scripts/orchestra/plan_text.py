"""A plan's Markdown read around its code fences: which lines are fenced, and its headings.

Shared by the review modules and the units modules, so neither reads a plan
through the other.
"""

from __future__ import annotations

import re
from typing import Iterable, Iterator, NamedTuple

FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")

#: Where a line stands against the code fences, as ``fenced_lines`` says.
OUTSIDE = ""
OPEN = "open"
INSIDE = "inside"
CLOSE = "close"

# No lazy group before an optional tail: ``(.*?)\s*#*\s*$`` backtracks
# polynomially on a ``#`` line padded with spaces. The closing hashes are
# stripped in ``heading_title`` instead.
HEADING_TEXT_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")


class FencedLine(NamedTuple):
    #: The line's index in the lines given, from 0.
    number: int
    text: str
    #: ``OUTSIDE``, or the fence's ``OPEN`` line, a line ``INSIDE`` it, or its ``CLOSE`` line.
    part: str
    #: The info string of the fence the line belongs to, ``yaml`` for ```` ```yaml ````; "" outside.
    info: str


def opened_fence(line: str) -> str:
    """The fence ``line`` opens, or "". A backtick fence's info string holds no backtick: a line that
    opens and closes inline code with three of them opens no fence."""
    marker = FENCE_RE.match(line)
    return "" if marker is None or ("`" in marker.group(1) and "`" in marker.group(2)) else marker.group(1)


def closes_fence(line: str, fence: str) -> bool:
    """Whether ``line`` closes ``fence``: the same character, at least as many, nothing else on the line."""
    marker = FENCE_RE.match(line)
    return marker is not None and marker.group(1).startswith(fence) and not marker.group(2).strip()


def fenced_lines(lines: Iterable[str]) -> Iterator[FencedLine]:
    """Each line with where it stands against the code fences.

    A fence opens on three or more backticks or tildes and closes on a run
    of the same character at least as long, alone on its line; one left open
    runs to the end.
    """
    fence = ""
    info = ""
    for index, line in enumerate(lines):
        if fence:
            if closes_fence(line, fence):
                fence = ""
                yield FencedLine(index, line, CLOSE, info)
            else:
                yield FencedLine(index, line, INSIDE, info)
        elif opened_fence(line):
            fence = opened_fence(line)
            info = line.strip()[len(fence) :].strip()
            yield FencedLine(index, line, OPEN, info)
        else:
            yield FencedLine(index, line, OUTSIDE, "")


def fence_for(text: str) -> str:
    """A backtick fence longer than any run of backticks in ``text``: the one owner of the rule.

    Whatever is quoted into a prompt -- a diff, a plan, the request, a symbol,
    a reviewer's or a human's text -- may hold a fence of its own, as a diff's
    unchanged line in a Markdown file does after its one leading space. A
    fixed three would close there, and what follows would read as the
    prompt's own instructions. Any run is counted, not only one opening a
    line, so no indentation can close it; a ``~~~`` line never closes a
    backtick fence.
    """
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def heading_title(text: str) -> str:
    """A heading's title from ``HEADING_TEXT_RE``'s second group, closing hashes dropped."""
    title = text.strip()
    head = title.rstrip("#")
    if head != title and (not head or head[-1].isspace()):
        title = head.rstrip()
    return title
