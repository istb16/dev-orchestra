"""What happens when the console cannot encode what a delegated agent wrote.

Reported from real use on Japanese Windows, where the console is cp932: a
delegated run finished, every edit was applied, and then printing the summary
raised `UnicodeEncodeError` on a single em dash. Claude's prose is full of
them.

Then it was reported again, with the tolerance already in place. The guard
only relaxed a `strict` stream, and Windows never hands one over: CPython
gives `sys.stdout` the `surrogateescape` handler there, which rescues lone
surrogates and nothing else. An em dash walked through the guard into exactly
the same crash, and this file passed the whole time because it built its
console with `strict`. The console here now matches the real one.

`orchestra.console` is a verbatim copy of what the 1.x CLI used, so these
are the 1.x tests of it, pointed at the copy and at the 2.0 entry.
"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest

from helpers import load_entry

from orchestra import console

EM_DASH = "—"
#: What `backslashreplace` leaves behind, spelled without an escape of its own.
ESCAPED_EM_DASH = chr(92) + "u2014"


class TerminalBytes(io.BytesIO):
    def isatty(self):
        return True


def cp932_stream(errors="surrogateescape"):
    """A console like the one that reported this.

    `surrogateescape` by default because that is what CPython gives
    `sys.stdout` on Windows. Not `strict`, which is what this file used to
    assume -- and why it passed while the console it was written for kept
    crashing.

    A terminal, because a Windows pipe is now written in UTF-8 instead
    (`TestAWindowsPipeIsWrittenInUtf8`), and a stream that stays cp932 is one
    that is not a pipe.
    """
    return io.TextIOWrapper(TerminalBytes(), encoding="cp932", errors=errors, newline="")


def cp932_pipe():
    """What a Windows pipe is before the CLI touches it: the ANSI code page."""
    return io.TextIOWrapper(io.BytesIO(), encoding="cp932", errors="surrogateescape", newline="")


class TestTheConsoleTolerance(unittest.TestCase):
    def test_the_untouched_console_is_the_one_that_crashes(self):
        """What the rest of this class is worth, stated as the failure."""
        stream = cp932_stream()
        with self.assertRaises(UnicodeEncodeError):
            stream.write(EM_DASH)
            stream.flush()

    def test_the_windows_default_is_relaxed(self):
        """The regression: `surrogateescape` is nobody's deliberate choice."""
        stream = cp932_stream()
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            self.assertEqual(stream.errors, "backslashreplace")
        finally:
            sys.stdout = saved

    def test_a_strict_stream_is_relaxed(self):
        stream = cp932_stream(errors="strict")
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            self.assertEqual(stream.errors, "backslashreplace")
        finally:
            sys.stdout = saved

    def test_the_character_survives_as_an_escape_rather_than_a_crash(self):
        """`backslashreplace`, not `replace`: the output is read by the
        orchestrating agent too, and `?` throws away which character it was."""
        stream = cp932_stream()
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            console.out("Fixed the parser %s cleanly" % EM_DASH)
        finally:
            sys.stdout = saved
        stream.flush()
        written = stream.buffer.getvalue().decode("cp932")
        self.assertIn(ESCAPED_EM_DASH, written)
        self.assertIn("Fixed the parser", written)

    def test_stderr_is_relaxed_too(self):
        """A failing run's last word goes through `err`, and config paths and
        provider messages carry non-ASCII just as readily as a summary does."""
        stream = cp932_stream()
        saved, sys.stderr = sys.stderr, stream
        try:
            console.tolerate_console_encoding()
            console.err("config is broken %s check it" % EM_DASH)
        finally:
            sys.stderr = saved
        stream.flush()
        self.assertIn("config is broken", stream.buffer.getvalue().decode("cp932"))

    def test_an_error_handler_someone_chose_is_left_alone(self):
        stream = io.TextIOWrapper(TerminalBytes(), encoding="cp932", errors="ignore")
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            self.assertEqual(stream.errors, "ignore")
        finally:
            sys.stdout = saved

    def test_a_stream_that_cannot_be_reconfigured_is_not_an_error(self):
        """Every test in this suite replaces stdout with a StringIO."""
        saved, sys.stdout = sys.stdout, io.StringIO()
        try:
            console.tolerate_console_encoding()  # must not raise
        finally:
            sys.stdout = saved

    def test_utf8_is_left_as_it_is(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="surrogateescape")
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            self.assertEqual(stream.errors, "surrogateescape")
            console.out(EM_DASH)
        finally:
            sys.stdout = saved
        stream.flush()
        self.assertIn(EM_DASH, stream.buffer.getvalue().decode("utf-8"))

    def test_the_command_entry_point_applies_it(self):
        """The guarantee is worthless if nothing calls it."""
        stream = cp932_stream()
        saved, sys.stdout = sys.stdout, stream
        try:
            self.assertEqual(load_entry().main(["--version"]), 0)
        finally:
            sys.stdout = saved
        self.assertEqual(stream.errors, "backslashreplace")


