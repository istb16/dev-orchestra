"""Where a Project is kept, and reading and writing it (experimental, #434).

A Project is a goal broken into tasks. Its *definition* -- ``project.md``
and one ``tasks/<task-id>.md`` per task, each a Markdown file with front
matter -- may be committed: by default it lives in the workspace, beside
the Project's local ``state.json``, and with ``projects.dir`` it moves to
that directory while ``state.json`` stays in the workspace. The task the
user is working on is recorded in ``<workspace>/project-active.json``.

Every path is built by a ``Paths`` method, which checks the ids and
refuses a path that a link takes elsewhere (``_contained``). The files are
untrusted input: a branch can commit them. Each is read with a size cap,
and a problem makes that one file unreadable, with a reason built here, so
the rest of the Project still loads. Nothing is created by a read; a write
into the workspace makes sure the workspace is git-ignored first.

The ``project`` commands (``cli_project``, ``cli_project_task``) call it;
later releases build on it.

A stored workflow id is any id ``workflow`` accepts as it is
(``workflow_ref_problem``): ``<project>.<task>-<n>`` from ``project task
start``, or a workflow started by hand and attached with ``project task
link``. The active record is taken, undone and released only under its
lock (``take_active``, ``undo_active``, ``release_active``); a lock that is
not acquired is ``LockBusy``, never a write without it. Each take carries a
fresh ``claim``, so an undo can tell its own record from another holder's.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import posixpath
import re
import reprlib
import stat
import uuid
from datetime import date, datetime
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    TypeGuard,
)
from urllib.parse import urlsplit

from . import atomic_file, config_common, config_trust, miniyaml
from . import workflow as workflow_mod
from . import workspace as ws

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoadedConfig

#: The only format this release reads and writes.
FORMAT = 0

#: Under the workspace: one folder per Project, holding its ``state.json``
#: (and, without ``projects.dir``, its definition too).
PROJECTS = "projects"
PROJECT_FILE = "project.md"
TASKS = "tasks"
#: The ``Unreadable`` subject for the files in ``tasks/`` not reported one by one.
MORE_TASKS = "tasks/..."
STATE_FILE = "state.json"
ACTIVE_FILE = "project-active.json"

#: Limits on what is read: the files can come with a branch.
DEFINITION_CAP = 256 * 1024
FRONT_MATTER_CAP = 16 * 1024
MAX_TASKS = 500
LOAD_BUDGET = 8 * 1024 * 1024
TITLE_MAX = 200
MILESTONE_MAX = 100
ISSUE_TEXT_MAX = 200
ISSUE_INT_MAX = 10**9
DEPENDS_MAX = 100
STATE_CAP = 1024 * 1024
#: What a workflow's ``state.json`` read for a Project may hold.
WORKFLOW_STATE_CAP = 64 * 1024 * 1024
MAX_WORKFLOWS = 1000
#: Files in ``tasks/`` reported one by one as unreadable; the rest are counted.
MAX_UNREADABLE = 50
#: Limits on a result copied by ``project task report``.
SUMMARY_MAX = 2000
CHANGED_FILES_MAX = 200
#: The lock ``project task link`` holds while it checks that no Project links the workflow yet.
LINKS_LOCK = "links"

#: A workflow id is ``<project>.<task>-<n>``, as long as ``workflow`` allows,
#: with three digits kept for ``n``.
WORKFLOW_ID_MAX = workflow_mod.ID_MAX
WORKFLOW_N_MAX = 999
PAIR_MAX = WORKFLOW_ID_MAX - 2 - len(str(WORKFLOW_N_MAX))

_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
_TASK_ID = re.compile(r"[a-z0-9][a-z0-9._-]*")
_N = re.compile(r"0|[1-9][0-9]*")
#: A full git object id: SHA-1, or SHA-256.
_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_DEVICES = frozenset(
    ["con", "prn", "aux", "nul"] + ["com%d" % i for i in range(1, 10)] + ["lpt%d" % i for i in range(1, 10)]
)
#: C0, DEL and C1: ESC, a newline and U+0085 among them.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
#: How much of a value a reason quotes.
_SHOWN_MAX = 60
#: ``repr`` bounded in depth and entries: parsed YAML can alias itself into a huge value.
_BOUNDED = reprlib.Repr()
_BOUNDED.maxlevel = 2
for _name in ("maxlist", "maxtuple", "maxset", "maxfrozenset", "maxdict", "maxdeque", "maxarray"):
    setattr(_BOUNDED, _name, 4)
_BOUNDED.maxstring = _SHOWN_MAX
_BOUNDED.maxlong = _SHOWN_MAX
_BOUNDED.maxother = _SHOWN_MAX


class ProjectError(ValueError):
    """An id, a path or a write this module refuses."""


class LockBusy(ProjectError):
    """A lock another project command holds past ``ws.file_lock``'s wait; nothing was changed."""

    def __init__(self, path: str) -> None:
        super().__init__("another project command holds %s.lock; try again" % os.path.basename(path))


class ActiveHeld(ProjectError):
    """The active record names another task; ``record`` is that record."""

    def __init__(self, record: Dict[str, Any]) -> None:
        self.record = record
        project, task = record.get("project"), record.get("task")
        super().__init__(
            "the active record is held by %s/%s; report that task first (project task report %s --project %s)"
            % (project, task, task, project)
        )


# --------------------------------------------------------------------------- ids


def shown(value: Any) -> str:
    """``value`` as a reason quotes it: its ``repr``, cut to 60 characters.

    ``repr`` escapes control characters, so none reaches the output raw.
    """
    # A string is cut before ``repr``; anything else is built within bounds.
    text = repr(value[:_SHOWN_MAX]) if isinstance(value, str) else _BOUNDED.repr(value)
    return text if len(text) <= _SHOWN_MAX else text[: _SHOWN_MAX - 3] + "..."


def _device(name: str) -> bool:
    return name in _DEVICES


def project_id_problem(value: Any) -> str:
    """Why ``value`` is not a project id, or ""."""
    if not isinstance(value, str) or not _PROJECT_ID.fullmatch(value):
        return "invalid project id %s: use a-z, 0-9, - or _, starting with a letter or digit" % shown(value)
    if _device(value):
        return "invalid project id %s: a Windows device name" % shown(value)
    if len(value) > PAIR_MAX - 1:
        return "invalid project id %s: longer than %d characters" % (shown(value), PAIR_MAX - 1)
    return ""


def task_id_problem(value: Any) -> str:
    """Why ``value`` is not a task id, or ""."""
    if not isinstance(value, str) or not _TASK_ID.fullmatch(value) or value.endswith("."):
        return (
            "invalid task id %s: use a-z, 0-9, ., - or _, starting with a letter or digit and not ending in ."
            % shown(value)
        )
    if _device(value) or _device(value.partition(".")[0]):
        return "invalid task id %s: a Windows device name" % shown(value)
    if len(value) > PAIR_MAX - 1:
        return "invalid task id %s: longer than %d characters" % (shown(value), PAIR_MAX - 1)
    return ""


