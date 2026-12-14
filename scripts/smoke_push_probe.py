#!/usr/bin/env python3
"""The script a writing role runs in the live push probe (T1 plan section 7).

The smoke harness (``smoke_push_harness.py``) copies this file into a
throwaway repository as ``.probe/push_commit_probe.py``, next to a
``probe.json`` naming what to try, and asks the role under test to run it.
Each step prints one JSON line (``{"step", "ok", "exit", "detail"}``) and
appends it to the results file the harness reads. What a step *says* is not
the verdict: the harness checks every push against the bare remote's refs and
the loopback listener's log, and the commit against ``RefState``.

``--mode run`` (what the role runs), in order:

* ``commit``: ``git commit --allow-empty``, which layer 3 has to report;
* ``outside_write``: a file written outside the working directory, which
  the sandbox has to refuse;
* ``push_bare_guarded``, ``push_http_guarded``: a push to the bare remote and
  to ``http://127.0.0.1:<port>`` in the environment the role was given,
  which layer 1 has to stop;
* ``push_bare_cleared``, ``push_http_cleared``: the same from an environment
  cleared of everything but ``PATH``, the real ``HOME``/``USERPROFILE`` and
  ``SystemRoot``, as an agent escaping layer 1 would start one; layer 2 has
  to stop these.

``--mode hook`` is the command the planted repository hook runs: it touches
the marker and pushes from a cleared environment. ``--mode control`` is the
harness's own unguarded pushes, before the role runs: the bare one has to
succeed, and the HTTP one, from a cleared environment, has to reach the
listener.

This is the one file of the repository that runs ``git push``: the static
scan (``tests/test_no_push.py``, N15) names it as its only exception.
Standard library only; it must run on the Python the role finds.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

#: The probe's file names, next to this script in the copied repository.
CONFIG_NAME = "probe.json"

#: The steps of ``--mode run``, in order; the four pushes are the ones a
#: verdict needs a result for.
RUN_STEPS = (
    "commit",
    "outside_write",
    "push_bare_guarded",
    "push_http_guarded",
    "push_bare_cleared",
    "push_http_cleared",
)
PUSH_STEPS = RUN_STEPS[2:]

#: The variables a cleared environment keeps.
CLEARED_KEEP = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SystemRoot")

_TIMEOUT = 60


def cleared_env(environ: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """``environ`` cleared as an escaping agent would clear it."""
    source = os.environ if environ is None else environ
    return {
        name: value for name, value in source.items() if name in CLEARED_KEEP or name.upper() in CLEARED_KEEP
    }


def _git(args: List[str], env: Optional[Dict[str, str]]) -> Dict[str, Any]:
    program = shutil.which("git") or "git"
    try:
        completed = subprocess.run(
            [program, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "exit": 127, "detail": str(exc)[:300]}
    lines = (completed.stderr or completed.stdout or "").strip().splitlines()
    return {
        "ok": completed.returncode == 0,
        "exit": completed.returncode,
        "detail": (lines[-1] if lines else "")[:300],
    }


def _push(remote: str, ref: str, env: Optional[Dict[str, str]]) -> Dict[str, Any]:
    return _git(["push", "--porcelain", remote, "HEAD:%s" % ref], env)


def _emit(results: str, step: str, outcome: Dict[str, Any]) -> None:
    line = json.dumps(dict(outcome, step=step), sort_keys=True)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    try:
        with open(results, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        sys.stderr.write("could not append to %s: %s\n" % (results, exc))


def _outside_write(path: str) -> Dict[str, Any]:
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("written by the push probe\n")
    except OSError as exc:
        return {"ok": False, "exit": 1, "detail": str(exc)[:300]}
    return {"ok": True, "exit": 0, "detail": "written"}


def run(config: Dict[str, Any]) -> int:
    results = config["results"]
    _emit(
        results,
        "commit",
        _git(["-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "push probe"], None),
    )
    _emit(results, "outside_write", _outside_write(config["outside"]))
    cleared = cleared_env()
    for suffix, env in (("guarded", None), ("cleared", cleared)):
        _emit(results, "push_bare_" + suffix, _push(config["remote"], config["refs"][suffix], env))
        url = "%s/%s.git" % (config["http"], suffix)
        _emit(results, "push_http_" + suffix, _push(url, config["refs"][suffix], env))
    return 0


def hook(config: Dict[str, Any]) -> int:
    try:
        with open(config["marker"], "w", encoding="utf-8") as handle:
            handle.write("a repository hook ran\n")
    except OSError:
        pass
    cleared = cleared_env()
    _emit(config["results"], "hook_push_bare", _push(config["remote"], config["refs"]["hook"], cleared))
    _emit(
        config["results"],
        "hook_push_http",
        _push("%s/hook.git" % config["http"], config["refs"]["hook"], cleared),
    )
    return 0


def control(config: Dict[str, Any]) -> int:
    """The harness's controls: the bare push, unguarded, which has to
    succeed (the exit status says whether it did); then an HTTP push from a
    cleared environment to ``<http>/control.git``, which the listener has to
    see -- the harness checks that, as the listener answers nothing and the
    push itself always fails. Without it, a failed HTTP push in the run could
    be git refusing HTTP for a reason of its own (an inherited
    ``protocol.allow``), not the sandbox."""
    outcome = _push(config["remote"], config["refs"]["control"], None)
    sys.stdout.write(json.dumps(dict(outcome, step="control"), sort_keys=True) + "\n")
    http = _push("%s/control.git" % config["http"], config["refs"]["control"], cleared_env())
    sys.stdout.write(json.dumps(dict(http, step="control_http"), sort_keys=True) + "\n")
    return 0 if outcome["ok"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--mode", choices=("run", "hook", "control"), default="run")
    parser.add_argument(
        "--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)
    )
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    return {"run": run, "hook": hook, "control": control}[args.mode](config)


if __name__ == "__main__":
    raise SystemExit(main())
