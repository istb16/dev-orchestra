"""Offline provider used by the test suite and by ``--dry-run``.

Never touches the network or a real CLI. Responses come from, in order:

1. inside ``$DEV_ORCHESTRA2_MOCK_DIR``: ``<role>.by-marker.json``, ``{substring:
   reply}``, for the first substring the prompt contains; then a file named
   ``<role>.txt`` (for a run launched with a role), else ``<mode>.txt``
2. ``$DEV_ORCHESTRA2_MOCK_RESPONSE``
3. a built-in stub that echoes what was requested; the fix checker's says that
   every id it was asked about is fixed, and it takes neither ``<mode>.txt``
   nor 2, which are a reviewer's

``$DEV_ORCHESTRA2_MOCK_FAIL`` makes a run fail and ``$DEV_ORCHESTRA2_MOCK_DELAY``
makes it take a measurable amount of time. ``$DEV_ORCHESTRA2_MOCK_SUSPENDED``
makes it report that many seconds of sleep on top of what it measured.

Resuming, for the tests of an architect continuing its session:
``$DEV_ORCHESTRA2_MOCK_SESSION`` is the session id every run reports (a new
UUID otherwise), ``$DEV_ORCHESTRA2_MOCK_CONTEXT_TOKENS`` its context size, and
``$DEV_ORCHESTRA2_MOCK_RESUME`` makes a resumed run fail the way the real CLI
does for a missing session (``reject``) or stall (``stall``).
``$DEV_ORCHESTRA2_MOCK_COST_USD`` is the cost a run reports (``0.0``
otherwise), as it is on every run: nothing is added up. A test resuming a
session sets it to the chain total a real CLI would report for that run.
``$DEV_ORCHESTRA2_MOCK_TRACE`` names a file each run appends one JSON line to:
its mode, command, directory, the session it resumed and the prompt's length and sha256; a run
launched with a role adds the role and the environment a child would get
(the push guard's keys with their values, and every name).

The mock declares the push guard's sandbox and allows every option, so a
writing role reaches it; it starts no process, and ``verified`` never clears
it, so a writing role runs on it only under ``verified.probing()``.

Edits, for the tests of 2.0's guarded writing runs: a run launched with a
role, inside ``verified.probing()`` only, reads ``<role>.edits.json`` from
``$DEV_ORCHESTRA2_MOCK_DIR`` -- ``{"files": {path: text}, "commit": bool,
"touch": [paths], "delete": [paths], "rename": {old: new}, "chmod": {path:
mode}, "symlink": {path: target}}`` -- and does to ``cwd`` what a writing role
could: writes each file, touches each path (appending nothing, then setting
its times), deletes, renames, changes modes, makes links, and with ``commit``
commits everything. Probing is a context of this process
that no variable and no argument can set, so the knob cannot reach a run
outside a test that asked for it. Each path must stay inside ``cwd`` once
resolved, through no link; one that does not is refused (``MockEditError``)
before anything is written.

``$DEV_ORCHESTRA2_MOCK_ACTIVITY`` is the tool lines a run reports to the
installed activity sink, ``|``-separated; ``<marker>=>line`` reports a line
only from a run whose prompt contains the marker.

A writing role's built-in reply ends with ``## Conflicts`` / ``None.``, as a
writing report must (T4); ``$DEV_ORCHESTRA2_MOCK_NO_CONFLICTS`` leaves it out,
and ``<role>.reminder.txt`` is the reply to the one reminder run, which applies
no ``<role>.edits.json`` (a reminder only prints the report again).
``$DEV_ORCHESTRA2_MOCK_HOLD`` names a file a run waits for before it answers.

Failures by class, for the fallback tests (T4 plan, "Expected
``fallbacks.jsonl`` sequences"): ``$DEV_ORCHESTRA2_MOCK_FAILURES`` names a
JSON file of ``{provider: [class, ...]}``; each run of that provider (the
mock's ``name``, so a subclass registered as a user adapter has its own
script) takes the first class off its list, under the file's lock, and fails
as that class would (:data:`SCRIPTED`): ``auth``, ``missing``, ``quota``,
``timeout``, ``stall``, ``crash``, ``unparsed`` (an ok run whose reply no
reader can parse) and ``quota-after-edit`` (the role's edits are made, then
the run fails as ``quota``). An empty list, or none, runs as usual.
``$DEV_ORCHESTRA2_MOCK_AUTH`` is a JSON object of ``{provider: status}``
:meth:`MockProvider.auth_probe` answers with (``ok`` otherwise), and no run is
made for it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from .. import activity, prompts, push_guard, verified
from .. import roles as roles_mod
from .. import workspace as ws
from ..clocks import Stopwatch
from ..execution import EXIT_IDLE_STALL
from .base import (
    AUTH_OK,
    MISSING_EXIT,
    AuthProbe,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
    RunResult,
    Usage,
)

#: Asking for this family raises, so tests can exercise the resolution-failure
#: path on a machine with no provider CLI installed at all.
UNRESOLVABLE_FAMILY = "unresolvable"


class MockProvider(Provider):
    name = "mock"
    display_name = "Mock (offline)"
    executable = "mock"

    fallback_models = (
        ModelCandidate("mock-small", "small", "mock-small", "builtin-fallback"),
        ModelCandidate("mock-large", "large", "mock-large", "builtin-fallback"),
    )
    fallback_updated = "2026-09-10"

    #: Set by tests to force a failure without touching the environment.
    fail = False
    supports_resume = True
    #: Imitates Claude: ``$DEV_ORCHESTRA2_MOCK_COST_USD`` is read as a chain
    #: total, set so by each test (the mock reports it unchanged).
    resume_cost_cumulative = True
    #: Records argv and env and runs nothing; every option is allowed.
    push_guard_sandbox = True
    #: Starts no process, so it has no sandbox to lack on any platform.
    sandbox_platforms = None
    #: What a scripted ``auth`` and ``quota`` failure print (:data:`SCRIPTED`).
    auth_rejection_patterns = (r"mock: authentication rejected",)
    quota_patterns = (r"mock: usage limit reached",)

    def which(self) -> Optional[str]:
        return "mock"

    def auth_probe(self, timeout: int = 60) -> AuthProbe:
        """``$DEV_ORCHESTRA2_MOCK_AUTH``'s status for this provider, ``ok`` otherwise; no run is made."""
        raw = os.environ.get("DEV_ORCHESTRA2_MOCK_AUTH")
        try:
            found = json.loads(raw) if raw else {}
        except ValueError:
            found = {}
        status = found.get(self.name) if isinstance(found, dict) else None
        if not isinstance(status, str) or not status:
            return AuthProbe(AUTH_OK, "the mock needs no credential")
        return AuthProbe(status, "mock: the probe was told to report %s" % status)

    def version(self) -> "tuple[Optional[str], Optional[str]]":
        return "mock 0", None

    def auth_status(self) -> "tuple[str, str]":
        return "present", "no credentials required"

    def _discover_models(self) -> List[ModelCandidate]:
        return list(self.fallback_models)

    def resolve_latest(self, family: str) -> ResolvedModel:
        if family == UNRESOLVABLE_FAMILY:
            raise ModelResolutionError("mock: %r cannot be resolved (by design)" % family)
        value = family or "mock-small"
        return ResolvedModel(self.name, value, "latest", value, value, "builtin-fallback")

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        return ["mock", mode, resolved.argument or "default", *self.option_args(options), *extra_args]

    def read_only_enforcement(self) -> Dict[str, Any]:
        return {
            "status": "verified",
            "mechanism": "runs nothing (offline mock)",
            "detail": "no CLI is started",
        }

    def resume_support(self, root: str) -> Dict[str, Any]:
        return {"status": "verified", "detail": "runs nothing (offline mock)"}

    def resume_args(self, session_id: str) -> List[str]:
        return ["--resume=%s" % session_id]

    def _launch(
        self,
        prompt: str,
        mode: str,
        cwd: str,
        model_spec: Optional[Dict[str, str]] = None,
        timeout: int = 1800,
        extra_args: Sequence[str] = (),
        env: Optional[Dict[str, str]] = None,
        options: Optional[Dict[str, Any]] = None,
        idle_timeout: Optional[float] = None,
        resume_session: Optional[str] = None,
        command_kwargs: Optional[Dict[str, Any]] = None,
    ) -> RunResult:
        watch = Stopwatch()
        started = time.monotonic()
        watch.start()

        resolved = self.resolve_model(model_spec)
        command = self.command_line(
            mode, resolved, cwd, extra_args, options, resume_session, **(command_kwargs or {})
        )
        role = (command_kwargs or {}).get("role")
        child_env = self._child_env(env) if role else None
        _trace(mode, command, resume_session, prompt, role, child_env, self.name, cwd)
        # Before the delay and every early return, so a test can watch a
        # running job's activity, and a failed run's.
        sink = activity.current()
        lines = _mock_activity(prompt)
        if sink is not None and lines:
            sink.add(activity.Activity(lines, None))
        time.sleep(_mock_delay())
        # Measured the way ``execution.execute`` measures a real child, with a
        # simulated sleep added to the duration and excluded from the charge.
        elapsed = time.monotonic() - started
        simulated = _mock_suspended()
        duration, suspended = elapsed + simulated, watch.read(elapsed) + simulated
        resume = os.environ.get("DEV_ORCHESTRA2_MOCK_RESUME") if resume_session is not None else None
        if resume == "reject":
            # The shape the real CLI gives a session that does not exist: no
            # output, a zero usage it still reports, and a new id it discards.
            return RunResult(
                False,
                1,
                "",
                "No conversation found with session ID: %s" % resume_session,
                command,
                duration,
                resolved,
                usage=Usage(
                    input_tokens=0,
                    output_tokens=0,
                    cache_read_tokens=0,
                    cache_write_tokens=0,
                    cost_usd=0.0,
                    source="mock",
                    prompt_chars=len(prompt),
                ),
                session_id=str(uuid.uuid4()),
                resume_rejected=True,
                suspended=suspended,
            )
        session = {"session_id": _mock_session(), "context_tokens": _mock_context(prompt)}
        if resume == "stall":
            return RunResult(
                False,
                EXIT_IDLE_STALL,
                "",
                "no output (mock stall)",
                command,
                duration,
                resolved,
                stalled=True,
                usage=_mock_usage(prompt, ""),
                suspended=suspended,
                **session,
            )
        scripted = _scripted_failure(self.name)
        if scripted:
            if scripted == QUOTA_AFTER_EDIT and role and verified.is_probing():
                _apply_edits(role, cwd)
            return _scripted_result(
                scripted, command, duration, resolved, suspended, session, self.executable
            )
        if self.fail or _should_fail(prompt):
            return RunResult(
                False, 1, "", "mock failure", command, duration, resolved, suspended=suspended, **session
            )
        _hold()
        response = _canned_response(mode, role, prompt)
        # A reminder run only prints the report again: the edits are the first run's.
        if role and verified.is_probing() and prompts.CONFLICTS_REMINDER not in prompt:
            _apply_edits(role, cwd)
        return RunResult(
            True,
            0,
            response,
            "",
            command,
            duration,
            resolved,
            usage=_mock_usage(prompt, response),
            suspended=suspended,
            **session,
        )


