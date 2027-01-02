"""Claude Code CLI adapter.

Verified against ``claude`` 2.1.x. Everything CLI-specific lives here; the rest
of the skill only speaks the :mod:`orchestra.providers.base` interface.

Model handling: the CLI's own ``--model`` help text advertises the aliases that
track the latest snapshot of each family (``opus``, ``sonnet``, ``fable``, ...),
so ``version: latest`` simply passes the alias through and lets the CLI resolve
it. No dated snapshot id is ever synthesised here.

Output format: ``stream-json``, not ``text``. Measured, ``--output-format text``
prints nothing until the run is nearly over (first output 8.1s into an 8.9s
run), so there is no way to tell a wedged agent from a busy one. The streaming
format emits ``system``/``thinking_tokens`` events throughout, which gives the
idle deadline something real to watch. The final answer is read from the
``result`` event, with fallbacks so a schema change degrades instead of losing
the output: assistant text blocks, then raw stdout. ``options.output_format:
text`` opts back out, at the cost of stall detection.

The ``thinking_tokens`` events stop once the answer starts, and the answer
arrives as one ``assistant`` event when it is finished: measured on 2.1.283, a
17k-character answer left 141s with no line at all. So the adapter also asks
for ``--include-partial-messages`` when ``--help`` lists it, which streams the
answer as ``stream_event`` chunks (largest gap 1.7s on the same prompt, stdout
about 8x larger). The readers below ignore those lines, except to keep the
text of a message the run was killed in the middle of.

Read-only runs (plan and review) are held to reading by the CLI, not by the
prompt: ``--permission-mode plan --disallowed-tools Edit,Write,NotebookEdit
--tools Read,Grep,Glob --strict-mcp-config --restricted``. Measured on 2.1.283:

- Plan mode and the three denied tools alone did not stop writes. A run
  refused ``Write`` wrote the same file with ``Bash``, and MCP tools such as
  sending a Slack message were reachable through ``ToolSearch``.
- With ``--tools Read,Grep,Glob --strict-mcp-config`` the session starts with
  those three tools and no MCP servers.
- Command hooks in the repository's ``.claude/settings.json`` still ran with
  ``--tools``. ``--restricted`` stopped them: it ignores user, project and
  local settings files, so the branch under review cannot bring its own.
- ``--restricted`` also confines Read, Grep and Glob to the working directory
  and ``--add-dir``: all three failed on an absolute path outside it, and
  succeeded without the flag. Symlinks were not tested.

A CLI whose ``--help`` does not list all three flags, or whose ``--help``
cannot be read, gets its read-only runs refused rather than run with less.

Writing roles (the implementer and the fixer) are held to layer 2 of the push
guard: ``--permission-mode acceptEdits``, the write tools through ``--tools``
and ``--strict-mcp-config``, ``--restricted`` (no user, project or local
settings, so no repository hooks), and a settings file of the adapter's own
through ``--settings``, written per launch in a temporary directory and removed
afterwards: Bash sandboxed, no network allowance, no unsandboxed fallback.
``--settings`` is **unconfirmed** -- it is used only when ``claude --help``
lists it, a writing role is refused otherwise, and the live probe decides
whether it still takes effect under ``--restricted``. Only ``output_format``,
``idle_timeout``, ``permission_mode: acceptEdits`` and a ``tools`` list within
the default write tools may be set; raw arguments are refused.
"""

from __future__ import annotations

import copy
import glob
import json
import os
import re
import shutil
import tempfile
from typing import Any, Callable, Dict, List, Optional, Sequence, cast

from .. import activity
from ..execution import ExecOutcome
from ..workspace import is_number
from .base import (
    DEFAULT_WRITING_ROLE,
    EFFORTS,
    MODE_IMPLEMENT,
    READ_ONLY_MODES,
    SESSION_ID_RE,
    TOOL_ACTIVITY_OUTPUT,
    Launch,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
    RunResult,
    Usage,
    event_of_type,
    ran_on,
    runnable_texts,
    stdout_events,
    token_count,
    writing_role,
)

_ALIAS_RE = re.compile(r"'([a-z][a-z0-9.\-]*)'")
_READ_ONLY_DENY = "Edit,Write,NotebookEdit"
#: The only tools a read-only session has. ``--disallowed-tools`` above is
#: redundant with it and kept anyway: this pair is the combination measured.
_READ_ONLY_TOOLS = "Read,Grep,Glob"
#: What ``--help`` has to list before a read-only run is started.
_READ_ONLY_FLAGS = ("--tools", "--strict-mcp-config", "--restricted")
READ_ONLY_MECHANISM = (
    "--permission-mode plan --disallowed-tools %s --tools %s --strict-mcp-config --restricted"
    % (_READ_ONLY_DENY, _READ_ONLY_TOOLS)
)
#: The tools a write run starts with unless its role sets ``options.tools``.
#: Without ``--tools`` the CLI offers every built-in tool and the user's MCP
#: servers, and their definitions ride on every turn: measured on 2.1.312, an
#: implement run started at about 47k tokens of context and at about 12k with
#: these and no MCP servers, and the same task cost 26% less. Implementers and
#: fixers had used nothing else, bar 4 ``Agent`` calls in about 10,700.
_WRITE_TOOLS = ("Read", "Edit", "Write", "Bash", "Grep", "Glob")
#: The shell Claude Code offers on Windows, besides or instead of Bash. An
#: unknown name in ``--tools`` is dropped without a word, so naming it on a
#: machine that lacks it costs nothing; it is left out elsewhere anyway, since
#: its definition is about 3.5k tokens a turn.
_WINDOWS_SHELL = "PowerShell"
#: What ``--help`` has to list before a write run's tools are narrowed. A CLI
#: without them runs with everything, as before.
_WRITE_TOOL_FLAGS = ("--tools", "--strict-mcp-config")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
#: Streams the answer while it is written; asked for only when advertised.
_PARTIAL_MESSAGES_FLAG = "--include-partial-messages"
_CHOICES_RE = re.compile(r'"([A-Za-z]+)"')
_NO_PATH = "has no path after it"

