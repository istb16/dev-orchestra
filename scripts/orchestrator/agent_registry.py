"""Every seat of the configuration as an agent, with one id each (experimental, #439).

The seats are the four run roles and their tiers, the code panel, the design
panel that runs, and the judges whose blocks are set. ``agent_id`` is the one
place an id is made, and ``agents`` the one place each seat is named:
``agent list`` and ``agent show`` read them, and later commands are to use
the same ids.

Only reads the configuration, and imports no provider: the registry runs the
user's adapters, which ``cli_agent`` asks about.
"""

from __future__ import annotations

import difflib
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import instructions as instructions_mod
from . import ledger
from . import optimization as opt_mod
from .config import LoadedConfig, RunTimeout, review_timeout, run_timeout
from .config_common import (
    INSTRUCTION_ROLES,
    KNOWN_ROLES,
    RISK_JUDGE_ROLE,
    UNITS_JUDGE_ROLE,
    WRITE_ROLES,
    is_valid_reviewer_id,
)
from .config_seats import role_seats

#: The kinds of agent, the part of an id before the colon.
ROLE = "role"
TIER = "tier"
CODE_REVIEWER = "code-reviewer"
DESIGN_REVIEWER = "design-reviewer"
JUDGE = "judge"

#: The judges' role blocks, in the order they are listed.
JUDGE_BLOCKS = (RISK_JUDGE_ROLE, UNITS_JUDGE_ROLE)

#: What each role block's seat does; a tier does what its role does.
DOES = {
    "orchestrator": "orchestrate",
    "architect": "design",
    "implementer": "implement",
    "review_fixer": "fix",
    RISK_JUDGE_ROLE: "judge",
    UNITS_JUDGE_ROLE: "judge",
}

#: What a reviewer of each panel does.
REVIEW_DOES = {CODE_REVIEWER: "code review", DESIGN_REVIEWER: "design review"}

#: The ``budgets`` keys each role block's seat spends; a tier spends its role's.
BUDGET_KEYS = {
    "architect": ("architect", "architect_questions"),
    "implementer": ("implementer",),
    "review_fixer": ("review_fixer",),
    RISK_JUDGE_ROLE: ("risk_judge",),
    UNITS_JUDGE_ROLE: ("units_judge",),
}

WRITE = "write"
READ_ONLY = "read-only"


def agent_id(kind: str, name: str) -> str:
    """``<kind>:<name>``: ``role:architect``, ``tier:implementer.light``, ``code-reviewer:#2``."""
    return "%s:%s" % (kind, name)


class Candidate(NamedTuple):
    """Another model a seat may run on: a role's tier, or a reviewer's high-risk model."""

    #: The tier's agent id; None for a high-risk model.
    id: Optional[str]
    provider: Any
    family: Any


class Instructions(NamedTuple):
    """What a seat's instructions come to, without their text."""

    present: bool
    chars: int
    #: Each ``instructions.Source``; a seat's own reads ``reviewers.<agent name>``.
    sources: Tuple[instructions_mod.Source, ...]


class Agent(NamedTuple):
    """One seat as an agent: what ``agent list`` and ``agent show`` describe.

    Holds no instruction text, no option value and no reviewer id that is not
    used as the name. ``seat_spec`` gives back the seat itself.
    """

    id: str
    name: str
    kind: str
    does: str
    specialty: Any
    provider: Any
    family: Any
    version: Any
    candidates: Tuple[Candidate, ...]
    permission: str
    timeout: RunTimeout
    budgets: Dict[str, Any]
    instructions: Instructions
    #: The sorted names of a mapping ``options``.
    options: Tuple[str, ...]
    #: The role block of a role, tier or judge; "" for a reviewer.
    block: str = ""
    #: A tier's key as written.
    tier: Any = None
    #: A tier's role's agent id.
    of: Optional[str] = None
    #: ``code`` or ``design`` for a reviewer; "" otherwise.
    panel: str = ""
    #: A reviewer's index in its panel, non-mappings counted.
    position: int = -1
    #: A reviewer's ``when`` (``optimization.condition_label``), None for ``always``.
    when: Optional[str] = None
    #: A reviewer's ``ReviewerOrigin.label()``.
    origin: Optional[str] = None
    #: A design reviewer copied from the code panel.
    from_code_panel: Optional[bool] = None


