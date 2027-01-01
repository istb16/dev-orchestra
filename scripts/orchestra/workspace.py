"""Project workspace helpers: repo root discovery, ``.ai/`` layout, run state."""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    TypeGuard,
    TypeVar,
    Union,
)

from . import atomic_file

_SECRET_PATTERNS = (
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,})"),
    re.compile(r"\b(sk-ant-[A-Za-z0-9_\-]{12,})"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\b(xox[abeprs]-[A-Za-z0-9\-]{10,})"),
    # Not a placeholder: ``{password}``, ``${TOKEN}``, ``<password>``, ``%s``.
    re.compile(r"://[^\s/:@]+:(?![{$<]|%[s(])([^\s/@]{3,})@"),
    re.compile(r"\b(ey[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})"),
    re.compile(r"(?i)\bbearer\s+([A-Za-z0-9_\-\.]{12,})"),
    re.compile(
        # The name may end a longer one (``OPENAI_API_KEY``) and be quoted, as in JSON.
        r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization"
        r"|secret(?:[_-]?(?:access[_-]?)?key)?)"
        r"\\?[\"']?\s*[:=]\s*\\?[\"']?(?:basic\s+)?"
        # Not plain code: a call of a name of several words, or an attribute of a name settings are read off.
        r"(?![A-Za-z]+(?:[_.][A-Za-z]+)+\("
        r"|(?:self|cls|this|os|args|options|config|settings)\.[A-Za-z_.]+(?![A-Za-z0-9_\-.+/=]))"
        r"([A-Za-z0-9_\-.+/][A-Za-z0-9_\-.+/=]{11,})"
    ),
)


def redact(text: str) -> str:
    """Strip credential-shaped substrings from anything we log or persist."""
    if not text:
        return text
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(lambda m: m.group(0).replace(m.group(1), "[redacted]"), cleaned)
    return cleaned


def redact_value(value: Any, name: str = "") -> Any:
    """``value`` as JSON can hold it, every credential-shaped string in it masked.

    ``name`` is the key it is set at, or the option before it in an argv:
    :func:`redact` knows some secrets only by the name in front of them, so a
    list or a mapping is masked here, before it is formatted into a message.
    """
    if isinstance(value, Mapping):
        return {redact(str(key)): redact_value(item, str(key)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        before = [name, *(item if isinstance(item, str) and item.startswith("-") else name for item in value)]
        return [redact_value(item, label) for item, label in zip(value, before, strict=False)]
    if value is None or isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
        return value
    text = redact(str(value))
    prefix = name + ": "
    labelled = redact(prefix + text)
    return labelled[len(prefix) :] if labelled.startswith(prefix) else text


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value: Any) -> Optional[datetime]:
    """A timestamp as ``utcnow()`` writes it, in UTC, or None for anything else.

    Any ISO 8601 form is read, offsets and fractional seconds included; a
    time with no offset is UTC, as every one this tool writes is. One that
    cannot be read, or that falls outside the range ``datetime`` can hold once
    moved to UTC, is None rather than an exception in every reader.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def epoch_of(stamp: Any) -> Optional[float]:
    """An event's ``at`` as seconds since the epoch, or None if it is not one."""
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def plural(count: int, noun: str) -> str:
    """``1 task``, ``2 tasks``."""
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def is_int(value: Any) -> TypeGuard[int]:
    """Whether a recorded value is an integer. ``True`` is an ``int``, and is not."""
    return isinstance(value, int) and not isinstance(value, bool)


#: A full git object id: SHA-1, or SHA-256 in a repository that uses it.
HEX_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def is_pid(value: Any) -> TypeGuard[int]:
    """Whether a recorded value can be the pid of a process."""
    return is_int(value) and value > 0


def short_hash(text: str, length: int = 16) -> str:
    """The first ``length`` hex digits of ``text``'s sha256: a file name that shows nothing of it."""
    return hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()[:length]


def is_tree_id(value: Any) -> bool:
    """Whether ``value`` is a full hex object id, matched in full: safe to pass to git as a revision."""
    return isinstance(value, str) and bool(HEX_ID.fullmatch(value))


def head_commit(root: str) -> Optional[str]:
    """The commit HEAD names, or None in a repository with no commits."""
    code, out, _ = git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], root)
    found = out.strip() if code == 0 else ""
    return found if is_tree_id(found) else None


def is_ancestor(root: str, older: str, newer: str) -> bool:
    """Whether commit ``older`` is ``newer`` or an ancestor of it; False when git resolves no such commit."""
    code, _, _ = git(["merge-base", "--is-ancestor", older, newer], root)
    return code == 0


