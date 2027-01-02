# dev-orchestra

[![CI](https://github.com/istb16/dev-orchestra/actions/workflows/ci.yml/badge.svg)](https://github.com/istb16/dev-orchestra/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/istb16/dev-orchestra)](https://github.com/istb16/dev-orchestra/releases)
[![License: MIT](https://img.shields.io/github/license/istb16/dev-orchestra)](LICENSE)

**English** | [日本語](README.ja.md)

> [!IMPORTANT]
> **This describes dev-orchestra 2.0, which is not released yet.** Until it is,
> the install commands below give you 1.x, from the default branch
> [`1.x`](https://github.com/istb16/dev-orchestra/tree/1.x): read the README there for it.
> To try 2.0 from a checkout of `main`, see
> [CONTRIBUTING](CONTRIBUTING.md#trying-20-during-development).

**Stop letting AI review its own code.**

Claude builds. Codex challenges. dev-orchestra coordinates.

- **Independent reviews** — different models check the same diff, blind to each other.
- **No API keys** — it drives the CLI logins you already have.
- **One sentence to start** — "Add rate limiting to the login endpoint."

Works with Claude Code, Codex and Antigravity. Claude Code alone is enough to start.

![Animated replay of a real run, recorded with 1.x. One request, "Add rate limiting to the login endpoint.", goes through design, design review, your approval, implementation, tests, four independent reviews from Claude and Codex, triage and fixes, ending in a final report: 37 tests passed, 12 findings, 5 accepted, 3 rejected, 4 duplicates](https://raw.githubusercontent.com/istb16/dev-orchestra/1.x/docs/images/demo.gif)

## Quick start

```bash
claude plugin marketplace add istb16/dev-orchestra
claude plugin install dev-orchestra@dev-orchestra
```

Open a new Claude Code session and ask in plain words:

> Implement issue #12 with dev-orchestra.

The first time, it asks how your tests are run and records the command: nothing
is called done before those tests pass. The seats follow the `standard` preset,
fitted to the CLIs you have installed; `fast` and `quality` are the other two
([Configuration](docs/configuration.md)). Coming from 1.x? Read
[Upgrading to 2.0](docs/upgrading-to-2.0.md).

An introduction, in Japanese: [what dev-orchestra does, how it differs from
codex-plugin-cc, and why it helps even with Claude Code alone](https://tk3.biz/blog/2026-10-13-dev-orchestra-introduction/).

## Why

A model reviewing its own work shares the assumptions that produced the bug.
Different models, each reading the same diff without seeing the others,
disagree in useful ways — and that is where the real bugs are. Their findings
are deduplicated and triaged before anything is fixed, so the fixer gets a
short list, not every opinion.

## How it works

The session you talk to is the conductor: it runs the commands, triages the
findings and brings you the decisions. Each stage is done by a role, a fresh
run of the CLI and model seated for it.

| Stage | Role in the config | What it does |
| --- | --- | --- |
| Design | `architect` | Investigates and writes the plan, read-only. Before it, `questioner` can ask you what the request leaves open |
| Design review | `design_reviewer` | Several reviewers read the plan, each from its own perspective, before any code is written |
| Approval | you, or `approver` | You approve the plan. For a small, safe one a model may do it in your place, unless you say otherwise (`gates.level`) |
| Implementation | `implementer` | Writes the code and its tests from the approved plan; independent parts can run side by side |
| Tests | none | Runs your test commands, as they were when the task started |
| Code review | `code_reviewer` | Several reviewers read the same frozen diff, read-only, blind to each other |
| Fix | `fixer`, `fix_checker` | Fixes only the accepted findings, in a worktree of its own; another seat then checks the fix |
| Acceptance | you | Your words end the task, and are recorded |

```mermaid
flowchart LR
    U[You] --> A[Architect<br/>read-only]
    A --> DR[Design review]
    DR --> G{Approval}
    G --> I[Implementer]
    I --> T[Tests]
    T --> S[[Frozen snapshot]]
    S --> R1[Reviewer 1]
    S --> R2[Reviewer 2]
    S --> R3[Reviewer N]
    R1 --> C[Consolidate + dedup]
    R2 --> C
    R3 --> C
    C --> TR[Triage]
    TR -->|accepted only| F[Fixer]
    F --> FC[Fix check] --> T
    TR -->|nothing left| ACC{You accept}
```

The plan's paths, and a cheap judge model, decide which reviewers a task needs;
a change to a dangerous path, such as login or payment code, always gets a
security reviewer. The seats are fitted to what one issue may cost
(`budget.issue_usd`).

It can also review commits you already have (`review range A..B`), your
uncommitted changes (`review changes`) or everything since the last tag
(`release sweep`), and run several dependent tasks as one Project
(experimental).

### What it guards

- A role that writes is kept from pushing. It runs in its CLI's own sandbox on Linux,
  macOS and WSL; on native Windows its shell runs your test commands and
  nothing else.
- A change outside what a run was allowed to touch stops everything until you
  have looked at it.
- The reviewers on Claude and Codex are held to reading by the CLI, not by the
  prompt.
- It is **not** a sandbox for your tests: `test` runs code a role wrote, as
  you, with your files and credentials within reach. And the approvals it
  records say who was asked; they are not proof.

## Requirements

- **Python 3.11+**, standard library only — `python3`, or `bin/dev-orchestra[.ps1]`, which finds it
- **git**
- **Claude Code or Codex, logged in**: [Claude Code](https://claude.com/claude-code) (`claude`) or the
  [Codex CLI](https://developers.openai.com/codex/cli) (`codex`). Both is better: the reviews then come from two vendors

| | Design | Reviews | Implementation, fixes |
| --- | --- | --- | --- |
| Claude Code | yes | yes | yes |
| Codex | yes | yes | on Linux, macOS and WSL; not on native Windows, where its sandbox lets a command reach the network |
| Antigravity CLI (`agy`) | with a warning: it has no read-only mode | no | no |

Linux, macOS and native Windows are CI-tested. Credentials are never requested,
stored or printed.

## Installation

Claude Code is in the [Quick start](#quick-start); inside a session it is
`/plugin marketplace add istb16/dev-orchestra`, then
`/plugin install dev-orchestra@dev-orchestra`.

**Codex:**

```bash
codex plugin marketplace add istb16/dev-orchestra
codex plugin add dev-orchestra@dev-orchestra
```

**Antigravity:** clone the repository, link it into the plugins folder, then
restart Antigravity.

```bash
git clone https://github.com/istb16/dev-orchestra.git
cd dev-orchestra
./install/install.sh --antigravity    # .\install\install.ps1 -Antigravity on Windows
```

A linked install loads whatever branch the checkout has, so look at an
untrusted branch with `--copy` or from a separate worktree. `install.sh` with
no option links the skill into `~/.claude/skills/`, and `--codex` adds a pointer
to it for Codex; `--project PATH` does either for one project.

Claude Code is the host 2.0 is developed for. In Codex and Antigravity the
commands must run outside the host's own sandbox, and the hooks that keep the
replies in your language work only in Claude Code.

## Learn more

`dev-orchestra doctor` checks the CLIs, the configuration, the hooks and the
records; `dev-orchestra status` says where a task is and what comes next. Every
command has `--help`, and a plugin install puts `dev-orchestra` on the `PATH`
of Claude Code's Bash tool only: in a terminal, run `bin/dev-orchestra`
(`bin/dev-orchestra.ps1` on Windows) from a checkout.

| Document | What it answers |
| --- | --- |
| [docs/configuration.md](docs/configuration.md) | Where the settings are, the presets, every key, what a project file may not set |
| [docs/upgrading-to-2.0.md](docs/upgrading-to-2.0.md) | What changed since 1.x, which commands replace which, what to do |
| [skills/dev-orchestra/SKILL.md](skills/dev-orchestra/SKILL.md) | Every command with its exit codes and the step after it, and the rules the conductor follows |
| [docs/v2/design.md](docs/v2/design.md) | Why 2.0 is built this way, and the security model |
| [1.x documentation](https://github.com/istb16/dev-orchestra/tree/1.x/references) | The reference of the 1.x line |

## Upgrading

```bash
claude plugin marketplace update dev-orchestra # Claude Code: refreshes the catalog only,
claude plugin update dev-orchestra             # so update the plugin too, then restart
codex plugin marketplace upgrade               # Codex: re-fetches the snapshot only,
codex plugin add dev-orchestra@dev-orchestra   # so add it again to install it
```

`claude plugin update` on its own answers "already at the latest version"
until the marketplace has been refreshed, and the refresh on its own leaves the
installed version as it was: run both.

A checkout install upgrades with `git pull`.
Antigravity: `git pull` in the checkout, then restart Antigravity. A copy
(`--copy`, `agy plugin install`, or `install.sh` under Git Bash, whose `ln -s`
copies) does not follow the checkout: run the same install command again after
`git pull`.
Configuration, artifacts and commands are compatible within a major version
([Compatibility](#compatibility)); `CHANGELOG.md` calls out anything that needs
action. From 1.x to 2.0, read [Upgrading to 2.0](docs/upgrading-to-2.0.md) first.

## Uninstalling

```bash
dev-orchestra hooks uninstall   # the reply-language hooks in your Claude Code settings, if any
claude plugin uninstall dev-orchestra
codex plugin remove dev-orchestra@dev-orchestra
```

Your configuration stays: delete `~/.config/dev-orchestra` (`%APPDATA%\dev-orchestra`
on Windows) to drop it with 2.0's own state, and `.ai/` in a project to drop its
artifacts. A checkout install has `install/uninstall.sh` (`.ps1` on Windows).
Antigravity: `./install/uninstall.sh --antigravity` (`-Antigravity` on Windows), then restart it.

## Compatibility

[Semantic versioning](https://semver.org/): a breaking change to anything listed
as covered is a major version, an addition is a minor version, a fix is a
patch. `CHANGELOG.md` ([Keep a Changelog](https://keepachangelog.com/)) calls
out anything that needs action. This is the promise of 2.x. What changed from
1.x is in [Upgrading to 2.0](docs/upgrading-to-2.0.md).

Covered:

- **The configuration schema** (`version: 2`): every key in
  [Configuration](docs/configuration.md) and the values it accepts. A key may be
  added; a key is not removed, renamed or given a new meaning or type, and a
  file that is valid stays valid. A default, or what a preset seats, may change
  in a minor version and is listed under Changed with the old and the new value.
- **The `dev-orchestra` commands, their flags and their exit codes**, as
  `--help` and the table in [SKILL.md](skills/dev-orchestra/SKILL.md) give them.
  One may be added; none is removed or changes meaning.
- **The environment variables** `DEV_ORCHESTRA_CONFIG`, `DEV_ORCHESTRA_HOME`,
  `DEV_ORCHESTRA_WORKFLOW`, `DEV_ORCHESTRA_SESSION` and
  `DEV_ORCHESTRA_NO_USER_PROVIDERS`.
- **The `--json` output of every command**: a key may be added; a key is not
  removed, renamed or given a new type. Sentences in it, such as those in
  `notes`, `warnings` and `problems`, are text and are not covered.
- **The records under `.ai/`**: what one 2.x version wrote in
  `.ai/workflows/<id>/`, a later one reads. They change by addition only. They
  are written by the commands alone: an edit by hand is found and reported.
- **What the built-in adapters do** (claude, codex, agy, mock): which roles
  each may take, the read-only enforcement, what a run records. The flags they
  pass to their CLIs are not.
- **What a user adapter relies on**: each `<name>.py` in
  `<config dir>/providers/` (in `$DEV_ORCHESTRA_HOME/providers/` when that is
  set) defines `build_provider(executable=None)` and returns a `Provider`. Its
  name matches `^[a-z0-9][a-z0-9._-]*$` and is not `base`; a built-in name is
  refused, the first file in sorted order wins, a load failure is reported by
  `doctor` and never fatal, and `DEV_ORCHESTRA_NO_USER_PROVIDERS` skips them
  all. Also the import path `orchestra.providers.base` with what the minimal
  adapter in [Your own CLI](docs/configuration.md#your-own-cli) takes from it,
  and the members that adapter defines or calls.
- **What the reply-language hooks do**: dev-orchestra adds them to your Claude
  Code user settings only when you run `hooks install`, changes only its own
  entries there, and removes them with `hooks uninstall`. They act only with
  `language.reply` set, only in a session that used dev-orchestra, and never in
  a run it delegated. They block a reply at most once, and print nothing on any
  error.
- **The minimum Python version and the supported platforms**: raising or
  dropping one is a major version.

Not covered, and may change in a minor version:

- **The rest of the `Provider` base class** and the types around it. Such a
  change is listed in `CHANGELOG.md` in an entry that begins **User adapters**.
- **The human-readable output** of every command. Read `--json` where a
  program needs it.
- **Which reviewers a task gets**, the cost estimates behind it, and when
  `design delegate` leaves a plan to you.
- **The maintenance scripts** in `scripts/` (`smoke_live.py` and the others)
  and the `verified/` records they write in the config directory.
- **The modules under `scripts/orchestra/`** as a Python API, apart from what a
  user adapter relies on above.
- **The wording of `skills/dev-orchestra/SKILL.md`** and of the prompts.
- **The internal state**: `repos/` and the `*.lock` files in the config
  directory, and under `.ai/` `jobs/<id>.stop`, `.ai/agy-prompt-*`, the
  `.tmp-*.part` files a write goes through and `.ai/.gitignore`.
- **`DEV_ORCHESTRA_MOCK_*`** and **`DEV_ORCHESTRA_TEST_*`**, which are test
  instruments, and **`DEV_ORCHESTRA_DELEGATED`**, which marks the processes
  dev-orchestra starts.
- **Projects, while experimental**: the `project` and `task` commands, their
  `--json` and the workspace's `projects/`.

## Contributing

Issues and pull requests welcome — see `CONTRIBUTING.md`, which also says how
to report a security problem. Adapter fixes for a CLI that changed its flags or
model names are the most valuable contribution.

## Documentation language

The skill is in English, which AI models read best. The README, the
configuration guide and the upgrade guide are in English and
[日本語](README.ja.md) ([docs/ja/](docs/ja/)); where they differ, the English is
authoritative.

## License

MIT — see `LICENSE`.