#: The credential variables :meth:`ClaudeProvider.auth_status` checks, which
#: layer 1 of the push guard keeps.
_AUTH_ENV = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")

#: The permission mode a writing role runs under; nothing else is accepted.
_WRITING_PERMISSION_MODE = "acceptEdits"
#: Flags ``claude --help`` must list before a writing role runs.
_WRITING_FLAGS = ("--permission-mode", "--tools", "--strict-mcp-config", "--restricted")
#: The same, for an unconfirmed flag: listed in ``--help`` or refused,
#: and proved by the live probe.
_UNCONFIRMED_WRITING_FLAGS = ("--settings",)
#: The option keys a writing role may set.
_WRITING_OPTION_KEYS = ("output_format", "idle_timeout", "permission_mode", "tools")
#: The settings file a writing role is given: Bash sandboxed with no network
#: allowance and no unsandboxed fallback, web tools denied, no hooks. The
#: keys are **unconfirmed**; the live probe decides whether they hold.
WRITING_SETTINGS: Dict[str, Any] = {
    "sandbox": {
        "enabled": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": [], "allowLocalBinding": False, "allowUnixSockets": []},
    },
    "permissions": {"deny": ["WebFetch", "WebSearch"]},
    "disableAllHooks": True,
}
#: The same on native Windows, where Claude Code has no sandbox: the shells run
#: the listed commands, exactly as written, and every other command is refused
#: (measured on 2.1.358: another script, an argument more, ``&&``, ``;``, a
#: variable before the command, ``git commit``; ``--restricted`` ignores what
#: the repository's settings allow). The listed ones are the workflow's frozen
#: test commands, which ``test`` runs itself, so nothing new is within reach.
COMMAND_LIST_SETTINGS: Dict[str, Any] = {
    "permissions": {"allow": ["<the workflow's test commands>"], "deny": ["WebFetch", "WebSearch"]},
    "disableAllHooks": True,
}
_SETTINGS_NAME = "settings.json"
#: What :meth:`ClaudeProvider.run_warnings` starts with, and how much of each command it shows.
DENIED_COMMANDS = "commands outside the allowed list were refused:"
_DENIED_CHARS = 200
#: How the CLI says a credential was refused (best known wording; a miss
#: reports ``error``, never ``ok``).
_AUTH_REJECTIONS = (
    r"invalid api key",
    r"please run /login",
    r"authentication_error",
    r"oauth token (has )?expired",
    # The CLI's own words when its sign-in has lapsed: "Failed to authenticate: OAuth
    # session expired and could not be refreshed".
    r"failed to authenticate",
    r"oauth session (has )?expired",
    r"not logged in",
    # A 401 only as a status, never a count ("read 401 files"): after an
    # error or status word ("status code 401", "HTTP/1.1 401", "error 401").
    r"\b(api error|error|status(\s+code)?|http(/\d(\.\d)?)?)\W{0,3}401\b",
    r"\b401\W+unauthori[sz]ed\b",
)
#: How the CLI says a usage or rate limit stopped the run (the failure
#: class ``quota``; best known wording, a miss is a ``crash``). Read on stderr
#: only (``Provider.failure_lines``); a 429 only as a status, as a 401 is above.
_QUOTA_PATTERNS = (
    r"usage limit",
    r"rate[_ ]limit",
    r"\b(api error|error|status(\s+code)?|http(/\d(\.\d)?)?)\W{0,3}429\b",
    r"\b429\W+too many requests\b",
    r"overloaded_error",
    r"limit (will )?reset",
    r"out of (extra )?usage",
)

#: Used only when ``claude --help`` cannot be read. Same rule as models: this is
#: a fallback, not a source of truth.
FALLBACK_PERMISSION_MODES = ("acceptEdits", "bypassPermissions", "plan")


