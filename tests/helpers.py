"""Shared test scaffolding: isolated config homes and throwaway git repos."""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from types import ModuleType
from typing import Any, Dict, List, Optional, Sequence, Tuple, TypeVar
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

#: A pid no process is given, for a record whose process is gone: Linux stops
#: at 2**22, macOS at 99999, and Windows hands out small multiples of 4. The pid
#: of a child that has exited will not do: Windows gives it to another process
#: within moments, and the record then reads as a live run.
GONE_PID = 2**31 - 4

# Importing the provider registry imports every `.py` in the user's config
# directory. Nothing has pointed DEV_ORCHESTRA2_HOME anywhere yet at this point,
# so that would be the real user's adapters -- which is why this module has to
# be imported before anything from `orchestra`, and why tests that want a
# user adapter write one and call `load_user_providers()` themselves.
os.environ.setdefault("DEV_ORCHESTRA2_NO_USER_PROVIDERS", "1")
if "orchestra.providers" in sys.modules:
    # Someone imported the registry first; drop whatever it picked up.
    sys.modules["orchestra.providers"].unload_user_providers()

ENV_KEYS = (
    "DEV_ORCHESTRA2_HOME",
    "DEV_ORCHESTRA2_CONFIG",
    # 1.x's; 2.0 never reads them, and a test that sets them is restored.
    "DEV_ORCHESTRA_HOME",
    "DEV_ORCHESTRA_CONFIG",
    "DEV_ORCHESTRA_WORKFLOW",
    "DEV_ORCHESTRA_SESSION",
    "DEV_ORCHESTRA_NO_USER_PROVIDERS",
    "DEV_ORCHESTRA_DELEGATED",
    "DEV_ORCHESTRA2_WORKFLOW",
    "DEV_ORCHESTRA2_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_SESSION_ID",
    "DEV_ORCHESTRA2_MOCK_DIR",
    "DEV_ORCHESTRA2_MOCK_RESPONSE",
    "DEV_ORCHESTRA2_MOCK_FAIL",
    "DEV_ORCHESTRA2_MOCK_DELAY",
    "DEV_ORCHESTRA2_MOCK_SUSPENDED",
    "DEV_ORCHESTRA2_MOCK_SESSION",
    "DEV_ORCHESTRA2_MOCK_RESUME",
    "DEV_ORCHESTRA2_MOCK_CONTEXT_TOKENS",
    "DEV_ORCHESTRA2_MOCK_COST_USD",
    "DEV_ORCHESTRA2_MOCK_TRACE",
    "DEV_ORCHESTRA2_MOCK_ACTIVITY",
    "DEV_ORCHESTRA2_MOCK_FAILURES",
    "DEV_ORCHESTRA2_MOCK_AUTH",
    "DEV_ORCHESTRA2_MOCK_HOLD",
    "DEV_ORCHESTRA2_MOCK_NO_CONFLICTS",
    "DEV_ORCHESTRA2_NO_USER_PROVIDERS",
    "DEV_ORCHESTRA2_DELEGATED",
    # What says nobody is watching: a suite run in CI would otherwise differ
    # from one run by hand.
    "DEV_ORCHESTRA2_UNATTENDED",
    "DEV_ORCHESTRA_UNATTENDED",
    "CI",
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "APPDATA",
)

# Claude Code's user settings are found through CLAUDE_CONFIG_DIR before the
# home directory, so pointing it at a directory that is never created keeps
# even a test outside IsolatedCase from reading or writing the developer's
# own ~/.claude. IsolatedCase points it into each test's temporary directory.
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(
    tempfile.gettempdir(), "devorchestra-test-no-claude-%d" % os.getpid()
)

#: Once the switch that hid the provider CLIs, as CI has none installed. They
#: are hidden whether it is set or not now; it is still accepted so an old
#: command line keeps working, and changes nothing.
ASSUME_NO_CLI = "DEV_ORCHESTRA_TEST_ASSUME_NO_CLI"

#: No test may start a real claude, codex or agy: CI has none of them, and on
#: a developer's machine it would really run, and could spend tokens. The guard
#: in this directory refuses to, here and -- through PYTHONPATH, as their
#: sitecustomize -- in the Python processes the tests start.
CLI_GUARD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cli_guard")

