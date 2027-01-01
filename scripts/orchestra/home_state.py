"""The state 2.0 keeps outside the repository, in the user's 2.0 home.

A role run, and the code ``test`` runs, can write anything in the repository
-- ``state.json``, ``cast.json``, the plan. So what a stage must be able to
trust after such a run cannot live there: the digests ``start`` took of the
cast and the frozen test commands, the digests of the human gates, a scope
stop, and the markers of the runs still live. They live here, under
``DEV_ORCHESTRA2_HOME`` (``config_paths.global_config_dir``), and this module
is the one owner of that state:

==========================  ============================================
``workflows/<wf>.json``     the cast and test-command digests; ``<wf>.cast.lock``
                            beside it is held while a cast is written or replaced
``gates/<wf>.json``         the digests of the gate records in ``state.json``
``stop.json``               the recorded scope stop
``live/<pid>.json``         live-run markers
``batches/<batch>/``        a unit batch's lock, stop flag and outcomes
``tasks/<hash>.json``       a task's ``merged`` finding (``metrics``)
``drive/<wf>/``             ``drive``'s lock, heartbeat, status and log
``ranges/<sha12>.json``     the inert worktree a range review is running in
``projects/<hash>.json``    a Project's decision digests, and the sha of its record
``worktrees/<hash>.json``   the Project task a worktree is running
``config-log.jsonl``        what ``config set`` changed, and the human's words for it
==========================  ============================================

all under ``repos/<repo_id>/``, where ``repo_id`` is derived from git's
common directory, so the main tree and every linked worktree of one
repository share a store. Beside ``repos/``, ``config-set.lock`` is the one
lock every ``config set`` holds, whichever file it changes. A home that lies
inside the workspace, a writable root or the main tree is refused, by the
check the clearance records use (``verified.record_outside``): a role could
write it there.

A workflow is run under one home. Native Windows and WSL are two homes, and
a workflow started under one has no digest under the other, which
``cast.load`` names rather than guessing.

The live-run marker is what a human gate checks: a gate command is refused
while any stage that launches a role or runs role-written code is live. A
marker is live when its pid is alive and ``process_started``
still gives the token it was written with; where that token cannot be read
(macOS), an alive pid counts as live -- failing closed, at the cost of an
occasional false refusal when a pid is reused. Dead markers are removed when a
run takes its own (``prune_dead_markers``); a reader of the markers removes
nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import config_paths, execution_tree, stop_kinds, verified
from . import workspace as ws
from .providers.base import writable_roots

SCHEMA = 1

#: The stop ``stages_build.fix`` records when a rollback could not restore every
#: file (``stop_kinds``, the leaf that owns the stop vocabulary).
PARTIAL_APPLY = stop_kinds.PARTIAL_APPLY

#: The kinds a scope stop records (``stop_kinds.STOP_KINDS``).
STOP_KINDS: Tuple[str, ...] = stop_kinds.STOP_KINDS

#: Kinds an earlier version recorded, which ``read_stop`` and ``status`` still
#: read and :func:`record_stop` does not write.
LEGACY_STOP_KINDS: Tuple[str, ...] = ("denied",)

#: The workflow record's key for the digest of ``execution/instructions.json``.
INSTRUCTIONS_KEY = "instructions"

#: The workflow record's key for the commit its change starts from (:func:`record_review_base`).
REVIEW_BASE_KEY = "review_base"

#: The workflow record's key for the digest of a cast being replaced (:func:`begin_cast_change`).
CAST_PENDING_KEY = "cast_pending"

#: Why a home inside the repository is refused.
HOME_INSIDE = (
    "the 2.0 home (%s) is inside the workspace or a directory a role may write; point %s at a "
    "directory outside the checkout" % ("%s", config_paths.HOME_ENV)
)


class HomeStateError(RuntimeError):
    """A refusal about the home or its records; the CLI exits 2 with its text."""


def home_dir() -> str:
    """The 2.0 home: ``DEV_ORCHESTRA2_HOME``, else the user's config directory."""
    return config_paths.global_config_dir()


def common_dir(root: str, may_open: Optional[Callable[[str], bool]] = None) -> str:
    """git's common directory for ``root``, absolute; ``HomeStateError`` outside a repository.

    Read from the filesystem, as git itself finds it -- the nearest ``.git``
    up from ``root``: a directory is the common directory, and a linked
    worktree's ``gitdir:`` file names its own git dir, whose ``commondir``
    names the shared one -- and never by running git: a recorded scope stop
    is read through the store, and that check makes no git call.

    ``may_open`` is for a ``root`` nobody vouches for: it is asked of each
    directory a file names, before anything there is opened, and one it says
    no to is a ``HomeStateError``.
    """
    current = os.path.abspath(root)
    while not os.path.lexists(os.path.join(current, ".git")):
        parent = os.path.dirname(current)
        if parent == current:
            raise HomeStateError("%s is not inside a git repository" % root)
        current = parent
    marker = os.path.join(current, ".git")
    if os.path.isdir(marker):
        return marker
    git_dir = _pointed_git_dir(marker, may_open)
    try:
        with open(os.path.join(git_dir, "commondir"), encoding="utf-8", errors="surrogateescape") as handle:
            shared = handle.readline().strip()
    except OSError:
        return git_dir  # a submodule's git dir, or a worktree git dir without one: its own
    return _named_dir(git_dir, shared, os.path.join(git_dir, "commondir"), may_open)


