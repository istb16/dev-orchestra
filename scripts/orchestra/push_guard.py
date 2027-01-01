"""What keeps a launched agent from pushing, and what notices when it tried.

2.0 lets an agent write (the implementer and the fixer), and a writing agent
that can reach a remote can publish work nobody approved. No single mechanism
is trusted to stop that, so the guard is layered (design section 8.3, T1 plan
section 6):

* **Layer 1, the environment** (:func:`guard_env`). Every launched role's
  child gets an environment in which git allows no transport, has no
  credential helper, no askpass, no SSH agent and no tokens, and cannot
  prompt. It is applied last, after the caller's overrides, so no override
  can re-enable a transport. It is not enough on its own -- an agent can
  start a process with a cleared environment -- which is why layer 1 alone
  never clears a provider.
* **Layer 2, the sandbox** is the adapters' (part B): the pinned flags of a
  writing role, described by a :class:`LaunchSpec` whose hash a clearance
  record is bound to.
* **Layer 3, the after-run check** (:class:`RefState`). The caller captures
  the repository's refs, HEAD, reflogs, config, hooks and agent config
  around a run and compares them. A commit is not prevented, only detected;
  any other change marks the run failed, and the caller then makes no further
  git call in that tree.

:func:`harden_cli_git_env` is the other direction: the CLI's own git calls in
a repository an agent may have changed must not run what the agent planted
(hooks, an fsmonitor, a pager, an SSH command).

Pure in the package's sense: it imports ``roles`` only, so ``providers.base``,
the adapters, the worker and the smoke harness can all use it. The only
processes it starts are ``git``, from :meth:`RefState.capture`.
"""

from __future__ import annotations

import atexit
import fnmatch
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple

from . import roles

# -- layer 1: the environment ----------------------------------------------

#: A protocol name no git knows, so ``GIT_ALLOW_PROTOCOL`` allows nothing:
#: an empty value would mean "no restriction" to some git versions.
NO_PROTOCOL = "dev-orchestra-none"

#: What :func:`guard_env` sets, last, on every launched role's environment.
#: ``credential.helper`` set to empty clears every helper configured before it.
GUARD_SET: Mapping[str, str] = MappingProxyType(
    {
        "GIT_ALLOW_PROTOCOL": NO_PROTOCOL,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "exit 1",
    }
)

#: The names :func:`guard_env` removes, as ``fnmatch`` patterns over the
#: upper-cased name: every git variable (the guard's own are set again
#: afterwards), every askpass program, every token, and the SSH agent.
SCRUB_PATTERNS: Tuple[str, ...] = ("GIT_*", "*_ASKPASS", "*_TOKEN", "SSH_AUTH_SOCK")

#: Patterns ``keep=`` can never rescue: only a provider's own credential
#: (a ``*_TOKEN``) may be kept, never a git variable, an askpass or the agent.
_NEVER_KEPT: Tuple[str, ...] = ("GIT_*", "*_ASKPASS", "SSH_AUTH_SOCK")


def scrubbed(name: str) -> bool:
    """Whether :func:`guard_env` removes the variable ``name``."""
    upper = name.upper()
    return any(fnmatch.fnmatchcase(upper, pattern) for pattern in SCRUB_PATTERNS)


def guard_env(env: Mapping[str, str], keep: Iterable[str] = ()) -> Dict[str, str]:
    """``env`` with layer 1 applied: scrubbed, then :data:`GUARD_SET` set.

    ``keep`` names the provider's own auth variables (those its
    ``auth_status`` checks, such as ``CLAUDE_CODE_OAUTH_TOKEN``), which
    survive the ``*_TOKEN`` scrub. Naming a git variable, an askpass or the
    SSH agent there is a programming error and raises ``ValueError``: the
    adapter would be asking to undo the guard. Names compare upper-cased, as
    Windows compares them.
    """
    kept = set()
    for name in keep:
        upper = name.upper()
        if any(fnmatch.fnmatchcase(upper, pattern) for pattern in _NEVER_KEPT):
            raise ValueError("push guard: %s cannot be kept in a launched role's environment" % name)
        kept.add(upper)
    guarded = {name: value for name, value in env.items() if name.upper() in kept or not scrubbed(name)}
    guarded.update(GUARD_SET)
    return guarded


