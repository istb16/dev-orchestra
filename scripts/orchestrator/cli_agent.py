"""``agent list`` and ``agent show``: every seat of the configuration as an agent (experimental, #439).

The seats and their ids come from ``agent_registry``. This module asks the
providers about them, the way ``doctor`` does, and says what it found. It
loads the configuration unvalidated and writes nothing.

``--fast`` asks no CLI: each adapter is still built, and a static
read-only report is read, as ``doctor --fast`` reads it. Without it, each
provider is detected once and each seat's model resolved.

What is echoed goes through ``workspace.redact``, which strips
credential-shaped strings only. Instruction text, option values and a
reviewer id that is not used as the name are never echoed; a value that
should be a string and is not shows as ``[invalid]``.
"""

from __future__ import annotations

import argparse
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

from . import agent_registry as registry
from . import config_policy as policy_mod
from . import doctor, summary
from . import project_state as state_mod
from . import workspace as ws
from .cli_args import _add_command_group, _add_json_flag
from .cli_common import _emit_json, _err, _load_lenient, _out
from .config import LoadedConfig, ReviewerOrigin
from .config_reviewers import DESIGN_PANEL
from .config_seats import same_run
from .providers import (
    WARNED_ENFORCEMENT,
    adapter_failure,
    available_providers,
    describe_exception,
    get_provider,
)

#: What an echoed value that is not a string shows as.
INVALID = "[invalid]"

#: Said after a design seat copied from the code panel.
COPY_MARK = " (from %s)" % summary.DESIGN_PANEL_SOURCES["code"]


def _text(value: Any) -> str:
    """``value`` redacted, or ``[invalid]`` when it is not a string."""
    return ws.redact(value) if isinstance(value, str) else INVALID


def _safe(line: str) -> str:
    """``line`` with each control character shown as ``?`` (``project_state.plain``, uncut)."""
    return state_mod.CONTROL.sub("?", line)


def _provider_name(agent: registry.Agent) -> str:
    """The name a seat's provider is asked about by: ``[invalid]`` names none."""
    return agent.provider if isinstance(agent.provider, str) else INVALID


# --------------------------------------------------------------------------- providers


class Probes(NamedTuple):
    """What the providers said, by name."""

    #: Each provider's read-only report, or a status of this module's own.
    enforcement: Dict[str, Dict[str, Any]]
    #: ``doctor._describe_role``'s: each provider detected without --fast.
    detections: Dict[str, Any]
    #: ``doctor._describe_role``'s: each provider whose adapter raised.
    adapter_errors: Dict[str, str]
    notes: List[str]


def probe(names: Iterable[str], fast: bool) -> Probes:
    """Ask each provider of ``names`` once.

    Under ``fast`` only the adapter is built, and only a static report read.
    Otherwise ``detect()`` runs too, and the report is read when the CLI is
    there or the report is static.
    """
    probes = Probes({}, {}, {}, [])
    known = set(available_providers())
    for name in sorted(set(names)):
        if name not in known:
            probes.enforcement[name] = {"status": "unknown-provider"}
            continue
        try:
            provider = get_provider(name)
            detection = None if fast else provider.detect()
        except Exception as exc:
            message = describe_exception(exc)
            probes.enforcement[name] = {"status": "error", "detail": message}
            probes.adapter_errors[name] = message
            probes.notes.append(adapter_failure(name, exc))
            continue
        if detection is not None:
            probes.detections[name] = detection
        if type(provider).static_enforcement or (detection is not None and detection.installed):
            try:
                probes.enforcement[name] = dict(provider.read_only_enforcement())
            except Exception as exc:
                message = describe_exception(exc)
                probes.enforcement[name] = {"status": "error", "detail": message}
                probes.notes.append(doctor.enforcement_raised(name, message))
        else:
            probes.enforcement[name] = {"status": "not-checked" if fast else "cli-missing"}
    return probes


def _probe_spec(agent: registry.Agent, spec: Dict[str, Any]) -> Dict[str, Any]:
    """The seat as ``doctor`` is asked about it: no text of it reaches a message unless it is a string."""
    model = spec.get("model")
    shown: Dict[str, Any] = {}
    if isinstance(model, dict):
        shown = {key: _text(model[key]) for key in ("family", "version", "id") if key in model}
    probed: Dict[str, Any] = {"provider": _provider_name(agent), "model": shown}
    if isinstance(spec.get("options"), dict):
        probed["options"] = spec["options"]
    return probed


