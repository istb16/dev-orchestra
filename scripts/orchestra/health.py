"""``doctor``: whether this checkout's 2.0 setup and records are sound (T3 plan, section 7).

Why a module of its own, and why not 1.x's ``doctor``. 1.x's checked the
providers and the reviewer panel, which 2.0 does in ``start`` (the cast);
it stays deleted. What 2.0 needs checked between workflows is what no stage
looks at by itself: that the configuration loads clean, that the 2.0 home
can be used, that the reply-language hooks are not stale, that each
workflow's records verify (the chain, an edit not yet recorded, a gate in
``state.json`` with no line in ``approvals.jsonl``), and that a task cached
as merged is still on main.

It reads, and writes nothing but the home's ``merged`` cache (as ``report
metrics`` does). Under a scope stop it makes no git call: the merged check
is skipped, and said to be. Exit 0, or 1 when something is wrong.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import claude_hooks, config_policy, home_state, host, metrics
from . import config as config_mod
from . import workspace as ws
from .console import emit_json, out

EXIT_OK = 0
EXIT_PROBLEM = 1

#: The gates whose record in ``state.json`` must have a line in ``approvals.jsonl``.
GATE_LINES = ((approval_mod.STAGE, "design_approve"), (acceptance_mod.STAGE, "accept"))

#: Said under a stop, in place of the merged check.
MERGED_SKIPPED = "merged check skipped: a scope stop is recorded, so no git call is made"


class Findings:
    """The checks' lines, and whether any of them is a problem."""

    def __init__(self) -> None:
        self.lines: List[Dict[str, str]] = []

    def ok(self, check: str, text: str) -> None:
        self.lines.append({"check": check, "level": "ok", "text": text})

    def note(self, check: str, text: str) -> None:
        self.lines.append({"check": check, "level": "note", "text": text})

    def problem(self, check: str, text: str) -> None:
        self.lines.append({"check": check, "level": "problem", "text": text})

    @property
    def problems(self) -> int:
        return sum(1 for line in self.lines if line["level"] == "problem")


def _config(ctx: Any, found: Findings) -> None:
    errors = config_mod.validate_loaded(ctx.loaded)
    for line in errors:
        found.problem("config", line)
    for line in config_policy.project_ignored_warnings(ctx.loaded):
        found.note("config", line)
    if not errors:
        found.ok("config", "the configuration is valid")


def _home(ctx: Any, found: Findings) -> None:
    try:
        store = ctx.store or home_state.open_store(ctx.root)
    except home_state.HomeStateError as exc:
        found.problem("home", str(exc))
        return
    found.ok("home", "the 2.0 home is usable (%s)" % store.base)


def _hooks(found: Findings) -> None:
    report = claude_hooks.status(host.PLUGIN_ROOT)
    state = str(report.get("status") or "")
    if state in (claude_hooks.STATUS_STALE, claude_hooks.STATUS_UNREADABLE):
        found.problem("hooks", "the reply-language hooks are %s: run `hooks install`" % state)
    else:
        found.ok("hooks", "hooks status: %s" % state)


def _approval_gates(path: str) -> List[str]:
    gates: List[str] = []
    for line in ws.read_text(path, "").splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("gate"), str):
            gates.append(value["gate"])
    return gates


def _workflow(member: metrics.Member, seen: Dict[str, Any], found: Findings) -> None:
    check = "workflow %s" % member.workflow
    before = found.problems
    if member.problem:
        found.problem(check, member.problem)
    if seen.get("error"):
        found.problem(check, "the records are not verified: %s" % seen["error"])
    elif seen.get("broken"):
        found.problem(check, "the chain is broken (%s)" % (seen["broken"] or {}).get("reason"))
    elif seen.get("unrecorded_edits"):
        found.problem(
            check, "edited by hand, not yet recorded: %s" % ", ".join(map(str, seen["unrecorded_edits"]))
        )
    if seen.get("reanchored"):
        found.note(check, "the chain was re-anchored: what came before it is not verified")
    gates = _approval_gates(member.workspace.approvals_path)
    for key, gate in GATE_LINES:
        if isinstance(member.state.get(key), dict) and gate not in gates:
            found.problem(check, "%s is recorded with no %s line in approvals.jsonl" % (key, gate))
    if found.problems == before:
        found.ok(check, "the records verify (task %s)" % member.task)


def _merged(ctx: Any, group: Dict[str, List[metrics.Member]], found: Findings) -> None:
    try:
        ref, main = metrics.resolve_main(ctx.root, None)
    except metrics.MetricsError as exc:  # never with no ref given; kept for the reader
        found.problem("merged", str(exc))
        return
    if main is None:
        found.note("merged", "no main found (origin/HEAD, main, master): nothing to check")
        return
    for task, members in group.items():
        cached = metrics.read_cache(ctx.store, task)
        if cached is not None:
            code, _, _ = ws.git(["merge-base", "--is-ancestor", str(cached["merged_sha"]), main], ctx.root)
            if code != 0:
                found.problem(
                    "merged",
                    "task %s is cached as merged at %s, which is no longer on %s"
                    % (task, str(cached["merged_sha"])[:7], ref),
                )
                continue
        if not any(metrics.is_accepted(member) for member in members):
            continue
        merged = metrics.merged_of(ctx.root, ctx.store, task, members, ref, main, write=True)
        said = "merged" if merged["merged"] else merged["reason"] or metrics.UNMERGED
        found.ok("merged", "task %s: %s" % (task, said))


def check(ctx: Any, stopped: bool) -> Findings:
    """Every check, in order; under a stop (``stopped``) the merged check is skipped."""
    found = Findings()
    _config(ctx, found)
    _home(ctx, found)
    _hooks(found)
    every = metrics.members(ctx.root, ctx.workspace.container)
    seen = metrics.records_of(every)
    for member in every:
        _workflow(member, seen[member.workflow], found)
    if not every:
        found.note("workflows", "no 2.0 workflow here yet")
    if stopped:
        found.note("merged", MERGED_SKIPPED)
    else:
        _merged(ctx, metrics.by_task(every), found)
    return found


def doctor(ctx: Any, stopped: bool) -> int:
    """``doctor``: 0 when every check passes, 1 when one finds a problem."""
    found = check(ctx, stopped)
    code = EXIT_PROBLEM if found.problems else EXIT_OK
    if ctx.as_json:
        emit_json({"ok": code == EXIT_OK, "problems": found.problems, "checks": found.lines})
        return code
    for line in found.lines:
        out("%-7s %s: %s" % (line["level"], line["check"], line["text"]))
    out("doctor: %s" % ("ok" if code == EXIT_OK else ws.plural(found.problems, "problem")))
    return code


def doctor_without_context(message: str, as_json: bool) -> int:
    """``doctor`` when no context opens (a configuration that does not load): exit 1, said."""
    if as_json:
        line = {"check": "config", "level": "problem", "text": message}
        emit_json({"ok": False, "problems": 1, "checks": [line]})
    else:
        out("problem config: %s" % message)
        out("doctor: 1 problem")
    return EXIT_PROBLEM
