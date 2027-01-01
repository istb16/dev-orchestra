"""Workspace helpers that are not about the ``.ai/`` layout."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from typing import List
from unittest import mock

from helpers import IsolatedCase

from orchestra import atomic_file, providers
from orchestra import workspace as ws
from orchestra.providers import base


class TestRedaction(IsolatedCase):
    def test_credential_shaped_strings_are_scrubbed(self):
        samples = [
            "key sk-abcdefghijklmnop123",
            "ANTHROPIC_API_KEY=sk-ant-abcdefghijklmnopqrs",
            "token: ghp_abcdefghijklmnopqrstuvwxyz01",
            "Authorization: Bearer abcdefghijklmnopqrstuv",
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NX0.dBjftJeZ4CVPmB92K27u",
        ]
        for sample in samples:
            cleaned = ws.redact(sample)
            self.assertIn("[redacted]", cleaned, sample)

    def test_the_secret_itself_is_gone_whatever_stands_around_it(self):
        secret = "q7Zk2mVb9XcT4LpW8sRd"
        for shape in (
            "github_pat_%s",
            "xoxb-%s",
            "OPENAI_API_KEY=%s",
            "MY_SECRET=%s",
            "AWS_SECRET_ACCESS_KEY=abcd/%s+x=",
            '{"api_key": "%s"}',
            '{\\"access_token\\": \\"%s\\"}',
            "Authorization: Basic %s==",
            "https://user:%s@example.com/repo.git",
        ):
            with self.subTest(shape=shape):
                cleaned = ws.redact(shape % secret)
                self.assertNotIn(secret, cleaned)
                self.assertIn("[redacted]", cleaned)
                self.assertEqual(ws.redact(cleaned), cleaned)

    def test_a_secret_that_looks_like_code_is_scrubbed(self):
        for text in (
            "secret: correct.horse.battery.staple",
            "access_token=QWERTYUIOPAS.zxcvbnmasdfg",
            "api_key: 9f8e7d6c5b4a3210(prod)",
        ):
            self.assertIn("[redacted]", ws.redact(text), text)

    def test_ordinary_text_is_untouched(self):
        for text in (
            "implementer finished in 12 seconds using opus",
            "secretary: appointed-yesterday",
            "see https://example.com:8080/docs/user@host",
            "SECRET_KEY = get_random_secret_key()",
            "client_secret=self._client_secret",
            "postgres://{user}:{password}@{host}/db",
            "https://oauth2:${GITLAB_TOKEN}@gitlab.com/x",
            "Secret\n======================",
            "api_key = os.environ.API_KEY_NAME",
        ):
            self.assertEqual(ws.redact(text), text)

    def test_the_adapter_interface_hands_out_the_same_function(self):
        """User adapters import it from ``providers.base``."""
        self.assertIs(base.redact, ws.redact)
        self.assertIs(providers.redact, ws.redact)


class TestIsNumber(IsolatedCase):
    def test_ints_and_floats_are_numbers(self):
        for value in (0, -3, 2.5, 10**9):
            self.assertTrue(ws.is_number(value), value)
            self.assertTrue(ws.is_number(value, finite=False), value)

    def test_a_bool_or_text_is_not(self):
        for value in (True, False, "1", None, [1]):
            self.assertFalse(ws.is_number(value), value)
            self.assertFalse(ws.is_number(value, finite=False), value)

    def test_nan_and_infinity_are_not_finite(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            self.assertFalse(ws.is_number(value), value)
            self.assertTrue(ws.is_number(value, finite=False), value)

    def test_an_int_too_large_for_a_float_is_not_finite(self):
        self.assertFalse(ws.is_number(10**400))
        self.assertTrue(ws.is_number(10**400, finite=False))


class TestIsTreeId(IsolatedCase):
    def test_a_full_hex_id_matched_in_full(self):
        for value in ("a" * 40, "0" * 64):
            self.assertTrue(ws.is_tree_id(value), value)
        for value in ("a" * 40 + "\n", "A" * 40, "a" * 39, "a" * 41, "--output=x", None, 5):
            self.assertFalse(ws.is_tree_id(value), value)


class TestEnsureIgnore(IsolatedCase):
    def test_a_missing_file_is_written(self):
        container = os.path.join(self.tmp, "box")
        ws.ensure_ignore(container)
        with open(os.path.join(container, ".gitignore"), "rb") as handle:
            text = handle.read()
        self.assertTrue(text.endswith(b"\n*\n"), text)
        self.assertNotIn(b"\r", text)

    def test_an_existing_file_is_never_overwritten(self):
        container = os.path.join(self.tmp, "box")
        os.makedirs(container)
        gitignore = os.path.join(container, ".gitignore")
        with open(gitignore, "w", encoding="utf-8") as handle:
            handle.write("mine\n")
        # Even when the check misses it, as one racing another writer would.
        with (
            mock.patch.object(ws.os.path, "exists", return_value=False),
            mock.patch.object(ws.os.path, "lexists", return_value=False),
        ):
            ws.ensure_ignore(container)
        with open(gitignore, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "mine\n")

    def test_a_dangling_symlink_is_not_written_through(self):
        container = os.path.join(self.tmp, "box")
        os.makedirs(container)
        target = os.path.join(self.tmp, "elsewhere")
        try:
            os.symlink(target, os.path.join(container, ".gitignore"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks cannot be created here")
        ws.ensure_ignore(container)
        self.assertFalse(os.path.exists(target))


class TestWorkflowMarker(IsolatedCase):
    def marker(self, directory):
        return os.path.join(directory, ws.WORKFLOW_MARKER)

    def test_ensure_with_a_workflow_marks_its_directory(self):
        workspace = ws.Workspace(self.project, workflow="flow").ensure()
        self.assertTrue(os.path.isfile(self.marker(workspace.dir)))

    def test_ensure_without_a_workflow_marks_nothing(self):
        workspace = ws.Workspace(self.project).ensure()
        self.assertFalse(os.path.exists(self.marker(workspace.container)))

    def test_an_existing_marker_is_kept(self):
        workspace = ws.Workspace(self.project, workflow="flow").ensure()
        with open(self.marker(workspace.dir), "w", encoding="utf-8") as handle:
            handle.write("mine\n")
        workspace.ensure()
        with open(self.marker(workspace.dir), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "mine\n")

    def test_a_directory_that_is_not_there_is_an_error(self):
        with self.assertRaises(OSError):
            ws.write_workflow_marker(os.path.join(self.tmp, "absent"))


class TestEpochOf(IsolatedCase):
    def test_a_stamp_as_utcnow_writes_it(self):
        self.assertEqual(ws.epoch_of("1970-01-02T00:00:01Z"), 86401.0)

    def test_anything_else_is_none(self):
        for value in (None, "", "2026-01-01", "2026-01-01T00:00:00+00:00", 5):
            self.assertIsNone(ws.epoch_of(value), value)


class TestPlural(IsolatedCase):
    def test_one_is_singular_and_any_other_count_plural(self):
        self.assertEqual(ws.plural(1, "task"), "1 task")
        self.assertEqual(ws.plural(0, "task"), "0 tasks")
        self.assertEqual(ws.plural(2, "send-back"), "2 send-backs")


class ParseStampTest(unittest.TestCase):
    def test_parse_stamp(self):
        utc = timezone.utc
        for value, expected in (
            ("2026-01-01T00:00:00", datetime(2026, 1, 1, tzinfo=utc)),
            ("2026-01-01T00:00:00Z", datetime(2026, 1, 1, tzinfo=utc)),
            ("2026-01-01T09:00:00+09:00", datetime(2026, 1, 1, tzinfo=utc)),
            ("2026-01-01T00:00:00.500000+00:00", datetime(2026, 1, 1, 0, 0, 0, 500000, tzinfo=utc)),
            ("", None),
            (None, None),
            (5, None),
            ("yesterday", None),
            ("0001-01-01T00:00:00+05:00", None),
            ("9999-12-31T23:59:59-05:00", None),
        ):
            with self.subTest(value=value):
                stamp = ws.parse_stamp(value)
                self.assertEqual(stamp, expected)
                if stamp is not None:
                    self.assertEqual(stamp.utcoffset(), timedelta(0))

    def test_edges_that_still_fit(self):
        """Only a stamp that leaves the range once moved to UTC is refused."""
        utc = timezone.utc
        self.assertEqual(ws.parse_stamp("0001-01-01T05:00:00+05:00"), datetime(1, 1, 1, tzinfo=utc))
        last = datetime(9999, 12, 31, 23, 59, 59, tzinfo=utc)
        self.assertEqual(ws.parse_stamp("9999-12-31T18:59:59-05:00"), last)


class TestDurableWrites(IsolatedCase):
    """A record is flushed before its move on POSIX, and its directory after:
    a new file a stopped VM left unflushed came back empty."""

    def events(self, windows: bool) -> List[str]:
        """What two writes flush and move, in order."""
        path = os.path.join(self.tmp, "record.json")
        events: List[str] = []
        real_fsync = os.fsync

        def fsync(fd: int) -> None:
            events.append("fsync")
            real_fsync(fd)

        def replace(temporary: str, target: str) -> None:
            # Not the real replace_with_retry: with atomic_file._IS_WINDOWS
            # patched it would take the Windows handle rename, which needs
            # ctypes.WinDLL.
            events.append("replace")
            os.replace(temporary, target)

        with (
            mock.patch.object(ws, "_IS_WINDOWS", windows),
            mock.patch.object(atomic_file, "_IS_WINDOWS", windows),
            mock.patch.object(os, "fsync", fsync),
            mock.patch.object(atomic_file, "replace_with_retry", replace),
            mock.patch.object(atomic_file, "_fsync_directory", lambda directory: events.append("directory")),
        ):
            ws.write_json(path, {"a": 1})
            ws.write_text(path + ".md", "text\n")
        self.assertEqual(ws.read_json(path, None), {"a": 1})
        return events

    def test_posix_flushes_each_write_before_its_move_and_the_directory_after(self):
        self.assertEqual(self.events(windows=False), ["fsync", "replace", "directory"] * 2)

    def test_windows_does_not(self):
        self.assertEqual(self.events(windows=True), ["replace"] * 2)


class TestReadBlobs(IsolatedCase):
    def test_a_path_that_ends_in_a_carriage_return_is_read_as_itself(self):
        self.assertEqual(ws.git(["init", "-q"], self.project)[0], 0)
        ids = []
        for content in (b"plain\n", b"with a return\n"):
            code, out, _ = ws.git_bytes(["hash-object", "-w", "--stdin"], self.project, input=content)
            self.assertEqual(code, 0)
            ids.append(out.strip())
        listing = b"100644 blob %s\tcr\x00100644 blob %s\tcr\r\x00" % tuple(ids)
        code, out, err = ws.git_bytes(["mktree", "-z"], self.project, input=listing)
        self.assertEqual(code, 0, err)
        tree = out.decode("ascii").strip()
        names = ["%s:cr" % tree, "%s:cr\r" % tree]
        self.assertEqual(
            ws.read_blobs(self.project, names),
            dict(zip(names, (b"plain\n", b"with a return\n"), strict=True)),
        )


if __name__ == "__main__":
    unittest.main()