def main_checkout(root: str) -> Optional[str]:
    """The main checkout ``root`` is a linked worktree of; None unless git's pointers say so both ways.

    ``root``'s ``.git`` file is no proof of belonging: anyone can write one
    that names a trusted repository. So its git dir must lie directly under
    the common directory's ``worktrees/``, where only that repository's owner
    writes, and the ``gitdir`` file there must point back to ``root``. A
    relative path in it, as ``worktree.useRelativePaths`` writes, is read
    from the git dir. A ``.git`` that is a link is refused: resolved, it would
    be the worktree it was linked to. None too for a main checkout, a
    submodule, and a worktree of a repository whose git dir is not a ``.git``.
    """
    marker = os.path.join(root, ".git")
    if os.path.islink(marker) or not os.path.isfile(marker):
        return None
    try:
        git_dir = os.path.realpath(_pointed_git_dir(marker, None))
        common = os.path.realpath(common_dir(root))
        with open(os.path.join(git_dir, "gitdir"), encoding="utf-8", errors="surrogateescape") as handle:
            back = os.path.normpath(os.path.join(git_dir, handle.readline().strip()))
        agree = (
            os.path.normcase(os.path.basename(common)) == ".git"
            and _same_dir(os.path.dirname(git_dir), os.path.join(common, "worktrees"))
            and os.path.normcase(os.path.basename(back)) == ".git"
            and _same_dir(os.path.dirname(back), root)
        )
    except (HomeStateError, OSError, ValueError):  # ValueError: a path with a NUL in it
        return None
    return os.path.dirname(common) if agree else None


def _same_dir(one: str, other: str) -> bool:
    return os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))


def _pointed_git_dir(marker: str, may_open: Optional[Callable[[str], bool]]) -> str:
    """The git dir the ``gitdir:`` file ``marker`` names; ``HomeStateError`` when it is no such file."""
    try:
        with open(marker, encoding="utf-8", errors="surrogateescape") as handle:
            first = handle.readline().strip()
    except OSError as exc:
        raise HomeStateError("%s cannot be read: %s" % (marker, exc)) from exc
    if not first.startswith("gitdir:"):
        raise HomeStateError("%s is neither a git directory nor a gitdir file" % marker)
    return _named_dir(os.path.dirname(marker), first[len("gitdir:") :].strip(), marker, may_open)


def _named_dir(base: str, name: str, file: str, may_open: Optional[Callable[[str], bool]]) -> str:
    """The directory ``file`` names as ``name``, seen from ``base``; refused when ``may_open`` says no."""
    found = os.path.normpath(os.path.join(base, name))
    if may_open is not None and not may_open(found):
        raise HomeStateError("%s names %s, which is not opened" % (file, found))
    return found


