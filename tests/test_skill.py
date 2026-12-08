"""The skill package itself: frontmatter, docs, installers, portability."""

from __future__ import annotations

import ast
import importlib
import os
import pkgutil
import re
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from helpers import (
    REPO_ROOT,
    SCRIPTS_DIR,
    USER_ADAPTER_SOURCE,
    IsolatedCase,
    is_link,
    make_dir_link,
    present,
    remove_link,
    user_adapter_source,
)

import orchestrator
from orchestrator import miniyaml
from orchestrator.providers import USER_MODULE_PREFIX

# Imported by name rather than with a plain `import`: it lives in scripts/,
# which only goes on sys.path when helpers is imported above. An import
# sorter would happily move a normal import statement ahead of that.
validate_skill = importlib.import_module("validate_skill")

# Assembled at run time so this file does not trip its own check.
_LOCAL_PATH_RE = re.compile(r"[Cc]:[\\/]" + "Use" + r"rs[\\/]|/ho" + r"me/[a-z]")


def _has_local_path(content):
    return bool(_LOCAL_PATH_RE.search(content))


def read(relative):
    with open(os.path.join(REPO_ROOT, relative), encoding="utf-8") as handle:
        return handle.read()


_UNWALKED = (".git", "__pycache__", ".ai", ".tmpcfg", ".venv")


def _walked_dirs(dirpath, dirnames):
    """The subdirectories a walk of the repository goes into.

    Not a link: that is a project install made in the checkout, which leads
    back into it -- a junction on Windows, which Python 3.11 walks into.
    """
    return [d for d in dirnames if d not in _UNWALKED and not is_link(os.path.join(dirpath, d))]


class TestValidator(IsolatedCase):
    def test_the_shipped_skill_validates(self):
        self.assertEqual(validate_skill.check(), [])

    def test_validator_rejects_missing_frontmatter(self):
        with self.assertRaises(ValueError):
            validate_skill.parse_frontmatter("# No frontmatter here\n")

    def test_validator_rejects_unterminated_frontmatter(self):
        with self.assertRaises(ValueError):
            validate_skill.parse_frontmatter("---\nname: x\n")


