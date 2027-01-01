"""The host 2.0 runs under, and the reply-language hooks it is given: Claude Code only.

Three things the commands need from the host:

- whether a command runs inside a Claude Code session (:func:`in_claude_code`),
  which decides whether the hook relay is repointed at this checkout;
- the host session a human gate was recorded in (:func:`session_id`), which
  ``design approve`` keeps as attribution -- the same id ``workflow``
  resolves a workflow from, read by the same function -- and whether the
  environment is a launched role's rather than a human's (:func:`role_marks`),
  which a human gate refuses;
- :func:`refresh`, run before every command but ``hooks``, so an installed
  relay follows the checkout Claude Code runs.

The ``hooks`` commands (``install``, ``uninstall``, ``status``) live here too:
they edit nothing but Claude Code's own user settings, through
``claude_hooks``, and print what changed.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional

from . import claude_hooks, push_guard
from . import workflow as workflow_mod
from .console import emit_json, err, out
from .execution import DELEGATED_ENV

#: The checkout this package runs from: three levels above this file. realpath:
#: run through a link, the relay must name the checkout, not the link.
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

#: The commands that put the hooks right, as the notes name them.
FIX_COMMAND = "dev-orchestra2 hooks install"
UNINSTALL_COMMAND = "dev-orchestra2 hooks uninstall"

RESTART_NOTE = "Claude Code picks up hooks at session start; start a new session (or review them in /hooks)."
SILENT_NOTE = "the hooks stay silent until language.reply is set"
UNREADABLE_NOTE = (
    "the configuration cannot be read, so the hooks stay silent: `dev-orchestra2 doctor` says why"
)


def in_claude_code(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether this process runs in a Claude Code session, and not inside a delegated run.

    A role's run inherits the session variable, and is no human's session:
    ``DELEGATED_ENV`` marks it.
    """
    env = os.environ if env is None else env
    return bool((env.get(claude_hooks.SESSION_ENV) or "").strip()) and not env.get(DELEGATED_ENV)


#: The variables of the push guard whose values no human's shell carries:
#: either one, as the guard sets it, marks a launched role's environment.
#: (``GIT_TERMINAL_PROMPT=0`` and the like are set by many a user's own setup.)
ROLE_MARKS = ("GIT_ALLOW_PROTOCOL", "GIT_SSH_COMMAND")