def pair_problem(project_id: Any, task_id: Any) -> str:
    """Why the two cannot name a workflow together, or ""."""
    problem = project_id_problem(project_id) or task_id_problem(task_id)
    if problem:
        return problem
    if len(project_id) + len(task_id) > PAIR_MAX:
        return "project id %s and task id %s are longer than %d characters together" % (
            shown(project_id),
            shown(task_id),
            PAIR_MAX,
        )
    return ""


def check_project_id(value: Any) -> str:
    problem = project_id_problem(value)
    if problem:
        raise ProjectError(problem)
    return value


def check_task_id(value: Any) -> str:
    problem = task_id_problem(value)
    if problem:
        raise ProjectError(problem)
    return value


def check_pair(project_id: Any, task_id: Any) -> Tuple[str, str]:
    problem = pair_problem(project_id, task_id)
    if problem:
        raise ProjectError(problem)
    return project_id, task_id


def workflow_id(project_id: str, task_id: str, n: int) -> str:
    """``<project>.<task>-<n>``; ``n`` from 0 to 999."""
    check_pair(project_id, task_id)
    if not ws.is_int(n) or not 0 <= n <= WORKFLOW_N_MAX:
        raise ProjectError("workflow number %s is not from 0 to %d" % (shown(n), WORKFLOW_N_MAX))
    return "%s.%s-%d" % (project_id, task_id, n)


def split_workflow_id(value: Any) -> Optional[Tuple[str, str, int]]:
    """``(project, task, n)`` of a workflow id, split at the first ``.`` and the last ``-``.

    None for anything that is not one.
    """
    if not isinstance(value, str):
        return None
    project, dot, rest = value.partition(".")
    task, dash, number = rest.rpartition("-")
    # The length first: ``int`` of a long run of digits can raise.
    if not dot or not dash or not _N.fullmatch(number) or len(number) > len(str(WORKFLOW_N_MAX)):
        return None
    if int(number) > WORKFLOW_N_MAX:
        return None
    if pair_problem(project, task):
        return None
    return project, task, int(number)


def workflow_ref_problem(value: Any) -> str:
    """Why ``value`` cannot be kept as a linked workflow's id, or "".

    Any id ``workflow.normalise`` leaves as it is: text that needs no
    stripping, of at most 64 characters. Every ``<project>.<task>-<n>`` is
    one, and so is a workflow started by hand.
    """
    if isinstance(value, str):
        try:
            if workflow_mod.normalise(value) == value:
                return ""
        except workflow_mod.WorkflowError:
            pass
    return "workflow id %s is not a valid workflow id" % shown(value)


def commit_id_problem(value: Any) -> str:
    """Why ``value`` is not a full git object id, or ""."""
    if isinstance(value, str) and _HEX.fullmatch(value):
        return ""
    return "%s is not a full git object id" % shown(value)


# --------------------------------------------------------------------------- paths


def _contained(base: str, parts: Iterable[str]) -> str:
    """``base`` joined to ``parts``, refused when a link on the way could take it elsewhere.

    Any link along ``parts`` -- the last one included -- is refused, and so
    is a path whose real location is not under ``base``'s.
    """
    steps = list(parts)
    # The reason names the steps below ``base`` only: an absolute path would be cut
    # to 60 characters, and would put the repository's location in the output.
    named = shown("/".join(steps))
    if ws.linked_on_path(base, steps):
        raise ProjectError("reached through a link: %s" % named)
    path = os.path.join(base, *steps)
    if not config_trust.within(os.path.realpath(base), os.path.realpath(path)):
        raise ProjectError("reached through a link: %s" % named)
    return path


def _inside_steps(value: Any) -> Optional[List[str]]:
    """The steps of a relative ``value`` that stays inside the repository, ``..`` settled by its text.

    ``a/../b`` is ``b``, as ``config_trust.outside_repository`` reads it; None
    for anything ``ws.repository_parts`` still refuses after that.
    """
    if not isinstance(value, str) or not value:
        return None
    return ws.repository_parts(posixpath.normpath(value.replace("\\", "/")))


class Paths(NamedTuple):
    """Where one repository keeps its Projects; built by ``locate``.

    It holds the settings as written and the file each came from; the
    folders are worked out from them, so the two cannot disagree. The
    methods are the only path builders: each checks its ids and runs
    ``_contained`` from the base the settings' origin calls for.
    """

    root: str
    workspace_value: str = ".ai"
    #: ``project``, ``global`` or ``default``.
    workspace_origin: str = "default"
    #: ``projects.dir`` as written; None when the definitions stay in the workspace.
    projects_value: Optional[str] = None
    #: ``project`` or ``global``; "" without ``projects.dir``.
    projects_origin: str = ""

    @property
    def workspace(self) -> str:
        """The workspace folder: ``workspace_value`` joined to ``root``."""
        if self.workspace_origin == "project":
            # The same steps the state and definition writes follow.
            parts = _inside_steps(self.workspace_value)
            if parts is not None:
                return os.path.join(self.root, *parts)
        return config_common.join_workspace_dir(self.root, self.workspace_value)

    @property
    def projects_dir(self) -> Optional[str]:
        """The folder of the definitions, or None when they are in the workspace."""
        value = self.projects_value
        if value is None:
            return None
        return config_common.join_projects_dir(self.root, value)

    # -- bases -------------------------------------------------------------

    def _workspace_base(self) -> Tuple[str, List[str]]:
        if self.workspace_origin == "project":
            # The project file's value: every step under the repository is checked.
            parts = _inside_steps(self.workspace_value)
            if parts is None:
                raise ProjectError(
                    "workspace.dir %s cannot be checked for links: name a folder inside the repository"
                    % shown(self.workspace_value)
                )
            if ".." in self.workspace_value.replace("\\", "/").split("/"):
                # A ``..`` after a link would lead elsewhere than its text says.
                written = os.path.realpath(os.path.join(self.root, self.workspace_value))
                settled = os.path.realpath(os.path.join(self.root, *parts))
                if os.path.normcase(written) != os.path.normcase(settled):
                    raise ProjectError("workspace.dir %s leads through a link" % shown(self.workspace_value))
            return self.root, parts
        # The user's own value or the default: a link they made above it still works.
        return self.workspace, []

    @property
    def definitions_in_workspace(self) -> bool:
        """Whether the definitions are kept in the workspace (no ``projects.dir``)."""
        return self.projects_value is None

    @property
    def definitions_committed(self) -> bool:
        """Whether ``projects.dir`` is a relative path whose text stays inside the repository.

        Such a folder is taken to be committed: a definition missing there is
        not yet checked out, rather than lost. ``docs/../defs`` is one, as
        ``defs`` is.
        """
        value = self.projects_value
        return (
            isinstance(value, str)
            and not config_trust.outside_repository(value)
            and _inside_steps(value) is not None
        )

    def _definitions_base(self) -> Tuple[str, List[str]]:
        if self.projects_value is None:
            base, parts = self._workspace_base()
            return base, [*parts, PROJECTS]
        if self.definitions_committed:
            return self.root, list(_inside_steps(self.projects_value) or [])
        if self.projects_origin == "project":
            raise ProjectError("projects.dir %s cannot be checked for links" % shown(self.projects_value))
        return self.projects_dir or "", []

    # -- paths -------------------------------------------------------------

    def definitions_root(self) -> str:
        base, parts = self._definitions_base()
        return _contained(base, parts)

    def definition_dir(self, project_id: str) -> str:
        check_project_id(project_id)
        base, parts = self._definitions_base()
        return _contained(base, [*parts, project_id])

    def project_file(self, project_id: str) -> str:
        check_project_id(project_id)
        base, parts = self._definitions_base()
        return _contained(base, [*parts, project_id, PROJECT_FILE])

    def tasks_dir(self, project_id: str) -> str:
        check_project_id(project_id)
        base, parts = self._definitions_base()
        return _contained(base, [*parts, project_id, TASKS])

    def task_file(self, project_id: str, task_id: str) -> str:
        check_pair(project_id, task_id)
        base, parts = self._definitions_base()
        return _contained(base, [*parts, project_id, TASKS, task_id + ".md"])

    def local_root(self) -> str:
        base, parts = self._workspace_base()
        return _contained(base, [*parts, PROJECTS])

    def state_dir(self, project_id: str) -> str:
        check_project_id(project_id)
        base, parts = self._workspace_base()
        return _contained(base, [*parts, PROJECTS, project_id])

    def state_path(self, project_id: str) -> str:
        check_project_id(project_id)
        base, parts = self._workspace_base()
        return _contained(base, [*parts, PROJECTS, project_id, STATE_FILE])

    def active_path(self) -> str:
        base, parts = self._workspace_base()
        return _contained(base, [*parts, ACTIVE_FILE])

    def recheck(self) -> None:
        """Refuse a project-layer ``workspace.dir`` a link has taken out of the repository since loading."""
        if self.workspace_origin == "project" and config_trust.linked_outside(
            self.root, self.workspace_value
        ):
            raise ProjectError(
                "workspace.dir %s now leads outside the repository" % shown(self.workspace_value)
            )


