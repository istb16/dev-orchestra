"""``doctor``: whether this checkout's 2.0 setup and records are sound.

It lists the Claude Code, Codex and Antigravity CLIs -- and each user adapter
a task's stages use -- one line each: installed, the version, and whether a
credential is present. Whether a credential is accepted is not checked: no
preflight is run, and the built-in adapters make no model call, so ``doctor``
costs nothing (a user adapter's discovery is its own code, which ``start``
runs too). The CLIs are judged the way ``start`` seats a task
(``cast.resolve``): a CLI missing is a problem only when ``start`` would
refuse the task for want of it; a seat moved to another CLI, a credential
not found and one not known are notes.

What is also checked, between workflows, is what no stage looks at by itself:
that the configuration loads clean, that every user adapter was loaded, that
the 2.0 home can be used, that the reply-language hooks are not stale, that
each workflow's records verify (the chain, an edit not yet recorded, a gate
in ``state.json`` with no line in ``approvals.jsonl``), that no range review
left its worktree behind, and that a task cached as merged is still on main.

It reads, and writes nothing but the home's ``merged`` cache (as ``report
metrics`` does). Under a scope stop it makes no git call: the merged check
is skipped, and said to be. Exit 0, or 1 when something is wrong.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Set

from . import cast, claude_hooks, config_policy, home_state, host, metrics, providers, stage_gate, worktrees
from . import config as config_mod
from . import tasks as tasks_mod
from . import workspace as ws
from .console import emit_json, out, plain
from .providers.base import Detection

EXIT_OK = 0
EXIT_PROBLEM = 1

#: The gates whose record in ``state.json`` must have a line in ``approvals.jsonl``:
#: the gate commands' own records (``stage_gate.REWRITES``), but not the tests'.
GATE_LINES = tuple((key, gate) for gate, key in stage_gate.REWRITES.items() if key != stage_gate.TEST_EVENTS)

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


def _config(ctx: Any, found: Findings) -> bool:
    """The configuration's checks; whether it has an error."""
    errors = config_mod.validate_loaded(ctx.loaded)
    for line in errors:
        found.problem("config", line)
    for line in config_policy.file_warnings(ctx.loaded):
        found.note("config", line)
    if not errors:
        found.ok("config", "the configuration is valid")
    return bool(errors)


def _adapters(found: Findings) -> None:
    for left_out in providers.user_provider_errors():
        reason = ws.redact(left_out["error"])
        found.problem("adapters", "%s was not loaded: %s" % (left_out["path"], reason))


#: The built-in CLIs, each given a line whether the configuration uses it or not.
BUILT_IN_CLIS = ("claude", "codex", "agy")

#: How to sign in to each built-in CLI, once.
SIGN_IN: Dict[str, str] = {"claude": "`claude`", "codex": "`codex login`", "agy": "`agy`"}

#: What each credential state is said as.
_CREDENTIAL = {"present": "present", "missing": "not found"}

#: Said of every credential: it is looked for, never tried.
PRESENCE_ONLY = "presence only, not checked with the CLI"


class _Present(cast.Probe):
    """Every registered CLI installed and holding reading: the seats the configuration itself asks for.

    Starts no process. A provider that is not registered is unavailable with
    the reason :class:`cast.Probe` gives, so its blockers are the same in both
    resolutions.
    """

    def detect(self, provider: str) -> Detection:
        if provider not in self._detected:
            try:
                providers.get_provider(provider)
            except Exception as exc:
                self._detected[provider] = Detection(False, error=str(exc))
            else:
                self._detected[provider] = Detection(True)
        return self._detected[provider]

    def enforcement(self, provider: str) -> str:
        return "verified"


def _add(found: Findings, level: str, check: str, text: str) -> None:
    """A line of the CLI checks, redacted: an adapter's detail may carry what looks like a secret."""
    getattr(found, level)(check, ws.redact(text))


def _stage_providers(resolution: cast.Resolution) -> Set[str]:
    return {
        str(entry["provider"])
        for stage in (resolution.cast.get("stages") or {}).values()
        for entry in stage.get("perspectives") or []
    }


def _used_providers(wanted: cast.Resolution, real: cast.Resolution) -> Set[str]:
    """The providers a task's stages seat: as configured, or as ``start`` would seat them here."""
    return _stage_providers(wanted) | _stage_providers(real)


def _listed(used: Set[str]) -> List[str]:
    """The CLIs given a line: the built-ins, then each user adapter in use."""
    extra = []
    for name in sorted(used):
        origin = providers.provider_origin(name)
        if name in BUILT_IN_CLIS or name in providers.OFFLINE or origin is None or origin.kind != "user":
            continue
        extra.append(name)
    return [*BUILT_IN_CLIS, *extra]


def _display(name: str) -> str:
    try:
        return str(providers.get_provider(name).display_name or name)
    except Exception:  # an adapter that cannot be built is named by its provider name
        return name