#: The recordings and samples the tests read, one directory per kind.
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def _load_cli_guard() -> ModuleType:
    # A worker of the parallel runner has already loaded it as its sitecustomize.
    loaded = sys.modules.get("sitecustomize")
    if loaded is not None and os.path.normcase(os.path.dirname(getattr(loaded, "__file__", None) or "")) == (
        os.path.normcase(CLI_GUARD_DIR)
    ):
        return loaded
    spec = importlib.util.spec_from_file_location(
        "dev_orchestra_cli_guard", os.path.join(CLI_GUARD_DIR, "sitecustomize.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s" % CLI_GUARD_DIR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def direct_git_directory(found: Optional[str]) -> Optional[str]:
    """Where Git for Windows keeps the git that ``found``, its launcher, starts; None when it is no launcher.

    ``Git\\cmd\\git.exe`` and ``Git\\bin\\git.exe`` only start the real one as a second process.
    """
    if not found:
        return None
    directory = os.path.dirname(os.path.abspath(found))
    if os.path.basename(directory).lower() not in ("cmd", "bin"):
        return None
    for system in ("ucrt64", "mingw64", "clangarm64"):
        real = os.path.join(os.path.dirname(directory), system, "bin")
        if os.path.isfile(os.path.join(real, "git.exe")):
            return real
    return None


def _skip_git_launcher() -> None:
    """Put the real git right before its launcher on ``PATH``, here and in every process the tests start.

    The suite starts git tens of thousands of times, and through the launcher
    each start is two processes. Nothing changes where no launcher is found.
    """
    found = shutil.which("git")
    real = direct_git_directory(found)
    if found is None or real is None:
        return
    launcher = os.path.normcase(os.path.dirname(os.path.abspath(found)))
    entries = os.environ.get("PATH", "").split(os.pathsep)
    for index, entry in enumerate(entries):
        if entry and os.path.normcase(os.path.abspath(entry.strip('"'))) == launcher:
            os.environ["PATH"] = os.pathsep.join([*entries[:index], real, *entries[index:]])
            return


if os.name == "nt":
    _skip_git_launcher()

cli_guard = _load_cli_guard()
if CLI_GUARD_DIR not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [CLI_GUARD_DIR, os.environ.get("PYTHONPATH")]))

#: The 1.x package, which no test may import: it stays on `1.x`.
BLOCKED_PACKAGE = "orchestrator"