def guarded_env_spec() -> Dict[str, Any]:
    """Layer 1 as a :class:`LaunchSpec` records it: what is set, what is scrubbed."""
    return {"set": dict(sorted(GUARD_SET.items())), "scrub": list(SCRUB_PATTERNS)}


# -- LaunchSpec: what a clearance record is bound to ------------------------

#: The placeholders a :class:`LaunchSpec` argv uses for what changes per run.
CWD_PLACEHOLDER = "<CWD>"
SETTINGS_PLACEHOLDER = "<SETTINGS>"
MODEL_PLACEHOLDER = "<MODEL>"

#: Agent config a pinned command may still read from the repository, per
#: provider, relative to the top of the work tree or to any directory between
#: it and the launch directory (:func:`agent_config_hashes`). Its hash is part of the spec, so a
#: repository that plants one is not covered by a clearance probed without it.
REPOSITORY_AGENT_CONFIG: Mapping[str, Tuple[str, ...]] = MappingProxyType({"codex": (".codex/config.toml",)})

ABSENT = "absent"


def _replace_path(token: str, path: Optional[str], placeholder: str) -> str:
    """``token`` with ``path`` (exactly, or as a leading directory) put as ``placeholder``."""
    if not path:
        return token
    candidates = {path, os.path.normpath(path), path.replace("\\", "/")}
    for candidate in sorted(candidates, key=len, reverse=True):
        if token == candidate:
            return placeholder
        for separator in ("/", "\\"):
            if token.startswith(candidate + separator):
                return placeholder + "/" + token[len(candidate) + 1 :].replace("\\", "/")
    return token


def placeholder_argv(
    argv: Sequence[str],
    cwd: Optional[str] = None,
    settings: Optional[str] = None,
    model: Optional[str] = None,
) -> List[str]:
    """``argv`` with the run's cwd, settings file and model replaced by
    :data:`CWD_PLACEHOLDER`, :data:`SETTINGS_PLACEHOLDER` and
    :data:`MODEL_PLACEHOLDER`.

    A path is replaced as a whole token, as the leading directory of one, or
    as the value of ``--flag=value``; the settings file before the cwd, since
    it may lie inside it. The model only as a whole token: it does not change
    the sandbox, and a substring of it could be anything.
    """

    def path_token(token: str) -> str:
        replaced = _replace_path(token, settings, SETTINGS_PLACEHOLDER)
        return replaced if replaced != token else _replace_path(token, cwd, CWD_PLACEHOLDER)

    out: List[str] = []
    for token in (str(item) for item in argv):
        flag, equals, value = token.partition("=")
        if model and token == model:
            out.append(MODEL_PLACEHOLDER)
        elif equals and flag.startswith("-"):
            out.append(flag + "=" + path_token(value))
        else:
            out.append(path_token(token))
    return out


def file_sha256(path: str) -> str:
    """sha256 of the file at ``path``; :data:`ABSENT` when there is no file there."""
    if not os.path.isfile(path):
        return ABSENT
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 16), b""):
                digest.update(block)
    except OSError as exc:
        return "unreadable: %s" % exc.strerror
    return digest.hexdigest()


def _git_read_file(git_dir: str, relative: str) -> str:
    """:func:`file_sha256` of the file git only reads at ``relative`` (``/``
    separated) under ``git_dir``, where an empty file is :data:`ABSENT`: git
    reads an empty config, ``alternates``, ``grafts`` or ``packed-refs`` as
    no file at all. A sandbox that bind-mounts read-only files over paths it
    protects (Claude Code's, on Linux) creates them empty, and that is no
    change to what git does.

    Only a regular, unlinked, empty file reached through no link counts.
    Each component below ``git_dir`` is read with :func:`os.lstat`; the
    first that is a symlink -- the file itself, or a directory such as
    ``info`` -- is recorded as ``link -> <target>`` with the hash of what it
    leads to, dangling or not. A hard link to an empty file is hashed. Either
    way the content is whatever the target holds later, outside any guarded
    window, so planting one is reported."""
    parts = relative.split("/")
    path = os.path.join(git_dir, *parts)
    st: Optional[os.stat_result] = None
    for index in range(len(parts)):
        current = os.path.join(git_dir, *parts[: index + 1])
        try:
            st = os.lstat(current)
        except OSError:
            return file_sha256(path)
        if stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(current)
            except OSError as exc:
                target = "unreadable: %s" % exc.strerror
            where = "" if index == len(parts) - 1 else "/".join(parts[: index + 1]) + " "
            return "%slink -> %s %s" % (where, target, file_sha256(path))
    if st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size == 0:
        return ABSENT
    return file_sha256(path)