def is_number(value: Any, finite: bool = True) -> TypeGuard[Union[int, float]]:
    """Whether a recorded value is a number. ``True`` is an ``int``, and is not.

    With ``finite`` it must also be finite; an int too large for a float is not.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not finite:
        return True
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def fmt_int(value: int) -> str:
    """A count with thousands separators: ``1,234``."""
    return "{:,}".format(value)


def fmt_size(chars: Any) -> str:
    """A recorded size in chars, or ``size unrecorded`` where it is 0, missing or not an integer.

    A hand-edited report can hold a string or a bool here, and ``{:,}`` raises
    on the first and prints the second as ``1``.
    """
    if is_int(chars) and chars:
        return fmt_int(chars)
    return "size unrecorded"


def fmt_usd(value: float) -> str:
    """Dollars to four decimals."""
    return "$%.4f" % value


#: What :func:`_hardened_args` puts after a ``diff``, ``show`` or ``log`` subcommand.
NO_DIFF_DRIVERS = ("--no-ext-diff", "--no-textconv")
#: No setting leaves a submodule out of a listing: ``.gitmodules`` comes with the change it would hide.
ALL_SUBMODULES = "--ignore-submodules=none"
#: The subcommands that can run a repository's external diff or textconv driver, and what stops each,
#: with what keeps a setting out of output that is parsed.
_DIFFING: Mapping[str, Tuple[str, ...]] = {
    "diff": (*NO_DIFF_DRIVERS, ALL_SUBMODULES),
    "show": (*NO_DIFF_DRIVERS, "--no-show-signature"),
    "log": (*NO_DIFF_DRIVERS, "--no-show-signature"),
    "blame": ("--no-textconv",),
}
#: git's own options before the subcommand that take a separate value.
_GIT_OPTIONS_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path")


def _hardened_args(args: Sequence[str]) -> List[str]:
    """``args`` with the options of :data:`_DIFFING` right after a ``diff``,
    ``show``, ``log`` or ``blame`` subcommand: a repository an agent wrote to
    may name an external diff or a textconv driver, and the CLI's own git
    calls must not run it."""
    found = [str(arg) for arg in args]
    index = 0
    while index < len(found) and found[index].startswith("-"):
        index += 2 if found[index] in _GIT_OPTIONS_WITH_VALUE else 1
    if index < len(found) and found[index] in _DIFFING:
        found[index + 1 : index + 1] = list(_DIFFING[found[index]])
    return found


def git(
    args: Sequence[str],
    cwd: str,
    timeout: int = 60,
    env: Optional[Dict[str, str]] = None,
) -> "tuple[int, str, str]":
    """Run git and return (exit code, stdout, stderr).

    ``env`` is merged over the caller's environment rather than replacing it,
    so a caller can point ``GIT_INDEX_FILE`` at a scratch index without losing
    the git configuration the user's environment supplies. ``diff``, ``show``,
    ``log`` and ``blame`` never run an external diff or a textconv driver,
    and a ``diff`` lists every submodule that differs.
    """
    try:
        completed = subprocess.run(
            ["git", *_hardened_args(args)],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, **env} if env else None,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def current_branch(root: str) -> str:
    """The branch checked out at ``root``; "" on a detached HEAD, or when git cannot say."""
    _code, out, _err = git(["symbolic-ref", "-q", "--short", "HEAD"], root)
    return out.strip()


def git_bytes(
    args: Sequence[str],
    cwd: str,
    timeout: int = 60,
    env: Optional[Dict[str, str]] = None,
    input: Optional[bytes] = None,
) -> "tuple[int, bytes, str]":
    """Run git and return (exit code, stdout as bytes, stderr).

    For output that names files: decoding it as text would replace a byte
    that is not UTF-8 and turn a carriage return into a newline, and the
    name that came back would then name no file. ``env`` is merged as
    :func:`git` merges it; ``input`` is fed to git's standard input.
    ``diff``, ``show``, ``log`` and ``blame`` are hardened as in :func:`git`.
    """
    try:
        completed = subprocess.run(
            ["git", *_hardened_args(args)],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            # Nothing given is an empty standard input, at its end at once as
            # DEVNULL would be: `input` and `stdin` may not both be passed.
            input=input if input is not None else b"",
            env={**os.environ, **env} if env else None,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, b"", str(exc)
    stderr = (completed.stderr or b"").decode("utf-8", errors="replace")
    return completed.returncode, completed.stdout or b"", stderr


def decode_name(raw: bytes) -> str:
    """One path from git's ``-z`` output, decoded the way the file system does.

    Where that cannot be done (Windows, for a name that is not UTF-8) the
    result only shows the name: see :func:`misnamed`.
    """
    try:
        return os.fsdecode(raw)
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def misnamed(raw: bytes) -> bool:
    """Whether :func:`decode_name` gives a name for ``raw`` that names no file."""
    try:
        os.fsdecode(raw)
    except UnicodeDecodeError:
        return True
    return False


@functools.lru_cache(maxsize=None)
def empty_tree(root: str) -> str:
    """The id of the empty tree in the repository at ``root`` (its hash may be SHA-256); "" when git fails."""
    code, out, _ = git(["hash-object", "-t", "tree", "--stdin"], root)
    tree = out.strip()
    return tree if code == 0 and is_tree_id(tree) else ""


def no_attributes(root: str) -> Dict[str, str]:
    """The environment under which git reads no ``.gitattributes`` of the repository at ``root``.

    For a read that compares two trees, or greps one, for a reviewer: a
    commit that marks its own file ``-diff`` would hide it. Never for the
    working tree, or for writing a tree: attributes decide the line endings
    there. Empty for git before 2.41, which has no such variable: a reader of
    text then goes by the content (:func:`holds_nul`); a ``-`` of
    ``--numstat`` is only a missing count, with no text hidden.
    """
    tree = empty_tree(root) if _reads_attr_source() else ""
    return {"GIT_ATTR_SOURCE": tree} if tree else {}


@functools.lru_cache(maxsize=None)
def _reads_attr_source() -> bool:
    """Whether this git is known to read ``GIT_ATTR_SOURCE`` (2.41 and later)."""
    _, out, _ = git(["--version"], os.getcwd())
    found = re.search(r"(\d+)\.(\d+)", out)
    return found is not None and (int(found.group(1)), int(found.group(2))) >= (2, 41)


#: How much of a blob git looks at for a NUL to call it binary.
_BINARY_PROBE = 8000


def nul_in(content: bytes) -> bool:
    """Whether git calls a blob with this ``content`` binary."""
    return b"\0" in content[:_BINARY_PROBE]


def holds_nul(root: str, tree: str, path: str) -> bool:
    """Whether ``path`` in ``tree`` is binary by its content, as git judges it.

    False for a path that is no file in the tree; True for one that cannot be read.
    """
    code, out, _ = git_bytes(["cat-file", "blob", "%s:%s" % (tree, path)], root)
    if code == 0:
        return nul_in(out)
    code, out, _ = git_bytes(["ls-tree", "-z", "--full-tree", tree, "--", path], root)
    return code != 0 or b" blob " in out.split(b"\t")[0]


#: What ``git cat-file --batch`` says of an object it found: its id, type and size.
_BATCH_HEADER = re.compile(rb"[0-9a-f]{40,64} (\w+) (\d+)")


def read_blobs(root: str, names: Iterable[str]) -> Dict[str, bytes]:
    """The content of each blob ``names`` names (an id, or ``<tree>:<path>``), from one git call.

    One git cannot find, or that is no blob, is left out; every one is when git fails.
    """
    wanted = list(dict.fromkeys(names))
    found: Dict[str, bytes] = {}
    # The batch takes one name a line and drops a carriage return at its end: such a path goes alone.
    alone = [name for name in wanted if "\n" in name or name.endswith("\r")]
    for name in alone:
        code, out, _ = git_bytes(["cat-file", "blob", name], root)
        if code == 0:
            found[name] = out
    batch = [name for name in wanted if name not in alone]
    if not batch:
        return found
    asked = b"".join(os.fsencode(name) + b"\n" for name in batch)
    code, out, _ = git_bytes(["cat-file", "--batch"], root, timeout=TREE_TIMEOUT, input=asked)
    at = 0
    for name in batch if code == 0 else ():
        end = out.find(b"\n", at)
        if end < 0:
            break
        header = _BATCH_HEADER.fullmatch(out, at, end)
        at = end + 1
        if header is None:
            continue  # missing: it has no body
        size = int(header.group(2))
        if header.group(1) == b"blob":
            found[name] = out[at : at + size]
        at += size + 1
    return found


#: How long each git call that writes a tree may take. An index with no stat
#: data has every file read and hashed, and on a large repository on a slow
#: filesystem -- WSL2's /mnt/c, measured at 54-67 s -- that ran past the 60 s
#: :func:`git` allows by default (#443).
TREE_TIMEOUT = 600


class WrittenTree(NamedTuple):
    """What :func:`write_tree_or_error` wrote: a tree id, or why there is none."""

    #: The tree id; "" when git could not write it.
    tree: str
    #: Why there is no tree, as a phrase for the user; "" when there is one.
    error: str


def write_tree(root: str, excludes: Sequence[str] = ()) -> str:
    """Record the working tree as a git tree object, or "" if git cannot.

    :func:`write_tree_or_error`, for a caller that has no use for the reason.
    """
    return write_tree_or_error(root, excludes).tree


def write_tree_or_error(root: str, excludes: Sequence[str] = ()) -> WrittenTree:
    """Record the working tree as a git tree object, or say why git could not.

    Written through a throwaway index so the user's own index is untouched --
    the same trick ``git stash create`` uses. Untracked-but-not-ignored files
    are included, because a new module is usually the most important part of a
    change and the next round has to be able to diff against it. So are a
    file outside the cone of a sparse checkout that is on disk, and the commit
    of a submodule whatever ``submodule.<name>.ignore`` says.

    The throwaway index starts as a copy of the repository's own (the
    worktree's, for a work unit) put back to ``HEAD``, so ``git add`` finds
    most files unchanged by their stat data instead of reading and hashing
    every one of them (#443). The tree is the one an empty index would give:
    see :func:`_seed_index`.

    ``excludes`` are paths relative to ``root`` left out of what is added: a
    work unit's tree leaves out the workspace and the environment directories
    linked into its worktree, which an ignore pattern such as ``.venv/`` does
    not match once they are links.

    The objects this writes are unreferenced, which is fine for the lifetime of
    a workflow: git does not prune loose objects that recent.
    """
    handle, index = tempfile.mkstemp(prefix="dev-orchestra-index-")
    os.close(handle)
    # git wants to create the index itself; an existing empty file is not one.
    try:
        os.unlink(index)
    except OSError as exc:
        return WrittenTree("", "no scratch index could be made (%s)" % exc)
    env = {"GIT_INDEX_FILE": index}
    try:
        links = _seed_index(root, index, env)
        if links is None:
            if _is_sparse(root) and head_commit(root):
                # Only its index says which files are left off the disk on purpose.
                return WrittenTree("", "the index of this sparse checkout cannot be read")
            code, _, err = git(["read-tree", "HEAD"], root, env=env, timeout=TREE_TIMEOUT)
            if code == 0:
                links = _read_index_bits(root, env)
                if links is None:
                    return WrittenTree("", "git could not list the index")
            else:
                # No commits yet: an empty index is the right starting point.
                code, _, err = git(["read-tree", "--empty"], root, env=env, timeout=TREE_TIMEOUT)
                if code != 0:
                    return WrittenTree("", _git_failure("git read-tree", err))
        # An exclude naming a path git already ignores makes `git add` fail;
        # the ignore rules leave that one out anyway.
        if excludes:
            # One ignored path per line; exit 1 means none of them is ignored.
            code, out, _ = git(["check-ignore", "--", *excludes], root, timeout=TREE_TIMEOUT)
            ignored = set(out.splitlines()) if code == 0 else set()
            excludes = [path for path in excludes if path not in ignored]
        added = ["-A", "--", ".", *(":(exclude)%s" % path for path in excludes)]
        # Without ``--sparse`` git leaves an edit outside the cone out, and says nothing.
        code, _, err = git(["add", "--sparse", *added], root, env=env, timeout=TREE_TIMEOUT)
        if code == _USAGE_ERROR:
            # git before 2.34 has no such option, and needs none: it adds what has no skip-worktree bit.
            code, _, err = git(["add", *added], root, env=env, timeout=TREE_TIMEOUT)
        if code != 0:
            return WrittenTree("", _git_failure("git add -A", err))
        links = [link for link in links or () if decode_name(link) not in excludes]
        err = _update_submodules(root, links, env) or _add_staged_alone(root, excludes, env)
        if err:
            return WrittenTree("", err)
        code, out, err = git(["write-tree"], root, env=env, timeout=TREE_TIMEOUT)
        if code != 0 or not out.strip():
            return WrittenTree("", _git_failure("git write-tree", err))
        return WrittenTree(out.strip(), "")
    finally:
        for leftover in (index, index + ".lock"):
            _remove_quietly(leftover)


#: What git exits with for an option it does not know.
_USAGE_ERROR = 129


def _update_submodules(root: str, links: Sequence[bytes], env: Dict[str, str]) -> str:
    """Record the commit each submodule of ``links`` is at; why git could not, or "".

    ``git add`` passes over one whose ``submodule.<name>.ignore`` is ``all``;
    ``update-index`` reads no such setting. One that is not checked out is at none.
    """
    there = [link for link in links if os.path.lexists(os.path.join(root, decode_name(link), ".git"))]
    if not there:
        return ""
    code, _, err = git_bytes(
        ["update-index", "-z", "--stdin"],
        root,
        timeout=TREE_TIMEOUT,
        env=env,
        input=b"\0".join(there) + b"\0",
    )
    return _git_failure("git update-index", err) if code != 0 else ""


def _add_staged_alone(root: str, excludes: Sequence[str], env: Dict[str, str]) -> str:
    """Record what a sparse checkout has staged and not on disk, which no ``git add`` finds; why not, or "".

    Read from the repository's own index. A staged file missing from the disk
    with no skip-worktree bit was deleted since, and is left out.
    """
    if not _is_sparse(root):
        return ""
    base = head_commit(root) or empty_tree(root)
    args = ["diff", "--cached", "--raw", "--no-renames", "--no-abbrev", "-z", base, "--"]
    args += [".", *(":(exclude)%s" % path for path in excludes)]
    code, out, err = git_bytes(args, root, timeout=TREE_TIMEOUT)
    if code != 0:
        return _git_failure("git diff --cached", err)
    fields = out.split(b"\0")
    staged = [
        (header.split(), path)
        for header, path in zip(fields[::2], fields[1::2], strict=False)
        if not os.path.lexists(os.path.join(root, decode_name(path)))
    ]
    if not staged:
        return ""
    code, out, err = git_bytes(["ls-files", "-v", "-z"], root, timeout=TREE_TIMEOUT)
    if code != 0:
        return _git_failure("git ls-files", err)
    left_off = {entry[2:] for entry in out.split(b"\0") if entry[:2] in (b"S ", b"s ")}
    lines = [
        b"%s %s\t%s\0" % (mode, blob, path)
        for (_, mode, _, blob, *_rest), path in staged
        if mode == b"000000" or path in left_off
    ]
    args = ["update-index", "--add", "-z", "--index-info"]
    code, _, err = git_bytes(args, root, timeout=TREE_TIMEOUT, env=env, input=b"".join(lines))
    return _git_failure("git update-index", err) if code != 0 else ""


def _is_sparse(root: str) -> bool:
    """Whether the checkout at ``root`` leaves files of its commit off the disk on purpose."""
    git_dir = os.path.dirname(_index_path(root))
    if os.path.exists(os.path.join(git_dir, "HEAD")):
        if not os.path.exists(os.path.join(git_dir, "info", "sparse-checkout")):
            return False  # git keeps the patterns there: none, and it need not be asked
    return git(["config", "--type=bool", "core.sparseCheckout"], root)[1].strip() == "true"


def _seed_index(root: str, index: str, env: Dict[str, str]) -> Optional[List[bytes]]:
    """Fill ``index`` with ``HEAD``, keeping the stat data of the repository's own index; its submodules.

    None, with ``index`` absent, when that cannot be done: no index yet, no
    commits yet, or an index git will not read. The caller then starts from
    an empty index, which gives the same tree and only takes longer.

    The copy keeps the original's modification time. git compares each
    entry's time with it to tell a file changed in the same second the index
    was written (racy git), and a newer time would trust such an entry's
    stale hash. ``read-tree --reset`` puts back exactly ``HEAD``, so what the
    user staged, force-added, removed with ``--cached`` or left in conflict
    makes no difference to the tree, as it made none when the index started
    empty; an entry whose content is unchanged keeps its stat data, which is
    the point.

    What ``read-tree`` keeps as well is each entry's skip-worktree and
    assume-unchanged bit. A file marked with either would be taken as it is
    in ``HEAD`` whatever is on disk, where an index that started empty had no
    such bits, so they are cleared (:func:`_read_index_bits`).
    """
    source = _index_path(root)
    if not source:
        return None
    try:
        shutil.copy2(source, index)
    except OSError:
        _remove_quietly(index)
        return None
    code, _, _ = git(["read-tree", "--reset", "HEAD"], root, env=env, timeout=TREE_TIMEOUT)
    links = _read_index_bits(root, env) if code == 0 else None
    if links is None:
        _remove_quietly(index)
    return links


@functools.lru_cache(maxsize=None)
def _index_path(root: str) -> str:
    """Where the index of the checkout at ``root`` is; "" when git cannot say.

    Asked once per process. A path that went stale costs only the stat data
    it would have given: ``read-tree --reset`` decides what the tree holds.
    """
    code, out, _ = git(["rev-parse", "--git-path", "index"], root)
    source = out.strip()
    return os.path.join(root, source) if code == 0 and source else ""


def _read_index_bits(root: str, env: Dict[str, str]) -> Optional[List[bytes]]:
    """Clear every entry's skip-worktree and assume-unchanged bit; the index's submodules, None if git cannot.

    In a sparse checkout a file that is not on disk keeps its skip-worktree
    bit: it was left off, not deleted.

    ``ls-files -v`` tags a skip-worktree entry ``S`` and an assume-unchanged
    one in lower case. The two bits are cleared by separate calls: one
    ``update-index`` given both options leaves the skip-worktree bit set.
    """
    code, out, _ = git_bytes(["ls-files", "-s", "-v", "-z"], root, timeout=TREE_TIMEOUT, env=env)
    if code != 0:
        return None
    links: List[bytes] = []
    absent: List[bytes] = []
    skipped: List[bytes] = []
    assumed: List[bytes] = []
    for entry in out.split(b"\0"):
        # ``<tag> <mode> <id> <stage>``, a tab, and the path.
        header, tab, path = entry.partition(b"\t")
        if not tab:
            continue
        tag = header[:1]
        on_disk = tag not in (b"S", b"s") or os.path.lexists(os.path.join(root, decode_name(path)))
        if tag in (b"S", b"s"):
            (skipped if on_disk else absent).append(path)
        if tag.islower():
            assumed.append(path)
        if on_disk and header[2:].startswith(b"160000 "):
            links.append(path)
    if absent and not _is_sparse(root):
        skipped += absent
    for option, paths in (("--no-skip-worktree", skipped), ("--no-assume-unchanged", assumed)):
        if not paths:
            continue
        code, _, _ = git_bytes(
            ["update-index", "-z", option, "--stdin"],
            root,
            timeout=TREE_TIMEOUT,
            env=env,
            input=b"\0".join(paths) + b"\0",
        )
        if code != 0:
            return None
    return links


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _git_failure(command: str, err: str) -> str:
    """Why a git call :func:`write_tree_or_error` made gave no tree, as a phrase."""
    if "timed out" in err:
        # :func:`git` reports a timeout as its exception's text, which names
        # every argument; the limit is what the user can act on.
        return "%s did not finish within %d seconds" % (command, TREE_TIMEOUT)
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    return "%s failed: %s" % (command, lines[-1]) if lines else "%s failed" % command


def is_git_repo(path: str) -> bool:
    code, out, _ = git(["rev-parse", "--is-inside-work-tree"], path)
    return code == 0 and out.strip() == "true"


def repo_root(start: Optional[str] = None) -> str:
    start = os.path.abspath(start or os.getcwd())
    code, out, _ = git(["rev-parse", "--show-toplevel"], start)
    if code == 0 and out.strip():
        return os.path.abspath(out.strip())
    return start


#: Subdirectory of the container holding one directory per workflow. Defined
#: here rather than in ``workflow`` so that module can import this one without
#: the import going both ways.
WORKFLOWS = "workflows"

#: Sub-directory of ``reviews/`` that holds the design review. Its own
#: directory rather than a prefix on the file names, so it gets its own
#: consolidated report and therefore its own round counter -- a design round
#: must never advance, or be refused by, the code review's count.
DESIGN_REVIEW = "design"

#: The file written into every workflow directory 2.0 makes or uses. A
#: repository may still hold directories 1.x made at the same path, so the
#: directory alone does not say which version ran: the reply-language hook and
#: the tasks read only directories holding this file.
WORKFLOW_MARKER = ".dev-orchestra2"


#: The record files of a workflow directory, by name.
NEXT_FILE = "next.json"
ARTIFACTS_FILE = "artifacts.json"
CHAIN_FILE = "chain.jsonl"
INTERVENTIONS_FILE = "interventions.jsonl"
APPROVALS_FILE = "approvals.jsonl"
FALLBACKS_FILE = "fallbacks.jsonl"
CAST_LOG_FILE = "cast-log.jsonl"
RECORD_FILES = (
    NEXT_FILE,
    ARTIFACTS_FILE,
    CHAIN_FILE,
    INTERVENTIONS_FILE,
    APPROVALS_FILE,
    FALLBACKS_FILE,
    CAST_LOG_FILE,
)

#: The writing roles' instructions as ``start`` froze them, relative to the workflow
#: directory: ``instructions`` writes it, ``records`` digests it.
FROZEN_INSTRUCTIONS_FILE = "execution/instructions.json"


def write_workflow_marker(directory: str) -> None:
    """Leave ``WORKFLOW_MARKER`` in a workflow directory, once; an existing one is kept."""
    try:
        with open(os.path.join(directory, WORKFLOW_MARKER), "x", encoding="utf-8") as handle:
            handle.write("written by dev-orchestra 2.0\n")
    except FileExistsError:
        pass


class Workspace:
    """Where one workflow's artifacts live, under a project's ``.ai/``.

    ``container`` is the ``.ai/`` directory itself, shared by the project;
    ``dir`` is this workflow's own directory inside it. Constructed without a
    workflow the two are the same, which is what a caller that has no workflow
    to name gets.

    ``review_scope`` narrows only the review artifacts to a sub-directory. The
    plan, the execution prompts, the run state and the ledger stay where they
    are: there is one of each per workflow whichever review is being run.
    """

    def __init__(
        self,
        root: str,
        directory: Optional[str] = None,
        workflow: str = "",
        review_scope: str = "",
    ) -> None:
        self.root = os.path.abspath(root)
        self.container = os.path.abspath(directory or os.path.join(self.root, ".ai"))
        self.workflow = (workflow or "").strip()
        self.dir = os.path.join(self.container, WORKFLOWS, self.workflow) if self.workflow else self.container
        self.review_scope = (review_scope or "").strip()

    # -- paths -------------------------------------------------------------

    @property
    def plan_path(self) -> str:
        return os.path.join(self.dir, "plan.md")

    @property
    def decisions_path(self) -> str:
        """The user's answers to the design questions, rendered from ``state.json``."""
        return os.path.join(self.dir, "decisions.md")

    @property
    def execution_dir(self) -> str:
        return os.path.join(self.dir, "execution")

    @property
    def reviews_dir(self) -> str:
        base = os.path.join(self.dir, "reviews")
        return os.path.join(base, self.review_scope) if self.review_scope else base

    @property
    def snapshot_path(self) -> str:
        # A frozen plan is markdown, not a diff, and is named as what it is.
        name = "review-target.md" if self.review_scope == DESIGN_REVIEW else "review-target.diff"
        return os.path.join(self.reviews_dir, name)

    @property
    def full_snapshot_path(self) -> str:
        """The whole change, kept alongside an incremental round's diff.

        A round that only sends the fix has to leave the reviewer somewhere to
        look for the change the fix belongs to. Writing it costs a git call and
        no tokens: it is read only if a reviewer decides it needs the context.
        """
        return os.path.join(self.reviews_dir, "review-target-full.diff")

    @property
    def snapshot_decisions_path(self) -> str:
        """The decisions a design round reviewed under, frozen beside its plan."""
        return os.path.join(self.reviews_dir, "review-target-decisions.md")

    @property
    def snapshot_meta_path(self) -> str:
        return os.path.join(self.reviews_dir, "review-target.json")

    def read_snapshot_meta(self) -> Any:
        """The snapshot's metadata, or ``{}`` when there is none to read.

        ``Any``, not a dict: a hand-edited file can hold any JSON, and a
        non-empty value that is not a mapping is handed back as it was read.
        """
        return read_json(self.snapshot_meta_path, {}) or {}

    @property
    def surrounding_path(self) -> str:
        """The enclosing symbols frozen with a code snapshot.

        Written only with ``review.context.surrounding: enclosing``, from the
        same git tree the diff was taken from, so a reviewer is shown the code
        the diff describes rather than whatever the working tree says later.
        """
        return os.path.join(self.reviews_dir, "review-surrounding.json")

    @property
    def scope_path(self) -> str:
        """The callers scope frozen with a code snapshot (``review_scope``)."""
        return os.path.join(self.reviews_dir, "review-scope.json")

    @property
    def consolidated_md_path(self) -> str:
        return os.path.join(self.reviews_dir, "consolidated.md")

    @property
    def consolidated_json_path(self) -> str:
        return os.path.join(self.reviews_dir, "consolidated.json")

    @property
    def rounds_dir(self) -> str:
        """One consolidated report per round, kept after the next round starts.

        The live report is rewritten by every round, and it was the only place
        a triage decision was written down: the previous round's findings, and
        what the owner decided about them, went with it.
        """
        return os.path.join(self.reviews_dir, "rounds")

    def round_report_path(self, key: "tuple[str, str]") -> str:
        """Where the round ``(sha12, round_id)`` is archived.

        A report frozen before rounds had an id is filed under its sha alone.
        The id is cut to twelve characters like the sha: the name only has to
        tell rounds of one workflow apart, and the full key is inside the file.
        """
        sha12, round_id = key
        name = "%s-%s.json" % (sha12, round_id[:12]) if round_id else "%s.json" % sha12
        return os.path.join(self.rounds_dir, name)

    @property
    def state_path(self) -> str:
        return os.path.join(self.dir, "state.json")

    # The record files of design 7: ``records`` owns what is in them; they are
    # named here with the workflow's other files.

    @property
    def next_path(self) -> str:
        """What the CLI proposes next, and which command it followed (``next.json``)."""
        return os.path.join(self.dir, NEXT_FILE)

    @property
    def artifacts_path(self) -> str:
        """The derived cache of each tracked file's last journaled sha (``artifacts.json``)."""
        return os.path.join(self.dir, ARTIFACTS_FILE)

    @property
    def chain_path(self) -> str:
        """The journal every records write appends a node to (``chain.jsonl``)."""
        return os.path.join(self.dir, CHAIN_FILE)

    @property
    def interventions_path(self) -> str:
        return os.path.join(self.dir, INTERVENTIONS_FILE)

    @property
    def approvals_path(self) -> str:
        return os.path.join(self.dir, APPROVALS_FILE)

    @property
    def fallbacks_path(self) -> str:
        return os.path.join(self.dir, FALLBACKS_FILE)

    @property
    def cast_log_path(self) -> str:
        """The host's changes to the cast, one line each (``cast set``)."""
        return os.path.join(self.dir, CAST_LOG_FILE)

    @property
    def units_path(self) -> str:
        """The state of the plan's work units (``units``)."""
        return os.path.join(self.execution_dir, "units.json")

    @property
    def units_dir(self) -> str:
        """Each unit's diff, conflict brief and saved copies."""
        return os.path.join(self.execution_dir, "units")

    def reviewer_report_path(self, reviewer_id: str) -> str:
        return os.path.join(self.reviews_dir, "%s.md" % reviewer_id)

    def design_review(self) -> "Workspace":
        """The same workflow, with the review artifacts scoped to the design."""
        return Workspace(self.root, self.container, self.workflow, review_scope=DESIGN_REVIEW)

    def relative(self, path: str) -> str:
        try:
            return os.path.relpath(path, self.root).replace(os.sep, "/")
        except ValueError:  # pragma: no cover - different drives on Windows
            return path

    # -- lifecycle ---------------------------------------------------------

    def ensure(self) -> "Workspace":
        for directory in (self.container, self.dir, self.execution_dir, self.reviews_dir):
            os.makedirs(directory, exist_ok=True)
        ensure_ignore(self.container)
        if self.workflow:
            write_workflow_marker(self.dir)
        return self

    # -- state -------------------------------------------------------------

    def read_state(self) -> Dict[str, Any]:
        data = read_json(self.state_path, None)
        if not isinstance(data, dict):
            return {"version": 1, "runs": []}
        data.setdefault("runs", [])
        return data

    def write_state(self, state: Dict[str, Any]) -> None:
        self.ensure()
        write_json(self.state_path, state)

    def record_event(
        self, stage: str, status: str, detail: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Append one stage outcome to the run log (models included, secrets not).

        Locked, because this rewrites the whole state file to append one line
        and the ledger lives in that file too. Unlocked it read the state,
        another process committed a charge, and this wrote its own copy back
        over it: measured with eight concurrent charges, one of them vanished.
        The lock is not re-entrant, so a caller already holding it appends with
        :func:`new_event` instead of calling this.
        """
        event = new_event(stage, status, detail)
        with file_lock(self.state_path):
            state = self.read_state()
            append_event(state, event)
            self.write_state(state)
        return event


def ensure_ignore(container: str) -> None:
    """Make the workspace ``container`` with its ``*`` ``.gitignore``, if either is missing.

    One ignore file for the container, so every workflow under it -- and
    every Project's local state -- is covered by the file the project has
    already seen. An existing one is never written, a symlink included even
    when it points nowhere: the file is created exclusively, not followed.
    """
    os.makedirs(container, exist_ok=True)
    gitignore = os.path.join(container, ".gitignore")
    if not os.path.lexists(gitignore):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        for name in ("O_NOFOLLOW", "O_BINARY"):
            flags |= getattr(os, name, 0)
        try:
            descriptor = os.open(gitignore, flags, 0o666)
        except FileExistsError:
            return
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "# Working artifacts produced by dev-orchestra.\n"
                "# Delete this file if you would rather commit them for team visibility.\n"
                "*\n"
            )


#: The run-log entry's own fields, which no ``detail`` may set.
RESERVED_EVENT_FIELDS = ("stage", "status", "at")


def new_event(stage: str, status: str, detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One run-log entry, built without touching the disk.

    Split out so a caller that already holds the state lock can append without
    taking it again -- :meth:`Workspace.record_event` is the same thing plus
    the read, the append and the write.

    A ``detail`` naming one of :data:`RESERVED_EVENT_FIELDS` is refused
    (ValueError): it would overwrite what the entry says it is.
    """
    clash = [key for key in RESERVED_EVENT_FIELDS if detail and key in detail]
    if clash:
        raise ValueError("an event's detail cannot set its own field(s): %s" % ", ".join(clash))
    event = {"stage": stage, "status": status, "at": utcnow()}
    if detail:
        event.update(detail)
    return event


def append_event(state: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
    """Add ``event`` to ``state``'s run log, in place."""
    state.setdefault("events", []).append(event)
    state["updated_at"] = utcnow()
    return state


def json_text(data: Any) -> str:
    """The text :func:`write_json` writes for ``data``."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def write_json(path: str, data: Any) -> None:
    _atomic_write(path, json_text(data))


#: Reader patience for a file another process may be rewriting.
_READ_ATTEMPTS = 6


class _NotARegularFile(OSError):
    """A FIFO, device or socket where a file was expected."""


#: The names of ``_atomic_write``'s temporary files.
_TEMP_PREFIX, _TEMP_SUFFIX = ".tmp-", ".part"

#: Open failures that mean "no file here", so a reader returns at once. The
#: open decides this, not ``os.path.isfile``: that is a stat which reports any
#: error as False, and on Windows / Python 3.14 it misses a file for an instant
#: while a rename replaces it -- which made an existing file read as absent.
_ABSENT = (FileNotFoundError, IsADirectoryError, NotADirectoryError, _NotARegularFile)

_IS_WINDOWS = sys.platform.startswith("win")


def _read_posix(path: str) -> str:
    """Read a regular file, refusing anything else without blocking on it.

    O_NONBLOCK keeps a FIFO with no writer from hanging the open, and the
    fstat on the open descriptor -- not a stat of the path, which could race
    a rename -- keeps a device such as /dev/zero from being read forever.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        mode = os.fstat(descriptor).st_mode
    except BaseException:
        os.close(descriptor)
        raise
    if not stat.S_ISREG(mode):
        os.close(descriptor)
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(errno.EISDIR, "is a directory", path)
        raise _NotARegularFile(errno.EINVAL, "not a regular file", path)
    with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
        return handle.read()


#: The errno Windows derives from each ``CreateFileW`` error a reader expects,
#: so ``_open_failure`` picks the same subclass where ``winerror`` is ignored.
_WINERROR_ERRNO = {
    2: errno.ENOENT,  # file not found
    3: errno.ENOENT,  # path not found
    5: errno.EACCES,  # access denied
    32: errno.EACCES,  # sharing violation
    267: errno.ENOTDIR,  # a file where a directory was expected
}


def _open_failure(path: str, code: int) -> OSError:
    """The error for a refused ``CreateFileW`` of ``path`` with Windows error ``code``."""
    message = "could not open %s for shared reading" % path
    # Without FILE_FLAG_BACKUP_SEMANTICS a directory is refused, where POSIX
    # says IsADirectoryError. isdir can only err toward a retry.
    if code == 5 and os.path.isdir(path):
        return IsADirectoryError(errno.EISDIR, message, path)
    # On Windows the winerror decides errno, and with it the subclass:
    # FileNotFoundError for 2 and 3, PermissionError for 5 and 32.
    return OSError(_WINERROR_ERRNO.get(code), message, path, code)


def _read_shared(path: str) -> str:
    """Read a file without blocking a concurrent rename over it.

    On Windows a handle opened by ``open()`` does not grant delete sharing, so
    a reader holding one makes ``os.replace`` fail -- a reader breaking a
    *writer*, which is worse than the torn read atomic writes were added to
    prevent. Asking ``CreateFileW`` for FILE_SHARE_DELETE fixes it at the
    source: renames succeed while we read, and every read sees one whole
    version of the file.

    Everywhere else a rename is already invisible to an open reader.
    """
    if not _IS_WINDOWS:
        return _read_posix(path)

    # Windows only: msvcrt does not exist on POSIX.
    import ctypes
    import msvcrt

    GENERIC_READ = 0x80000000
    FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004  # read | write | delete
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    FILE_TYPE_DISK = 1

    kernel32 = atomic_file.load_kernel32()
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        FILE_SHARE_ALL,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not handle or handle == INVALID_HANDLE:
        raise _open_failure(path, ctypes.get_last_error())
    # A device such as NUL or CON opens like a file, and could block or never end.
    if kernel32.GetFileType(handle) != FILE_TYPE_DISK:
        kernel32.CloseHandle(handle)
        raise _NotARegularFile(errno.EINVAL, "not a regular file", path)
    # open_osfhandle transfers ownership: closing the fd closes the handle.
    descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        return stream.read()


#: How long a reader waits for a file that is being replaced to come back.
_REPLACE_PATIENCE = 0.5
#: A temporary file older than this was left by a writer that died.
_REPLACE_STALE = 5.0


def _read_present(path: str) -> str:
    """``_read_shared``, raising ``FileNotFoundError`` only for a file that is not there.

    ``atomic_file.rename_over`` swaps the name at once where Windows lets it,
    but by ``os.replace`` the name is missing for an instant, and an existing
    state read then as absent: seen on Windows Server 2025, up to a quarter of
    the reads of a file rewritten without a pause.
    """
    deadline = None
    while True:
        try:
            return _read_shared(path)
        except FileNotFoundError:
            if not _IS_WINDOWS:
                raise
            now = time.monotonic()
            deadline = now + _REPLACE_PATIENCE if deadline is None else deadline
            if now >= deadline:
                raise
            if not _being_replaced(path):
                # Once more: the replacement may have ended, and the listing missed both names.
                return _read_shared(path)
            time.sleep(0.002)


def _being_replaced(path: str) -> bool:
    """Whether ``path``, just not found, is back, or a writer's temporary file is beside it.

    The temporary file is there until the rename has put it in place, so with
    neither of them the file is absent. It may be for another file of the
    directory, which costs the reader a short wait.
    """
    directory, name = os.path.split(os.path.abspath(path))
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if os.path.normcase(entry.name) == os.path.normcase(name):
                    return not is_link(path)  # a link to nothing stays not found
                # ``_atomic_write``'s, or one named after the file, as the records' head has.
                if entry.name.startswith((_TEMP_PREFIX, ".%s." % name)) and entry.name.endswith(_TEMP_SUFFIX):
                    try:
                        written = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        return True  # gone since it was listed: just moved into place
                    if abs(time.time() - written) < _REPLACE_STALE:
                        return True
    except OSError:
        pass
    return False


def read_json(path: str, default: Any = None) -> Any:
    for attempt in range(_READ_ATTEMPTS):
        try:
            return json.loads(_read_present(path))
        except _ABSENT:
            return default
        except (ValueError, OSError):
            # Writes are atomic, so this is rare -- but silently returning the
            # default turns "unreadable" into "absent", which is how a live job
            # once looked like a missing one. Retrying costs milliseconds.
            # On Windows a reader that lands in the instant a rename replaces
            # the file is refused outright, an OSError just as passing. A file
            # deleted meanwhile is caught as absent on the next open.
            if attempt == _READ_ATTEMPTS - 1:
                return default
            time.sleep(0.02 * (attempt + 1))
    return default


def read_object(path: str) -> Optional[Dict[str, Any]]:
    """The JSON object in ``path``, or None when there is none to read."""
    data = read_json(path, None)
    return data if isinstance(data, dict) else None


def read_jsonl(path: str) -> List[Dict[str, Any]]:
    """The JSON objects of a ``.jsonl`` record file.

    An unreadable file, or a line that is no object, is left out. A line ends
    at ``\\n`` alone: a JSON string may hold U+2028 and the like as they are.
    """
    found: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().split("\n")
    except (OSError, UnicodeDecodeError):
        return found
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def write_text(path: str, text: str) -> None:
    _atomic_write(path, text)


def append_jsonl(path: str, lines: Union[str, Sequence[str]]) -> None:
    """Append ``lines`` (one JSON document each, no newline) to ``path``, flushed to disk.

    One ``O_APPEND`` write of every line with its newline, then an fsync, so
    a crash leaves the lines whole or absent and another appender's lines
    never land inside them. The record files of design 7 grow this way; a
    rename-over write would make every append a rewrite of the whole file.
    """
    found = [lines] if isinstance(lines, str) else list(lines)
    if not found:
        return
    if any("\n" in line or "\r" in line for line in found):
        raise ValueError("a JSONL line cannot hold a line break")
    data = "".join(line + "\n" for line in found).encode("utf-8")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o666)
    try:
        written = 0
        while written < len(data):
            written += os.write(descriptor, data[written:])
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


#: What :func:`_atomic_write` hands every write to once ``records.install``
#: set it: ``hook(path, text, write)``, where ``write()`` does the write
#: itself. The hook decides whether the file is journaled and calls
#: ``write`` exactly once either way. ``text`` is None for a removal
#: (:func:`remove_file`). None (the default) writes directly.
WriteHook = Callable[[str, Optional[str], Callable[[], None]], None]
_write_hook: Optional[WriteHook] = None


def set_write_hook(hook: Optional[WriteHook]) -> Optional[WriteHook]:
    """Install ``hook`` for every :func:`write_json` and :func:`write_text`; the one it replaced."""
    global _write_hook
    previous, _write_hook = _write_hook, hook
    return previous


def write_hook() -> Optional[WriteHook]:
    """The installed write hook, or None."""
    return _write_hook


def _atomic_write(path: str, text: str) -> None:
    """Write via a sibling temp file and one rename, through the write hook when one is installed.

    The move is one ``atomic_file.rename_over``, so a reader sees either
    the old content or the new one, never a partial write. Detached workers and
    their parent share these files, and a reader landing in a truncate window
    would get a parse error indistinguishable from "the file is not there".
    """
    target = os.path.abspath(path)
    hook = _write_hook
    if hook is None:
        _plain_write(target, text)
        return
    hook(target, text, lambda: _plain_write(target, text))


def remove_file(path: str) -> None:
    """Remove the file ``path``, through the write hook as a removal; nothing when it is not there.

    A file the CLI wrote and now removes is journaled as removed, so the
    next verify does not take the removal for an edit made by hand. Raises
    as ``os.unlink`` does when the file is there but cannot be removed.
    """
    target = os.path.abspath(path)
    if not os.path.lexists(target):
        return
    hook = _write_hook
    if hook is None:
        os.unlink(target)
        return
    hook(target, None, lambda: os.unlink(target))


def _plain_write(path: str, text: str) -> None:
    atomic_file.write(
        path,
        text,
        prefix=_TEMP_PREFIX,
        suffix=_TEMP_SUFFIX,
        replace=atomic_file.replace_with_retry,
        # Flushed before the move on POSIX: ext4 flushes a rename over an
        # existing file, not one that creates the file, so a VM stopped soon
        # after (WSL idling out) left new records -- the cast, the plan, the
        # home's workflow record -- empty while state.json survived. The
        # directory is flushed after the move too, so a new record is not
        # lost. Not on
        # Windows, where no writing stage runs and a flush per write is slow.
        durable=not _IS_WINDOWS,
    )


class file_lock:  # lowercase: it is used as a context manager, not a value
    """A best-effort exclusive lock for read-modify-write on a shared file.

    Atomic writes stop a reader seeing half a file; they do not stop two writers
    from each reading, editing and writing back, losing one of the edits, as
    detached workers and their parent would on the run state they share.

    Deliberately simple: an O_EXCL lock file, a bounded wait, and a stale-lock
    break. Failing to acquire is not fatal -- proceeding unlocked keeps the tool
    working at the cost of the guarantee, which beats deadlocking.

    **The wait is bounded per holder, not per caller.** A bound on the whole
    wait would make the guarantee depend on how many writers are queued ahead:
    with five seconds in total and twelve contenders holding for half a second
    each, two gave up and clobbered each other's edit. A deadline is there to
    survive a holder that died, and a queue moving along is not that -- so
    every time the lock visibly changes hands the deadline is pushed out
    again, and only a lock that sits unchanged runs it down.
    ``max_wait`` is the backstop for the case that is neither: a holder alive
    enough to keep the file fresh and stuck enough never to release it.

    Each acquisition writes a token nobody else will repeat, because "the lock
    changed hands" cannot be read from the pid when the contenders are threads
    of one process -- which is the ordinary case here.
    """

    def __init__(
        self,
        path: str,
        timeout: float = 5.0,
        stale_after: float = 30.0,
        max_wait: float = 60.0,
    ) -> None:
        self.path = os.path.abspath(path) + ".lock"
        self.timeout = timeout
        self.stale_after = stale_after
        self.max_wait = max_wait
        self.acquired = False

    def _holder(self) -> str:
        """Who holds the lock, or "" if nobody does.

        Through ``_read_shared``, which is the whole reason that function
        exists: a plain ``open`` on Windows does not grant delete sharing, so
        reading the lock file to see whether it moved stopped its holder from
        unlinking it. The holder then failed to release, every waiter ran its
        deadline down against a lock that would never move, and a poll meant
        to detect progress prevented it. Measured at twelve contenders: ten
        proceeded unlocked.
        """
        try:
            return _read_shared(self.path)[:64]
        except (OSError, UnicodeDecodeError):
            return ""

    def __enter__(self) -> "file_lock":
        started = time.monotonic()
        deadline = started + self.timeout
        seen = ""
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        token = "%d:%s" % (os.getpid(), uuid.uuid4().hex)
        while True:
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(handle, token.encode("ascii"))
                os.close(handle)
                self.acquired = True
                return self
            except FileExistsError:
                if self._break_if_stale():
                    continue
                now = time.monotonic()
                holder = self._holder()
                if holder and holder != seen:
                    # It changed hands, so waiting is getting somewhere.
                    seen = holder
                    deadline = now + self.timeout
                if now >= deadline or now - started >= self.max_wait:
                    return self
                time.sleep(0.05)
            except OSError:
                # On Windows an O_EXCL open can fail with a sharing or
                # permission error while another thread is unlinking the same
                # file. That is contention, not a broken filesystem, so it
                # waits like contention rather than giving up the guarantee.
                now = time.monotonic()
                if now >= deadline or now - started >= self.max_wait:
                    return self
                time.sleep(0.05)

    def _break_if_stale(self) -> bool:
        try:
            # Of the entry itself: a link that leads nowhere has an age too.
            age = time.time() - os.lstat(self.path).st_mtime
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if age <= self.stale_after:
            return False
        try:
            os.unlink(self.path)
        except OSError:
            return False
        return True

    def __exit__(self, *exc_info) -> None:
        if not self.acquired:
            return
        try:
            os.unlink(self.path)
        except OSError:
            pass


#: The byte :class:`owned_lock` locks on Windows (``msvcrt``; ``fcntl`` on
#: POSIX, each imported where it is used): past the stamp, whose
#: read a lock on its bytes would refuse there.
_LOCK_BYTE = 1 << 20


def _try_os_lock(descriptor: int) -> None:
    """Take the OS lock on ``descriptor`` without waiting; ``OSError`` when another holds it."""
    if sys.platform == "win32":
        import msvcrt  # Windows only

        os.lseek(descriptor, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # POSIX only

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt  # Windows only

        os.lseek(descriptor, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # POSIX only

        fcntl.flock(descriptor, fcntl.LOCK_UN)


class owned_lock:  # lowercase: it is used as a context manager, not a value
    """An exclusive lock the OS holds on an open file: never broken while its holder lives.

    For a section that may outlast any age a break could wait for (a slow
    disk, a paused process), such as the records': ``flock`` on POSIX, one
    byte by ``msvcrt.locking`` on Windows. The OS frees the lock when its
    holder's file is closed, which a holder that dies -- killed hard too --
    does, so there is no stale lock to judge by pid or age. Each holder has
    its own open file, so threads of one process exclude each other too.

    The file at ``<path>.lock`` is never removed: a waiter holding it open
    would lock a file no longer at that name, beside the next holder. Each
    holder writes its stamp (``<pid>:<uuid>``) into it, for who holds it and
    so a wait sees the lock change hands. As with :class:`file_lock`, the
    wait is ``timeout`` per holder and ``max_wait`` in all; past it
    ``acquired`` stays False, and the caller decides.
    """

    def __init__(self, path: str, timeout: float = 5.0, max_wait: float = 60.0) -> None:
        self.path = os.path.abspath(path) + ".lock"
        self.timeout = timeout
        self.max_wait = max_wait
        self.acquired = False
        #: The stamp (``<pid>:<uuid>``) this holder wrote, once acquired.
        self.stamp = ""
        self._descriptor: Optional[int] = None

    def _holder(self) -> str:
        """The stamp of the last holder, or "" when it cannot be read."""
        try:
            return _read_shared(self.path)[:64]
        except (OSError, UnicodeDecodeError):
            return ""

    def __enter__(self) -> "owned_lock":
        started = time.monotonic()
        deadline = started + self.timeout
        seen = ""
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        while True:
            try:
                if self._descriptor is None:
                    self._descriptor = os.open(
                        self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644
                    )
                _try_os_lock(self._descriptor)
                break
            except OSError:
                now = time.monotonic()
                holder = self._holder()
                if holder and holder != seen:
                    # It changed hands, so waiting is getting somewhere.
                    seen = holder
                    deadline = now + self.timeout
                if now >= deadline or now - started >= self.max_wait:
                    self._close()
                    return self
                time.sleep(0.05)
        self.acquired = True
        self.stamp = "%d:%s" % (os.getpid(), uuid.uuid4().hex)
        data = self.stamp.encode("ascii")
        try:
            os.lseek(self._descriptor, 0, os.SEEK_SET)
            os.write(self._descriptor, data)
            os.ftruncate(self._descriptor, len(data))
        except OSError:
            pass  # the stamp only says who holds it; the lock is held without it
        return self

    def _close(self) -> None:
        if self._descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(self._descriptor)
            self._descriptor = None

    def __exit__(self, *exc_info) -> None:
        if self.acquired and self._descriptor is not None:
            with contextlib.suppress(OSError):
                _os_unlock(self._descriptor)
        self._close()


_Default = TypeVar("_Default")


def read_text(path: str, default: _Default = "") -> Union[str, _Default]:
    """The file's text, or ``default`` when it is absent or unreadable."""
    try:
        return _read_present(path)
    except _ABSENT:
        return default
    except (OSError, UnicodeDecodeError):
        # Fall back to a tolerant read: report files may contain anything.
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return default


def read_text_strict(path: str) -> Optional[str]:
    """The file's text, ``""`` when it is absent, ``None`` when unreadable.

    For a decision that must not be made on a guess: no ``errors="replace"``
    fallback, so a corrupted byte cannot turn one file name into another. A
    refused open is retried the way ``read_json`` retries it, because on
    Windows it is usually a rename in progress. Only the open decides
    "absent", never ``os.path.isfile``, which can miss a file mid-rename.
    """
    for attempt in range(_READ_ATTEMPTS):
        try:
            return _read_present(path)
        except _ABSENT:
            return ""
        except UnicodeDecodeError:
            return None
        except OSError:
            if attempt == _READ_ATTEMPTS - 1:
                return None
            time.sleep(0.02 * (attempt + 1))
    return None


def list_files(directory: str, suffix: str = "") -> List[str]:
    if not os.path.isdir(directory):
        return []
    return sorted(
        os.path.join(directory, name)
        for name in os.listdir(directory)
        if name.endswith(suffix) and os.path.isfile(os.path.join(directory, name))
    )


def inside_root(path: str, root: str) -> str:
    """``path`` relative to ``root`` with ``/`` when it lies strictly inside it; "" otherwise.

    Lexical (``abspath``, no link resolved); another drive is outside. The
    one helper the protected set, its baseline walk and the guard share.
    """
    try:
        relative = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:  # another drive
        return ""
    if relative == "." or relative == ".." or relative.startswith(".." + os.sep):
        return ""
    return relative.replace(os.sep, "/")


def real_key(path: str) -> str:
    """``path`` as one place is compared: links resolved, and case folded where the OS folds it."""
    return os.path.normcase(os.path.realpath(path))


def same_path(one: str, other: str) -> bool:
    """Whether two paths are one place: links resolved, and case folded where the OS folds it."""
    return real_key(one) == real_key(other)


def within(base: str, path: str) -> bool:
    """Whether ``path`` is ``base`` or below it, every link resolved; never for another drive."""
    real_base, real = real_key(base), real_key(path)
    try:
        return os.path.commonpath([real_base, real]) == real_base
    except ValueError:
        return False


def is_link(path: str) -> bool:
    """A symlink, or on Windows any reparse point, which a junction is.

    ``os.path.islink`` is false for a junction before Python 3.12, so it alone
    would let a walk follow one into the user's tree.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def repository_parts(relative: str) -> Optional[List[str]]:
    """The steps of repository-relative ``relative``; None when it could name a path outside.

    No root, no drive, no leading separator (on Windows "/etc" is not
    absolute, yet joins to the drive's root) and no ``..`` anywhere: one
    after a link would leave the tree although the path reads as inside. A
    backslash is a separator on every system, as the same file may be read
    on Windows. A NUL is refused too: no file can be named with one, and
    the calls that would look the path up raise on it.
    """
    if (
        not relative
        or "\0" in relative
        or relative.startswith(("/", "\\"))
        or os.path.isabs(relative)
        or os.path.splitdrive(relative)[0]
    ):
        return None
    parts = [part for part in relative.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return parts


def inside_repository(relative: str) -> bool:
    """Whether ``relative`` names a path inside the repository (``repository_parts``)."""
    return repository_parts(relative) is not None


def linked_on_path(base: str, parts: Sequence[str]) -> bool:
    """Whether any of ``parts`` under ``base`` is a link: a path through one could leave the tree.

    ``parts`` are what ``repository_parts`` returned; the caller has already refused a None.
    A string is refused: walked one character at a time, it would find no link.
    """
    if isinstance(parts, str):
        raise TypeError("linked_on_path takes repository_parts, not a path")
    path = base
    for part in parts:
        path = os.path.join(path, part)
        if is_link(path):
            return True
    return False


def unlink_link(path: str) -> None:
    """Remove the link at ``path`` itself, never what it points at."""
    info = os.lstat(path)
    if _IS_WINDOWS and stat.S_ISDIR(info.st_mode):
        # A junction, or a directory symlink: rmdir removes the link alone.
        os.rmdir(path)
    else:
        os.unlink(path)