def repo_id_of(common: str) -> str:
    """The store name of a repository whose common directory is ``common``."""
    key = os.path.normcase(os.path.realpath(common))
    return hashlib.sha256(key.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def repo_id(root: str, may_open: Optional[Callable[[str], bool]] = None) -> str:
    """``sha256(normcase(realpath(git common dir)))[:16]``: one id per repository, worktrees included.

    ``may_open`` is :func:`common_dir`'s.
    """
    return repo_id_of(common_dir(root, may_open))


class Store(NamedTuple):
    """One repository's records in one home."""

    home: str
    repo_id: str

    @property
    def base(self) -> str:
        return os.path.join(self.home, "repos", self.repo_id)

    def workflow_path(self, workflow: str) -> str:
        return os.path.join(self.base, "workflows", "%s.json" % _safe(workflow))

    def cast_lock_path(self, workflow: str) -> str:
        """What ``cast.write`` and ``cast.replace`` lock (``ws.owned_lock`` adds ``.lock``)."""
        return os.path.join(self.base, "workflows", "%s.cast" % _safe(workflow))

    def gate_path(self, workflow: str) -> str:
        return os.path.join(self.base, "gates", "%s.json" % _safe(workflow))

    @property
    def stop_path(self) -> str:
        return os.path.join(self.base, "stop.json")

    @property
    def config_log_path(self) -> str:
        return os.path.join(self.base, "config-log.jsonl")

    @property
    def live_dir(self) -> str:
        return os.path.join(self.base, "live")

    def batch_dir(self, batch: str) -> str:
        return os.path.join(self.base, "batches", _safe(batch))

    def drive_dir(self, workflow: str) -> str:
        """Where ``drive`` keeps its lock, heartbeat, status and log for ``workflow``."""
        return os.path.join(self.base, "drive", _safe(workflow))

    def task_path(self, task: str) -> str:
        """The sticky ``merged`` cache of ``task``, named by a hash so no task id is a path step."""
        name = hashlib.sha256(str(task).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
        return os.path.join(self.base, "tasks", "%s.json" % name)

    def project_path(self, project: str) -> str:
        """The record of the Project ``project``, named by a hash as a task's is."""
        name = hashlib.sha256(str(project).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
        return os.path.join(self.base, "projects", "%s.json" % name)

    def worktree_path(self, root: str) -> str:
        """The registry entry of the worktree at ``root``, the same however its path is written."""
        key = os.path.normcase(os.path.realpath(root))
        name = hashlib.sha256(key.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
        return os.path.join(self.base, "worktrees", "%s.json" % name)


def _safe(name: str) -> str:
    """``name`` as one path step: a workflow id or a batch id, never a path."""
    text = str(name or "")
    if not text or text in (".", "..") or any(sep in text for sep in ("/", "\\", "\0", ":")):
        raise HomeStateError("%r cannot name a record in the 2.0 home" % name)
    return text


def inside_refusal(home: str, cwd: str, extra_roots: Sequence[str] = ()) -> str:
    """Why ``home`` may not hold records for a run in ``cwd``; "" when it may.

    Refused when it resolves into ``cwd``, a root a writing role may write
    there (``providers.base.writable_roots``), or any of ``extra_roots``
    (the main tree, for a run in a linked worktree).
    """
    roots = [*writable_roots(cwd), *extra_roots]
    if verified.record_outside(home, cwd, roots):
        return ""
    return HOME_INSIDE % home


def open_store(root: str, home: Optional[str] = None) -> Store:
    """The store of the repository at ``root`` in ``home`` (the 2.0 home by default).

    ``HomeStateError`` outside a git repository, or for a home inside the
    workspace, a writable root, or the main tree of a linked worktree.
    """
    common = common_dir(root)
    found = home_dir() if home is None else os.path.abspath(home)
    main_tree = [os.path.dirname(common)] if os.path.basename(common) == ".git" else []
    refusal = inside_refusal(found, root, main_tree)
    if refusal:
        raise HomeStateError(refusal)
    return Store(found, repo_id_of(common))


# --------------------------------------------------------------------------- digests


def file_sha256(path: str) -> Optional[str]:
    """sha256 of the file's bytes, or None when it cannot be read."""
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def digest_of(value: Any) -> str:
    """sha256 of ``value`` as canonical JSON: what a gate record is pinned by."""
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path: str) -> Optional[Dict[str, Any]]:
    data = ws.read_json(path, None)
    return data if isinstance(data, dict) else None


def record_workflow(store: Store, workflow: str, files: Dict[str, str]) -> Dict[str, Any]:
    """Record the sha256 of each file ``start`` wrote (name -> digest), once.

    ``HomeStateError`` when the workflow already has a record in this home:
    ``start`` runs once per workflow.
    """
    path = store.workflow_path(workflow)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {"schema": SCHEMA, "workflow": workflow, "recorded_at": ws.utcnow(), "files": dict(files)}
    with ws.file_lock(path):
        if os.path.lexists(path):
            raise HomeStateError("workflow %s already has a record in the 2.0 home" % workflow)
        ws.write_json(path, entry)
    return entry


def workflow_digests(store: Store, workflow: str) -> Optional[Dict[str, str]]:
    """The digests ``start`` recorded for ``workflow``, or None when this home has none."""
    data = _read(store.workflow_path(workflow))
    files = data.get("files") if data else None
    if not isinstance(files, dict):
        return None
    return {str(name): str(digest) for name, digest in files.items()}


def cast_digests(store: Store, workflow: str, name: str) -> Optional[Tuple[str, ...]]:
    """The digests the cast file ``name`` may have: the recorded one, then a pending one when there is one.

    A pending digest is a ``cast.replace`` under way, or one cut short: the
    file is then the old content or the new, never anything else. None when
    this home has no digest for the file.
    """
    data = _read(store.workflow_path(workflow))
    files = data.get("files") if data else None
    if data is None or not isinstance(files, dict) or name not in files:
        return None
    pending = data.get(CAST_PENDING_KEY)
    recorded = str(files[name])
    return (recorded, pending) if isinstance(pending, str) and pending else (recorded,)


def begin_cast_change(store: Store, workflow: str, digest: str) -> None:
    """Record ``digest`` as the cast's pending one, before the file is replaced (``cast.replace``).

    Called with the cast lock held. ``HomeStateError`` when the workflow has
    no record here.
    """
    path = store.workflow_path(workflow)
    with ws.file_lock(path):
        data = _read(path)
        if data is None:
            raise HomeStateError("workflow %s has no record in the 2.0 home" % workflow)
        data[CAST_PENDING_KEY] = digest
        ws.write_json(path, data)


def promote_cast(store: Store, workflow: str, name: str, digest: str) -> None:
    """Make the pending ``digest`` the recorded one of the cast file ``name``: the file now holds it.

    Called with the cast lock held. ``HomeStateError`` when ``digest`` is not
    the pending one.
    """
    path = store.workflow_path(workflow)
    with ws.file_lock(path):
        data = _read(path)
        files = data.get("files") if data else None
        if data is None or not isinstance(files, dict) or data.get(CAST_PENDING_KEY) != digest:
            raise HomeStateError("workflow %s has no such pending cast in the 2.0 home" % workflow)
        files[name] = digest
        del data[CAST_PENDING_KEY]
        ws.write_json(path, data)


def record_instructions(store: Store, workflow: str, digest: str) -> None:
    """Add the digest of ``execution/instructions.json`` to the workflow's record, once.

    ``start`` calls it after :func:`record_workflow`. ``HomeStateError`` when
    the workflow has no record here, or already has an instructions digest.
    """
    path = store.workflow_path(workflow)
    with ws.file_lock(path):
        data = _read(path)
        if data is None:
            raise HomeStateError("workflow %s has no record in the 2.0 home" % workflow)
        if data.get(INSTRUCTIONS_KEY) is not None:
            raise HomeStateError("workflow %s already has its instructions recorded" % workflow)
        data[INSTRUCTIONS_KEY] = digest
        ws.write_json(path, data)


def instructions_digest(store: Store, workflow: str) -> Optional[str]:
    """The digest ``start`` recorded for ``instructions.json``; None when it recorded none."""
    data = _read(store.workflow_path(workflow))
    found = data.get(INSTRUCTIONS_KEY) if data else None
    return found if isinstance(found, str) and found else None


def record_review_base(store: Store, workflow: str, commit: str) -> None:
    """Add the commit ``HEAD`` was at on ``start`` ("" for none yet) to the workflow's record, once.

    The code review takes the change from it, so no role may move it.
    ``HomeStateError`` when the workflow has no record here, or already has a base.
    """
    path = store.workflow_path(workflow)
    with ws.file_lock(path):
        data = _read(path)
        if data is None:
            raise HomeStateError("workflow %s has no record in the 2.0 home" % workflow)
        if data.get(REVIEW_BASE_KEY) is not None:
            raise HomeStateError("workflow %s already has its review base recorded" % workflow)
        data[REVIEW_BASE_KEY] = commit
        ws.write_json(path, data)


def review_base(store: Store, workflow: str) -> Optional[str]:
    """The commit ``start`` recorded, "" when there was none yet; None when it recorded nothing."""
    data = _read(store.workflow_path(workflow))
    found = data.get(REVIEW_BASE_KEY) if data else None
    return found if found == "" or ws.is_tree_id(found) else None


def record_gate(store: Store, workflow: str, name: str, value: Any) -> str:
    """Pin the gate record ``name`` (``design_approval``, ``workflow_acceptance``, a test event).

    Pinned by the record's handler under the state lock, *before* the record
    is written (see ``approval.record``'s ``pin``): a write cut short then
    leaves a pin with no record, which the later stages refuse, never a
    record no pin vouches for. The gate command that writes the record must
    have a ``stage_gate.REWRITES`` entry, so that running it again repairs
    that state instead of being refused for it. Returns the digest.
    """
    path = store.gate_path(workflow)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    digest = digest_of(value)
    with ws.file_lock(path):
        data = _read(path) or {"schema": SCHEMA, "workflow": workflow, "gates": {}}
        found = data.get("gates")
        gates: Dict[str, Any] = found if isinstance(found, dict) else {}
        gates[name] = digest
        data["gates"] = gates
        ws.write_json(path, data)
    return digest


def clear_gate(store: Store, workflow: str, name: str) -> None:
    """Drop the pin of the gate record ``name``, for the handler that removes the record itself."""
    path = store.gate_path(workflow)
    if not os.path.lexists(path):
        return
    with ws.file_lock(path):
        data = _read(path)
        gates = data.get("gates") if data else None
        if data is not None and isinstance(gates, dict) and gates.pop(name, None) is not None:
            ws.write_json(path, data)


def gate_digests(store: Store, workflow: str) -> Dict[str, str]:
    """Every gate digest recorded for ``workflow``; ``{}`` when none is."""
    data = _read(store.gate_path(workflow))
    gates = data.get("gates") if data else None
    return {str(k): str(v) for k, v in gates.items()} if isinstance(gates, dict) else {}


def gate_problem(store: Store, workflow: str, name: str, value: Any) -> str:
    """Why the gate record ``name`` as ``state.json`` holds it (``value``) is not trusted; "" when it is.

    A record with no digest in the home, or one whose digest differs, was
    written or changed by something other than its handler.
    """
    recorded = gate_digests(store, workflow).get(name)
    if value is None and recorded is None:
        return ""
    if recorded is None:
        return "gate record edited: %s is in state.json but not in the 2.0 home" % name
    if value is None:
        return "gate record edited: %s was removed from state.json" % name
    if digest_of(value) != recorded:
        return "gate record edited: %s in state.json differs from the digest in the 2.0 home" % name
    return ""


# --------------------------------------------------------------------------- settings


def config_lock_path(store: Store) -> str:
    """What every ``config set`` locks (``ws.owned_lock`` adds ``.lock``), whichever file it changes.

    One lock for both files, as a write of one is checked with the other. In
    the home and not under ``repos/<repo_id>``: every repository shares the
    global file.
    """
    return os.path.join(store.home, "config-set")


def record_config_change(store: Store, entry: Dict[str, Any]) -> None:
    """Append one change of a configuration file, already redacted, to ``config-log.jsonl``.

    ``config set`` calls it before it replaces the file, so no change goes
    unrecorded. ``OSError`` when it cannot be written.
    """
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    with ws.file_lock(store.config_log_path):
        ws.append_jsonl(store.config_log_path, line)


# --------------------------------------------------------------------------- projects


def home_id(store: Store) -> str:
    """A short name of this home for a record in the repository, without its path."""
    key = os.path.normcase(os.path.realpath(store.home))
    return hashlib.sha256(key.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]


class ProjectRecord(NamedTuple):
    """What this home holds of one Project."""

    #: The digest of each decision recorded under this home, in order.
    decisions: Tuple[str, ...] = ()
    #: sha256 of ``project.json`` as the CLI last wrote it; "" when this home wrote none.
    sha256: str = ""
    #: sha256 of the definition last saved under this home; "" when none was.
    definition: str = ""


def project_record(store: Store, project: str) -> ProjectRecord:
    """The record of ``project``; an empty one when this home has none.

    ``HomeStateError`` for one that is there but cannot be read: taking it as
    empty would turn an edited decision into one this home never saw.
    """
    path = store.project_path(project)
    if not os.path.lexists(path):
        return ProjectRecord()
    data = _read(path)
    decisions = data.get("decisions") if data else None
    sha = data.get("sha256") if data else None
    definition = data.get("definition") if data else None
    if not isinstance(decisions, list) or not isinstance(sha, str) or not isinstance(definition, str):
        raise HomeStateError("%s, the 2.0 home's record of project %s, cannot be read" % (path, project))
    return ProjectRecord(tuple(str(digest) for digest in decisions), sha, definition)


def write_project_record(store: Store, project: str, record: ProjectRecord) -> None:
    """Replace the record of ``project``; the caller holds the Project's lock."""
    path = store.project_path(project)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {
        "schema": SCHEMA,
        "project": project,
        "decisions": list(record.decisions),
        "sha256": record.sha256,
        "definition": record.definition,
    }
    ws.write_json(path, data)


#: What a registry entry says of its worktree.
WORKTREE_FIELDS = ("root", "project", "task", "workflow", "branch")


def add_worktree(store: Store, root: str, project: str, task: str, workflow: str, branch: str) -> None:
    """Register the worktree at ``root`` as running ``task``; an entry it already has is replaced."""
    path = store.worktree_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {
        "schema": SCHEMA,
        "root": os.path.realpath(root),
        "project": project,
        "task": task,
        "workflow": workflow,
        "branch": branch,
    }
    with ws.file_lock(path):
        ws.write_json(path, entry)


def _worktree_entry(store: Store, path: str) -> Optional[Dict[str, str]]:
    """The entry at ``path``, or None when a field is missing or the root is not the one it is named for."""
    data = _read(path) or {}
    entry = {name: data.get(name) for name in WORKTREE_FIELDS}
    if not all(isinstance(value, str) for value in entry.values()) or not entry["root"]:
        return None
    if os.path.normcase(store.worktree_path(str(entry["root"]))) != os.path.normcase(path):
        return None
    return {name: str(value) for name, value in entry.items()}


def worktree(store: Store, root: str) -> Optional[Dict[str, str]]:
    """The registry entry of the worktree at ``root``, or None."""
    return _worktree_entry(store, store.worktree_path(root))


def worktrees(store: Store) -> List[Dict[str, str]]:
    """Every registry entry, by file name; one that cannot be read is left out."""
    directory = os.path.join(store.base, "worktrees")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    paths = [os.path.join(directory, name) for name in names if name.endswith(".json")]
    found = [_worktree_entry(store, path) for path in paths]
    return [entry for entry in found if entry is not None]


def has_worktree_files(store: Store) -> Optional[bool]:
    """Whether the registry has any entry, readable or not; None when its directory cannot be listed."""
    try:
        return any(name.endswith(".json") for name in os.listdir(os.path.join(store.base, "worktrees")))
    except FileNotFoundError:
        return False
    except OSError:
        return None


def unreadable_worktree(store: Store, root: str) -> bool:
    """Whether the worktree at ``root`` may have a registry entry that cannot be read.

    ``root`` is resolved, so a caller vouches for it first.
    """
    if worktree(store, root) is not None:
        return False
    return has_worktree_files(store) is None or os.path.lexists(store.worktree_path(root))


def set_worktree_branch(store: Store, root: str, branch: str) -> bool:
    """Change the branch of an existing entry; False when the worktree has none (none is added)."""
    path = store.worktree_path(root)
    if not os.path.lexists(path):
        return False
    with ws.file_lock(path):
        data = _read(path)
        if data is None:
            return False
        if data.get("branch") != branch:
            data["branch"] = branch
            ws.write_json(path, data)
    return True


def remove_worktree(store: Store, root: str) -> bool:
    """Remove the entry of the worktree at ``root``; whether there was one."""
    path = store.worktree_path(root)
    if not os.path.lexists(path):
        return False
    with ws.file_lock(path):
        try:
            os.remove(path)
        except FileNotFoundError:
            return False
    return True


# --------------------------------------------------------------------------- scope stops


def record_stop(store: Store, kind: str, workflow: str, detail: Any) -> Dict[str, Any]:
    """Write the scope stop; the first one stays, a later one is added to it.

    The same stop (workflow, kind and detail) again adds nothing: a batch's is
    recorded by the unit that found it and by the coordinator.

    ``ValueError`` for a kind not in :data:`STOP_KINDS`, a legacy kind
    (:data:`LEGACY_STOP_KINDS`) included: one recorded earlier is still read.
    """
    if kind in LEGACY_STOP_KINDS:
        raise ValueError("stop kind %r is read from older records, no longer recorded" % kind)
    if kind not in STOP_KINDS:
        raise ValueError("unknown stop kind %r" % kind)
    os.makedirs(store.base, exist_ok=True)
    entry = {"kind": kind, "workflow": workflow, "detail": detail, "at": ws.utcnow(), "pid": os.getpid()}
    with ws.file_lock(store.stop_path):
        existing = _read(store.stop_path)
        if existing is not None:
            found = existing.get("later")
            later: List[Any] = found if isinstance(found, list) else []
            if any(_same_stop(entry, known) for known in [existing, *later]):
                return existing
            existing["later"] = [*later, entry]
            entry = existing
        else:
            entry = dict(entry, schema=SCHEMA)
        ws.write_json(store.stop_path, entry)
    return entry


def recorded_at(stop: Mapping[str, Any], workflow: str, kind: str, detail: Any) -> Optional[str]:
    """When the stop ``workflow``, ``kind`` and ``detail`` name was recorded, in ``stop``
    (:func:`record_stop`'s return): the first one's ``at``, or that of one in ``later``."""
    asked = {"workflow": workflow, "kind": kind, "detail": detail}
    later = stop.get("later")
    known = [stop, *(later if isinstance(later, list) else [])]
    return next((one.get("at") for one in known if _same_stop(asked, one)), stop.get("at"))


def _same_stop(entry: Dict[str, Any], known: Any) -> bool:
    """Whether ``known``, read back from JSON, is the stop ``entry`` is about to add."""
    if not isinstance(known, dict):
        return False
    fields = ("workflow", "kind", "detail")
    return digest_of([entry.get(f) for f in fields]) == digest_of([known.get(f) for f in fields])


def read_stop(store: Store) -> Optional[Dict[str, Any]]:
    """The recorded scope stop, or None.

    A file that is there but cannot be read is a stop: failing closed is the
    point of the record, and ``stop clear`` is how a human removes it.
    """
    if not os.path.lexists(store.stop_path):
        return None
    data = _read(store.stop_path)
    if data is None:
        return {"kind": "unreadable", "detail": "%s cannot be read" % store.stop_path}
    return data


def clear_stop(store: Store) -> bool:
    """Remove the recorded stop; whether there was one. ``stop clear`` alone calls it."""
    with ws.file_lock(store.stop_path):
        try:
            os.remove(store.stop_path)
        except FileNotFoundError:
            return False
    return True


# --------------------------------------------------------------------------- batches


#: The stop flag's file in a batch's directory.
BATCH_STOP = "stop.json"


@contextlib.contextmanager
def batch_lock(store: Store, batch: str) -> Iterator[str]:
    """Hold the lock of ``batch`` (its directory, made if missing) while the block runs."""
    directory = store.batch_dir(batch)
    os.makedirs(directory, exist_ok=True)
    with ws.file_lock(os.path.join(directory, "batch")):
        yield directory


def set_batch_stop(store: Store, batch: str, kind: str, detail: Any) -> Dict[str, Any]:
    """Set the stop flag of ``batch`` under its lock; the first flag set stays.

    Every run of a batch asks :func:`batch_stopped` before it applies or
    merges anything, so one run's stop holds back the others' results.
    """
    with batch_lock(store, batch) as directory:
        return set_batch_stop_held(directory, batch, kind, detail)


def set_batch_stop_held(directory: str, batch: str, kind: str, detail: Any) -> Dict[str, Any]:
    """:func:`set_batch_stop` for a caller already holding the batch's lock (``directory`` is its).

    The lock is not re-entrant: a unit that finds its own refs moved while it
    holds the lock for its compare sets the flag through this, before it lets
    the lock go, so no other unit's compare can come between the two.
    """
    path = os.path.join(directory, BATCH_STOP)
    existing = _read(path)
    if existing is not None:
        return existing
    entry = {
        "schema": SCHEMA,
        "batch": batch,
        "kind": kind,
        "detail": detail,
        "at": ws.utcnow(),
    }
    ws.write_json(path, entry)
    # Read by tests only (no git after the flag): a wall-clock time no earlier
    # than the flag became visible, so taken after the write and written again
    # under the same lock. A reader in between sees the same stop without it.
    entry["at_epoch"] = time.time()
    ws.write_json(path, entry)
    return entry


def batch_stopped(store: Store, batch: str) -> Optional[Dict[str, Any]]:
    """The stop flag of ``batch``, or None. A flag file that cannot be read is a stop."""
    path = os.path.join(store.batch_dir(batch), BATCH_STOP)
    if not os.path.lexists(path):
        return None
    return _read(path) or {"kind": "unreadable", "detail": "%s cannot be read" % path}


#: The batch's own record: who coordinates it, and its units.
BATCH_RECORD = "batch.json"


def record_batch(
    store: Store,
    batch: str,
    workflow: str,
    units: Sequence[str],
    jobs: Sequence[str] = (),
    coordinator_job: str = "",
) -> Dict[str, Any]:
    """Write ``batch``'s record: the coordinating process (this one), the workflow, its units.

    ``jobs`` are the ids of the units' jobs, each made before its job is;
    ``coordinator_job`` the coordinator's own when it is a detached
    ``implement``, kept apart so a scope stop signals the units and never it.
    Their files are written while the units run: a unit's guarded run leaves
    exactly those out of its workflow digest. Kept here, where no role can
    write, and never read from a job file's own content.
    """
    entry = {
        "schema": SCHEMA,
        "batch": batch,
        "workflow": workflow,
        "coordinator_pid": os.getpid(),
        "units": list(units),
        "jobs": list(jobs),
        "coordinator_job": coordinator_job,
        "at": ws.utcnow(),
    }
    with batch_lock(store, batch) as directory:
        ws.write_json(os.path.join(directory, BATCH_RECORD), entry)
    return entry


def read_batch(store: Store, batch: str) -> Optional[Dict[str, Any]]:
    """``batch``'s record, or None."""
    return _read(os.path.join(store.batch_dir(batch), BATCH_RECORD))


def _unit_outcome_path(store: Store, batch: str, unit: str) -> str:
    """``batches/<batch>/units/<unit>.json``: apart from the flag and the record (a unit may be "stop")."""
    return os.path.join(store.batch_dir(batch), "units", "%s.json" % _safe(unit))


def write_unit_outcome(store: Store, batch: str, unit: str, outcome: Dict[str, Any]) -> None:
    """A unit worker's outcome (ok, stop kind, charges), where the coordinator reads it.

    In the home and not in ``units.json``: the CLI writes nothing to the
    workflow directory while another unit of the batch may still be running.
    """
    path = _unit_outcome_path(store, batch, unit)
    with batch_lock(store, batch):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ws.write_json(path, dict(outcome, unit=unit, at=ws.utcnow()))


def read_unit_outcome(store: Store, batch: str, unit: str) -> Optional[Dict[str, Any]]:
    """The outcome a unit worker wrote, or None when it wrote none (it died, or was cancelled)."""
    return _read(_unit_outcome_path(store, batch, unit))


# --------------------------------------------------------------------------- live markers


#: The marker paths this process holds now, for a nested hold.
_HELD: Set[str] = set()


def _marker_path(store: Store, pid: int) -> str:
    return os.path.join(store.live_dir, "%d.json" % pid)


@contextlib.contextmanager
def holding_live(
    store: Store, stage: str, workflow: str, root: str, container: str
) -> Iterator[Dict[str, Any]]:
    """Hold this process's live marker for ``stage`` while the block runs.

    ``root`` is the worktree the run is in and ``container`` its workspace
    container, both recorded resolved. Only a marker an older version wrote
    lacks one of them, and nothing tells what that run watches.

    Written before the block and removed after it, however it ends. One
    marker per process: a nested hold keeps the outer one, so the marker is
    removed only when the outermost hold ends.
    """
    pid = os.getpid()
    path = _marker_path(store, pid)
    if path in _HELD:
        yield _read(path) or {}
        return
    os.makedirs(store.live_dir, exist_ok=True)
    prune_dead_markers(store)
    marker = {
        "pid": pid,
        "started": execution_tree.process_started(pid),
        "stage": stage,
        "workflow": workflow,
        "at": ws.utcnow(),
        "root": os.path.realpath(root),
        "container": os.path.realpath(container),
    }
    # A file a dead process left under this pid is overwritten: it was not ours.
    ws.write_json(path, marker)
    _HELD.add(path)
    try:
        yield marker
    finally:
        _HELD.discard(path)
        with contextlib.suppress(OSError):
            os.remove(path)


def marker_live(marker: Dict[str, Any], pid: int) -> bool:
    """Whether a marker written for ``pid`` still stands for a live run.

    The pid must be alive, and its start token must be the recorded one.
    With no token to read now (macOS), or none recorded, an alive pid is live.
    """
    if not execution_tree.pid_alive(pid):
        return False
    now = execution_tree.process_started(pid)
    recorded = marker.get("started")
    if now is None or recorded is None:
        return True
    return str(recorded) == now


def _markers(store: Store) -> Iterator["tuple[str, Dict[str, Any], bool]"]:
    """Each marker file as (path, marker, live), by pid.

    A marker file that cannot be read is judged by the pid in its name, and
    counts as live while that pid is alive.
    """
    try:
        names = sorted(os.listdir(store.live_dir))
    except OSError:
        return
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext != ".json" or not stem.isdigit():
            continue
        pid = int(stem)
        path = os.path.join(store.live_dir, name)
        marker = _read(path) or {"pid": pid, "started": None, "stage": "unknown", "workflow": ""}
        if marker.get("pid") != pid:
            marker = {"pid": pid, "started": None, "stage": "unknown", "workflow": ""}
        yield path, marker, marker_live(marker, pid)


def live_markers(store: Store) -> List[Dict[str, Any]]:
    """Every live marker, oldest first by pid. Reads only: a dead one is skipped, not removed.

    ``stage_gate`` and ``status`` ask this and promise to write nothing;
    removing dead markers is :func:`prune_dead_markers`'s, which only a hold
    calls.
    """
    return [marker for _path, marker, live in _markers(store) if live]


def prune_dead_markers(store: Store) -> List[int]:
    """Remove the marker files of runs that are gone; the pids removed.

    Called by :func:`holding_live` before it writes its own marker, so dead
    ones do not pile up, and by nothing that promises to only read.
    """
    removed: List[int] = []
    for path, marker, live in _markers(store):
        if live:
            continue
        with contextlib.suppress(OSError):
            os.remove(path)
            removed.append(int(marker.get("pid") or 0))
    return removed


# -- the inert worktrees of range reviews ----------------------------------------


def range_marker_path(store: Store, head: str) -> str:
    """The marker of the inert worktree at commit ``head``."""
    return os.path.join(store.base, "ranges", "%s.json" % _safe(head[:12]))


def write_range_marker(store: Store, path: str, head: str) -> None:
    """Record that this process holds the inert worktree ``path`` at ``head``; before it is made."""
    pid = os.getpid()
    target = range_marker_path(store, head)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    started = execution_tree.process_started(pid)
    ws.write_json(target, {"pid": pid, "pid_started": started, "path": path, "head": head})


def remove_range_marker(store: Store, head: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(range_marker_path(store, head))


def range_markers(store: Store) -> List["tuple[Dict[str, Any], bool]"]:
    """Each range marker as (marker, live), by file name. Reads only.

    One that cannot be read, or whose name is not its ``head``'s, is given
    with an empty ``path``: nothing is removed on its word.
    """
    directory = os.path.join(store.base, "ranges")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    return [read_range_marker(os.path.join(directory, name)) for name in names if name.endswith(".json")]


def read_range_marker(file: str) -> "tuple[Dict[str, Any], bool]":
    """The range marker at ``file`` as :func:`range_markers` gives it; one that is gone is not readable."""
    name = os.path.basename(file)
    marker = _read(file) or {}
    head, path, pid = marker.get("head"), marker.get("path"), marker.get("pid")
    known = ws.is_tree_id(head) and isinstance(path, str) and str(head)[:12] == os.path.splitext(name)[0]
    if not known or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return {"file": name, "path": "", "head": ""}, False
    return marker, marker_live({"started": marker.get("pid_started")}, pid)