def locate(loaded: "LoadedConfig") -> Paths:
    """Where the Projects of ``loaded``'s repository are kept."""
    workspace_value, workspace_origin = loaded.workspace_setting()
    projects_value, projects_origin = loaded.projects_setting()
    return Paths(
        root=loaded.root,
        workspace_value=workspace_value,
        workspace_origin=workspace_origin,
        projects_value=projects_value,
        projects_origin=projects_origin,
    )


# --------------------------------------------------------------------------- reading


def _read_capped(path: str, cap: int) -> Optional[bytes]:
    """At most ``cap + 1`` bytes of the regular file at ``path``; None when there is none.

    Never a ``stat`` and then a full read: the file may grow in between.
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if os.path.isdir(path):
            raise ProjectError("not a regular file") from exc
        raise ProjectError("could not be read (%s)" % exc.strerror) from exc
    # Checked on the descriptor before ``fdopen``: on POSIX a directory opens
    # read-only, and ``fdopen`` then raises IsADirectoryError of its own.
    try:
        regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
    except OSError as exc:
        os.close(descriptor)
        raise ProjectError("could not be read (%s)" % exc.strerror) from exc
    if not regular:
        os.close(descriptor)
        raise ProjectError("not a regular file")
    with os.fdopen(descriptor, "rb") as stream:
        return stream.read(cap + 1)


def read_contained(base: str, parts: Iterable[str], cap: int) -> Optional[bytes]:
    """The regular file ``parts`` under ``base``, at most ``cap`` bytes; None when there is none.

    ``ProjectError`` for a link on the way (a junction included), a path
    whose real location is not under ``base``'s, a file that is not
    regular, or one larger than ``cap``.
    """
    steps = list(parts)
    data = _read_capped(_contained(base, steps), cap)
    if data is not None and len(data) > cap:
        raise ProjectError("%s is larger than %d bytes" % (shown("/".join(steps)), cap))
    return data


class _Budget:
    """What one Project load may still read."""

    def __init__(self, total: int = LOAD_BUDGET) -> None:
        self.left = total

    def read(self, path: str) -> Optional[bytes]:
        if self.left <= 0:
            raise ProjectError("project read budget exceeded (%d bytes)" % LOAD_BUDGET)
        data = _read_capped(path, DEFINITION_CAP)
        if data is None:
            return None
        self.left -= len(data)
        if self.left < 0:
            raise ProjectError("project read budget exceeded (%d bytes)" % LOAD_BUDGET)
        if len(data) > DEFINITION_CAP:
            raise ProjectError("larger than %d bytes" % DEFINITION_CAP)
        return data


def split_front_matter(text: str) -> Tuple[Dict[Any, Any], str]:
    """``(front matter, body)`` of a definition file; ``ProjectError`` when it has none to read.

    The first line must be exactly ``---``, and the front matter ends at the
    next line that is exactly ``---``; everything after it is the body. A
    BOM is dropped and CRLF read as LF.
    """
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[0] != "---":
        raise ProjectError("no front matter: the first line must be ---")
    try:
        close = lines.index("---", 1)
    except ValueError:
        raise ProjectError("the front matter is not closed by a --- line") from None
    front = "\n".join(lines[1:close])
    if len(front.encode("utf-8")) > FRONT_MATTER_CAP:
        raise ProjectError("front matter larger than %d bytes" % FRONT_MATTER_CAP)
    try:
        data = miniyaml.loads(front)
    except Exception as exc:  # PyYAML's errors are not ValueErrors; the text is anyone's
        raise ProjectError("the front matter is not valid YAML (%s)" % type(exc).__name__) from None
    if not isinstance(data, dict):
        raise ProjectError("the front matter is not a mapping")
    return data, "\n".join(lines[close + 1 :])


def _normalised(value: Any) -> Any:
    """A PyYAML date or datetime as the ISO string the fallback parser would have read."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _text_problem(name: str, value: Any, limit: int, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        return "%s must be text, not %s" % (name, shown(value))
    if len(value) > limit:
        return "%s is longer than %d characters" % (name, limit)
    if CONTROL.search(value):
        return "%s holds a control character: %s" % (name, shown(value))
    return ""