def _own_cli_guard() -> ModuleType:
    """This checkout's guard, even when another checkout's was loaded first."""
    if hasattr(cli_guard, "install_import_blocker") and hasattr(cli_guard, "blocker_bootstrap"):
        return cli_guard
    spec = importlib.util.spec_from_file_location(
        "dev_orchestra_cli_guard_own", os.path.join(CLI_GUARD_DIR, "sitecustomize.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s" % CLI_GUARD_DIR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_import_blocker() -> None:
    """Refuse ``import orchestrator`` in this process, whichever guard was loaded.

    The guard installs it too, as this checkout's sitecustomize; another
    checkout's guard, first on PYTHONPATH, may be one without it.
    """
    _own_cli_guard().install_import_blocker()


install_import_blocker()


def blocker_bootstrap() -> str:
    """Source for ``python -I -c``: the blocker, and ``scripts/`` first on ``sys.path``."""
    return _own_cli_guard().blocker_bootstrap(SCRIPTS_DIR)


def refused_cli_launches() -> List[List[str]]:
    """Every start of a provider CLI the guard refused in this process, oldest first.

    Read from the guard that is installed, which is another checkout's when
    its sitecustomize came first on PYTHONPATH.
    """
    return cli_guard.refused_launches()


#: The workflow every test runs in unless it says otherwise.
TEST_WORKFLOW = "test"

#: A directory holding an initialised `.git` that `init_git_repo()` copies. The
#: parallel runner creates one and hands it to its workers through this; it is
#: deliberately not in ENV_KEYS, which setUp clears for every test.
GIT_TEMPLATE_ENV = "DEV_ORCHESTRA_TEST_GIT_TEMPLATE"

#: The identity `git commit` needs, written straight into the template's config
#: instead of three `git config` processes per repository.
GIT_TEMPLATE_CONFIG = """\
[user]
\temail = test@example.invalid
\tname = Test
[commit]
\tgpgsign = false
"""

_git_template = None

#: ``claude --help`` as 2.1.283 prints it, trimmed to the options the adapter
#: reads. The three read-only flags are verbatim, including the ``--restricted``
#: description that mentions ``--tools`` mid-sentence.
CLAUDE_HELP_BEFORE_READ_ONLY = """Usage: claude [options] [command] [prompt]

Options:
  --mcp-config <configs...>             Load MCP servers from JSON files
  --model <model>                       Model for the current session. Provide
                                        an alias for the latest model (e.g.
                                        'fable', 'opus', or 'sonnet') or a
                                        model's full name (e.g.
                                        'claude-fable-5').
  -n, --name <name>                     Set a display name for this session
  --permission-mode <mode>              Permission mode to use for the session
                                        (choices: "acceptEdits", "auto",
                                        "bypassPermissions", "manual",
                                        "dontAsk", "plan")
  -p, --print                           Print response and exit
"""

CLAUDE_HELP_RESTRICTED = """\
  --restricted                          Restricted mode: removes the built-in
                                        tools that run commands or code (Bash,
                                        PowerShell, REPL and the other
                                        code-running tools) and WebFetch unless
                                        --tools names them, and ignores user,
                                        project and local settings files
                                        (managed settings and --settings still
                                        apply; add --strict-mcp-config to skip
                                        MCP servers too). Also confines the file
                                        tools to the working directories
                                        (--add-dir included), refuses
                                        bypassPermissions, and lets only a
                                        person or the configured permission
                                        handler approve writes to settings, git
                                        and tool-configuration files.
"""

CLAUDE_HELP_STRICT_MCP = """\
  --strict-mcp-config                   Only use MCP servers from --mcp-config,
                                        ignoring all other MCP configurations
"""

CLAUDE_HELP_TOOLS = """\
  --tools <tools...>                    Specify the list of available tools from
                                        the built-in set. Use "" to disable all
                                        tools, "default" to use all tools, or
                                        specify tool names (e.g.
                                        "Bash,Edit,Read").
"""

CLAUDE_HELP_FORK = """\
  --fork-session                        When resuming, create a new session ID
                                        instead of reusing the original (use
                                        with --resume or --continue)
"""

CLAUDE_HELP_RESUME_ONLY = """\
  -r, --resume [value]                  Resume a conversation by session ID, or
                                        open interactive picker with optional
                                        search term
"""

#: The two lines a resumed run needs, verbatim from 2.1.283.
CLAUDE_HELP_RESUME = CLAUDE_HELP_FORK + CLAUDE_HELP_RESUME_ONLY

#: The wording 2.1.283 prints; the line breaks follow the other options.
CLAUDE_HELP_PARTIAL_MESSAGES = """\
  --include-partial-messages            Include partial message chunks as they
                                        arrive (only works with --print and
                                        --output-format=stream-json)
"""

#: A CLI that advertises read-only runs and nothing about resuming.
CLAUDE_HELP_NO_RESUME = (
    CLAUDE_HELP_BEFORE_READ_ONLY
    + CLAUDE_HELP_PARTIAL_MESSAGES
    + CLAUDE_HELP_RESTRICTED
    + CLAUDE_HELP_STRICT_MCP
    + CLAUDE_HELP_TOOLS
)

#: A CLI that advertises everything read-only and resumed runs need.
CLAUDE_HELP = CLAUDE_HELP_NO_RESUME + CLAUDE_HELP_RESUME

#: The same CLI without ``--fork-session``.
CLAUDE_HELP_NO_FORK = CLAUDE_HELP_NO_RESUME + CLAUDE_HELP_RESUME_ONLY

#: The same CLI without ``--tools``: ``--tools`` still appears, inside the
#: ``--restricted`` description, which must not count as the option.
CLAUDE_HELP_OLD = CLAUDE_HELP_BEFORE_READ_ONLY + CLAUDE_HELP_RESTRICTED + CLAUDE_HELP_STRICT_MCP

#: The minimal user adapter the 1.x references/providers.md showed, with the
#: package renamed; the contract test runs this one.
USER_ADAPTER_SOURCE = '''\
"""Adapter for the ``mycli`` CLI. Verified against mycli 1.2.0."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from orchestra.providers.base import (
    READ_ONLY_MODES,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
)


class MyCliProvider(Provider):
    name = "mycli"  # what `provider:` takes in config.yaml; must not be agy, claude, codex or mock
    display_name = "My CLI"
    executable = "mycli"

    fallback_models = (ModelCandidate("", "default", "CLI default", "builtin-fallback"),)
    fallback_updated = "2026-09-24"
    option_keys = ("args",)  # the `options` keys a role may set; validate_options refuses any other

    def resolve_latest(self, family: str) -> ResolvedModel:
        if family in ("", "default"):
            return ResolvedModel(self.name, "default", "latest", None, "mycli default", "cli-default")
        raise ModelResolutionError(
            "mycli: %r is not something the installed CLI vouches for; "
            "pin it with model.version: pinned and model.id" % family
        )

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        # The prompt arrives on stdin; plan and review must be read-only.
        command = [self.executable, "run", "--cwd", cwd]
        if mode in READ_ONLY_MODES:
            command.append("--read-only")
        if resolved.argument:
            command += ["--model", resolved.argument]
        command += self.option_args(options)
        command += list(extra_args)
        return command


def build_provider(executable: Optional[str] = None) -> MyCliProvider:
    return MyCliProvider(executable)
'''


def user_adapter_source(name: str, attributes: str = "", enforcement: Optional[str] = None) -> str:
    """``USER_ADAPTER_SOURCE`` providing ``name``, with ``attributes`` (class
    body lines, unindented) added to the class, and a static read-only report
    of status ``enforcement`` when one is given."""
    lines = [textwrap.dedent(attributes)]
    if enforcement is not None:
        report = {"status": enforcement, "mechanism": "--read-only", "detail": "shell commands still run"}
        lines += [
            "static_enforcement = True",
            "",
            "def read_only_enforcement(self) -> Dict[str, Any]:",
            "    return %r" % report,
        ]
    source = USER_ADAPTER_SOURCE.replace('name = "mycli"', "name = %r" % name, 1)
    source = source.replace('executable = "mycli"', "executable = %r" % name, 1)
    anchor = 'fallback_updated = "2026-09-24"\n'
    return source.replace(anchor, anchor + "\n" + textwrap.indent("\n".join(lines) + "\n", "    "), 1)


class IsolatedCase(unittest.TestCase):
    """Runs each test with its own config home and working directory."""

    def setUp(self) -> None:
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        self._saved_cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="devorchestra-test-")
        self.config_home = os.path.join(self.tmp, "cfg")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.config_home)
        os.makedirs(self.project)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["DEV_ORCHESTRA2_HOME"] = self.config_home
        # Claude Code's user settings: named, not created, so the hooks are
        # installed only where a test makes the directory first.
        self.claude_dir = os.path.join(self.tmp, "claude")
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude_dir
        # Artifacts live in `.ai/workflows/<id>/`, and the id is resolved from
        # the environment. Pinning it keeps every test's paths predictable and
        # keeps the host session this suite runs under out of them; the tests
        # that are *about* resolution set their own.
        os.environ["DEV_ORCHESTRA2_WORKFLOW"] = TEST_WORKFLOW
        os.chdir(self.project)
        # Discovery is memoised per process; tests patch CLIs, so start clean.
        from orchestra import providers
        from orchestra.providers import base as provider_base

        # Named, not created; a test that needs a home directory makes it.
        self.os_home = os.path.join(self.tmp, "home")
        provider_base.clear_discovery_cache()
        self.addCleanup(provider_base.clear_discovery_cache)
        # Likewise user adapters: none unless the test writes and loads one.
        providers.unload_user_providers()
        self.addCleanup(providers.unload_user_providers)
        # As on CI, none of the built-in CLIs is installed; fake_clis() says
        # otherwise, and the guard above refuses to start one anyway.
        self._hide_provider_clis()

    def _hide_provider_clis(self) -> None:
        from orchestra.providers.agy import AgyProvider
        from orchestra.providers.claude import ClaudeProvider
        from orchestra.providers.codex import CodexProvider

        for cls in (AgyProvider, ClaudeProvider, CodexProvider):
            original = cls.which
            setattr(cls, "which", lambda self: None)
            self.addCleanup(setattr, cls, "which", original)

    def fake_clis(self, claude: bool = False, codex: bool = False, agy: bool = False) -> None:
        """Pretend exactly these built-in CLIs are on PATH, whatever the machine has.

        Nothing is ever spawned: ``_capture`` answers as a CLI that cannot be
        run, and Codex reads no configuration of the user's.
        """
        from orchestra.providers.agy import AgyProvider
        from orchestra.providers.claude import ClaudeProvider
        from orchestra.providers.codex import CodexProvider

        replacements = []
        for cls, present in ((ClaudeProvider, claude), (CodexProvider, codex), (AgyProvider, agy)):
            found = (lambda self: self.executable) if present else (lambda self: None)
            replacements += [(cls, "which", found), (cls, "_capture", lambda self, command, timeout=30: None)]
        replacements.append((CodexProvider, "configured_model", lambda self: None))
        for cls, name, value in replacements:
            self.addCleanup(setattr, cls, name, getattr(cls, name))
            setattr(cls, name, value)
        from orchestra.providers import base as provider_base

        provider_base.clear_discovery_cache()

    def allow_cli(self, path: str) -> None:
        """Let this test start the fake provider CLI it wrote at ``path``.

        Only that file, named by its path: a bare ``claude`` stays refused even
        with the fake first on PATH, since Windows may find the real
        ``claude.exe`` instead. Processes the test starts allow it too.
        """
        allowed = [*cli_guard.allowed(), cli_guard.normalised(path)]
        self.set_env(cli_guard.ALLOWED_ENV, os.pathsep.join(allowed))

    def tearDown(self) -> None:
        os.chdir(self._saved_cwd)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers -----------------------------------------------------------

    def write(self, relative: str, content: str) -> str:
        path = os.path.join(self.project, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        return path

    def write_user_provider(self, stem: str, source: str = USER_ADAPTER_SOURCE) -> str:
        """Write ``<config home>/providers/<stem>.py``; loading it is up to the test."""
        path = os.path.join(self.config_home, "providers", stem + ".py")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(source)
        return path

    def load_user_providers(self):
        from orchestra import providers

        return providers.load_user_providers()

    def set_env(self, key: str, value: str) -> None:
        """Set ``key`` for this test only; for variables ENV_KEYS does not restore."""
        saved = os.environ.get(key)
        os.environ[key] = value
        if saved is None:
            self.addCleanup(os.environ.pop, key, None)
        else:
            self.addCleanup(os.environ.__setitem__, key, saved)

    def redirect_config_home(self) -> str:
        """Act as a Microsoft Store Python would, and return where files really go.

        The config home moves to ``<profile>/AppData/Roaming/dev-orchestra``,
        and ``real_location`` maps it and everything below it into
        ``<profile>/AppData/Local/Packages/X/LocalCache/Roaming/dev-orchestra``;
        the profile and AppData stay where they are. Nothing on disk is moved.
        """
        from orchestra import config as config_mod
        from orchestra import config_paths

        profile = os.path.join(self.tmp, "profile")
        roaming = os.path.join(profile, "AppData", "Roaming")
        home = os.path.join(roaming, config_mod.APP_DIR_NAME)
        packages = os.path.join(profile, "AppData", "Local", "Packages", "X", "LocalCache")
        real = os.path.join(packages, "Roaming", config_mod.APP_DIR_NAME)
        os.makedirs(home, exist_ok=True)
        self.set_env("HOME", profile)
        self.set_env("USERPROFILE", profile)
        os.environ["APPDATA"] = roaming
        os.environ["DEV_ORCHESTRA2_HOME"] = home
        self.config_home = home

        def key(path: str) -> str:
            return path.lower().replace("/", "\\")

        def fake_real_location(path: str) -> str:
            if key(path) == key(home) or key(path).startswith(key(home) + "\\"):
                return real + path[len(home) :]
            return path

        for name, value in (("on_windows", lambda: True), ("real_location", fake_real_location)):
            patcher = mock.patch.object(config_paths, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return real

    def cli_workspace(self, workflow: str = TEST_WORKFLOW):
        """The workspace the CLI writes to in this test.

        Artifacts moved under `.ai/workflows/<id>/` in 0.4.0, so a test that
        reads what a command wrote has to ask for the same workflow the command
        resolved rather than for `.ai/` itself.
        """
        from orchestra import workspace as ws

        return ws.Workspace(self.project, workflow=workflow).ensure()

    def init_git_repo(self) -> None:
        # Copying a template is what `git init` plus three `git config` calls
        # leave behind, without the processes. Copying over an existing `.git`
        # would reset HEAD, which re-running `git init` does not, so refuse.
        target = os.path.join(self.project, ".git")
        if os.path.exists(target):
            raise AssertionError("%s is already a git repository" % self.project)
        template = os.path.join(ensure_git_template(), ".git")
        shutil.copytree(template, target, ignore=shutil.ignore_patterns("hooks"))

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True, text=True)

    def commit_all(self, message: str = "wip") -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", message)


_T = TypeVar("_T")


def present(value: Optional[_T]) -> _T:
    """``value``, asserted to be there: a test's precondition, said out loud.

    For a call that returns ``None`` when there is nothing to return, used where
    the test has just made sure there is. Failing here says so, instead of a
    ``TypeError`` one line later -- and raises rather than asserts, so it holds
    under ``python -O`` too.
    """
    if value is None:
        raise AssertionError("expected a value, got None")
    return value


def run_entry(*argv: str) -> Tuple[int, str, str]:
    """Run the 2.0 entry in this process, returning (exit_code, stdout, stderr)."""
    # lazy: this module has to be imported before anything from `orchestra`
    # (see the top of this file).
    entry = load_entry()
    out, err = io.StringIO(), io.StringIO()
    # The entry hardens git through os.environ; that stays in this call.
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        mock.patch.dict(os.environ),
    ):
        code = entry.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def run_cli(*argv: str) -> Tuple[int, str, str]:
    """A 2.0 command run as a user types it, through the entry: (exit_code, stdout, stderr)."""
    return run_entry(*argv)