class TestSkillDocument(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.text = read(validate_skill.SKILL_PATH)
        self.front, self.body = validate_skill.parse_frontmatter(self.text)

    def test_frontmatter_fields(self):
        self.assertEqual(self.front["name"], "dev-orchestra")
        self.assertEqual(self.front["license"], "MIT")
        self.assertTrue(self.front["description"])

    def test_description_covers_the_intended_triggers(self):
        description = self.front["description"].lower()
        for phrase in ("implement", "investigate", "review", "orchestrat", "configur", "model"):
            self.assertIn(phrase, description)

    def test_description_scopes_out_casual_questions(self):
        self.assertIn("not for", self.front["description"].lower())

    def test_stays_under_the_size_budget(self):
        self.assertLess(len(self.text.splitlines()), validate_skill.MAX_SKILL_LINES)

    def test_stays_under_the_token_budget(self):
        """Lines are a poor proxy for cost -- a table row and a paragraph are
        one line each and price very differently -- so the real ceiling is in
        characters. This document is resident in every session."""
        self.assertLess(len(self.text), validate_skill.MAX_SKILL_CHARS)
        self.assertLess(validate_skill.MAX_SKILL_CHARS, 12_000)

    def test_the_pipeline_can_be_run_without_opening_a_reference(self):
        """The document was compressed by cutting words, not steps. A reader
        who has to open references/workflow.md to find the next command has
        not saved anything: that file costs more than this one."""
        for command in (
            "run architect",
            "run implementer",
            "review snapshot",
            "review run",
            "review run --design",
            "design approve",
            "review triage",
            "review triage --design",
            "review fix-brief",
            "run review_fixer",
            "review status",
            "budget consume",
            "progress record",
            "doctor",
            "config set",
            "reviewer add",
            "tokens show",
        ):
            self.assertIn(command, self.body, command)

    def test_unrelated_guidance_is_not_dropped_to_make_room(self):
        flat = " ".join(self.body.split())  # not tied to where the lines wrap
        for sentence in (
            "never echo tokens into `.ai/`, reports or logs",
            "one obvious line, config value, version bump",
            "Artifacts go in `.ai/`",
            "implementer + fixer",
            "never paper over it",
            "Read one only when needed.",
            "Two reviewers agreeing is evidence, not proof",
            "Always name what failed",
        ):
            self.assertIn(sentence, flat, sentence)

    def test_the_helper_invocation_is_spelled_out_once(self):
        """Commands are written bare to avoid repeating a 46-character prefix
        fourteen times, which only works if the expansion is stated."""
        self.assertIn('python "PLUGIN_ROOT/scripts/dev_orchestra.py" <command>', self.body)
        self.assertIn("Commands below are written bare", self.body)

    def test_the_review_invariants_survive_compression(self):
        """These are the rules that make a multi-model review worth running;
        they are also the easiest sentences to lose while shortening prose."""
        body = self.body.lower()
        for rule in (
            "no reviewer sees another",
            "never re-snapshot mid-round",
            "unparsed",
            "partial",
            "not reviewed in full",
            "triage before re-snapshotting",
            "read-only",
        ):
            self.assertIn(rule, body)

    def test_the_stage_order_is_still_stated_as_an_order(self):
        self.assertIn("their **order is not**", self.body)
        self.assertIn("Never review before tests, never", self.body)

    def test_states_the_non_negotiable_rules(self):
        body = self.body.lower()
        for rule in (
            "never hard-code a dated model id",
            "reviewers are read-only",
            "fix only triaged-accepted findings",
            "never print or store credentials",
            "approval is the user's",
            "failures *are* fatal",
            "talk to the user in their language",
        ):
            self.assertIn(rule, body)

    def test_the_language_rule_is_rule_11(self):
        """#244: after reading English plans, findings and CLI output, the
        orchestrator drifted into English. The rule belongs with the rules
        that do not bend, not in a paragraph it could be compressed out of."""
        start = self.body.index("## Rules that do not bend")
        rules = self.body[start : self.body.index("## References", start)]
        self.assertRegex(rules, r"(?m)^11\. \*\*Talk to the user")
        lowered = rules.lower()
        for phrase in (
            "not the one you just read",
            "that covers progress, questions, approvals, findings",
            "tool-call descriptions",
            "restate prose in full",
            "ids, severities, paths, commands",
            "agent prompts and `.ai/` stay english",
        ):
            self.assertIn(phrase, lowered, phrase)
        start = self.body.index("## 4. Final report")
        report = self.body[start : self.body.index("## Configuration", start)]
        self.assertIn("(rule 11)", report)
        self.assertIn("write them in the user's language", report)
        self.assertIn("tool lines go as they are", self.body)
        start = self.body.index("**Approval.**")
        approval = self.body[start : self.body.index("**Implement.**", start)]
        self.assertIn("plan's file", " ".join(approval.split()))

    def rules(self):
        """Rule number -> its text, with the line breaks taken out.

        Each rule opens with a bold lead, so a wrapped line that happens to
        start with a number is not taken for a rule of its own."""
        start = self.body.index("## Rules that do not bend")
        block = self.body[start : self.body.index("## References", start)]
        parts = re.split(r"(?m)^(\d+)\. (?=\*\*)", block)[1:]
        numbers = [int(n) for n in parts[::2]]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)), "rules are not numbered 1, 2, 3, ...")
        return {n: " ".join(text.split()) for n, text in zip(numbers, parts[1::2], strict=True)}

    def section(self, start, end):
        """The body from ``start`` up to ``end``, with the line breaks taken out."""
        begin = self.body.index(start)
        return " ".join(self.body[begin : self.body.index(end, begin)].split())

    def test_what_the_trim_moved_is_still_said_where_it_went(self):
        """#246 cut the document by a fifth by saying each thing once. These
        are the instructions that moved or were tightened, each checked in the
        section it now lives in, on text with its line breaks taken out so a
        re-wrap cannot break a pin."""
        sections = {
            ("| Design review |", "| Approval |"): (
                "`review fix-brief --design --output .ai/execution/design-fix-brief.md`",
                "--prompt-file <full> --resume-prompt-file <short>",
            ),
            ("| Test |", "| Reviews |"): ("then `state record test ok\\|failed`",),
            ("## 1. Classify", "## 2. The pipeline"): (
                "`review run --high-risk`",
                "security-sensitive paths",
            ),
            ("**Long stages.**", "**Questions.**"): (
                "with `--detach`",
                "wait with `jobs wait <id>",
                "`may be stuck`",
                "never a reason to cancel",
                "`progress.updates`",
                # Each setting keeps its own clause, so the stated rule is not
                # read as holding under all three.
                "big architect runs (`on`: all) with `--detach`",
                "the last tool lines (`off`: only a `may be stuck` note)",
                "A background `review run` (`on`: always background)",
            ),
            ("**Questions.**", "**Design.**"): ("(`auto`: only when it matters; say why)",),
            ("**Design.**", "**Approval.**"): (
                "still gets one revision (no re-review), made before you ask for approval",
            ),
            ("**Approval.**", "**Implement.**"): ("`references/workflow.md` (Approval)",),
            ("**Test.**", "**Reviews.**"): (
                "Record the outcome even if none ran this session",
                "`review run` refuses a tree recorded as failing",
            ),
            ("**Reviews.**", "**Triage.**"): (
                "Every reviewer judges the same frozen diff",
                "`--no-exclude` if the change turns on one",
            ),
            ("**Triage.**", "**Fix.**"): ("raw findings never reach the fixer",),
            ("**Re-test.**", "## 3. Delegation"): (
                "carries the accepted findings, so **triage before re-snapshotting**",
            ),
        }
        for (start, end), phrases in sections.items():
            text = self.section(start, end)
            for phrase in phrases:
                self.assertIn(phrase, text, "%s: %s" % (start, phrase))
        # Moved again to leave SKILL.md headroom: said once, in the reference.
        moved = {
            "references/workflow.md": (
                "Both are under `.ai/`, which ignores itself",
                "If they ask for changes, revise the plan (and re-review it if the design review is on)",
                "ask whether to approve over the findings",
                "**Skip** design for a typo, comment, string or formatting change; one obvious line, "
                "a config value, a version bump; usually a single-file change with clear intent and "
                "no contract change.",
                "a bug of unknown cause (investigate first)",
                "security-sensitive paths (auth, permissions, secrets, payments)",
            ),
            "references/reviews.md": (
                "A narrowed round carries those accepted findings to every reviewer.",
                "When a later round should judge the whole change rather than the fix",
                "snapshot with `--full`.",
            ),
        }
        for path, phrases in moved.items():
            reference = " ".join(read(path).split())
            for phrase in phrases:
                self.assertIn(phrase, reference, "%s: %s" % (path, phrase))
        rules = self.rules()
        self.assertEqual(sorted(rules), list(range(1, 12)))
        self.assertIn("no shared context", rules[3].lower())
        self.assertIn("no reviewer sees another", rules[3].lower())
        for phrase in ("Read, Grep, Glob", "no MCP", "`--restricted`", "not examined"):
            self.assertIn(phrase, rules[3], phrase)
        self.assertIn("`N successful, M failed`", rules[6])
        self.assertIn("all failing does", rules[6])
        for phrase in ("never on your own judgement", "never to unblock yourself", "exit 5"):
            self.assertIn(phrase, rules[10], phrase)
        # The relays, the approval question and the report lean on rule 11
        # rather than each saying which language to use.
        for phrase in ("progress", "questions", "approvals", "findings", "the report"):
            self.assertIn(phrase, rules[11], phrase)
        self.assertIn("(rule 11)", self.section("## 4. Final report", "## Configuration"))
        unparsed = next(line for line in self.body.splitlines() if "`unparsed`" in line)
        self.assertIn("**never** a clean review", unparsed)

    def test_what_the_trim_left_to_the_references_is_there(self):
        """SKILL.md now points at references/configuration.md for the
        configuration commands; the detail it dropped has to be found there."""
        self.assertIn("`references/configuration.md`", self.section("## Configuration", "## Rules"))
        reference = " ".join(read("references/configuration.md").split())
        for phrase in (
            "--scope project",
            "reviewer add",
            "config set --scope global implementer.options.permission_mode bypassPermissions",
            "run implementer --tier light",
            "An unknown tier is an error, never a fallback.",
        ):
            self.assertIn(phrase, reference, phrase)

    def test_says_what_holds_reviewers_to_reading(self):
        """Read-only is a claim about what the CLI enforces, and the one
        guarantee Codex does not have -- external side effects -- has to stay
        said."""
        body = self.body.lower()
        self.assertIn("enforced by the cli", body)
        self.assertIn("not examined", body)

    def test_documents_stage_selection_both_ways(self):
        self.assertIn("Skip", self.body)
        self.assertIn("**Run**", self.body)

    def test_every_referenced_document_exists(self):
        """A pointer that names a section, `references/x.md` (Name), needs that
        heading to be there too, or a rename strands it."""
        for path, section in re.findall(r"`(references/[a-z0-9_.-]+\.md)`(?: \(([^)]+)\))?", self.body):
            self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, path)), path)
            if section:
                headings = re.findall(r"(?m)^#{2,3} (.+?)\s*$", read(path))
                self.assertIn(section, headings, "%s (%s)" % (path, section))

    def test_no_dated_model_ids_in_the_skill(self):
        for candidate in validate_skill.SNAPSHOT_RE.findall(self.text):
            self.assertFalse(candidate.startswith(("claude-", "gpt-")), candidate)


