"""A user adapter for a writing role that runs on every OS: the tests' stand-in for a cleared CLI.

T2 plan, 4d ("Windows CI coverage"). The mock clears no writing role, ever,
and probing is a context of one process that a child never inherits, so a
detached stage or a unit of ``implement`` -- each a worker process of its own
-- cannot run a writing role on the mock. This adapter can: its clearance is
recorded under ``verified.probing()`` in the test's temp
``DEV_ORCHESTRA2_HOME`` (``helpers.fakewriter_cleared``), which every worker
inherits, and it is bound to ``sys.executable`` (risk R3), a native binary on
every OS. ``sandbox_platforms = None`` lets it run on native Windows, where
claude and codex are refused.

This one file is two things:

* the adapter, copied to ``<home>/providers/fakewriter.py`` and loaded as any
  user adapter is;
* the fake CLI the adapter starts: ``python fakewriter.py run --role R --cwd
  C``. Run as a script it imports nothing from the package (a worker's child
  has none on its path), reads its prompt from stdin, and does to ``C`` what
  ``<R>.edits.json`` in ``$DEV_ORCHESTRA2_MOCK_DIR`` asks.

The edits are the mock's format -- ``{"files": {path: text}, "commit": bool,
"touch": [paths]}``, each path kept inside ``C`` -- with three keys a test
of several processes needs:

* ``"places": {key: edits}`` -- the edits of the run whose directory's name
  holds ``key`` (a unit's worktree is ``<id>-<unit>``), else of ``"*"``;
* ``"wait_for": glob`` -- wait, with a deadline, until ``glob`` matches a
  file before doing anything (``{home}`` is ``$DEV_ORCHESTRA2_HOME``): how a
  test orders two units in two processes without a fixed sleep;
* ``"config": {key: value}`` -- ``git config key value`` in ``C``: in a
  linked worktree that writes the repository's *common* config.

``$FAKEWRITER_SPEC_LOG`` names a directory where the adapter, in the process
that launches the run, writes the run's ``LaunchSpec`` hash (P4).
"""

from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time

#: How long ``wait_for`` waits before the run fails.
WAIT_SECONDS = 180.0

#: The identity a fake commit is made with, so no configuration of the machine is needed.
IDENTITY = [
    "-c",
    "user.name=fakewriter",
    "-c",
    "user.email=fakewriter@example.invalid",
    "-c",
    "commit.gpgsign=false",
]


def _inside(cwd: str, relative: str) -> str:
    """``relative`` under ``cwd``; SystemExit when it is absolute or leaves ``cwd`` once resolved."""
    if (
        not relative
        or os.path.isabs(relative)
        or relative.startswith(("/", "\\"))
        or os.path.splitdrive(relative)[0]
    ):
        raise SystemExit("fakewriter: refused path %r" % relative)
    target = os.path.join(cwd, *relative.replace("\\", "/").split("/"))
    base = os.path.normcase(os.path.realpath(cwd))
    if not os.path.normcase(os.path.realpath(target)).startswith(base + os.sep):
        raise SystemExit("fakewriter: %r leaves the run's directory" % relative)
    return target


def _edits(role: str, cwd: str) -> dict:
    directory = os.environ.get("DEV_ORCHESTRA2_MOCK_DIR") or ""
    path = os.path.join(directory, "%s.edits.json" % role)
    if not directory or not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    places = data.get("places")
    if isinstance(places, dict):
        name = os.path.basename(os.path.normpath(cwd))
        key = next((k for k in places if k != "*" and k in name), "*")
        data = places.get(key) or {}
    return data


def _wait_for(pattern: str) -> None:
    pattern = pattern.replace("{home}", os.environ.get("DEV_ORCHESTRA2_HOME") or "")
    deadline = time.monotonic() + WAIT_SECONDS
    while not glob.glob(pattern):
        if time.monotonic() > deadline:
            raise SystemExit("fakewriter: %s never appeared" % pattern)
        time.sleep(0.05)


def _git(args: list, cwd: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def cli(argv: list) -> int:
    role = argv[argv.index("--role") + 1]
    cwd = argv[argv.index("--cwd") + 1]
    sys.stdin.read()
    data = _edits(role, cwd)
    if data.get("wait_for"):
        _wait_for(str(data["wait_for"]))
    writes = [(_inside(cwd, path), text) for path, text in (data.get("files") or {}).items()]
    touches = [_inside(cwd, path) for path in data.get("touch") or []]
    for target, text in writes:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    for target in touches:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8"):
            pass
        os.utime(target)
    for key, value in (data.get("config") or {}).items():
        _git(["config", key, str(value)], cwd)
    if data.get("commit"):
        _git(["add", "-A"], cwd)
        _git([*IDENTITY, "commit", "-q", "--no-verify", "-m", "fakewriter %s" % role], cwd)
    # A writing report ends with this section (T4); without it the run is refused.
    print("fakewriter %s: done\n\n## Conflicts\n\nNone." % role)
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))


# --------------------------------------------------------------------------- the adapter

from typing import Any, Dict, List, Optional, Sequence  # noqa: E402

from orchestra.providers.base import (  # noqa: E402
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
)

#: What ``version()`` answers: no process is started to ask.
VERSION = "fakewriter 1.0 (test)"


class FakeWriterProvider(Provider):
    name = "fakewriter"
    display_name = "Fake writer (tests)"
    executable = "fakewriter"

    fallback_models = (ModelCandidate("", "default", "fake default", "builtin-fallback"),)
    fallback_updated = "2026-12-15"
    #: Starts the fake CLI under the push guard's environment, and nothing else.
    push_guard_sandbox = True
    #: The fake CLI is Python: it runs wherever the tests do, native Windows included.
    sandbox_platforms = None

    def which(self) -> Optional[str]:
        return sys.executable

    def _version(self) -> "tuple[Optional[str], Optional[str]]":
        return VERSION, None

    def auth_status(self) -> "tuple[str, str]":
        return "present", "no credentials required"

    def resolve_latest(self, family: str) -> ResolvedModel:
        if family in ("", "default"):
            return ResolvedModel(self.name, "default", "latest", None, "fake default", "cli-default")
        raise ModelResolutionError("fakewriter: %r is not a model it knows" % family)

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,
    ) -> List[str]:
        return [sys.executable, os.path.abspath(__file__), "run", "--role", role or mode, "--cwd", cwd]

    def around_launch(self, launch: Any, proceed: Any) -> Any:
        log = os.environ.get("FAKEWRITER_SPEC_LOG")
        if log and launch.role:
            os.makedirs(log, exist_ok=True)
            spec = self.role_launch(launch.role, launch.cwd, launch.options)
            entry = {"role": launch.role, "cwd": launch.cwd, "pid": os.getpid(), "spec": spec.sha256()}
            name = "%d-%d.json" % (time.time_ns(), os.getpid())
            with open(os.path.join(log, name), "w", encoding="utf-8") as handle:
                json.dump(entry, handle)
        return proceed(launch)


def build_provider(executable: Optional[str] = None) -> FakeWriterProvider:
    return FakeWriterProvider(executable)