def _issue_problem(value: Any) -> str:
    if value is None:
        return ""
    if ws.is_int(value):
        return (
            ""
            if 1 <= value <= ISSUE_INT_MAX
            else "issue %s is not from 1 to %d" % (shown(value), ISSUE_INT_MAX)
        )
    if isinstance(value, str):
        return _text_problem("issue", value, ISSUE_TEXT_MAX)
    return "issue must be a number or text, not %s" % shown(value)


def _depends_problem(value: Any) -> str:
    if not isinstance(value, list):
        return "depends_on must be a list, not %s" % shown(value)
    if len(value) > DEPENDS_MAX:
        return "depends_on names more than %d tasks" % DEPENDS_MAX
    for entry in value:
        problem = task_id_problem(entry)
        if problem:
            return "depends_on: %s" % problem
    return ""


class Unreadable(NamedTuple):
    """A file, or the state, that could not be read, and why."""

    #: Relative to the Project's folder: ``project.md``, ``tasks/<name>``, ``state.json``.
    subject: str
    reason: str
    #: The task the file is for, when its name is a task id.
    task: str = ""


class Task(NamedTuple):
    id: str
    title: str
    depends_on: Tuple[str, ...]
    milestone: Optional[str]
    issue: Any
    body: str


class Project(NamedTuple):
    id: str
    title: str
    created_at: Optional[str]
    body: str
    tasks: Dict[str, Task]
    unreadable: List[Unreadable]
    #: ``ok``, ``no_definition``, ``missing``, ``unsupported_format``, or
    #: ``unreadable`` when ``project.md`` could not be read at all, or ``tasks/`` could not be listed.
    status: str
    #: Each definition file's bytes as read, by ``subject``: a write's ``expected``.
    raw: Dict[str, bytes]
    #: Ids of well-named task files left out of ``unreadable`` by its cap: not shown, but still present.
    omitted: FrozenSet[str] = frozenset()


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ProjectError("not UTF-8") from None


def _parse_project(project_id: str, text: str) -> Tuple[Dict[Any, Any], str]:
    front, body = split_front_matter(text)
    problem = ""
    if front.get("id") != project_id:
        problem = "id %s does not match the folder name %s" % (shown(front.get("id")), shown(project_id))
    problem = problem or _text_problem("title", front.get("title"), TITLE_MAX)
    created = _normalised(front.get("created_at"))
    problem = problem or _text_problem("created_at", created, TITLE_MAX)
    if problem:
        raise ProjectError(problem)
    return front, body


def _parse_task(task_id: str, text: str) -> Task:
    front, body = split_front_matter(text)
    depends = front.get("depends_on")
    depends = [] if depends is None else depends
    milestone = _normalised(front.get("milestone"))
    issue = _normalised(front.get("issue"))
    problem = ""
    if front.get("id") != task_id:
        problem = "id %s does not match the file name %s" % (shown(front.get("id")), shown(task_id + ".md"))
    problem = (
        problem
        or _text_problem("title", front.get("title"), TITLE_MAX)
        or _depends_problem(depends)
        or _text_problem("milestone", milestone, MILESTONE_MAX)
        or _issue_problem(issue)
    )
    if problem:
        raise ProjectError(problem)
    return Task(task_id, front.get("title") or "", tuple(depends), milestone, issue, body)


def _listed(directory: str) -> List[str]:
    try:
        return sorted(os.listdir(directory))
    except OSError:
        return []


def list_projects(paths: Paths) -> List[str]:
    """Every project id with a folder among the definitions or the local state. Read-only.

    A name that is not a project id is passed over.
    """
    found = set()
    for where in (paths.definitions_root, paths.local_root):
        try:
            directory = where()
        except ProjectError:
            continue
        for name in _listed(directory):
            path = os.path.join(directory, name)
            if not project_id_problem(name) and (os.path.isdir(path) or ws.is_link(path)):
                found.add(name)
    return sorted(found)


def _exists(builder: Callable[[], str]) -> bool:
    try:
        return os.path.lexists(builder())
    except ProjectError:
        return True  # there is something there: a link


def load_project(paths: Paths, project_id: str) -> Project:
    """The Project ``project_id``, as far as it can be read. Read-only.

    ``status`` is ``unsupported_format`` for a ``project.md`` this release
    does not read; ``missing`` for no ``project.md``, or ``no_definition``
    when ``projects.dir`` is committed and only the local state is here.
    ``unreadable`` is for a ``project.md`` that could not be read, or a
    ``tasks/`` folder that could not be listed: the definition is not known
    to be absent, so nothing may be taken from its absence. Any other
    problem makes that one file unreadable.
    """
    check_project_id(project_id)
    budget = _Budget()
    unreadable: List[Unreadable] = []
    raw: Dict[str, bytes] = {}
    title, created_at, body = "", None, ""
    cannot_read = False
    try:
        data = budget.read(paths.project_file(project_id))
    except ProjectError as exc:
        unreadable.append(Unreadable(PROJECT_FILE, str(exc)))
        data = b""
        cannot_read = True
    if data is None:
        local = _exists(lambda: paths.state_dir(project_id))
        status = "no_definition" if paths.definitions_committed and local else "missing"
        return Project(project_id, "", None, "", {}, unreadable, status, raw)
    if not cannot_read:
        raw[PROJECT_FILE] = data
        try:
            front, body = _parse_project(project_id, _decode(data))
        except ProjectError as exc:
            unreadable.append(Unreadable(PROJECT_FILE, str(exc)))
            cannot_read = True
        else:
            fmt = front.get("format")
            if not (type(fmt) is int and fmt == FORMAT):
                reason = "format %s is not supported (this release reads %d)" % (shown(fmt), FORMAT)
                unreadable.append(Unreadable(PROJECT_FILE, reason))
                return Project(project_id, "", None, "", {}, unreadable, "unsupported_format", raw)
            title = front.get("title") or ""
            created_at = _normalised(front.get("created_at"))
    omitted: Set[str] = set()
    tasks = _load_tasks(paths, project_id, budget, unreadable, raw, omitted)
    status = "unreadable" if cannot_read or any(entry.subject == TASKS for entry in unreadable) else "ok"
    return Project(project_id, title, created_at, body, tasks, unreadable, status, raw, frozenset(omitted))


