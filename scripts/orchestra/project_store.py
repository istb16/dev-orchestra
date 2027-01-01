"""Where a Project is kept, and what its records say.

A Project is one folder, ``<projects>/<id>/``, shared by every worktree of the
repository: ``<projects>`` is ``projects/`` in the *main checkout's* workspace
container, found from git's common directory and resolved with the main
checkout's own configuration, whichever worktree the command runs in.

``project.md``
    the definition (``project_file``), as ``project save`` was given it.
``project.json``
    per task: ``decisions[]`` (the human's: ``confirm``, ``accept``,
    ``reject``), ``runs[]``, ``prs[]``, ``left[]`` and ``warned``.

The folder is a file a role or a hand can write, so nothing in it is taken on
its word where it matters:

* Each decision's digest, which covers its project and task ids, is kept in
  the 2.0 home, in order. A digest no decision matches means one was edited,
  moved or removed, and :func:`load` refuses. A decision with no digest in
  this home is *unverified*: shown, and otherwise treated as if it were not
  there. Its ``home_id`` only helps the message.
* ``runs[]``, ``prs[]`` and ``left[]`` are advisory. The home also keeps the
  sha of ``project.json`` as last written: a file that differs is warned
  about, and the next write records it anew.

A task's state is derived from these each time (:func:`derive_state`) and
never stored.

A folder is a Project only when its ``project.json`` has :data:`SCHEMA`: a
repository may still hold the folders 1.x kept at the same path, and those are
never read or changed. Nor is anything reached through a link at ``projects/``
or below it, which could lead into another repository's Projects; the workspace
container itself may be one.

Every change is made under the Project's lock (:func:`locked`), under git's
common directory so that every worktree shares it, and writes
``project.json`` before the home's record: a decision cut short between the
two is unverified, and giving it again repairs it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple, TypeVar

from . import acceptance as acceptance_mod
from . import (
    approval,
    atomic_file,
    config_convert,
    git_pointers,
    home_state,
    pipeline,
    project_file,
    protected,
)
from . import config as config_mod
from . import records as records_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import plain

SCHEMA = 1

PROJECTS = "projects"
DEFINITION_FILE = "project.md"
RECORD_FILE = "project.json"

# The kinds of a decision.
CONFIRM = "confirm"
ACCEPT = "accept"
REJECT = "reject"

# The states a task can be in. ``merged`` is not here: it is derived from git, not from the records.
DRAFT = "draft"
CONFIRMED = "confirmed"
READY = "ready"
RUNNING = "running"
AWAITING = "awaiting acceptance"
ACCEPTED = "accepted"
REJECTED = "rejected"
STATES = (DRAFT, CONFIRMED, READY, RUNNING, AWAITING, ACCEPTED, REJECTED)

#: The gate of a task's own workflow, as its ``next.json`` proposes it.
TASK_ACCEPT = "task accept"


class ProjectError(RuntimeError):
    """A refusal about a Project or its records; the CLI exits 2 with its text."""


class ProjectBusy(ProjectError):
    """Another command is changing the Project."""


class Place(NamedTuple):
    """Where a repository's Projects are."""

    #: The main checkout.
    root: str
    #: ``<projects>``.
    directory: str
    #: git's common directory, which holds the locks.
    common: str
    loaded: config_mod.LoadedConfig

    @property
    def container(self) -> str:
        """The main checkout's workspace container, which holds ``<projects>``."""
        return os.path.dirname(self.directory)

    def folder(self, project: str) -> str:
        """The folder of ``project``; :class:`ProjectError` for what is no Project id."""
        problem = project_file.id_problem(project, "project")
        if problem:
            raise ProjectError(problem)
        return os.path.join(self.directory, project)

    def definition_path(self, project: str) -> str:
        return os.path.join(self.folder(project), DEFINITION_FILE)

    def record_path(self, project: str) -> str:
        return os.path.join(self.folder(project), RECORD_FILE)


