"""``cast.json``: the seats every stage of a workflow runs, decided once at ``start``.

1.x read its reviewers and roles from the configuration at every command, so
a configuration edited mid-workflow -- or a project file arriving with a
branch -- changed who reviewed what between two rounds of one workflow. 2.0
decides the cast once: ``start`` resolves it from the configuration here,
writes it with its digest in the 2.0 home (``home_state``), and every stage
reads its seats from it through :func:`load` and nowhere else. A test
(T2-N8) fails if any other module reads the seat configuration.

The shape is a subset of design 3.1 with every 3.1 key present, empty or
null, so the later tasks fill keys without a migration. T2 writes only the
default cast: every seat is ``source: default``, and :func:`load` refuses any
other source (``ACCEPTED_SOURCES``), so a cast edited to name a ``judge:pre``
or ``host`` seat runs nothing.

Resolution (T2 plan, "cast.json: shape and resolution"):

- questions, design, implement, fix: the role's configured seat;
- design review ``correctness``: the first available ``general`` design
  reviewer, then any, whose provider differs from the design seat's; with
  none, the code panel's seat chosen the same way, borrowed (design 2.2
  asks for another vendor, and a fitted design panel may be one vendor's:
  ``standard``'s is Claude's);
  ``architecture``: an ``architecture`` seat, else the first untaken
  ``general`` one, else the correctness seat's provider and model;
- review ``correctness``: the same against the implement seat; ``tests``:
  a ``test`` seat, else the first untaken ``general`` one, else the
  correctness seat's (so one named-role entry fills every perspective, each
  as its own run), run only when the change is not docs-only.

A seat is available when its CLI is installed with no detection error, and a
reviewer only when its read-only enforcement is held. ``authenticated ==
"missing"`` is a warning, not a refusal: preflight is T4. When no seat of
another vendor is available the correctness seat records ``diversity:
lost`` with ``only <vendor> is available``, and ``start`` warns. Panel
trimming (``optimization``), ``callers``, the fix check and seats chosen by
rule or judge are left out on purpose.
"""

from __future__ import annotations

import hashlib
import json
import os
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import config_v2, home_state, pipeline
from . import roles as roles_mod
from . import workspace as ws
from .config import LoadedConfig
from .providers import HELD_ENFORCEMENT, get_provider
from .providers.base import Detection

SCHEMA = 1
FILE = "cast.json"
#: Where ``start`` freezes the global ``tests.commands``, beside the run's other inputs.
TEST_COMMANDS_FILE = "test-commands.json"

#: The seat sources :func:`load` runs; T2 writes nothing else.
ACCEPTED_SOURCES: Tuple[str, ...] = ("default",)

#: Each stage and the role that sits in it, in pipeline order (``pipeline.TABLE``).
STAGES: Mapping[str, str] = pipeline.CAST_ROLES

#: The perspectives of each reviewing stage, in run order.
PERSPECTIVES: Mapping[str, Tuple[str, ...]] = MappingProxyType(
    {"design_review": ("correctness", "architecture"), "review": ("correctness", "tests")}
)

#: The stage whose seat a reviewing stage's correctness seat must differ from.
DIFFERS_FROM: Mapping[str, str] = MappingProxyType({"design_review": "design", "review": "implement"})

#: The prompt guidance (``review_common`` role key) each perspective is given.
PERSPECTIVE_GUIDANCE: Mapping[str, str] = MappingProxyType(
    {"correctness": "general", "architecture": "architecture", "tests": "test"}
)

#: The reviewer ``role`` a perspective prefers before falling back to ``general``.
_PREFERRED: Mapping[str, str] = MappingProxyType({"architecture": "architecture", "tests": "test"})

#: Why a cast from another home is refused.
ANOTHER_HOME = (
    "this workflow was started under another 2.0 home; run every stage under one home "
    "(native Windows and WSL are two homes)"
)


class CastError(Exception):
    """A cast that cannot be resolved, written or loaded; the CLI exits 2 with its text."""


