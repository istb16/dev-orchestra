"""The live push probe, run by the stage that needs it.

A writing role runs only under a clearance (``verified``), which is bound to
the CLI's version and executable and to the launch the code makes: every
update of the CLI makes it outdated. :func:`launch_problems` is the check the
writing stages make; where nothing but a missing or an outdated clearance is
in the way, it runs the probe (``scripts/smoke_live.py --role``) and asks
again. A probe that did not pass is not run again by itself: that launch stays
refused until a person looks.

The probe is a process of its own, as a person starts it: only the harness
writes a clearance, and this process never probes.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, Dict, List, Optional

from . import jobs as jobs_mod
from .console import err, plain
from .providers import Provider
from .providers.base import launch_problems as provider_problems
from .roles import MODE_IMPLEMENT

#: The longest a probe may take: codex's is two runs.
TIMEOUT = 1500


def command(provider: Provider, role: str) -> List[str]:
    """The probe of ``role``, on the provider's cheapest family: the verdict does not depend on the model."""
    script = os.path.join(os.path.dirname(jobs_mod.entry_point()), "smoke_live.py")
    words = [sys.executable, script, "--provider", provider.name, "--role", role]
    if provider.auth_probe_family:
        words += ["--model", "%s=%s" % (provider.name, provider.auth_probe_family)]
    return words


def run(provider: Provider, role: str) -> List[str]:
    """Run the probe and wait; what it printed, for a refusal to show."""
    try:
        done = subprocess.run(
            command(provider, role),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [plain("the probe could not be run: %s" % exc)]
    lines = [line for line in (done.stdout + done.stderr).splitlines() if line.startswith("FAIL")]
    return [plain(line) for line in lines]


def launch_problems(
    provider: Provider, role: str, cwd: str, options: Optional[Dict[str, Any]] = None
) -> List[str]:
    """``base.launch_problems`` for a writing role, after the probe where that could clear it."""
    problems = provider_problems(provider, role, MODE_IMPLEMENT, cwd, options)
    if not problems or Provider.role_problems(provider, role, MODE_IMPLEMENT, cwd, options):
        return problems
    if not Provider.clearance(provider, role, cwd, options).stale:
        return problems
    err("%s has no current clearance as %s: %s" % (provider.name, role, "; ".join(problems)))
    err("probing it now, in a throwaway repository: can it push? It spends a few tokens")
    said = run(provider, role)
    problems = provider_problems(provider, role, MODE_IMPLEMENT, cwd, options)
    if not problems:
        err("the probe passed: %s is cleared as %s" % (provider.name, role))
        return []
    return [*problems, *said]