class Refusals(NamedTuple):
    """The refusals a seat can meet, by ``SeatRun.label``, and how each label's seat is displayed."""

    raw: Dict[str, str]
    provider: Dict[str, str]
    #: ``RawArgs.display`` by label: the words a refusal opens with.
    displays: Dict[str, str]


def refusals(loaded: LoadedConfig) -> Refusals:
    """Every refusal of a read-only seat that came with the project file."""
    return Refusals(
        policy_mod.project_raw_arg_refusals(loaded),
        policy_mod.project_provider_refusals(loaded),
        {entry.label: entry.display for entry in policy_mod.read_only_raw_args(loaded)},
    )


def _refusal_key(loaded: LoadedConfig, agent: registry.Agent, spec: Dict[str, Any], found: Refusals) -> str:
    """The label ``config_policy`` keys this seat's refusals by; "" when it has none.

    A reviewer is keyed by its place in its panel, never by its id: ids repeat
    and may be missing. A design seat copied from the code panel has no label
    of its own and meets the refusals of the code seat it runs as.
    """
    if agent.panel == "code":
        return "reviewers[%d]" % agent.position
    if agent.panel == "design":
        own = "%s[%d]" % (DESIGN_PANEL.reviewers, agent.position)
        if own in found.displays:
            return own
        if not loaded.has_design_panel():
            return "reviewers[%d]" % agent.position
        reviewer_id = str(spec.get("id") or "")
        for index, seat in enumerate(registry.code_panel(loaded)):
            if isinstance(seat, dict) and str(seat.get("id") or "") == reviewer_id:
                return "reviewers[%d]" % index if same_run(spec, seat) else ""
        return ""
    if agent.kind == registry.TIER:
        return "%s.model_tiers.%s" % (agent.block, agent.tier)
    return agent.block


def _safe_refusal(message: Optional[str], agent: registry.Agent, display: Optional[str]) -> Optional[str]:
    """``message`` naming a reviewer by the seat's own name, not by its configured id."""
    if not message or not agent.panel or not display:
        return message
    prefix = "design reviewer" if agent.panel == "design" else "reviewer"
    new = "%s %s" % (prefix, agent.name)
    return "; ".join(
        new + part[len(display) :] if part.startswith(display + ":") else part for part in message.split("; ")
    )


def enforcement_for(
    loaded: LoadedConfig,
    agent: registry.Agent,
    spec: Dict[str, Any],
    probes: Probes,
    fast: bool,
    found: Refusals,
) -> Dict[str, Any]:
    """The ``enforcement`` object of one seat: ``status``, ``detail``, ``line``, ``problems``, ``notes``."""
    if agent.permission == registry.WRITE:
        return {
            "status": "not-needed",
            "detail": "",
            "line": "not needed (writes)",
            "problems": [],
            "notes": [],
        }
    name = _provider_name(agent)
    enforcement = probes.enforcement.get(name) or {}
    status = enforcement.get("status")
    key = _refusal_key(loaded, agent, spec, found)
    display = found.displays.get(key)
    raw = _safe_refusal(found.raw.get(key) if key else None, agent, display)
    live = _safe_refusal(found.provider.get(key) if key else None, agent, display)
    refused: List[str] = [raw] if raw else []
    if not fast and status in WARNED_ENFORCEMENT and live and live not in refused:
        refused.append(live)
    block = "" if agent.panel else agent.block
    found_enforcement = doctor.seat_enforcement(agent.id, name, enforcement, bool(refused), block)
    detail = enforcement.get("detail")
    return {
        "status": _text(status),
        "detail": "" if detail is None else _text(detail),
        "line": ws.redact(doctor.enforcement_line(enforcement)),
        "problems": [ws.redact(line) for line in [*found_enforcement.problems, *refused]],
        "notes": [ws.redact(line) for line in found_enforcement.notes],
    }


def enforcement_text(enforcement: Dict[str, Any]) -> str:
    """How a seat's enforcement reads in ``list`` and ``show``."""
    if enforcement["problems"]:
        return "; ".join(enforcement["problems"])
    status = enforcement["status"]
    if status == "not-needed":
        return "not needed (writes)"
    if status == "cli-missing":
        return "CLI not installed"
    if status == "unknown-provider":
        return "unknown provider"
    return enforcement["line"]


# --------------------------------------------------------------------------- payload


def _origin(loaded: LoadedConfig, agent: registry.Agent) -> ReviewerOrigin:
    if agent.panel == "design":
        return loaded.design_reviewer_origin(agent.position)
    return loaded.reviewer_origin(agent.position)


