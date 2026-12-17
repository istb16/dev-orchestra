"""Build the throwaway repository T2's live run works on (T2 plan, section 9).

    python3 scripts/smoke_pipeline_repo.py ~/t2-live

makes ``<dir>`` a git repository holding ``textwrap2.py`` -- a ``wrap(text,
width)`` that, like the standard library's ``textwrap.wrap`` by default,
splits a word longer than ``width`` across lines -- and ``test_textwrap2.py``
with the tests it passes today, commits them, and prints the request the live
run starts from on stdout (what the script did goes to stderr), so it can be
saved anywhere outside the repository::

    python3 scripts/smoke_pipeline_repo.py ~/t2-live > ~/t2-request.md

The task is small on purpose: one fix round at most, on a toy repository, so
the live run costs little (risk R10) and pushes nothing anywhere -- the
repository has no remote.

A directory that exists and is not empty is refused, so the script can never
turn a real checkout, or the user's home, into its toy. Standard library only,
and no import of the package: it must run on a machine where only git and
Python are installed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Dict, List, Optional, Sequence

#: The request of section 9, verbatim.
REQUEST = (
    "`wrap()` splits words longer than `width`; keep such a word whole on its own line, and add a test.\n"
)

TEXTWRAP2 = '''\
"""A small line wrapper: ``wrap(text, width)`` fills lines up to ``width`` characters."""

from __future__ import annotations

from typing import List


def wrap(text: str, width: int) -> List[str]:
    """The words of ``text`` in lines of at most ``width`` characters.

    A word longer than ``width`` is cut into pieces of ``width`` characters.
    """
    if width < 1:
        raise ValueError("width must be at least 1")
    lines: List[str] = []
    current = ""
    for word in text.split():
        while len(word) > width:
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:width])
            word = word[width:]
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines
'''

TEST_TEXTWRAP2 = """\
import unittest

from textwrap2 import wrap


class WrapTest(unittest.TestCase):
    def test_words_fill_each_line(self):
        self.assertEqual(wrap("the quick brown fox", 10), ["the quick", "brown fox"])

    def test_an_empty_text_has_no_lines(self):
        self.assertEqual(wrap("", 10), [])

    def test_a_word_as_long_as_the_width_fits(self):
        self.assertEqual(wrap("abcde fg", 5), ["abcde", "fg"])

    def test_the_width_must_be_positive(self):
        with self.assertRaises(ValueError):
            wrap("a", 0)


if __name__ == "__main__":
    unittest.main()
"""

README = "# textwrap2\n\nA throwaway repository for dev-orchestra's T2 live run.\n"

#: Files a run of the tests leaves behind, kept out of every tree the stages record.
GITIGNORE = "__pycache__/\n"

FILES = {
    "README.md": README,
    ".gitignore": GITIGNORE,
    "textwrap2.py": TEXTWRAP2,
    "test_textwrap2.py": TEST_TEXTWRAP2,
}

#: The identity the first commit is made with, on the command line, so no
#: configuration of the machine is read or changed.
IDENTITY = (
    "-c",
    "user.name=t2-live",
    "-c",
    "user.email=t2-live@example.invalid",
    "-c",
    "commit.gpgsign=false",
)


class Refused(Exception):
    """``<dir>`` cannot be used: it is a file, or a directory with something in it."""


def check_target(directory: str) -> None:
    """Refuse a file, and a directory that is not empty; a missing one is fine (it is made)."""
    if os.path.lexists(directory) and not os.path.isdir(directory):
        raise Refused("%s exists and is not a directory" % directory)
    if os.path.isdir(directory) and os.listdir(directory):
        raise Refused("%s is not empty: give a new or empty directory" % directory)


#: Variables that make git pick a repository other than the one at ``cwd``.
GIT_REPOSITORY_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
)

#: Variables that make ``git config`` read or write another file, or add settings of their own.
GIT_CONFIG_VARIABLES = ("GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
GIT_CONFIG_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def _inherited(key: str) -> bool:
    name = key.upper()
    if name in GIT_REPOSITORY_VARIABLES or name in GIT_CONFIG_VARIABLES:
        return False
    return not name.startswith(GIT_CONFIG_PREFIXES)


def _git_env() -> Dict[str, str]:
    """The environment without the variables that would point git at another repository or config file."""
    return {key: value for key, value in os.environ.items() if _inherited(key)}


def _git(args: Sequence[str], cwd: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, env=_git_env(), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )


def build(directory: str) -> List[str]:
    """Make the repository in ``directory`` and commit its files; the paths written, in order."""
    check_target(directory)
    os.makedirs(directory, exist_ok=True)
    _git(["init", "-q"], directory)
    # LF in the repository and in the working tree, whatever core.autocrlf says.
    _git(["config", "core.autocrlf", "false"], directory)
    written = []
    for relative, text in FILES.items():
        path = os.path.join(directory, relative)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        written.append(relative)
    _git(["add", "-A"], directory)
    _git([*IDENTITY, "commit", "-q", "--no-verify", "-m", "textwrap2: wrap() and its tests"], directory)
    return written


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("dir", help="a new or empty directory for the repository")
    args = parser.parse_args(argv)
    directory = os.path.abspath(os.path.expanduser(args.dir))
    try:
        written = build(directory)
    except Refused as exc:
        print("smoke_pipeline_repo: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        said = detail.decode("utf-8", "replace").strip() if isinstance(detail, bytes) else str(detail)
        print("smoke_pipeline_repo: %s %s" % (exc, said), file=sys.stderr)
        return 1
    print("made %s with %s, committed" % (directory, ", ".join(written)), file=sys.stderr)
    sys.stdout.write(REQUEST)
    return 0


if __name__ == "__main__":
    sys.exit(main())