class TestDocumentation(IsolatedCase):
    def test_readme_covers_every_required_section(self):
        readme = read("README.md")
        for heading in (
            "Quick start",
            "Why",
            "How it works",
            "Requirements",
            "Installation",
            "Learn more",
            "Upgrading",
            "Uninstalling",
            "Compatibility",
            "Contributing",
            "License",
        ):
            self.assertIn("\n## %s\n" % heading, readme, heading)

    def test_both_readmes_document_the_recommended_lineup(self):
        """The point of the tool is several models with different jobs."""
        for relative in ("README.md", "README.ja.md"):
            text = read(relative)
            for token in (
                "orchestrator",
                "architect",
                "implementer",
                "review_fixer",
                "dev-orchestra model list",
            ):
                self.assertIn(token, text, "%s: %s" % (relative, token))

    def test_stage_by_stage_use_is_one_link_from_both_readmes(self):
        """The READMEs point to the workflow, which shows each command."""
        for relative, workflow in (
            ("README.md", "references/workflow.md"),
            ("README.ja.md", "docs/ja/references/workflow.md"),
        ):
            self.assertIn("](%s)" % workflow, read(relative), relative)
            text = read(workflow)
            for command in (
                "dev-orchestra run architect",
                "dev-orchestra run implementer",
                "dev-orchestra review snapshot",
                "dev-orchestra run review_fixer",
            ):
                self.assertIn(command, text, "%s: %s" % (workflow, command))

    def test_bulk_input_is_one_link_from_both_readmes(self):
        """Issue #2: show how to hand a large corpus to one model first."""
        for relative, limits, words in (
            ("README.md", "references/limits.md", "bulk input"),
            ("README.ja.md", "docs/ja/references/limits.md", "大量の入力"),
        ):
            readme = read(relative)
            self.assertIn("](%s)" % limits, readme, relative)
            self.assertIn(words, readme, relative)
            text = read(limits)
            self.assertIn("dev-orchestra run orchestrator", text, limits)
            self.assertIn("--output .ai/analysis.md", text, limits)

    def test_readme_has_an_architecture_diagram(self):
        self.assertIn("```mermaid", read("README.md"))

    def test_example_config_parses_and_is_valid(self):
        from orchestrator import config as config_mod

        data = miniyaml.loads(read("examples/config.example.yaml"))
        self.assertEqual(config_mod.validate(data), [])

    def test_example_project_override_parses(self):
        data = miniyaml.loads(read("examples/project-override.example.yaml"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["reviewers"]), 3)

    def test_agent_manifest_parses_and_points_at_skill_md(self):
        data = miniyaml.loads(read("agents/openai.yaml"))
        self.assertEqual(data["name"], "dev-orchestra")
        self.assertEqual(data["instructions"]["file"], "../" + validate_skill.SKILL_PATH)

    def test_agent_manifest_is_checked_against_the_cli(self):
        """A stale ``agents/openai.yaml`` fails validation (#297)."""
        self.assertEqual(validate_skill.check_agent_manifest(), [])
        current = read(validate_skill.AGENT_MANIFEST)
        stale = (
            current.replace("    - agy\n", "")
            .replace("  - workflow remove\n", "")
            .replace("  - summary\n", "  - summary\n  - review fix\n")
            .replace("directory: .ai/workflows/<id>", "directory: .ai")
        )
        self.assertNotEqual(stale, current)
        original = validate_skill._read

        def reading(relative):
            return stale if relative == validate_skill.AGENT_MANIFEST else original(relative)

        with mock.patch.object(validate_skill, "_read", reading):
            problems = "\n".join(validate_skill.check_agent_manifest())
        self.assertIn("commands lack: workflow remove", problems)
        self.assertIn("what the CLI has not: review fix", problems)
        self.assertIn("optional_clis", problems)
        self.assertIn("artifacts.directory is '.ai'", problems)

    def test_changelog_documents_the_current_version(self):
        front, _ = validate_skill.parse_frontmatter(read(validate_skill.SKILL_PATH))
        self.assertIn(str(front["version"]), read("CHANGELOG.md"))

    def test_cli_reference_documents_every_top_level_command(self):
        from orchestrator import cli

        reference = read("references/cli.md")
        parser = cli.build_parser()
        actions = [action for action in parser._actions if hasattr(action, "choices") and action.choices]
        commands = [c for action in actions for c in present(action.choices)]
        for command in commands:
            self.assertIn(command, reference, command)