def _credential_state(detection: Detection) -> str:
    """``present`` or ``missing`` as the adapter says it; anything else ``unknown``.

    A user adapter fills a ``Detection`` itself, so its state may be any value,
    even one that cannot be hashed: it is compared, never looked up.
    """
    state = detection.authenticated
    if isinstance(state, str) and state in _CREDENTIAL:
        return state
    return "unknown"


def _cli_line(name: str, detection: Detection, used: bool) -> "tuple[str, str]":
    """The level and text of the ``cli <name>`` line."""
    display = _display(name)
    if not detection.installed:
        text = "%s not installed (%s)" % (display, detection.error or "no detail")
        if used:
            return "note", text
        return "ok", text + "; not used by the current configuration"
    said = _CREDENTIAL.get(_credential_state(detection), "unknown")
    credentials = "credentials: %s (%s); %s" % (said, detection.auth_detail or "no detail", PRESENCE_ONLY)
    if detection.error:
        text = "%s installed at %s, version unavailable (%s)" % (display, detection.path, detection.error)
        return "note", "%s; %s" % (text, credentials)
    version = detection.version or "version unknown"
    return "ok", "%s installed (%s, %s); %s" % (display, version, detection.path, credentials)


def _sign_in(name: str, detection: Detection) -> Optional[str]:
    """The note for a CLI in use whose credential ``doctor`` cannot see; None when it sees one."""
    if not detection.installed or _credential_state(detection) == "present":
        return None
    if name in SIGN_IN:
        return "%s has no credential doctor can see; sign in once by running %s" % (name, SIGN_IN[name])
    return "%s has no credential doctor can see; sign in with its own CLI (%s)" % (
        name,
        detection.auth_detail or "no detail",
    )


def _clis(ctx: Any, found: Findings, config_failed: bool) -> None:
    """The CLIs, and whether ``start`` would refuse a task for want of one.

    Two resolutions of a task's cast: ``wanted`` with every CLI present, and
    ``real`` with this machine's -- ``start``'s own, without its credential
    preflight. A blocker of ``real`` that ``wanted`` has too comes from the
    configuration: it is said here only when the ``config`` check found no
    error to say it. ``start``'s skips, moves and warnings are notes; the
    bench (a judge's, an approver's seat) is not read.
    """
    probe = cast.Probe()
    wanted = cast.resolve(ctx.loaded, "", _Present())
    real = cast.resolve(ctx.loaded, "", probe)
    skipped = set(real.skipped)
    real_blockers = [line for line in dict.fromkeys(real.problems) if line not in skipped]
    config_blockers = set(wanted.problems) - set(wanted.skipped)
    used = _used_providers(wanted, real)

    listed = _listed(used)
    detected = {name: probe.detect(name) for name in listed}
    for name in listed:
        level, text = _cli_line(name, detected[name], name in used)
        _add(found, level, "cli %s" % name, text)

    for line in real_blockers:
        if line in config_blockers and config_failed:
            continue  # the config check says why
        _add(found, "problem", "seats", line)
    for line in real.skipped:
        _add(found, "note", "seats", line)
    if not real_blockers:
        # ``replaced`` holds the moves ``start`` refuses too: said only when it refuses none.
        for moved in real.replaced:
            said = "%s %s: %s is unavailable (%s); start seats it on %s" % (
                moved["stage"],
                moved["seat"],
                moved["from"]["provider"],
                moved["error"],
                moved["to"]["provider"],
            )
            _add(found, "note", "seats", said)
    for line in real.warnings:
        if line not in wanted.warnings:
            _add(found, "note", "seats", line)

    for name in listed:
        if name in used:
            said = _sign_in(name, detected[name])
            if said:
                _add(found, "note", "credentials", said)


def _home(ctx: Any, found: Findings) -> None:
    try:
        store = ctx.store or home_state.open_store(ctx.root)
    except home_state.HomeStateError as exc:
        found.problem("home", str(exc))
        return
    problem = _home_problem(str(store.base))
    if problem:
        found.problem("home", problem)
        return
    note = "best effort on Windows, where ACLs are not read"
    found.ok("home", "the 2.0 home is usable (%s; %s)" % (store.base, note))


def _home_problem(path: str) -> str:
    """Why ``path`` cannot hold records, "" when it can: nothing is created to find out.

    ``open_store`` only checks where the home is. The nearest part of the path
    that exists must be a directory the user can write in.

    Best effort on Windows: ``os.access`` there reflects only the read-only
    attribute of a directory, not its ACLs, so a directory the user cannot
    write to can pass. No file is created to find out: ``doctor`` stays
    read-only.
    """
    probe = path
    while not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if not os.path.isdir(probe):
        return "the 2.0 home %s cannot be created: %s is not a directory" % (path, probe)
    if not os.access(probe, os.W_OK | os.X_OK):
        return "the 2.0 home %s cannot be written: %s is not writable" % (path, probe)
    return ""