# --------------------------------------------------------------------------- availability


class Probe:
    """Asks each provider once whether it is installed and holds reading.

    Built on ``get_provider``; a test replaces :meth:`detect` and
    :meth:`enforcement`. A provider that cannot be loaded is not installed.
    """

    def __init__(self) -> None:
        self._detected: Dict[str, Detection] = {}
        self._enforced: Dict[str, str] = {}

    def detect(self, provider: str) -> Detection:
        if provider not in self._detected:
            try:
                self._detected[provider] = get_provider(provider).detect()
            except Exception as exc:
                self._detected[provider] = Detection(False, error=str(exc))
        return self._detected[provider]

    def enforcement(self, provider: str) -> str:
        if provider not in self._enforced:
            try:
                report = get_provider(provider).read_only_enforcement()
                self._enforced[provider] = str((report or {}).get("status") or "")
            except Exception as exc:
                self._enforced[provider] = "error: %s" % exc
        return self._enforced[provider]


def unavailable_reason(seat: config_v2.Seat, probe: Probe) -> str:
    """Why ``seat`` cannot sit now; "" when it can."""
    detection = probe.detect(seat.provider)
    if not detection.installed:
        return "%s is not installed%s" % (seat.provider, ": %s" % detection.error if detection.error else "")
    if detection.error:
        return "%s: %s" % (seat.provider, detection.error)
    if not roles_mod.role(seat.role).writes:
        status = probe.enforcement(seat.provider)
        if status not in HELD_ENFORCEMENT:
            return "%s does not hold a reading run read-only (enforcement: %s)" % (
                seat.provider,
                status or "unknown",
            )
    return ""


# --------------------------------------------------------------------------- resolution


class Resolution(NamedTuple):
    """What :func:`resolve` decided: the cast, what ``start`` warns about, and what refuses it."""

    cast: Dict[str, Any]
    warnings: List[str]
    #: Any entry makes ``start`` exit 2.
    problems: List[str]


def _seat_entry(seat: config_v2.Seat, name: Optional[str]) -> Dict[str, Any]:
    return {
        "name": name,
        "provider": seat.provider,
        "model": dict(seat.model) if seat.model else None,
        "count": 1,
        "required": False,
        "source": "default",
        "fallback": [],
        "est_cost": None,
        "from": seat.source,
        "options": dict(seat.options),
    }


def _stage(role: str, perspectives: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"role": role, "redundancy": {"n": 1, "reason": None, "pick": None}, "perspectives": perspectives}


class _Picker:
    """The available seats of one role, and which of them are taken."""

    def __init__(self, seats: Sequence[config_v2.Seat], probe: Probe, skipped: List[str]) -> None:
        self.seats: List[config_v2.Seat] = []
        for seat in seats:
            why = unavailable_reason(seat, probe)
            if why:
                skipped.append("%s (%s) skipped: %s" % (seat.role, seat.source, why))
            else:
                self.seats.append(seat)
        self.taken: List[int] = []

    def first(self, accept: Callable[[config_v2.Seat], bool], untaken: bool = False) -> Optional[int]:
        for index, seat in enumerate(self.seats):
            if untaken and index in self.taken:
                continue
            if accept(seat):
                return index
        return None

    def take(self, index: int) -> config_v2.Seat:
        self.taken.append(index)
        return self.seats[index]


#: The panel a reviewing stage borrows its correctness seat from when its own has no other vendor.
BORROWS_FROM: Mapping[str, str] = MappingProxyType({"design_review": "code_reviewer"})