class ClaudeProvider(Provider):
    name = "claude"
    display_name = "Claude Code"
    executable = "claude"

    # Families known to exist when this adapter was last reviewed. Used only if
    # the installed CLI advertises nothing; still aliases, never snapshots.
    fallback_models = (
        ModelCandidate("opus", "opus", "opus (latest Opus)", "builtin-fallback"),
        ModelCandidate("sonnet", "sonnet", "sonnet (latest Sonnet)", "builtin-fallback"),
        ModelCandidate("fable", "fable", "fable (latest Fable)", "builtin-fallback"),
        ModelCandidate("haiku", "haiku", "haiku (latest Haiku)", "builtin-fallback"),
    )
    fallback_updated = "2026-09-10"
    option_keys = ("args", "permission_mode", "output_format", "idle_timeout", "tools")
    efforts = EFFORTS
    #: ``permission_mode`` can turn every prompt off (``bypassPermissions``),
    #: and the project file can come with the branch under review, so a write
    #: role takes it -- and raw arguments, which can spell the same -- only
    #: from the global config or --extra, as agy's ``skip_permissions``.
    #: ``tools`` likewise: ``all`` hands the run the user's MCP servers.
    local_only_options = ("permission_mode", "tools")
    # Claude Code's own local settings, ignored by git: a unit's worktree
    # would otherwise run without the permissions the user granted.
    worktree_files = (".claude/settings.local.json",)
    # Measured: the streaming format emits thinking_tokens events while the
    # model works, so a no-output deadline can tell wedged from busy. The text
    # format cannot -- see the module docstring.
    streams_progress = True
    #: What the adapter asks for unless a role overrides it.
    default_output_format = "stream-json"
    # What the live check asks (base.py, "live check"). ``--restricted``
    # confines a read-only run and ``--add-dir`` widens it; the repository's
    # settings file can carry command hooks; the stream pairs every tool call
    # with its result.
    confines_read_only = True
    repository_hooks_file = ".claude/settings.json"
    tool_activity_reported = TOOL_ACTIVITY_OUTPUT

    # The push guard (base.py, "roles and the push guard").
    push_guard_sandbox = True
    sandbox_platforms = ("linux", "darwin", "win32")
    auth_env = _AUTH_ENV
    auth_probe_family = "haiku"
    auth_rejection_patterns = _AUTH_REJECTIONS
    quota_patterns = _QUOTA_PATTERNS

    def read_only_widening_args(self, directory: str) -> List[str]:
        return ["--add-dir", directory]

    def auth_status(self) -> "tuple[str, str]":
        store = os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")
        return self._credential_in(store, "no credential file found; the CLI may use an OS keychain")

    def permission_modes(self) -> List[str]:
        """The modes the installed CLI advertises for ``--permission-mode``."""
        return list(self._cached("permission_modes", self._discover_permission_modes))

    def help_text(self) -> Optional[str]:
        """``claude --help``, read once per process; None if it could not be.

        Permission modes, model aliases and read-only support are all read
        from it, and a read-only run may ask for all three.
        """
        return self._cached("help_text", self._read_help)

    def _read_help(self) -> Optional[str]:
        return self._help_output("--help")

    def _discover_permission_modes(self) -> List[str]:
        text = self.help_text()
        if text is None:
            return list(FALLBACK_PERMISSION_MODES)
        block = _help_block(text, "--permission-mode <mode>")
        modes = _CHOICES_RE.findall(block)
        return modes or list(FALLBACK_PERMISSION_MODES)

    # -- read-only enforcement ---------------------------------------------

    #: ``--restricted`` confines the file tools to the working directories, so
    #: widening that set is all ``--add-dir`` can do. Anything else could hand
    #: back what the adapter's own flags take away: ``--tools default``, a
    #: ``--settings`` file with hooks, ``--agents``, ``--plugin-dir``.
    read_only_args_accepted = "only --add-dir <path>"

    def refused_read_only_args(self, raw_args: Sequence[str], source: str) -> List[str]:
        raw = list(raw_args)
        problems: List[str] = []
        index = 0
        while index < len(raw):
            token = raw[index]
            if token == "--add-dir":
                following = raw[index + 1] if index + 1 < len(raw) else ""
                if following and not following.startswith("-"):
                    index += 2
                    continue
                problems.append(self._raw_argument_problem(token, index, len(raw), source, _NO_PATH))
            elif token == "--add-dir=":
                problems.append(self._raw_argument_problem(token, index, len(raw), source, _NO_PATH))
            elif not token.startswith("--add-dir="):
                problems.append(self._raw_argument_problem(token, index, len(raw), source))
            index += 1
        return problems

    def read_only_enforcement(self) -> Dict[str, Any]:
        support = self._cached("read_only_support", self._discover_read_only_support)
        status = support["status"]
        report: Dict[str, Any] = {"status": status, "mechanism": READ_ONLY_MECHANISM}
        if status == "verified":
            report["detail"] = (
                "tool allowlist %s, no MCP servers, --restricted (settings files ignored; "
                "Read/Grep/Glob confined to the working directory and --add-dir)" % _READ_ONLY_TOOLS
            )
        elif status == "unsupported":
            version = self.version()[0]
            report["missing"] = list(support["missing"])
            report["detail"] = (
                "%s does not advertise --tools / --strict-mcp-config / --restricted (missing: %s); "
                "plan and review runs are refused rather than run without enforcement. Upgrade the CLI."
                % ("claude %s" % version if version else "this claude", ", ".join(support["missing"]))
            )
        else:
            report["detail"] = (
                "could not read 'claude --help', so read-only enforcement (--tools / "
                "--strict-mcp-config / --restricted) is unverified; plan and review runs are "
                "refused rather than run unverified."
            )
        return report

    def _discover_read_only_support(self) -> Dict[str, Any]:
        text = self.help_text()
        if text is None:
            return {"status": "unverified", "missing": []}
        missing = [flag for flag in _READ_ONLY_FLAGS if not _advertises(text, flag)]
        return {"status": "unsupported" if missing else "verified", "missing": missing}

    def parse_session(self, outcome: ExecOutcome) -> Dict[str, Any]:
        """The session a run ended in, and the context it last had.

        The context is the last ``assistant`` event's input: the ``result``
        usage adds up every turn, so it is the run's cost, not its size.
        """
        events = stdout_events(outcome)
        session_id = None
        for kind in ("result", "system"):
            event = next((item for item in reversed(events) if item.get("type") == kind), None)
            if event is not None and isinstance(event.get("session_id"), str):
                session_id = event["session_id"]
                break
        last = next((item for item in reversed(events) if item.get("type") == "assistant"), None)
        context_tokens = _context_tokens(last) if last is not None else None
        return {"session_id": session_id, "context_tokens": context_tokens}

    def parse_ran(self, outcome: ExecOutcome, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """The model each ``assistant`` event names, and the effort in the session's transcript.

        The stream does not carry the effort. A subagent's events
        (``parent_tool_use_id``) and the CLI's own ``<synthetic>`` messages
        are not what the run was made on.
        """
        models = [
            event["message"].get("model")
            for event in stdout_events(outcome)
            if event.get("type") == "assistant"
            and not event.get("parent_tool_use_id")
            and isinstance(event.get("message"), dict)
        ]
        return ran_on(models, _transcript_effort(session_id))

    def activity_of(self, line: str, cwd: str) -> activity.Activity:
        """The tool uses of one ``assistant`` event, and the context it reports.

        Only ``assistant`` events are read: with ``--include-partial-messages``
        the same ``tool_use`` also arrives earlier as a ``stream_event`` with
        an empty input, and ``user`` events carry tool results, which are
        never shown and are the largest lines. Every assistant event carries
        usage, text-only ones included, so each updates the context.
        """
        event = event_of_type(line, "assistant")
        if event is None:
            return activity.NOTHING
        lines = [
            activity.tool_line(block.get("name"), block.get("input"), cwd)
            for block in _content_blocks(event)
            if block.get("type") == "tool_use"
        ]
        return activity.Activity(lines, _context_tokens(event))

    def validate_options(self, options: Optional[Dict[str, Any]]) -> List[str]:
        problems = super().validate_options(options)
        if not isinstance(options, dict):
            return problems
        output_format = options.get("output_format")
        if output_format is not None and output_format not in ("stream-json", "text", "json"):
            problems.append("options.output_format %r is not one of stream-json, text, json" % output_format)
        tools = options.get("tools")
        if (
            tools is not None
            and tools != "all"
            and not (
                isinstance(tools, list)
                and tools
                and all(isinstance(tool, str) and _TOOL_NAME_RE.match(tool) for tool in tools)
            )
        ):
            problems.append("options.tools must be all or a non-empty list of tool names, such as Read")
        requested = options.get("permission_mode")
        if requested is None:
            return problems
        if not isinstance(requested, str):
            problems.append("options.permission_mode must be a string")
            return problems
        known = self.permission_modes()
        if known and requested not in known:
            problems.append(
                "options.permission_mode %r is not one of the modes this CLI accepts (%s)"
                % (requested, ", ".join(known))
            )
        return problems

    def _discover_models(self) -> List[ModelCandidate]:
        """Read the aliases the installed CLI advertises in its own help."""
        text = self.help_text()
        if text is None:
            return list(self.fallback_models)
        aliases = _parse_model_aliases(text)
        if not aliases:
            return list(self.fallback_models)
        candidates = [ModelCandidate(alias, alias, alias, "cli-help") for alias in aliases]
        # The CLI accepts `haiku` but its help does not list it.
        if "haiku" not in aliases:
            candidates.extend(c for c in self.fallback_models if c.family == "haiku")
        return candidates

    def resolve_latest(self, family: str) -> ResolvedModel:
        if not family or family in ("default", "recommended", "auto"):
            return ResolvedModel(
                self.name,
                family or "default",
                "latest",
                None,
                "CLI default",
                "cli-default",
                "no --model flag passed; the CLI picks its configured default",
            )
        candidates = self.list_models()
        lowered = family.strip().lower()
        for candidate in candidates:
            if candidate.value.lower() == lowered or candidate.family.lower() == lowered:
                return ResolvedModel(
                    self.name,
                    family,
                    "latest",
                    candidate.value,
                    candidate.value,
                    candidate.source,
                    "alias resolved to the latest snapshot by the CLI",
                )
        # A full model name (e.g. "claude-opus-5") is a legitimate family too:
        # accept it only when it is clearly a Claude model id, never a guess.
        if lowered.startswith("claude-"):
            return ResolvedModel(
                self.name,
                family,
                "latest",
                family,
                family,
                "config-explicit",
                "explicit model name passed through to the CLI",
            )
        raise ModelResolutionError(
            "claude: cannot resolve model family %r. Known aliases: %s. "
            "Set model.version to 'pinned' with an explicit model.id to bypass discovery."
            % (family, ", ".join(c.value for c in candidates) or "none discovered")
        )

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,
        settings_file: Optional[str] = None,
    ) -> List[str]:
        options = options or {}
        output_format = self._output_format(options)
        command = [self.executable, "-p", "--output-format", output_format]
        if output_format == "stream-json":
            # The CLI requires --verbose with the streaming format.
            command.append("--verbose")
            # Without it a long answer is silent until it is finished, and
            # the idle deadline takes that for a stall. Never guessed.
            text = self.help_text()
            if text is not None and _advertises(text, _PARTIAL_MESSAGES_FLAG):
                command.append(_PARTIAL_MESSAGES_FLAG)
        if resolved.argument:
            command += ["--model", resolved.argument]
        if resolved.effort is not None:
            command += ["--effort", resolved.effort]
        if writing_role(role):
            # Layer 2, pinned. ``run`` has refused every raw argument and
            # every option outside the allowlist; ``--tools`` takes several
            # values, so the boolean flag after it closes the list.
            if not settings_file:
                raise ValueError("claude: a writing role's command needs its settings file")
            return [
                *command,
                "--permission-mode",
                _WRITING_PERMISSION_MODE,
                "--tools",
                ",".join(self._writing_tools(options)),
                "--strict-mcp-config",
                "--restricted",
                "--settings",
                settings_file,
                *extra_args,
            ]
        requested = options.get("permission_mode")
        command += _permission_args(mode, requested if isinstance(requested, str) else None)
        if mode == MODE_IMPLEMENT:
            command += self._write_tool_args(options)
        # Raw arguments go last. On a read-only run they have already been
        # held to the allowlist by ``run``; nothing here depends on the order
        # to keep that run read-only.
        command += self.option_args(options)
        command += list(extra_args)
        return command

    def command_line(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
        *,
        role: Optional[str] = None,
        settings_file: Optional[str] = None,
    ) -> List[str]:
        """The base command, with the settings file one writing-role launch wrote."""
        if not writing_role(role):
            return super().command_line(mode, resolved, cwd, extra_args, options, role=role)
        return self.build_command(
            mode, resolved, cwd, extra_args, options, role=role, settings_file=settings_file
        )

    # -- layer 2 (writing roles) -------------------------------------------

    def writing_role_problems(
        self, role: str, options: Optional[Dict[str, Any]] = None, extra_args: Sequence[str] = ()
    ) -> List[str]:
        problems: List[str] = []
        text = self.help_text()
        if text is None:
            problems.append(
                "could not read 'claude --help', so the flags a writing role is held by are unverified"
            )
        else:
            missing = [flag for flag in _WRITING_FLAGS if not _advertises(text, flag)]
            missing += [
                "%s (unconfirmed)" % flag
                for flag in _UNCONFIRMED_WRITING_FLAGS
                if not _advertises(text, flag)
            ]
            if missing:
                problems.append("claude --help does not list %s" % ", ".join(missing))
        return problems

    def writing_option_problems(
        self, role: str, options: Optional[Dict[str, Any]] = None, extra_args: Sequence[str] = ()
    ) -> List[str]:
        problems: List[str] = []
        for key, value in (options or {}).items():
            if key == "args":
                problems += self.refused_writing_args(
                    value if isinstance(value, list) else [value], "options.args"
                )
            elif key not in _WRITING_OPTION_KEYS:
                problems.append("options.%s is refused for a writing role" % key)
            elif key == "permission_mode" and value is not None and value != _WRITING_PERMISSION_MODE:
                problems.append(
                    "options.permission_mode %r is refused for a writing role (only %s)"
                    % (value, _WRITING_PERMISSION_MODE)
                )
            elif key == "tools" and value is not None:
                allowed = set(_default_write_tools())
                if not isinstance(value, list) or not value or not set(map(str, value)) <= allowed:
                    listed = ", ".join(sorted(allowed))
                    problems.append(
                        "options.tools %r is refused for a writing role (only a list within %s)"
                        % (value, listed)
                    )
        return problems + self.refused_writing_args(extra_args, "--extra")

    def role_options(self, role: str, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        found = super().role_options(role, options)
        if not writing_role(role):
            return found
        kept = {key: value for key, value in found.items() if key in _WRITING_OPTION_KEYS}
        kept.pop("permission_mode", None)  # pinned
        kept["tools"] = self._writing_tools(kept)
        return kept

    def holds_to_commands(self, role: Optional[str]) -> bool:
        return writing_role(role) and windows_shell()

    def role_settings(self, role: str) -> Any:
        """The settings a launch is described, and cleared, by: on native Windows the allowed commands
        are a placeholder, which :meth:`_launch_settings` fills for one launch."""
        if not writing_role(role):
            return None
        return copy.deepcopy(COMMAND_LIST_SETTINGS if self.holds_to_commands(role) else WRITING_SETTINGS)

    def _launch_settings(self, role: str) -> Any:
        """:meth:`role_settings` with the commands this launch may run (``base.runnable_commands``)."""
        settings = self.role_settings(role)
        if self.holds_to_commands(role):
            settings["permissions"]["allow"] = [
                "%s(%s)" % (shell, text) for text in runnable_texts() for shell in ("Bash", _WINDOWS_SHELL)
            ]
        return settings

    def role_command_kwargs(self, role: str, settings_path: str) -> Dict[str, Any]:
        return {"settings_file": settings_path} if writing_role(role) else {}

    def _writing_tools(self, options: Optional[Dict[str, Any]]) -> List[str]:
        requested = (options or {}).get("tools")
        if isinstance(requested, list) and requested:
            return [str(tool) for tool in requested]
        return _default_write_tools()

    def around_launch(self, launch: Launch, proceed: Callable[[Launch], RunResult]) -> RunResult:
        """A writing role's settings file, in a temporary directory of this
        launch alone, removed when the run ends; two parallel launches never
        share one. Passed with the call, never on the instance."""
        if not writing_role(launch.role):
            return super().around_launch(launch, proceed)
        directory = tempfile.mkdtemp(prefix="dev-orchestra-claude-")
        try:
            path = os.path.join(directory, _SETTINGS_NAME)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(self._launch_settings(cast(str, launch.role)), handle, indent=2, sort_keys=True)
            kwargs = {**(launch.command_kwargs or {}), "settings_file": path}
            return super().around_launch(launch._replace(command_kwargs=kwargs), proceed)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def idle_timeout(
        self, options: Optional[Dict[str, Any]] = None, requested: Optional[float] = None
    ) -> Optional[float]:
        """No idle deadline unless the format actually streams progress."""
        if self._output_format(options) != "stream-json":
            return None
        return super().idle_timeout(options, requested)

    def _write_tool_args(self, options: Dict[str, Any]) -> List[str]:
        """The tools a write run starts with, and no MCP servers.

        Nothing when the role asks for ``all``, or when ``claude --help``
        cannot be read or does not list both flags: a write run is never
        refused for this, it runs with everything as it did before. The
        boolean flag closes ``--tools``, which takes several values.
        """
        requested = options.get("tools")
        if requested == "all":
            return []
        text = self.help_text()
        if text is None or not all(_advertises(text, flag) for flag in _WRITE_TOOL_FLAGS):
            return []
        if isinstance(requested, list):
            tools = [str(tool) for tool in requested]
        else:
            tools = _default_write_tools()
        return ["--tools", ",".join(tools), "--strict-mcp-config"]

    def _output_format(self, options: Optional[Dict[str, Any]]) -> str:
        """The ``--output-format`` a run asks for: the role's, or the default."""
        return str((options or {}).get("output_format") or self.default_output_format)

    def postprocess(self, outcome: ExecOutcome, mode: str) -> "tuple[str, str]":
        """Reduce a stream-json run to its final answer."""
        text, note = _answer_from_events(stdout_events(outcome))
        if text is None:
            return outcome.stdout, outcome.stderr
        stderr = outcome.stderr
        if note:
            stderr = (stderr + "\n" + note).strip()
        return text, stderr

    def run_warnings(self, outcome: ExecOutcome, mode: str) -> List[str]:
        """What a run held to a list of commands was refused, from its ``result`` event."""
        if mode != MODE_IMPLEMENT or not self.holds_to_commands(DEFAULT_WRITING_ROLE):
            return []
        refused: List[str] = []
        for event in stdout_events(outcome):
            denials = event.get("permission_denials") if event.get("type") == "result" else None
            for denial in denials if isinstance(denials, list) else []:
                given = denial.get("tool_input") if isinstance(denial, dict) else None
                command = given.get("command") if isinstance(given, dict) else None
                if isinstance(command, str):
                    refused.append(" ".join(command.split())[:_DENIED_CHARS])
        if not refused:
            return []
        return ["%s %s" % (DENIED_COMMANDS, "; ".join(dict.fromkeys(refused)))]

    def parse_usage(self, outcome: ExecOutcome, mode: str) -> Optional[Usage]:
        """The token counts the CLI puts on its own ``result`` event.

        The tool counts come from the same stream, and from different events,
        so they are read apart and folded in here: a run can stream tool calls
        and end without a usable ``result`` event, and that run still used the
        tools it used.

        Decoded once, and both readers take the events. Reading the invoice and
        reading the tool calls from the same string meant decoding a review
        stream twice -- and this exists to measure the runs whose streams are
        largest, where that is the one place the cost is worth avoiding.

        There is no per-name character breakdown: nothing aggregates one, and
        a field serialised into every run's event that can never be read back
        is a cost with no reader. The characters are one total.
        """
        events = stdout_events(outcome)
        usage = _usage_from_events(events)
        tools = _tools_from_events(events)
        if tools is None:
            return usage
        if usage is None:
            usage = Usage(source="claude stream events")
        usage.tool_uses = tools["tool_uses"]
        usage.tool_uses_by_name = tools["tool_uses_by_name"]
        usage.tool_output_chars = tools["tool_output_chars"]
        return usage


def _answer_from_events(events: Sequence[Dict[str, Any]]) -> "tuple[Optional[str], str]":
    """Extract the final answer from a stream-json run's decoded events.

    Returns ``(text, note)``, or ``(None, "")`` when this does not look like a
    stream at all -- in which case the caller keeps the raw output rather than
    discarding it, so an unrecognised format degrades instead of losing work.
    """
    if not events:
        return None, ""

    for event in reversed(events):
        if event.get("type") == "result":
            result = event.get("result")
            if isinstance(result, str) and result.strip():
                note = ""
                if event.get("is_error"):
                    # The CLI's own error, not the model's text: put on stderr, where
                    # ``classify_failure`` reads a rejection or a limit.
                    first = result.strip().splitlines()[0][:300]
                    note = "the CLI reported is_error on its result event: %s" % first
                return result, note
            break

    # No usable result event: fall back to the assistant's own text blocks,
    # then to the text a run killed mid-message had streamed so far. The CLI
    # sends each finished block as an ``assistant`` event before the message
    # stops, so only the chunks after the last one with text are unfinished.
    collected: List[str] = []
    pending: List[str] = []
    for event in events:
        if event.get("type") == "stream_event":
            inner = event.get("event")
            if not isinstance(inner, dict):
                continue
            if inner.get("type") == "message_start":
                pending = []
            delta = inner.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                piece = delta.get("text")
                if isinstance(piece, str):
                    pending.append(piece)
            continue
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                piece = block.get("text")
                if isinstance(piece, str) and piece.strip():
                    collected.append(piece)
                    pending = []
    unfinished = "".join(pending)
    if not unfinished.strip():
        if collected:
            return "\n".join(collected), "no result event; reconstructed from assistant messages"
        return None, ""
    if not collected:
        return unfinished, "no result event; reconstructed from an unfinished message"
    note = "no result event; reconstructed from assistant messages and an unfinished message"
    return "\n".join([*collected, unfinished]), note


def _usage_from_events(events: Sequence[Dict[str, Any]]) -> Optional[Usage]:
    """Read the cost of a stream-json run from its ``result`` event.

    The event carries four token counts, not one, and they are not
    interchangeable: cached input is billed at a fraction of fresh input, and
    writing the cache costs more than either. They are kept apart rather than
    summed into a single "input" figure, which would misstate the cost in
    whichever direction the cache happened to fall. For money, the CLI's own
    ``total_cost_usd`` is the number to trust.

    Returns None when this was not a stream, or was a stream carrying no usage
    -- absent is reported as absent, never as zero.
    """
    for event in reversed(events):
        if event.get("type") != "result":
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        cost = event.get("total_cost_usd")
        parsed = Usage(
            input_tokens=token_count(usage.get("input_tokens")),
            output_tokens=token_count(usage.get("output_tokens")),
            cache_read_tokens=token_count(usage.get("cache_read_input_tokens")),
            cache_write_tokens=token_count(usage.get("cache_creation_input_tokens")),
            cost_usd=float(cost) if is_number(cost, finite=False) else None,
            source="claude result event",
        )
        return parsed if parsed.measured or parsed.cost_usd is not None else None
    return None


#: Event types only a real stream emits. ``result`` is left out on purpose:
#: ``output_format: json`` prints one of those and nothing else, and it is a
#: format that never reports a tool either way.
_STREAM_EVENT_TYPES = ("system", "assistant", "user")


def _tools_from_events(events: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Count what a stream-json run did with its tools.

    Every ``tool_use`` block is counted, whatever it is called. Counting only
    ``Read`` would undercount: a read-only run has ``Grep`` and ``Glob`` as
    well, and an implement run has every tool -- the run measured while
    designing this, from before read-only runs were narrowed to ``Read``,
    ``Grep`` and ``Glob``, read ``CONTRIBUTING.md`` with ``Bash`` and no
    ``Read`` at all. The breakdown by name is kept because the total alone
    cannot say which.

    The character count is of what the tools printed back, one total over every
    ``tool_result`` in the stream -- including one whose ``tool_use`` the stream
    never showed, which is counted rather than dropped. **It is not how much
    source the agent read**: ``wc -l`` on a two-hundred-line file returns three
    characters, ``cat`` on the same file returns all of it, and the two look
    identical from here.

    Returns None when this was not a stream at all -- absent is reported as
    absent, never as a measured zero.
    """
    # What was actually seen, not "did anything parse". ``output_format: json``
    # is a documented, validated option, and it prints one compact ``result``
    # object -- parseable, and no stream. Reporting zeros for it would record
    # the one thing these counts must never claim: a measured zero for a format
    # that never emits a tool event. A stream-json run always emits ``system``
    # and ``assistant`` events, so a stream that genuinely used no tools still
    # reports its zero.
    #
    # Asked as "was one of these seen", not "was anything other than a result
    # seen": an object with no ``type`` at all answers the second question yes,
    # so an unrecognised format got counted as a stream that used no tools.
    if not any(event.get("type") in _STREAM_EVENT_TYPES for event in events):
        return None

    uses = 0
    uses_by_name: Dict[str, int] = {}
    chars = 0

    for event in events:
        for block in _content_blocks(event):
            kind = block.get("type")
            if kind == "tool_use":
                name = block.get("name")
                name = name if isinstance(name, str) and name else "unknown"
                uses += 1
                uses_by_name[name] = uses_by_name.get(name, 0) + 1
            elif kind == "tool_result":
                # Totalled, not attributed to the call that produced it: the
                # per-name character breakdown was bookkeeping on every block
                # of every stream that no caller ever read.
                chars += _text_length(block.get("content"))

    return {
        "tool_uses": uses,
        "tool_uses_by_name": uses_by_name,
        "tool_output_chars": chars,
    }


def _transcript_effort(session_id: Optional[str]) -> Optional[str]:
    """The effort of the last main-thread answer in ``session_id``'s transcript, or None.

    ``projects/<the workspace>/<session id>.jsonl`` under the CLI's own
    directory.
    """
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return None
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    pattern = os.path.join(glob.escape(home), "projects", "*", "%s.jsonl" % session_id)
    found = None
    for path in glob.glob(pattern):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if '"effort"' not in line:
                        continue
                    event = event_of_type(line, "assistant")
                    if event is None or event.get("isSidechain"):
                        continue
                    if isinstance(event.get("effort"), str):
                        found = event["effort"]
        except OSError:
            continue
    return found


def _context_tokens(event: Dict[str, Any]) -> Optional[int]:
    """The context an ``assistant`` event's message saw: its three input
    counts, or None unless all three are there."""
    message = event.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return None
    parts = [
        token_count(usage.get(key))
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    ]
    if any(part is None for part in parts):
        return None
    return sum(cast(List[int], parts))


def _content_blocks(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The content blocks of an event, from whichever level carries them.

    ``assistant`` and ``user`` events wrap theirs in ``message``; the envelope
    is read as well so that a stream putting them one level up is not silently
    counted as no tool activity.
    """
    blocks: List[Dict[str, Any]] = []
    for holder in (event.get("message"), event):
        content = holder.get("content") if isinstance(holder, dict) else None
        if isinstance(content, list):
            blocks.extend(block for block in content if isinstance(block, dict))
            break
    return blocks


def _text_length(content: Any) -> int:
    """How many characters of text a ``tool_result`` carried.

    ``content`` is a plain string on some results and a list of blocks on
    others, so both are measured. A block with no text -- an image, say -- is
    counted as the nothing it adds to what the agent read.
    """
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return 0
    total = 0
    for block in content:
        if isinstance(block, str):
            total += len(block)
        elif isinstance(block, dict):
            text = block.get("text")
            if isinstance(text, str):
                total += len(text)
    return total


def _permission_args(mode: str, requested: Optional[str] = None) -> List[str]:
    if mode in READ_ONLY_MODES:
        # A configured permission_mode is deliberately ignored here: planning
        # and review stages stay read-only whatever the config says. Loosening
        # them is not a preference, it is a broken invariant.
        #
        # The order is part of it. ``--tools`` takes a variable number of
        # values, so a boolean flag has to follow it to close the list; see the
        # module docstring for what each flag was measured to stop.
        return [
            "--permission-mode",
            "plan",
            "--disallowed-tools",
            _READ_ONLY_DENY,
            "--tools",
            _READ_ONLY_TOOLS,
            "--strict-mcp-config",
            "--restricted",
        ]
    if mode == MODE_IMPLEMENT:
        return ["--permission-mode", requested or "acceptEdits"]
    return []


def windows_shell() -> bool:
    """Whether a write run gets the Windows shell tool: on native Windows.
    Looked up at each call, so a replay of a record made elsewhere
    (``scripts/smoke_records.py``) can answer for the record's platform."""
    return os.name == "nt"


def _default_write_tools() -> List[str]:
    """The tools a write run starts with unless its role names its own."""
    return list(_WRITE_TOOLS) + ([_WINDOWS_SHELL] if windows_shell() else [])


def _advertises(help_text: str, option: str) -> bool:
    """Whether ``claude --help`` has a line for ``option`` itself.

    Anchored to the option column, because descriptions mention other
    options: the ``--restricted`` entry says "unless --tools names them" on a
    continuation line, and a CLI without ``--tools`` still prints that.
    """
    pattern = r"^[ \t]{2,4}(?:-\w,[ \t]+)?%s(?=[ \t]|$)" % re.escape(option)
    return re.search(pattern, help_text, re.MULTILINE) is not None


def _help_block(help_text: str, option: str) -> str:
    """The description block for one option in ``claude --help``."""
    block: List[str] = []
    capturing = False
    for line in help_text.splitlines():
        if option in line:
            capturing = True
            block.append(line)
            continue
        if capturing:
            if line.strip() and not re.match(r"^\s{0,4}(-{1,2}\w|[A-Z][a-z]+:)", line):
                block.append(line)
                continue
            break
    return " ".join(block)


def _parse_model_aliases(help_text: str) -> List[str]:
    """Extract the aliases advertised by ``--model`` in ``claude --help``."""
    text = _help_block(help_text, "--model <model>")
    if not text:
        return []
    aliases: List[str] = []
    for match in _ALIAS_RE.findall(text):
        if match.startswith("claude-"):
            continue  # full snapshot-style name shown as an example, not an alias
        if match not in aliases:
            aliases.append(match)
    return aliases


def build_provider(executable: Optional[str] = None) -> ClaudeProvider:
    return ClaudeProvider(executable)