def _mock_session() -> str:
    return os.environ.get("DEV_ORCHESTRA2_MOCK_SESSION") or str(uuid.uuid4())


def _mock_context(prompt: str) -> Optional[int]:
    raw = os.environ.get("DEV_ORCHESTRA2_MOCK_CONTEXT_TOKENS")
    if raw:
        try:
            return int(raw)
        except ValueError:
            return None
    return len(prompt) // 4


#: How much of the end of each prompt a trace line keeps.
TRACE_TAIL_CHARS = 2000


def _trace(
    mode: str,
    command: Sequence[str],
    resume_session: Optional[str],
    prompt: str,
    role: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    provider: str = "mock",
    cwd: str = "",
) -> None:
    path = os.environ.get("DEV_ORCHESTRA2_MOCK_TRACE")
    if not path:
        return
    line: Dict[str, Any] = {
        "mode": mode,
        "command": list(command),
        "resume_session": resume_session,
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8", "surrogateescape")).hexdigest(),
        "cwd": cwd,
        "provider": provider,
        # What the prompt ends with: a retry's format reminder is appended last.
        "prompt_tail": prompt[-TRACE_TAIL_CHARS:],
    }
    if role is not None:
        line["role"] = role
        guarded = env or {}
        line["env_guard"] = {name: guarded.get(name) for name in push_guard.GUARD_SET}
        line["env_names"] = sorted(guarded)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


