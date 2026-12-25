"""The records of design 7 and the one journal every write to them goes through (T3 plan, sections 1-2).

Why a journal. The Epic's measurements are read from files a role, or the
host, can write: ``next.json``, ``interventions.jsonl``, ``approvals.jsonl``,
``fallbacks.jsonl``, ``cast-log.jsonl``, and the tracked artifacts (``state.json``, the plan).
Each write the CLI makes is appended as a node to ``chain.jsonl``, each node
linking to the one before it by hash, and the last node is held in a head
file outside ``.ai/``, in git's common directory, where a role run is not
let to write (``stage_runner``'s protected paths). ``verify`` then tells an
edit made by hand from a write the CLI made, and an interrupted write from
either. This is the advisory limit of design 7.1: a consistent rewrite of
the head and the journal together is not found.

Files and nodes:

* ``chain.jsonl`` in the workflow directory: one *segment*, starting with a
  ``segment`` node that pins every record file's ``{bytes, sha256}`` and the
  sha256 of each tracked file it knows. Every node is ``{seq, prev_hash, ts,
  commit, by, pid, file, op, sha256, line?}``; ``op`` is ``append`` (a JSONL
  record line, carried in the node so a line lost in a crash can be put
  back), ``replace`` (a whole-file write and its new sha), ``segment``,
  ``settle`` (resolves an interrupted commit) or ``reanchor`` (the head was
  missing and is made again).
* The head: ``<git common dir>/dev-orchestra/chain-head/<wf>.<dirkey>.json``
  holding ``{schema, workflow, dir, segment, seq, hash, open}``, where
  ``dirkey`` is the first twelve hex digits of the sha256 of the workflow
  directory's normalised real path. The common directory is found on the
  filesystem (``home_state.common_dir``), and must hold ``HEAD`` and
  ``objects/``. **No git call is made anywhere in this module.**
* ``artifacts.json``: a derived cache of the last ``replace`` sha of each
  file, with the ``seq`` it reflects.

The commit protocol, in one section of the lock: (1) append the commit's
nodes to the journal, flushed; (2) write the head with the new ``seq`` and
``hash`` and ``open: <commit id>``; (3) do the writes; (4) write the head
with ``open: null`` and rewrite ``artifacts.json``. Whatever is cut short is
settled by the next commit or ``verify`` (:class:`Held`).

The lock (:func:`locked`) is ``ws.owned_lock`` on the head, held for one
commit or one verify only, never across a handler or a run; it is not
re-entrant, so nothing here that holds it calls a function that takes it.
On a busy lock :class:`RecordsBusy` is raised.

Interfaces for the commands (T3 PR 1, part B): :func:`install` (the hook
on ``ws._atomic_write`` that journals every tracked write), :func:`locked`
with :class:`Held` (``verify``, ``read_next``, ``commit``), :func:`verify`
with ``dry_run`` for the read-only commands, :func:`chain_mark` and
:func:`chain_check` for a guarded run, :func:`fallback`,
:data:`RECORD_FILES` and :func:`digest_skip` for the guarded digest, and
:func:`redaction_refusal` / :func:`redact_value`.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import sys
import threading
import uuid
from typing import Any, Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import atomic_file, home_state
from . import workflow as workflow_mod
from . import workspace as ws

SCHEMA = 1

#: The record files, by name: what ``stage_runner.workflow_digest`` leaves
#: out (with the rotated segments, :func:`is_record_file`).
RECORD_FILES: Tuple[str, ...] = ws.RECORD_FILES

#: The record files that grow by appended lines.
JSONL_RECORDS: Tuple[str, ...] = (
    ws.INTERVENTIONS_FILE,
    ws.APPROVALS_FILE,
    ws.FALLBACKS_FILE,
    ws.CAST_LOG_FILE,
)

#: A rotated segment, kept as evidence of a break.
_BROKEN = re.compile(r"^chain\.broken-(\d+)\.jsonl$")

#: The lock's wait per holder, and in all (T3 plan, F1-F3).
LOCK_TIMEOUT = 30.0
LOCK_MAX_WAIT = 120.0

#: The interventions record a ``verify`` writes.
ARTIFACT_EDIT = "artifact-edit"

#: Said when free text the human gives would be stored with a secret in it.
REDACTION_REFUSAL = "this looks like it holds a secret; ask the human to restate it"


class RecordsError(RuntimeError):
    """The records cannot be used here; the command exits 2 with its text."""


class RecordsBusy(RecordsError):
    """The records lock is held by another process past the lock's wait."""

    def __init__(self, holder: str) -> None:
        self.holder = holder
        super().__init__("records lock held by %s" % (holder or "an unknown process"))


