"""A Project's definition, ``project.md``: read, checked, and digested task by task (T7).

The front matter holds what the CLI reads, the body what a person (and later
a role) reads::

    ---
    id: orders
    title: Orders by channel
    max_parallel: 1
    tasks:
      - id: schema
        title: Add the channel column
        issue: 463
      - id: report
        title: Report by channel
        depends_on: [schema]
        budget_usd: 5
    ---

    ## Goal
    ## Scope
    ## Out of scope
    ## Task: schema
    ## Task: report

Every task has one ``## Task: <id>`` section, which says ``Done when``. What
is neither a known key nor a known section is refused rather than ignored: a
mistyped ``depends_on`` would otherwise start a task too early, and a section
nobody digests could change after the human confirmed the rest.

:func:`parse` gives the :class:`Definition` as written, :func:`validate` what
is wrong with it, and :func:`content_sha` the digest a confirmation is of.
Reads and writes no file.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from . import home_state, miniyaml
from . import workspace as ws
from .config_common import is_valid_id
from .console import plain

#: The longest Project or task id: ``<project>.<task>-<n>`` must fit ``workflow.ID_MAX``.
ID_MAX = 24

#: Names Windows keeps for devices. A Project's id names its folder, which Windows and WSL share.
_DEVICES = frozenset(
    ["con", "prn", "aux", "nul", *("%s%d" % (name, n) for name in ("com", "lpt") for n in range(1, 10))]
)

PROJECT_KEYS = ("id", "title", "max_parallel", "tasks")
TASK_KEYS = ("id", "title", "depends_on", "issue", "budget_usd")

GOAL = "Goal"
SCOPE = "Scope"
OUT_OF_SCOPE = "Out of scope"
SECTIONS = (GOAL, SCOPE, OUT_OF_SCOPE)

_HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*#*[ \t]*$")
_TASK_HEADING = re.compile(r"^task[ \t]*:[ \t]*(.*)$", re.I)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
#: ``Done when: ...``, also as a list item, in bold, or as a heading over the lines below it.
_DONE_WHEN = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(?:#{3,6}[ \t]+)?(?:\*\*|__)?done when\b(.*)$", re.I)
#: What no text of a definition may hold: controls (but tab and line feed) and lone surrogates.
_UNUSABLE = re.compile("(?![\t\n])[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


class ProjectFileError(ValueError):
    """A definition, or a task's name, that cannot be read; the CLI exits 2 with its text."""


class Task(NamedTuple):
    """One task of a Project, as its definition has it."""

    id: str
    title: str
    depends_on: Tuple[str, ...]
    issue: str
    budget_usd: Optional[float]
    #: The text under its ``## Task: <id>`` heading.
    section: str


class Definition(NamedTuple):
    """A Project's definition."""

    id: str
    title: str
    max_parallel: int
    goal: str
    scope: str
    out_of_scope: str
    tasks: Tuple[Task, ...]

    def task(self, task_id: str) -> Optional[Task]:
        return next((task for task in self.tasks if task.id == task_id), None)


def normalised(text: str) -> str:
    """``text`` as a definition is kept: no byte order mark, line feeds only, one at its end."""
    text = text[1:] if text.startswith("\ufeff") else text
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def id_problem(value: Any, what: str) -> str:
    """Why ``value`` cannot be a Project's or a task's id; "" when it can."""
    if not isinstance(value, str):
        return "the %s id must be text (got %s); write it in quotes" % (what, _shown(value))
    if "." in value:
        return "the %s id %s holds a dot, which separates the two in <project>.<task>" % (what, _shown(value))
    if not is_valid_id(value) or value != value.strip():  # the pattern's `$` lets a line feed end it
        return "the %s id %s is not lower-case letters, digits, dash or underscore" % (what, _shown(value))
    if len(value) > ID_MAX:
        return "the %s id %s is longer than %d characters" % (what, _shown(value), ID_MAX)
    if what == "project" and value in _DEVICES:
        return "the project id %s is a device name on Windows, where no folder can have it" % _shown(value)
    return ""


def task_name(project: str, task: str) -> str:
    """How a task is always written: ``<project>.<task>``."""
    return "%s.%s" % (project, task)


def split_task_name(name: str) -> Tuple[str, str]:
    """The Project's and the task's id in ``name``; :class:`ProjectFileError` when it is no task's name."""
    project, dot, task = name.partition(".")
    if not dot:
        raise ProjectFileError("a task is named <project>.<task> (got %s)" % _shown(name))
    problem = id_problem(project, "project") or id_problem(task, "task")
    if problem:
        raise ProjectFileError(problem)
    return project, task


def workflow_name(project: str, task: str, number: int) -> str:
    """The id of a task's ``number``-th workflow: ``<project>.<task>-<n>``."""
    return "%s-%d" % (task_name(project, task), number)


def is_workflow_of(name: str, workflow: str) -> bool:
    """Whether ``workflow`` is one of the task ``name``'s, a follow-up included (:func:`workflow_name`).

    False for a ``name`` that is no Project's task's, such as an issue number. Asks no file.
    """
    head, _dash, number = workflow.rpartition("-")
    return "." in name and head == name and re.fullmatch("[1-9][0-9]*", number) is not None