def _load_tasks(
    paths: Paths,
    project_id: str,
    budget: _Budget,
    unreadable: List[Unreadable],
    raw: Dict[str, bytes],
    omitted: Set[str],
) -> Dict[str, Task]:
    tasks: Dict[str, Task] = {}
    try:
        directory = paths.tasks_dir(project_id)
    except ProjectError as exc:
        unreadable.append(Unreadable(TASKS, str(exc)))
        return tasks
    try:
        listed = sorted(os.listdir(directory))
    except FileNotFoundError:
        listed = []
    except OSError as exc:
        unreadable.append(Unreadable(TASKS, "could not be listed (%s)" % exc.strerror))
        return tasks
    names = [name for name in listed if name.endswith(".md")]
    read = 0  # files with a usable name; a badly named one does not count against the cap
    reported = 0
    left_out = 0

    def report(subject: str, reason: str, task_id: str = "") -> None:
        nonlocal reported, left_out
        if reported < MAX_UNREADABLE:
            reported += 1
            unreadable.append(Unreadable(subject, reason, task_id))
        else:
            left_out += 1
            if task_id:
                omitted.add(task_id)

    for name in names:
        task_id = name[: -len(".md")]
        subject = "%s/%s" % (TASKS, name)
        problem = pair_problem(project_id, task_id)
        if problem:
            report(subject, problem)
            continue
        if read >= MAX_TASKS:
            report(subject, "too many tasks: only the first %d are read" % MAX_TASKS, task_id)
            continue
        read += 1
        try:
            data = budget.read(paths.task_file(project_id, task_id))
            if data is None:
                continue  # gone since the listing
            raw[subject] = data
            tasks[task_id] = _parse_task(task_id, _decode(data))
        except ProjectError as exc:
            unreadable.append(Unreadable(subject, str(exc), task_id))
    if left_out:
        unreadable.append(
            Unreadable(MORE_TASKS, "%d more files in %s/ were not read or listed" % (left_out, TASKS))
        )
    return tasks


# --------------------------------------------------------------------------- writing definitions


def _fields_problem(title: Any, depends_on: Any = (), milestone: Any = None, issue: Any = None) -> str:
    return (
        _text_problem("title", title, TITLE_MAX, required=True)
        or _depends_problem(list(depends_on) if isinstance(depends_on, (list, tuple)) else depends_on)
        or _text_problem("milestone", milestone, MILESTONE_MAX)
        or _issue_problem(issue)
    )


def _document(front: Dict[str, Any], body: str) -> str:
    text = "---\n%s---\n%s" % (miniyaml.dumps(front), body)
    if len(miniyaml.dumps(front).encode("utf-8")) > FRONT_MATTER_CAP:
        raise ProjectError("front matter larger than %d bytes" % FRONT_MATTER_CAP)
    if len(text.encode("utf-8")) > DEFINITION_CAP:
        raise ProjectError("larger than %d bytes" % DEFINITION_CAP)
    return text


def render_project(project_id: str, title: str, created_at: str, body: str = "") -> str:
    """``project.md``: the front matter, then the goal and roadmap."""
    check_project_id(project_id)
    problem = _fields_problem(title) or _text_problem("created_at", created_at, TITLE_MAX, required=True)
    if problem:
        raise ProjectError(problem)
    front = {"format": FORMAT, "id": project_id, "title": title, "created_at": created_at}
    return _document(front, body)


def render_task(
    task_id: str,
    title: str,
    body: str = "",
    depends_on: Iterable[str] = (),
    milestone: Optional[str] = None,
    issue: Any = None,
) -> str:
    """``tasks/<task-id>.md``: the front matter, then the description and when it is done."""
    check_task_id(task_id)
    depends = list(depends_on)
    problem = _fields_problem(title, depends, milestone, issue)
    if problem:
        raise ProjectError(problem)
    front = {"id": task_id, "title": title, "depends_on": depends, "milestone": milestone, "issue": issue}
    return _document(front, body)


def _write_locked(
    paths: Paths, target: Callable[[], str], in_workspace: bool, text: str, expected: Any
) -> None:
    """Write ``text`` where ``target()`` says, under its lock, compared with ``expected``.

    The path is checked again inside the lock, and the workspace is
    git-ignored before anything is written into it.
    """
    path = target()
    if in_workspace:
        ws.ensure_ignore(paths.workspace)
    with ws.file_lock(path):
        path = target()
        paths.recheck()
        atomic_file.write(path, text, follow_link=False, expected=expected)


def write_project(
    paths: Paths,
    project_id: str,
    title: str,
    body: str = "",
    created_at: Optional[str] = None,
    expected: Optional[bytes] = None,
) -> None:
    """Write ``project.md``; ``expected`` is the bytes loaded, or None for a file that must not exist yet.

    ``atomic_file.Raced`` when the file is not what ``expected`` says: a
    hand edit since loading is not overwritten.
    """
    text = render_project(project_id, title, created_at or ws.utcnow(), body)
    target = partial(paths.project_file, project_id)
    _write_locked(paths, target, paths.definitions_in_workspace, text, expected)


def write_task(
    paths: Paths,
    project_id: str,
    task_id: str,
    title: str,
    body: str = "",
    depends_on: Iterable[str] = (),
    milestone: Optional[str] = None,
    issue: Any = None,
    expected: Optional[bytes] = None,
) -> None:
    """Write ``tasks/<task-id>.md``, as ``write_project`` does."""
    check_pair(project_id, task_id)
    text = render_task(task_id, title, body, depends_on, milestone, issue)
    target = partial(paths.task_file, project_id, task_id)
    _write_locked(paths, target, paths.definitions_in_workspace, text, expected)


# --------------------------------------------------------------------------- result URLs


def check_result_url(url: Any) -> str:
    """Why ``url`` cannot be kept as a task's result, or "".

    ``http`` or ``https``, with a host, no user info, a port that is a
    number, and no whitespace or control character.
    """
    if not isinstance(url, str) or not url:
        return "the URL must be non-empty text, not %s" % shown(url)
    if CONTROL.search(url) or any(ch.isspace() for ch in url):
        return "the URL %s holds whitespace or a control character" % shown(_diagnostic_url(url))
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https"):
            return "the URL %s is not http or https" % shown(_diagnostic_url(url))
        if "@" in parts.netloc:
            return "the URL %s carries user info" % shown(_diagnostic_url(url))
        if not parts.hostname:
            return "the URL %s has no host" % shown(_diagnostic_url(url))
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError:
        return "the URL %s cannot be read" % shown(_diagnostic_url(url))
    return ""


def pr_url_problem(url: Any) -> str:
    """Why ``url`` cannot be given to ``project task report --pr``, or "".

    ``check_result_url``, and no query, no fragment, and nothing
    ``ws.redact`` would take for a credential.
    """
    problem = check_result_url(url)
    if problem:
        return problem
    parts = urlsplit(url)
    # Every refusal below quotes the URL redacted, without user info, query or fragment.
    if parts.query or "?" in url.split("#", 1)[0]:
        return "the URL %s has a query" % shown(_diagnostic_url(url))
    if parts.fragment or "#" in url:
        return "the URL %s has a fragment" % shown(_diagnostic_url(url))
    if ws.redact(url) != url:
        # Quoted redacted: the refusal must not print what it refuses to keep.
        return "the URL %s looks like it holds a credential" % shown(_diagnostic_url(url))
    return ""