@contextlib.contextmanager
def mock_writing():
    """Let a writing role run on ``mock`` in this process, and do what its ``<role>.edits.json`` asks.

    ``verified.probing()``: the mock holds no clearance and never will, so a
    writing role reaches it only inside probing, and its edits are applied
    only there too. Probing is a context of this process: a child process,
    a stage worker included, never inherits it.
    """
    from orchestra import verified

    with verified.probing():
        yield


#: The fake writer's adapter and CLI (T2 plan, 4d): ``fakewriter_cleared`` installs it.
FAKEWRITER = "fakewriter"


def fakewriter_cleared(case: "IsolatedCase", roles: Sequence[str] = ("implementer", "fixer")) -> Any:
    """Install ``tests/fixtures/providers/fakewriter.py`` as a user adapter and clear ``roles`` for it.

    The adapter is copied into ``<DEV_ORCHESTRA2_HOME>/providers/``, where every
    worker the test starts loads it too, and its clearance is recorded under
    ``verified.probing()`` in that same home -- the test's temp one, which the
    workers inherit. Asserted here: the record resolves inside the test's temp
    directory, so no clearance of the developer's is read or written. Each
    role's entry carries the ``LaunchSpec`` hash the current code computes,
    which a run anywhere must match. Returns the provider.
    """
    # lazy: this module has to be imported before anything from `orchestra`
    # (see the top of this file).
    from orchestra import verified
    from orchestra.providers import base as provider_base
    from orchestra.providers import get_provider

    case.write_user_provider(FAKEWRITER, fixture_text("providers", "fakewriter.py"))
    case.load_user_providers()
    provider_base.clear_discovery_cache()
    provider = get_provider(FAKEWRITER)
    record = verified.roles_record_path(FAKEWRITER)
    tmp = os.path.normcase(os.path.realpath(case.tmp))
    if os.path.commonpath([os.path.normcase(os.path.realpath(record)), tmp]) != tmp:
        raise AssertionError("the fake writer's clearance would go to %s, outside the test" % record)
    results = {
        role: {
            "verdict": verified.VERDICT_PASS,
            "launch_spec": provider.role_launch(role, case.project).sha256(),
            "push_succeeded": False,
        }
        for role in roles
    }
    with verified.probing():
        verified.record_roles_clearance(
            FAKEWRITER,
            str(provider.version()[0]),
            str(provider.which()),
            results,
            case.project,
            [case.project],
        )
    return provider


