"""The stages of the 2.0 pipeline, in one table: every name a stage goes by.

One stage is spelt several ways, each for a reader that was there first: the
command a human types (``questions ask``), the row ``stage_gate`` checks
(``questions_ask``), the key of ``cast.json`` and of the live marker
(``questions``), the run-log stage the ported 1.x modules read
(``architect_questions``), and the id prefix of a detached job
(``questions-ask``). They were string literals in four modules; here they are
one row, and ``cast.STAGES``, ``stage_gate.STAGES``,
``stage_runner.EVENT_STAGES`` and each stage module's ``DETACHABLE`` (merged
by ``stage_worker.detachable``) are read off it, so a stage added in PR 2 is
added once -- with its handler, in its own module.

Nothing from this package is imported here.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping, NamedTuple, Optional, Tuple


class Stage(NamedTuple):
    """One stage and every name it goes by."""

    #: What a human types after the program name.
    command: str
    #: The row of ``stage_gate.check``; None for a stage PR 1 does not gate yet.
    gate: Optional[str]
    #: Its key in ``cast.json`` (and the live marker's stage); None when it runs no seat.
    cast: Optional[str]
    #: The ``roles.ROLES`` row that sits in its cast seat.
    role: Optional[str]
    #: The 1.x run-log stage its runs record, which ``round_state`` reads.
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
#: so the worker asks ``stage_gate`` again before it runs. ``accept``, ``stop
#: clear`` and ``design approve`` are human gates.
TABLE: Tuple[Stage, ...] = (
    Stage("start", "start", None, None, "start"),
    Stage("questions ask", "questions_ask", "questions", "questioner", "architect_questions", True),
    Stage("questions record", "questions_record", None, None, None),
    Stage("questions answer", "questions_answer", None, None, None),
    Stage("design", "design", "design", "architect", "architect", True),
    Stage("design review", "design_review", "design_review", "design_reviewer", "design_review", True),
    Stage("triage --design", "triage_design", None, None, None),
    Stage("design approve", "design_approve", None, None, "design_approval"),
    Stage("implement", "implement", "implement", "implementer", "implementer", True),
    Stage("unit", "unit", None, None, None, True),
    Stage("test", "test", None, None, "test", True),
    Stage("review", "review", "review", "code_reviewer", "review", True),
    Stage("triage", "triage", None, None, None),
    Stage("fix", "fix", "fix", "fixer", "review_fixer", True),
    Stage("accept", "accept", None, None, "workflow_acceptance"),
    Stage("stop clear", "stop_clear", None, None, None),
)

#: The stages that are no command of the parser: run only by a stage worker.
WORKER_ONLY: Tuple[str, ...] = ("unit",)

#: The rows ``stage_gate.check`` knows.
GATES: Tuple[str, ...] = tuple(s.gate for s in TABLE if s.gate)

#: Each cast stage and the role that sits in it, in pipeline order.
CAST_ROLES: Mapping[str, str] = MappingProxyType(
    {s.cast: s.role for s in TABLE if s.cast is not None and s.role is not None}
)

#: The 1.x event stage each cast stage records.
CAST_EVENTS: Mapping[str, str] = MappingProxyType(
    {s.cast: s.event for s in TABLE if s.cast is not None and s.event is not None}
)

#: The stages ``--detach`` runs in a stage worker, by command name.
DETACHED: Mapping[str, Stage] = MappingProxyType({s.command: s for s in TABLE if s.detachable})


def by_command(command: str) -> Stage:
    """The row of ``command``; ``KeyError`` for a command the table does not hold."""
    for stage in TABLE:
        if stage.command == command:
            return stage
    raise KeyError(command)