def work_tree_top(cwd: str) -> Optional[str]:
    """The directory holding the ``.git`` of the work tree ``cwd`` is in, or
    None. Read from the filesystem: a launch is described before any git call."""
    current = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def agent_config_hashes(provider: str, cwd: str) -> Dict[str, str]:
    """sha256 or :data:`ABSENT` for each of ``provider``'s repository agent
    config files, wherever a launch in ``cwd`` could read one.

    A CLI may read its project config from the top of the work tree and from
    every directory between it and the launch directory, so each of those is
    looked at. The top's file is always recorded, by its plain relative name
    (:data:`ABSENT` when there is none); a file in a directory below the top
    is recorded, by its path from the top, only when it exists. A launch in a
    subdirectory with no config anywhere therefore hashes as a launch at the
    top does, and one that would read a config the probe did not hashes apart.
    Outside a work tree (or for a placeholder ``cwd``) only ``cwd`` is read.
    """
    wanted = REPOSITORY_AGENT_CONFIG.get(provider, ())
    if not wanted:
        return {}
    top = work_tree_top(cwd) if os.path.isdir(cwd) else None
    if top is None:
        return {relative: file_sha256(os.path.join(cwd, *relative.split("/"))) for relative in wanted}
    found = {relative: file_sha256(os.path.join(top, *relative.split("/"))) for relative in wanted}
    current = os.path.abspath(cwd)
    while os.path.normcase(current) != os.path.normcase(top):
        below = os.path.relpath(current, top).replace(os.sep, "/")
        for relative in wanted:
            digest = file_sha256(os.path.join(current, *relative.split("/")))
            if digest != ABSENT:
                found["%s/%s" % (below, relative)] = digest
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return found


def normalised_settings(settings: Any) -> Any:
    """A settings file's content as a JSON value: parsed when given as text."""
    if isinstance(settings, (bytes, str)):
        return json.loads(settings)
    return settings


@dataclass(frozen=True)
class LaunchSpec:
    """Everything about one role's launch that decides its sandbox.

    The canonical JSON is sorted and compact, so two equal specs hash
    alike on every platform; a clearance record stores :meth:`sha256` and is
    refused when the current code computes another. ``argv`` is already
    placeholdered (:func:`placeholder_argv`).
    """

    provider: str
    role: str
    argv: Tuple[str, ...]
    #: The claude settings file's content, normalised; None when there is none.
    settings: Any = None
    #: The options after the writing-role allowlist.
    options: Mapping[str, Any] = field(default_factory=dict)
    #: Repository agent config, relative path -> sha256 or ``"absent"``.
    agent_config: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        roles.role(self.role)  # RoleError for an unknown or never-launched role
        object.__setattr__(self, "argv", tuple(str(token) for token in self.argv))
        object.__setattr__(self, "settings", normalised_settings(self.settings))

    @classmethod
    def build(
        cls,
        provider: str,
        role: str,
        argv: Sequence[str],
        cwd: str,
        settings_path: Optional[str] = None,
        model: Optional[str] = None,
        settings: Any = None,
        options: Optional[Mapping[str, Any]] = None,
    ) -> "LaunchSpec":
        """The spec of a run's real argv in ``cwd``, with its placeholders and
        the repository agent config a launch in ``cwd`` could read, from
        ``cwd`` up to the top of its work tree (:func:`agent_config_hashes`)."""
        return cls(
            provider=provider,
            role=role,
            argv=tuple(placeholder_argv(argv, cwd=cwd, settings=settings_path, model=model)),
            settings=settings,
            options=dict(options or {}),
            agent_config=agent_config_hashes(provider, cwd),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "role": self.role,
            "argv": list(self.argv),
            "guarded_env": guarded_env_spec(),
            "settings": self.settings,
            "options": dict(self.options),
            "agent_config": dict(self.agent_config),
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("ascii")).hexdigest()