def _reviewing_stage(
    stage: str,
    picker: _Picker,
    against: Optional[config_v2.Seat],
    warnings: List[str],
    problems: List[str],
    lender: Optional[_Picker] = None,
) -> Optional[Dict[str, Any]]:
    role = STAGES[stage]
    if not picker.seats:
        problems.append("%s: no available %s seat" % (stage, role))
        return None
    other = against.provider if against is not None else None

    def general(seat: config_v2.Seat) -> bool:
        return seat.perspective == config_v2.GENERAL_PERSPECTIVE

    def differs(seat: config_v2.Seat) -> bool:
        return other is None or seat.provider != other

    found = picker.first(lambda s: general(s) and differs(s))
    if found is None:
        found = picker.first(differs)
    borrowed: Optional[config_v2.Seat] = None
    if found is None and lender is not None and other is not None:
        lent = lender.first(lambda s: general(s) and differs(s))
        if lent is None:
            lent = lender.first(differs)
        if lent is not None:
            borrowed = lender.take(lent)
    diversity = "kept"
    if borrowed is not None:
        correctness_seat = borrowed
    elif found is None:
        diversity = "lost"
        found = picker.first(general)
        if found is None:
            found = 0
        correctness_seat = picker.take(found)
    else:
        correctness_seat = picker.take(found)
    correctness = _seat_entry(correctness_seat, "correctness")
    vendor: Dict[str, Any] = {"differs_from": DIFFERS_FROM[stage], "diversity": diversity}
    if diversity == "lost":
        vendor["note"] = "only %s is available" % correctness_seat.provider
        warnings.append(
            "%s: review diversity lost -- %s (the correctness seat shares the %s seat's vendor)"
            % (stage, vendor["note"], DIFFERS_FROM[stage])
        )
    correctness["vendor"] = vendor
    entries = [correctness]
    for name in PERSPECTIVES[stage][1:]:
        preferred = _PREFERRED[name]
        index = picker.first(lambda s, p=preferred: s.perspective == p, untaken=True)
        if index is None:
            index = picker.first(general, untaken=True)
        seat = picker.take(index) if index is not None else correctness_seat
        entry = _seat_entry(seat, name)
        if name == "tests":
            entry["when"] = "code-changes"
        entries.append(entry)
    return _stage(role, entries)


def resolve(loaded: LoadedConfig, workflow: str, probe: Optional[Probe] = None) -> Resolution:
    """The default cast for ``workflow`` from ``loaded``, or why there is none.

    Every seat problem ``config_v2.seats`` reports for a role the cast uses
    is a problem; so is a stage with no available seat. Starts no CLI beyond
    what ``Provider.detect`` and ``read_only_enforcement`` read.
    """
    probe = probe or Probe()
    view = config_v2.seats(loaded)
    used = set(STAGES.values())
    problems = [p for p in view.problems if p.split(" (", 1)[0] in used]
    warnings: List[str] = []
    skipped: List[str] = []
    stages: Dict[str, Any] = {}
    chosen: Dict[str, config_v2.Seat] = {}
    for stage, role in STAGES.items():
        if stage in PERSPECTIVES:
            continue
        picker = _Picker(view.of(role), probe, skipped)
        if not picker.seats:
            problems.append("%s: no available %s seat" % (stage, role))
            continue
        seat = picker.take(0)
        chosen[stage] = seat
        stages[stage] = _stage(role, [_seat_entry(seat, None)])
    for stage in PERSPECTIVES:
        picker = _Picker(view.of(STAGES[stage]), probe, skipped)
        lends = BORROWS_FROM.get(stage)
        # Its own skips are the lending stage's to report.
        lender = _Picker(view.of(lends), probe, []) if lends else None
        built = _reviewing_stage(stage, picker, chosen.get(DIFFERS_FROM[stage]), warnings, problems, lender)
        if built is not None:
            stages[stage] = built
    for stage in STAGES:
        for entry in (stages.get(stage) or {}).get("perspectives") or []:
            detection = probe.detect(str(entry["provider"]))
            if detection.authenticated == "missing":
                warnings.append(
                    "%s: %s reports no credentials (%s); a run may fail to authenticate"
                    % (stage, entry["provider"], detection.auth_detail or "authentication missing")
                )
    if problems:
        problems.extend(skipped)
    cast = {
        "schema": SCHEMA,
        "workflow": workflow,
        "written_at": None,
        "written_by": "start",
        "tier": "standard",
        "status": "ok",
        "judge_points": {"pre": None, "post": None},
        "ceiling": None,
        "est_total": None,
        "cuts": [],
        "stages": {stage: stages[stage] for stage in STAGES if stage in stages},
    }
    return Resolution(cast, warnings, problems)