class TestPortability(IsolatedCase):
    def test_skill_md_is_not_duplicated_anywhere(self):
        """Installers must point at SKILL.md, never copy its content."""
        marker = "You are the **Orchestrator**"
        hits = []
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = _walked_dirs(dirpath, dirnames)
            for name in filenames:
                if not name.endswith((".md", ".yaml", ".yml", ".sh", ".ps1")):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8", errors="replace") as handle:
                    if marker in handle.read():
                        hits.append(os.path.relpath(path, REPO_ROOT))
        self.assertEqual(hits, [validate_skill.SKILL_PATH.replace("/", os.sep)])

    def test_installers_exist_for_both_hosts_and_platforms(self):
        for relative in (
            "install/install.sh",
            "install/install.ps1",
            "install/uninstall.sh",
            "install/uninstall.ps1",
            "bin/dev-orchestra",
            "bin/dev-orchestra.ps1",
        ):
            self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, relative)), relative)

    def test_posix_installer_handles_both_hosts(self):
        script = read("install/install.sh")
        self.assertIn("--codex", script)
        self.assertIn(".claude/skills", script)
        self.assertIn("BEGIN", script)  # idempotent marked block

    def test_installers_keep_a_project_install_out_of_the_host_repo(self):
        for relative in ("install/install.sh", "install/install.ps1"):
            self.assertIn("info/exclude", read(relative), relative)

    def test_every_script_has_the_antigravity_mode(self):
        """Either uninstaller has to undo either installer, so the names match."""
        flags = {".sh": ("--antigravity|--gemini",), ".ps1": ("[switch]$Antigravity", "[Alias('Gemini')]")}
        for relative in (
            "install/install.sh",
            "install/uninstall.sh",
            "install/install.ps1",
            "install/uninstall.ps1",
        ):
            script = read(relative)
            for token in (
                *flags[os.path.splitext(relative)[1]],
                ".gemini/config/plugins",
                ".agents/plugins",
                "# added by dev-orchestra install --antigravity",
                ".dev-orchestra-install",
                "Restart Antigravity",
            ):
                self.assertIn(token, script, "%s: %s" % (relative, token))

    def test_the_installers_refuse_what_the_validator_refuses(self):
        """The auto-load list is defined once in scripts/orchestrator/hosts.py and spelled
        out in both installers; a new entry goes in all three places."""
        from orchestrator import hosts

        self.assertIs(validate_skill.ANTIGRAVITY_AUTOLOAD, hosts.ANTIGRAVITY_AUTOLOAD)
        entries = hosts.ANTIGRAVITY_AUTOLOAD
        self.assertIn("for entry in %s; do" % " ".join(entries), read("install/install.sh"))
        self.assertIn('"$root"/agents/*.md', read("install/install.sh"))
        self.assertIn("@(%s)" % ", ".join("'%s'" % entry for entry in entries), read("install/install.ps1"))
        self.assertIn("-Filter '*.md'", read("install/install.ps1"))
        for relative in ("install/install.sh", "install/install.ps1"):
            self.assertIn(
                "Kept in step with ANTIGRAVITY_AUTOLOAD in scripts/orchestrator/hosts.py",
                read(relative),
                relative,
            )

    def test_the_claude_exclude_line_is_written_after_the_install(self):
        """A failed link or copy must leave the project's exclude file alone."""
        script = read("install/install.ps1")
        start = script.index("function Install-ClaudeSkill")
        body = script[start : script.index("\nfunction ", start + 1)]
        call = body.index("Add-ProjectGitExclude")
        self.assertGreater(call, body.index("Copy-Payload -Destination $dest"))
        self.assertGreater(call, body.index("New-Item -ItemType SymbolicLink"))

        script = read("install/install.sh")
        start = script.index("install_claude() {")
        body = script[start : script.index("\n}\n", start)]
        self.assertGreater(
            body.index('exclude_marked "/.claude/skills/'), body.index('ln -s "$root" "$dest"')
        )

    def test_doctor_never_sees_the_real_home_in_a_test(self):
        from orchestrator import doctor

        home = doctor.user_home()
        self.assertTrue(os.path.abspath(home).startswith(os.path.abspath(self.tmp)), home)
        self.assertNotEqual(home, os.path.expanduser("~"))


class TestLinksInTheTree(IsolatedCase):
    """A project install made in the checkout puts a link to it inside it."""

    def setUp(self):
        super().setUp()
        self.link = ""

    def tearDown(self):
        # Before the temp tree goes, so that removing it cannot follow the link.
        if self.link and os.path.lexists(self.link):
            remove_link(self.link)
        super().tearDown()

    def make_tree(self):
        tree = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(tree, "real"))
        self.link = os.path.join(tree, "loop")
        make_dir_link(self.link, tree)
        return tree, self.link

    def test_is_link_sees_the_link_and_not_the_directory(self):
        tree, link = self.make_tree()
        self.assertTrue(is_link(link))
        self.assertFalse(is_link(os.path.join(tree, "real")))

    def test_the_walks_do_not_follow_it(self):
        tree, _ = self.make_tree()
        seen = []
        for dirpath, dirnames, _ in os.walk(tree):
            dirnames[:] = _walked_dirs(dirpath, dirnames)
            seen.append(os.path.relpath(dirpath, tree))
        self.assertEqual(sorted(seen), [".", "real"])

    def test_entry_point_needs_no_third_party_packages(self):
        """The whole package must import with only the standard library."""
        code = (
            "import sys; sys.path.insert(0, %r);"
            "import orchestrator.cli, orchestrator.review, orchestrator.wizard,"
            "orchestrator.doctor, orchestrator.providers;"
            "print('ok')" % os.path.join(REPO_ROOT, "scripts")
        )
        result = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_gitignore_keeps_local_config_and_artifacts_out(self):
        ignore = read(".gitignore")
        for pattern in (".ai/", ".dev-orchestra.yaml", "__pycache__/"):
            self.assertIn(pattern, ignore)

    def test_repository_contains_no_absolute_local_paths(self):
        """Nothing machine-specific should be committable."""
        offenders = []
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            # `.venv` is the development environment CONTRIBUTING sets up: ignored by
            # git, and full of the machine it was made on.
            dirnames[:] = _walked_dirs(dirpath, dirnames)
            for name in filenames:
                if not name.endswith((".py", ".md", ".yaml", ".yml", ".sh", ".ps1", ".json")):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8", errors="replace") as handle:
                    content = handle.read()
                if _has_local_path(content):
                    offenders.append(os.path.relpath(path, REPO_ROOT))
        self.assertEqual(offenders, [])


ORCHESTRATOR_DIR = os.path.join(SCRIPTS_DIR, "orchestrator")

#: Modules that must import without loading the provider registry, whose
#: bootstrap runs the user's adapters.
_REGISTRY_FREE = (
    "activity",
    "atomic_file",
    "workspace",
    "optimization",
    "optimization_design",
    "review_common",
    "config",
    "config_common",
    "config_paths",
    "config_keys",
    "config_reviewers",
    "config_seats",
    "config_validation",
    "execution",
    "execution_common",
    "execution_drain",
    "execution_launch",
    "execution_tree",
    "presets",
    "verified",
    "context",
    "review_snapshot",
    "review_plan",
    "plan_text",
    "review_round_context",
    "review_coverage",
    "summary",
    "agent_registry",
)

#: Imports allowed inside a function, as ``(file, outermost function, module
#: as written)``. Each needs a reason comment.
_ALLOWED = {
    # Windows only.
    ("atomic_file.py", "_kernel32", "ctypes"),
    ("atomic_file.py", "_kernel32", "ctypes.wintypes"),
    ("atomic_file.py", "_rename_by_handle", "ctypes"),
    ("clocks.py", "_windows_awake_clock", "ctypes"),
    ("execution_tree.py", "pid_alive", "ctypes"),
    ("execution_tree.py", "process_started", "ctypes"),
    ("workspace.py", "_read_shared", "ctypes"),
    ("workspace.py", "_read_shared", "msvcrt"),
    ("worktrees.py", "_link", "_winapi"),
    # Plugin loading.
    ("providers/__init__.py", "_bootstrap", ".agy"),
    ("providers/__init__.py", "_bootstrap", ".claude"),
    ("providers/__init__.py", "_bootstrap", ".codex"),
    ("providers/__init__.py", "_bootstrap", ".mock"),
    # The registry and presets both need config complete before they load.
    ("config_paths.py", "user_providers_hint", ".providers"),
    ("config.py", "compose", ".presets"),
    ("config.py", "root", ".workspace"),
    ("config.py", "load", ".presets"),
    ("config.py", "without_project", ".presets"),
    ("config_validation.py", "validate", ".presets"),
    ("config_validation.py", "validate", ".providers"),
    ("config_validation.py", "_validate_role_options", ".providers"),
    ("config.py", "idle_timeout", ".providers"),
    # Initialisation order: the registry runs the user adapters.
    ("presets.py", "user_fit", ".providers"),
    ("presets.py", "_named_fit", ".providers"),
    ("presets.py", "installed_providers", ".providers"),
    ("presets.py", "suggestion_provider", ".providers"),
    # The policy loads the registry; summary must import without it.
    ("summary.py", "render_summary", ".config_policy"),
}


