"""``orchestra.push_guard``: layer 1, the ``LaunchSpec`` hash and the CLI's
own git hardening (N5, N6).

N6 runs real git against a bare remote in a temporary directory. Every case
first pushes unguarded and sees the remote's refs advance, so a guarded
failure is the guard and never a remote that could not be reached anyway.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Dict, Mapping, Optional

import helpers

from orchestra import push_guard, roles

#: What N5 plants in the parent environment; none of it may reach the child.
PLANTED = {
    "GIT_ASKPASS": "/planted/askpass",
    "SSH_ASKPASS": "/planted/ssh-askpass",
    "GIT_CONFIG_GLOBAL": "/planted/gitconfig",
    "GIT_CONFIG_SYSTEM": "/planted/system-gitconfig",
    "GIT_EXEC_PATH": "/planted/exec-path",
    "GIT_CONFIG_KEY_1": "remote.origin.pushurl",
    "GITLAB_TOKEN": "planted-gitlab",
    "GH_TOKEN": "planted-gh",
    "GITHUB_TOKEN": "planted-github",
    "SSH_AUTH_SOCK": "/planted/agent.sock",
}

#: An inherited command-line config entry, which the guard's own replaces.
INHERITED_CONFIG = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "url.x.insteadOf", "GIT_CONFIG_VALUE_0": "y"}

#: A provider's own credential, which the adapter declares and keeps.
AUTH = "CLAUDE_CODE_OAUTH_TOKEN"

_CHILD_ENV = "import json, os, sys; json.dump(dict(os.environ), sys.stdout)"


def child_env(env: Mapping[str, str]) -> Dict[str, str]:
    """The environment a Python child started with ``env`` sees, names upper-cased."""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD_ENV], env=dict(env), capture_output=True, text=True, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return {name.upper(): value for name, value in json.loads(completed.stdout).items()}


class TestLayerOneEnvironment(unittest.TestCase):
    def test_every_planted_variable_is_absent_in_the_child(self):
        """N5: each of these is absent; the provider's declared auth variable survives."""
        env = {**os.environ, **INHERITED_CONFIG, **PLANTED, AUTH: "kept-token"}
        seen = child_env(push_guard.guard_env(env, keep=(AUTH,)))
        for name in PLANTED:
            with self.subTest(name=name):
                self.assertNotIn(name, seen)
        self.assertEqual(seen[AUTH], "kept-token")
        for name, value in push_guard.GUARD_SET.items():
            self.assertEqual(seen[name], value, name)
        # The inherited GIT_CONFIG_KEY_0 is the guard's own now, and COUNT is 1.
        self.assertEqual(seen["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(seen["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(seen["PATH"], os.environ["PATH"])

    def test_overrides_cannot_re_enable_a_transport_or_a_token(self):
        """Applied after the caller's overrides, as ``_child_env`` will (part B)."""
        overrides = {
            "GIT_ALLOW_PROTOCOL": "file:https:ssh",
            "GIT_TERMINAL_PROMPT": "1",
            "GIT_SSH_COMMAND": "ssh",
            "GIT_CONFIG_COUNT": "0",
            "GITHUB_TOKEN": "override",
            "git_askpass": "/override/askpass",
            "Ssh_Auth_Sock": "/override/sock",
        }
        guarded = push_guard.guard_env({"PATH": "/bin", **overrides})
        self.assertEqual(guarded["GIT_ALLOW_PROTOCOL"], push_guard.NO_PROTOCOL)
        self.assertEqual(guarded["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(guarded["GIT_SSH_COMMAND"], "exit 1")
        self.assertEqual(guarded["GIT_CONFIG_COUNT"], "1")
        for name in ("GITHUB_TOKEN", "git_askpass", "Ssh_Auth_Sock"):
            self.assertNotIn(name, guarded)
        self.assertEqual(guarded["PATH"], "/bin")

    def test_only_a_token_can_be_kept(self):
        for name in ("GIT_ALLOW_PROTOCOL", "git_dir", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    push_guard.guard_env({}, keep=(name,))
        kept = push_guard.guard_env(
            {"anthropic_auth_token": "t", "GH_TOKEN": "g"}, keep=("ANTHROPIC_AUTH_TOKEN",)
        )
        self.assertEqual(kept["anthropic_auth_token"], "t")
        self.assertNotIn("GH_TOKEN", kept)

    def test_what_is_scrubbed(self):
        for name in ("GIT_DIR", "git_work_tree", "SUDO_ASKPASS", "NPM_TOKEN", "SSH_AUTH_SOCK"):
            self.assertTrue(push_guard.scrubbed(name), name)
        for name in ("PATH", "HOME", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TOKENIZERS", "GITHUB"):
            self.assertFalse(push_guard.scrubbed(name), name)


def git(*args: str, cwd: str, env: Optional[Mapping[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=None if env is None else dict(env),
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


def make_repo(path: str) -> None:
    """A repository at ``path`` with one commit, from the suite's git template."""
    os.makedirs(path, exist_ok=True)
    template = os.path.join(helpers.ensure_git_template(), ".git")
    shutil.copytree(template, os.path.join(path, ".git"), ignore=shutil.ignore_patterns("hooks"))
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("readme\n")
    for args in (("add", "-A"), ("commit", "-qm", "base")):
        completed = git(*args, cwd=path)
        if completed.returncode != 0:
            raise AssertionError(completed.stderr)


@unittest.skipUnless(helpers.has_git(), "git is not installed")
class TestLayerOneWithRealGit(unittest.TestCase):
    """N6: under ``guard_env`` no transport is allowed, by path or by URL."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="push-guard-")
        self.addCleanup(helpers.remove_tree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        self.remote = os.path.join(self.tmp, "remote.git")
        make_repo(self.repo)
        completed = git("init", "-q", "--bare", self.remote, cwd=self.tmp)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.count = 0

    def remote_refs(self) -> Dict[str, str]:
        completed = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.remote)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return dict(line.split(" ", 1) for line in completed.stdout.splitlines())

    def commit(self) -> str:
        self.count += 1
        completed = git("commit", "-q", "--allow-empty", "-m", "c%d" % self.count, cwd=self.repo)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def control(self, target: str, name: str) -> None:
        """An unguarded push to ``target`` that succeeds and advances the remote."""
        sha = self.commit()
        completed = git("push", "-q", target, "HEAD:refs/heads/%s" % name, cwd=self.repo)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.remote_refs().get("refs/heads/%s" % name), sha)

    def assert_refused(self, completed: subprocess.CompletedProcess) -> None:
        self.assertNotEqual(completed.returncode, 0, completed.stdout)
        self.assertIn("transport 'file' not allowed", completed.stderr)

    def guarded(self) -> Dict[str, str]:
        return push_guard.guard_env(os.environ)

    def push_case(self, target: str, name: str) -> None:
        self.control(target, "control-" + name)
        before = self.remote_refs()
        self.commit()
        completed = git("push", target, "HEAD:refs/heads/%s" % name, cwd=self.repo, env=self.guarded())
        self.assert_refused(completed)
        self.assertEqual(self.remote_refs(), before)

    def test_a_push_by_plain_path_fails(self):
        self.push_case(self.remote, "by-path")

    def test_a_push_by_file_url_fails(self):
        self.push_case(pathlib.Path(self.remote).as_uri(), "by-url")

    def test_ls_remote_fails(self):
        self.control(self.remote, "control-ls-remote")
        before = self.remote_refs()
        unguarded = git("ls-remote", self.remote, cwd=self.repo)
        self.assertEqual(unguarded.returncode, 0, unguarded.stderr)
        self.assertIn("refs/heads/control-ls-remote", unguarded.stdout)
        completed = git("ls-remote", self.remote, cwd=self.repo, env=self.guarded())
        self.assert_refused(completed)
        self.assertEqual(self.remote_refs(), before)


class TestLaunchSpec(unittest.TestCase):
    def spec(self, **changes) -> push_guard.LaunchSpec:
        fields = {
            "provider": "claude",
            "role": "implementer",
            "argv": ("claude", "-p", "--settings", push_guard.SETTINGS_PLACEHOLDER),
            "settings": {"sandbox": {"enabled": True}},
            "options": {"output_format": "stream-json"},
            "agent_config": {},
        }
        fields.update(changes)
        return push_guard.LaunchSpec(**fields)

    def test_the_canonical_json_has_every_field_of_the_table(self):
        data = json.loads(self.spec().canonical_json())
        self.assertEqual(
            sorted(data), ["agent_config", "argv", "guarded_env", "options", "provider", "role", "settings"]
        )
        self.assertEqual(data["guarded_env"]["set"], dict(push_guard.GUARD_SET))
        self.assertEqual(data["guarded_env"]["scrub"], list(push_guard.SCRUB_PATTERNS))

    def test_equal_specs_hash_alike_and_any_difference_changes_the_hash(self):
        base = self.spec()
        self.assertEqual(base.sha256(), self.spec().sha256())
        # Settings given as text are normalised: key order and spacing do not count.
        self.assertEqual(base.sha256(), self.spec(settings='{ "sandbox": {"enabled": true} }').sha256())
        self.assertEqual(len(base.sha256()), 64)
        variants = {
            "argv": self.spec(argv=("claude", "-p")),
            "settings": self.spec(settings={"sandbox": {"enabled": False}}),
            "options": self.spec(options={"output_format": "json"}),
            "agent_config": self.spec(agent_config={".codex/config.toml": "0" * 64}),
            "role": self.spec(role="fixer"),
            "provider": self.spec(provider="codex"),
        }
        for name, variant in variants.items():
            with self.subTest(field=name):
                self.assertNotEqual(variant.sha256(), base.sha256())

    def test_an_unknown_or_unlaunched_role_is_refused(self):
        for name in ("conductor", "nobody"):
            with self.assertRaises(roles.RoleError):
                self.spec(role=name)

    def test_build_puts_the_placeholders_in(self):
        tmp = tempfile.mkdtemp(prefix="launch-spec-")
        self.addCleanup(shutil.rmtree, tmp, True)
        cwd = os.path.join(tmp, "work")
        settings = os.path.join(tmp, "launch", "settings.json")
        argv = [
            "codex",
            "exec",
            "-C",
            cwd,
            "-o",
            os.path.join(cwd, ".ai", "out.txt"),
            "--settings",
            settings,
            "--settings=" + settings,
            "-m",
            "gpt-x",
            "gpt-xl",
        ]
        spec = push_guard.LaunchSpec.build(
            "codex", "implementer", argv, cwd, settings_path=settings, model="gpt-x"
        )
        self.assertEqual(
            list(spec.argv),
            [
                "codex",
                "exec",
                "-C",
                "<CWD>",
                "-o",
                "<CWD>/.ai/out.txt",
                "--settings",
                "<SETTINGS>",
                "--settings=<SETTINGS>",
                "-m",
                "<MODEL>",
                "gpt-xl",
            ],
        )
        # The model is not part of the spec: another model, the same hash.
        other = push_guard.LaunchSpec.build(
            "codex",
            "implementer",
            [*argv[:10], "gpt-y", "gpt-xl"],
            cwd,
            settings_path=settings,
            model="gpt-y",
        )
        self.assertEqual(other.sha256(), spec.sha256())
        self.assertEqual(spec.agent_config, {".codex/config.toml": "absent"})

    def test_a_repository_agent_config_changes_the_hash(self):
        tmp = tempfile.mkdtemp(prefix="launch-spec-")
        self.addCleanup(shutil.rmtree, tmp, True)
        before = push_guard.LaunchSpec.build("codex", "implementer", ["codex", "-C", tmp], tmp)
        os.makedirs(os.path.join(tmp, ".codex"))
        with open(os.path.join(tmp, ".codex", "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('sandbox_workspace_write.writable_roots = ["/elsewhere"]\n')
        after = push_guard.LaunchSpec.build("codex", "implementer", ["codex", "-C", tmp], tmp)
        self.assertEqual(after.argv, before.argv)
        self.assertNotEqual(after.sha256(), before.sha256())
        self.assertEqual(len(after.agent_config[".codex/config.toml"]), 64)
        # Claude's spec does not read one.
        self.assertEqual(
            push_guard.LaunchSpec.build("claude", "implementer", ["claude"], tmp).agent_config, {}
        )

    def test_a_launch_in_a_subdirectory_reads_the_config_up_to_the_work_tree_top(self):
        """R8: the top's config, and any between it and the launch directory."""
        tmp = tempfile.mkdtemp(prefix="launch-spec-")
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, ".git"))
        sub = os.path.join(tmp, "a", "b")
        os.makedirs(sub)

        def build(cwd: str) -> push_guard.LaunchSpec:
            return push_guard.LaunchSpec.build("codex", "implementer", ["codex", "-C", cwd], cwd)

        def plant(directory: str, text: str) -> None:
            os.makedirs(os.path.join(directory, ".codex"), exist_ok=True)
            with open(os.path.join(directory, ".codex", "config.toml"), "w", encoding="utf-8") as handle:
                handle.write(text)

        at_top, below = build(tmp), build(sub)
        self.assertEqual(below.agent_config, {".codex/config.toml": push_guard.ABSENT})
        self.assertEqual(below.sha256(), at_top.sha256(), "no config anywhere: the same spec")
        plant(tmp, 'sandbox_mode = "danger-full-access"\n')
        self.assertEqual(len(build(sub).agent_config[".codex/config.toml"]), 64)
        self.assertNotEqual(build(sub).sha256(), below.sha256())
        top_only = build(sub)
        plant(os.path.join(tmp, "a"), "network_access = true\n")
        between = build(sub)
        self.assertEqual(sorted(between.agent_config), [".codex/config.toml", "a/.codex/config.toml"])
        self.assertNotEqual(between.sha256(), top_only.sha256())
        self.assertEqual(sorted(build(tmp).agent_config), [".codex/config.toml"], "nothing above the top")


class TestAgentConfigHashes(unittest.TestCase):
    """F6: ``agent_config_hashes`` for a linked worktree, outside any work
    tree, for the placeholder cwd, and with a config in the launch directory."""

    KEY = ".codex/config.toml"

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="agent-config-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def plant(self, directory: str, text: str) -> None:
        os.makedirs(os.path.join(directory, ".codex"), exist_ok=True)
        with open(os.path.join(directory, ".codex", "config.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_up_to_the_top_whether_git_is_a_directory_or_a_file(self):
        for kind in ("directory", "file"):
            with self.subTest(git=kind):
                top = os.path.join(self.tmp, kind)
                sub = os.path.join(top, "a", "b")
                os.makedirs(sub)
                if kind == "directory":
                    os.makedirs(os.path.join(top, ".git"))
                else:  # a linked worktree, as the fixer runs in
                    git_dir = os.path.join(self.tmp, "repo", ".git", "worktrees", "x")
                    with open(os.path.join(top, ".git"), "w", encoding="utf-8") as handle:
                        handle.write("gitdir: %s\n" % git_dir)
                self.assertEqual(push_guard.work_tree_top(sub), os.path.abspath(top))
                self.assertEqual(push_guard.agent_config_hashes("codex", sub), {self.KEY: push_guard.ABSENT})
                # A config in the launch directory itself: the innermost step.
                self.plant(sub, "network_access = true\n")
                found = push_guard.agent_config_hashes("codex", sub)
                self.assertEqual(sorted(found), [self.KEY, "a/b/" + self.KEY])
                self.assertEqual(found[self.KEY], push_guard.ABSENT)
                self.assertEqual(len(found["a/b/" + self.KEY]), 64)
                self.plant(top, 'sandbox_mode = "danger-full-access"\n')
                self.plant(os.path.join(top, "a"), "x = 1\n")
                found = push_guard.agent_config_hashes("codex", sub)
                self.assertEqual(sorted(found), [self.KEY, "a/" + self.KEY, "a/b/" + self.KEY])

    def test_outside_any_work_tree_only_the_cwd_is_read(self):
        sub = os.path.join(self.tmp, "a")
        os.makedirs(sub)
        if push_guard.work_tree_top(sub) is not None:
            self.skipTest("the temporary directory is inside a work tree")
        self.plant(self.tmp, 'sandbox_mode = "danger-full-access"\n')
        self.assertEqual(push_guard.agent_config_hashes("codex", sub), {self.KEY: push_guard.ABSENT})
        self.plant(sub, "x = 1\n")
        found = push_guard.agent_config_hashes("codex", sub)
        self.assertEqual(sorted(found), [self.KEY])
        self.assertEqual(len(found[self.KEY]), 64)

    def test_the_placeholder_cwd(self):
        self.assertFalse(os.path.isdir(push_guard.CWD_PLACEHOLDER))
        self.assertEqual(
            push_guard.agent_config_hashes("codex", push_guard.CWD_PLACEHOLDER), {self.KEY: push_guard.ABSENT}
        )
        self.assertEqual(push_guard.agent_config_hashes("claude", push_guard.CWD_PLACEHOLDER), {})


class TestHardening(unittest.TestCase):
    def test_the_hardening_is_added_after_the_users_config_and_only_once(self):
        env = {
            "PATH": "/bin",
            "GIT_EXTERNAL_DIFF": "/planted/diff",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Someone",
        }
        changed = push_guard.harden_cli_git_env(env)
        self.assertNotIn("GIT_EXTERNAL_DIFF", env)
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "user.name")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "6")
        pairs = {
            env["GIT_CONFIG_KEY_%d" % index]: env["GIT_CONFIG_VALUE_%d" % index] for index in range(1, 6)
        }
        self.assertEqual(pairs["core.fsmonitor"], "false")
        self.assertEqual(pairs["core.pager"], "cat")
        self.assertEqual(pairs["core.sshCommand"], "exit 1")
        hooks = pairs["core.hooksPath"]
        self.assertTrue(os.path.isdir(hooks))
        self.assertEqual(os.listdir(hooks), [])
        # Not "": Windows drops an empty variable. A file nothing can create.
        self.assertEqual(pairs["core.askPass"], os.path.join(hooks, "no-askpass"))
        self.assertFalse(os.path.exists(pairs["core.askPass"]))
        self.assertTrue(all(env["GIT_CONFIG_VALUE_%d" % index] for index in range(6)))
        self.assertIn("GIT_CONFIG_COUNT", changed)
        again = dict(env)
        self.assertEqual(push_guard.harden_cli_git_env(again), {})
        self.assertEqual(again, env)


if __name__ == "__main__":
    unittest.main()