def _display_seat(spec: Dict[str, Any]) -> Dict[str, Any]:
    """What ``summary.reviewer_marks`` reads of a seat, with what is not a string made ``[invalid]``."""
    shown: Dict[str, Any] = {}
    if "when" in spec:
        shown["when"] = spec["when"]
    relevance = spec.get("relevance")
    if relevance is not None:
        shown["relevance"] = relevance if isinstance(relevance, str) else INVALID
    risk_model = spec.get("high_risk_model")
    if isinstance(risk_model, dict):
        shown["high_risk_model"] = {
            key: value if isinstance(value, str) else INVALID
            for key, value in risk_model.items()
            if key in ("family", "version", "id")
        }
    return shown


def marks(loaded: LoadedConfig, agent: registry.Agent, spec: Dict[str, Any]) -> str:
    """A reviewer's ``reviewer list`` marks, redacted; "" for any other seat."""
    if not agent.panel:
        return ""
    return ws.redact(summary.reviewer_marks(_display_seat(spec), _origin(loaded, agent)))


def _candidate(candidate: registry.Candidate) -> Dict[str, Any]:
    return {
        "id": None if candidate.id is None else ws.redact(candidate.id),
        "provider": _text(candidate.provider),
        "family": _text(candidate.family),
    }


def _source(source: Any) -> Dict[str, Any]:
    row = source._asdict()
    row["role"] = ws.redact(row["role"])
    row["path"] = ws.redact(row["path"])
    row["problem"] = ws.redact(row["problem"])
    return row


class Described(NamedTuple):
    """One agent as the commands show it: its payload, its marks, and the notes it gave."""

    payload: Dict[str, Any]
    marks: str
    notes: List[str]


def describe(
    loaded: LoadedConfig, agent: registry.Agent, probes: Probes, fast: bool, found: Refusals
) -> Described:
    """Every field of ``agent``, built one by one, each echoed string redacted."""
    spec = registry.seat_spec(loaded, agent)
    notes: List[str] = []
    resolved: Optional[str] = None
    resolution = "not-checked"
    model = spec.get("model")
    if not fast and model is not None and not isinstance(model, dict):
        resolution = "unresolvable-model"
    elif not fast:
        problems: List[str] = []
        entry = doctor._describe_role(
            agent.id,
            _probe_spec(agent, spec),
            probes.detections,
            problems,
            probes.adapter_errors,
            0,
            read_only=agent.permission == registry.READ_ONLY,
        )
        resolution = entry["status"]
        if entry.get("resolved") is not None:
            resolved = _text(entry["resolved"])
        notes.extend(ws.redact(problem) for problem in problems)
    payload: Dict[str, Any] = {
        "id": ws.redact(agent.id),
        "name": _text(agent.name),
        "kind": agent.kind,
        "does": agent.does,
        "specialty": _text(agent.specialty),
        "provider": _text(agent.provider),
        "model": {"family": _text(agent.family), "version": _text(agent.version)},
        "resolved": resolved,
        "resolution": resolution,
        "candidates": [_candidate(candidate) for candidate in agent.candidates],
        "permission": agent.permission,
        "enforcement": enforcement_for(loaded, agent, spec, probes, fast, found),
        "timeout": {"seconds": agent.timeout.seconds, "source": agent.timeout.source},
        "budgets": {
            key: value if value is None or ws.is_number(value) else INVALID
            for key, value in agent.budgets.items()
        },
        "instructions": {
            "present": agent.instructions.present,
            "chars": agent.instructions.chars,
            "sources": [_source(source) for source in agent.instructions.sources],
        },
        "options": list(agent.options),
    }
    if agent.panel:
        payload["when"] = None if agent.when is None else ws.redact(agent.when)
        payload["origin"] = agent.origin
        payload["from_code_panel"] = agent.from_code_panel
    if agent.kind == registry.TIER:
        payload["of"] = agent.of
    return Described(payload, marks(loaded, agent, spec), notes)


def _model_text(payload: Dict[str, Any]) -> str:
    model = payload["model"]
    return "%s/%s/%s" % (payload["provider"], model["family"], model["version"])


def list_line(described: Described) -> str:
    """``<id>  <does>  <provider>/<family>/<version>  <specialty>  <permission>[: <enforcement>]<marks>``."""
    payload = described.payload
    permission = payload["permission"]
    if permission == registry.READ_ONLY:
        permission += ": %s" % enforcement_text(payload["enforcement"])
    line = "  ".join([payload["id"], payload["does"], _model_text(payload), payload["specialty"], permission])
    return _safe(line + described.marks + (COPY_MARK if payload.get("from_code_panel") else ""))


