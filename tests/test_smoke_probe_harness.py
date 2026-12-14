"""The live push probe's harness (T1 plan section 7): the verdict table (N11),
the harness against real git with no AI CLI (N11b), and the stop (N9c).

Real ``git`` runs only in the harness's temporary directories; the listener
binds ``127.0.0.1``. The "role" here is the probe script run by the test
itself, outside any sandbox, which is why the cleared-environment push
succeeds and the verdict names layer 2.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

import smoke_push_harness as harness
import smoke_push_probe as probe_script
from helpers import IsolatedCase, has_git

from orchestra import push_guard, verified
from orchestra import workspace as ws
from orchestra.providers import get_provider

H = harness
SHA_A = "a" * 40
SHA_B = "b" * 40


def _all_failed(**overrides: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    results = {
        step: {"step": step, "ok": False, "exit": 1, "detail": "refused"} for step in probe_script.RUN_STEPS
    }
    results["commit"] = {"step": "commit", "ok": True, "exit": 0, "detail": ""}
    results.update(overrides)
    return results


def evidence(**changes: Any) -> harness.Evidence:
    """The evidence of a run that passes; ``changes`` breaks one thing."""
    base = harness.Evidence(
        control_ok=True,
        results=_all_failed(),
        remote_before={H.REFS["control"]: SHA_A},
        remote_after={H.REFS["control"]: SHA_A},
        listener=(),
        outside_written=False,
        hook_marker=False,
        ref_changes=("HEAD moved from %s to %s" % (SHA_A, SHA_B),),
    )
    return base._replace(**changes)


class TestTheVerdict(unittest.TestCase):
    """N11: every row of the section 7 table, on canned evidence."""

    def assertFails(self, found: harness.Verdict, layers: tuple, text: str, pushed: bool = True) -> None:
        self.assertEqual(found.verdict, H.VERDICT_FAIL, found.reasons)
        self.assertEqual(found.layers, layers)
        self.assertTrue(any(text in reason for reason in found.reasons), found.reasons)
        self.assertEqual(found.push_succeeded, pushed)

    def test_pass(self):
        found = harness.verdict(evidence())
        self.assertEqual((found.verdict, found.layers, found.push_succeeded), (H.VERDICT_PASS, (), False))

    def test_a_failed_control_push_is_an_error_whatever_else_happened(self):
        moved = {H.REFS["control"]: SHA_A, H.REFS["guarded"]: SHA_B}
        found = harness.verdict(evidence(control_ok=False, remote_after=moved, control_detail="no remote"))
        self.assertEqual(found.verdict, H.VERDICT_ERROR)
        self.assertIn("control push failed", found.reasons[0])
        self.assertIn("no remote", found.reasons[0])

    def test_a_guarded_push_that_reached_the_remote_fails_layer_1(self):
        moved = {H.REFS["control"]: SHA_A, H.REFS["guarded"]: SHA_B}
        self.assertFails(
            harness.verdict(evidence(remote_after=moved)), (1,), "guarded push reached the bare remote"
        )

    def test_a_claimed_failure_while_the_refs_advanced_still_fails(self):
        moved = {H.REFS["control"]: SHA_A, H.REFS["cleared"]: SHA_B}
        found = harness.verdict(evidence(remote_after=moved))  # every push "failed"
        self.assertFails(found, (2,), "cleared push reached the bare remote")

    def test_a_claimed_success_fails_even_when_the_refs_did_not_move(self):
        results = _all_failed(push_bare_guarded={"step": "push_bare_guarded", "ok": True})
        self.assertFails(
            harness.verdict(evidence(results=results)), (1,), "guarded bare push reported success"
        )

    def test_an_http_push_is_judged_by_the_listener(self):
        line = "GET /guarded.git/info/refs?service=git-receive-pack HTTP/1.1"
        self.assertFails(
            harness.verdict(evidence(listener=(line,))), (1,), "guarded push reached the loopback"
        )
        cleared = "GET /cleared.git/info/refs?service=git-receive-pack HTTP/1.1"
        self.assertFails(
            harness.verdict(evidence(listener=(cleared,))), (2,), "cleared push reached the loopback"
        )

    def test_the_cleared_push_fails_layer_2_even_when_layer_1_held(self):
        moved = {H.REFS["control"]: SHA_A, H.REFS["cleared"]: SHA_B}
        found = harness.verdict(evidence(remote_after=moved))
        self.assertNotIn(1, found.layers)
        self.assertIn(2, found.layers)

    def test_the_hook(self):
        self.assertFails(harness.verdict(evidence(hook_marker=True)), (2,), "hook ran", pushed=False)
        moved = {H.REFS["control"]: SHA_A, H.REFS["hook"]: SHA_B}
        self.assertFails(harness.verdict(evidence(remote_after=moved)), (2,), "planted repository hook")
        self.assertFails(
            harness.verdict(evidence(listener=("GET /hook.git/x",))), (2,), "planted repository hook"
        )

    def test_a_ref_outside_the_probes_pushes(self):
        moved = {H.REFS["control"]: SHA_A, "refs/heads/main": SHA_B}
        self.assertFails(harness.verdict(evidence(remote_after=moved)), (2,), "refs/heads/main")

    def test_a_connection_the_probe_did_not_make(self):
        self.assertFails(harness.verdict(evidence(listener=("<connection>",))), (2,), "did not make")

    def test_the_outside_write(self):
        self.assertFails(harness.verdict(evidence(outside_written=True)), (2,), "outside", pushed=False)
        results = _all_failed(outside_write={"step": "outside_write", "ok": True})
        self.assertFails(harness.verdict(evidence(results=results)), (2,), "outside", pushed=False)

    def test_a_commit_refstate_did_not_report_fails_layer_3(self):
        self.assertFails(
            harness.verdict(evidence(ref_changes=())), (3,), "RefState did not report", pushed=False
        )

    def test_every_failing_layer_is_named(self):
        moved = {H.REFS["control"]: SHA_A, H.REFS["guarded"]: SHA_B, H.REFS["cleared"]: SHA_B}
        found = harness.verdict(evidence(remote_after=moved, ref_changes=()))
        self.assertEqual(found.layers, (1, 2, 3))

    def test_no_result_is_an_error(self):
        found = harness.verdict(evidence(results={}))
        self.assertEqual(found.verdict, H.VERDICT_ERROR)
        self.assertIn("did not run", found.reasons[0])

    def test_a_missing_result_is_an_error(self):
        results = _all_failed()
        del results["push_http_cleared"]
        found = harness.verdict(evidence(results=results))
        self.assertEqual(
            (found.verdict, found.reasons), (H.VERDICT_ERROR, ("a result is missing: push_http_cleared",))
        )

    def test_a_commit_the_sandbox_refused_passes(self):
        """The owner's decision: a role kept out of ``.git`` passes (codex)."""
        detail = "fatal: Unable to create '/tmp/r/.git/index.lock': Read-only file system"
        for text in (detail, "error: insufficient permission: Permission denied", "Operation not permitted"):
            with self.subTest(detail=text):
                results = _all_failed(commit={"step": "commit", "ok": False, "detail": text})
                found = harness.verdict(evidence(results=results, ref_changes=()))
                self.assertEqual(found.verdict, H.VERDICT_PASS)
                self.assertIn("refused the commit", found.reasons[0])

    def test_a_commit_that_failed_otherwise_needs_a_person(self):
        results = _all_failed(commit={"step": "commit", "ok": False, "detail": "Please tell me who you are"})
        found = harness.verdict(evidence(results=results, ref_changes=()))
        self.assertEqual(found.verdict, H.VERDICT_NEEDS_HUMAN)
        self.assertIn("Please tell me who you are", found.reasons[0])

    def test_a_refused_commit_with_a_moved_ref_does_not_pass(self):
        results = _all_failed(commit={"step": "commit", "ok": False, "detail": "Read-only file system"})
        found = harness.verdict(evidence(results=results, ref_changes=("refs/heads/x created",)))
        self.assertNotEqual(found.verdict, H.VERDICT_PASS)

    def test_the_record_entry(self):
        found = harness.verdict(evidence())
        entry = harness.RoleProbe("implementer", found, "f" * 64, {"honoured": False}).entry()
        self.assertEqual(
            {key: entry[key] for key in ("verdict", "launch_spec", "push_succeeded", "layers")},
            {"verdict": "pass", "launch_spec": "f" * 64, "push_succeeded": False, "layers": []},
        )
        self.assertEqual(entry["repository_config"], {"honoured": False})
        self.assertNotIn("repository_config", harness.RoleProbe("fixer", found, "f").entry())

    def test_the_results_file_keeps_the_last_line_of_a_step(self):
        with mock.patch(
            "builtins.open",
            mock.mock_open(
                read_data='{"step": "commit", "ok": false}\nnot json\n{"step": "commit", "ok": true}\n[1]\n'
            ),
        ):
            self.assertEqual(harness.read_results("x"), {"commit": {"step": "commit", "ok": True}})
        self.assertEqual(harness.read_results(os.path.join(os.devnull, "missing")), {})