# --------------------------------------------------------------------------- small helpers


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical(value: Any) -> str:
    """``value`` as the one JSON text a node is hashed by."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def record_line(value: Mapping[str, Any]) -> str:
    """A record as one JSONL line, its keys in the order given."""
    return json.dumps(dict(value), ensure_ascii=False, separators=(",", ":"))


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return None


def _file_sha(path: str) -> Optional[str]:
    data = _read_bytes(path)
    return None if data is None else sha256_bytes(data)


def redaction_refusal(text: Optional[str]) -> str:
    """:data:`REDACTION_REFUSAL` when ``ws.redact`` would change ``text``; "" when it may be stored verbatim.

    For ``--note``, ``questions answer --text`` and ``intervene --reason``:
    the human's words are stored as they are, so one that holds a secret is
    refused (exit 2) rather than stored masked.
    """
    if not text:
        return ""
    return "" if ws.redact(text) == text else REDACTION_REFUSAL


def redact_value(value: Any) -> Any:
    """``value`` with every string in it passed through ``ws.redact``: a record's ``detail`` and ``args``."""
    if isinstance(value, str):
        return ws.redact(value)
    if isinstance(value, Mapping):
        return {str(key): redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    return value


def is_record_file(relative: str) -> bool:
    """Whether ``relative`` (to the workflow directory) is a record file or a rotated segment."""
    rel = relative.replace("\\", "/")
    if "/" in rel:
        return False
    return rel in RECORD_FILES or fnmatch.fnmatchcase(rel, "chain*.jsonl")


def tracked(relative: str) -> bool:
    """Whether a CLI write of ``relative`` (to the workflow directory) is journaled as a tracked file.

    Every file written through ``ws.write_json`` or ``ws.write_text`` except
    the record files, ``jobs/**``, ``*.activity`` and ``execution/test.log``
    (T3 plan, section 2).
    """
    rel = relative.replace("\\", "/")
    if not rel or rel.startswith("../") or os.path.isabs(rel):
        return False
    if is_record_file(rel):
        return False
    if rel.startswith("jobs/") or rel.endswith(".activity") or rel == "execution/test.log":
        return False
    return True


def digest_skip(workspace: ws.Workspace) -> List[str]:
    """The record files of ``workspace`` as absolute paths, rotated segments included.

    What a guarded run's ``workflow_digest`` leaves out: the records are
    guarded by the chain (:func:`chain_check`) instead.
    """
    found = [os.path.join(workspace.dir, name) for name in RECORD_FILES]
    with contextlib.suppress(OSError):
        for name in os.listdir(workspace.dir):
            if is_record_file(name) and name not in RECORD_FILES:
                found.append(os.path.join(workspace.dir, name))
    return found


# --------------------------------------------------------------------------- where the head is


#: The repository root each workflow directory was opened with, for the write hook.
_BOUND: Dict[str, str] = {}


def _key(directory: str) -> str:
    return os.path.normcase(os.path.abspath(directory))


def bind(workspace: ws.Workspace) -> None:
    """Remember ``workspace``'s root for its directory, so the write hook finds the same head."""
    if workspace.workflow:
        _BOUND[_key(workspace.dir)] = workspace.root


def dirkey(directory: str) -> str:
    """``sha256(normcase(realpath(directory)))[:12]``: the workflow directory, in the head's name."""
    key = os.path.normcase(os.path.realpath(directory))
    return hashlib.sha256(key.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]


def common_dir(workspace: ws.Workspace) -> str:
    """git's common directory for ``workspace``, read from the filesystem; :class:`RecordsError` if unfit.

    It must hold ``HEAD`` and ``objects/``: a ``.git`` that points anywhere
    else would put the head where nothing guards it.
    """
    try:
        common = home_state.common_dir(workspace.root)
    except home_state.HomeStateError as exc:
        raise RecordsError(str(exc)) from None
    if not os.path.isfile(os.path.join(common, "HEAD")) or not os.path.isdir(os.path.join(common, "objects")):
        raise RecordsError(
            "%s is not a git directory (no HEAD and objects/): the records have no head" % common
        )
    return common


def head_path(workspace: ws.Workspace) -> str:
    """Where ``workspace``'s head is; :class:`RecordsError` for a bad workflow id or common directory."""
    if not workspace.workflow:
        raise RecordsError("the records belong to a workflow, and none is named")
    try:
        workflow = workflow_mod.normalise(workspace.workflow)
    except workflow_mod.WorkflowError as exc:
        raise RecordsError(str(exc)) from None
    if not workflow_mod._VALID.match(workflow):  # checked again before it names a file
        raise RecordsError("invalid workflow id %r" % workflow)
    common = common_dir(workspace)
    bind(workspace)
    return os.path.join(
        common, "dev-orchestra", "chain-head", "%s.%s.json" % (workflow, dirkey(workspace.dir))
    )


def is_head_file(head: str, path: str) -> bool:
    """Whether ``path`` is the head ``head`` or one of the files written beside it for it.

    Its lock (``<head>.lock``) and the temporary file a write of it makes
    (``.<head>.<random>.part``): what changes while a run runs, when the
    foreground commits. Another workflow's head is none of these.
    """
    if os.path.normcase(os.path.dirname(os.path.abspath(path))) != os.path.normcase(
        os.path.dirname(os.path.abspath(head))
    ):
        return False
    name, own = os.path.normcase(os.path.basename(path)), os.path.normcase(os.path.basename(head))
    return name in (own, own + ".lock") or name.startswith("." + own + ".")


def _holder_of(lock_path: str) -> str:
    """The pid in the lock's stamp (``<pid>:<uuid>``), or ""."""
    data = _read_bytes(lock_path) or b""
    text = data[:64].decode("ascii", errors="replace")
    pid = text.split(":", 1)[0]
    return "pid %s" % pid if pid.isdigit() else ""


#: Set while this thread holds a records lock: the write hook must not take it again.
_local = threading.local()


@contextlib.contextmanager
def locked(workspace: ws.Workspace) -> Iterator["Held"]:
    """Hold the records lock of ``workspace`` for one bounded section; :class:`RecordsBusy` when it is held.

    ``ws.owned_lock(<head>, timeout=30, max_wait=120)``: a lock the OS
    holds for as long as its holder's file is open, so a holder that died
    frees it and a slow section is waited for, never run beside.
    """
    path = head_path(workspace)
    lock = ws.owned_lock(path, timeout=LOCK_TIMEOUT, max_wait=LOCK_MAX_WAIT)
    with lock:
        if not lock.acquired:
            raise RecordsBusy(_holder_of(lock.path))
        _local.held = getattr(_local, "held", 0) + 1
        try:
            yield Held(workspace, path)
        finally:
            _local.held -= 1


# --------------------------------------------------------------------------- the journal, read


class Mark(NamedTuple):
    """The journal's last node as a guarded run captured it."""

    segment: int
    seq: int
    hash: str


class _Journal(NamedTuple):
    raw: Optional[bytes]
    nodes: List[Dict[str, Any]]
    hashes: List[str]
    problem: str


def _parse_journal(raw: Optional[bytes], prior: Optional[_Journal] = None) -> _Journal:
    """The nodes of a segment and their hashes, and what is structurally wrong with it ("" if nothing).

    ``prior`` is a sound parse of a prefix of ``raw`` (whole lines): only
    the lines after it are parsed and checked.
    """
    if raw is None:
        return _Journal(None, [], [], "")
    nodes: List[Dict[str, Any]] = []
    hashes: List[str] = []
    if raw and not raw.endswith(b"\n"):
        return _Journal(raw, nodes, hashes, "the journal ends in a partial line")
    start = 0
    if prior is not None and prior.raw is not None and prior.nodes and not prior.problem:
        nodes, hashes, start = list(prior.nodes), list(prior.hashes), len(prior.raw)
    known = len(nodes)
    body = raw[start:]
    for number, line in enumerate(body.split(b"\n")[:-1] if body else [], start=known + 1):
        try:
            node = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _Journal(raw, nodes, hashes, "line %d of the journal is not a node" % number)
        if not isinstance(node, dict) or not ws.is_int(node.get("seq")):
            return _Journal(raw, nodes, hashes, "line %d of the journal is not a node" % number)
        nodes.append(node)
        hashes.append(sha256_bytes(line))
    if not nodes:
        return _Journal(raw, nodes, hashes, "")
    if nodes[0].get("op") != "segment":
        return _Journal(raw, nodes, hashes, "the journal does not start with a segment node")
    for index in range(max(1, known), len(nodes)):
        if nodes[index].get("prev_hash") != hashes[index - 1]:
            return _Journal(
                raw, nodes, hashes, "node %s does not link to the one before it" % nodes[index]["seq"]
            )
        if nodes[index]["seq"] != nodes[0]["seq"] + index:
            return _Journal(raw, nodes, hashes, "node %s is out of sequence" % nodes[index]["seq"])
        if nodes[index].get("op") == "segment":
            return _Journal(raw, nodes, hashes, "a second segment node inside the journal")
    return _Journal(raw, nodes, hashes, "")


#: The last sound parse of each journal this process read, by path: a later
#: read whose bytes start with it parses only what was appended since.
_parsed: Dict[str, _Journal] = {}


def _read_journal(path: str) -> _Journal:
    """The journal at ``path``, parsed; only its new lines when this process parsed the rest before."""
    raw = _read_bytes(path)
    key = _key(path)
    prior = _parsed.get(key)
    usable = prior is not None and raw is not None and prior.raw is not None and raw.startswith(prior.raw)
    journal = _parse_journal(raw, prior if usable else None)
    if journal.raw is not None and journal.nodes and not journal.problem:
        _parsed[key] = journal
    else:
        _parsed.pop(key, None)
    return journal


def _loose_nodes(raw: Optional[bytes]) -> List[Dict[str, Any]]:
    """Every line of ``raw`` that parses as a node, links or not: what a broken journal still says."""
    found: List[Dict[str, Any]] = []
    for line in (raw or b"").split(b"\n"):
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            node = json.loads(line.decode("utf-8"))
            if isinstance(node, dict):
                found.append(node)
    return found


class _Replay(NamedTuple):
    """What a segment says each record file and tracked file should be."""

    pins_jsonl: Dict[str, Dict[str, Any]]
    pins_files: Dict[str, Optional[str]]
    appends: Dict[str, List[str]]
    #: file -> the last effective ``replace`` node of it
    replaces: Dict[str, Dict[str, Any]]
    reanchored: List[int]
    last_seq: int


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _replay(nodes: Sequence[Dict[str, Any]], upto: Optional[int] = None) -> _Replay:
    """Replay a segment's nodes (up to ``seq`` ``upto``), skipping voided nodes and replaces not written."""
    voided: Set[int] = set()
    for node in nodes:
        if node.get("op") == "settle" and (upto is None or node["seq"] <= upto):
            voided.update(seq for seq in node.get("voided") or [] if ws.is_int(seq))
            voided.update(seq for seq in node.get("not_written") or [] if ws.is_int(seq))
    pins_jsonl: Dict[str, Dict[str, Any]] = {}
    pins_files: Dict[str, Optional[str]] = {}
    appends: Dict[str, List[str]] = {}
    replaces: Dict[str, Dict[str, Any]] = {}
    reanchored: List[int] = []
    last = 0
    for node in nodes:
        seq = node["seq"]
        if upto is not None and seq > upto:
            break
        last = seq
        op = node.get("op")
        if op == "segment":
            pins = _mapping(node.get("pins"))
            jsonl = _mapping(pins.get("jsonl"))
            files = _mapping(pins.get("files"))
            pins_jsonl = {str(k): v for k, v in jsonl.items() if isinstance(v, dict)}
            pins_files = {str(k): (v if isinstance(v, str) else None) for k, v in files.items()}
        elif op == "reanchor":
            reanchored.append(seq)
        if seq in voided:
            continue
        name = node.get("file")
        if op == "append" and isinstance(name, str) and isinstance(node.get("line"), str):
            appends.setdefault(name, []).append(node["line"])
        elif op == "replace" and isinstance(name, str):
            replaces[name] = node
    return _Replay(pins_jsonl, pins_files, appends, replaces, reanchored, last)


def _expected_sha(replay: _Replay, name: str) -> Optional[str]:
    if name in replay.replaces:
        found = replay.replaces[name].get("sha256")
        return found if isinstance(found, str) else None
    return replay.pins_files.get(name)


def _known_files(replay: _Replay) -> List[str]:
    return sorted(set(replay.pins_files) | set(replay.replaces))


def _jsonl_expected(replay: _Replay, name: str) -> Tuple[Dict[str, Any], bytes]:
    pin = replay.pins_jsonl.get(name) or {"bytes": 0, "sha256": sha256_bytes(b"")}
    rest = "".join(line + "\n" for line in replay.appends.get(name, [])).encode("utf-8")
    return pin, rest


def _jsonl_matches(data: bytes, pin: Mapping[str, Any], rest: bytes) -> bool:
    size = pin.get("bytes")
    if not ws.is_int(size) or size < 0 or len(data) < size:
        return False
    return sha256_bytes(data[:size]) == pin.get("sha256") and data[size:] == rest


#: The instructions ``start`` froze (``workspace.FROZEN_INSTRUCTIONS_FILE``, the one
#: owner): ``artifacts.json``'s ``instructions_sha`` is the digest of its latest ``replace`` node.
INSTRUCTIONS_FILE = ws.FROZEN_INSTRUCTIONS_FILE


def derived_artifacts(
    workflow: str, nodes: Sequence[Dict[str, Any]], upto: Optional[int] = None
) -> Dict[str, Any]:
    """``artifacts.json`` as the segment says it is at ``seq`` ``upto`` (the last node by default).

    ``instructions_sha`` is the digest of the latest ``replace`` node of
    :data:`INSTRUCTIONS_FILE`, None before there is one.
    """
    replay = _replay(nodes, upto)
    artifacts = {
        name: {"sha256": node.get("sha256"), "written_by": node.get("by"), "at": node.get("ts")}
        for name, node in sorted(replay.replaces.items())
    }
    frozen = replay.replaces.get(INSTRUCTIONS_FILE)
    return {
        "schema": SCHEMA,
        "workflow": workflow,
        "seq": replay.last_seq,
        "instructions_sha": frozen.get("sha256") if frozen is not None else None,
        "artifacts": artifacts,
        "reanchored": list(replay.reanchored),
    }


#: The nodes ``artifacts.json`` can follow one by one: none of them changes an earlier node.
_INCREMENTAL = ("append", "replace", "reanchor")

#: The ``artifacts.json`` this process last wrote, by path: (its sha, its content).
_artifacts_memo: Dict[str, Tuple[str, Dict[str, Any]]] = {}


def _advance_artifacts(previous: Mapping[str, Any], added: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """``previous`` (``artifacts.json`` at the node before ``added``) moved on past ``added``.

    The same as :func:`derived_artifacts` of the whole segment, when every
    node of ``added`` is in :data:`_INCREMENTAL`.
    """
    artifacts = {
        str(k): dict(v) for k, v in _mapping(previous.get("artifacts")).items() if isinstance(v, dict)
    }
    reanchored = [seq for seq in previous.get("reanchored") or [] if ws.is_int(seq)]
    seq = previous.get("seq")
    instructions_sha = previous.get("instructions_sha")
    for node in added:
        seq = node["seq"]
        name = node.get("file")
        if node.get("op") == "replace" and isinstance(name, str):
            artifacts[name] = {
                "sha256": node.get("sha256"),
                "written_by": node.get("by"),
                "at": node.get("ts"),
            }
            if name == INSTRUCTIONS_FILE:
                instructions_sha = node.get("sha256")
        elif node.get("op") == "reanchor":
            reanchored.append(seq)
    return {
        **dict(previous),
        "seq": seq,
        "instructions_sha": instructions_sha,
        "artifacts": {name: artifacts[name] for name in sorted(artifacts)},
        "reanchored": reanchored,
    }


# --------------------------------------------------------------------------- verification


class Verification(NamedTuple):
    """What a verify found, and (unless a dry run) wrote."""

    #: ``{"files": [...], "reason": str, "broken_file": str|None}`` when the segment was broken, else None.
    broken: Optional[Dict[str, Any]]
    #: One ``{path, expected, found}`` per file edited by hand.
    edits: List[Dict[str, Any]]
    #: Whether an interrupted commit was settled (or voided).
    settled: bool
    #: Whether the head was missing and was made again (a ``reanchor`` node).
    reanchored: bool
    #: Whether ``artifacts.json`` lagged and was rebuilt silently.
    rebuilt: bool
    #: The ``reanchor`` seqs of the current segment: what came before each is not verified.
    reanchors: List[int]
    #: The interventions records written (or, in a dry run, that would be).
    records: List[Dict[str, Any]]
    dry_run: bool

    @property
    def clean(self) -> bool:
        return self.broken is None and not self.edits


#: Fault injection for the tests (P9c): called with each step's name; a raise is a kill there.
_fault: Optional[Callable[[str], None]] = None


def _step(name: str) -> None:
    if _fault is not None:
        _fault(name)


#: Who writes, as the nodes' ``by`` says: the command being run (``set_actor``).
_actor = "cli"


def set_actor(by: str) -> None:
    """Name the command this process runs, for the ``by`` of the nodes it writes."""
    global _actor
    _actor = str(by or "cli")


class _Op(NamedTuple):
    op: str
    file: Optional[str] = None
    #: (seq, prev_hash) -> the line (append) or the text (replace)
    build: Optional[Callable[[int, str], str]] = None
    #: the replace's write, when it is not done here (the write hook's)
    write: Optional[Callable[[], None]] = None
    #: a replace that only adopts a sha found on disk: nothing is written
    adopt: bool = False
    sha: Optional[str] = None
    extra: Optional[Dict[str, Any]] = None
    #: a replace that removes the file (``write`` removes it): its sha is None
    removes: bool = False


class Held:
    """The records of one workflow while the lock is held: read, verify and commit.

    Made by :func:`locked` only; every read a commit depends on is made here,
    under the lock.
    """

    def __init__(self, workspace: ws.Workspace, head: str) -> None:
        self.workspace = workspace
        self.head = head
        #: The journal as this section last read or wrote it: read once per section.
        self._cached: Optional[_Journal] = None

    # -- reads -----------------------------------------------------------

    def _path(self, name: str) -> str:
        return os.path.join(self.workspace.dir, *name.split("/"))

    def _journal(self) -> _Journal:
        if self._cached is None:
            self._cached = _read_journal(self.workspace.chain_path)
        return self._cached

    def _read_head(self) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """(whether the head file is there, its content when it is a head)."""
        if not os.path.lexists(self.head):
            return False, None
        data = ws.read_json(self.head, None)
        return True, data if isinstance(data, dict) else None

    def read_next(self) -> Optional[Dict[str, Any]]:
        """``next.json``, or None when there is none (or it is not a JSON object)."""
        data = ws.read_json(self.workspace.next_path, None)
        return data if isinstance(data, dict) else None

    def next_seq(self) -> Optional[int]:
        """The ``seq`` ``next.json`` carries, or None."""
        found = (self.read_next() or {}).get("seq")
        return found if ws.is_int(found) else None

    def record_lines(self, name: str) -> List[Dict[str, Any]]:
        """Every record of the JSONL file ``name`` that parses."""
        found: List[Dict[str, Any]] = []
        for line in (_read_bytes(self._path(name)) or b"").split(b"\n"):
            with contextlib.suppress(UnicodeDecodeError, ValueError):
                value = json.loads(line.decode("utf-8"))
                if isinstance(value, dict):
                    found.append(value)
        return found

    def mark(self) -> Optional[Mark]:
        return _mark_of(self._journal())

    # -- the commit protocol ---------------------------------------------

    def _write_head(self, segment: int, seq: int, digest: str, open_commit: Optional[str]) -> None:
        os.makedirs(os.path.dirname(self.head), exist_ok=True)
        value = {
            "schema": SCHEMA,
            "workflow": self.workspace.workflow,
            "dir": os.path.realpath(self.workspace.dir),
            "segment": segment,
            "seq": seq,
            "hash": digest,
            "open": open_commit,
        }
        # Its temporary file is named after it (``.<head>.<random>.part``), so
        # a guarded run's walk can leave out this head's writes alone
        # (:func:`is_head_file`).
        atomic_file.write(
            self.head,
            json.dumps(value, indent=2, ensure_ascii=False) + "\n",
            suffix=".part",
            replace=atomic_file.replace_with_retry,
            durable=os.name != "nt",
        )

    def _write_artifacts(self, journal: _Journal, added: Sequence[Dict[str, Any]] = ()) -> None:
        """``artifacts.json`` for ``journal``: the last one this process wrote plus ``added``, if it can.

        The last one is used only when the file on disk is still the one
        written (by its sha) and ``added`` follows it with nothing that
        changes an earlier node (no ``settle`` or ``segment``); otherwise the
        segment is replayed.
        """
        path = self.workspace.artifacts_path
        value: Optional[Dict[str, Any]] = None
        memo = _artifacts_memo.get(_key(path))
        if added and memo is not None and all(n.get("op") in _INCREMENTAL for n in added):
            sha, previous = memo
            if previous.get("seq") == added[0]["seq"] - 1 and _file_sha(path) == sha:
                value = _advance_artifacts(previous, added)
        if value is None:
            value = derived_artifacts(self.workspace.workflow, journal.nodes)
        text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        ws.write_text(path, text)
        _artifacts_memo[_key(path)] = (sha256_text(text), value)

    def _pins(self, known: Sequence[str]) -> Dict[str, Any]:
        jsonl = {}
        for name in JSONL_RECORDS:
            data = _read_bytes(self._path(name)) or b""
            jsonl[name] = {"bytes": len(data), "sha256": sha256_bytes(data)}
        files: Dict[str, Optional[str]] = {ws.NEXT_FILE: _file_sha(self.workspace.next_path)}
        for name in known:
            if tracked(name):
                found = _file_sha(self._path(name))
                if found is not None:
                    files[name] = found
        return {"jsonl": jsonl, "files": files}

    def _commit(
        self,
        ops: Sequence[_Op],
        base: Optional[Tuple[int, str, int]] = None,
        late: bool = False,
    ) -> List[Dict[str, Any]]:
        """Steps 1-4 for ``ops``, after the journal's last node (or ``base``: seq, hash, segment)."""
        if not ops:
            return []
        prior: Optional[_Journal] = None
        if base is None:
            prior = self._journal()
            if not prior.nodes:
                raise RecordsError("a commit needs a segment to follow")
            segment = int(prior.nodes[0].get("segment") or 0)
            base = (prior.nodes[-1]["seq"], prior.hashes[-1], segment)
        last_seq, last_hash, segment = base
        commit = uuid.uuid4().hex[:12]
        lines: List[str] = []
        nodes: List[Dict[str, Any]] = []
        actions: List[Callable[[], None]] = []
        for op in ops:
            seq = last_seq + 1
            node: Dict[str, Any] = {
                "seq": seq,
                "prev_hash": last_hash,
                "ts": ws.utcnow(),
                "commit": commit,
                "by": _actor,
                "pid": os.getpid(),
                "file": op.file,
                "op": op.op,
                "sha256": None,
            }
            if op.extra:
                node.update(op.extra)
            if late:
                node["late"] = True
            if op.op == "append" and op.file and op.build is not None:
                line = op.build(seq, last_hash)
                node["line"] = line
                node["sha256"] = sha256_text(line)
                path = self._path(op.file)
                actions.append(lambda path=path, line=line: ws.append_jsonl(path, line))
            elif op.op == "replace" and op.file:
                if op.removes and op.write is not None:
                    actions.append(op.write)
                elif op.adopt:
                    node["sha256"] = op.sha
                else:
                    text = op.build(seq, last_hash) if op.build is not None else ""
                    node["sha256"] = sha256_text(text)
                    path = self._path(op.file)
                    actions.append(op.write or (lambda path=path, text=text: ws.write_text(path, text)))
            if op.op == "segment":
                segment = int(node.get("segment") or 0)
            text = canonical(node)
            lines.append(text)
            nodes.append(node)
            last_seq, last_hash = seq, sha256_text(text)
        self._cached = None  # read again should anything below fail
        ws.append_jsonl(self.workspace.chain_path, lines)
        if prior is not None and prior.raw is not None:
            data = "".join(line + "\n" for line in lines).encode("utf-8")
            hashes = [sha256_text(line) for line in lines]
            self._cached = _Journal(prior.raw + data, [*prior.nodes, *nodes], [*prior.hashes, *hashes], "")
            _parsed[_key(self.workspace.chain_path)] = self._cached
        _step("journal")
        self._write_head(segment, last_seq, last_hash, commit)
        _step("head-open")
        for index, action in enumerate(actions):
            action()
            if index == 0:
                _step("write")
        _step("before-close")
        self._write_head(segment, last_seq, last_hash, None)
        self._write_artifacts(self._journal(), nodes)
        return nodes

    # -- what every commit does first ------------------------------------

    def _genesis_base(self) -> Tuple[_Op, Tuple[int, str, int]]:
        op = _Op("segment", extra={"segment": 0, "reason": "genesis", "pins": self._pins([])})
        return op, (0, "", 0)

    def _check(
        self, mode: str, dry_run: bool, record_break: bool = True, mark: Optional[Mark] = None
    ) -> Verification:
        """The verification of section 2, as far as ``mode`` goes.

        ``prepare`` (before every commit): the structure, the head, and an
        interrupted commit; its ``reanchors`` are left empty. ``verify``:
        everything, the tracked files too, and the rotated segments against
        the hashes the segment pinned.
        ``chain`` (after a guarded run): everything but the tracked files,
        which the run's workflow digest covers; any finding in a record file
        is a break there. With ``mark`` (a journal there before the run), a
        missing head is a break rather than made again, and so are nodes
        past ``mark`` the head does not cover: no holder of the lock wrote
        them.
        """
        result = _Findings()
        journal = self._journal()
        present, head = self._read_head()
        if journal.raw is None and not present:
            return result.done(dry_run)
        if journal.raw is None or (not journal.nodes and present):
            return self._break(
                journal, head, ["chain.jsonl"], "the journal is missing", result, dry_run, record_break
            )
        if journal.problem:
            return self._break(journal, head, ["chain.jsonl"], journal.problem, result, dry_run, record_break)
        if not journal.nodes:  # an empty file and no head: as if there were none
            return result.done(dry_run)
        segment = int(journal.nodes[0].get("segment") or 0)
        guarded = mode == "chain" and mark is not None
        index: Optional[int] = None
        if present:
            problem, index = _head_problem(head, journal, segment, self.workspace)
            if problem:
                files = ["chain.jsonl"] if "journal" in problem else ["head"]
                return self._break(journal, head, files, problem, result, dry_run, record_break)
        elif guarded:
            return self._break(journal, None, ["head"], "the head is missing", result, dry_run, record_break)
        if mode in ("verify", "chain"):
            altered = self._preserved_problem(journal.nodes[0])
            if altered:
                return self._break(
                    journal,
                    head,
                    [altered],
                    "%s differs from the hash its segment pinned" % altered,
                    result,
                    dry_run,
                    record_break,
                )
        nodes = list(journal.nodes)
        ops: List[_Op] = []
        if not present:
            result.reanchored = True
            ops.append(_Op("reanchor"))
            index = len(nodes) - 1
        assert index is not None
        if guarded and mark is not None and any(n["seq"] > mark.seq for n in nodes[index + 1 :]):
            return self._break(
                journal,
                head,
                ["chain.jsonl"],
                "nodes no holder of the lock wrote",
                result,
                dry_run,
                record_break,
            )
        # With no head, the last commit may have been cut short before its
        # head was written (the first commit of a workflow, say): it is
        # settled as an open one, so a write it did not make is no break.
        open_commit = head.get("open") if head else nodes[-1].get("commit")
        pending = [n for n in nodes if open_commit and n.get("commit") == open_commit]
        if not any(n.get("op") in ("append", "replace") for n in pending):
            pending = []
        beyond = nodes[index + 1 :]
        restore: Dict[str, bytes] = {}
        if pending or beyond:
            settle, broken = self._settle(nodes, pending, beyond, result, dry_run, restore)
            if broken:
                return self._break(
                    journal, head, broken, "a write beyond the head", result, dry_run, record_break
                )
            if settle is not None:
                ops.append(settle)
                result.settled = True
                nodes.append({**(settle.extra or {}), "seq": nodes[-1]["seq"] + 1, "op": "settle"})
        if mode in ("verify", "chain"):
            replay = _replay(nodes)
            for name in JSONL_RECORDS:
                # In a dry run the lines a settle would put back are not there yet.
                data = (_read_bytes(self._path(name)) or b"") + restore.get(name, b"")
                pin, rest = _jsonl_expected(replay, name)
                if not _jsonl_matches(data, pin, rest):
                    return self._break(
                        journal,
                        head,
                        [name],
                        "%s differs from its journal" % name,
                        result,
                        dry_run,
                        record_break,
                    )
            settled_edits = {edit["path"] for edit in result.edits}
            for name in _known_files(replay):
                if (mode == "chain" and name != ws.NEXT_FILE) or name in settled_edits:
                    continue
                expected = _expected_sha(replay, name)
                found = _file_sha(self._path(name))
                if expected == found:
                    continue
                if mode == "chain":
                    return self._break(
                        journal,
                        head,
                        [name],
                        "%s differs from its journal" % name,
                        result,
                        dry_run,
                        record_break,
                    )
                result.edits.append({"path": name, "expected": expected, "found": found})
            artifacts = self._artifacts_state(nodes)
            if artifacts == "lag":
                result.rebuilt = True
            elif artifacts == "edit":
                if mode == "chain":
                    return self._break(
                        journal,
                        head,
                        [ws.ARTIFACTS_FILE],
                        "artifacts.json differs from its journal",
                        result,
                        dry_run,
                        record_break,
                    )
                found_sha = _file_sha(self.workspace.artifacts_path)
                result.edits.append({"path": ws.ARTIFACTS_FILE, "expected": "derived", "found": found_sha})
        # ``prepare`` runs before every commit and its result is not read: the
        # reanchors would cost a replay of the whole segment per write.
        reporting = mode != "prepare"
        if reporting:
            result.reanchors = _replay(nodes).reanchored + ([0] if result.reanchored else [])
        for edit in result.edits:
            line = _integrity_record(self.workspace, edit)
            result.records.append(line)
            ops.append(_Op("append", ws.INTERVENTIONS_FILE, build=_stamped(line)))
            if edit["path"] != ws.ARTIFACTS_FILE:
                ops.append(_Op("replace", edit["path"], adopt=True, sha=edit["found"]))
        if not dry_run:
            if ops:
                self._commit(ops)
                if reporting:
                    result.reanchors = _replay(self._journal().nodes).reanchored
            elif result.rebuilt:
                self._write_artifacts(self._journal())
        return result.done(dry_run)

    def _artifacts_state(self, nodes: Sequence[Dict[str, Any]]) -> str:
        """``ok``, ``lag`` (older, or missing: rebuilt silently) or ``edit``."""
        found = ws.read_json(self.workspace.artifacts_path, None)
        if not os.path.lexists(self.workspace.artifacts_path):
            return "lag"
        if not isinstance(found, dict) or not ws.is_int(found.get("seq")):
            return "edit"
        seq = found["seq"]
        first, last = nodes[0]["seq"], nodes[-1]["seq"]
        if seq < first:
            return "lag"  # written before this segment
        if seq > last:
            return "edit"
        if found != derived_artifacts(self.workspace.workflow, nodes, seq):
            return "edit"
        return "lag" if seq < last else "ok"

    def _settle(
        self,
        nodes: List[Dict[str, Any]],
        pending: List[Dict[str, Any]],
        beyond: List[Dict[str, Any]],
        result: "_Findings",
        dry_run: bool,
        restore: Dict[str, bytes],
    ) -> Tuple[Optional[_Op], List[str]]:
        """Settle the open commit's nodes and void the unwritten nodes beyond the head.

        Returns the ``settle`` op (None when there is nothing to record) and
        the files whose writes beyond the head are visible -- a break. A line
        of the open commit that is missing is appended from its node (in a
        dry run it is only added to ``restore``).
        """
        pending_seqs = {n["seq"] for n in pending}
        beyond_seqs = {n["seq"] for n in beyond}
        before = [n for n in nodes if n["seq"] not in pending_seqs | beyond_seqs]
        not_written: List[int] = []
        restored: List[int] = []
        voided: List[int] = []
        visible: List[str] = []
        # Appends, per file, in order: the file must hold a prefix of them.
        for group, is_open in ((pending, True), (beyond, False)):
            by_file: Dict[str, List[Dict[str, Any]]] = {}
            for node in group:
                if node.get("op") == "append" and isinstance(node.get("file"), str):
                    by_file.setdefault(node["file"], []).append(node)
            for name, appended in by_file.items():
                replay = _replay(before)
                pin, prior = _jsonl_expected(replay, name)
                data = _read_bytes(self._path(name)) or b""
                lines = [str(n.get("line") or "") for n in appended]
                written = None
                for count in range(len(lines), -1, -1):
                    if _jsonl_matches(
                        data, pin, prior + "".join(x + "\n" for x in lines[:count]).encode("utf-8")
                    ):
                        written = count
                        break
                if written is None:
                    continue  # neither: the JSONL check calls the file broken
                if is_open:
                    missing = [str(n.get("line")) for n in appended[written:]]
                    if missing and not dry_run:
                        ws.append_jsonl(self._path(name), missing)
                    elif missing:
                        restore[name] = "".join(x + "\n" for x in missing).encode("utf-8")
                    restored.extend(n["seq"] for n in appended[written:])
                elif written:
                    visible.append(name)
                else:
                    voided.extend(n["seq"] for n in appended)
        for group, is_open in ((pending, True), (beyond, False)):
            for node in group:
                op = node.get("op")
                if op == "replace" and isinstance(node.get("file"), str):
                    name = node["file"]
                    found = _file_sha(self._path(name))
                    previous = _expected_sha(_replay([n for n in before if n["seq"] < node["seq"]]), name)
                    if found == node.get("sha256"):
                        if not is_open and found != previous:
                            visible.append(name)
                        elif not is_open:
                            voided.append(node["seq"])
                    elif found == previous:
                        (not_written if is_open else voided).append(node["seq"])
                    elif is_open:
                        result.edits.append({"path": name, "expected": node.get("sha256"), "found": found})
                    else:
                        visible.append(name)
                elif op not in ("append", "replace") and not is_open:
                    voided.append(node["seq"])
        if visible:
            return None, sorted(set(visible))
        extra: Dict[str, Any] = {}
        if pending:
            extra["settles"] = pending[0].get("commit")
            extra["not_written"] = sorted(not_written)
            extra["restored"] = sorted(restored)
        if beyond:
            extra["voided"] = sorted(voided)
        return _Op("settle", extra=extra), []

    def _break(
        self,
        journal: _Journal,
        head: Optional[Dict[str, Any]],
        files: List[str],
        reason: str,
        result: "_Findings",
        dry_run: bool,
        record: bool,
    ) -> Verification:
        """Rotate the segment: keep the journal as ``chain.broken-<n>.jsonl``, start one pinning the files.

        With ``record``, one ``artifact-edit {chain: "broken", files, reason}``
        is recorded in the new segment; a guarded run's check records its
        scope stop instead.
        """
        number = 1 + max([0, *self._broken_numbers()])
        broken_name = "chain.broken-%d.jsonl" % number if journal.raw is not None else None
        broken_sha = sha256_bytes(journal.raw) if journal.raw is not None else None
        result.broken = {"files": list(files), "reason": reason, "broken_file": broken_name}
        detail = {"chain": "broken", "files": list(files), "reason": reason}
        line = _integrity_record(self.workspace, detail) if record else None
        if line is not None:
            result.records.append(line)
        if dry_run:
            return result.done(dry_run)
        loose = _loose_nodes(journal.raw)
        known = _known_files(_replay([n for n in loose if ws.is_int(n.get("seq"))])) if loose else []
        known = sorted(set(known) | {str(n["file"]) for n in loose if isinstance(n.get("file"), str)})
        seqs = [n["seq"] for n in loose if ws.is_int(n.get("seq"))]
        if head and ws.is_int(head.get("seq")):
            seqs.append(head["seq"])
        start = max([0, *seqs])
        # The kept segments as they are now: an altered one was found above and
        # is pinned as found, so the next verify does not break again for it.
        preserved = self._preserved_now()
        if broken_name is not None:
            os.replace(self.workspace.chain_path, self._path(broken_name))
            preserved[broken_name] = broken_sha
        self._cached = None
        ops = [
            _Op(
                "segment",
                extra={
                    "segment": number,
                    "reason": reason,
                    "broken_file": broken_name,
                    "broken_sha": broken_sha,
                    "preserved": preserved,
                    "pins": self._pins(known),
                },
            )
        ]
        if line is not None:
            ops.append(_Op("append", ws.INTERVENTIONS_FILE, build=_stamped(line)))
        self._commit(ops, base=(start, broken_sha or "", number))
        return result.done(dry_run)

    def _preserved_problem(self, first: Mapping[str, Any]) -> str:
        """The first rotated segment that differs from the hash ``first`` (the segment node) pinned, or "".

        A segment node pins the one it rotated (``broken_file``,
        ``broken_sha``) and every one kept before it (``preserved``): the
        evidence of earlier breaks, which the guarded digest leaves out.
        """
        pinned: Dict[str, Any] = dict(_mapping(first.get("preserved")))
        broken = first.get("broken_file")
        if isinstance(broken, str) and broken:
            pinned[broken] = first.get("broken_sha")
        for name in sorted(pinned):
            if not _BROKEN.match(name):
                continue
            if _file_sha(self._path(name)) != pinned[name]:
                return name
        return ""

    def _preserved_now(self) -> Dict[str, Any]:
        """Every rotated segment kept now, by its sha."""
        found: Dict[str, Any] = {}
        for number in self._broken_numbers():
            name = "chain.broken-%d.jsonl" % number
            found[name] = _file_sha(self._path(name))
        return found

    def _broken_numbers(self) -> List[int]:
        found = []
        with contextlib.suppress(OSError):
            for name in os.listdir(self.workspace.dir):
                match = _BROKEN.match(name)
                if match:
                    found.append(int(match.group(1)))
        return found

    # -- the public sections ---------------------------------------------

    def verify(self, dry_run: bool = False) -> Verification:
        """Section 2's verification; with ``dry_run`` nothing is written (``status``, ``doctor``)."""
        return self._check("verify", dry_run)

    def chain_check(self, mark: Optional[Mark]) -> Optional[Dict[str, Any]]:
        """After a guarded run: ``{chain: "broken", files}`` when the records were touched, else None.

        The journal is verified (record files and rotated segments only) and
        ``mark`` -- the last node :func:`chain_mark` noted at capture -- must
        still be in it, with the head there and covering every node after it.
        On a break the segment is rotated with no ``artifact-edit``: the
        caller records the stop as ``scope-stop``.
        """
        found = self._check("chain", dry_run=False, record_break=False, mark=mark)
        if found.broken is not None:
            return {"chain": "broken", "files": list(found.broken["files"])}
        if mark is None:
            return None
        journal = self._journal()
        segment = int(journal.nodes[0].get("segment") or 0) if journal.nodes else -1
        kept = segment == mark.segment and any(
            node["seq"] == mark.seq and digest == mark.hash
            for node, digest in zip(journal.nodes, journal.hashes, strict=True)
        )
        if kept:
            return None
        present, head = self._read_head()
        self._break(
            journal,
            head if present else None,
            ["chain.jsonl"],
            "a node noted before the run is gone",
            _Findings(),
            dry_run=False,
            record=False,
        )
        return {"chain": "broken", "files": ["chain.jsonl"]}

    def commit(
        self,
        appends: Sequence[Tuple[str, Callable[[int, str], Dict[str, Any]]]] = (),
        next_record: Optional[Callable[[int, str], Dict[str, Any]]] = None,
        late: Sequence[Tuple[str, Optional[str]]] = (),
    ) -> List[Dict[str, Any]]:
        """One commit: each ``(file, build)`` of ``appends`` as a record line, then ``next.json``.

        ``build(seq, prev_hash)`` returns the record, which carries its
        node's ``seq`` and ``prev_hash``. ``late`` are tracked writes the
        hook could not journal (file, sha), committed first as ``late``
        nodes. An interrupted commit is settled first, and a broken segment
        rotated.
        """
        self._check("prepare", dry_run=False)
        written: List[Dict[str, Any]] = []
        if late:
            written += self._ensure_and_commit(
                [_Op("replace", name, adopt=True, sha=sha) for name, sha in late], late=True
            )
        ops = [_Op("append", name, build=_as_line(build)) for name, build in appends]
        if next_record is not None:
            ops.append(_Op("replace", ws.NEXT_FILE, build=_as_text(next_record)))
        written += self._ensure_and_commit(ops)
        return written

    def append_record(self, name: str, build: Callable[[int, str], Dict[str, Any]]) -> Dict[str, Any]:
        """Append one record to the JSONL file ``name``; the record as written."""
        nodes = self.commit([(name, build)])
        return json.loads(nodes[-1]["line"])

    def write_tracked(self, relative: str, text: Optional[str], write: Callable[[], None]) -> None:
        """The write hook's commit: journal ``relative`` as a ``replace`` and do ``write`` as its step 3.

        ``text`` None is a removal: the ``replace`` carries ``sha256: null``.
        """
        self._check("prepare", dry_run=False)
        if text is None:
            op = _Op("replace", relative, write=write, removes=True)
        else:
            op = _Op("replace", relative, build=lambda _s, _h: text, write=write)
        self._ensure_and_commit([op])

    def _ensure_and_commit(self, ops: List[_Op], late: bool = False) -> List[Dict[str, Any]]:
        if not ops:
            return []
        journal = self._journal()
        if not journal.nodes:
            segment, base = self._genesis_base()
            return self._commit([segment, *ops], base=base, late=late)[1:]
        return self._commit(ops, late=late)


class _Findings:
    """What a check has found so far."""

    def __init__(self) -> None:
        self.broken: Optional[Dict[str, Any]] = None
        self.edits: List[Dict[str, Any]] = []
        self.settled = False
        self.reanchored = False
        self.rebuilt = False
        self.reanchors: List[int] = []
        self.records: List[Dict[str, Any]] = []

    def done(self, dry_run: bool) -> Verification:
        return Verification(
            self.broken,
            list(self.edits),
            self.settled,
            self.reanchored,
            self.rebuilt,
            list(self.reanchors),
            list(self.records),
            dry_run,
        )


def _head_problem(
    head: Optional[Dict[str, Any]], journal: _Journal, segment: int, workspace: ws.Workspace
) -> Tuple[str, Optional[int]]:
    """Why the head does not cover the journal ("" when it does), and the index of the node it covers."""
    if head is None:
        return "the head cannot be read", None
    if head.get("workflow") != workspace.workflow:
        return "the head names another workflow", None
    if head.get("segment") != segment:
        return "the head names another segment", None
    seq, digest = head.get("seq"), head.get("hash")
    if not ws.is_int(seq):
        return "the head holds no seq", None
    first, last = journal.nodes[0]["seq"], journal.nodes[-1]["seq"]
    if seq > last:
        return "the journal lost nodes the head covers", None
    if seq < first:
        return "the head is older than the segment", None
    index = seq - first
    if journal.hashes[index] != digest:
        return "the journal's node %d is not the one the head covers" % seq, None
    return "", index


def _mark_of(journal: _Journal) -> Optional[Mark]:
    if not journal.nodes or journal.problem:
        return None
    return Mark(int(journal.nodes[0].get("segment") or 0), journal.nodes[-1]["seq"], journal.hashes[-1])


def _stamped(record: Dict[str, Any]) -> Callable[[int, str], str]:
    """A ``build`` that gives ``record`` its node's ``seq`` and ``prev_hash``."""

    def build(seq: int, prev_hash: str) -> str:
        return record_line(_with_link(record, seq, prev_hash))

    return build


def _with_link(record: Mapping[str, Any], seq: int, prev_hash: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in record.items():
        out[key] = value
        if key == "schema":
            out["seq"], out["prev_hash"] = seq, prev_hash
    if "seq" not in out:
        out = {"seq": seq, "prev_hash": prev_hash, **out}
    return out


def _as_line(build: Callable[[int, str], Dict[str, Any]]) -> Callable[[int, str], str]:
    return lambda seq, prev: record_line(build(seq, prev))


def _as_text(build: Callable[[int, str], Dict[str, Any]]) -> Callable[[int, str], str]:
    return lambda seq, prev: json.dumps(build(seq, prev), indent=2, ensure_ascii=False) + "\n"


def _integrity_record(workspace: ws.Workspace, detail: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schema": SCHEMA,
        "ts": ws.utcnow(),
        "workflow": workspace.workflow,
        "kind": ARTIFACT_EDIT,
        "stage": None,
        "detected_by": "records.verify",
        "detail": redact_value(detail),
        "reason": None,
        "session_id": workflow_mod.session_id() or None,
    }


def linked(record: Mapping[str, Any]) -> Callable[[int, str], Dict[str, Any]]:
    """A ``build`` for :meth:`Held.commit` that gives ``record`` its node's ``seq`` and ``prev_hash``."""
    return lambda seq, prev: _with_link(record, seq, prev)


# --------------------------------------------------------------------------- module-level sections


def verify(workspace: ws.Workspace, dry_run: bool = False) -> Verification:
    """Lock, verify, release. ``dry_run`` writes nothing: what the read-only commands show.

    ``observe`` verifies through :meth:`Held.verify` in its own lock section;
    this is for a caller with nothing else to do under the lock.
    """
    with locked(workspace) as held:
        return held.verify(dry_run=dry_run)


def chain_mark(workspace: ws.Workspace) -> Optional[Mark]:
    """The journal's last node, read without the lock: what a guarded run notes at capture."""
    return _mark_of(_read_journal(workspace.chain_path))


def chain_check(workspace: ws.Workspace, mark: Optional[Mark]) -> Optional[Dict[str, Any]]:
    """After a guarded run (no git): ``{chain: "broken", files}`` when the records were touched, else None.

    For ``stage_runner``: capture :func:`chain_mark` before the run, call
    this after it, and on a detail end the run as a scope stop of kind
    ``protected`` with that detail. The segment has been rotated already.
    """
    with locked(workspace) as held:
        return held.chain_check(mark)


def append(workspace: ws.Workspace, name: str, record: Mapping[str, Any]) -> Dict[str, Any]:
    """Lock and append one ``record`` to the JSONL file ``name``, with its node's link; the record written."""
    if name not in JSONL_RECORDS:
        raise ValueError("%s is not a JSONL record file" % name)
    with locked(workspace) as held:
        return held.append_record(name, linked(record))


def fallback(
    workspace: ws.Workspace,
    *,
    stage: str,
    seat: str,
    from_: Mapping[str, Any],
    to: Mapping[str, Any],
    failure_class: str,
    error: str,
    sent: Mapping[str, Any],
    diversity: str,
    job: Optional[str] = None,
    phase: str = "run",
    attempts: int = 1,
) -> Dict[str, Any]:
    """Append one ``fallbacks.jsonl`` line (section 5): a seat handed from one provider to another.

    T4 calls it; ``error`` is stored redacted. Counted as no intervention.
    ``phase`` (``run``, or ``preflight`` for a seat ``start`` replaced) and
    ``attempts`` (the runs made on the from-seat; 0 at preflight) are T4's
    additive keys under schema 1; ``to`` is always a mapping.
    """
    record = {
        "schema": SCHEMA,
        "ts": ws.utcnow(),
        "workflow": workspace.workflow,
        "stage": stage,
        "seat": seat,
        "phase": phase,
        "attempts": int(attempts),
        "from": dict(from_),
        "to": dict(to),
        "failure_class": failure_class,
        "error": ws.redact(str(error or "")),
        "sent": dict(sent),
        "diversity": diversity,
        "job": job,
    }
    return append(workspace, ws.FALLBACKS_FILE, record)


# --------------------------------------------------------------------------- the write hook


#: Tracked writes the hook made with the lock busy: journaled by the next ``conclude``.
_late: List[Tuple[str, str, str, str]] = []


def _workflow_of(path: str) -> Optional[Tuple[ws.Workspace, str]]:
    """The 2.0 workflow directory ``path`` is in, as a workspace, and ``path`` relative to it."""
    directory = os.path.dirname(path)
    while True:
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        if os.path.basename(parent) == ws.WORKFLOWS and os.path.lexists(
            os.path.join(directory, ws.WORKFLOW_MARKER)
        ):
            container = os.path.dirname(parent)
            root = _BOUND.get(_key(directory)) or os.path.dirname(container)
            workspace = ws.Workspace(root, container, os.path.basename(directory))
            relative = os.path.relpath(path, directory).replace(os.sep, "/")
            return workspace, relative
        directory = parent


def _warn(text: str) -> None:
    with contextlib.suppress(Exception):
        sys.stderr.write("dev-orchestra: %s\n" % text)
        sys.stderr.flush()


def _hook(path: str, text: Optional[str], write: Callable[[], None]) -> None:
    """Journal a tracked write (``text`` None: a removal) under the lock; any other is made as it is."""
    found = _workflow_of(path)
    if found is None or not tracked(found[1]) or getattr(_local, "in_hook", False):
        write()
        return
    workspace, relative = found
    if getattr(_local, "held", 0):
        # This thread holds a records lock already: it cannot be taken again.
        write()
        _late.append((workspace.root, workspace.container, workspace.workflow, relative))
        return
    _local.in_hook = True
    try:
        try:
            with locked(workspace) as held:
                held.write_tracked(relative, text, write)
        except RecordsBusy as exc:
            write()
            _warn("%s: %s was written and is journaled later" % (exc, relative))
            _late.append((workspace.root, workspace.container, workspace.workflow, relative))
        except RecordsError as exc:
            write()
            _warn("%s was written without a journal node: %s" % (relative, exc))
    finally:
        _local.in_hook = False


def install() -> None:
    """Journal every tracked ``ws.write_json`` / ``ws.write_text`` from now on.

    Called once per process, by ``commands.main`` and ``worker.main``.
    """
    ws.set_write_hook(_hook)


def uninstall() -> None:
    """Remove the hook :func:`install` set; the tests' cleanup."""
    if ws.write_hook() is _hook:
        ws.set_write_hook(None)


def take_late(workspace: ws.Workspace) -> List[Tuple[str, Optional[str]]]:
    """The tracked writes of ``workspace`` the hook could not journal, as (file, sha now); taken once.

    ``conclude`` commits them as nodes marked ``late: true``.
    """
    mine: List[Tuple[str, Optional[str]]] = []
    for entry in list(_late):
        _root, container, workflow, relative = entry
        if _key(container) == _key(workspace.container) and workflow == workspace.workflow:
            _late.remove(entry)
            mine.append((relative, _file_sha(os.path.join(workspace.dir, *relative.split("/")))))
    return mine