def _orchestrator_sources():
    """``(path relative to the package, parsed tree, lines)`` for every module."""
    for dirpath, dirnames, filenames in os.walk(ORCHESTRATOR_DIR):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            relative = os.path.relpath(path, ORCHESTRATOR_DIR).replace(os.sep, "/")
            yield relative, ast.parse(text, path), text.splitlines()


def _written(node):
    """The modules an import names, as written: ``from . import x`` names ``.x``."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix = "." * node.level
    if node.module:
        return [prefix + node.module]
    return [prefix + alias.name for alias in node.names]


def _local_imports(tree):
    """``(outermost function, import node)`` for each import inside a function."""
    found = []

    def visit(node, outer):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, outer or child.name)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                if outer:
                    found.append((outer, child))
            else:
                visit(child, outer)

    visit(tree, None)
    return found


def _has_reason(lines, lineno):
    """A comment on the import's line, or directly above it or above the run
    of imports it belongs to."""
    comment = lines[lineno - 1].partition("#")[2]
    if comment.strip():
        return True
    index = lineno - 2
    while index >= 0 and lines[index].strip().startswith(("import ", "from ")):
        index -= 1
    return index >= 0 and lines[index].strip().startswith("#")


def _import_problems(sources=None):
    """What breaks the rules for lazy and late imports, and every key seen.

    ``sources`` is what :func:`_orchestrator_sources` yields; the package by default.
    """
    problems = []
    seen = set()
    for relative, tree, lines in _orchestrator_sources() if sources is None else sources:
        for outer, node in _local_imports(tree):
            where = "%s:%d" % (relative, node.lineno)
            for module in _written(node):
                key = (relative, outer, module)
                seen.add(key)
                if key not in _ALLOWED:
                    problems.append("%s: %s imported inside %s" % (where, module, outer))
                elif not _has_reason(lines, node.lineno):
                    problems.append("%s: no reason given for importing %s here" % (where, module))
        for number, line in enumerate(lines, 1):
            if "noqa: E402" in line:
                problems.append("%s:%d: a late import" % (relative, number))
    return problems, seen


def _module_name(relative):
    """``providers/base.py`` -> ``orchestrator.providers.base``; a package is its ``__init__``."""
    parts = relative[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(["orchestrator", *parts])


def _is_type_checking(test):
    """``TYPE_CHECKING`` or ``typing.TYPE_CHECKING``."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _run_on_import(body):
    """The imports a module runs when it is imported: its top level and the
    ``if`` and ``try`` blocks there, not an ``if TYPE_CHECKING:`` block or a
    function."""
    found = []
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, ast.If):
            if not _is_type_checking(node.test):
                found.extend(_run_on_import(node.body))
            found.extend(_run_on_import(node.orelse))
        elif isinstance(node, ast.Try):
            handlers = [handler.body for handler in node.handlers]
            for block in (node.body, *handlers, node.orelse, node.finalbody):
                found.extend(_run_on_import(block))
    return found


def _imported_modules(importer, is_package, node, modules):
    """The package's modules an import statement in ``importer`` names."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if alias.name.split(".")[0] == "orchestrator"]
    if not node.level:
        name = node.module or ""
        return [name] if name.split(".")[0] == "orchestrator" else []
    base = importer if is_package else importer.rpartition(".")[0]
    for _ in range(node.level - 1):
        base = base.rpartition(".")[0]
    if node.module:
        return [base + "." + node.module]
    # ``from . import x`` names the module x when there is one, else the package.
    names = [base + "." + alias.name for alias in node.names]
    return [name if name in modules else base for name in names]


def _import_graph():
    """``{module: modules it imports when it is imported}`` over the package.

    Importing a submodule runs its package first, so an import also reaches
    each package above its target, other than the importer and those above it.
    """
    sources = []
    for relative, tree, _ in _orchestrator_sources():
        sources.append((_module_name(relative), relative.endswith("__init__.py"), tree))
    modules = {name for name, _, _ in sources}
    graph = {}
    for importer, is_package, tree in sources:
        parts = importer.split(".")
        own = {".".join(parts[:index]) for index in range(1, len(parts) + 1)}
        edges = set()
        for node in _run_on_import(tree.body):
            for target in _imported_modules(importer, is_package, node, modules):
                pieces = target.split(".")
                edges.update(".".join(pieces[:index]) for index in range(1, len(pieces) + 1))
        graph[importer] = sorted(edges - own)
    return graph


def _find_cycle(graph):
    """One cycle in ``graph`` as a path that ends where it starts, or None."""
    done = set()
    path = []

    def visit(node):
        path.append(node)
        for target in graph.get(node, ()):
            if target in path:
                return [*path[path.index(target) :], target]
            if target not in done:
                found = visit(target)
                if found:
                    return found
        path.pop()
        done.add(node)
        return None

    for node in sorted(graph):
        if node not in done:
            found = visit(node)
            if found:
                return found
    return None


def _python(code, env):
    return subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, env=env)


#: Run in a child for each module; prints whether the registry got loaded.
_IMPORT_ALONE = (
    "import sys; sys.path.insert(0, %r); import %s; print('orchestrator.providers' in sys.modules)"
)

_IMPORTED_ALONE = {}


def _imported_alone():
    """Each module imported first in a fresh interpreter with no user adapters,
    as ``{module: completed process}``. Run once and shared by the tests."""
    if not _IMPORTED_ALONE:
        names = [info.name for info in pkgutil.walk_packages(orchestrator.__path__, "orchestrator.")]
        env = {**os.environ, "DEV_ORCHESTRA_NO_USER_PROVIDERS": "1"}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = pool.map(lambda name: _python(_IMPORT_ALONE % (SCRIPTS_DIR, name), env), names)
            _IMPORTED_ALONE.update(zip(names, results, strict=True))
    return _IMPORTED_ALONE


_FUTURE = "from __future__ import annotations\n"

#: Modules a user adapter may import at its top level, each used once. Goes
#: after the ``__future__`` import, which has to stay the first statement.
_ADAPTER_IMPORTS = """
from orchestrator import config, optimization, presets, review_common