#: The variables ``tests/fixtures/bin/git`` reads, and the hook that starts it on Windows.
GIT_LOG_ENV = "DEV_ORCHESTRA_TEST_GIT_LOG"
GIT_REAL_ENV = "DEV_ORCHESTRA_TEST_REAL_GIT"
GIT_SHIM_ENV = "DEV_ORCHESTRA_TEST_GIT_SHIM"


class GitLog:
    """What the logging git shim recorded: one dict per call (``at``, ``argv``, ``cwd``, ``pid``)."""

    def __init__(self, directory: str) -> None:
        self.directory = directory

    def calls(self) -> List[Dict[str, Any]]:
        """Every call so far, oldest first."""
        import json  # lazy: only a test that reads the shim's log needs it

        found: List[Dict[str, Any]] = []
        names = sorted(os.listdir(self.directory)) if os.path.isdir(self.directory) else []
        for name in names:
            with open(os.path.join(self.directory, name), encoding="utf-8") as handle:
                found.append(json.load(handle))
        return sorted(found, key=lambda call: float(call["at"]))

    def after(self, moment: float) -> List[Dict[str, Any]]:
        """The calls that started after ``moment`` (``time.time()`` seconds)."""
        return [call for call in self.calls() if float(call["at"]) > moment]


@contextlib.contextmanager
def git_shim(case: "IsolatedCase"):
    """Put ``tests/fixtures/bin/git`` in front of git for this process and every one it starts.

    On POSIX a copy, made executable with this interpreter in its shebang, is
    first on ``PATH``. On Windows, where only ``git.exe`` is found on
    ``PATH``, ``tests/fixtures/bin/windows`` joins ``PYTHONPATH`` after the CLI
    guard (which loads it as the next ``sitecustomize`` in every Python child)
    and the same hook is installed here. Yields a :class:`GitLog`.
    """
    real = shutil.which("git")
    if not real:
        raise unittest.SkipTest("git is required")
    bin_dir = os.path.join(case.tmp, "git-shim")
    os.makedirs(bin_dir, exist_ok=True)
    shim = os.path.join(bin_dir, "git")
    source = fixture_text("bin", "git").split("\n", 1)[1]
    with open(shim, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("#!%s\n%s" % (sys.executable, source))
    os.chmod(shim, 0o755)
    log = GitLog(os.path.join(case.tmp, "git-log"))
    changes = {GIT_LOG_ENV: log.directory, GIT_REAL_ENV: os.path.abspath(real), GIT_SHIM_ENV: shim}
    hook: Optional[ModuleType] = None
    if os.name == "nt":
        hooks = fixture_path("bin", "windows")
        changes["PYTHONPATH"] = os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), hooks]))
        spec = importlib.util.spec_from_file_location(
            "dev_orchestra_git_shim_hook", os.path.join(hooks, "sitecustomize.py")
        )
        if spec is None or spec.loader is None:
            raise ImportError("cannot load the git shim's Windows hook")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
    else:
        changes["PATH"] = os.pathsep.join([bin_dir, os.environ.get("PATH", "")])
    with mock.patch.dict(os.environ, changes):
        original = hook.install(shim) if hook is not None else None
        try:
            yield log
        finally:
            if hook is not None:
                hook.uninstall(original)