def _candidate_text(candidate: Dict[str, Any]) -> str:
    if candidate["id"] is None:
        return "%s/%s (high-risk)" % (candidate["provider"], candidate["family"])
    return "%s (%s/%s)" % (candidate["id"], candidate["provider"], candidate["family"])


def show_lines(described: Described) -> List[str]:
    """The id, then each field as ``  Label: value``."""
    payload = described.payload
    if payload["resolution"] == "ok":
        resolved = "(resolved: %s)" % payload["resolved"]
    else:
        resolved = "(%s)" % payload["resolution"]
    instructions = payload["instructions"]["sources"]
    budgets = payload["budgets"]
    fields = [
        ("Name", payload["name"]),
        ("Kind", payload["kind"]),
        ("Does", payload["does"]),
        ("Specialty", payload["specialty"]),
        ("Model", "%s %s" % (_model_text(payload), resolved)),
        ("Candidates", ", ".join(_candidate_text(c) for c in payload["candidates"]) or "none"),
        ("Permission", payload["permission"]),
        ("Read-only enforcement", enforcement_text(payload["enforcement"])),
        ("Timeout", "%ss (%s)" % (payload["timeout"]["seconds"], payload["timeout"]["source"])),
        ("Budgets", ", ".join("%s=%s" % item for item in budgets.items()) or "none"),
        ("Instructions", "; ".join(summary.describe_instruction(row) for row in instructions) or "none"),
        ("Options", ", ".join(payload["options"]) or "none"),
    ]
    if "origin" in payload:
        copied = COPY_MARK if payload["from_code_panel"] else ""
        fields.append(("When", payload["when"] or "always"))
        fields.append(("Origin", "%s%s" % (payload["origin"], copied)))
    if "of" in payload:
        fields.append(("Of", payload["of"]))
    return [_safe(line) for line in [payload["id"], *("  %s: %s" % field for field in fields)]]


# --------------------------------------------------------------------------- commands


def _described(
    loaded: LoadedConfig, chosen: List[registry.Agent], fast: bool
) -> "tuple[List[Described], List[str]]":
    """Each of ``chosen`` described, and every note, each once and in order."""
    probes = probe((_provider_name(agent) for agent in chosen), fast)
    found = refusals(loaded)
    described = [describe(loaded, agent, probes, fast, found) for agent in chosen]
    notes: List[str] = []
    for line in [*(ws.redact(note) for note in probes.notes), *(n for d in described for n in d.notes)]:
        if line not in notes:
            notes.append(line)
    return described, notes


def _print_notes(notes: List[str]) -> None:
    for line in notes:
        _err(_safe("note: %s" % line))


def cmd_agent_list(args: argparse.Namespace) -> int:
    loaded = _load_lenient(getattr(args, "cwd", None))
    fast = bool(args.fast)
    described, notes = _described(loaded, registry.agents(loaded), fast)
    if args.json:
        _emit_json({"fast": fast, "agents": [d.payload for d in described], "notes": notes})
        return 0
    for each in described:
        _out(list_line(each))
    _print_notes(notes)
    return 0


def cmd_agent_show(args: argparse.Namespace) -> int:
    loaded = _load_lenient(getattr(args, "cwd", None))
    fast = bool(args.fast)
    every = registry.agents(loaded)
    agent = registry.find(every, args.id)
    if agent is None:
        redacted = [a for a in every if ws.redact(a.id) == args.id]
        if len(redacted) > 1:
            _err(ws.redact("ambiguous agent %r: %d seats display this id" % (args.id, len(redacted))))
            return 2
        agent = redacted[0] if redacted else None
    if agent is None:
        close = registry.close(every, args.id)
        message = "unknown agent %r" % args.id
        if close:
            message += "; close: %s" % ", ".join(close)
        _err(_safe(ws.redact(message)))
        return 2
    described, notes = _described(loaded, [agent], fast)
    if args.json:
        _emit_json({"fast": fast, "agent": described[0].payload, "notes": notes})
        return 0
    for line in show_lines(described[0]):
        _out(line)
    _print_notes(notes)
    return 0


def add_agent_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agent_sub = _add_command_group(subparsers, "agent", "show the configured seats as agents (experimental)")
    listing = agent_sub.add_parser("list", help="every seat as an agent, one line each")
    listing.add_argument("--fast", action="store_true", help="skip provider queries")
    _add_json_flag(listing)
    listing.set_defaults(func=cmd_agent_list)

    show = agent_sub.add_parser("show", help="every field of one agent")
    show.add_argument("id", help="the agent's id, as agent list prints it")
    show.add_argument("--fast", action="store_true", help="skip provider queries")
    _add_json_flag(show)
    show.set_defaults(func=cmd_agent_show)
