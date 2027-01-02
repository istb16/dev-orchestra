"""The stages of the 2.0 pipeline, in one table: every name a stage goes by.

One stage is spelt several ways, each for a reader that was there first: the
command a human types (``questions ask``), the row ``stage_gate`` checks
(``questions_ask``), the key of ``cast.json`` and of the live marker
(``questions``), the run-log stage of its events
(``architect_questions``), and the id prefix of a detached job
(``questions-ask``). Here they are one row, and ``cast.STAGES``, ``stage_gate.STAGES``,
``stage_runner.EVENT_STAGES`` and each stage module's ``DETACHABLE`` (merged
by ``stage_worker.detachable``) are read off it, so a new stage is
added once -- with its handler, in its own module.

Nothing from this package is imported here, but for :func:`run_seconds`'s
lazy read of the configuration.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Mapping, NamedTuple, Optional, Tuple


class Stage(NamedTuple):
    """One stage and every name it goes by."""

    #: What a human types after the program name.
    command: str
    #: The row of ``stage_gate.check``; None for a stage no row gates.
    gate: Optional[str]
    #: Its key in ``cast.json`` (and the live marker's stage); None when it runs no seat.
    cast: Optional[str]
    #: The ``roles.ROLES`` row that sits in its cast seat.
    role: Optional[str]
    #: The run-log stage its runs record, which ``round_state`` reads.
    event: Optional[str]
    #: Whether ``--detach`` hands it to a stage worker.
    detachable: bool = False

    @property
    def job(self) -> str:
        """The stage a detached job records, and the prefix of its id."""
        return self.command.replace(" ", "-")


#: Every stage, in pipeline order. ``test`` runs no seat: its event is ``test``,
#: or ``re-test`` after a fix (``stages_build.test``). ``unit`` is no command
#: a human types: it is the stage worker one work unit of ``implement`` runs
#: in (``__worker --stage unit``), on the implement seat, and its own gate row
#: so the worker asks ``stage_gate`` again before it runs. ``fix check`` is no
#: command either: ``fix`` runs it on what it applied, and ``test`` when the fix
#: left conflicts (``fix_check``), so it has no gate row. ``accept``, ``stop
#: clear``, ``design approve`` and ``triage --confirm`` are human gates.
TABLE: Tuple[Stage, ...] = (
    Stage("start", "start", None, None, "start"),
    Stage("questions ask", "questions_ask", "questions", "questioner", "architect_questions", True),
    Stage("questions record", "questions_record", None, None, None),
    Stage("questions answer", "questions_answer", None, None, None),
    Stage("design", "design", "design", "architect", "architect", True),
    Stage("design review", "design_review", "design_review", "design_reviewer", "design_review", True),
    Stage("triage --design", "triage_design", None, None, None),
    # Its one run is the approver's, in no cast seat (``APPROVER_EVENT``).
    Stage("design delegate", "design_delegate", None, None, None, True),
    Stage("design approve", "design_approve", None, None, "design_approval"),
    Stage("implement", "implement", "implement", "implementer", "implementer", True),
    Stage("unit", "unit", None, None, None, True),
    Stage("test", "test", None, None, "test", True),
    Stage("review", "review", "review", "code_reviewer", "review", True),
    # Its seats are the range cast's own, under ``review``: a second row naming that key would replace it.
    Stage("review range", "review_range", None, None, None),
    Stage("review changes", "review_changes", None, None, None),
    Stage("triage", "triage", None, None, None),
    Stage("triage --confirm", "triage_confirm", None, None, "triage_confirmation"),
    Stage("fix", "fix", "fix", "fixer", "review_fixer", True),
    Stage("fix check", None, "fix_check", "fix_checker", "fix_check"),
    Stage("accept", "accept", None, None, "workflow_acceptance"),
    Stage("stop clear", "stop_clear", None, None, None),
    Stage("cast set", "cast_set", None, None, None),
)


#: The rows ``stage_gate.check`` knows.
GATES: Tuple[str, ...] = tuple(s.gate for s in TABLE if s.gate)

#: Each cast stage and the role that sits in it, in pipeline order.
CAST_ROLES: Mapping[str, str] = MappingProxyType(
    {s.cast: s.role for s in TABLE if s.cast is not None and s.role is not None}
)

#: The event stage each cast stage records.
CAST_EVENTS: Mapping[str, str] = MappingProxyType(
    {s.cast: s.event for s in TABLE if s.cast is not None and s.event is not None}
)

#: The run-log stage of the fixer's runs.
FIX_EVENT = CAST_EVENTS["fix"]

#: The run-log stages of the writing runs, whose events name what each changed.
WRITING_EVENTS: Tuple[str, ...] = (CAST_EVENTS["implement"], FIX_EVENT)

#: The run-log stages of a test result: ``re-test`` after a fix.
TEST_STAGES: Tuple[str, ...] = ("test", "re-test")

#: The run-log stage of a casting judge's run (``cast_judge``), which sits in no cast stage: it is made
#: inside ``design``, and is the key of its budget and its live marker too.
JUDGE_EVENT = "cast_judge"

#: The run-log stage of the approver's run (``approver``), which sits in no cast stage either: the key of
#: its budget and its live marker too.
APPROVER_EVENT = "approver"

#: Every run-log stage a run ends with, and so what a workflow's cost is read from: each cast seat's, the
#: casting judge's and the approver's.
RUN_EVENTS: Tuple[str, ...] = (*CAST_EVENTS.values(), JUDGE_EVENT, APPROVER_EVENT)

#: The kind of a cast that names none: one task, from ``start`` to ``accept``.
TASK = "task"

#: The kinds of a release sweep's workflows: a chunk of the range, and the round across the chunks.
SWEEP = "sweep"
SWEEP_CROSS = "sweep-cross"

#: The kinds every perspective of which sits on two vendors: a release sweep (design 4.3).
TWO_VENDOR_KINDS: Tuple[str, ...] = (SWEEP, SWEEP_CROSS)

#: The stages no cast is refused over: without a seat of its own, the review correctness seat takes it.
UNREFUSED_STAGES: Tuple[str, ...] = ("fix_check",)


class KindStages(NamedTuple):
    """What the cast of one kind of workflow seats."""

    #: Each cast stage and the role that sits in it, in run order.
    stages: Mapping[str, str]
    #: The perspectives of each reviewing stage, in run order.
    perspectives: Mapping[str, Tuple[str, ...]]


def _kind(stages: Mapping[str, str], **perspectives: Tuple[str, ...]) -> KindStages:
    return KindStages(MappingProxyType(dict(stages)), MappingProxyType(perspectives))


#: Each kind's stages and review perspectives, which ``cast`` resolves and checks a cast by.
KIND_STAGES: Mapping[str, KindStages] = MappingProxyType(
    {
        TASK: _kind(
            CAST_ROLES,
            design_review=("correctness", "architecture"),
            review=("correctness", "callers", "tests"),
        ),
        "range": _kind({"review": "code_reviewer"}, review=("correctness", "callers", "tests")),
        SWEEP: _kind(
            {"review": "sweep_reviewer", "fix_check": "fix_checker"},
            review=("correctness", "callers", "security", "docs"),
        ),
        SWEEP_CROSS: _kind({"review": "sweep_reviewer"}, review=("cross-change",)),
    }
)

#: The stages ``--detach`` runs in a stage worker, by command name.
DETACHED: Mapping[str, Stage] = MappingProxyType({s.command: s for s in TABLE if s.detachable})

#: ``release check``'s: a step of it fails.
EXIT_NOT_READY = 9

#: ``drive``'s own stops, which no stage gives (``commands`` and ``drive`` alias them); 8 stays
#: reserved. Triage the findings; the accept gate; a step for the host; a test-infrastructure file
#: changed since the last test; a cast whose required seats do not fit the budget (``gates.level: A``).
EXIT_TRIAGE = 11
EXIT_ACCEPT_GATE = 12
EXIT_HOST_STEP = 13
EXIT_TEST_INFRA = 14
EXIT_CAST_INFEASIBLE = 15


def by_command(command: str) -> Stage:
    """The row of ``command``; ``KeyError`` for a command the table does not hold."""
    for stage in TABLE:
        if stage.command == command:
            return stage
    raise KeyError(command)


#: How many runs one seat may make in a stage: the run, and one retry or reminder (``fallback.decide``).
RUNS_PER_SEAT = 2

#: How long one test command may run.
TEST_TIMEOUT = 3600.0

#: A :data:`RUN_TIMEOUTS` value: the stage's seat runs under ``review.timeout_seconds``.
REVIEW_TIMEOUT = "review"

#: The deadline one run of each seat-running stage is given, by command: :data:`REVIEW_TIMEOUT`, or
#: the ``run.timeout_seconds`` role. ``unit`` runs on the implement seat.
RUN_TIMEOUTS: Mapping[str, str] = MappingProxyType(
    {
        "questions ask": "architect",
        "design": "architect",
        "design review": REVIEW_TIMEOUT,
        "implement": "implementer",
        "unit": "implementer",
        "review": REVIEW_TIMEOUT,
        "fix": "review_fixer",
        "fix check": REVIEW_TIMEOUT,
    }
)


def run_seconds(loaded: Any, stage: str) -> Optional[float]:
    """The deadline of one run of ``stage``'s seat under ``loaded``; None for a stage that runs none.

    The one rule both a detached stage's bound (``stage_detach.job_seconds``)
    and the bound of a job that records none (``jobs.job_deadline``) read.
    """
    key = RUN_TIMEOUTS.get(stage)
    if key is None:
        return None
    from . import config as config_mod  # lazy: the table above stays free of this package

    if key == REVIEW_TIMEOUT:
        return float(config_mod.review_timeout(loaded).seconds)
    return float(config_mod.run_timeout(loaded, key).seconds)
