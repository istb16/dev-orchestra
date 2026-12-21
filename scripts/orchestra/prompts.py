"""The block every launched role's prompt opens with: what this run may do.

1.x told each run what it might do in prose spread over its templates, and
the prose drifted from what the run was actually allowed: a template could
say "save the plan to" a file while the run was held to reading. 2.0 keeps
the answer in one place, ``roles.ROLES``, and this module renders the
opening block of every prompt from that row, so the words a run is given
cannot say more than its role allows. Nothing outside this block may tell a
role to commit, push, merge or write a file (T2-N16 checks the templates).

One exact sentence per capability that a run can act on:

- ``writes``: none -- "Do not create, edit or delete any file."; any
  worktree -- "You may edit files in the working tree.";
- ``runs``: what it may run, in one sentence, for a role that may run anything;
- ``output``: where its answer goes;
- a writing role is told "Do not commit, push or merge." -- ``push`` and
  ``merge`` are false for every role, and a reading role, which may not
  write a file at all, has nothing to commit.

``reads`` is what the CLI hands the run, and ``fresh_session`` a property of
the launch; neither is something to tell it. ``network`` is false for every
role and enforced by the sandbox; it is not repeated here.

The output sentence names what the role produces (``OUTPUT_NOUNS``): the
architect, the questioner and every reviewer all print to stdout, and the
capabilities alone cannot tell a plan from a review.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import List, Mapping, Optional

from . import plan_text
from . import roles as roles_mod

#: The sentence for a role that writes nothing.
NO_FILES = "Do not create, edit or delete any file."
#: The sentence for a role that writes a worktree.
MAY_EDIT = "You may edit files in the working tree."
#: The sentence every writing role closes on.
NO_COMMIT = "Do not commit, push or merge."

#: What each ``runs`` item is called in the run sentence, in the order named.
_RUN_NAMES = (
    ("tests", "the project's tests"),
    ("related_tests", "the tests related to your change"),
    ("lint", "the linters"),
    ("build", "the build"),
)

#: What a role prints, for the output sentence; "answer" for any other.
OUTPUT_NOUNS: Mapping[str, str] = MappingProxyType(
    {
        "architect": "plan",
        "questioner": "questions",
        "design_reviewer": "review",
        "code_reviewer": "review",
        "sweep_reviewer": "review",
        "fix_checker": "review",
        "judge_cast": "verdict",
        "judge_risk": "verdict",
        "judge_units": "verdict",
        "comparator": "verdict",
        "approver": "verdict",
    }
)


def _listed(items: List[str]) -> str:
    if len(items) == 1:
        return items[0]
    return "%s and %s" % (", ".join(items[:-1]), items[-1])


def _run_sentence(runs: "frozenset[str]") -> str:
    names = [name for key, name in _RUN_NAMES if key in runs]
    unknown = sorted(set(runs) - {key for key, _ in _RUN_NAMES})
    if unknown:
        raise ValueError("no sentence for runs %s" % ", ".join(unknown))
    return "You may run %s." % _listed(names)


def _output_sentence(output: str, noun: str) -> str:
    if output == "stdout":
        return "Print the whole %s to stdout; the CLI saves it." % noun
    if output == "stdout_json":
        return "Print only the JSON %s to stdout; the CLI reads it." % noun
    if output == "tree":
        return ""  # the edited tree is the result
    raise ValueError("no sentence for output %r" % output)


def render(capabilities: roles_mod.Capabilities, noun: str = "answer") -> str:
    """The preamble for ``capabilities``, one sentence per line.

    Refuses a row that allows the network, a push or a merge: no sentence
    may grant one, and the table never does.
    """
    if capabilities.network or capabilities.push or capabilities.merge:
        raise ValueError("no role may reach the network, push or merge")
    sentences: List[str] = []
    writes = capabilities.writes != roles_mod.WRITES_NONE
    sentences.append(MAY_EDIT if writes else NO_FILES)
    if capabilities.runs:
        sentences.append(_run_sentence(capabilities.runs))
    output = _output_sentence(capabilities.output, noun)
    if output:
        sentences.append(output)
    if writes:
        sentences.append(NO_COMMIT)
    return "\n".join(sentences)


def preamble(role: str) -> str:
    """The preamble of the launched ``role``; ``roles.RoleError`` for any other name."""
    row = roles_mod.role(role)
    return render(row.capabilities, OUTPUT_NOUNS.get(role, "answer"))


def with_preamble(role: str, body: str) -> str:
    """``body`` with ``role``'s preamble before it, a blank line between."""
    return "%s\n\n%s" % (preamble(role), body)


# --------------------------------------------------------------------------- the writing roles (T4)

#: The heading a writing role's report must end with (design 8.4).
CONFLICTS_HEADING = "## Conflicts"

#: Said in every writing prompt's ``## When you finish``.
CONFLICTS_RULE = (
    "End the report with a `## Conflicts` section, as its last `## ` heading: each place where the "
    "human decisions, the project instructions, the approved plan or the request disagreed, and "
    "which one you followed. Write `None.` under it when there was none."
)

#: What the one reminder run's prompt body starts with, before the report that lacked the section.
CONFLICTS_REMINDER = (
    "Your report below has no `## Conflicts` section as its last `## ` heading. Leave the files as "
    "they are and print the whole report again, ending with that section: each place where the "
    "human decisions, the project instructions, the approved plan or the request disagreed, and "
    "which one you followed, or `None.`"
)


def writing_prompt(
    role: str,
    intro: str,
    decisions: str,
    instructions: str,
    plan: str,
    request: str,
    finish: str,
    header: str = "",
) -> str:
    """A writing role's whole prompt, in design 8.4's order (T4 plan, 1.7).

    1. the role's preamble (and ``intro``, what the run is for);
    2. ``## Human decisions``;
    3. the instructions as of task start (``instructions.writing_block``; none when "");
    4. ``header`` (a unit's), then ``## The approved plan``;
    5. ``## The task request``;
    6. ``## When you finish``: ``finish``, then :data:`CONFLICTS_RULE`.
    """
    parts = [preamble(role), intro.strip()]
    parts.append("## Human decisions\n\n%s" % (decisions.strip() or "None recorded."))
    if instructions.strip():
        parts.append(instructions.strip())
    if header.strip():
        parts.append(header.strip())
    parts.append("## The approved plan\n\n%s" % (plan.strip() or "Not recorded."))
    parts.append("## The task request\n\n%s" % (request.strip() or "Not recorded."))
    parts.append("## When you finish\n\n%s\n\n%s" % (finish.strip(), CONFLICTS_RULE))
    return "\n\n".join(parts) + "\n"


def reminder_prompt(role: str, report: str) -> str:
    """The one reminder run's prompt: the preamble, :data:`CONFLICTS_REMINDER`, then the report as it came."""
    return with_preamble(role, "%s\n\n%s" % (CONFLICTS_REMINDER, report.rstrip() or "(the report was empty)"))


def conflicts_section(report: str) -> Optional[str]:
    """The body of the report's ``## Conflicts`` when it is the last ``## `` heading and not empty; else None.

    Headings inside code fences do not count.
    """
    lines = (report or "").splitlines()
    last: Optional[int] = None
    fence = ""
    for index, line in enumerate(lines):
        marker = plan_text.FENCE_RE.match(line)
        if fence:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = ""
            continue
        if marker:
            fence = marker.group(1)
            continue
        if line.startswith("## "):
            last = index
    if last is None or lines[last].rstrip().rstrip("#").rstrip() != CONFLICTS_HEADING:
        return None
    body = "\n".join(lines[last + 1 :]).strip()
    return body or None