#: Every role of the 2.0 cast on the mock provider, as ``roles:`` entries.
MOCK_ROLES: Dict[str, Any] = {
    name: {"provider": "mock"}
    for name in (
        "architect",
        "questioner",
        "design_reviewer",
        "implementer",
        "code_reviewer",
        "fixer",
        "fix_checker",
    )
}

#: The global test command ``start`` freezes in the CLI tests.
CLI_TEST_COMMAND = ["python", "-m", "unittest"]


class CliCase(IsolatedCase):
    """A git repository, a global configuration with every seat on mock, and the mock's replies.

    The mock reads ``<role>.txt`` from :attr:`mock_dir` and appends a line per
    run to :attr:`trace`, so a test says what each seat answers and can tell
    that a refused command ran nothing.
    """

    REQUEST = "Add a channel column to orders.\n"

    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(self.mock_dir)
        self.trace = os.path.join(self.tmp, "mock-trace.jsonl")
        os.environ["DEV_ORCHESTRA2_MOCK_DIR"] = self.mock_dir
        os.environ["DEV_ORCHESTRA2_MOCK_TRACE"] = self.trace
        self.configure()
        self.request_file = os.path.join(self.tmp, "request.md")
        with open(self.request_file, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(self.REQUEST)

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        """Write the global configuration: every role on mock but ``drop``, then ``roles`` and ``blocks``."""
        from orchestra import config as config_mod

        seated = {name: value for name, value in MOCK_ROLES.items() if name not in drop}
        data: Dict[str, Any] = {
            "version": 2,
            "roles": dict(seated, **(roles or {})),
            "design": {"max_question_rounds": 2},
            "review": {"design": {"max_iterations": 2}},
            "tests": {"commands": [CLI_TEST_COMMAND]},
            # High enough that no cast is cut: only the casting tests are about the ceiling.
            "budget": {"issue_usd": 1000},
        }
        data.update(blocks)
        # One reviewer after another: two threads appending to the mock's trace
        # at once can lose a line on Windows, and these tests count the lines.
        data["review"] = dict(data["review"], parallel=False)
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")

    def reply(self, role: str, text: str) -> str:
        """What the mock answers a run launched as ``role``."""
        path = os.path.join(self.mock_dir, role + ".txt")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def traced(self) -> List[Dict[str, Any]]:
        """Every mock run so far, in order."""
        import json

        if not os.path.exists(self.trace):
            return []
        with open(self.trace, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def workspace(self):
        from orchestra import workspace as ws

        return ws.Workspace(self.project, workflow=TEST_WORKFLOW)

    def state_bytes(self) -> Optional[bytes]:
        try:
            with open(self.workspace().state_path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def start(self) -> None:
        """``start`` on :data:`REQUEST`, asserted to succeed."""
        code, out, err = run_cli("start", "--request", self.request_file)
        if code != 0:
            raise AssertionError("start exited %d: %s%s" % (code, out, err))

    def refused_untouched(self, expected: int, *argv: str) -> str:
        """Run ``argv``; assert it exits ``expected``, runs no seat and leaves ``state.json`` as it was."""
        before_state = self.state_bytes()
        before_trace = len(self.traced())
        code, out, err = run_cli(*argv)
        if code != expected:
            raise AssertionError("%s exited %d, not %d: %s%s" % (argv, code, expected, out, err))
        if len(self.traced()) != before_trace:
            raise AssertionError("%s ran a seat" % (argv,))
        if self.state_bytes() != before_state:
            raise AssertionError("%s changed state.json" % (argv,))
        return err


def load_entry() -> ModuleType:
    """``scripts/dev_orchestra2.py`` as a module, loaded once."""
    loaded = sys.modules.get("dev_orchestra_entry")
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(
        "dev_orchestra_entry", os.path.join(SCRIPTS_DIR, "dev_orchestra2.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load the entry")
    module = importlib.util.module_from_spec(spec)
    sys.modules["dev_orchestra_entry"] = module
    spec.loader.exec_module(module)
    return module


def read_file(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class _Completed:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def pretend_claude_is_installed(case, help_text: Optional[str] = CLAUDE_HELP):
    """The claude adapter answering from fixtures: installed, 2.1.283, and
    ``--help`` reading as ``help_text`` (None: it cannot be read)."""
    from orchestra.providers.claude import ClaudeProvider

    def capture(self, command, timeout=30):
        return None if help_text is None else _Completed(help_text)

    for name, value in (
        ("which", lambda self: "claude"),
        ("version", lambda self: ("2.1.283 (Claude Code)", None)),
        ("_capture", capture),
    ):
        case.addCleanup(setattr, ClaudeProvider, name, getattr(ClaudeProvider, name))
        setattr(ClaudeProvider, name, value)


UNLISTED_CLAUDE = "1.0.0 (Claude Code)"


def pretend_claude_version(case, version):
    from orchestra.providers.claude import ClaudeProvider

    case.addCleanup(setattr, ClaudeProvider, "version", ClaudeProvider.version)
    ClaudeProvider.version = lambda self: (version, None)


def record_resume_pass(root, version=UNLISTED_CLAUDE, mechanism=None):
    from orchestra import verified
    from orchestra.providers.claude import READ_ONLY_MECHANISM

    verified.record_pass(
        "claude",
        version,
        READ_ONLY_MECHANISM if mechanism is None else mechanism,
        list(verified.REQUIRED_RESUME_CHECKS),
        "sonnet",
        root,
    )


def spend_the_runtime_budget(workspace, limit=None):
    """Put the runtime budget at its limit without running anything for hours.

    Written straight onto the ledger because the only other way to get there is
    to actually delegate that much execution.
    """
    from orchestra import ledger as ledger_mod

    settings = dict(ledger_mod.DEFAULT_BUDGETS)
    book = ledger_mod.Ledger(workspace, settings)
    ledger = book.load()
    ledger["runtime_seconds"] = float(limit or settings["max_runtime_seconds"])
    book._write(ledger)
    return book


def usage_dict(**fields: Any) -> Dict[str, Any]:
    """``Usage.to_dict()`` of a run whose prompt was ``"prompt"``, written
    out key by key, with ``fields`` changed."""
    expected: Dict[str, Any] = {
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "cost_usd": None,
        "billed_tokens": None,
        "prompt_chars": len("prompt"),
        "tool_uses": None,
        "tool_uses_by_name": None,
        "tool_output_chars": None,
        "source": "unreported",
        "measured": False,
    }
    expected.update(fields)
    return expected


def fixture_path(kind: str, name: str) -> str:
    """Where ``tests/fixtures/<kind>/<name>`` is."""
    return os.path.join(FIXTURES_DIR, kind, name)


def sink_lines(path: str) -> List[str]:
    """The tool lines an ``activity.Sink`` wrote to ``path``; none when it wrote no file."""
    from orchestra import activity

    return [line["line"] for line in (activity.read(path) or {"lines": []})["lines"]]


def fixture_text(kind: str, name: str) -> str:
    """``tests/fixtures/<kind>/<name>``, read as UTF-8."""
    with open(fixture_path(kind, name), encoding="utf-8") as handle:
        return handle.read()


def codex_fork_help() -> str:
    """``codex exec fork --help`` as codex-cli 0.156.1 printed it."""
    return fixture_text("codex", "fork-help.txt")


def count_decoding(stack: contextlib.ExitStack, stdout: str, modules: Sequence[Any]) -> List[str]:
    """Every call of ``json_lines`` on ``stdout``, through any of ``modules``,
    until ``stack`` closes. A module that has no ``json_lines`` of its own
    cannot call it, so it is passed over."""
    calls: List[str] = []
    for module in modules:
        if not hasattr(module, "json_lines"):
            continue

        def counting(text, original=module.json_lines):
            if text == stdout:
                calls.append(text)
            return original(text)

        stack.enter_context(mock.patch.object(module, "json_lines", counting))
    return calls


def has_git() -> bool:
    return shutil.which("git") is not None


def is_link(path: str) -> bool:
    """A symlink, or on Windows any reparse point, which a junction is.

    ``os.path.islink`` is false for a junction before Python 3.12, so a walk
    or a copy of the tree would follow one -- into the checkout itself, when
    a project install was made there.
    """
    if os.path.islink(path):
        return True
    if os.name != "nt":
        return False
    try:
        attributes = os.lstat(path).st_file_attributes
    except OSError:
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def make_dir_link(link: str, target: str) -> None:
    """A link to a directory: a junction on Windows, which needs no privilege; a symlink elsewhere."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)
    else:
        os.symlink(target, link)


def remove_link(path: str) -> None:
    """Remove a link made by ``make_dir_link`` without touching what it points at."""
    if os.name == "nt":
        os.rmdir(path)
    else:
        os.unlink(path)


def remove_tree(path: str) -> None:
    """``rmtree`` that also removes read-only files, which git's objects are."""

    def retry_writable(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if not os.path.exists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry_writable)
    else:
        shutil.rmtree(path, onerror=retry_writable)


def create_git_template() -> str:
    """Make a directory holding a freshly initialised `.git`; removing it is the caller's."""
    path = tempfile.mkdtemp(prefix="devorchestra-git-template-")
    try:
        subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
        with open(os.path.join(path, ".git", "config"), "a", encoding="utf-8", newline="\n") as handle:
            handle.write(GIT_TEMPLATE_CONFIG)
    except BaseException:
        remove_tree(path)
        raise
    return path


def ensure_git_template() -> str:
    """The template `init_git_repo()` copies: the runner's if it passed one, else this process's."""
    global _git_template
    shared = os.environ.get(GIT_TEMPLATE_ENV)
    if shared and os.path.isdir(os.path.join(shared, ".git")):
        return shared
    if _git_template is None:
        _git_template = create_git_template()
        atexit.register(remove_tree, _git_template)
    return _git_template