def diversity_notes(cast: Dict[str, Any]) -> List[str]:
    """One line per correctness seat that lost review diversity, for ``status`` and ``accept``."""
    notes = []
    for stage in PERSPECTIVES:
        for entry in _perspectives(cast, stage):
            vendor = entry.get("vendor")
            if isinstance(vendor, dict) and vendor.get("diversity") == "lost":
                notes.append("%s %s: diversity lost (%s)" % (stage, entry.get("name"), vendor.get("note")))
    return notes


# --------------------------------------------------------------------------- the file


def cast_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.dir, FILE)


def test_commands_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, TEST_COMMANDS_FILE)


def write(
    workspace: ws.Workspace,
    cast: Dict[str, Any],
    test_commands: Sequence[Sequence[str]],
    store: home_state.Store,
) -> Dict[str, str]:
    """Write ``cast.json`` and the frozen test commands once, and record both digests in the home.

    ``CastError`` when the workflow already has a cast. If the home refuses
    the record, both files are removed again, so no cast is left without its
    digest. Returns the digests recorded (file name -> sha256).
    """
    path = cast_path(workspace)
    commands_path = test_commands_path(workspace)
    workspace.ensure()
    with ws.file_lock(path):
        if os.path.lexists(path):
            raise CastError("the workflow already has %s" % workspace.relative(path))
        written = dict(cast, written_at=ws.utcnow())
        ws.write_json(path, written)
        ws.write_json(commands_path, {"schema": SCHEMA, "commands": [list(c) for c in test_commands]})
        digests = {
            FILE: home_state.file_sha256(path) or "",
            TEST_COMMANDS_FILE: home_state.file_sha256(commands_path) or "",
        }
        try:
            home_state.record_workflow(store, workspace.workflow, digests)
        except home_state.HomeStateError:
            for leftover in (path, commands_path):
                try:
                    ws.remove_file(leftover)
                except OSError:
                    pass
            raise
    return digests


def _verified_json(workspace: ws.Workspace, store: home_state.Store, name: str, path: str) -> Any:
    """The JSON of ``path``, parsed from the very bytes checked against ``start``'s digest.

    Read once: hashing one read and parsing another would let a process that
    can write the repository swap the file between the two. ``CastError``
    when this home has no digest for it (:data:`ANOTHER_HOME`), or when the
    bytes are not the ones recorded. None when they are, but do not parse.
    """
    recorded = home_state.workflow_digests(store, workspace.workflow)
    if recorded is None or name not in recorded:
        raise CastError(ANOTHER_HOME)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        data = None
    if data is None or hashlib.sha256(data).hexdigest() != recorded[name]:
        raise CastError(
            "%s was changed after start: its digest differs from the one in the 2.0 home"
            % workspace.relative(path)
        )
    try:
        return json.loads(data.decode("utf-8-sig"))
    except ValueError:
        return None