class Project(NamedTuple):
    """One Project as read; ``record`` is changed in place under the lock (:func:`update`)."""

    place: Place
    id: str
    #: None when ``project.md`` cannot be used, for the reason in ``problem``.
    definition: Optional[project_file.Definition]
    problem: str
    #: ``project.json``.
    record: Dict[str, Any]
    #: The digests this home holds, in order; :func:`add_decision` appends.
    digests: List[str]
    warnings: List[str]
    #: Whether ``project.md`` is the definition last saved.
    saved: bool
    #: The sha256 of the definition last saved under this home; "" when none was.
    saved_sha: str = ""
    #: The one of ``warnings`` that says ``project.md`` is not the definition last saved; "" for none.
    unsaved: str = ""
    #: The sha256 of ``project.md`` as read.
    file_sha: str = ""


class TaskState(NamedTuple):
    """A task's state, derived."""

    state: str
    #: Why it is not further on, for ``draft`` and ``confirmed``; "" otherwise.
    reason: str = ""
    #: The dependencies not accepted yet.
    waiting_for: Tuple[str, ...] = ()
    #: The latest decision of this home on it, None when there is none.
    decision: Optional[Dict[str, Any]] = None
    #: What to say of a later decision this home did not record; "" when there is none.
    unverified: str = ""


# --------------------------------------------------------------------------- where


def locate(root: str) -> Place:
    """The Projects of the repository ``root`` is a worktree of. Runs no git."""
    try:
        common = home_state.common_dir(root)
    except home_state.HomeStateError as exc:
        raise ProjectError(str(exc)) from None
    main = git_pointers.main_of(common)
    if main is None:
        raise ProjectError(
            "a Project is kept in the main checkout, and the git directory here (%s) is in none" % common
        )
    try:
        loaded = config_mod.load(main, validate_result=False)
        loaded._root = main  # known already, so `root` asks git nothing
        container = loaded.workspace_dir(main)
    except config_mod.ConfigError as exc:
        hint = ""
        if config_convert.pending_project(main):
            hint = "\nIt is a 1.x file: any command run in %s converts it, such as `config show`" % main
        raise ProjectError("the main checkout's configuration: %s%s" % (exc, hint)) from None
    return Place(main, os.path.join(os.path.abspath(container), PROJECTS), common, loaded)


def default_budget(place: Place) -> float:
    """What a task with no budget of its own gets: ``budget.issue_usd``, the ceiling its cast is fitted to."""
    return place.loaded.issue_budget()[0]


def proposed_budget(place: Place, task: project_file.Task) -> float:
    """The budget confirming ``task`` fixes."""
    return task.budget_usd if task.budget_usd is not None else default_budget(place)


def _refuse_link(path: str) -> None:
    if ws.is_link(path):
        raise ProjectError(
            "%s is a link, which could lead out of this repository's workspace: nothing is read or written "
            "through it" % path
        )


def _refuse_links(place: Place, project: str) -> None:
    """Refuse a link on the way to ``project``'s files, or at one of them."""
    for path in (
        place.directory,
        place.folder(project),
        place.definition_path(project),
        place.record_path(project),
    ):
        _refuse_link(path)


def names(place: Place) -> List[str]:
    """The ids of the 2.0 Projects here, sorted; one whose folder or record is a link is none."""
    _refuse_link(place.directory)
    try:
        found = sorted(os.listdir(place.directory))
    except OSError:
        return []
    return [name for name in found if is_project(place, name)]


def is_project(place: Place, name: str) -> bool:
    """Whether the folder ``name`` holds a 2.0 Project."""
    if project_file.id_problem(name, "project"):
        return False
    if ws.is_link(place.folder(name)) or ws.is_link(place.record_path(name)):
        return False
    return _read_record(place, name) is not None


def _read_record(place: Place, project: str) -> Optional[Dict[str, Any]]:
    """``project.json`` when it is a 2.0 Project's own, or None."""
    data = ws.read_json(place.record_path(project), None)
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("id") != project:
        return None
    return data if isinstance(data.get("tasks"), dict) else None


def is_record_file(container: str, path: str) -> bool:
    """Whether ``path`` is a Project's ``project.json`` in ``container``, or the temporary file of a write.

    What the protected walk leaves out (``stage_runner.protected_baseline``).
    ``project.md`` is none.
    """
    folder, name = os.path.split(os.path.abspath(path))
    projects = os.path.join(os.path.abspath(container), PROJECTS)
    if os.path.normcase(os.path.dirname(folder)) != os.path.normcase(projects):
        return False
    name = os.path.normcase(name)
    # The temporary file is named after the record (:func:`write`).
    return name == RECORD_FILE or (name.startswith(".%s." % RECORD_FILE) and name.endswith(".part"))


