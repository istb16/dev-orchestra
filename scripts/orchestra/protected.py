"""The protected paths: the one list the guard's baseline and every change-set check read (T4 plan, 1.1).

A path is protected when a role writing it could change what the CLI, the
host or git does on the user's behalf, or what the next role is told:

- at the top of a work tree, every ``.dev-orchestra.*`` and ``.git*`` entry
  with all it holds, and the directories of :data:`PROTECTED_DIRS`;
- the files of :data:`PROTECTED_FILES` (the host's instruction files, the
  MCP config and the agent configs ``push_guard`` names);
- CI: :data:`CI_DIRS` with all they hold and :data:`CI_FILES`;
- the instruction files in force: the sources ``start`` froze into
  ``execution/instructions.json`` and ``instructions.watched_paths``;
- the project config file, wherever it lies inside the repository;
- the workspace container and every ``core.hooksPath`` directory inside the
  repository.

Names are compared case-folded: on a filesystem that folds case (Windows,
macOS) ``.CLAUDE/x`` written in a worktree lands in the main tree's
``.claude/``.

:data:`TEST_INFRA` is skill rule (g)'s list of the files a test run executes
before any test: ``conftest.py`` and ``Makefile`` anywhere, the build and test
runner configs, ``**/fixtures/**`` and the repository files ``tests.commands``
names. They are **not** protected -- they are ordinary code a role is asked to
change (T2's decision) -- and the list is read only for ``drive``'s
``test-infra`` stop.

:data:`SECRET_GLOBS` is apart from both: a path that looks like it holds a
secret may be changed, but its content is never put in a prompt
(:func:`is_secret`).
"""

from __future__ import annotations

import fnmatch
import os
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import instructions, push_guard
from . import workspace as ws
from .config import LoadedConfig
from .review_common import withholds

#: Paths whose content is never sent to a role: the callers scope and the fix check read this list.
SECRET_GLOBS: Tuple[str, ...] = (
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
    "**/id_*",
    "*credentials*",
    "*.p12",
    "*.pfx",
    "**/.npmrc",
    "**/.netrc",
    "*.tfvars",
    "*.keystore",
    "*secret*",
    "*token*",
)

#: :data:`SECRET_GLOBS` as ``withholds`` reads them: the base name alone, at any depth.
_SECRET_NAMES = tuple(dict.fromkeys(p[3:] if p.startswith("**/") else p for p in SECRET_GLOBS))

#: Directories at the top of a work tree whose whole content is protected.
PROTECTED_DIRS: Tuple[str, ...] = (".claude", ".codex", ".husky", ".githooks")

#: Files at the top of a work tree that are protected, beside every
#: ``.dev-orchestra.*`` and ``.git*`` entry and the agent config ``push_guard``
#: names.
PROTECTED_FILES: Tuple[str, ...] = (
    ".mcp.json",
    "CLAUDE.md",
    "AGENTS.md",
    *sorted({path for paths in push_guard.REPOSITORY_AGENT_CONFIG.values() for path in paths}),
    *push_guard.WORKTREE_AGENT_CONFIG,
)

#: CI directories at the top of a work tree, protected with all they hold.
CI_DIRS: Tuple[str, ...] = (".github", ".circleci", ".buildkite")

#: CI files at the top of a work tree.
CI_FILES: Tuple[str, ...] = (".gitlab-ci.yml", "azure-pipelines.yml", "Jenkinsfile", ".travis.yml")

#: The top-level prefixes protected with all they hold, whatever follows.
TOP_PREFIXES: Tuple[str, ...] = (".dev-orchestra.", ".git")

#: Skill rule (g)'s test-infrastructure names (never protected; ``drive``'s
#: ``test-infra`` stop reads them): base names matched anywhere, and globs.
TEST_INFRA_NAMES: Tuple[str, ...] = ("conftest.py", "Makefile")
TEST_INFRA_GLOBS: Tuple[str, ...] = (
    "*.mk",
    "package.json",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "tox.ini",
    "noxfile.py",
    "pytest.ini",
)
#: Any path with a ``fixtures`` directory on it.
TEST_INFRA_DIR = "fixtures"
TEST_INFRA: Tuple[str, ...] = (*TEST_INFRA_NAMES, *TEST_INFRA_GLOBS, "**/%s/**" % TEST_INFRA_DIR)


def _fold(path: str) -> str:
    return path.replace("\\", "/").casefold()


def is_secret(path: str) -> bool:
    """Whether ``path`` looks like it holds a secret; case is ignored, as a file system may."""
    return bool(withholds(path.lower(), _SECRET_NAMES))


def frozen_sources(workspace: ws.Workspace) -> List[str]:
    """The repository paths of the ``file`` sources ``start`` froze into ``instructions.json``.

    Read as the file is, with no digest check: a path it names is protected
    whatever else is wrong with it, and the digest is checked where the text
    is used (``instructions.frozen``).
    """
    data = ws.read_json(instructions.frozen_path(workspace), None)
    roles = data.get("roles") if isinstance(data, dict) else None
    found: List[str] = []
    for entry in roles.values() if isinstance(roles, dict) else ():
        sources = entry.get("sources") if isinstance(entry, dict) else None
        for source in sources if isinstance(sources, list) else ():
            path = source.get("path") if isinstance(source, dict) else None
            parts = ws.repository_parts(path) if isinstance(path, str) and path else None
            if parts and "/".join(parts) not in found:
                found.append("/".join(parts))
    return found