def role_marks(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """What marks ``env`` as a launched role's, as ``NAME=value``; [] for a human's.

    The delegated-run marker ``DELEGATED_ENV`` (the one :func:`in_claude_code`
    reads), and each :data:`ROLE_MARKS` variable at the push guard's value,
    so clearing one of them is not enough. A human gate is refused on any.
    """
    env = os.environ if env is None else env
    marks = ["%s=%s" % (DELEGATED_ENV, env[DELEGATED_ENV])] if env.get(DELEGATED_ENV) else []
    marks += [
        "%s=%s" % (name, push_guard.GUARD_SET[name])
        for name in ROLE_MARKS
        if env.get(name) == push_guard.GUARD_SET[name]
    ]
    return marks


def session_id(env: Optional[Mapping[str, str]] = None) -> str:
    """The host session's id, "" outside one: ``workflow.session_id``, so the two never disagree."""
    return workflow_mod.session_id(env)


def refresh(env: Optional[Mapping[str, str]] = None) -> None:
    """Repoint an installed hook relay at this checkout; only inside Claude Code.

    ``claude_hooks.refresh`` decides the rest (only an installed relay, only
    a checkout Claude Code installed or the one recorded) and never raises.
    """
    env = os.environ if env is None else env
    if not in_claude_code(env):
        return
    claude_hooks.refresh(PLUGIN_ROOT, env)


# --------------------------------------------------------------------------- the hooks commands


def _hooks_disabled_note() -> None:
    try:
        settings = claude_hooks.read_settings(claude_hooks.settings_path())
    except claude_hooks.HooksError:
        return
    if settings.get("disableAllHooks") is True:
        err(
            "warning: %s sets disableAllHooks, so Claude Code runs none of these hooks until it is "
            "turned off" % claude_hooks.settings_path()
        )


def _relay_lines(change: claude_hooks.Change, verb: str) -> None:
    for path in change.relay_files:
        out("  %s %s" % (("would be " + verb) if change.dry_run else verb, path))


def _backup_line(change: claude_hooks.Change) -> None:
    if change.backup:
        out("  previous file kept as %s" % change.backup)
    elif change.dry_run and change.changed and os.path.isfile(change.settings_path):
        out("  the previous file would be kept as %s" % (change.settings_path + claude_hooks.BACKUP_SUFFIX))


def hooks_install(dry_run: bool, cwd: str) -> int:
    """``hooks install``: add the reply-language hooks, or bring them up to date."""
    readable, tag = claude_hooks.configured_reply(cwd)  # before anything is written
    try:
        change = claude_hooks.install(PLUGIN_ROOT, dry_run=dry_run)
    except claude_hooks.HooksError as exc:
        err(str(exc))
        return 2
    if not change.changed:
        out("Claude Code hooks already installed in %s" % change.settings_path)
    else:
        lead = "Would install" if change.dry_run else "Installed"
        out("%s the reply-language hooks in %s" % (lead, change.settings_path))
    for entry in change.added:
        out("  + %s" % entry)
    for entry in change.removed:
        out("  - %s" % entry)
    if change.added and claude_hooks.in_virtual_environment():
        out("  (the Python this virtual environment was made from, not the environment's own)")
    _relay_lines(change, "written:")
    _backup_line(change)
    if change.changed and not change.dry_run:
        out(RESTART_NOTE)
    _hooks_disabled_note()
    if not readable:
        err("warning: %s" % UNREADABLE_NOTE)
    elif not tag:
        out("note: %s" % SILENT_NOTE)
    return 0


def hooks_uninstall(dry_run: bool) -> int:
    """``hooks uninstall``: take them out, with the relay and its record."""
    try:
        change = claude_hooks.uninstall(dry_run=dry_run)
    except claude_hooks.HooksError as exc:
        err(str(exc))
        return 2
    if not change.changed:
        out("No reply-language hooks to remove in %s" % change.settings_path)
    else:
        lead = "Would remove" if change.dry_run else "Removed"
        out("%s the reply-language hooks from %s" % (lead, change.settings_path))
    for entry in change.removed:
        out("  - %s" % entry)
    _relay_lines(change, "deleted:")
    _backup_line(change)
    return 0


def status_lines(report: Dict[str, Any]) -> List[str]:
    """``hooks status`` as text, without the advice."""
    state = report["status"]
    if report.get("reasons"):
        state += " (%s)" % ", ".join(report["reasons"])
    lines = ["Claude Code settings: %s" % report["settings_path"], "Status: %s" % state]
    if report.get("error"):
        lines.append("  %s" % report["error"])
    if report.get("events"):
        lines.append("Events: %s" % ", ".join(report["events"]))
    if report.get("python"):
        lines.append("Python: %s" % report["python"])
    lines.append("Relay: %s" % report["relay"])
    if report.get("plugin_root"):
        lines.append("Plugin checkout: %s" % report["plugin_root"])
    if report.get("hooks_disabled"):
        lines.append("note: disableAllHooks is set; Claude Code runs no hooks")
    return lines


def hooks_status(as_json: bool, cwd: str) -> int:
    """``hooks status``: whether they are installed and would run this checkout."""
    report = claude_hooks.status(PLUGIN_ROOT)
    if as_json:
        emit_json(report)
        return 0
    for line in status_lines(report):
        out(line)
    _readable, tag = claude_hooks.configured_reply(cwd)
    state = report["status"]
    if tag and state in (claude_hooks.STATUS_STALE, claude_hooks.STATUS_NOT_INSTALLED):
        out("language.reply is %s; run: %s" % (tag, FIX_COMMAND))
    elif not tag and claude_hooks.installed(report):
        out("note: no language.reply is set, so they stay silent; `%s` removes them" % UNINSTALL_COMMAND)
    return 0