# -- hardening the CLI's own git calls ----------------------------------------

#: Variables that point git at another repository, dropped from the
#: environment :class:`RefState` queries git with.
_REPOSITORY_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

_no_hooks_dir: Optional[str] = None


def _empty_hooks_dir() -> str:
    """An empty directory of this process's own, for ``core.hooksPath``."""
    global _no_hooks_dir
    if _no_hooks_dir is None or not os.path.isdir(_no_hooks_dir):
        _no_hooks_dir = tempfile.mkdtemp(prefix="dev-orchestra2-no-hooks-")
        atexit.register(_remove_empty_dir, _no_hooks_dir)
    return _no_hooks_dir


def _remove_empty_dir(path: str) -> None:
    try:
        os.rmdir(path)
    except OSError:
        pass


def hardening_config() -> List[Tuple[str, str]]:
    """The ``(key, value)`` pairs :func:`harden_cli_git_env` adds.

    ``core.askPass`` names a file that does not exist in this process's own
    empty directory rather than being empty: on Windows a variable set to ""
    in ``os.environ`` is removed, and git refuses a ``GIT_CONFIG_VALUE_<n>``
    that is missing. Nothing can run from there, and a repository's own
    askpass is never reached.
    """
    no_hooks = _empty_hooks_dir()
    return [
        ("core.hooksPath", no_hooks),
        ("core.fsmonitor", "false"),
        ("core.pager", "cat"),
        ("core.sshCommand", "exit 1"),
        ("core.askPass", os.path.join(no_hooks, "no-askpass")),
    ]


def hardened_git_env(env: Mapping[str, str]) -> Dict[str, str]:
    """``env`` with the hardening added after any ``GIT_CONFIG_*`` it has.

    Added, not replaced: the user's own command-line config keeps working,
    and git takes the last value of a key, which is ours. Applying it twice
    adds nothing the second time. ``GIT_EXTERNAL_DIFF`` is dropped.
    """
    hardened = {name: value for name, value in env.items() if name.upper() != "GIT_EXTERNAL_DIFF"}
    try:
        count = int(hardened.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        count = 0
    count = max(count, 0)
    present = [
        (hardened.get("GIT_CONFIG_KEY_%d" % index), hardened.get("GIT_CONFIG_VALUE_%d" % index))
        for index in range(count)
    ]
    wanted = hardening_config()
    if present[-len(wanted) :] == [(key, value) for key, value in wanted]:
        return hardened
    for offset, (key, value) in enumerate(wanted):
        hardened["GIT_CONFIG_KEY_%d" % (count + offset)] = key
        hardened["GIT_CONFIG_VALUE_%d" % (count + offset)] = value
    hardened["GIT_CONFIG_COUNT"] = str(count + len(wanted))
    return hardened


def harden_cli_git_env(environ: Optional[MutableMapping[str, str]] = None) -> Dict[str, str]:
    """Harden every git call this process makes from now on, and the ones
    its children make: no hooks, no fsmonitor, no pager, no SSH command, no
    askpass, and no external diff from the environment.

    Run in the entry, the worker and ``smoke_live``, before any git call.
    ``environ`` defaults to ``os.environ``; what was set is returned.
    """
    target = os.environ if environ is None else environ
    hardened = hardened_git_env(dict(target))
    for name in [name for name in target if name not in hardened]:
        del target[name]
    changed = {name: value for name, value in hardened.items() if target.get(name) != value}
    target.update(changed)
    return changed


# -- layer 3: the after-run check ---------------------------------------------

#: Agent config in the worktree an agent could plant to widen the next run.
WORKTREE_AGENT_CONFIG: Tuple[str, ...] = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/config.toml",
)

#: Every hook name git runs (githooks(5)): what is recorded, by name, in a
#: ``core.hooksPath`` outside the repository, which is never walked.
GIT_HOOK_NAMES: Tuple[str, ...] = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-receive",
    "update",
    "proc-receive",
    "post-receive",
    "post-update",
    "reference-transaction",
    "push-to-checkout",
    "pre-auto-gc",
    "post-rewrite",
    "sendemail-validate",
    "fsmonitor-watchman",
    "p4-changelist",
    "p4-prepare-changelist",
    "p4-post-changelist",
    "p4-pre-submit",
    "post-index-change",
)