def _model(spec: Dict[str, Any]) -> Tuple[Any, Any]:
    """``(family, version)`` of a seat, ``default`` and ``latest`` where unset."""
    model = spec.get("model")
    if model is None:
        return "default", "latest"
    if not isinstance(model, dict):
        return model, model
    return model.get("family", "default"), model.get("version", "latest")


def _options(spec: Dict[str, Any]) -> Tuple[str, ...]:
    options = spec.get("options")
    return tuple(sorted(str(key) for key in options)) if isinstance(options, dict) else ()


def _budgets(settings: Dict[str, Any], block: str) -> Dict[str, Any]:
    return {key: settings.get(key) for key in BUDGET_KEYS.get(block, ())}


def _instructions(resolved: instructions_mod.Resolved, seat_role: str = "") -> Instructions:
    """``resolved`` without its text; a seat's own source renamed to ``seat_role``."""
    sources = tuple(
        source if source.role in INSTRUCTION_ROLES or not seat_role else source._replace(role=seat_role)
        for source in resolved.sources
    )
    return Instructions(bool(resolved.text), len(resolved.text), sources)


_NO_INSTRUCTIONS = Instructions(False, 0, ())


def _role_agents(loaded: LoadedConfig, budgets: Dict[str, Any]) -> List[Agent]:
    """The run roles, each followed by its tiers."""
    found: List[Agent] = []
    seats = role_seats(loaded.data, KNOWN_ROLES)
    for seat in seats:
        role = seat.role
        family, version = _model(seat.spec)
        agent = Agent(
            agent_id(ROLE, role),
            role,
            ROLE,
            does=DOES[role],
            specialty="general",
            provider=seat.spec.get("provider"),
            family=family,
            version=version,
            candidates=(),
            permission=WRITE if role in WRITE_ROLES else READ_ONLY,
            timeout=run_timeout(loaded, role),
            budgets=_budgets(budgets, role),
            instructions=_instructions(instructions_mod.resolve(loaded, role)),
            options=_options(seat.spec),
            block=role,
        )
        if seat.kind == "role":
            candidates = tuple(
                Candidate(
                    agent_id(TIER, "%s.%s" % (role, tier.tier)),
                    tier.spec.get("provider"),
                    _model(tier.spec)[0],
                )
                for tier in seats
                if tier.kind == "tier" and tier.role == role
            )
            found.append(agent._replace(candidates=candidates))
        else:
            name = "%s.%s" % (role, seat.tier)
            found.append(
                agent._replace(id=agent_id(TIER, name), name=name, kind=TIER, tier=seat.tier, of=agent.id)
            )
    return found


def _judge_agents(loaded: LoadedConfig, budgets: Dict[str, Any]) -> List[Agent]:
    """The judges whose blocks are mappings; a ``model_tiers`` under one gives nothing."""
    found: List[Agent] = []
    for seat in role_seats(loaded.data, JUDGE_BLOCKS):
        if seat.kind != "role":
            continue
        family, version = _model(seat.spec)
        found.append(
            Agent(
                agent_id(JUDGE, seat.role),
                seat.role,
                JUDGE,
                does=DOES[seat.role],
                specialty="general",
                provider=seat.spec.get("provider"),
                family=family,
                version=version,
                candidates=(),
                permission=READ_ONLY,
                timeout=run_timeout(loaded, seat.role),
                budgets=_budgets(budgets, seat.role),
                instructions=_NO_INSTRUCTIONS,
                options=_options(seat.spec),
                block=seat.role,
            )
        )
    return found