def _perspectives(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    stages = cast.get("stages")
    entry = stages.get(stage) if isinstance(stages, dict) else None
    found = entry.get("perspectives") if isinstance(entry, dict) else None
    return [seat for seat in found if isinstance(seat, dict)] if isinstance(found, list) else []


def shape_problems(cast: Any) -> List[str]:
    """What is wrong with a cast read from disk, before anything runs from it."""
    if not isinstance(cast, dict):
        return ["cast.json is not a JSON object"]
    if cast.get("schema") != SCHEMA:
        return ["cast.json has schema %r; this version reads schema %d" % (cast.get("schema"), SCHEMA)]
    stages = cast.get("stages")
    if not isinstance(stages, dict):
        return ["cast.json has no stages"]
    problems: List[str] = []
    for stage, role in STAGES.items():
        entry = stages.get(stage)
        if not isinstance(entry, dict):
            problems.append("cast.json: stage %s is missing" % stage)
            continue
        named = entry.get("role")
        row = roles_mod.ROLES.get(named) if isinstance(named, str) else None
        if row is None or not row.launched:
            problems.append("cast.json: stage %s names %r, which is not a launched role" % (stage, named))
        elif named != role or row.mode != roles_mod.ROLES[role].mode:
            problems.append(
                "cast.json: stage %s names %s (mode %s); it takes %s (mode %s)"
                % (stage, named, row.mode, role, roles_mod.ROLES[role].mode)
            )
        seats = _perspectives(cast, stage)
        if not seats:
            problems.append("cast.json: stage %s has no seat" % stage)
        for seat in seats:
            if seat.get("source") not in ACCEPTED_SOURCES:
                problems.append(
                    "cast.json: a %s seat has source %r; T2 runs only %s seats"
                    % (stage, seat.get("source"), ", ".join(ACCEPTED_SOURCES))
                )
            if not isinstance(seat.get("provider"), str) or not seat.get("provider"):
                problems.append("cast.json: a %s seat names no provider" % stage)
    return problems


def load(workspace: ws.Workspace, store: home_state.Store) -> Dict[str, Any]:
    """The workflow's cast, after every check; ``CastError`` naming the first that fails.

    Refused: no cast; no digest in this home (:data:`ANOTHER_HOME`); a digest
    that differs; a wrong schema; a missing stage; a stage role that is not
    the launched ``ROLES`` row of that stage's mode; a seat whose source is
    not in :data:`ACCEPTED_SOURCES`.
    """
    path = cast_path(workspace)
    if not os.path.lexists(path):
        raise CastError("no cast for workflow %s: run start first" % workspace.workflow)
    data = _verified_json(workspace, store, FILE, path)
    problems = shape_problems(data)
    if problems:
        raise CastError("; ".join(problems))
    return data


def load_test_commands(workspace: ws.Workspace, store: home_state.Store) -> List[List[str]]:
    """The commands ``start`` froze, after their digest is checked; ``CastError`` otherwise."""
    path = test_commands_path(workspace)
    data = _verified_json(workspace, store, TEST_COMMANDS_FILE, path)
    commands = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(commands, list) or not all(
        isinstance(c, list) and c and all(isinstance(w, str) and w for w in c) for c in commands
    ):
        raise CastError("%s holds no usable commands" % workspace.relative(path))
    return [list(c) for c in commands]


def seats(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    """The seats of ``stage`` in run order, from a cast :func:`load` returned."""
    if stage not in STAGES:
        raise CastError("unknown stage %r" % stage)
    return _perspectives(cast, stage)


def seat_label(seat: Dict[str, Any]) -> str:
    """One seat as ``start`` and ``status`` print it: provider/model family, and its name when it has one."""
    model = seat.get("model") if isinstance(seat.get("model"), dict) else {}
    family = (model or {}).get("family") or (model or {}).get("id") or "default"
    name = " (%s)" % seat["name"] if seat.get("name") else ""
    return "%s/%s%s" % (seat.get("provider"), family, name)


def reviewer_of(stage: str, seat: Dict[str, Any]) -> Dict[str, Any]:
    """The reviewer dict ``review_fanout.run_reviews`` takes for one seat of a reviewing stage.

    ``id`` is ``<provider>-<perspective>``; ``role`` is the perspective's
    prompt guidance; ``seat_role`` the stage's ``ROLES`` row, which the run is
    launched as.
    """
    name = str(seat.get("name") or "")
    return {
        "id": "%s-%s" % (seat.get("provider"), name),
        "provider": seat.get("provider"),
        "model": seat.get("model"),
        "options": seat.get("options") or {},
        "role": PERSPECTIVE_GUIDANCE.get(name, "general"),
        "seat_role": STAGES[stage],
        "perspective": name,
    }