def _mock_usage(prompt: str, response: str) -> Usage:
    """Deterministic counts derived from the text, so totals are assertable.

    Four characters per token is only a rule of thumb, which is exactly why no
    real adapter estimates: here the number just has to be reproducible.

    The tool counts are a *measured zero*, which is what this provider honestly
    observed: it started no CLI, so nothing called a tool. That is deliberately
    not the same as the ``None`` a provider that cannot say reports, and the
    difference is what the CLI tests read.
    """
    return Usage(
        input_tokens=max(len(prompt) // 4, 1),
        output_tokens=max(len(response) // 4, 1),
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=_mock_cost(),
        source="mock",
        prompt_chars=len(prompt),
        tool_uses=0,
        tool_uses_by_name={},
        tool_output_chars=0,
    )


def _mock_cost() -> float:
    """The cost a run reports, from ``DEV_ORCHESTRA2_MOCK_COST_USD``; 0.0 otherwise."""
    raw = os.environ.get("DEV_ORCHESTRA2_MOCK_COST_USD")
    if raw:
        try:
            return float(raw)
        except ValueError:
            return 0.0
    return 0.0


def _mock_delay() -> float:
    """Seconds to stay alive for, from ``DEV_ORCHESTRA2_MOCK_DELAY``.

    The only reason this exists: a test that wants to catch a detached worker
    *while it is running* -- to reset the budgets under it, or cancel it --
    needs the worker to still be there when the parent looks. A mock run is
    otherwise over before the job file has settled. An unreadable or negative
    value means no delay rather than an error, since this is a test knob and
    failing the run would say nothing useful about the run.
    """
    raw = os.environ.get("DEV_ORCHESTRA2_MOCK_DELAY")
    if not raw:
        return 0.0
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return 0.0


def _mock_suspended() -> float:
    """Seconds of sleep to simulate, from ``DEV_ORCHESTRA2_MOCK_SUSPENDED``.

    Added to the run's duration and reported as suspended, so the charge stays
    what was measured: the only way to show the runtime budget excluding sleep
    without sleeping a machine. Anything but a finite, non-negative number
    means no simulated sleep, as for ``_mock_delay``.
    """
    raw = os.environ.get("DEV_ORCHESTRA2_MOCK_SUSPENDED")
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(value) or value < 0:
        return 0.0
    return value


def _mock_activity(prompt: str) -> List[str]:
    """The tool lines ``DEV_ORCHESTRA2_MOCK_ACTIVITY`` asks a run to report.

    Entries are separated by ``|``. One written ``<marker>=>line`` applies
    only to a run whose prompt contains the marker, as for
    ``DEV_ORCHESTRA2_MOCK_FAIL``, so each reviewer can get its own lines.
    """
    raw = os.environ.get("DEV_ORCHESTRA2_MOCK_ACTIVITY")
    if not raw:
        return []
    lines: List[str] = []
    for entry in raw.split("|"):
        marker, arrow, line = entry.partition("=>")
        if not arrow:
            lines.append(entry)
        elif marker and marker in prompt:
            lines.append(line)
    return lines


#: The scripted class that makes the role's edits before it fails as ``quota``.
QUOTA_AFTER_EDIT = "quota-after-edit"

#: What each scripted failure class returns: (ok, exit, stdout, stderr, timed out, stalled).
SCRIPTED: Dict[str, "tuple[bool, int, str, str, bool, bool]"] = {
    "auth": (False, 1, "", "mock: authentication rejected (401 unauthorized)", False, False),
    "quota": (False, 1, "", "mock: usage limit reached", False, False),
    QUOTA_AFTER_EDIT: (False, 1, "", "mock: usage limit reached", False, False),
    "timeout": (False, 124, "", "mock: hit its deadline", True, False),
    "stall": (False, EXIT_IDLE_STALL, "", "no output (mock stall)", False, True),
    "crash": (False, 1, "", "mock: crashed", False, False),
    "unparsed": (True, 0, "mock: a reply nobody can read\n", "", False, False),
}


def _scripted_failure(name: str) -> str:
    """The next class ``$DEV_ORCHESTRA2_MOCK_FAILURES`` holds for provider ``name``.

    It is taken off the list; "" for none.
    """
    path = os.environ.get("DEV_ORCHESTRA2_MOCK_FAILURES")
    if not path:
        return ""
    with ws.file_lock(path):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return ""
        queue = data.get(name) if isinstance(data, dict) else None
        if not isinstance(queue, list) or not queue:
            return ""
        found = str(queue.pop(0))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
    return found


def _scripted_result(
    kind: str,
    command: Sequence[str],
    duration: float,
    resolved: ResolvedModel,
    suspended: float,
    session: Dict[str, Any],
    executable: str,
) -> RunResult:
    """The run a scripted failure class gives; ``missing`` is a CLI that was never started."""
    if kind == "missing":
        return RunResult(False, MISSING_EXIT, "", "mock: CLI not installed", [executable], 0.0, invoked=False)
    if kind not in SCRIPTED:
        raise MockEditError("unknown scripted failure %r" % kind)
    ok, code, stdout, stderr, timed_out, stalled = SCRIPTED[kind]
    return RunResult(
        ok,
        code,
        stdout,
        stderr,
        command,
        duration,
        resolved,
        timed_out=timed_out,
        stalled=stalled,
        suspended=suspended,
        usage=_mock_usage("", stdout),
        **session,
    )


def _should_fail(prompt: str) -> bool:
    """``DEV_ORCHESTRA2_MOCK_FAIL=1`` fails everything; any other value fails
    only runs whose prompt contains it (e.g. one reviewer id)."""
    marker = os.environ.get("DEV_ORCHESTRA2_MOCK_FAIL")
    if not marker:
        return False
    if marker in ("1", "true", "all"):
        return True
    return marker in prompt


class MockEditError(RuntimeError):
    """An edits file that asks for a path outside the run's directory, or is malformed."""


#: The identity a mock commit is made with, given on the command line so no
#: configuration of the test machine is read or needed.
_COMMIT_IDENTITY = (
    "-c",
    "user.name=mock",
    "-c",
    "user.email=mock@example.invalid",
    "-c",
    "commit.gpgsign=false",
)


def _edits(role: str) -> Optional[Dict[str, Any]]:
    """``<role>.edits.json`` from ``$DEV_ORCHESTRA2_MOCK_DIR``, or None when there is none."""
    directory = os.environ.get("DEV_ORCHESTRA2_MOCK_DIR")
    if not directory:
        return None
    path = os.path.join(directory, "%s.edits.json" % role)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise MockEditError("%s is not a JSON object" % path)
    return data


def edit_target(cwd: str, relative: Any) -> str:
    """The absolute path ``relative`` names inside ``cwd``; ``MockEditError`` when it leaves it.

    Refused: anything but a non-empty relative path; a ``..`` step; a step
    that is a link (a symlink, or a junction ``realpath`` sees through); and
    a path that, resolved, is not under ``normcase(realpath(cwd))`` -- the
    comparison is case-folded where the filesystem is, so a case variant of
    a directory outside ``cwd`` does not pass as inside it.
    """
    if not isinstance(relative, str) or not relative.strip():
        raise MockEditError("an edit names no path: %r" % (relative,))
    drive, _rest = os.path.splitdrive(relative)
    # A leading separator is refused on its own: Windows counts "\x" as
    # relative to the current drive, and Python 3.13 no longer calls it absolute.
    if drive or os.path.isabs(relative) or relative.startswith(("/", "\\")):
        raise MockEditError("an edit names an absolute path: %s" % relative)
    parts = [p for p in relative.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise MockEditError("an edit leaves the run's directory: %s" % relative)
    base = os.path.normcase(os.path.realpath(cwd))
    current = os.path.abspath(cwd)
    for part in parts:
        current = os.path.join(current, part)
        if os.path.islink(current) or (
            os.path.lexists(current)
            and os.path.normcase(os.path.realpath(current))
            != os.path.normcase(os.path.join(os.path.realpath(os.path.dirname(current)), part))
        ):
            raise MockEditError("an edit goes through a link: %s" % relative)
    resolved = os.path.normcase(os.path.realpath(current))
    if not resolved.startswith(base + os.sep):
        raise MockEditError("an edit leaves the run's directory: %s" % relative)
    return current


def _mapping(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    found = data.get(key) or {}
    if not isinstance(found, dict) or not all(isinstance(v, str) for v in found.values()):
        raise MockEditError("an edits file's %s must be an object of strings" % key)
    return found


def _apply_edits(role: str, cwd: str) -> None:
    """Do what ``<role>.edits.json`` asks to ``cwd``: every path is checked before any is written.

    ``files`` (path -> text), ``touch`` (paths), ``delete`` (paths), ``rename``
    (old -> new), ``chmod`` (path -> ``"755"`` or ``"644"``, POSIX only) and
    ``symlink`` (path -> target, written as given), then ``commit``.
    """
    data = _edits(role)
    if data is None:
        return
    files = _mapping(data, "files")
    touch = data.get("touch") or []
    delete = data.get("delete") or []
    if not isinstance(touch, list) or not isinstance(delete, list):
        raise MockEditError("an edits file's touch and delete must be lists")
    renames = [
        (edit_target(cwd, old), edit_target(cwd, new)) for old, new in _mapping(data, "rename").items()
    ]
    modes = [(edit_target(cwd, path), mode) for path, mode in _mapping(data, "chmod").items()]
    links = [(edit_target(cwd, path), target) for path, target in _mapping(data, "symlink").items()]
    writes = [(edit_target(cwd, path), text) for path, text in files.items()]
    touches = [edit_target(cwd, path) for path in touch]
    deletes = [edit_target(cwd, path) for path in delete]
    for target, text in writes:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    for target in touches:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8"):
            pass
        os.utime(target)
    for target in deletes:
        os.remove(target)
    for old, new in renames:
        os.makedirs(os.path.dirname(new), exist_ok=True)
        os.replace(old, new)
    for target, mode in modes:
        os.chmod(target, int(mode, 8))
    for path, target in links:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)
    if data.get("commit"):
        ws.git(["add", "-A"], cwd)
        ws.git([*_COMMIT_IDENTITY, "commit", "-q", "--no-verify", "-m", "mock %s" % role], cwd)


#: How long :func:`_hold` waits for its file before it gives up.
HOLD_LIMIT_SECONDS = 60.0


class HoldTimeout(RuntimeError):
    """``DEV_ORCHESTRA2_MOCK_HOLD``'s file never appeared: the test that set it failed first."""


def _hold(limit: float = HOLD_LIMIT_SECONDS) -> None:
    """Wait, polling every 50 ms, until the file ``DEV_ORCHESTRA2_MOCK_HOLD`` names exists.

    For a test that must act while a run is in flight (a killed driver,
    say): the run goes on only once the test creates the file. Bounded by
    ``limit`` seconds, then :class:`HoldTimeout`: a test that failed before
    it made the file must fail, not hang the suite.
    """
    path = os.environ.get("DEV_ORCHESTRA2_MOCK_HOLD")
    if not path:
        return
    deadline = time.monotonic() + limit
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            raise HoldTimeout("DEV_ORCHESTRA2_MOCK_HOLD: %s did not appear within %.0f s" % (path, limit))
        time.sleep(0.05)


#: The section a writing role's report ends with, which the default reply carries.
DEFAULT_CONFLICTS = "\n\n## Conflicts\n\nNone.\n"


def _canned_response(mode: str, role: Optional[str] = None, prompt: str = "") -> str:
    """The run's reply: ``<role>.txt``, then ``<mode>.txt``, then the fallbacks.

    The role comes first because two roles share a mode -- the architect and
    the questioner both plan, every reviewer reviews -- and a pipeline test
    needs each to say its own thing from one directory. The architect's
    built-in reply opens with a heading, as a plan must. A writing role's
    reminder run (its prompt carries ``prompts.CONFLICTS_REMINDER``) reads
    ``<role>.reminder.txt`` first. The built-in reply of a writing role ends
    with ``## Conflicts`` / ``None.``, unless ``DEV_ORCHESTRA2_MOCK_NO_CONFLICTS``
    is set. A ``<role>.by-marker.json`` comes before them all. The fix
    checker takes no reply but its own: ``<mode>.txt`` and
    ``DEV_ORCHESTRA2_MOCK_RESPONSE`` are a reviewer's report, which a fix
    check cannot read.
    """
    directory = os.environ.get("DEV_ORCHESTRA2_MOCK_DIR")
    checker = role == "fix_checker"
    if directory:
        marked = _by_marker(directory, role, prompt)
        if marked is not None:
            return marked
        names = ([role] if role else []) + ([] if checker else [mode])
        if role and prompts.CONFLICTS_REMINDER in prompt:
            names.insert(0, "%s.reminder" % role)
        for name in names:
            candidate = os.path.join(directory, "%s.txt" % name)
            if os.path.isfile(candidate):
                with open(candidate, "r", encoding="utf-8", errors="replace") as handle:
                    return handle.read()
    if checker:
        return _all_fixed(prompt)
    inline = os.environ.get("DEV_ORCHESTRA2_MOCK_RESPONSE")
    if inline:
        return inline
    if mode == "review":
        return "NO_FINDINGS\n"
    stub = "[mock %s response]\n" % mode
    if role == "architect":
        # A plan opens with a heading; a reply with none is ``unparsed`` (T4).
        return "# " + stub
    if _writing(role) and not os.environ.get("DEV_ORCHESTRA2_MOCK_NO_CONFLICTS"):
        return stub.rstrip("\n") + DEFAULT_CONFLICTS
    return stub


def _by_marker(directory: str, role: Optional[str], prompt: str) -> Optional[str]:
    """The reply ``<role>.by-marker.json`` holds for the first of its substrings found in ``prompt``."""
    path = os.path.join(directory, "%s.by-marker.json" % role)
    if not role or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        replies = json.load(handle)
    for marker, reply in replies.items():
        if marker in prompt:
            return str(reply)
    return None


def _all_fixed(prompt: str) -> str:
    """A fix check's answer that finds every id its prompt names ``fixed``, and nothing new."""
    asked = re.search(r"^%s(.*)$" % re.escape(prompts.FIX_CHECK_IDS), prompt, re.MULTILINE)
    ids = [item.strip() for item in asked.group(1).split(",") if item.strip()] if asked else []
    verdicts = "".join("- %s: fixed -- mock\n" % item for item in ids)
    return "## Fix check\n%s\n## New problems\nNO_FINDINGS\n" % verdicts


def _writing(role: Optional[str]) -> bool:
    if not role:
        return False
    try:
        return roles_mod.role(role).writes
    except roles_mod.RoleError:
        return False


def build_provider(executable: Optional[str] = None) -> MockProvider:
    return MockProvider(executable)
