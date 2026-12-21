"""Console output that survives an unencodable character.

A verbatim copy of ``tolerate_console_encoding`` and its helpers from the 1.x
``cli_common``, which stays on ``1.x``: the 2.0 entry, worker and
``smoke_live`` need them without the 1.x command modules. Standard library only.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import sys
from typing import Any

#: Error handlers that already guarantee ``write`` cannot raise. Anything else
#: is either strict or one of CPython's own stdio defaults, which sound
#: forgiving and are not: ``surrogateescape`` and ``surrogatepass`` only rescue
#: lone surrogates, so a plain em dash still kills a cp932 console.
_TOLERANT_ERRORS = frozenset({"ignore", "replace", "backslashreplace", "xmlcharrefreplace", "namereplace"})


def _encodes_everything(stream: Any) -> bool:
    """True for a UTF stream, where no character can fail to encode."""
    try:
        return codecs.lookup(getattr(stream, "encoding", "") or "").name.startswith("utf")
    except (LookupError, TypeError):
        return False


def tolerate_console_encoding() -> None:
    """Stop an unencodable character from killing a finished run.

    A Japanese Windows console is cp932, and a delegated agent writes prose:
    one em dash in a summary and ``sys.stdout.write`` raises
    ``UnicodeEncodeError``. Every edit had already been applied, so the work
    was done and only the report of it was lost -- reported from real use.

    The first version of this only relaxed a ``strict`` stream, which is the
    handler Windows never actually uses: CPython gives ``sys.stdout`` the
    ``surrogateescape`` handler there. That is not a choice anybody made and it
    does not help with an em dash, so the guard skipped the one console the
    function existed for.

    ``backslashreplace`` rather than ``replace``: the output is read by the
    orchestrating agent as well as by a person, and ``—`` says which
    character could not be shown while ``?`` throws it away. A stream that can
    encode anything is left as it is, and so is one whose handler someone chose
    deliberately -- those already cannot raise.

    A pipe or a file on Windows is written in UTF-8 instead; see
    :func:`_writes_utf8_instead`.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # a StringIO under test, or a plain wrapper
            continue
        if _writes_utf8_instead(stream):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
                continue
            except (OSError, ValueError):  # pragma: no cover - platform dependent
                pass
        if _encodes_everything(stream):
            continue
        if (getattr(stream, "errors", "") or "") in _TOLERANT_ERRORS:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, ValueError):  # pragma: no cover - platform dependent
            pass


def _writes_utf8_instead(stream: Any) -> bool:
    """True for a Windows pipe or file Python would write in the ANSI code page.

    Python writes a console in UTF-16 whatever the code page, but a pipe or a
    file in the ANSI code page -- cp932 on a Japanese Windows. The reader of a
    pipe here is usually the orchestrating agent, and Claude Code's Bash tool
    reads it as UTF-8, so every Japanese reply from ``jobs wait``
    arrived as mojibake, and an arrow in an architect report as a replacement
    character and a ``c``.
    stdin is already read as UTF-8 for the same reason (#284), and Python's
    UTF-8 mode, the default from 3.15, writes a pipe this way too.

    A reader that expects the code page now sees mojibake instead: PowerShell,
    5.1 and 7 alike, reads captured output in ``[Console]::OutputEncoding``,
    the code page unless set to UTF-8. So whoever has said which encoding they
    want keeps it: ``PYTHONIOENCODING`` (``cp932`` gives
    the old output back), ``PYTHONUTF8`` and ``-X utf8``.
    """
    if sys.platform != "win32" or _encodes_everything(stream):
        return False
    if os.environ.get("PYTHONIOENCODING") or os.environ.get("PYTHONUTF8") or "utf8" in sys._xoptions:
        return False
    try:
        return not stream.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def _write(stream: Any, text: str) -> None:
    """Write ``text``, degrading characters rather than dropping the message.

    ``tolerate_console_encoding`` handles this for every stream that can be
    reconfigured. This is for the ones that cannot -- a wrapper someone else
    installed, a pipe already handed to us -- where the alternative is losing
    a whole report to one character in it.
    """
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, "backslashreplace").decode(encoding))


#: C0 and C1 controls and DEL: a text holding one is not printed as it is.
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")


def plain(name: str) -> str:
    """``name`` as it can be recorded, printed and put into a prompt.

    The same as ``name`` unless it held a byte that is not UTF-8, which
    becomes U+FFFD, or a control character, which becomes ``\\xNN``: a name
    is the repository's to choose, and an escape sequence or a line break in
    it must not rewrite the operator's terminal or add a line to a reviewer's
    prompt. Files are still read by the name as it is on disk.
    """
    try:
        text = name.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
    except UnicodeEncodeError:
        text = name.encode("utf-8", errors="replace").decode("utf-8")
    return _CONTROL_RE.sub(lambda match: "\\x%02x" % ord(match.group()), text)


def out(text: str = "") -> None:
    """``text`` on stdout, ending in one newline."""
    _write(sys.stdout, text + ("\n" if not text.endswith("\n") else ""))


def err(text: str) -> None:
    """``text`` on stderr, ending in one newline; nothing when stderr cannot be written.

    A detached worker's stderr goes nowhere, and a diagnostic that cannot be
    shown must not take the outcome it was about with it.
    """
    try:
        _write(sys.stderr, text.rstrip() + "\n")
    except (OSError, ValueError):  # pragma: no cover - nowhere to say it
        pass


def emit_json(data: Any) -> None:
    """``--json`` promises machine-readable output, so it must stay parseable.

    ``ensure_ascii=False`` reads better wherever the console can show the
    character, and on a console that cannot it hands the character to
    ``backslashreplace`` -- which spells it ``\\xe9``, an escape JSON does not
    define. That turns a loud ``UnicodeEncodeError`` into output that parses as
    nothing, or worse, parses wrong. Let JSON do the escaping instead: its own
    ``\\uXXXX`` is ASCII, survives any console, and reads back as the same
    string.
    """
    out(json.dumps(data, indent=2, ensure_ascii=not _encodes_everything(sys.stdout)))