def reviewer_names(panel: Sequence[Any]) -> Dict[int, str]:
    """Each mapping seat's agent name, by its index in ``panel``.

    The configured id when it is a valid one, ``<id>#<place>`` for a second
    seat with the same id, and ``#<place>`` for anything else -- a missing,
    empty, non-string or invalid id. ``<place>`` is 1-based, as ``reviewer
    list`` numbers the seat. ``#`` is in no valid id, so a made name never
    takes a configured one.
    """
    names: Dict[int, str] = {}
    seen = set()
    for index, reviewer in enumerate(panel):
        if not isinstance(reviewer, dict):
            continue
        place = index + 1
        reviewer_id = reviewer.get("id")
        if not is_valid_reviewer_id(reviewer_id):
            names[index] = "#%d" % place
        elif reviewer_id in seen:
            names[index] = "%s#%d" % (reviewer_id, place)
        else:
            names[index] = reviewer_id
            seen.add(reviewer_id)
    return names


def code_panel(loaded: LoadedConfig) -> List[Any]:
    """The code panel's seats; none when the panel is not a list."""
    return loaded.reviewers() if isinstance(loaded.data.get("reviewers"), list) else []


def _reviewer_agents(loaded: LoadedConfig, design: bool) -> List[Agent]:
    panel = loaded.design_reviewers() if design else code_panel(loaded)
    kind = DESIGN_REVIEWER if design else CODE_REVIEWER
    seat_prefix = "design_reviewers" if design else "reviewers"
    timeout = review_timeout(loaded)
    found: List[Agent] = []
    for index, name in reviewer_names(panel).items():
        reviewer = panel[index]
        origin = loaded.design_reviewer_origin(index) if design else loaded.reviewer_origin(index)
        risk_model = reviewer.get("high_risk_model")
        candidates = ()
        if isinstance(risk_model, dict):
            candidates = (Candidate(None, reviewer.get("provider"), risk_model.get("family", "default")),)
        family, version = _model(reviewer)
        when = opt_mod.condition_label(reviewer)
        resolved = instructions_mod.for_seat(loaded, reviewer, design)
        found.append(
            Agent(
                agent_id(kind, name),
                name,
                kind,
                does=REVIEW_DOES[kind],
                specialty=reviewer.get("role", "general"),
                provider=reviewer.get("provider"),
                family=family,
                version=version,
                candidates=candidates,
                permission=READ_ONLY,
                timeout=timeout,
                budgets={},
                instructions=_instructions(resolved, "%s.%s" % (seat_prefix, name)),
                options=_options(reviewer),
                panel="design" if design else "code",
                position=index,
                when=None if when == opt_mod.WHEN_ALWAYS else when,
                origin=origin.label(),
                from_code_panel=design and not origin.design,
            )
        )
    return found


def agents(loaded: LoadedConfig) -> List[Agent]:
    """Every readable seat: the roles and their tiers, the code panel, the design panel, the judges.

    A broken entry is left out and the rest keep their ids.
    """
    budgets = ledger.budget_settings(loaded.data)
    return [
        *_role_agents(loaded, budgets),
        *_reviewer_agents(loaded, design=False),
        *_reviewer_agents(loaded, design=True),
        *_judge_agents(loaded, budgets),
    ]


def seat_spec(loaded: LoadedConfig, agent: Agent) -> Dict[str, Any]:
    """The seat ``agent`` was made from: the role block, the tier merged onto it, or the reviewer."""
    if agent.panel:
        panel = loaded.design_reviewers() if agent.panel == "design" else code_panel(loaded)
        return panel[agent.position]
    for seat in role_seats(loaded.data, (agent.block,)):
        if seat.kind == ("tier" if agent.kind == TIER else "role") and seat.tier == agent.tier:
            return seat.spec
    return {}


def find(found: Sequence[Agent], text: str) -> Optional[Agent]:
    """The agent whose id is ``text``, or None."""
    return next((agent for agent in found if agent.id == text), None)


def close(found: Sequence[Agent], text: str) -> List[str]:
    """Ids near ``text``: the ones whose name it is, then the closest ids and names."""
    ids = [agent.id for agent in found]
    named = [agent.id for agent in found if agent.name == text]
    near_names = difflib.get_close_matches(text, sorted({agent.name for agent in found}))
    by_name = [agent.id for name in near_names for agent in found if agent.name == name]
    suggested: List[str] = []
    for agent_id_ in [*named, *difflib.get_close_matches(text, ids), *by_name]:
        if agent_id_ not in suggested:
            suggested.append(agent_id_)
    return suggested