# --------------------------------------------------------------------------- what a guarded run watches


def live_run(place: Place, store: home_state.Store) -> str:
    """The live run whose guard watches the main checkout or its workspace, in words; "" for none.

    A guarded run watches its checkout and its workspace container
    (``stage_runner.protected_baseline``), and its live marker names both. A
    marker that lacks either, as one that cannot be read does, may be such a run.
    """
    main, ours = os.path.realpath(place.root), os.path.realpath(place.container)
    for marker in home_state.live_markers(store):
        root, container = marker.get("root"), marker.get("container")
        if not (isinstance(root, str) and root and isinstance(container, str) and container):
            where = "in a checkout it does not name"
        elif os.path.normcase(root) == os.path.normcase(main):
            where = "in the main checkout"
        elif _overlap(container, ours):
            where = "in a checkout that shares this workspace"
        else:
            continue
        return "a run is live %s (%s, pid %s)" % (where, marker.get("stage"), marker.get("pid"))
    return ""


def _overlap(one: str, other: str) -> bool:
    """Whether two resolved directories are the same, or one lies in the other."""
    same = os.path.normcase(one) == os.path.normcase(other)
    return same or bool(ws.inside_root(one, other) or ws.inside_root(other, one))


def protecting_dir(place: Place, path: str) -> str:
    """The protected directory of the main checkout that holds ``path`` (``.claude``); "" when none does.

    A guarded run in the main checkout walks it, so whatever changes at
    ``path`` meanwhile is taken for the role's.
    """
    relative = ws.inside_root(os.path.realpath(path), os.path.realpath(place.root))
    if not relative:
        return ""
    guarded = protected.ProtectedSet.build(ws.Workspace(place.root, place.container), place.loaded)
    parts = relative.split("/")
    heads = ("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
    return next((head for head in heads if guarded.reason(head)), "")


# --------------------------------------------------------------------------- the records


@contextlib.contextmanager
def locked(place: Place, project: str) -> Iterator[None]:
    """Hold ``project``'s lock while the block runs; :class:`ProjectBusy` at once when another holds it."""
    place.folder(project)  # a Project id, before it names a file
    lock = ws.owned_lock(os.path.join(place.common, "dev-orchestra", "project-%s" % project), timeout=0.0)
    with lock:
        if not lock.acquired:
            raise ProjectBusy(
                "project %s is being changed by another command; nothing was written: run this again"
                % project
            )
        yield


def entry(record: Dict[str, Any], task: str) -> Dict[str, Any]:
    """``task``'s part of ``project.json``, for reading; ``{}`` when it has none."""
    found = record["tasks"].get(task)
    return found if isinstance(found, dict) else {}


def items(record: Dict[str, Any], task: str, name: str) -> List[Dict[str, Any]]:
    """The mappings in ``task``'s list ``name`` (``decisions``, ``runs``, ``left``)."""
    found = entry(record, task).get(name)
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def new_entry() -> Dict[str, Any]:
    return {"decisions": [], "runs": [], "prs": [], "left": [], "warned": {"over": False, "double": False}}


def ensure_entry(project: Project, task: str) -> Dict[str, Any]:
    """``task``'s part of the record, to be changed in place; a new one is added when it has none."""
    found = entry(project.record, task) or new_entry()
    project.record["tasks"][task] = found
    return found


def decision_digest(project: str, task: str, decision: Dict[str, Any]) -> str:
    """What the home keeps of a decision; it covers the ids, so a copy under another task is none."""
    try:
        return home_state.digest_of({"project": project, "task": task, "decision": decision})
    except UnicodeEncodeError:  # a lone surrogate, which only a hand edit puts there
        return ""


def _verified(project: str, task: str, record: Dict[str, Any], digests: Sequence[str]) -> List[bool]:
    """Whether each decision of ``task`` is one of ``digests``, taken in the order they were recorded.

    Matched from the last one back: a gate repeated within a second of a
    write cut short leaves two equal decisions, and the later is the recorded one.
    """
    own = [decision_digest(project, task, item) for item in items(record, task, "decisions")]
    expected = [digest for digest in digests if digest in own]
    found = []
    for digest in reversed(own):
        matches = bool(expected) and digest == expected[-1]
        found.append(matches)
        if matches:
            expected.pop()
    return found[::-1]


def _edited(project: str, record: Dict[str, Any], digests: Sequence[str]) -> bool:
    """Whether a decision this home recorded was edited, moved or removed."""
    return sum(sum(_verified(project, task, record, digests)) for task in record["tasks"]) != len(digests)


def exists(place: Place, project: str) -> bool:
    """Whether ``project``'s folder is taken; :class:`ProjectError` when by something else than a 2.0 Project.

    An empty folder is free: a first save cut short leaves one. A link on
    the way is refused: every read and write of a Project asks this first.
    """
    _refuse_links(place, project)
    folder = place.folder(project)
    if not os.path.lexists(folder):
        return False
    if _read_record(place, project) is not None:
        return True
    if os.path.isdir(folder) and not os.listdir(folder):
        return False
    raise ProjectError(
        "%s is not a 2.0 Project (its %s is missing or not 2.0's); it was left as it is: use another id"
        % (folder, RECORD_FILE)
    )


_NOT_SAVED = (
    "%s is not the definition last saved (edited by hand, or a save was cut short): tasks are judged by the "
    "file as it is; `project save` records it"
)
#: ``project.json`` agrees with ``project.md``, and only this home does not.
_SAVED_ELSEWHERE = (
    "%s was saved under another 2.0 home, or edited by hand: tasks are judged by the file as it is; "
    "`project save` here takes it over"
)


def load(place: Place, store: home_state.Store, project: str, usable: bool = True) -> Project:
    """``project`` as recorded; :class:`ProjectError` when it is none, or a decision was edited.

    ``usable`` False lets a caller go on when ``project.md`` is missing or
    cannot be read: ``project save``, which is how that is repaired.
    """
    # The home first: a command that writes both between the two reads then
    # leaves a decision this home seems not to have, never one that seems edited.
    try:
        known = home_state.project_record(store, project)
    except home_state.HomeStateError as exc:
        raise ProjectError(str(exc)) from None
    if not exists(place, project):
        raise ProjectError("there is no project %s here" % project)
    path = place.record_path(project)
    sha = home_state.file_sha256(path)
    record = _read_record(place, project)
    if record is None:
        raise ProjectError("%s cannot be read" % path)
    if _edited(project, record, known.decisions):
        raise ProjectError(
            "%s was edited: a decision recorded under this 2.0 home was changed, moved or removed. "
            "Put the file back as it was; nothing is done with this project until then" % path
        )
    warnings: List[str] = []
    # Asked again: a command may have written both since the home was read.
    if known.sha256 and sha not in (known.sha256, home_state.project_record(store, project).sha256):
        warnings.append(
            "%s was changed by something other than this 2.0 home's commands: its runs, pull requests and "
            "leftover work are shown as the file has them" % path
        )
    text = ws.read_text_strict(place.definition_path(project))
    definition, problem = _definition(project, text)
    if definition is None and usable:
        raise ProjectError(
            "project %s has no usable %s: %s\nrun `project save` with its definition again"
            % (project, DEFINITION_FILE, problem)
        )
    # The home's word too, when it has one: a hand can write both files of the folder.
    written = records_mod.sha256_text(text or "")
    recorded = written == record.get("definition_sha256")
    here = known.definition in ("", written)
    if definition is not None and not (recorded and here):
        # Both asked again, as above: a save may have ended since they were read.
        recorded = written == (_read_record(place, project) or record).get("definition_sha256")
        here = home_state.project_record(store, project).definition in ("", written)
    saved = definition is not None and recorded and here
    unsaved = ""
    if definition is not None and not saved:
        unsaved = (_SAVED_ELSEWHERE if recorded else _NOT_SAVED) % place.definition_path(project)
        warnings.append(unsaved)
    return Project(
        place,
        project,
        definition,
        problem,
        record,
        list(known.decisions),
        warnings,
        saved,
        known.definition,
        unsaved,
        written,
    )


def _definition(project: str, text: Optional[str]) -> Tuple[Optional[project_file.Definition], str]:
    if not text:
        return None, "it cannot be read" if text is None else "it is missing or empty"
    try:
        definition = project_file.parse(text)
    except project_file.ProjectFileError as exc:
        return None, str(exc)
    problems = project_file.validate(definition)
    if definition.id != project:
        problems.append("its id is %s" % definition.id)
    return (None, "\n".join(problems)) if problems else (definition, "")


def add_decision(
    project: Project, store: home_state.Store, task: str, kind: str, note: str, **fields: Any
) -> Dict[str, Any]:
    """Append the human's decision on ``task``; kept once :func:`update` writes it."""
    decision = {
        "kind": kind,
        "confirmed_by": approval.CONFIRMED_BY,
        "note": note,
        "session_id": workflow_mod.session_id() or None,
        "at": ws.utcnow(),
        "gate_basis": approval.GATE_BASIS,
        "home_id": home_state.home_id(store),
        **fields,
    }
    found = ensure_entry(project, task)
    decisions = found.get("decisions")
    found["decisions"] = [*(decisions if isinstance(decisions, list) else []), decision]
    project.digests.append(decision_digest(project.id, task, decision))
    return decision


def write(project: Project, store: home_state.Store) -> None:
    """Write ``project.json``, then the home's record of it. The caller holds the lock."""
    seq = project.record.get("seq")
    project.record["seq"] = (seq if ws.is_int(seq) else 0) + 1
    path = project.place.record_path(project.id)
    # As ``ws.write_json`` writes, but with the temporary file named after the
    # record, so that a guarded run's walk can leave out this write alone
    # (:func:`is_record_file`).
    atomic_file.write(
        path,
        json.dumps(project.record, indent=2, ensure_ascii=False) + "\n",
        suffix=".part",
        replace=atomic_file.replace_with_retry,
        durable=os.name != "nt",
    )
    known = home_state.ProjectRecord(
        tuple(project.digests), home_state.file_sha256(path) or "", project.saved_sha
    )
    home_state.write_project_record(store, project.id, known)


_Result = TypeVar("_Result")


def update(
    place: Place, store: home_state.Store, project: str, change: Callable[[Project], _Result]
) -> _Result:
    """Load ``project`` under its lock, let ``change`` edit its record, and write it; what ``change`` gave.

    Nothing is written when ``change`` raises.
    """
    with locked(place, project):
        return update_held(place, store, project, change)


def update_held(
    place: Place, store: home_state.Store, project: str, change: Callable[[Project], _Result]
) -> _Result:
    """:func:`update` for a caller that holds the lock already: it cannot be taken twice."""
    found = load(place, store, project)
    result = change(found)
    write(found, store)
    return result


def create(place: Place, store: home_state.Store, project: str) -> Project:
    """A new, empty Project, not written yet. The caller holds the lock.

    Its folder is gone, empty or was never there (:func:`exists`), so a
    digest this home still holds is of a Project somebody deleted: every task
    starts unconfirmed. The home forgets those digests before
    ``project.json`` is there: a save cut short between the two would
    otherwise leave a Project whose decisions seem removed.
    """
    ws.ensure_ignore(place.container)
    os.makedirs(place.folder(project), exist_ok=True)
    home_state.write_project_record(store, project, home_state.ProjectRecord())
    record = {"schema": SCHEMA, "id": project, "seq": 0, "definition_sha256": "", "tasks": {}}
    return Project(place, project, None, "", record, [], [], False)


def restores(project: Project, text: str) -> bool:
    """Whether saving ``text`` only brings this home and ``project.md`` in line with ``project.json``.

    So it is when another home saved ``text``, or ``project.md`` was changed or lost since.
    """
    return not project.saved and records_mod.sha256_text(text) == project.record.get("definition_sha256")


def save_warnings(before: Project, text: str) -> List[str]:
    """What loading ``before`` found wrong, as it stands once ``text`` was saved over it."""
    found = [line for line in before.warnings if line != before.unsaved]
    if before.unsaved and before.file_sha != records_mod.sha256_text(text):
        found.append(
            "%s was not the definition last saved under this 2.0 home; this save replaced it"
            % before.place.definition_path(before.id)
        )
    return found


def save_definition(
    project: Project, store: home_state.Store, definition: project_file.Definition, text: str
) -> Project:
    """Write ``text``, checked already, as the definition; the Project with it. The caller holds the lock.

    ``project.json`` first: a first save cut short then leaves a folder that
    is a Project, which the same command run again completes. A task the
    definition drops keeps its part of the record when it holds anything.
    """
    tasks = project.record["tasks"]
    for task in definition.tasks:
        if not isinstance(tasks.get(task.id), dict):
            tasks[task.id] = new_entry()
    for task_id in [name for name, found in tasks.items() if definition.task(name) is None]:
        if tasks[task_id] == new_entry():
            del tasks[task_id]
    project = project._replace(saved_sha=records_mod.sha256_text(text))
    project.record["definition_sha256"] = project.saved_sha
    write(project, store)
    ws.write_text(project.place.definition_path(project.id), text)
    return project._replace(definition=definition, problem="", saved=True)


# --------------------------------------------------------------------------- states


def decisions(project: Project, task: str) -> List[Dict[str, Any]]:
    """``task``'s decisions this home recorded, oldest first."""
    found = items(project.record, task, "decisions")
    checked = _verified(project.id, task, project.record, project.digests)
    return [item for item, verified in zip(found, checked, strict=True) if verified]


def last_confirm(project: Project, task: str) -> Optional[Dict[str, Any]]:
    """The last ``confirm`` this home recorded of ``task``, whatever was decided after it; None for none."""
    found = [item for item in decisions(project, task) if item.get("kind") == CONFIRM]
    return found[-1] if found else None


def last_accept(project: Project, task: str) -> Optional[Dict[str, Any]]:
    """The last ``accept`` this home recorded of ``task``; None while it is not accepted."""
    found = [item for item in decisions(project, task) if item.get("kind") == ACCEPT]
    return found[-1] if found else None


def ended(project: Project, entry: Dict[str, str]) -> bool:
    """Whether the worktree registry's ``entry`` is stale: its task is accepted or rejected, or its run was.

    A reject names the workflow it ended, which confirming the task again does not bring back.
    """
    given = decisions(project, entry["task"])
    rejects = [item for item in given if item.get("kind") == REJECT]
    if rejects and (given[-1] is rejects[-1] or entry["workflow"] in [r.get("workflow") for r in rejects]):
        return True
    return last_accept(project, entry["task"]) is not None


def _unverified(project: Project, store: Optional[home_state.Store], task: str) -> str:
    """What to say of ``task``'s last decision when this home did not record it."""
    found = items(project.record, task, "decisions")
    if not found or _verified(project.id, task, project.record, project.digests)[-1]:
        return ""
    kind = plain(str(found[-1].get("kind")))
    here = store is not None and found[-1].get("home_id") == home_state.home_id(store)
    where = "a write cut short, or an edit" if here else "another 2.0 home"
    return (
        "a %s decision is not verified by this 2.0 home (%s) and counts for nothing here: use the home that "
        "recorded it, or have the human give it again" % (kind, where)
    )


def _open_run(project: Project, task: str, ended: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """``task``'s latest run, unless the reject decision ``ended`` ended it.

    The decision names the workflow it ended; one that names none is told by
    the time, which has whole seconds only.
    """
    runs = items(project.record, task, "runs")
    if not runs:
        return None
    if ended is not None and "workflow" in ended:
        return None if runs[-1].get("workflow") == ended["workflow"] else runs[-1]
    if ended is not None:
        began, closed = ws.epoch_of(runs[-1].get("started_at")), ws.epoch_of(ended.get("at"))
        if began is None or closed is None or began <= closed:
            return None
    return runs[-1]


def started(project: Project, task: str) -> bool:
    """Whether ``task`` runs or was accepted, asked of the records alone: no definition is needed."""
    given = decisions(project, task)
    if any(item.get("kind") == ACCEPT for item in given):
        return True
    rejects = [item for item in given if item.get("kind") == REJECT]
    return _open_run(project, task, rejects[-1] if rejects else None) is not None


def may_look_at(place: Place, path: str) -> bool:
    """Whether ``path``, out of a file a role or a hand can write, may be looked at, by its text alone.

    Absolute, and on Windows on a drive or on the main checkout's own share
    (a checkout under ``\\\\wsl.localhost\\...``): asking whether a file is
    there on any other share would sign the user in to its host.
    """
    if not os.path.isabs(path):
        return False
    if os.name != "nt":
        return True
    drive = os.path.normcase(os.path.splitdrive(path)[0])
    if re.fullmatch("[a-z]:", drive):
        return True
    return bool(drive) and drive == os.path.normcase(os.path.splitdrive(place.root)[0])


def run_workspace(place: Place, run: Dict[str, Any]) -> Optional[ws.Workspace]:
    """The workspace of ``run`` while its worktree is there and is one of this repository's.

    ``project.json`` can be edited by hand, so a path in it that leads into
    another repository is not followed. The order is the point: what the
    paths say, then whose ``root`` is, and only then the workspace.
    """
    root, container, workflow = run.get("root"), run.get("container"), run.get("workflow")
    if not isinstance(root, str) or not isinstance(container, str) or not isinstance(workflow, str):
        return None
    if not may_look_at(place, root) or not may_look_at(place, container):
        return None
    try:
        found = ws.Workspace(root, container, workflow_mod.normalise(workflow))
        # What the ``.git`` file in ``root`` names is no more to be believed than ``root``.
        own = home_state.repo_id(root, lambda path: may_look_at(place, path))
        if own != home_state.repo_id_of(place.common) or not os.path.isdir(found.dir):
            return None
    except (workflow_mod.WorkflowError, home_state.HomeStateError, ValueError):
        return None
    return found


def run_workspaces(place: Place) -> List[ws.Workspace]:
    """The workspace of every run the Projects of ``place`` have on record, while its worktree is there."""
    found: Dict[str, ws.Workspace] = {}
    for name in names(place):
        record = _read_record(place, name) or {"tasks": {}}
        for task in record["tasks"]:
            for run in items(record, task, "runs"):
                workspace = run_workspace(place, run)
                if workspace is not None:
                    found.setdefault(os.path.normcase(os.path.realpath(workspace.dir)), workspace)
    return list(found.values())


def unreadable(place: Place) -> List[str]:
    """The ``project.json`` files here that cannot be read, whose runs nobody can list."""
    try:
        found = sorted(os.listdir(place.directory))
    except OSError:
        return []
    paths = [place.record_path(name) for name in found if not project_file.id_problem(name, "project")]
    return [p for p in paths if os.path.lexists(p) and not isinstance(ws.read_json(p, None), dict)]


def note_commits(place: Place, run: Dict[str, Any]) -> None:
    """Keep in ``run``, which ended, whether it committed anything: ``committed``, absent when unknown.

    False only while its worktree is there to say so. A branch ref alone can
    say True and not False: the commits may be on another one. True stays, and
    a False from before does while the worktree, or else the branch, is as it was.
    """
    started, branch = run.get("base_sha"), run.get("branch")
    if not ws.is_tree_id(started) or run.get("committed") is True:
        return
    workspace = run_workspace(place, run)
    asked = [(workspace.root, "HEAD")] if workspace is not None else []
    if isinstance(branch, str) and branch:
        asked.append((place.root, "refs/heads/%s" % branch))
    heads = []
    for root, ref in asked:
        code, out, _ = ws.git(["rev-parse", "--verify", "--quiet", "%s^{commit}" % ref], root)
        heads.append(out.strip() if code == 0 else None)
    if any(head is not None and head != started for head in heads):
        run["committed"] = True
    elif workspace is not None and heads[0] == started:
        run["committed"] = False
    elif workspace is not None or started not in heads:
        run.pop("committed", None)  # nothing left bears out a False from before


def own_task(workspace: ws.Workspace, store: Optional[home_state.Store]) -> Optional[Tuple[str, str]]:
    """The Project and the task ``workspace``'s workflow is the own one of; None for any other workflow.

    The registry says so while the task runs, and ``task.json`` once the
    entry is gone. A follow-up is none: it ends with plain ``accept``. Cheap
    for a workflow of no Project: two small files are read, and no git runs.
    """
    entry = home_state.worktree(store, workspace.root) if store is not None else None
    if entry is not None and entry["workflow"] == workspace.workflow:
        return entry["project"], entry["task"]
    name, link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
    if link.get("kind") != workflow_mod.TASK_INITIAL:
        return None
    if not project_file.is_workflow_of(name, workspace.workflow):
        return None
    try:
        project, task = project_file.split_task_name(name)
        return (project, task) if is_project(locate(workspace.root), project) else None
    except (project_file.ProjectFileError, ProjectError):
        return None


#: What ``metrics.runs_of`` reads of a run-end event, and of each reviewer in it.
_EVENT_FIELDS = ("stage", "at", "invoked")


def _priced(item: Dict[str, Any]) -> Dict[str, Any]:
    usage = item.get("usage")
    cost = usage.get("cost_usd") if isinstance(usage, dict) else None
    return {"invoked": item.get("invoked"), "usage": {"cost_usd": cost}}


def costs_of(state: Any) -> Dict[str, Any]:
    """What a workflow's cost is read from in its ``state.json``: the events that ended a run, the ledger.

    Also what makes a ``runs[].snapshot``, which a hand can edit, safe to
    read: whatever has another shape is left out.
    """
    state = state if isinstance(state, dict) else {}
    events = state.get("events")
    kept = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("stage") not in pipeline.RUN_EVENTS:
            continue
        found = {**{name: event.get(name) for name in _EVENT_FIELDS}, "usage": _priced(event)["usage"]}
        reviewers = event.get("reviewers")
        if isinstance(reviewers, list):
            found["reviewers"] = [_priced(run) for run in reviewers if isinstance(run, dict)]
        kept.append(found)
    ledger = state.get("ledger")
    return {"events": kept, "ledger": ledger if isinstance(ledger, dict) else {}}


def snapshot(workspace: ws.Workspace) -> Dict[str, Any]:
    """What ``runs[]`` keeps of a workflow, for when its worktree is gone."""
    state = workspace.read_state()
    _task, link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
    return {**costs_of(state), "acceptance": state.get(acceptance_mod.STAGE), "link": link}


def _proposes_accept(place: Place, run: Dict[str, Any]) -> bool:
    """Whether ``run``'s workflow waits for the human: its ``next.json`` proposes ``task accept``."""
    workspace = run_workspace(place, run)
    if workspace is None:
        return False
    data = ws.read_json(workspace.next_path, {})
    allowed = data.get("allowed") if isinstance(data, dict) else None
    if not isinstance(allowed, list):
        return False
    return any(isinstance(item, dict) and item.get("command") == TASK_ACCEPT for item in allowed)


def derive_state(project: Project, task_id: str, store: Optional[home_state.Store] = None) -> TaskState:
    """The state of ``task_id`` from what this home verified; an unverified decision changes none.

    ``store`` only tells the message on an unverified decision whose home it was.
    """
    definition = project.definition
    task = definition.task(task_id) if definition is not None else None
    if definition is None or task is None:
        raise ProjectError("project %s has no task %s" % (project.id, plain(task_id)))
    given = decisions(project, task_id)
    unverified = _unverified(project, store, task_id)
    accepts = [item for item in given if item.get("kind") == ACCEPT]
    if accepts:
        return TaskState(ACCEPTED, decision=accepts[-1], unverified=unverified)
    rejects = [item for item in given if item.get("kind") == REJECT]
    latest = given[-1] if given else None
    run = _open_run(project, task_id, rejects[-1] if rejects else None)
    if run is not None:
        state = AWAITING if _proposes_accept(project.place, run) else RUNNING
        return TaskState(state, decision=latest, unverified=unverified)
    if latest is None:
        return TaskState(DRAFT, "not confirmed", unverified=unverified)
    if latest.get("kind") == REJECT:
        return TaskState(REJECTED, decision=latest, unverified=unverified)
    changed = []
    if latest.get("content_sha256") != project_file.content_sha(definition, task):
        changed.append("its definition")
    if latest.get("max_parallel") != definition.max_parallel:
        changed.append("max_parallel")
    if changed:
        reason = "%s changed since it was confirmed" % " and ".join(changed)
        return TaskState(DRAFT, reason, decision=latest, unverified=unverified)
    waiting = tuple(
        needed
        for needed in task.depends_on
        if not any(item.get("kind") == ACCEPT for item in decisions(project, needed))
    )
    if waiting:
        reason = "waits for %s" % ", ".join(project_file.task_name(project.id, name) for name in waiting)
        return TaskState(CONFIRMED, reason, waiting, latest, unverified)
    return TaskState(READY, decision=latest, unverified=unverified)


def states(project: Project, store: Optional[home_state.Store] = None) -> Dict[str, TaskState]:
    """Every task of the definition with its state, in the definition's order."""
    if project.definition is None:
        return {}
    return {task.id: derive_state(project, task.id, store) for task in project.definition.tasks}
