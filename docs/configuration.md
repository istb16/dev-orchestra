# Configuration

[README](../README.md) | **English** | [日本語](ja/configuration.md)

- [Where the settings are](#where-the-settings-are)
- [Showing and changing them](#showing-and-changing-them)
- [Presets](#presets)
- [Roles and reviewers](#roles-and-reviewers)
- [Every key](#every-key)
- [What a project file may not set](#what-a-project-file-may-not-set)
- [Environment variables](#environment-variables)
- [Your own CLI](#your-own-cli)

Only one setting is required: the commands that run your tests. Without them
`start` refuses.

```yaml
version: 2
preset: standard
tests:
  commands:
    - [python, -m, pytest]
```

## Where the settings are

| File | Place |
| --- | --- |
| Global | `~/.config/dev-orchestra/config.yaml`, or `%APPDATA%\dev-orchestra\config.yaml` on Windows |
| Project | `.dev-orchestra.yaml` (or `.yml`, `.json`) at the top of the repository |

The project file is laid over the global one, key by key; a list replaces the
list below it. Write only what you want to differ: everything else follows the
preset, then the built-in defaults. A `null` leaves the value below it in
force, except `language.reply: null` and a model's `effort: null`, which undo it.

A file says `version: 2`, or no version at all. A file of 1.x is converted the first time 2.0
loads it ([Upgrading to 2.0](upgrading-to-2.0.md#your-configuration)).
An unknown key, or a value that is not allowed, makes `start` refuse and name it.

A task keeps the roles and test commands it was started with; a change to
those holds from the next `start`.

## Showing and changing them

```bash
dev-orchestra config show     # each setting in force, and where it comes from
dev-orchestra config set preset fast --note 'use the fast preset'
dev-orchestra config set tests.commands '[["npm", "test"]]' --note 'npm test, yes'
dev-orchestra config set language.reply ja --scope project --note 'Japanese here'
```

Or ask in the session: "run the tests with `npm test`". `config set` takes your
own words in `--note` and keeps them as the record of who asked. A list of lists
or a mapping is written as JSON. It refuses to rewrite a file that has comments,
unless you add `--drop-comments`. You can also edit the files by hand.

## Presets

`preset` is set in the global file only. Each is fitted to the CLIs you have
installed: with Claude Code alone, all seats go to Claude.

| | `fast` | `standard` (default) | `quality` |
| --- | --- | --- | --- |
| Design | Opus | Opus | Opus, effort `high` |
| Implementation, fixes | Sonnet | Opus | Opus, effort `high` |
| Check of a fix | Sonnet | Sonnet | Opus |
| Design review | only when the change is dangerous, or when you ask | yes | yes, with more reviewers to choose from |
| Codex reviewers, where installed | `sol`, effort `medium` or `low` | `sol`, effort `high` | `sol`, effort `high` |
| Findings asked of each reviewer | 4 | 6 | 10 |
| A last round over the whole change after the fixes | no | yes | yes |

## Roles and reviewers

```yaml
roles:
  implementer:
    provider: claude
    model:
      family: sonnet
      version: latest
      effort: high
reviewers_extra:
  - id: codex-performance
    provider: codex
    model:
      family: sol
      version: latest
      effort: medium
    role: performance
```

- **`roles.<role>`** seats one role: `provider` (`claude`, `codex`, `agy` or
  [your own](#your-own-cli)), `model` and `options`. The roles are `architect`,
  `questioner` (follows `architect` unless set), `implementer`, `fixer`,
  `fix_checker`, `judge_cast`, `approver`, and `design_reviewer`,
  `code_reviewer` and `sweep_reviewer`, each of which seats every reviewer of that stage
  on one model.
  A role a file sets any field of no longer follows the preset.
- **`model.family`** is a name the adapter resolves to the newest model: `opus`,
  `sonnet`, `haiku` or `fable` on Claude; `sol`, `astra` or
  `recommended-coding` on Codex. For one exact model give `version: pinned` and
  `id`. `effort` is `low`, `medium`, `high`, `xhigh` or `max`; without it the CLI
  decides.
- **`reviewers`** lists who can review code, and `review.design.reviewers` who
  can review a plan. They are the seats to choose from, not one run each: every
  task gets the perspectives it needs (`correctness`, `callers` and `tests` for
  code, more when the paths or the judge ask for them), and each is given to the
  entry that fits it best, the main one to another vendor than the author's.
- **`reviewers_extra`** and `review.design.reviewers_extra` add entries to the
  list instead of replacing it.
- An entry has an `id`, a `provider`, a `model`, a `role` (`general`,
  `security`, `test`, `architecture`, `performance` or a word of your own) and,
  if you like, `instructions`.
- **`options`** go to the adapter: `tools`, `permission_mode`, `output_format`,
  `idle_timeout` and `args` on Claude, `sandbox`, `approve` and `args` on Codex,
  `skip_permissions` and `args` on agy. A role that writes takes only those that
  keep it from pushing; `start` names one it refuses.

## Every key

**G** marks a key read from the global file only.

| Key | Default | What it does |
| --- | --- | --- |
| `version` | `2` | The schema of the file |
| `preset` **G** | `standard` | See [Presets](#presets) |
| `roles`, `reviewers`, `reviewers_extra` | the preset's | See [Roles and reviewers](#roles-and-reviewers) |
| `tests.commands` **G** | none, **required** | What `test` runs: a list of commands, each a list of words, run in order without a shell |
| `tests.guard` **G** | `true` | Runs them with tokens and git's credentials taken out of the environment. `false` gives them all of it |
| `tests.repositories` **G** | `{}` | `commands` and `guard` for one repository, by the absolute path of its checkout |
| `gates.level` **G** | `C` | Who decides. `A`: you approve the plan and its reviewers, and confirm the triage before a fix. `B`: you approve every plan. `C`: a small, safe plan may be approved by a model (`approver`). Accepting the result, and every push, is yours at every level |
| `budget.issue_usd` **G** | `21` | What one issue may cost, in USD. Seats are chosen to stay within 70% of it; nothing is stopped for its cost |
| `design.ask_questions` | `false` | Questions to you before the plan: `auto` when something is worth asking, `true` always, `grill` one at a time, following up |
| `design.max_question_rounds` | `2` | Rounds of those questions |
| `review.design.enabled` | `true` | `false` skips the review of the plan unless the change is dangerous; you then approve the plan yourself |
| `review.design.max_iterations` | `2` | Rounds of design review |
| `review.design.reviewers`, `review.design.reviewers_extra` | the preset's | See [Roles and reviewers](#roles-and-reviewers) |
| `review.code.max_iterations` | `2` | Rounds of code review |
| `review.re_review_severities` | `[critical, high]` | Accepted findings that call for another round after the fix |
| `review.max_findings` | the preset's | How many findings each reviewer is asked for; `0` is no limit |
| `review.incremental_rounds` | `true` | A later round reads only the fix |
| `review.whole_change_recheck` | the preset's | One last round over the whole change before you accept |
| `review.parallel` | `true` | Runs the reviewers side by side |
| `review.exclude` | lock files, `dist/`, `vendor/`, … | Files whose contents are not sent to reviewers |
| `review.timeout_seconds` | `1800` | The longest one review run may take |
| `review.idle_timeout_seconds` | `300` | Ends a run that prints nothing for this long; a run that writes gets at least 1200 |
| `review.context.max_chars` | `400000` | A larger change is refused, not reviewed in part |
| `review.context.inline_chars` | `400000` | How much of it goes into the prompt itself |
| `review.context.surrounding` | `none` | `enclosing` also sends the Python function or class around each change |
| `review.context.surrounding_chars` | `15000` | How much that may add |
| `review.scope.max_chars` **G** | `30000` | How much code that uses the changed names is sent along |
| `review.scope.exclude` **G** | `[]` | Paths left out of that search |
| `optimization.high_risk_paths` | login, payment, secrets, … | Paths that make a change dangerous: it gets a security reviewer, and stronger models |
| `optimization.security_paths` | API, routes, requests, … | Paths that may add a security reviewer |
| `optimization.architecture_paths` | schemas, interfaces, … | Paths that may add an architecture reviewer |
| `optimization.extra_high_risk_paths`, `optimization.extra_security_paths`, `optimization.extra_architecture_paths` | `[]` | Add to those lists instead of replacing them |
| `implementation.max_parallel` | `2` | How many parts of a plan are built at once, up to 8 |
| `implementation.hub_paths` | `CHANGELOG*` | Files only the last, joining part of a plan may touch |
| `implementation.unit_tests` | `worktree` | `after_merge` tests once the parts are joined, not in each |
| `implementation.worktree_files` | `[]` | Files git ignores that each part's worktree needs a copy of |
| `run.timeout_seconds` | `architect` 1800, `implementer` 3600, `review_fixer` 1800 | The longest one run of that role may take |
| `budgets.architect`, `budgets.architect_questions`, `budgets.implementer`, `budgets.review_fixer`, `budgets.fix_check`, `budgets.test` | 3, 3, 5, 4, 3, 8 | How often each may run in one task |
| `budgets.cast_judge` **G**, `budgets.approver` **G** | 8, 3 | The same for the two judges |
| `budgets.total_delegated_runs` | `40` | All runs of one task together |
| `budgets.max_runtime_seconds` | `14400` | Their time together |
| `budgets.max_repeats_without_progress` | `2` | The same failure this often in a row ends the attempts |
| `budgets.session_idle_reset_seconds` | `21600` | A task left alone this long starts with fresh budgets |
| `instructions.architect`, `instructions.implementer`, `instructions.review_fixer`, `instructions.reviewers`, `instructions.design_reviewers` | none | Standing instructions for that role: text, or `{file: path}` inside the repository. For reviewers they can only add things to look at |
| `providers.fallback_allow` **G** | every vendor you have configured | Which vendors a failed run may be handed to, and so who may see your code |
| `providers.preflight` **G** | `true` | `start` checks each login first, for a few tokens |
| `fix.keep_rejected_content` **G** | `false` | Keeps a redacted copy of an edit a fix was not allowed to make |
| `language.reply` | none | The language you are answered in, such as `ja`. `hooks install` makes Claude Code hold to it |
| `language.rewrite` | `true` | `false` never asks for a reply to be written again in that language |
| `progress.wait_seconds` | `180` | How long `jobs wait` waits by default, 30 to 570 |
| `progress.quiet_notice_seconds` | `600` | Says a job may be stuck after this long without output; `0` never does |
| `workspace.dir` | `.ai` | Where the records go. A project file may only name a place inside the repository |

In `run.timeout_seconds`, `budgets` and `instructions` the fixer is called
`review_fixer`.

## What a project file may not set

A project file can arrive with the branch you are about to review. So it is
not trusted with what runs on your machine, where your code is sent, or who
decides:

- `preset`, and every key marked **G** above, are ignored or refused there, and you are told;
- `workspace.dir` may not lead out of the repository;
- a role that only reads gets no raw `args` from it, and a role that writes gets
  no `args`, `permission_mode`, `tools`, `sandbox` or `approve`: the seat is refused;
- a reader that cannot be held to reading, such as agy, can be seated by the
  global file only;
- what it may set but makes looser, such as fewer review rounds, is said by
  `start`, `config show` and `doctor`.

## Environment variables

| Variable | What it does |
| --- | --- |
| `DEV_ORCHESTRA_HOME` | Another directory for the global file, your adapters and 2.0's own state |
| `DEV_ORCHESTRA_CONFIG` | Another global file |
| `DEV_ORCHESTRA_WORKFLOW` | The task the commands act on, as `--workflow` |
| `DEV_ORCHESTRA_SESSION` | The session a task belongs to, where the host gives no id |
| `DEV_ORCHESTRA_NO_USER_PROVIDERS` | `1` loads none of your adapters |

Run one task under one home: native Windows and WSL have one each, and a task
started under one is refused under the other.

## Your own CLI

Put a file such as `mycli.py` in `providers/` beside the global file. It is
loaded on every command, as trusted code, and survives an update.

It can seat the roles that read. The roles that write are refused: only the
adapters for Claude and Codex can keep a run from pushing. To take reviews, it
also needs a `read_only_enforcement()` whose `status` is `verified` or `partial`,
which says that the CLI holds a run to reading.

```python
"""Adapter for the ``mycli`` CLI. Verified against mycli 1.2.0."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from orchestra.providers.base import (
    READ_ONLY_MODES,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
)


class MyCliProvider(Provider):
    name = "mycli"  # what `provider:` takes in config.yaml; must not be agy, claude, codex or mock
    display_name = "My CLI"
    executable = "mycli"

    fallback_models = (ModelCandidate("", "default", "CLI default", "builtin-fallback"),)
    fallback_updated = "2026-09-24"
    option_keys = ("args",)  # the `options` keys a role may set; validate_options refuses any other

    def resolve_latest(self, family: str) -> ResolvedModel:
        if family in ("", "default"):
            return ResolvedModel(self.name, "default", "latest", None, "mycli default", "cli-default")
        raise ModelResolutionError(
            "mycli: %r is not something the installed CLI vouches for; "
            "pin it with model.version: pinned and model.id" % family
        )

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,  # what the run is launched as; every adapter takes it
    ) -> List[str]:
        # The prompt arrives on stdin; plan and review must be read-only.
        command = [self.executable, "run", "--cwd", cwd]
        if mode in READ_ONLY_MODES:
            command.append("--read-only")
        if resolved.argument:
            command += ["--model", resolved.argument]
        command += self.option_args(options)
        command += list(extra_args)
        return command


def build_provider(executable: Optional[str] = None) -> MyCliProvider:
    return MyCliProvider(executable)
```