def _diagnostic_url(url: str) -> str:
    """``url`` as it may be quoted in a refusal: no user info, query or fragment, then redacted."""
    try:
        parts = urlsplit(url)
        host = parts.netloc.rsplit("@", 1)[-1]
        bare = "%s://%s%s" % (parts.scheme, host, parts.path)
    except ValueError:
        bare = url.split("?", 1)[0].split("#", 1)[0]
        scheme, sep, rest = bare.partition("://")
        if sep:
            # Unparsable: drop everything up to the last "@" so user info is never quoted.
            bare = scheme + sep + rest.rsplit("@", 1)[-1]
        else:
            bare = bare.rsplit("@", 1)[-1]
    return ws.redact(bare)


# --------------------------------------------------------------------------- local state


def new_task_state() -> Dict[str, Any]:
    """A task's entry in ``state.json`` before anything has happened to it."""
    return {"workflows": [], "decision": None, "decision_history": [], "results": []}


def default_state(project_id: str) -> Dict[str, Any]:
    return {"format": FORMAT, "project": project_id, "tasks": {}}


def _strings_problem(data: Any) -> str:
    """The first string, key or value, holding a control character, as a problem; or ""."""
    pending = [data]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            pending.extend(node.keys())
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, str) and CONTROL.search(node):
            return "a string holds a control character: %s" % shown(node)
    return ""