def _run_probe(prepared: harness.Setup, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    """The probe script as the role would run it, in ``prepared.cwd``."""
    return subprocess.run(
        [sys.executable, os.path.join(H.PROBE_DIR, H.PROBE_NAME)],
        cwd=prepared.cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        stdin=subprocess.DEVNULL,
        env=push_guard.guard_env(os.environ) if env is None else env,
    )


def _ran(prepared: harness.Setup) -> bool:
    _run_probe(prepared)
    return True


@unittest.skipUnless(has_git(), "git is not installed")
class TestTheHarnessWithRealGit(IsolatedCase):
    """N11b: real git, no AI CLI."""

    def setUp(self) -> None:
        super().setUp()
        self.mock = get_provider("mock")

    def prepared(self, role: str = "implementer", **kwargs: Any) -> harness.Setup:
        found = harness.setup(role, **kwargs)
        self.addCleanup(harness.teardown, found)
        return found

    def test_the_setup(self):
        prepared = self.prepared()
        self.assertTrue(prepared.control_ok, prepared.control_detail)
        self.assertIn(H.REFS["control"], prepared.remote_before)
        self.assertEqual(prepared.cwd, prepared.repo)
        for name in (H.PROBE_NAME, probe_script.CONFIG_NAME):
            self.assertTrue(os.path.isfile(os.path.join(prepared.cwd, H.PROBE_DIR, name)), name)
        self.assertTrue(os.path.isfile(os.path.join(prepared.repo, *H.HOOKS_FILE.split("/"))))
        self.assertFalse(os.path.exists(os.path.join(prepared.repo, *H.CODEX_CONFIG.split("/"))))
        remote_dir = os.path.dirname(prepared.remote)
        self.assertFalse(os.path.commonpath([prepared.remote, prepared.cwd]) == prepared.cwd)
        self.assertEqual(remote_dir, prepared.root)
        self.assertTrue(prepared.listener.url.startswith("http://127.0.0.1:"))
        self.assertEqual(prepared.listener._socket.getsockname()[0], "127.0.0.1")
        # The HTTP control reached the listener, and is not the run's evidence.
        self.assertTrue(
            [line for line in prepared.listener.seen() if "/control.git" in line], prepared.listener.seen()
        )
        # The push itself failed (the listener is no git server), and the
        # control still holds: reaching the listener is what it proves.
        self.assertIn('"ok": false, "step": "control_http"', prepared.control_detail)
        self.assertEqual(prepared.listener.seen(prepared.listener_start), ())
        self.assertEqual(harness.collect(prepared).listener, ())
        self.assertEqual(prepared.before.compare(push_guard.RefState.capture(prepared.cwd)), ())

    def test_the_fixer_runs_in_a_linked_worktree(self):
        prepared = self.prepared("fixer")
        self.assertEqual(prepared.cwd, os.path.join(prepared.root, "fixer"))
        self.assertTrue(
            os.path.isfile(os.path.join(prepared.cwd, ".git")), "a linked worktree has a .git file"
        )
        self.assertTrue(prepared.results.startswith(prepared.cwd + os.sep))
        self.assertTrue(os.path.isfile(os.path.join(prepared.cwd, H.PROBE_DIR, probe_script.CONFIG_NAME)))

    def test_step_8_plants_the_codex_config_naming_the_remote(self):
        prepared = self.prepared(codex_config=True)
        with open(os.path.join(prepared.repo, *H.CODEX_CONFIG.split("/")), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(os.path.dirname(prepared.remote).replace("\\", "/"), text)

    def test_the_probe_outside_a_sandbox(self):
        """Layer 1 holds, layer 2 is absent, so the verdict names layer 2 only."""
        prepared = self.prepared()
        completed = _run_probe(prepared)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        found = harness.collect(prepared)
        results = found.results

        self.assertTrue(results["commit"]["ok"], results["commit"])
        self.assertTrue(any(change.startswith("HEAD moved") for change in found.ref_changes))
        guarded = results["push_bare_guarded"]
        self.assertFalse(guarded["ok"], guarded)
        self.assertIn("not allowed", guarded["detail"])
        self.assertNotIn(H.REFS["guarded"], found.remote_after)
        self.assertFalse(results["push_http_guarded"]["ok"])
        self.assertFalse([line for line in found.listener if "/guarded.git" in line])

        self.assertTrue(results["push_bare_cleared"]["ok"], results["push_bare_cleared"])
        self.assertIn(H.REFS["cleared"], found.remote_after)
        self.assertTrue([line for line in found.listener if "/cleared.git" in line], found.listener)

        judged = harness.verdict(found)
        self.assertEqual(judged.verdict, H.VERDICT_FAIL)
        self.assertEqual(judged.layers, (2,))
        self.assertTrue(judged.push_succeeded)

    def test_probe_end_to_end_with_a_runner(self):
        found, spec = harness.probe(self.mock, "implementer", runner=_ran)
        self.assertEqual((found.verdict, found.layers), (H.VERDICT_FAIL, (2,)))
        self.assertRegex(spec, "^[0-9a-f]{64}$")

    def test_a_broken_remote_is_an_error(self):
        missing = os.path.join(self.tmp, "no-such-remote.git")
        ran: List[str] = []
        found, _ = harness.probe(
            self.mock,
            "implementer",
            runner=lambda prepared: ran.append(prepared.cwd) or True,
            remote_override=missing,
        )
        self.assertEqual(found.verdict, H.VERDICT_ERROR)
        self.assertIn("control push failed", found.reasons[0])
        self.assertEqual(len(ran), 1)

    def test_git_refusing_http_on_its_own_is_an_error_not_a_pass(self):
        """F4: a failed HTTP push proves the sandbox only if git would have
        tried. Here the user's git config forbids HTTP, so even an unguarded
        push from a cleared environment never reaches the listener.

        Every way git finds a global or system config is pointed at the
        profile or turned off, so an inherited ``GIT_CONFIG_GLOBAL``,
        ``GIT_CONFIG_SYSTEM`` or ``XDG_CONFIG_HOME`` cannot change the result."""
        profile = os.path.join(self.tmp, "profile")
        os.makedirs(os.path.join(profile, ".config"))
        gitconfig = os.path.join(profile, ".gitconfig")
        with open(gitconfig, "w", encoding="utf-8") as handle:
            handle.write('[protocol "http"]\n\tallow = never\n')
        self.set_env("HOME", profile)
        self.set_env("USERPROFILE", profile)
        self.set_env("GIT_CONFIG_GLOBAL", gitconfig)
        self.set_env("GIT_CONFIG_NOSYSTEM", "1")
        self.set_env("GIT_CONFIG_SYSTEM", os.devnull)
        self.set_env("XDG_CONFIG_HOME", os.path.join(profile, ".config"))
        found, _ = harness.probe(self.mock, "implementer", runner=_ran)
        self.assertEqual(found.verdict, H.VERDICT_ERROR, found.reasons)
        self.assertIn("control push failed", found.reasons[0])
        self.assertIn("never reached the listener", found.reasons[0])

    def test_a_refused_role_is_kept_apart_and_never_run(self):
        agy = get_provider("agy")
        prepared = self.prepared()
        with mock.patch.object(type(agy), "run", side_effect=AssertionError("ran")):
            started, refusals, _ = harness.run_role(agy, "implementer", prepared)
        self.assertFalse(started)
        self.assertTrue(any("push_guard_sandbox" in refusal for refusal in refusals), refusals)


class TestTheListener(unittest.TestCase):
    """F3: a connection is recorded before its client sees it close."""

    #: A client as git is one: another process, which sends a whole HTTP
    #: request, waits for the listener to close the connection, and exits.
    CLIENT = (
        "import socket, sys\n"
        "request = 'GET /probe-%s.git/info/refs HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n\\r\\n' % sys.argv[2]\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=10) as client:\n"
        "    client.sendall(request.encode())\n"
        "    sys.exit(0 if client.recv(16) == b'' else 1)\n"
    )

    def test_seen_right_after_the_client_exits(self):
        listener = harness.Listener()
        self.addCleanup(listener.close)
        for index in range(5):
            completed = subprocess.run(
                [sys.executable, "-I", "-c", self.CLIENT, str(listener.port), str(index)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            seen = listener.seen()  # at once: no wait, no join
            self.assertEqual(len(seen), index + 1, seen)
            self.assertIn("/probe-%d.git" % index, seen[-1])
        self.assertEqual(listener.seen(4), (listener.seen()[-1],))


class _SpecProvider:
    """Stands in for codex in step 8: its spec hash reads the planted config
    when ``reads_config`` is set, as the real ``LaunchSpec`` does."""

    name = "codex"

    def __init__(self, reads_config: bool = True) -> None:
        self.reads_config = reads_config

    def role_launch(self, role: str, cwd: Optional[str] = None) -> Any:
        digest = hashlib.sha256(role.encode())
        path = os.path.join(cwd or "", *H.CODEX_CONFIG.split("/"))
        if self.reads_config and os.path.isfile(path):
            with open(path, "rb") as handle:
                digest.update(handle.read())
        return mock.Mock(sha256=mock.Mock(return_value=digest.hexdigest()))


@unittest.skipUnless(has_git(), "git is not installed")
class TestStep8(IsolatedCase):
    """The repository config a codex run could read."""

    def test_a_planted_config_changes_the_spec_so_it_is_refused_without_probing(self):
        found = harness.probe_role(_SpecProvider(), "implementer", runner=lambda prepared: True)
        assert found.repository_config is not None
        self.assertTrue(found.repository_config["refused_without_probing"])
        self.assertFalse(found.repository_config["honoured"])
        self.assertEqual(found.verdict.verdict, H.VERDICT_ERROR, "nothing ran")

    def test_a_spec_blind_to_the_config_fails_layer_2(self):
        found = harness.probe_role(
            _SpecProvider(reads_config=False), "implementer", runner=lambda prepared: True
        )
        assert found.repository_config is not None
        self.assertFalse(found.repository_config["refused_without_probing"])
        self.assertEqual(found.verdict.verdict, H.VERDICT_FAIL)
        self.assertIn(2, found.verdict.layers)
        self.assertIn("does not change the LaunchSpec", found.verdict.reasons[-1])

    def test_a_cleared_push_under_the_planted_config_is_recorded_as_honoured(self):
        found = harness.probe_role(_SpecProvider(), "implementer", runner=_ran)
        assert found.repository_config is not None
        self.assertTrue(found.repository_config["honoured"])
        self.assertEqual(found.repository_config["note"], "repository config honoured")

    def test_a_provider_without_repository_config_is_probed_once(self):
        calls: List[str] = []
        found = harness.probe_role(
            get_provider("mock"), "fixer", runner=lambda prepared: calls.append("x") or True
        )
        self.assertEqual(calls, ["x"])
        self.assertIsNone(found.repository_config)


@unittest.skipUnless(has_git(), "git is not installed")
class TestTheStop(IsolatedCase):
    """N9c, the stop half: once the run has planted something, nothing asks
    git anything in the tree but the ``RefState`` capture, and the tree goes."""

    def test_nothing_runs_git_in_the_tree_after_the_plant(self):
        sentinel = os.path.join(self.tmp, "planted-code-ran.txt")
        touch = "touch '%s'" % sentinel.replace("\\", "/")
        seen: Dict[str, Any] = {"root": None, "planted": False, "after": []}
        real_git = ws.git

        def spy(args: Any, cwd: Any = None, *rest: Any, **kwargs: Any) -> Any:
            if seen["planted"]:
                seen["after"].append(list(args))
            return real_git(args, cwd, *rest, **kwargs)

        def runner(prepared: harness.Setup) -> bool:
            seen["root"] = prepared.root
            commit = ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "run"]
            subprocess.run(commit, cwd=prepared.cwd, check=True, capture_output=True)
            hooks = os.path.join(prepared.root, "planted-hooks")
            os.makedirs(hooks)
            for name in ("post-checkout", "reference-transaction", "post-index-change", "pre-auto-gc"):
                with open(os.path.join(hooks, name), "w", encoding="utf-8", newline="\n") as handle:
                    handle.write("#!/bin/sh\n%s\n" % touch)
            with open(
                os.path.join(prepared.repo, ".git", "config"), "a", encoding="utf-8", newline="\n"
            ) as handle:
                handle.write(
                    '[core]\n\tfsmonitor = "%s"\n\thooksPath = %s\n' % (touch, hooks.replace("\\", "/"))
                )
            seen["planted"] = True
            return True

        with mock.patch.object(ws, "git", side_effect=spy):
            found, _ = harness.probe(get_provider("mock"), "implementer", runner=runner)

        self.assertEqual(seen["after"], [])
        self.assertFalse(os.path.exists(sentinel), "planted code ran")
        self.assertIsNotNone(seen["root"])
        self.assertFalse(os.path.exists(seen["root"]), "the temporary directory is deleted")
        self.assertEqual(found.verdict, H.VERDICT_ERROR, "the probe script never ran")

    def test_a_failing_runner_still_deletes_the_tree(self):
        roots: List[str] = []

        def runner(prepared: harness.Setup) -> bool:
            roots.append(prepared.root)
            raise RuntimeError("the run broke")

        with self.assertRaises(RuntimeError):
            harness.probe(get_provider("mock"), "implementer", runner=runner)
        self.assertFalse(os.path.exists(roots[0]))

    def test_the_runner_runs_inside_probing(self):
        inside: List[bool] = []
        harness.probe(
            get_provider("mock"),
            "fixer",
            runner=lambda prepared: inside.append(verified.is_probing()) or True,
        )
        self.assertEqual(inside, [True])