def _shown(value: Any) -> str:
    return plain(repr(value))


# --------------------------------------------------------------------------- reading


def parse(text: str) -> Definition:
    """The definition ``text`` holds; :class:`ProjectFileError` naming everything that cannot be read.

    Every problem of form is named at once. What a well-formed definition
    gets wrong (a cycle, a missing section) is :func:`validate`'s.
    """
    text = normalised(text)
    if _UNUSABLE.search(text):
        raise ProjectFileError("the definition holds a control character")
    front, body = _split(text)
    problems: List[str] = []
    project_id = front.get("id")
    problems += [p for p in (id_problem(project_id, "project"),) if p]
    title = _title(front.get("title"), "the project", problems)
    _unknown_keys(front, PROJECT_KEYS, "the front matter", problems)
    max_parallel = front.get("max_parallel")
    if max_parallel is None:
        max_parallel = 1
    if not ws.is_int(max_parallel) or max_parallel < 1:
        problems.append("max_parallel must be a whole number of at least 1 (got %s)" % _shown(max_parallel))
        max_parallel = 1
    sections, tasks_text = _sections(body, problems)
    tasks = _tasks(front.get("tasks"), tasks_text, problems)
    if problems:
        raise ProjectFileError("\n".join(problems))
    return Definition(
        str(project_id),
        title,
        max_parallel,
        sections.get(GOAL, ""),
        sections.get(SCOPE, ""),
        sections.get(OUT_OF_SCOPE, ""),
        tasks,
    )