class TestAWindowsPipeIsWrittenInUtf8(unittest.TestCase):
    """The orchestrating agent reads `jobs wait` through a pipe as UTF-8, and
    Python wrote it in cp932: every Japanese reply arrived as mojibake."""

    REPLY = "実装しました %s テストも通過 → 完了" % EM_DASH

    def setUp(self):
        from unittest import mock

        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("PYTHONIOENCODING", "PYTHONUTF8"):
            os.environ.pop(key, None)
        self.platform = mock.patch.object(sys, "platform", "win32")
        self.platform.start()
        self.addCleanup(self.platform.stop)

    def written(self, stream, attr="stdout", emit=None):
        saved = getattr(sys, attr)
        setattr(sys, attr, stream)
        try:
            console.tolerate_console_encoding()
            (emit or console.out)(self.REPLY)
        finally:
            setattr(sys, attr, saved)
        stream.flush()
        return stream.buffer.getvalue()

    def test_the_console_code_page_is_what_garbled_it(self):
        """What this class is worth, stated as the failure: UTF-8 read in the
        console's code page is mojibake. The same cause garbled a piped prompt
        (#284), from test_stdin_prompt.py, which left with 1.x (#461)."""
        try:
            garbled = self.REPLY.encode("utf-8").decode("cp932")
        except UnicodeDecodeError:
            return
        self.assertNotEqual(garbled, self.REPLY)

    def test_the_reply_reaches_the_reader_as_it_was_written(self):
        self.assertIn(self.REPLY, self.written(cp932_pipe()).decode("utf-8"))

    def test_stderr_too(self):
        written = self.written(cp932_pipe(), "stderr", console.err)
        self.assertIn(self.REPLY, written.decode("utf-8"))

    def test_a_console_is_left_to_the_console(self):
        stream = cp932_stream()
        written = self.written(stream).decode("cp932")
        self.assertEqual(stream.encoding, "cp932")
        self.assertIn(self.REPLY.replace(EM_DASH, ESCAPED_EM_DASH).split(" →")[0], written)

    def test_pythonioencoding_keeps_the_encoding_it_names(self):
        """The way back for a reader that expects the code page."""
        os.environ["PYTHONIOENCODING"] = "cp932"
        stream = cp932_pipe()
        self.assertIn(self.REPLY[:6], self.written(stream).decode("cp932"))
        self.assertEqual(stream.encoding, "cp932")

    def test_pythonutf8_is_a_choice_too(self):
        os.environ["PYTHONUTF8"] = "0"
        stream = cp932_pipe()
        self.written(stream)
        self.assertEqual(stream.encoding, "cp932")

    def test_only_windows(self):
        """Elsewhere the locale is the user's own choice of encoding."""
        self.platform.stop()
        from unittest import mock

        with mock.patch.object(sys, "platform", "linux"):
            stream = cp932_pipe()
            self.written(stream)
        self.platform.start()
        self.assertEqual(stream.encoding, "cp932")

    def test_json_keeps_its_characters_once_the_pipe_is_utf8(self):
        stream = cp932_pipe()
        saved, sys.stdout = sys.stdout, stream
        try:
            console.tolerate_console_encoding()
            console.emit_json({"note": self.REPLY})
        finally:
            sys.stdout = saved
        stream.flush()
        self.assertEqual(json.loads(stream.buffer.getvalue().decode("utf-8"))["note"], self.REPLY)


class TestAStreamThatCannotBeReconfigured(unittest.TestCase):
    """Reconfiguring covers every stream it can reach. `out` covers the rest
    -- a wrapper someone else installed, a pipe handed to us already open --
    where the alternative is losing a whole report to one character in it."""

    class Wrapper:
        encoding = "cp932"

        def __init__(self):
            self.written = []

        def write(self, text):
            text.encode(self.encoding)  # strict, and no `reconfigure` to relax
            self.written.append(text)

    def write_through(self, attr, emit):
        stream = self.Wrapper()
        saved = getattr(sys, attr)
        setattr(sys, attr, stream)
        try:
            console.tolerate_console_encoding()  # reaches nothing here
            emit("Fixed the parser %s cleanly" % EM_DASH)
        finally:
            setattr(sys, attr, saved)
        return "".join(stream.written)

    def test_stdout_keeps_the_message(self):
        written = self.write_through("stdout", console.out)
        self.assertIn("Fixed the parser", written)
        self.assertIn("cleanly", written)
        self.assertIn(ESCAPED_EM_DASH, written)

    def test_stderr_keeps_the_message(self):
        self.assertIn("Fixed the parser", self.write_through("stderr", console.err))


if __name__ == "__main__":
    unittest.main()