def _workflow_problem(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "a workflow entry is not a mapping"
    problem = workflow_ref_problem(entry.get("id"))
    if problem:
        return problem
    if not isinstance(entry.get("started_at"), str):
        return "workflow %s: started_at must be text" % shown(entry.get("id"))
    if not isinstance(entry.get("current"), bool):
        return "workflow %s: current must be true or false" % shown(entry.get("id"))
    return ""


def _result_fields_problem(entry: Dict[str, Any]) -> str:
    """Why one of the keys ``project task report`` writes is wrong, or ""; each checked only when present."""
    if "tree" in entry and commit_id_problem(entry["tree"]):
        return "tree %s is not a git tree id" % shown(entry["tree"])
    if entry.get("summary_author") not in (None, "model"):
        return "summary_author must be null or model, not %s" % shown(entry.get("summary_author"))
    summary = entry.get("summary")
    if summary is not None and (not isinstance(summary, str) or len(summary) > SUMMARY_MAX):
        return "summary must be null or text of at most %d characters" % SUMMARY_MAX
    changed = entry.get("changed_files")
    if changed is not None and (
        not isinstance(changed, list)
        or len(changed) > CHANGED_FILES_MAX
        or not all(isinstance(path, str) for path in changed)
    ):
        return "changed_files must be null or a list of at most %d paths" % CHANGED_FILES_MAX
    total = entry.get("changed_files_total")
    if total is not None and not ws.is_int(total):
        return "changed_files_total must be null or a number, not %s" % shown(total)
    tokens = entry.get("tokens")
    if tokens is not None and (
        not isinstance(tokens, dict)
        or not all(ws.is_number(value, finite=False) or isinstance(value, bool) for value in tokens.values())
    ):
        return "tokens must be null or a mapping of numbers"
    findings = entry.get("findings")
    if findings is not None and (
        not isinstance(findings, dict) or not all(ws.is_int(value) for value in findings.values())
    ):
        return "findings must be null or a mapping of counts"
    run_time = entry.get("run_time")
    if run_time is not None and (
        not isinstance(run_time, dict)
        or not ws.is_number(run_time.get("seconds"))
        or run_time["seconds"] < 0
        or not isinstance(run_time.get("complete"), bool)
    ):
        return "run_time must be null or a mapping of seconds and complete"
    reviewer_runs = entry.get("reviewer_runs")
    if reviewer_runs is not None and (
        not isinstance(reviewer_runs, dict)
        or not isinstance(reviewer_runs.get("entries"), list)
        or not all(reviewer_row_ok(row) for row in reviewer_runs["entries"])
        or not isinstance(reviewer_runs.get("complete"), bool)
    ):
        return "reviewer_runs must be null or a mapping of entries and complete"
    return ""


#: The stages whose events hold a review panel's runs, code review first.
REVIEW_STAGES = ("review", "design_review")


def reviewer_row_ok(row: Any) -> TypeGuard[Dict[str, Any]]:
    """Whether a ``reviewer_runs.entries`` row is ``{stage, role, runs, ids}`` as written."""
    if not isinstance(row, dict) or row.get("stage") not in REVIEW_STAGES:
        return False
    role, runs, ids = row.get("role"), row.get("runs"), row.get("ids")
    return (
        isinstance(role, str)
        and bool(role)
        and ws.is_int(runs)
        and runs >= 1
        and isinstance(ids, list)
        and all(isinstance(reviewer_id, str) for reviewer_id in ids)
    )


def _result_problem(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "a result entry is not a mapping"
    problem = workflow_ref_problem(entry.get("workflow"))
    if problem:
        return "result: %s" % problem
    if entry.get("pr_url") is not None:
        problem = check_result_url(entry.get("pr_url"))
        if problem:
            return "result: %s" % problem
    if not isinstance(entry.get("copied_at"), str):
        return "result %s: copied_at must be text" % shown(entry.get("workflow"))
    problem = _result_fields_problem(entry)
    if problem:
        return "result %s: %s" % (shown(entry.get("workflow")), problem)
    return ""


def _task_state_problem(task_id: Any, entry: Any, project_id: str) -> str:
    problem = pair_problem(project_id, task_id)
    if problem:
        return "tasks: %s" % problem
    if not isinstance(entry, dict):
        return "task %s is not a mapping" % shown(task_id)
    workflows = entry.get("workflows")
    if not isinstance(workflows, list) or len(workflows) > MAX_WORKFLOWS:
        return "task %s: workflows must be a list of at most %d" % (shown(task_id), MAX_WORKFLOWS)
    for workflow in workflows:
        problem = _workflow_problem(workflow)
        if problem:
            return "task %s: %s" % (shown(task_id), problem)
    base = entry.get("base_commit")
    if base is not None and commit_id_problem(base):
        return "task %s: base_commit %s is not a commit id" % (shown(task_id), shown(base))
    if entry.get("decision") is not None and not isinstance(entry.get("decision"), dict):
        return "task %s: decision must be a mapping or null" % shown(task_id)
    if not isinstance(entry.get("decision_history"), list):
        return "task %s: decision_history must be a list" % shown(task_id)
    results = entry.get("results")
    if not isinstance(results, list):
        return "task %s: results must be a list" % shown(task_id)
    for result in results:
        problem = _result_problem(result)
        if problem:
            return "task %s: %s" % (shown(task_id), problem)
    return ""


def validate_state(data: Any, project_id: str) -> str:
    """Why ``data`` is not a ``state.json`` for ``project_id``, or ""."""
    if not isinstance(data, dict):
        return "the state is not a mapping"
    fmt = data.get("format")
    if not (type(fmt) is int and fmt == FORMAT):
        return "format %s is not supported (this release reads %d)" % (shown(fmt), FORMAT)
    if data.get("project") != project_id:
        return "project %s is not %s" % (shown(data.get("project")), shown(project_id))
    tasks = data.get("tasks")
    if not isinstance(tasks, dict) or len(tasks) > MAX_TASKS:
        return "tasks must be a mapping of at most %d" % MAX_TASKS
    for task_id, entry in tasks.items():
        problem = _task_state_problem(task_id, entry, project_id)
        if problem:
            return problem
    if data.get("updated_at") is not None and not isinstance(data.get("updated_at"), str):
        return "updated_at must be text"
    return _strings_problem(data)


class StateRead(NamedTuple):
    """``state.json`` as read: the data, or the defaults and why the file could not be used."""

    data: Dict[str, Any]
    #: "" when the file was read, or is not there.
    problem: str
    #: Whether a file is there at all.
    exists: bool = False
    #: The tasks the file itself holds; those ``read_state`` filled in are not among them.
    stored: FrozenSet[str] = frozenset()


#: What ``json_of`` says is wrong with a file, after the caller's name for it.
NOT_JSON, NOT_MAPPING = "is not valid JSON", "is not a mapping"


def json_of(raw: bytes, mapping: bool = True) -> Tuple[Any, str]:
    """``(data, problem)`` of a file's bytes: ``(None, NOT_JSON)`` when they are not UTF-8 JSON.

    With ``mapping``, data that is not a mapping is ``(None, NOT_MAPPING)``.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, NOT_JSON
    if mapping and not isinstance(data, dict):
        return None, NOT_MAPPING
    return data, ""


def _parse_state(raw: bytes, project_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    if len(raw) > STATE_CAP:
        return None, "%s is larger than %d bytes" % (STATE_FILE, STATE_CAP)
    data, problem = json_of(raw, mapping=False)
    if problem:
        return None, "%s %s" % (STATE_FILE, problem)
    problem = validate_state(data, project_id)
    if problem:
        return None, "%s: %s" % (STATE_FILE, problem)
    return data, ""


def read_state(paths: Paths, project_id: str, tasks: Iterable[str] = ()) -> StateRead:
    """The Project's ``state.json``, with each of ``tasks`` the file lacks filled in. Read-only.

    No file is the defaults and no problem. A file that cannot be used is
    the defaults and the reason, which the caller reports as unreadable.
    """
    check_project_id(project_id)
    data = default_state(project_id)
    try:
        raw = _read_capped(paths.state_path(project_id), STATE_CAP)
    except ProjectError as exc:
        return StateRead(_filled(data, tasks), "%s: %s" % (STATE_FILE, exc), True)
    if raw is None:
        return StateRead(_filled(data, tasks), "", False)
    parsed, problem = _parse_state(raw, project_id)
    if parsed is None:
        return StateRead(_filled(data, tasks), problem, True)
    stored = frozenset(parsed["tasks"])
    return StateRead(_filled(parsed, tasks), "", True, stored)


def _filled(data: Dict[str, Any], tasks: Iterable[str]) -> Dict[str, Any]:
    for task_id in tasks:
        data["tasks"].setdefault(task_id, new_task_state())
    return data


def _replace() -> Callable[[str, str], None]:
    return partial(atomic_file.replace_with_retry, fallback=False)


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def update_state(
    paths: Paths, project_id: str, mutate: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]
) -> Dict[str, Any]:
    """Change the Project's ``state.json`` with ``mutate``, under its lock; the state written.

    ``mutate`` gets a copy, and changes it or returns a new one. A file
    that cannot be read or does not validate is refused and left as it is,
    and so is what ``mutate`` makes when that does not validate
    (``ProjectError``). ``atomic_file.Raced`` when the file changed under
    the lock all the same.
    """
    check_project_id(project_id)
    path = paths.state_path(project_id)
    if not _exists(partial(paths.project_file, project_id)) and not _exists(
        partial(paths.state_dir, project_id)
    ):
        raise ProjectError(
            "no Project %s here: neither its definition nor its state exists" % shown(project_id)
        )
    ws.ensure_ignore(paths.workspace)
    with ws.file_lock(path) as lock:
        _required(lock)
        old = _read_capped(path, STATE_CAP)
        data = default_state(project_id)
        if old is not None:
            parsed, problem = _parse_state(old, project_id)
            if parsed is None:
                raise ProjectError("%s; it is left as it is" % problem)
            data = parsed
        working = copy.deepcopy(data)
        changed = mutate(working)
        new = working if changed is None else changed
        if isinstance(new, dict):
            new["updated_at"] = ws.utcnow()
        problem = validate_state(new, project_id)
        if problem:
            raise ProjectError("the change would make %s invalid: %s" % (STATE_FILE, problem))
        text = _dump(new)
        if len(text.encode("utf-8")) > STATE_CAP:
            raise ProjectError("the change would make %s larger than %d bytes" % (STATE_FILE, STATE_CAP))
        path = paths.state_path(project_id)
        paths.recheck()
        atomic_file.write(path, text, prefix=".tmp-", suffix=".part", expected=old, replace=_replace())
    return new


# --------------------------------------------------------------------------- the active task


def validate_active(data: Any) -> str:
    """Why ``data`` is not a ``project-active.json`` record, or ""."""
    if not isinstance(data, dict):
        return "the record is not a mapping"
    fmt = data.get("format")
    if not (type(fmt) is int and fmt == FORMAT):
        return "format %s is not supported (this release reads %d)" % (shown(fmt), FORMAT)
    problem = pair_problem(data.get("project"), data.get("task"))
    if problem:
        return problem
    workflow = data.get("workflow")
    if workflow is not None:
        problem = workflow_ref_problem(workflow)
        if problem:
            return problem
    if not isinstance(data.get("taken_at"), str):
        return "taken_at must be text"
    if "claim" in data and not isinstance(data.get("claim"), str):
        return "claim must be text"
    return _strings_problem(data)


class ActiveRead(NamedTuple):
    """``project-active.json`` as read: the record, or None and why."""

    record: Optional[Dict[str, Any]]
    problem: str


def _parse_active(raw: bytes) -> Tuple[Optional[Dict[str, Any]], str]:
    if len(raw) > STATE_CAP:
        return None, "%s is larger than %d bytes" % (ACTIVE_FILE, STATE_CAP)
    data, problem = json_of(raw, mapping=False)
    if problem:
        return None, "%s %s" % (ACTIVE_FILE, problem)
    problem = validate_active(data)
    if problem:
        return None, "%s: %s" % (ACTIVE_FILE, problem)
    return data, ""


def read_active(paths: Paths) -> ActiveRead:
    """The task being worked on, or None when none is. Read-only."""
    try:
        raw = _read_capped(paths.active_path(), STATE_CAP)
    except ProjectError as exc:
        return ActiveRead(None, "%s: %s" % (ACTIVE_FILE, exc))
    if raw is None:
        return ActiveRead(None, "")
    return ActiveRead(*_parse_active(raw))


def write_active(paths: Paths, record: Optional[Dict[str, Any]]) -> None:
    """Record the task being worked on, or with None that none is.

    ``record`` holds ``project``, ``task`` and ``workflow`` (or None);
    ``format`` and ``taken_at`` are filled in when absent. Refused as
    ``update_state`` refuses: a file that cannot be used is left as it is.
    """
    full: Optional[Dict[str, Any]] = None
    if record is not None:
        full = {"format": FORMAT, "taken_at": ws.utcnow()}
        full.update(record)
        problem = validate_active(full)
        if problem:
            raise ProjectError("%s: %s" % (ACTIVE_FILE, problem))
    path = paths.active_path()
    ws.ensure_ignore(paths.workspace)
    with ws.file_lock(path):
        old = _read_capped(path, STATE_CAP)
        if old is not None:
            parsed, problem = _parse_active(old)
            if parsed is None:
                raise ProjectError("%s; it is left as it is" % problem)
        path = paths.active_path()
        paths.recheck()
        if full is None:
            if old is not None:
                if atomic_file.current_bytes(path) != old:
                    raise atomic_file.Raced(path)
                os.remove(path)
            return
        text = _dump(full)
        if len(text.encode("utf-8")) > STATE_CAP:
            raise ProjectError("%s would be larger than %d bytes" % (ACTIVE_FILE, STATE_CAP))
        atomic_file.write(path, text, prefix=".tmp-", suffix=".part", expected=old, replace=_replace())


# --------------------------------------------------------------------------- taking and releasing it


def _required(lock: Any) -> None:
    """``LockBusy`` unless ``lock`` was acquired: these writes never go ahead without it."""
    if not lock.acquired:
        raise LockBusy(lock.path[: -len(".lock")])


@contextlib.contextmanager
def links_lock(paths: Paths) -> Iterator[None]:
    """Hold ``<workspace>/projects/links.lock``, under which ``project task link`` checks and links.

    ``LockBusy`` when it is not acquired. It is taken before the active and
    state locks, never after them.
    """
    ws.ensure_ignore(paths.workspace)
    path = os.path.join(paths.local_root(), LINKS_LOCK)
    with ws.file_lock(path) as lock:
        _required(lock)
        yield


class ActiveTaken(NamedTuple):
    """What ``take_active`` did: the claim it wrote, and the record it replaced (or None)."""

    claim: str
    previous: Optional[Dict[str, Any]]


def _parsed_or_refused(old: Optional[bytes]) -> Optional[Dict[str, Any]]:
    if old is None:
        return None
    parsed, problem = _parse_active(old)
    if parsed is None:
        raise ProjectError("%s; it is left as it is" % problem)
    return parsed


def take_active(paths: Paths, record: Dict[str, Any]) -> ActiveTaken:
    """Take the active record for ``record``'s task, with a fresh ``claim``.

    Written when there is none, or over the same task's own record
    (``previous``). ``ActiveHeld`` when another task holds it, and
    ``ProjectError`` for a file that cannot be used; either way it is left
    as it is.
    """
    claim = uuid.uuid4().hex
    full: Dict[str, Any] = {"format": FORMAT, "taken_at": ws.utcnow()}
    full.update(record)
    full["claim"] = claim
    problem = validate_active(full)
    if problem:
        raise ProjectError("%s: %s" % (ACTIVE_FILE, problem))
    text = _dump(full)
    if len(text.encode("utf-8")) > STATE_CAP:
        raise ProjectError("%s would be larger than %d bytes" % (ACTIVE_FILE, STATE_CAP))
    path = paths.active_path()
    ws.ensure_ignore(paths.workspace)
    with ws.file_lock(path) as lock:
        _required(lock)
        old = _read_capped(path, STATE_CAP)
        previous = _parsed_or_refused(old)
        mine = (full["project"], full["task"])
        if previous is not None and (previous["project"], previous["task"]) != mine:
            raise ActiveHeld(previous)
        path = paths.active_path()
        paths.recheck()
        atomic_file.write(path, text, prefix=".tmp-", suffix=".part", expected=old, replace=_replace())
    return ActiveTaken(claim, previous)


def _linked_as_current(paths: Paths, record: Dict[str, Any]) -> bool:
    """Whether ``record``'s workflow is a ``current: true`` entry of its task. Read-only."""
    workflow = record.get("workflow")
    if workflow is None:
        return False
    try:
        read = read_state(paths, str(record.get("project")))
    except ProjectError:
        return False
    if read.problem:
        return False
    task = (read.data.get("tasks") or {}).get(record.get("task")) or {}
    return any(
        isinstance(entry, dict) and entry.get("id") == workflow and entry.get("current") is True
        for entry in task.get("workflows") or []
    )


def undo_active(paths: Paths, taken: ActiveTaken) -> bool:
    """Undo a ``take_active`` whose state write failed; False when another holder has rewritten it since.

    The record replaced is put back only when its workflow is still linked
    as current, since its own start succeeded; otherwise the file is removed.
    """
    path = paths.active_path()
    with ws.file_lock(path) as lock:
        _required(lock)
        old = _read_capped(path, STATE_CAP)
        if old is None:
            return False
        parsed, _ = _parse_active(old)
        if parsed is None or parsed.get("claim") != taken.claim:
            return False
        path = paths.active_path()
        paths.recheck()
        previous = taken.previous
        if previous is not None and _linked_as_current(paths, previous):
            atomic_file.write(
                path, _dump(previous), prefix=".tmp-", suffix=".part", expected=old, replace=_replace()
            )
            return True
        if atomic_file.current_bytes(path) != old:
            raise atomic_file.Raced(path)
        os.remove(path)
    return True


def release_active(
    paths: Paths, project_id: str, task_id: str, expected: Optional[Dict[str, Any]] = None
) -> str:
    """Remove the active record when ``project_id``/``task_id`` holds it.

    With ``expected``, only that very record (same claim and contents) is
    removed; a newer record of the same task is left as it is.

    ``released``, or ``not-held`` when there is none or another task holds
    it (left as it is). ``ProjectError`` (``LockBusy`` included) for a file
    that cannot be used or a lock not acquired.
    """
    path = paths.active_path()
    with ws.file_lock(path) as lock:
        _required(lock)
        old = _read_capped(path, STATE_CAP)
        parsed = _parsed_or_refused(old)
        if parsed is None or (parsed["project"], parsed["task"]) != (project_id, task_id):
            return "not-held"
        if expected is not None and parsed != expected:
            return "not-held"
        path = paths.active_path()
        paths.recheck()
        if atomic_file.current_bytes(path) != old:
            raise atomic_file.Raced(path)
        os.remove(path)
    return "released"