def _split(text: str) -> Tuple[Dict[str, Any], str]:
    """The front matter as a mapping, and the body after it."""
    lines = text.split("\n")
    if lines[0].rstrip() != "---":
        raise ProjectFileError("the definition must open with front matter between two `---` lines")
    end = next((n for n, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
    if end is None:
        raise ProjectFileError("the front matter is not closed by a `---` line")
    try:
        front = miniyaml.loads("\n".join(lines[1:end]) + "\n")
    except Exception as exc:  # miniyaml's own error, or PyYAML's where that is installed
        shown = "; ".join(plain(line) for line in str(exc).splitlines() if line.strip())
        raise ProjectFileError("the front matter cannot be read: %s" % shown) from None
    if not isinstance(front, dict):
        raise ProjectFileError("the front matter must be a mapping")
    return front, "\n".join(lines[end + 1 :])


def _unknown_keys(found: Dict[Any, Any], known: Sequence[str], where: str, problems: List[str]) -> None:
    for key in found:
        if key not in known:
            problems.append("%s has an unknown key %s (known: %s)" % (where, _shown(key), ", ".join(known)))


def _title(value: Any, what: str, problems: List[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        problems.append("%s needs a title, as text (got %s)" % (what, _shown(value)))
        return ""
    if "\n" in value or _UNUSABLE.search(value):
        problems.append("the title of %s must be one plain line" % what)
        return ""
    return value.strip()


def _tasks(found: Any, sections: Dict[str, str], problems: List[str]) -> Tuple[Task, ...]:
    if not isinstance(found, list) or not found:
        problems.append("tasks must be a list with at least one task")
        return ()
    tasks: List[Task] = []
    for number, item in enumerate(found, 1):
        if not isinstance(item, dict):
            problems.append("task %d must be a mapping" % number)
            continue
        problem = id_problem(item.get("id"), "task")
        if problem:
            problems.append(problem)
            continue
        task_id = str(item["id"])
        what = "task %s" % task_id
        _unknown_keys(item, TASK_KEYS, what, problems)
        tasks.append(
            Task(
                task_id,
                _title(item.get("title"), what, problems),
                _depends_on(item.get("depends_on"), what, problems),
                _issue(item.get("issue"), what, problems),
                _budget(item.get("budget_usd"), what, problems),
                sections.get(task_id, ""),
            )
        )
    for task_id in sections:
        if task_id not in [task.id for task in tasks]:
            problems.append("the section `## Task: %s` is of no task in the front matter" % plain(task_id))
    return tuple(tasks)


def _depends_on(value: Any, what: str, problems: List[str]) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(each, str) for each in value):
        problems.append("depends_on of %s must be a list of task ids (got %s)" % (what, _shown(value)))
        return ()
    return tuple(dict.fromkeys(value))


def _issue(value: Any, what: str, problems: List[str]) -> str:
    """The issue as ``start --task`` keeps one: ``463`` for 463 and ``"#463"``; "" for none."""
    if value is None:
        return ""
    text = str(value) if ws.is_int(value) else value
    if isinstance(text, str):
        text = text.strip()
        text = text[1:] if text.startswith("#") else text
        if is_valid_id(text):
            return text
    problems.append("issue of %s must be an issue number (got %s)" % (what, _shown(value)))
    return ""


def _budget(value: Any, what: str, problems: List[str]) -> Optional[float]:
    if value is None:
        return None
    if not ws.is_number(value) or value <= 0:
        problems.append("budget_usd of %s must be a number above 0 (got %s)" % (what, _shown(value)))
        return None
    return float(value)


# --------------------------------------------------------------------------- the body


def _marked(text: str) -> Iterator[Tuple[str, bool]]:
    """Each line of ``text``, and whether it is inside a fenced block (its fences included)."""
    fence = ""
    for line in text.split("\n"):
        found = _FENCE.match(line)
        if fence:
            closes = found is not None and found.group(1).startswith(fence) and not line.strip(" `~")
            yield line, True
            if closes:
                fence = ""
            continue
        if found is not None:
            fence = found.group(1)
        yield line, found is not None


def _sections(body: str, problems: List[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The body's own sections by name, and its task sections by id."""
    names = {name.casefold(): name for name in SECTIONS}
    own: Dict[str, List[str]] = {}
    tasks: Dict[str, List[str]] = {}
    current: Optional[List[str]] = None
    for line, fenced in _marked(body):
        heading = None if fenced else _HEADING.match(line)
        if heading is None:
            if current is not None:
                current.append(line)
            elif line.strip() and not line.startswith("# "):
                problems.append("text before the first `##` section: %s" % plain(line.strip()[:60]))
                current = []  # said once
            continue
        name = heading.group(1)
        task = _TASK_HEADING.match(name)
        current = []
        if task is not None:
            where, key = tasks, task.group(1).strip()
        elif name.casefold() in names:
            where, key = own, names[name.casefold()]
        else:
            problems.append(
                "unknown section `## %s` (known: %s, Task: <id>)" % (plain(name), ", ".join(SECTIONS))
            )
            continue
        if key in where:
            problems.append("the section `## %s` is there twice" % plain(name))
            continue
        where[key] = current
    return _joined(own), _joined(tasks)


def _joined(sections: Dict[str, List[str]]) -> Dict[str, str]:
    return {name: "\n".join(lines).strip("\n") for name, lines in sections.items()}


def _says_done_when(section: str) -> bool:
    """Whether ``section`` has a ``Done when`` with something after it, on its line or below."""
    lines = [line for line, fenced in _marked(section) if not fenced]
    for number, line in enumerate(lines):
        found = _DONE_WHEN.match(line)
        if found is None:
            continue
        if found.group(1).strip(" \t:*_") or any(rest.strip() for rest in lines[number + 1 :]):
            return True
    return False


# --------------------------------------------------------------------------- checking


def validate(definition: Definition) -> List[str]:
    """What is wrong with a definition that could be read; ``[]`` when it can be saved."""
    problems: List[str] = []
    texts = (definition.goal, definition.scope, definition.out_of_scope)
    for name, text in zip(SECTIONS, texts, strict=True):
        if not text.strip():
            problems.append("the section `## %s` is missing or empty" % name)
    ids = [task.id for task in definition.tasks]
    for task_id in sorted({task_id for task_id in ids if ids.count(task_id) > 1}):
        problems.append("task %s is there twice" % task_id)
    for task in definition.tasks:
        for needed in task.depends_on:
            if needed not in ids:
                problems.append("task %s depends on %s, which is no task here" % (task.id, _shown(needed)))
        if not task.section.strip():
            problems.append("task %s has no `## Task: %s` section" % (task.id, task.id))
        elif not _says_done_when(task.section):
            problems.append("the section of task %s does not say `Done when`" % task.id)
    cycle = _cycle(definition.tasks)
    if cycle:
        problems.append("the tasks depend on each other in a circle: %s" % " -> ".join(cycle))
    return problems


def _cycle(tasks: Sequence[Task]) -> List[str]:
    """One dependency cycle, ending where it starts; ``[]`` when there is none."""
    needs = {task.id: set(task.depends_on) for task in tasks}
    known = set(needs)
    needs = {task_id: found & known for task_id, found in needs.items()}
    settled = True
    while settled:
        settled = {task_id for task_id, found in needs.items() if not found}
        needs = {task_id: found - settled for task_id, found in needs.items() if task_id not in settled}
    if not needs:
        return []
    # Each task left waits for another one left, so following them comes round.
    path = [min(needs)]
    while True:
        following = min(needs[path[-1]])
        if following in path:
            return [*path[path.index(following) :], following]
        path.append(following)


# --------------------------------------------------------------------------- what is confirmed


def own_content(task: Task) -> Dict[str, Any]:
    """What a task itself says: the part of its confirmed content a started task keeps."""
    return {
        "section": task.section,
        "title": task.title,
        "depends_on": sorted(task.depends_on),
        "issue": task.issue,
        "budget_usd": task.budget_usd,
    }


def own_sha(task: Task) -> str:
    """The digest of :func:`own_content`, which a started task is held to."""
    return home_state.digest_of(own_content(task))


def content_sha(definition: Definition, task: Task) -> str:
    """The digest a confirmation of ``task`` is of: its own content, and the Project's text around it."""
    return home_state.digest_of(
        {
            "goal": definition.goal,
            "scope": definition.scope,
            "out_of_scope": definition.out_of_scope,
            "task": own_content(task),
        }
    )