_USED = (config.KNOWN_ROLES, presets.DEFAULT, optimization.DEFAULT_LEVEL, review_common.SEVERITIES)
"""

#: Run in a child for each entry module, with user adapters enabled.
_LOAD_USER_ADAPTER = """\
import sys; sys.path.insert(0, %r)
import orchestrator.%s
from orchestrator import providers
assert "mycli" in providers.available_providers(), providers.user_provider_report()
assert not providers.user_provider_report()["errors"]
"""

#: Run in a child with user adapters enabled: ``summary`` imports without the registry.
_SUMMARY_ALONE = """\
import sys; sys.path.insert(0, %r)
import orchestrator.summary
assert "orchestrator.providers" not in sys.modules
assert not [name for name in sys.modules if name.startswith(%r)]
"""

#: Run in a child with user adapters enabled: ``presets`` imports without the
#: registry, and ``suggestion_provider`` reaches it only when asked about a user
#: adapter -- never for no candidate or a fitted one.
_PRESETS_ALONE = """\
import sys; sys.path.insert(0, %r)
from orchestrator import presets
assert "orchestrator.providers" not in sys.modules
assert presets.suggestion_provider(["claude"]) == "claude"
assert presets.suggestion_provider([]) is None
assert presets.suggestion_provider(["agy"]) is None
assert "orchestrator.providers" not in sys.modules
assert presets.suggestion_provider(["seated"]) == "seated"
assert "orchestrator.providers" in sys.modules
assert "orchestrator.config_policy" not in sys.modules
"""


class TestImportLayering(IsolatedCase):
    """Which module may import which, and when."""

    def test_every_module_imports_first(self):
        alone = _imported_alone()
        expected = ("orchestrator.summary", "orchestrator.optimization_report", "orchestrator.providers.agy")
        for name in expected:
            self.assertIn(name, alone)
        for name, result in alone.items():
            self.assertEqual(result.returncode, 0, "%s: %s" % (name, result.stderr))
            self.assertEqual(result.stderr, "", name)

    def test_the_registry_stays_unloaded(self):
        """Importing the registry runs the user's adapters; these must not."""
        alone = _imported_alone()
        for name in _REGISTRY_FREE:
            self.assertEqual(alone["orchestrator." + name].stdout.strip(), "False", name)

    def test_a_user_adapter_loads_on_every_entry_path(self):
        """The registry first loads while an entry module is half-built; an
        adapter importing the modules below it must still find them complete."""
        source = USER_ADAPTER_SOURCE.replace(_FUTURE, _FUTURE + _ADAPTER_IMPORTS, 1)
        self.assertIn("_USED", source)
        self.write_user_provider("layering", source)
        env = self.user_adapter_env()
        for entry in ("cli", "doctor", "wizard", "cli_config", "cli_run", "cli_review"):
            result = _python(_LOAD_USER_ADAPTER % (SCRIPTS_DIR, entry), env)
            self.assertEqual(result.returncode, 0, "%s: %s" % (entry, result.stderr))

    def user_adapter_env(self):
        """The environment of a child that loads the user adapters in the config home."""
        env = {key: value for key, value in os.environ.items() if key != "DEV_ORCHESTRA_NO_USER_PROVIDERS"}
        env["DEV_ORCHESTRA_HOME"] = self.config_home
        return env

    def test_summary_leaves_the_user_adapters_alone(self):
        self.write_user_provider("layering")
        result = _python(_SUMMARY_ALONE % (SCRIPTS_DIR, USER_MODULE_PREFIX), self.user_adapter_env())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_presets_reaches_the_policy_only_for_a_user_adapter(self):
        source = user_adapter_source("seated", 'preset_family = "big"', "verified")
        self.write_user_provider("seated", source)
        result = _python(_PRESETS_ALONE % SCRIPTS_DIR, self.user_adapter_env())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_cycle_at_module_level(self):
        graph = _import_graph()
        self.assertIn("orchestrator.providers.base", graph["orchestrator.providers"])
        cycle = _find_cycle(graph)
        self.assertIsNone(cycle, " -> ".join(cycle or ()))

    def test_lazy_and_late_imports_are_accounted_for(self):
        problems, seen = _import_problems()
        self.assertEqual(problems, [])
        self.assertEqual(sorted(_ALLOWED - seen), [], "listed, but no longer there")

    def test_moved_names_live_in_their_new_home(self):
        from orchestrator import (
            cli,
            cli_args,
            cli_common,
            cli_config,
            cli_review,
            cli_review_design,
            cli_review_round,
            cli_review_status,
            cli_run,
            cli_state,
            cli_workflow,
            config,
            config_paths,
            config_policy,
            config_reviewers,
            config_seats,
            execution,
            execution_drain,
            execution_launch,
            execution_tree,
            optimization_render,
            plan_text,
            providers,
            review,
            review_common,
            review_consolidation,
            review_coverage,
            review_fanout,
            review_plan,
            review_round_context,
            review_snapshot,
            round_progress,
            summary,
            wizard,
        )

        rendered = (
            "_revision_rows",
            "_counter_text",
            "_figure",
            "_usd",
            "_scorecard_counts",
            "_scorecard_spend",
            "_scorecard_per_accepted",
            "_scorecard_rates",
            "_scorecard_cost_row",
            "_scorecard_rows",
            "_paired_rows",
            "_panel_names",
            "_pair_exclusions",
            "_context_row",
            "_context_per_run_row",
            "_runs_row",
            "_tools_row",
        )
        progress = (
            "_ran_since_last_round",
            "reviewed_something",
            "approved_as_recorded",
            "_design_final_pass",
            "_code_final_pass",
            "design_final_pass_from",
            "code_final_pass_from",
        )
        homes = {
            cli_common: ("_ledger", "_refuse_if_exhausted", "_wrote_plan"),
            round_progress: progress,
            cli_run: ("_detached_argv",),
            optimization_render: rendered,
            cli_args: ("_bounded_int", "_seconds", "_add_json_flag", "_add_command_group"),
            cli_config: ("_add_scope_flag", "_add_no_hooks_flag", "_add_relevance_flag"),
            cli_state: ("_job_cursor", "_add_activity_flags"),
            cli_review: ("_add_design_flag",),
        }
        # cli.py builds the parser and holds main() only: a name it re-exported
        # would invite a test to patch it there, where nothing looks it up (#289).
        for home, names in homes.items():
            for name in names:
                self.assertFalse(hasattr(cli, name), name)
                self.assertEqual(getattr(home, name).__module__, home.__name__, name)
        # Constants carry no __module__, so only that their home holds them is checked.
        constants = (
            "_OPT_ROW",
            "_SCORECARD_OUTCOMES",
            "_SCORECARD_BIAS",
            "_SCORECARD_FLOORS",
            "_SCORECARD_PAIRS",
            "_SCORECARD_ALONE",
            "_SCORECARD_EFFORT",
            "_SCORECARD_TOTAL",
        )
        for name in constants:
            self.assertTrue(hasattr(optimization_render, name), name)
            self.assertFalse(hasattr(cli, name), name)
        self.assertTrue(hasattr(cli_workflow, "_REFUSAL_CAUSE"))
        self.assertFalse(hasattr(cli, "_REFUSAL_CAUSE"))
        for name in ("_REFUSAL_CAUSE", "_detached_argv", *rendered, *constants):
            self.assertFalse(hasattr(cli_state, name), name)
        self.assertEqual(review_common.accepted_findings.__module__, "orchestrator.review_common")
        self.assertIs(review.accepted_findings, review_common.accepted_findings)
        self.assertIs(wizard.render_summary, summary.render_summary)
        self.assertIs(cli_run.describe_spec, summary.describe_spec)
        for name in ("describe_spec", "merged"):
            self.assertFalse(hasattr(wizard, name), name)
        moved = {
            review_coverage: (
                "snapshot_reviewers",
                "coverage_state",
                "unverified_phrase",
                "coverage_headline",
                "coverage_advice",
            ),
            review_snapshot: ("snapshot_stamp", "current_snapshot_stamp"),
            review_plan: ("PlanToken", "PlanScan", "added_in_revision", "plan_tokens"),
            review_round_context: ("render_round_context", "carried_findings", "render_design_round_context"),
        }
        for home, names in moved.items():
            for name in names:
                self.assertIs(getattr(review, name), getattr(home, name), name)
                self.assertEqual(getattr(home, name).__module__, home.__name__, name)
        for name in (*moved[review_plan], *moved[review_round_context]):
            self.assertFalse(hasattr(review_snapshot, name), name)
        # Constants carry no __module__ either.
        for name in ("ADDED_HEADING_RE", "HEADING_RE", "NONE_ADDED_RE"):
            self.assertIs(getattr(review, name), getattr(review_plan, name), name)
        self.assertIs(review.FENCE_RE, plan_text.FENCE_RE)
        self.assertFalse(hasattr(cli, "_coverage_advice"))
        self.assertFalse(hasattr(cli_review, "_coverage_advice"))
        for name in progress:
            self.assertFalse(hasattr(cli_review, "_" + name), name)
        review_homes = {
            cli_review_status: (
                "cmd_review_status",
                "_status_payload",
                "_surrounding_status_lines",
                "_final_pass_advice",
            ),
            cli_review_round: (
                "_RoundContext",
                "_run_panel",
                "_ProgressEcho",
                "_consolidate_round",
                "_print_round",
            ),
            cli_review_design: ("_run_design_review", "_design_request_path"),
        }
        for home, names in review_homes.items():
            for name in names:
                self.assertEqual(getattr(home, name).__module__, home.__name__, name)
        # cli_review imports the round helpers it uses, and the status command
        # only to register it, but keeps none of the status or design-only ones.
        self.assertIs(cli_review.cmd_review_status, cli_review_status.cmd_review_status)
        for name in (*review_homes[cli_review_status][1:], "_design_request_path"):
            self.assertFalse(hasattr(cli_review, name), name)
        for name in ("_coverage_line", "snapshot_reviewers", "current_snapshot_stamp"):
            self.assertFalse(hasattr(review_consolidation, name), name)
        for name in ("_stamp", "_snapshot_sha"):
            self.assertFalse(hasattr(review_fanout, name), name)
        policy = (
            "RawArgs",
            "_string_args",
            "read_only_raw_args",
            "_tier_provider_path",
            "_project_refused",
            "_project_seat_refused",
            "_project_provider_seats",
            "project_provider_refusals",
            "reviewer_provider_refusals",
            "project_seat_refusal",
            "project_reviewer_refusal",
            "_seat_provider_path",
            "_all_refused",
            "_by_key",
            "project_raw_arg_refusals",
            "reviewer_raw_arg_refusals",
            "read_only_enforcement_warnings",
            "_enforcement_warned_seats",
            "reviewer_enforcement_warnings",
            "project_write_refusals",
            "read_only_arg_warnings",
        )
        for name in policy:
            self.assertEqual(getattr(config_policy, name).__module__, "orchestrator.config_policy", name)
            self.assertFalse(hasattr(config, name), name)
        # The seat walk is configuration shape, so it stays with ``merge_tier``.
        for name in ("merge_tier", "SeatRun", "role_seats", "reviewer_seats", "read_only_seats"):
            self.assertEqual(getattr(config_seats, name).__module__, "orchestrator.config_seats", name)
            self.assertIs(getattr(config, name), getattr(config_seats, name), name)
        self.assertEqual(config.WRITE_ROLES, ("implementer", "review_fixer"))
        # The warned-provider predicate reads only the registry.
        for name in ("warned_enforcement", "warned_provider"):
            self.assertEqual(getattr(providers, name).__module__, "orchestrator.providers", name)
            self.assertFalse(hasattr(config, name), name)
        self.assertFalse(hasattr(config_policy, "warned_provider"))
        self.assertEqual(config_reviewers.default_reviewer_family.__module__, "orchestrator.config_reviewers")
        self.assertIs(config.default_reviewer_family, config_reviewers.default_reviewer_family)
        self.assertFalse(hasattr(config_policy, "default_reviewer_family"))
        # The functions tests replace have one home, so one patch reaches every reader (#289).
        for name in ("on_windows", "real_location", "stored_elsewhere"):
            self.assertEqual(getattr(config_paths, name).__module__, "orchestrator.config_paths", name)
            self.assertFalse(hasattr(config, name), name)
        # execution keeps the run and looks up what it needs from the modules
        # below it at call time, so a patch on the home reaches it (#289).
        execution_homes = {
            execution_drain: ("_Drain",),
            execution_launch: (
                "spawn_kwargs",
                "_spawn_kwargs",
                "LaunchRefused",
                "launchable",
                "find_program",
                "search_path",
                "_is_absolute",
                "windows_launch",
                "_has_directory",
                "npm_shim_target",
                "batch_command_line",
                "_batch_quoted",
            ),
            execution_tree: (
                "_StopState",
                "end_children_on_sigterm",
                "_on_sigterm",
                "_honour_stop",
                "_stop_now",
                "_stop_group",
                "_note",
                "terminate_tree",
                "kill_tree",
                "_end_tree",
                "_tree_gone",
                "_reap",
                "_group_alive",
                "_group_running",
                "_group_ends",
                "pid_alive",
                "process_started",
            ),
        }
        for home, names in execution_homes.items():
            for name in names:
                self.assertEqual(getattr(home, name).__module__, home.__name__, name)
                self.assertFalse(hasattr(execution, name), name)
        # Constants carry no __module__, and ``_stop`` is an instance.
        for name in (
            "KILL_GRACE_SECONDS",
            "_STOP_GRACE_SECONDS",
            "_stop",
            "_LINE_QUEUE_SIZE",
            "BATCH_UNSAFE",
        ):
            self.assertFalse(hasattr(execution, name), name)
        # No longer re-exported: providers/base.py (find_program),
        # providers/agy.py (pid_alive) and cli_run.py (end_children_on_sigterm)
        # look them up on their home at call time, so a patch there reaches them.
        from orchestrator.providers import agy, base

        self.assertIs(base.execution_launch, execution_launch)
        self.assertIs(agy.execution_tree, execution_tree)
        self.assertIs(cli_run.execution_tree, execution_tree)
        self.assertFalse(hasattr(agy, "execution"))
        self.assertFalse(hasattr(cli_run, "execution"))

    def test_the_shared_execution_constants_have_one_definition(self):
        """``execution_common`` alone assigns ``IS_WINDOWS`` and ``_POLL_SECONDS``;
        every other module imports them by name, so each has a binding of its
        own, and a patch on one module reaches only the code in that module."""
        from orchestrator import (
            execution,
            execution_common,
            execution_drain,
            execution_launch,
            execution_tree,
        )

        shared = ("IS_WINDOWS", "_POLL_SECONDS")
        assigned = set()
        for relative, tree, _lines in _orchestrator_sources():
            for node in tree.body:
                targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in shared:
                        assigned.add((relative, target.id))
        self.assertEqual(assigned, {("execution_common.py", name) for name in shared})
        readers = {
            execution: shared,
            execution_drain: ("_POLL_SECONDS",),
            execution_launch: ("IS_WINDOWS",),
            execution_tree: shared,
        }
        for module, names in readers.items():
            for name in names:
                self.assertIs(getattr(module, name), getattr(execution_common, name), (module.__name__, name))
        self.assertFalse(hasattr(execution_drain, "IS_WINDOWS"))
        self.assertFalse(hasattr(execution_launch, "_POLL_SECONDS"))

    def test_pid_alive_and_find_program_patches_reach_their_own_callers(self):
        """providers/agy.py, jobs.py and ledger.py read ``execution_tree.pid_alive``
        and providers/base.py reads ``execution_launch.find_program``, so a
        patch on the home reaches every one of them."""
        from orchestrator import execution_launch, execution_tree, jobs
        from orchestrator.providers import agy, base

        directory = self.enterContext(tempfile.TemporaryDirectory())
        old = time.time() - agy.ORPHAN_MIN_AGE_SECONDS - 60

        def orphan(pid):
            path = os.path.join(directory, "%s%d-abc%s" % (agy.PROMPT_PREFIX, pid, agy.PROMPT_SUFFIX))
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("in use\n")
            os.utime(path, (old, old))
            return path

        # agy's orphan sweep sees execution_tree.pid_alive.
        kept = orphan(4242)
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: True):
            agy._remove_orphaned_prompt_files(directory)
        self.assertTrue(os.path.exists(kept))
        removed = orphan(4243)
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: False):
            agy._remove_orphaned_prompt_files(directory)
        self.assertFalse(os.path.exists(removed))

        # jobs sees the same binding.
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: False):
            self.assertFalse(jobs._worker_alive(4242, {}))
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: True):
            self.assertIsNone(jobs._worker_alive(4242, {}))

        # base.Provider.which sees execution_launch.find_program.
        with mock.patch.object(execution_launch, "find_program", lambda name: "/seen/" + name):
            self.assertEqual(base.Provider("some-cli").which(), "/seen/some-cli")


