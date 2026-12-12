#!/usr/bin/env python3
"""Record what the 1.x adapters build, so 2.0 can be held to it (N20).

The push guard changes what a launch looks like for writing roles, and
nothing else may change for reading ones: a plan or review run of claude,
codex or agy must start the same command 1.6.0 started, and its environment
may differ only in what layer 1 sets or scrubs. These fixtures are that
baseline, taken from the 1.x code itself rather than from memory:

    python tests/make_golden_argv.py --source ../dev-orchestra-1.x/scripts

imports the 1.x package's ``providers`` from ``--source`` **in a child
process** (``python -I``; the 2.0 suite blocks that package in its own
processes) and
writes ``tests/fixtures/golden_argv/<provider>-<mode>.json`` for claude,
codex and agy in plan and review, and ``env.json`` from the 1.x
``_child_env`` formula.

The inputs are fixed and nothing is started: ``which``, ``version`` and
``_capture`` answer from constants here, so ``--help`` and ``--version``
read the same on every machine and no CLI needs to be installed.
``test_golden_argv`` runs the same driver against ``scripts/orchestra`` and
compares. Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import subprocess
import sys
from typing import Any, Dict, Iterator, List, Optional, Sequence
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_DIR = os.path.join(REPO_ROOT, "tests", "fixtures", "golden_argv")

PROVIDERS = ("claude", "codex", "agy")
MODES = ("plan", "review")

#: The fixed inputs every capture uses.
CWD = "<CWD>"
MODEL = "golden-model"
VERSIONS = {
    "claude": "2.1.283 (Claude Code)",
    "codex": "codex-cli 0.156.1",
    "agy": "agy 1.5.7",
}

#: ``claude --help`` reduced to the options the adapter reads, in its layout.
CLAUDE_HELP = """\
Usage: claude [options] [command] [prompt]

Options:
  --include-partial-messages            Include partial message chunks as they
                                        arrive
  --model <model>                       Model for the current session
  --permission-mode <mode>              Permission mode to use for the session
                                        (choices: "acceptEdits", "auto",
                                        "bypassPermissions", "manual",
                                        "dontAsk", "plan")
  -p, --print                           Print response and exit
  --restricted                          Restricted mode
  --strict-mcp-config                   Only use MCP servers from --mcp-config
  --tools <tools...>                    Specify the list of available tools
  --fork-session                        When resuming, create a new session ID
  -r, --resume [value]                  Resume a conversation by session ID
"""

HELP = {"claude": CLAUDE_HELP, "codex": "Usage: codex [OPTIONS] [PROMPT]\n", "agy": "Usage: agy [options]\n"}

#: The environment ``_child_env`` is computed from, and the caller's overrides.
INPUT_ENV = {
    "PATH": "/golden/bin",
    "HOME": "/golden/home",
    "LANG": "C.UTF-8",
    "ANTHROPIC_API_KEY": "golden-anthropic",
    "CLAUDE_CODE_OAUTH_TOKEN": "golden-oauth",
    "OPENAI_API_KEY": "golden-openai",
    "GIT_DIR": "/golden/repo/.git",
    "GIT_ASKPASS": "/golden/askpass",
    "SSH_ASKPASS": "/golden/ssh-askpass",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "url.golden.insteadOf",
    "GIT_CONFIG_VALUE_0": "origin",
    "GH_TOKEN": "golden-gh",
    "GITHUB_TOKEN": "golden-github",
    "SSH_AUTH_SOCK": "/golden/agent.sock",
}
OVERRIDES = {"GIT_ALLOW_PROTOCOL": "file", "GITLAB_TOKEN": "golden-gitlab", "GOLDEN_OVERRIDE": "1"}


class _Completed:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def _adapter(package: str, provider: str) -> Any:
    """``provider``'s built-in adapter from ``package``, answering from constants."""
    classes = {"claude": "ClaudeProvider", "codex": "CodexProvider", "agy": "AgyProvider"}
    module = importlib.import_module("%s.providers.%s" % (package, provider))
    adapter = getattr(module, classes[provider])()

    def capture(command: Sequence[str], timeout: int = 30) -> Optional[_Completed]:
        args = list(command[1:])
        if args == ["--version"]:
            return _Completed(VERSIONS[provider] + "\n")
        if args and args[-1] == "--help":
            return _Completed(HELP[provider])
        return None

    adapter.which = lambda: adapter.executable
    adapter.version = lambda: (VERSIONS[provider], None)
    adapter._capture = capture
    if provider == "codex":
        adapter.configured_model = lambda: None
    return adapter