def _hooks(found: Findings) -> None:
    report = claude_hooks.status(host.PLUGIN_ROOT)
    state = str(report.get("status") or "")
    if state == claude_hooks.STATUS_UNREADABLE:
        found.problem("hooks", "the reply-language hooks cannot be checked: %s" % report.get("error"))
    elif state == claude_hooks.STATUS_STALE:
        found.problem("hooks", "the reply-language hooks are %s: run `hooks install`" % state)
    else:
        found.ok("hooks", "hooks status: %s" % state)


def _approval_gates(path: str) -> List[str]:
    return [line["gate"] for line in ws.read_jsonl(path) if isinstance(line.get("gate"), str)]


def _workflow(member: tasks_mod.Member, seen: Dict[str, Any], found: Findings) -> None:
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


def _merged(ctx: Any, group: Dict[str, List[tasks_mod.Member]], found: Findings) -> None:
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
        # A finding report metrics would not use (another ref, a tree no workflow accepted) says nothing.
        if cached is not None and metrics.cache_applies(cached, members, ref):
            if not metrics.cache_holds(ctx.root, cached, main):
                found.problem(
                    "merged",
                    "task %s is cached as merged at %s, which is no longer on %s"
                    % (task, str(cached["merged_sha"])[:7], ref),
                )
                continue
        if not any(tasks_mod.is_accepted(member) for member in members):
            continue
        merged = metrics.merged_of(ctx.root, ctx.store, task, members, ref, main, write=True)
        said = "merged" if merged["merged"] else merged["reason"] or metrics.UNMERGED
        found.ok("merged", "task %s: %s" % (task, said))
        if merged.get("uncached"):
            found.note("merged", "task %s: the merged finding could not be cached (no usable home)" % task)


def _ranges(ctx: Any, found: Findings) -> None:
    """The inert worktrees range reviews left behind: found by marker and by place, with no git call."""
    markers = home_state.range_markers(ctx.store) if ctx.store is not None else []
    for marker, _ in markers:
        if not marker["path"]:
            found.note("ranges", "the range marker %s cannot be read: it is ignored" % marker["file"])
    held = {ws.real_key(str(m["path"])) for m, live in markers if live}
    left = [str(m["path"]) for m, live in markers if not live and os.path.lexists(str(m["path"]))]
    directory = worktrees.units_dir(ctx.root)
    if os.path.isdir(directory) and not ws.is_link(directory):
        for name in sorted(os.listdir(directory)):
            if worktrees.INERT_NAME.match(name):
                left.append(os.path.join(directory, name))
    seen: Dict[str, str] = {}
    for path in left:
        seen.setdefault(ws.real_key(path), path)
    for key, path in seen.items():
        if key not in held:
            text = "%s was left by a range review; the next one removes it, if git lists it" % path
            found.note("ranges", text)


def check(ctx: Any, stopped: bool) -> Findings:
    """Every check, in order; under a stop (``stopped``) the merged check is skipped."""
    found = Findings()
    config_failed = _config(ctx, found)
    _adapters(found)
    _clis(ctx, found, config_failed)
    _home(ctx, found)
    _hooks(found)
    every = tasks_mod.members(ctx.root, ctx.workspace.container)
    seen = metrics.records_of(every)
    for member in every:
        _workflow(member, seen[member.workflow], found)
    if not every:
        found.note("workflows", "no 2.0 workflow here yet")
    _ranges(ctx, found)
    if stopped:
        found.note("merged", MERGED_SKIPPED)
    else:
        _merged(ctx, tasks_mod.by_task(every), found)
    return found


def doctor(ctx: Any, stopped: bool) -> int:
    """``doctor``: 0 when every check passes, 1 when one finds a problem."""
    found = check(ctx, stopped)
    code = EXIT_PROBLEM if found.problems else EXIT_OK
    if ctx.as_json:
        emit_json({"ok": code == EXIT_OK, "problems": found.problems, "checks": found.lines})
        return code
    for line in found.lines:
        # Control characters of what the records say are shown, not sent to the terminal.
        out(plain("%-7s %s: %s" % (line["level"], line["check"], line["text"])))
    out("doctor: %s" % ("ok" if code == EXIT_OK else ws.plural(found.problems, "problem")))
    return code


def doctor_without_context(message: str, as_json: bool, check: str = "config") -> int:
    """``doctor`` when no context opens: exit 1, said under the check it failed (``ContextError.check``).

    That is a configuration that does not load, a workflow id refused, no
    repository here or a home that cannot be opened.
    """
    if as_json:
        line = {"check": check, "level": "problem", "text": message}
        emit_json({"ok": False, "problems": 1, "checks": [line]})
    else:
        out(plain("problem %s: %s" % (check, message)))
        out("doctor: 1 problem")
    return EXIT_PROBLEM