def _source(relative, text):
    """One entry shaped like what :func:`_orchestrator_sources` yields."""
    return relative, ast.parse(text), text.splitlines()


class TestImportCheckers(unittest.TestCase):
    """The helpers behind :class:`TestImportLayering`, on inputs with a known answer."""

    def test_an_unlisted_local_import_is_reported(self):
        text = "def helper():\n    # Lazy for speed.\n    import json\n"
        problems, seen = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, ["clocks.py:3: json imported inside helper"])
        self.assertEqual(seen, {("clocks.py", "helper", "json")})

    def test_a_listed_import_without_a_reason_is_reported(self):
        text = "def _windows_awake_clock():\n    import ctypes\n"
        problems, _ = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, ["clocks.py:2: no reason given for importing ctypes here"])

    def test_a_listed_import_with_a_reason_passes(self):
        text = "def _windows_awake_clock():\n    # Windows only.\n    import ctypes\n"
        problems, _ = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, [])

    def test_imports_under_a_module_level_if_run_on_import(self):
        text = (
            "import a\n"
            "if sys.platform == 'win32':\n"
            "    import b\n"
            "elif x:\n"
            "    import c\n"
            "else:\n"
            "    import d\n"
            "if TYPE_CHECKING:\n"
            "    import e\n"
            "else:\n"
            "    import f\n"
            "if typing.TYPE_CHECKING:\n"
            "    import g\n"
            "try:\n"
            "    import h\n"
            "except ImportError:\n"
            "    import i\n"
            "def later():\n"
            "    import j\n"
        )
        found = _run_on_import(ast.parse(text).body)
        self.assertEqual([name for node in found for name in _written(node)], list("abcdfhi"))

    def _resolve(self, importer, statement, modules, is_package=False):
        node = ast.parse(statement).body[0]
        return _imported_modules(importer, is_package, node, modules)

    def test_relative_imports_resolve(self):
        modules = {"orchestrator", "orchestrator.x", "orchestrator.y", "orchestrator.providers.x"}
        self.assertEqual(self._resolve("orchestrator.a", "from . import x", modules), ["orchestrator.x"])
        # A name rather than a module is the package itself.
        self.assertEqual(self._resolve("orchestrator.a", "from . import name", modules), ["orchestrator"])
        self.assertEqual(
            self._resolve("orchestrator.providers.base", "from .. import y", modules), ["orchestrator.y"]
        )
        self.assertEqual(self._resolve("orchestrator.a", "from .x import y", modules), ["orchestrator.x"])
        self.assertEqual(
            self._resolve("orchestrator.providers", "from .x import y", modules, is_package=True),
            ["orchestrator.providers.x"],
        )
        self.assertEqual(self._resolve("orchestrator.a", "import json", modules), [])

    def test_find_cycle(self):
        self.assertEqual(_find_cycle({"a": ["b"], "b": ["a"]}), ["a", "b", "a"])
        self.assertEqual(_find_cycle({"a": ["b"], "b": ["c"], "c": ["b"]}), ["b", "c", "b"])
        self.assertIsNone(_find_cycle({"a": ["b", "c"], "b": ["c"], "c": []}))


if __name__ == "__main__":
    unittest.main()