class ProtectedSet:
    """The protected paths of one repository, for one run: its own CI, instruction files and hooks."""

    def __init__(
        self,
        files: Dict[str, str],
        prefixes: Dict[str, str],
        walk: Sequence[str],
    ) -> None:
        #: Folded repository path -> why it is protected.
        self._files = dict(files)
        #: Folded directory prefix (ending in ``/``) -> why.
        self._prefixes = dict(prefixes)
        self._walk = tuple(walk)

    @classmethod
    def build(
        cls, workspace: ws.Workspace, loaded: Optional[LoadedConfig] = None, hooks: Sequence[str] = ()
    ) -> "ProtectedSet":
        """The set for ``workspace``'s repository; ``loaded`` adds the instruction and config files in force.

        ``hooks`` are the ``core.hooksPath`` directories of the repository
        (absolute); one inside the repository is protected with all it holds.
        """
        files: Dict[str, str] = {}
        prefixes: Dict[str, str] = {}
        walk: List[str] = [*PROTECTED_DIRS, *CI_DIRS]

        def add(path: str, why: str) -> None:
            key = _fold(path)
            if key and key not in files:
                files[key] = why
                if path not in walk:
                    walk.append(path)

        for path in PROTECTED_FILES:
            add(path, "agent or host config")
        for path in CI_FILES:
            add(path, "CI")
        for name in PROTECTED_DIRS:
            prefixes[_fold(name) + "/"] = "agent or host config"
        for name in CI_DIRS:
            prefixes[_fold(name) + "/"] = "CI"
        for path in frozen_sources(workspace):
            add(path, "instruction file")
        if loaded is not None:
            for path in instructions.watched_paths(loaded):
                add(path, "instruction file or project config")
            project = ws.inside_root(loaded.project_path, loaded.root) if loaded.project_path else ""
            if project:
                add(project, "project config")
        container = ws.inside_root(workspace.container, workspace.root)
        if container:
            prefixes[_fold(container) + "/"] = "the workspace"
        for directory in hooks:
            relative = ws.inside_root(directory, workspace.root)
            if relative:
                prefixes[_fold(relative) + "/"] = "hooks"
        return cls(files, prefixes, walk)

    def reason(self, path: str) -> str:
        """Why the repository path ``path`` is protected, compared case-folded; "" when it is not."""
        folded = _fold(path).strip("/")
        if not folded:
            return ""
        first = folded.split("/", 1)[0]
        if first.startswith(TOP_PREFIXES):
            return "git or dev-orchestra config"
        found = self._files.get(folded)
        if found:
            return found
        for prefix, why in self._prefixes.items():
            if (folded + "/").startswith(prefix):
                return why
        return ""

    def top_name(self, name: str) -> bool:
        """Whether a name at the top of a work tree is protected, with all it holds."""
        folded = name.casefold()
        return folded.startswith(TOP_PREFIXES) or folded + "/" in self._prefixes or folded in self._files

    def walk_roots(self) -> Tuple[str, ...]:
        """The repository paths the protected baseline walks under each top (``stage_runner``)."""
        return self._walk


def is_test_infra(path: str, commands: Iterable[Sequence[str]] = ()) -> bool:
    """Whether ``path`` (repository-relative) is on :data:`TEST_INFRA`, or a file ``tests.commands`` names."""
    text = path.replace("\\", "/").strip("/")
    if not text:
        return False
    parts = text.split("/")
    name = parts[-1]
    if name in TEST_INFRA_NAMES or any(fnmatch.fnmatchcase(name, glob) for glob in TEST_INFRA_GLOBS):
        return True
    if TEST_INFRA_DIR in parts[:-1]:
        return True
    return text in command_files(commands)


def command_files(commands: Iterable[Sequence[str]]) -> List[str]:
    """The words of ``tests.commands`` that read as repository files: a path (``scripts/run.sh``) or a name
    with an extension (``run_tests.sh``); options and words with neither are left out."""
    found: List[str] = []
    for command in commands:
        for word in command if isinstance(command, (list, tuple)) else ():
            if not isinstance(word, str) or not word or word.startswith("-"):
                continue
            text = word.replace("\\", "/")
            text = text[2:] if text.startswith("./") else text
            if "/" not in text and not os.path.splitext(text)[1]:
                continue
            parts = ws.repository_parts(text)
            if parts and "/".join(parts) not in found:
                found.append("/".join(parts))
    return found


def describe(found: Sequence["tuple[str, str]"]) -> List[str]:
    """``path (protected: why)`` lines for a stop's detail."""
    return ["%s (protected: %s)" % (path, why) for path, why in found]