def argv_of(package: str, provider: str, mode: str, role: Optional[str] = None) -> Dict[str, List[str]]:
    """The commands ``provider`` builds for ``mode``: with a model, and with the CLI's default.

    ``role`` is passed to ``command_line`` only when given, as ``run(role=)``
    passes it on through ``command_kwargs`` (T1 PR 2, part B); 1.x has none.
    """
    base = importlib.import_module("%s.providers.base" % package)
    adapter = _adapter(package, provider)
    kwargs: Dict[str, Any] = {} if role is None else {"role": role}
    found: Dict[str, List[str]] = {}
    for case, argument in (("model", MODEL), ("cli-default", None)):
        resolved = base.ResolvedModel(provider, "golden", "pinned", argument, argument or "default", "golden")
        found[case] = list(adapter.command_line(mode, resolved, CWD, (), None, **kwargs))
    return found


@contextlib.contextmanager
def _environment(env: Dict[str, str]) -> Iterator[None]:
    with mock.patch.dict(os.environ, env, clear=True):
        yield


def env_of(package: str, provider: Optional[str] = None) -> Dict[str, Any]:
    """``_child_env(OVERRIDES)`` with the process environment set to :data:`INPUT_ENV`."""
    execution = importlib.import_module("%s.execution" % package)
    if provider is None:
        adapter = importlib.import_module("%s.providers.base" % package).Provider()
    else:
        adapter = _adapter(package, provider)
    with _environment(dict(INPUT_ENV)):
        env = adapter._child_env(dict(OVERRIDES))
    return {"delegated_env": execution.DELEGATED_ENV, "env": dict(sorted(env.items()))}


def capture(package: str, role: Optional[str] = None) -> Dict[str, Any]:
    """Everything the fixtures hold, as ``package`` builds it.

    With ``role`` (2.0 only: 1.x has no ``roles``), only that role's own mode
    is captured, since a run in any other mode is refused.
    """
    modes = MODES
    if role is not None:
        modes = tuple(
            mode for mode in MODES if mode == importlib.import_module("%s.roles" % package).role(role).mode
        )
    found: Dict[str, Any] = {}
    for provider in PROVIDERS:
        for mode in modes:
            found["%s-%s" % (provider, mode)] = {
                "provider": provider,
                "mode": mode,
                "cwd": CWD,
                "model": MODEL,
                "version": VERSIONS[provider],
                "argv": argv_of(package, provider, mode, role),
            }
    found["env"] = {"input_env": INPUT_ENV, "overrides": OVERRIDES, **env_of(package)}
    for provider in PROVIDERS:
        found["env-%s" % provider] = env_of(package, provider)
    return found


def capture_in_child(
    source: str, package: str, role: Optional[str] = None, timeout: int = 120
) -> Dict[str, Any]:
    """:func:`capture`, run by ``python -I`` with ``source`` first on ``sys.path``."""
    command = [
        sys.executable,
        "-I",
        os.path.abspath(__file__),
        "--child",
        "--source",
        source,
        "--package",
        package,
    ]
    if role is not None:
        command += ["--role", role]
    env = {
        **os.environ,
        "DEV_ORCHESTRA_NO_USER_PROVIDERS": "1",
        "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1",
    }
    completed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", env=env, timeout=timeout
    )
    if completed.returncode != 0:
        raise RuntimeError("capturing %s from %s failed:\n%s" % (package, source, completed.stderr))
    return json.loads(completed.stdout)


def fixture_files(found: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """File name -> content: one per (provider, mode), and ``env.json``."""
    files = {"%s.json" % key: value for key, value in found.items() if not key.startswith("env")}
    files["env.json"] = {key: found[key] for key in found if key.startswith("env")}
    return files


def write_fixtures(found: Dict[str, Any], directory: str = FIXTURE_DIR) -> List[str]:
    os.makedirs(directory, exist_ok=True)
    written = []
    for name, content in sorted(fixture_files(found).items()):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(content, indent=2, sort_keys=True) + "\n")
        written.append(path)
    return written


def _child(source: str, package: str, role: Optional[str]) -> int:
    sys.path.insert(0, os.path.abspath(source))
    sys.stdout.write(json.dumps(capture(package, role)))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--source", required=True, help="a 1.x scripts directory, holding orchestrator/")
    parser.add_argument(
        "--package", default="orchestrator", help="the package to import (default: orchestrator)"
    )
    parser.add_argument(
        "--out", default=FIXTURE_DIR, help="where to write (default: tests/fixtures/golden_argv)"
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--role", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.child:
        return _child(args.source, args.package, args.role)
    if not os.path.isdir(os.path.join(args.source, args.package)):
        parser.error("%s has no %s package" % (args.source, args.package))
    for path in write_fixtures(capture_in_child(args.source, args.package), args.out):
        sys.stdout.write("wrote %s\n" % os.path.relpath(path, REPO_ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