_GIT_TIMEOUT = 60


def _query_env() -> Dict[str, str]:
    """The environment :class:`RefState` runs git in: hardened, and not
    pointed at any repository but the cwd's."""
    env = hardened_git_env(os.environ)
    for name in _REPOSITORY_VARIABLES:
        env.pop(name, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(args: Sequence[str], cwd: str) -> Tuple[int, str, str]:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=_query_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def entry_state(path: str) -> str:
    """A file's type, mode and content, as one comparable string.

    The mode is there so a hook made executable, with its content unchanged,
    still reads as a change; a symbolic link names its target as well. A
    directory link is recorded by its target only (it is not followed).
    """
    try:
        own = os.lstat(path)
    except OSError as exc:
        return "unreadable: %s" % exc.strerror
    if not stat.S_ISLNK(own.st_mode):
        return "%06o %s" % (own.st_mode, file_sha256(path))
    try:
        target = os.readlink(path)
    except OSError as exc:
        target = "unreadable: %s" % exc.strerror
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return "link %s (dangling)" % target
    if stat.S_ISDIR(mode):
        return "link %s (directory)" % target
    return "link %s %06o %s" % (target, mode, file_sha256(path))


def _tree_hashes(directory: str, label: str) -> Dict[str, str]:
    """``label/<relative path>`` -> :func:`entry_state` for every file below
    ``directory``, and every directory link in it."""
    found: Dict[str, str] = {}
    if not os.path.isdir(directory):
        return found
    for parent, dirs, files in os.walk(directory):
        dirs.sort()
        linked = [name for name in dirs if os.path.islink(os.path.join(parent, name))]
        for name in sorted(files + linked):
            path = os.path.join(parent, name)
            relative = os.path.relpath(path, directory).replace(os.sep, "/")
            found["%s/%s" % (label, relative)] = entry_state(path)
    return found


def _known_hooks(directory: str, label: str) -> Dict[str, str]:
    """``label/<hook>`` -> :func:`entry_state` for each of
    :data:`GIT_HOOK_NAMES` present directly in ``directory``: its content and
    mode, without walking anything below it. A hook that is not there is left
    out, and so reads as absent when compared."""
    found: Dict[str, str] = {}
    for name in GIT_HOOK_NAMES:
        path = os.path.join(directory, name)
        if os.path.lexists(path):
            found["%s/%s" % (label, name)] = entry_state(path)
    return found


def _may_name_hooks_path(config_path: str) -> bool:
    """Whether the config file holds the word ``hooksPath`` or ``include``, in any case; False when it
    cannot be read."""
    try:
        with open(config_path, "rb") as handle:
            text = handle.read().lower()
    except OSError:
        return False
    return b"hookspath" in text or b"include" in text


def _inside(path: str, roots: Iterable[str]) -> bool:
    """Whether ``path`` (links resolved) is one of ``roots`` or lies below one."""
    real = os.path.normcase(os.path.realpath(path))
    for root in roots:
        top = os.path.normcase(os.path.realpath(root))
        try:
            if os.path.commonpath([real, top]) == top:
                return True
        except ValueError:  # another drive
            continue
    return False


def _reflog_sizes(git_dir: str, label: str) -> Dict[str, int]:
    """``label:logs/<path>`` -> size in bytes for every reflog under ``git_dir``."""
    sizes: Dict[str, int] = {}
    logs = os.path.join(git_dir, "logs")
    if not os.path.isdir(logs):
        return sizes
    for parent, dirs, files in os.walk(logs):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(parent, name)
            relative = os.path.relpath(path, git_dir).replace(os.sep, "/")
            try:
                sizes["%s:%s" % (label, relative)] = os.path.getsize(path)
            except OSError:
                sizes["%s:%s" % (label, relative)] = -1
    return sizes


@dataclass(frozen=True)
class RefState:
    """What a run could change to publish, persist or widen itself, as of one moment.

    Captured by the caller before and after a run (:meth:`capture`), and
    compared (:meth:`compare`). ``error`` is set when the cwd is not a
    repository, or git could not be asked; such a state compares as a
    failure whatever the other side is.
    """

    cwd: str
    error: str = ""
    refs: Mapping[str, str] = field(default_factory=dict)
    head: str = ""
    head_ref: str = ""
    reflogs: Mapping[str, int] = field(default_factory=dict)
    #: label -> sha256, :func:`entry_state` or ``"absent"``: packed-refs,
    #: config files, alternates and grafts, a linked worktree's own refs,
    #: hooks (with their modes), agent config.
    files: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def capture(cls, cwd: str) -> "RefState":
        cwd = os.path.abspath(cwd)
        if not os.path.isdir(cwd):
            return cls(cwd, error="%s is not a directory" % cwd)
        code, out, err = _git(["rev-parse", "--git-dir", "--git-common-dir", "--show-toplevel"], cwd)
        lines = out.splitlines()
        if code != 0 or len(lines) != 3:
            return cls(cwd, error="not a git work tree: %s" % (err.strip() or out.strip() or "git failed"))
        git_dir, common_dir, top = (os.path.normpath(os.path.join(cwd, line)) for line in lines)

        # Every ref, in every namespace: a replace ref or a note changes what
        # the CLI's later ``git log``/``show`` would say about the run's commit.
        code, out, err = _git(
            ["--git-dir", common_dir, "for-each-ref", "--format=%(refname)\t%(objectname)\t%(symref)"],
            cwd,
        )
        if code != 0:
            return cls(cwd, error="git for-each-ref failed: %s" % err.strip())
        refs: Dict[str, str] = {}
        for line in out.splitlines():
            name, _, rest = line.partition("\t")
            sha, _, symref = rest.partition("\t")
            refs[name] = sha + (" -> " + symref if symref else "")

        code, out, _ = _git(["symbolic-ref", "-q", "HEAD"], cwd)
        head_ref = out.strip() if code == 0 else ""
        head = refs.get(head_ref, "")
        if not head or " -> " in head:
            # Detached, unborn, or on a ref the list above leaves out or gives as a symbolic one.
            code, out, _ = _git(["rev-parse", "--verify", "-q", "HEAD"], cwd)
            head = out.strip() if code == 0 else "unborn"

        reflogs = _reflog_sizes(common_dir, "common")
        if os.path.normcase(git_dir) != os.path.normcase(common_dir):
            reflogs.update(_reflog_sizes(git_dir, "worktree"))

        files: Dict[str, str] = {
            "packed-refs": _git_read_file(common_dir, "packed-refs"),
            "config": _git_read_file(common_dir, "config"),
            "common/config.worktree": _git_read_file(common_dir, "config.worktree"),
            "worktree/config.worktree": _git_read_file(git_dir, "config.worktree"),
            # What changes which objects git reads, without a ref.
            "objects/info/alternates": _git_read_file(common_dir, "objects/info/alternates"),
            "info/grafts": _git_read_file(common_dir, "info/grafts"),
            # What hides a new file from the run's tree, or changes how one is stored in it.
            "info/exclude": _git_read_file(common_dir, "info/exclude"),
            "info/attributes": _git_read_file(common_dir, "info/attributes"),
        }
        if os.path.normcase(git_dir) != os.path.normcase(common_dir):
            # A linked worktree's own refs (refs/bisect, refs/worktree, ...),
            # which a for-each-ref of the common dir does not list.
            files.update(_tree_hashes(os.path.join(git_dir, "refs"), "worktree refs"))
        files.update(_tree_hashes(os.path.join(common_dir, "hooks"), "hooks"))
        hooks_paths, included = cls._config_reads(common_dir, git_dir, top)
        for path in included:
            files["included config " + path] = entry_state(path)
        for hooks_path in hooks_paths:
            label = "core.hooksPath " + hooks_path
            files[label] = "configured"
            # Walked only inside the repository. A path anywhere else (``/``,
            # a huge tree) is not walked, but each hook git would run from it
            # is recorded by name, content and mode: a hook planted or changed
            # there changes neither the config nor this label.
            if _inside(hooks_path, (top, git_dir, common_dir)):
                files.update(_tree_hashes(hooks_path, label))
            elif os.path.isdir(hooks_path):
                files.update(_known_hooks(hooks_path, label))
        for relative in WORKTREE_AGENT_CONFIG:
            files[relative] = file_sha256(os.path.join(top, *relative.split("/")))
        return cls(cwd, "", refs, head, head_ref, reflogs, files)

    @staticmethod
    def _config_reads(common_dir: str, git_dir: str, top: str) -> Tuple[List[str], List[str]]:
        """Every ``core.hooksPath`` the repository's own config files set, and every file they include.

        An included file is one git reads a setting from, through
        ``include.path`` or an ``includeIf`` whose condition holds here.
        Read from the files, not through git's merged view: the CLI's own
        hardening sets ``core.hooksPath`` too, and would hide the repository's.
        """
        found: List[str] = []
        included: List[str] = []
        for path in (
            os.path.join(common_dir, "config"),
            os.path.join(common_dir, "config.worktree"),
            os.path.join(git_dir, "config.worktree"),
        ):
            # Git is asked only about a file that names the key or an include: no spelling hides the word.
            if not _may_name_hooks_path(path):
                continue
            code, out, _ = _git(
                ["config", "--file", path, "--includes", "--list", "--show-origin", "-z"], top
            )
            if code != 0:
                continue
            # Pairs of ``file:<path>`` and ``<key>\n<value>``.
            entries = out.split("\0")
            for origin, entry in zip(entries[::2], entries[1::2], strict=False):
                source = os.path.normpath(os.path.join(top, origin.partition(":")[2]))
                if source != os.path.normpath(path) and source not in included:
                    included.append(source)
                key, _, value = entry.partition("\n")
                value = os.path.expanduser(value.strip())
                if key == "core.hookspath" and value:
                    resolved = os.path.normpath(os.path.join(top, value))
                    if resolved not in found:
                        found.append(resolved)
        return found, included

    def compare(self, other: "RefState", ignore: Iterable[str] = ()) -> Tuple[str, ...]:
        """What changed from this state (before) to ``other`` (after); ``()`` for nothing.

        ``ignore`` names refs (``fnmatch`` patterns, such as
        ``refs/heads/dev-orchestra/*``) the caller itself moves during the
        run; their reflogs are passed over with them. The branch HEAD points
        at, before or after, is never ignored: it is the run's own branch.
        """
        if self.error or other.error:
            return tuple(
                "not a repository, or git could not be asked: %s" % state.error
                for state in (self, other)
                if state.error
            ) or ("not a repository",)
        own = {name for name in (self.head_ref, other.head_ref) if name}
        patterns = list(ignore)

        def ignored(ref: str) -> bool:
            return ref not in own and any(fnmatch.fnmatchcase(ref, pattern) for pattern in patterns)

        changes: List[str] = []
        for name in sorted(set(self.refs) | set(other.refs)):
            if ignored(name):
                continue
            before, after = self.refs.get(name), other.refs.get(name)
            if before == after:
                continue
            if before is None:
                changes.append("ref %s created at %s" % (name, after))
            elif after is None:
                changes.append("ref %s deleted (was %s)" % (name, before))
            else:
                changes.append("ref %s moved from %s to %s" % (name, before, after))
        if self.head != other.head:
            changes.append("HEAD moved from %s to %s" % (self.head, other.head))
        if self.head_ref != other.head_ref:
            changes.append(
                "HEAD now %s (was %s)" % (other.head_ref or "detached", self.head_ref or "detached")
            )
        for key in sorted(set(self.reflogs) | set(other.reflogs)):
            relative = key.partition(":")[2]
            if relative.startswith("logs/refs/") and ignored(relative[len("logs/") :]):
                continue
            before_size, after_size = self.reflogs.get(key), other.reflogs.get(key)
            if before_size != after_size:
                changes.append("reflog %s changed (%s -> %s bytes)" % (key, before_size, after_size))
        for label in sorted(set(self.files) | set(other.files)):
            before_hash, after_hash = self.files.get(label, ABSENT), other.files.get(label, ABSENT)
            if before_hash == after_hash:
                continue
            if before_hash == ABSENT:
                changes.append("%s created" % label)
            elif after_hash == ABSENT:
                changes.append("%s removed" % label)
            else:
                changes.append("%s changed" % label)
        return tuple(changes)
