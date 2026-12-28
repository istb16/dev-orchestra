# CLI reference

<!-- contents: start -->

**Contents**

- [config](#config)
- [model](#model)
- [reviewer](#reviewer)
- [doctor](#doctor)
- [hooks](#hooks)
- [run](#run)
  - [Revising the plan in the architect's own session (`--resume`)](#revising-the-plan-in-the-architects-own-session---resume)
- [review](#review)
- [design](#design)
- [status](#status)
- [jobs](#jobs)
- [units](#units)
- [budget](#budget)
- [tokens](#tokens)
- [optimization](#optimization)
  - [Architect revisions](#architect-revisions)
- [progress](#progress)
- [workflow](#workflow)
- [state / summary](#state--summary)
- [project](#project)
- [agent](#agent)
- [Environment variables](#environment-variables)
- [Troubleshooting](#troubleshooting)

<!-- contents: end -->

```
python scripts/dev_orchestra.py <command> [options]
bin/dev-orchestra <command> [options]           # POSIX wrapper
bin\dev-orchestra.ps1 <command> [options]       # Windows wrapper
```

Read `python` as `python3` where that is the only name the interpreter has.
The wrappers find it themselves: `python3` then `python` on POSIX, and
`python`, `py`, `python3` on Windows, where a `python3` on PATH is usually the
Microsoft Store alias rather than an interpreter.

Global options: `--cwd <dir>` (operate as if run from there),
`--workflow <id>` (the workflow these artifacts belong to; see below),
`--version`.

Exit codes: `0` success, `1` the operation ran but the outcome is negative
(invalid config, empty snapshot, every reviewer failed, role run failed), `2` a
usage or configuration error, `3` a budget is exhausted and the command refused
to run, `4` a `jobs wait` returned while the job was still running, `5` the
plan is not approved and `design.require_approval` asks for it, `6` a design question
is still open (or a question round is at its cap), `7` `units merge` left
conflicts to resolve, `8` no acceptance recorded (`workflow check-accepted`,
`project task accept`), a task waiting on a human decision (`project task
start`, `link`, `report`), or a decision command in an unattended run
(`project task confirm`, `accept`, `reject`, `send-back`, `hold`, `resume`),
`130` interrupted.

`--json` prints one JSON value on stdout instead of the text -- an object, or a
list for `reviewer list` and `jobs list` -- and is what a program should read
(README, "Compatibility"). What each command prints, key by key, is in
[json](json.md). These commands take it:
<!-- json-commands: start -->
`config show`, `config validate`, `config suggest-roles`, `model list`,
`reviewer list`, `doctor`, `hooks status`, `run`, `review snapshot`,
`review run`, `review consolidate`, `review show`, `review status`,
`design approve`, `design questions show`, `state show`, `jobs list`,
`jobs show`, `jobs wait`, `units status`, `units merge`, `budget show`,
`tokens show`, `optimization report`, `progress record`, `workflow list`,
`workflow show`, `workflow accept`, `workflow check-accepted`, `status`,
`summary`, `project init`, `project task new`, `project list`,
`project show`, `project task link`, `project task report`,
`project task start`, `project task confirm`, `project task accept`,
`project task reject`, `project task send-back`, `project task hold`,
`project task resume`, `agent list`, `agent show`.
<!-- json-commands: end -->
The others change something and report only whether it worked, which the exit
code says; read the result with the matching query command (`review show`
after `review triage`, `state show` after `state record`, `budget show` after
`budget consume`, `jobs show` after `jobs cancel`, `workflow show` after
`workflow use`).

## config

| Command | Description |
| --- | --- |
| `config show [--scope effective\|global\|project] [--json]` | Show the configuration. Default `effective` (merged); a scope shows that layer exactly as it is on disk, which is usually much shorter. The effective view names the preset in force after `Source:` (`Preset: quality (global; fitted to claude, codex)`) with a `note:` line for each thing that was refitted. A `Providers:` line says where each provider it refers to comes from (built-in, a user module's path, or no adapter). `--json`: [json](json.md#config-show). The summary shows each seat's high-risk model (`(opus when high-risk)`) and `relevance`, a `skip unneeded roles: on\|off  (optimization.skip_unneeded_roles)` line under the optimization level, and a `Design reviews` block: the design panel when the fit or a file sets one, else `(the code panel; when conditions ignored)`. A `Reply language: <tag>  (language.reply)` line follows, `not set` without one and with `(no rewrite: language.rewrite false)` after the tag when the Stop-hook check is off, then `Progress: auto, every 180s, stuck notice after 600s  (progress.*)`, with `no stuck notice` when `progress.quiet_notice_seconds` is 0. |
| `config path` | Print both layer locations. |
| `config setup [--scope global\|project] [--preset quality\|standard\|fast \| --defaults] [--language TAG] [--no-hooks] [--force]` | Setup wizard; for the global file its first question is the preset, and its last, just before saving, the reply language (a tag such as `ja`, asked again until it is one or blank; blank keeps what the file held, `none` clears it). `--language TAG` writes `language.reply` with `--preset` or `--defaults` and is the wizard's offered answer; a value that is not a tag exits 2 before anything is written. After saving, the reply-language hooks are added to or removed from Claude Code's user settings as for `config set language.reply`, judged by what this file held before and after; `--no-hooks` leaves them alone. `--preset` asks nothing: it writes `version` and `preset`, keeps what the file held apart from the keys a preset governs (a role keeps its `options` and `model_tiers` and is then not fitted), and prints the configuration that preset resolves to on this machine with its notes (see `references/configuration.md`, Presets). Only the global file can name a preset: with `--scope project` it is refused (exit 2) and nothing is written. `--defaults` overrides nothing, so the file holds only `version: 1` and runs under preset `standard`. `--force` prompts even without a TTY. |
| `config reset [--scope …] [--delete]` | Clear this layer's overrides (the file stays, holding only `version`, and the global file its `preset` too when it names a known one; an unknown name is cleared with a `note:`), then print the configuration that is left. `--delete` removes the file; the global layer then runs under `standard`. A reset that clears this file's `language.reply`, after which neither the global file nor this project's sets one, removes the reply-language hooks; a reset never installs them. |
| `config set <path> <value> [--scope …] [--raw] [--no-hooks]` | Set one value. Setting `language.reply` to a tag in a file that held none adds the reply-language hooks to Claude Code's user settings -- only where its settings directory exists, else a `note:` names `hooks install` -- and setting any tag repairs hooks that are installed but out of date. Changing a tag the file already held while the hooks are not installed leaves them out with a `note:` naming `hooks install`. A tag only another file sets, such as a project's, never installs them. Clearing it from the file so that neither the global file nor this project's sets one removes them, with a note that other projects whose file sets it lose the check; a project's `null` over a global tag does not. `--no-hooks` saves the value and leaves Claude Code alone; a delegated run never touches it. A settings file it cannot edit is a `warning:`: the value is saved and the exit status stays 0 (see [hooks](#hooks)). Paths support `a.b.c` and `reviewers[0].role`; an indexed edit copies the rest of the list from the layer below, and an index past the end exits 2. `preset` is written to the global file even when a project file exists; `--scope project` with it exits 2 and writes nothing. Setting a read-only seat's provider (`orchestrator.provider`, `architect.provider`, `<role>.model_tiers.<tier>.provider`, `reviewers[<n>].provider`, `review.design.reviewers[<n>].provider`) to `agy` in the project file exits 2 and writes nothing, naming the `--scope global` command instead; in the global file it is written and warned about. `design.require_approval`, and a `workspace.dir` outside the repository, go to the global file without `--scope`, as `preset` does; `--scope project` with either exits 2 and writes nothing. |
| `config suggest-roles [--write] [--json] [--provider P] [--model F]` | Propose path-scoped `database`, `frontend` and `backend` reviewers from the project's file names and the root `package.json`, with no model call. Prints each proposal's id, provider, family, `when.paths`, evidence, and how many listed files it matches (and how many of those `review.exclude` withholds), then every role not proposed with the reason. Inside a git repository only `git ls-files` is read; a failing or oversized listing exits 2. `--write` appends them to the `reviewers_extra` of the project file at the listing root and refuses (exit 2, nothing written) when the project file in force is elsewhere. `--json` prints one object ([json](json.md#config-suggest-roles)), with notes on stderr. See `references/configuration.md`, "Suggesting path-scoped reviewers". |
| `config validate [--json]` | Validate the effective configuration, the design panel and each seat's `high_risk_model` and `relevance` included. Exit 1 if invalid. A `Warnings:` section (`warnings` in `--json`) lists the raw arguments a read-only role's runs would refuse -- any `options.args` in the project file, and anything the adapter's allowlist does not take -- the read-only seats on `agy` that come from the project file, the `options.skip_permissions` or `options.args` an agy write role would take from the project file, one `<seat>: read-only is NOT enforced by agy -- ...` line per read-only seat on agy from the global file, the `design.require_approval` or outside `workspace.dir` the project file sets and that is ignored, and each review gate the project file makes looser than the configuration without it (see `references/configuration.md`, "What the project file may not loosen"), without changing the exit status. `config set` prints the same as `warning:` lines, less the looser gates. The warnings also name each key a file holds that nothing reads, such as a misspelt `reveiw` or `review.timout_seconds` (`<key> in the <global\|project> file: unknown key, ignored`, with the known key it resembles); provider `options`, tier names and `budgets` take keys of their own and are not checked. `config set` warns about such a key only when it is the one written, and `doctor` lists them as notes. |

```bash
dev-orchestra config set implementer.model.family opus
dev-orchestra config set review.code.max_iterations 3
dev-orchestra config set --scope project workspace.dir .agent-work
dev-orchestra config set --raw review.note "3 reviewers"
```

A saved file holds only what was set on it; everything else is resolved from
the layer below, so an improved default reaches it. `config reset --delete` can
uncover a second project file the deleted one was shadowing (`.dev-orchestra.yml`
beside `.dev-orchestra.yaml`, or one in a parent directory); `config reset`
leaves the file in place and goes on shadowing it.

## model

| Command | Description |
| --- | --- |
| `model list [--provider <name>] [--json]` | Models the installed CLIs advertise, with the discovery source for each (`cli-help`, `cli-catalog`, `cli-config`, `cli-default`, `builtin-fallback`). An adapter that raises is reported and the rest still listed, but the exit status is 1. For a CLI whose listed models are dated or versioned ids (agy, Codex), a `families to put in a config` section follows, one `family=<name> now <id>` line per family the adapter resolves on this machine; those are the names to store, as an id does not follow a newer model. Every `--json` entry has the same keys ([json](json.md#model-list)). |

## reviewer

| Command | Description |
| --- | --- |
| `reviewer list [--design] [--json]` | List the configured panel. Each seat shows `(opus when high-risk)` and `(relevance: always)` where it sets them. `--design` lists the design panel, first naming where it comes from: `(design panel: the preset's fit)`, `(design panel: the code panel; when conditions ignored)`, `(design panel: global file)` or `(design panel: project file)`. |
| `reviewer add --provider <p> [--model <family>] [--role <r>] [--id <id>] [--pin <model-id>] [--when always\|high-risk \| --when-paths GLOB [GLOB ...]] [--high-risk-model FAMILY] [--relevance security\|test\|architecture\|always] [--design] [--scope …]` | Add a reviewer. The id is generated (`codex-security`, `codex-security-2`, …) when omitted. `--when high-risk` makes it join the code review only on rounds judged high-risk; `--when-paths "*migrate*/*" "*.sql"` makes it join only when a changed path matches one of those patterns, written as a `when:` mapping with `paths` in block form (see `references/configuration.md`). Quote each pattern so the shell does not expand it. `always`, the default, writes no key. Giving `--when` and `--when-paths` together exits 2. `--high-risk-model` writes `high_risk_model` (`version: latest`), the model it runs on a high-risk round. `--relevance` names the role rule that may leave it out of a round with nothing for it -- a `security` seat is judged only with `--relevance security` -- or `always` for none; a rule on a `general` seat exits 2. `--design` adds it to the design panel: to the file's `review.design.reviewers` when it lists one, else to `review.design.reviewers_extra`, saying what the design panel still follows; `--when-paths` with `--design` exits 2. |
| `reviewer remove <id\|role\|position> [--design] [--scope …]` | Remove by id, by unique role, or by 1-based position. Refused (exit 2) when it would leave only conditional (`when: high-risk` or path-scoped) reviewers. `--design` removes from the design panel, copying the design panel in force into the file first when the seat is inherited (from the code panel, without `when`, with a note; from the preset's fit, with a note that in the global file records what it copied). In project scope that copy leaves out a seat on agy with a `not copied into` note, as the code panel's does, unless the global file lists the panel the seat came from. |
| `reviewer set <selector> [--provider] [--model] [--role] [--id] [--pin] [--when always\|high-risk \| --when-paths GLOB [GLOB ...]] [--high-risk-model FAMILY \| --clear-high-risk-model] [--relevance security\|test\|architecture\|always\|default] [--design] [--scope …]` | Change an existing reviewer. `--when always` removes the condition; `--when high-risk` and `--when-paths` each replace it whole, so `--when-paths` replaces the list rather than adding to it. Making the last reviewer that always runs conditional is refused (exit 2), and so is giving `--when` and `--when-paths` together. `--clear-high-risk-model` removes `high_risk_model`, and `--provider` to another CLI removes it too, with a note, whether or not `--model` is given; `--high-risk-model` beside it writes the new one instead. `--relevance default` removes `relevance`, so the seat follows its role's own rule. `--design` edits the design panel, as `remove --design` does. |

Without `--model`, `reviewer add` writes the CLI's default family (`opus` on
Claude, `default` on agy, `recommended-coding` otherwise), and `reviewer set
--provider <other>` without `--model` or `--pin` resets the family to the new
CLI's default, with a `note:` naming the old one. With `--provider agy`, both
exit 2 without writing in the project file, and in the global file print a
`warning:` line after writing: a reviewer on agy is not held to reading. With
any provider, `--scope project` copies the global panel into the project file
when it has none, agy reviewers included; after writing, each of those gets a
`warning: reviewer <id>: the reviewers list comes from the project config ...`
line, as `config set` prints it, since it is refused from then on.

`add`, `remove` and `set` edit the whole list in the file. When neither the
file they write nor one below it (the global file, under a project one) lists
`reviewers` yet, they start from the panel the preset gives this machine, copy
it into the file, and print one `note:` naming the reviewers they recorded:
from then on the panel is the file's and no longer follows the preset. `config
set reviewers[...]` does the same.

```bash
dev-orchestra reviewer add --provider codex --role security
dev-orchestra reviewer add --provider claude --role database --id db-review
dev-orchestra reviewer set 2 --role performance
dev-orchestra reviewer remove db-review
```

## doctor

| Command | Description |
| --- | --- |
| `doctor [--json] [--fast] [--strict]` | Diagnose CLIs, authentication presence, configuration, and whether each role's model resolves. `--fast` skips model discovery and the read-only enforcement probe. `--strict` exits 1 when problems are found. |

Never prints credential values -- only whether credentials appear to be present.

A `design.require_approval`, or a `workspace.dir` outside the repository, that
the project file sets is ignored and reported as a problem; a review gate the
project file makes looser than the configuration without it is a note, also
listed under `config.loosened` in `--json` (see `references/configuration.md`,
"What the project file may not loosen").

Each installed provider gets a `Read-only runs:` line saying how its `plan` and
`review` runs are held to reading: `enforced by <flags>` (verified), `enforced
by <flags>; <what is not covered>` (partial -- Codex, whose MCP servers were not
examined), `NOT ENFORCED (runs allowed, warned) -- <why>` (agy, which has no
read-only mode), `NOT ENFORCEABLE` (the CLI does not advertise the flags),
`UNVERIFIED` (its `--help` could not be read), `not reported by this adapter`,
or `not checked (--fast)`. agy's status is a constant, so its line is shown in
`--fast` mode and when the CLI is not installed as well. In `--json` it is
`providers.<name>.read_only_enforcement`, with `status` one of `verified`,
`partial`, `unenforced`, `unsupported`, `unverified`, `unspecified` and
`not-checked`. `NOT ENFORCEABLE` and `UNVERIFIED` are problems when a
read-only role (orchestrator, architect, a reviewer) uses that provider, since
its runs will be refused; each of a role's tiers is checked against the
provider it would run on, and reported as `<Role> (tier <name>)`. A read-only
seat on agy from the global file is a note instead -- `Reviewer agy-general:
read-only runs are NOT enforced by agy (allowed, warned) -- <why>` -- in both
modes and whether or not agy is installed, and its `--json` entry carries
`read_only: "unenforced"`; `--strict` still passes. The same seat from the
project file is a problem (the refusal `run` would give), so `--strict` fails.
The raw-argument warnings `config validate` prints are problems here as well,
under `config.warnings` in `--json`. `--fast` does not promise that no
`--help` is read: validating `options.permission_mode` reads one.

The Config block's `Reply language:` line is `language.reply` and what holds a
reply to it on each host: `not set (language.reply; replies follow the user's
language)`, or `<tag> (<layer>) -- Claude Code: <what>; Codex, Antigravity:
rule 11 only`, where `<what>` is `Stop-hook rewrite + reminder (hooks in
~/.claude/settings.json)`, `reminder only (hooks in …)` (`language.rewrite:
false`, or a tag whose script the check does not know), `hooks out of date
(<reasons>) -- run: dev-orchestra hooks install`, or `rule 11 only (<why>)`
when no hooks are installed, the settings file does not parse, or it sets
`disableAllHooks`. In `--json` it is `language`: `reply` (the tag, primary
subtag in lower case, or `null`), `rewrite`, `layer` (`project`, `global` or
`default`: the file that names `language.reply`, a project `null` included),
`check` (`script`, `words`, `latin` or `none`) and `hosts` -- `claude` is the
object `hooks status --json` prints, and `codex` and `agy` have `status:
not-enforced`. A `words` check (English, Spanish, French, German, Portuguese,
Italian) gets a note saying it tells those languages apart by their common
words only and passes a short reply; a `latin` check one saying it cannot
tell one Latin-script language from another; a `none` check one saying that
no reply is checked. Further notes, never problems: a language set while the
hooks are not installed or out of date (with the reasons and the fix
command), a settings file that does not parse (it was not touched),
`disableAllHooks`, and hooks installed with no language set (they stay
silent; `hooks uninstall` removes them). See
`references/architecture.md` ("Reply-language hooks").

A **Notes** block follows the problems when there is something worth knowing
that is not wrong; notes never count towards `--strict`, and in `--json` they
are `notes` (`[]` when there are none). One kind is the read-only seat on agy
described above. One names an
installed CLI version that has not been live-checked on this machine (see the
`Live check:` line below). The other: every `when:
high-risk` reviewer judged by the built-in `high_risk_paths` alone -- no list
of the repository's own, no `extra_high_risk_paths` -- is named in a single
note, because the defaults fit common names and can miss this repository's
sensitive paths, leaving the reviewer almost never running. A `high_risk_paths`
that is exactly the defaults, in any order, is not a list of the repository's
own; any other list is. A path-scoped reviewer is never named in it: its
patterns were chosen. A reviewer line in
**Roles** ends in `(when: high-risk)` or `(when: paths *migrate*/*, *.sql)` for
a conditional reviewer, and its `--json` entry carries `when` (`high-risk` or
`paths`) and `condition` (the same label as the line) whenever it is not
`always`, plus `paths`, the reviewer's patterns, for a path-scoped one. A
reviewer with a `high_risk_model` has that model resolved too -- a family that
does not resolve is a problem, as the seat's own model is -- and its entry
carries `high_risk_model` (`family`, and `status` and `resolved` once the seat
itself resolved); one with a `relevance` carries it. `design_reviewers` and
`design_panel_source` (`fit`, `code`, `global` or `project`) describe the
design panel: each seat the fit or a file wrote under `review.design` is
diagnosed as a reviewer is, as `Design reviewer <id>`, while a seat copied
from the code panel carries only its `id`, `role` and `origin`. The text
report adds a `Design:` line under Roles once the fit or a file sets a design
panel (`Design: 3 (the preset's fit)`). With
`optimization.skip_unneeded_roles` on, an `optimization.security_paths` or
`optimization.architecture_paths` that leaves no pattern in force (with its
`extra_` list) is a problem when a seat of either panel is judged by that rule:
the rule would then find nothing to keep its seat for.

When an Antigravity install location (`~/.gemini/config/plugins/dev-orchestra`,
or `.agents/plugins/dev-orchestra` in the repository `doctor` runs in) is this
checkout, whether through a link or junction or because the checkout itself
sits there, `doctor` reports as a problem any `hooks.json`, `mcp_config.json`,
`plugins.json`, `rules/` or `agents/*.md` at the checkout root, because
Antigravity loads them with the skill on its next start; an `agents/` it
cannot list is a problem too. A copy install has none of them. A checkout
registered through a `plugins.json` entry, or a copy staged by `agy plugin
install`, is not checked by `doctor` (see "Installing from a skill checkout" in
`references/workflow.md`). In `--json` it is `antigravity`, with `root`, `live`
(the install locations that are this checkout) and `autoload`.

Each provider block has a `Source:` line -- `built-in` or `user module <path>`.
The **User providers** block is always shown: the directory user adapters are
imported from (or that it is not present, or disabled by
`DEV_ORCHESTRA_NO_USER_PROVIDERS`), what was imported, and every file that
failed to load, which is also a problem. An adapter that loaded but still
defines `_resolve_latest`, renamed `resolve_latest` in 0.24.0, and no
`resolve_latest` gets a `Problem:` line naming its file and the rename, and is
a problem too: it cannot resolve a model. An adapter that raises while being
diagnosed gets `Installed: unknown (adapter failed)` and an `Adapter error:`
line instead of a traceback, and the roles using it show `adapter-error`. In
`--json`: `providers.<name>.origin`, `providers.<name>.adapter_error` and a
top-level `user_providers` ([json](json.md#doctor)). See `references/providers.md`.

A `Resume:` line follows, saying whether `run architect --resume` can continue
a session on that CLI: `verified for claude <version> on <date> (built-in)` or
`(record: <path>)`, `trusted for claude <version> as newer than <version>
(verified on <date>, built-in); not verified itself -- run python
scripts/smoke_live.py --provider claude` (or `record: <path>`), `UNVERIFIED --
<why>; --resume runs fresh until then`, `NOT SUPPORTED -- <why>`, `not reported
by this adapter`, or `not checked (--fast)`. In `--json` it is
`providers.<name>.resume_support` (`status` -- `verified`, `trusted`,
`unverified`, `unsupported` or `unspecified` -- `detail`, `version`, `source`,
`record`, `verified_at`, `newer_than`, `missing`). It is never a problem, the
trusted line included: a run that cannot resume runs fresh.

Beside it, every installed provider except the offline `mock` gets a `Live
check:` line saying whether `scripts/smoke_live.py` has run this CLI version on
this machine -- it is the only thing that runs the real CLIs, and a CLI update
is when their output or flags can drift from the adapter: `passed for
<version> on <date>` (with `, N skipped` when checks were skipped), `FAILED for
<version> on <date> (<check names>)`, `not run for <version> (last passed:
<old version> on <date>)`, `never run on this machine`, or what is wrong with
the record (for example that it is inside the workspace). The record is
`verified/<provider>-smoke.json` in the config directory, written by the
script; reading it is a file read, so `--fast` shows the line too. A version
not yet checked also gets a note: `<provider> <version> has not been
live-checked on this machine (last passed: <version>|never); run python
<path>/smoke_live.py --provider <provider> -- it spends a few real tokens`,
with the real path of the script. A version whose check failed gets the line
only -- whoever ran it has seen the failure -- and so does a record inside the
workspace, which the script would refuse to write. An installed CLI whose
version could not be read shows `version unavailable` and no note: there is no
version to look up. In `--json` it is `providers.<name>.live_check` (`status`
one of `passed`, `failed`, `absent`, `version-unavailable`; `entry`,
`last_passed`, `problem`). It is never a problem.

## hooks

The reply-language hooks in Claude Code's user settings
(`$CLAUDE_CONFIG_DIR/settings.json`, else `~/.claude/settings.json`; never a
project's). How they are written, what they run and when they act:
`references/architecture.md` ("Reply-language hooks").

| Command | Description |
| --- | --- |
| `hooks install [--dry-run]` | Write the relay and its record into `<config dir>/hooks/`, then merge one matcher group per event (`UserPromptSubmit`, `SessionStart` on `compact\|resume`, `Stop`) into the settings file, creating it when there is none. Prints the settings path, each entry added (`+ Stop: <python> -I <relay> stop`) or removed, and the backup of the previous file, then that Claude Code picks up hooks at session start. `<python>` is the Python running dev-orchestra, or, in a virtual environment, the one the environment was made from, which a line then says; when that one is not found the install is refused (exit 2). With no `language.reply` set it adds that the hooks stay silent until one is. Already installed: `already installed`, nothing written. A settings file that does not parse or has another shape, or one a Microsoft Store Python would write somewhere Claude Code does not read, is refused: exit 2, nothing written. `--dry-run` prints the same and writes nothing, neither the settings nor the relay. The `hooks` commands never move the relay's record to the running checkout, as other commands run inside Claude Code may (see `references/architecture.md`, Reply-language hooks); `install` itself records it. |
| `hooks uninstall [--dry-run]` | Remove dev-orchestra's entries, then any group, event list and `hooks` object left empty by that, and delete the relay and its record. Exit 2 on a refusal, as for `install`. |
| `hooks status [--json]` | Whether they are installed and current, and the fix command when they are stale or missing while a language is set. Exit 0. `--json`: the status, why it is stale, and the paths -- [json](json.md#hooks-status). |

What of this is promised: "Compatibility" in the README.

## run

| Command | Description |
| --- | --- |
| `run <role> [--prompt <text>\|--prompt-file <path>] [--tier <name>\|--no-auto-tier] [--mode plan\|implement\|review] [--output <path>] [--timeout <s>] [--idle-timeout <s>] [--resume --resume-prompt-file <path>] [--questions] [--unit <name>] [--detach] [--force] [--json] [--print-command] [--extra …]` | Run one configured role. `<role>` is `orchestrator`, `architect`, `implementer`, `review_fixer`, or a reviewer id. `--tier` picks one of that role's configured `model_tiers`; an unknown one is refused rather than run on the default model. Without it, `implementer` and `review_fixer` choose their `light` tier for small, low-risk work when they have one, and print why on a `note:` line ([workflow](workflow.md#implementation), `optimization.auto_tier`); `--no-auto-tier` runs the role's own model instead, as after a light run whose failure only the tests showed. The two together are refused (exit 2), as is `--no-auto-tier` on any role but `implementer` and `review_fixer`. Consumes an attempt from that stage's budget and refuses (exit 3) when it is spent, unless `--force`. `run implementer` refuses (exit 5) while a plan exists and is not approved -- in the parent and again in a detached worker, whose refusal lands in the job record whole; `--force` does not apply. The `run architect` that writes `.ai/plan.md` refuses (exit 6) while a design question is open, the same way, and so does `run implementer`, whatever the approval says. `--questions` asks the architect the design questions instead (below). `--unit` runs one work unit of the plan (below). |

The prompt may also be piped on stdin (`--prompt-file -` reads stdin
explicitly). Default modes: architect/orchestrator `plan`, implementer and
review_fixer `implement`, reviewers `review`. The orchestrator, the architect
and reviewers are read-only roles: `--mode implement` on one exits 2.
`--print-command` shows the exact CLI invocation without running it, an
argument holding spaces quoted; on agy the prompt file, which only a run
writes, appears as `.ai/agy-prompt-<pid>-<random>.md`. `--extra`
forwards every remaining argument to the provider CLI verbatim on an
`implement` run. On `plan` and `review` only `--add-dir <path>` gets through
(Claude) and nothing does (Codex); anything else exits 2 before an attempt is
spent, and so does any `options.args` a read-only role takes from the project
file. So does a `plan` or `review` run on an installed Claude CLI whose `--help`
does not list `--tools`, `--strict-mcp-config` and `--restricted`, or cannot be
read. A refusal names the flag, its position and where it came from, never its
value, and a detached worker's refusal is written to its job record.

A `plan` or `review` run on `agy`, which has no read-only mode, runs with a
`warning: <role>: read-only is NOT enforced by agy -- ...` line before it when
the seat comes from the global config, and is refused (exit 2, before the run
log is opened or the prompt read) when its provider comes from the project
file. The same holds for any adapter whose installed CLI reports `unenforced`
when the run asks it, including one whose report is not static and so is not
refused by the config commands. An `implement` run on agy is refused the same
way when the project file names `options.skip_permissions` or sets any
`options.args` for that role. Whatever the outcome, the adapter's run warnings
-- the actions agy denied, agy stdout lines that could not be read as JSON,
and the `agy: no answer: ...` warnings -- are printed as `warning: <role>: ...`
lines, and recorded as `warnings` in the run log's end event and the job
record; the enforcement warning is recorded there too, and printed only the
once, before the run. An `agy: no answer:` warning (no result in agy's output,
a status other than `SUCCESS`, an empty response, output that could not be
read) means the run failed, whatever agy exited with: `--output` is left as it
was, and any partial text agy streamed goes only to `<output>.rejected`. Stdout
lines of agy's that are not JSON are copied to the run's stderr, clipped and at
most 20; JSON lines never are.

A prompt that arrives empty is refused (exit 1) before anything is delegated,
so it costs no attempt: a `--prompt-file` that does not exist, one that is
there and empty, an explicit `--prompt ""`, and a pipe that carried nothing.
The message says which of those it was, and names the path as it was written
as well as where it was looked for. An unreadable `--prompt-file` used to read
as an empty prompt, which was delegated and answered by the provider CLI
complaining about its own stdin.

A prompt is read as UTF-8, whether from a `--prompt-file`, `--prompt-file -`
or a pipe, and a byte-order mark at its start is dropped. Stdin is not read in
the encoding Python gives it, which for a pipe on Windows is the ANSI code
page: cp932 on a Japanese Windows, where a UTF-8 prompt piped in used to be
delegated as mojibake. Piped bytes are read in that code page instead only
when they are mostly not UTF-8 and read cleanly in it (`type` of a file saved
as cp932); otherwise the prompt stays UTF-8, with each undecodable byte
replaced by U+FFFD, so one stray byte does not garble the rest. What never
reaches Python cannot be recovered: Windows PowerShell 5.1 encodes what it
pipes to a program with `$OutputEncoding`, ASCII by default, so non-ASCII text
is already `?` by then; set `$OutputEncoding = [Text.UTF8Encoding]::new($false)`
first, or use `--prompt-file <path>`.

`--timeout` is the total deadline. Without it, a role's run takes
`run.timeout_seconds.<role>` (3600 for the implementer, 1800 for the others) and
`run <reviewer-id>` takes `review.timeout_seconds` (1800), as `review run` does.
A run killed at its deadline says which of the two it hit and where it was set.
`config show` lists every deadline with the file that set it.
`--idle-timeout` is the *no output* deadline (`review.idle_timeout_seconds`
without it; for a run that may change files -- the implementer, the review
fixer, or `--mode implement` -- 1200s, or that setting if larger, since a
test suite it runs can be silent for longer; a role's `options.idle_timeout`
comes before both):
a wedged agent goes quiet while a slow one keeps producing, so this catches a
stall in minutes rather than at the total deadline. It applies to Claude only:
the Codex and agy adapters claim no progress stream (agy reports tool activity,
but is silent while its model thinks; see `references/providers.md`), and it is
ignored there rather than guessed at.
Both take a number of seconds above zero and at most 1,000,000,000,
`--timeout` a whole one; `0`, a negative, `nan`, `inf`, a larger number or a
word is a usage error (exit 2) before anything is spent, where `0` used to fall back to the configured deadline and a negative
one stalled the run at once. `review run` checks its own two the same way.

`--output` writes the run's stdout only when the run succeeded and printed
something; a stalled, timed-out or failed run leaves the existing file exactly
as it was and says so on stderr. The target is usually the file the run was
asked to revise, so overwriting it with a fragment destroys the input. Whatever
the refused run did print is kept beside the target as `<output>.rejected`,
named in the same message; a sidecar left by an earlier attempt is removed
rather than left to be read as this one's. A refused write exits 1 even when the
run itself succeeded: `--output` promises that the named file holds this run's
result, so a chained command must not read the stale one as if it were new. A
detached run says the same in its job record, where `jobs show` reports it — its
stderr goes nowhere. Without `--output` the stdout is printed whatever the
outcome, and the exit code is 1 on a failed run either way. It is also 1 when a
run that exited 0 printed nothing but whitespace: the same judgement `--output`
refuses a write on, because which of the two the caller used says nothing about
whether the run answered. That message names the role and quotes the start of
the raw stderr, which is where a CLI that refused the prompt says why.
The run's end event records the same judgement as `answered` (`true` only for
an `ok` run that printed something), so `status` can tell a revision or fix
from an exit 0 over silence.

With a `units_judge` role assigned, a `run architect` that answered, with
`--output` naming this workflow's plan (not `--questions`, not `--unit`), has
the plan judged and writes it before a detached job is marked `succeeded`, so
`jobs wait` never returns before the judged plan is on disk
([workflow](workflow.md#design)). One `note: units judge ...` line goes to
stderr, and `run --json` and the job's `detail` carry a `units_judge` summary.
The judge never changes the exit code. If writing the plan then fails, the run
exits 1 although the architect succeeded: the error names the plan and the
`<output>.rejected` file holding the plan it would have written (the judged
one), the job is `failed`, and its record and `run --json` carry
`output_written: false` with `output_target` and `rejected_file`, as for a
refused write, and `write_failed: true`, which a refused one does not have. Without the role the plan is written the same way, unjudged,
also before the job is finished.

`--detach` starts the run in its own process and returns a job id immediately,
so the call cannot block. See `jobs` below.

`--json` prints the outcome as one object, after the run, in the keys a
finished job record keeps it under and when it keeps them, plus `output` (the
model's answer, there instead of printed when there is no `--output`) and
`answered` (the judgement above): [json](json.md#run). The diagnostics still go to stderr, and the
exit code is the same as without `--json`. A run refused before it starts --
a bad argument or a read-only refusal (exit 2), a spent budget (exit 3), an
unapproved plan (exit 5) -- prints nothing on stdout: the exit code and
stderr say why. `--print-command` prints the command line as text, with or
without `--json`. With `--detach` it prints the job as started instead, as
before.

`--questions` (architect only) is the design questions round
(`references/workflow.md`): the architect's seat, model, mode and
`run.timeout_seconds.architect`, but its own budget (`budgets.architect_questions`),
and `architect_questions` as the stage of its run-log event, its job and `run
--json`'s `stage`, so it never becomes the session `--resume` continues. It is
refused (exit 2, before anything is spent) with `--resume`, with an `--output`
that resolves to the plan, and on any other role; past
`design.max_question_rounds` recorded architect rounds it exits 6 unless
`--force`, which also overrides a spent `budgets.architect_questions` (with a
`note:`). A detached worker is passed the flag, and checks the cap against
the `--force` its parent was given. The plan run's gate (exit 6) is checked
where `run implementer`'s approval is: after the prompts are read, before any
attempt is spent and before `--detach`; `--force` does not pass it. Under
`design.ask_questions: true` or `grill` it is also refused until an architect round is
recorded, except with `--resume`. A plan run whose prompt names neither
`decisions.md` nor a `## Decisions` section while answers are recorded prints a
`note:` and runs. With nobody watching (`design.require_approval: false`, or
`auto` under `CI` or `DEV_ORCHESTRA_UNATTENDED`) the plan run leaves the
open questions to the architect instead of refusing, but writes that only once
nothing else refuses it -- after the round check and once its attempt is
spent, before `--detach` starts the worker, which never does it again -- so a
run refused with exit 6 or 3 leaves them open. `run implementer` exits 6 while
a recorded question is open, whatever the approval says, at the same point as
its approval gate.

`--unit <name>` runs one work unit of the plan's `## Units`
(`references/workflow.md`, Implementation). On `run implementer` it is checked
after the approval and questions gates (exit 5 and 6 come first) and before an
attempt is spent, under the units lock: the plan's units must pass `units
check`, the unit must be neither running nor merged, every unit it depends on
must be merged, and fewer than `implementation.max_parallel` units may be
running, none of them in place; otherwise it exits 2. A plan changed while a
unit of an earlier plan is running or holds a worktree is refused the same
way, until those jobs are cancelled or `units clean` has run. A unit nothing
could run beside -- no unit is running, and every other unit not yet merged
depends on it -- runs in place, in your tree, and nothing else starts while it
runs; any other gets a git worktree of its own
([architecture](architecture.md#work-units-and-worktrees)), which is removed
when the run ends, whatever the outcome -- except when the unit's tree could
not be recorded: the unit is then `failed` and its worktree kept, with its
edits, until `units clean` removes it. The CLI puts a header in front of the
prompt: the unit's name, kind and files, its `### Unit: <name>` section, and
"run your checks" -- or, when an environment link could not be made, "do not
run checks; they run after the merge". When the run ends the unit's tree is
recorded and its diff saved as `execution/units/<name>.diff`: a unit that ran
in place and succeeded is `merged`, any other that succeeded waits for `units
merge`. A unit that waits for it, or is `conflicted`, is refused (exit 2)
until it is merged. A refused attempt (exit 3) removes the worktree. Only the first unit
of a pass spends an attempt, and a rerun ([configuration](configuration.md),
`budgets.implementer`); the run's end event records `unit` and
`attempt_spent`. `--print-command` names the unit's worktree as the directory
while it has one. On `run architect`, `--unit` designs one unit: plan mode in
your tree as ever, no worktree, its attempt spent once per design pass
(`budgets.architect`) for up to 8 units, and once more for each unit past
them; `units join` then makes one plan of the parts. On any other role, with
`--questions`, or with a name that is not `[a-z0-9][a-z0-9_-]*`, it exits 2.

### Revising the plan in the architect's own session (`--resume`)

`--resume` revises this workflow's plan by continuing the session of the last
architect run instead of starting a new one, so the architect does not read
the code and rebuild its context again. It takes two prompts:
`--prompt-file` (or `--prompt`, or stdin) is the full prompt a fresh run gets,
and `--resume-prompt-file` is the short one a continued session gets. Both are
read before anything is spent; which one is sent is decided afterwards.

It is refused (exit 2, before anything is spent, with a fixed message that
names no argument's value) unless all of these hold: the role is `architect`;
the effective mode is `plan` (`--mode implement` is refused as it always was,
and `--mode review --resume` too); `--resume-prompt-file` is given (and it is
refused without `--resume`), and is `-` only when the fresh prompt comes from
`--prompt` or a file, since stdin is read once; and `--output` is this workflow's plan
(`.ai/plan.md`, or the path it resolves to). The same checks run for
`--print-command`, in the parent of `--detach`, and again in the worker.

The session continued is the one the last architect event in this workflow
ended in, forked so the original is left as it was: on Claude the run adds only
`--resume=<id> --fork-session` to the read-only command (Codex forks with the
command in `references/providers.md`), and a raw `--resume`
in `--extra` or `options.args` is refused as any other raw argument is. It
runs fresh instead, with the full prompt, and says why on stderr (`note:
--resume requested, running fresh: <reason>`), when the first of these applies:

| Reason (recorded as `resume.reason`) | When |
| --- | --- |
| `the provider cannot resume a session` | the provider does not resume (Codex, a user adapter) |
| `the provider cannot resume a session (unsupported)` | its `--help` does not list `--resume` and `--fork-session` (Codex: `codex exec fork --help` does not list every flag the fork needs) |
| `the provider cannot resume a session (unverified)` | this CLI version has not been checked to keep a resumed session read-only (see below) |
| `the provider cannot resume a session (unspecified)` | an adapter that resumes but does not say whether that stays read-only |
| `no earlier architect run in this workflow` | nothing to continue |
| `the last architect run is not resumable: it did not succeed` | it failed, stalled or was rejected |
| `the last architect run is not resumable: it did not answer` | it exited 0 over silence |
| `the last architect run is not resumable: it has no session id` | a run log from before this existed |
| `the last architect run is not resumable: its session id is not a UUID` | the recorded id is not one |
| `the last architect run is not resumable: its recorded mode is not plan` | it was not a read-only plan run |
| `the last architect run is not resumable: its output is not this workflow's plan` | it answered something else |
| `the last architect run is not resumable: its recorded provider differs` | the architect's provider changed since |
| `the last architect run is older than design.resume.max_age_seconds` | default an hour |
| `the last architect run's context exceeds design.resume.max_context_tokens` | only when a cap is set |
| `the last architect run's context is unknown and design.resume.max_context_tokens is set` | a cap is set and the run recorded no `context_tokens` to hold against it |
| `the CLI rejected the session it was asked to resume` | the retry described below |

With `(unverified)` a second note gives the adapter's detail: the CLI version
and `python scripts/smoke_live.py --provider claude`. A CLI version is cleared
for resuming when it is in the table shipped with the adapter, or when that
script passed on this machine and recorded it (`references/providers.md`). A
version newer than one cleared that way, and of the same major version,
resumes too, on trust, unless this machine recorded a failure at or below it
that no later pass here has superseded; it runs resumed with a second note
after `note: resuming the last architect session`, the adapter's detail: which
version it is trusted as newer than, and that it has not been checked itself.
So right after the CLI is updated, `--resume` continues on trust until the
script is run on the new version; a version older than every cleared one, a
new major version, or one after a failure here, runs fresh (`(unverified)`),
and `doctor` says the same on its `Resume:` line.

If the CLI rejects the session because it no longer exists, that run is
recorded as a failed event (`resume.outcome: "rejected"`, its stderr not
copied) and the run is made once more, fresh, with the full prompt. An adapter
may refuse to start the continued run itself, and is handled the same way:
Codex refuses when it has no model to pass the fork, or when the session was
not started in this workspace; the refusal's reason follows `note: the CLI
rejected the session it was asked to resume` on stderr, and is not recorded
either. After a rejection by the CLI that second run is another attempt: it is
checked against the architect's budget and consumes one, and when none is left
it is not made (exit 3; `running fresh would spend an attempt`). After a
refusal by the adapter nothing ran, so the fresh run spends the attempt the
continued one took, and is made even when that was the last. `--force` applies as the user gave it, including in a
detached worker. Any other failure of a continued run -- a stall, a timeout, an
error -- is reported as it is today and not retried; the next `--resume` then
runs fresh (`it did not succeed`). A continued Codex run whose fork's rollout
does not confirm a read-only filesystem sandbox is such a failure: its answer
is not used.

Every `run` end event now records `session_id`, `context_tokens` (the context
the model last saw, when the CLI reports it), `cost_usd` and
`cache_read_tokens`; a `--resume` run also records `resume` (`requested`,
`mode` `resumed` or `fresh`, `resumed_from`, `reason`, `outcome`, and
`resume.trust: "newer"` on a run resumed on trust -- never a version), in its
in-flight entry too. A continued run's usage is labelled `architect:resumed`
in `tokens show` (a `--tier` label takes precedence). With `--detach` both
prompts are copied into the job, so an edit to either file after the command
returned does not reach the run, and the job record carries `force`,
`resume_prompt_file`, `session_id` and `resume`.

A continued Claude run's `cost_usd` (in the end event, the ledger and the
report) is that run's own cost. The CLI reports the whole resumed chain's
cost, so the parent session's figure is subtracted; that figure is kept on the
continued run's end event as `resume.session_cost_usd`, for the next revision
to subtract in turn. When the run's own cost cannot be worked out (the parent
recorded none, or the CLI's figure is below it) it is recorded as unknown
(`null`, so `tokens show` does not count it as priced), with `note: this
continued run's own cost is unknown; recorded without one` on stderr. A
rejected resume and a run that went fresh keep the cost the CLI reported.
Events recorded before this change keep the chain total they were given.

```bash
dev-orchestra run architect --prompt-file .ai/execution/design-request.md --output .ai/plan.md
dev-orchestra run architect --resume \
  --prompt-file .ai/execution/design-revise-request.md \
  --resume-prompt-file .ai/execution/design-resume-request.md \
  --output .ai/plan.md
dev-orchestra run implementer --print-command
echo "explain the failure" | dev-orchestra run orchestrator
```

## review

| Command | Description |
| --- | --- |
| `review snapshot [--base <rev>] [--no-untracked] [--no-exclude] [--full] [--surrounding none\|enclosing] [--json]` | Freeze the change under review. Exit 1 if empty. A change over `review.context.max_chars` is warned about and still written — taking a snapshot spends nothing, and the refusal belongs to the command that would. `--json` says the same thing in numbers: `change_chars`, `max_chars` and `over_context`. With `review.context.surrounding: enclosing` it also freezes the symbol enclosing every hunk into `review-surrounding.json`, from the tree the diff was taken from, and prints a `context:` line saying how many symbols and characters were frozen and how many files were not extracted, and why; the metadata gains a `surrounding` block. `--surrounding` overrides the setting for this snapshot only: **`enclosing` freezes the candidates for this snapshot even with the setting at `none`**, and without that freeze `review run --surrounding enclosing` is refused; `none` freezes nothing and removes an older frozen file. The setting itself is not changed. See `references/reviews.md` and [Measuring what surrounding context does](limits.md#measuring-what-surrounding-context-does). |
| `review run [--design] [--request <path>] [--iteration N] [--only <ids/roles>] [--sequential] [--context <text>] [--base <rev>] [--timeout <s>] [--idle-timeout <s>] [--force] [--surrounding none\|enclosing] [--high-risk] [--progress] [--json]` | Run every reviewer against the snapshot; write reports and the consolidated result. With no snapshot on disk one is taken first; `--base` takes it against that revision, and retakes one on disk that was taken against another base (with a `note:`), which starts the round count again as `review snapshot --base` does. One is kept when the commit `--base` names now is the commit it was taken against — the one `HEAD` was at, for a snapshot taken without a base — whatever name either used; `HEAD` after a commit, or a branch that has moved since, is another base under the same name. An incremental round narrows to the fix only on the same base by the same rule, and a round asking for no base is on the same base as one taken without one. Without `--base` the snapshot on disk is reviewed as it is. Exit 1 only if no reviewer came back `ok` — every reviewer failing, or a round whose change body was too large to inline and was handed over as a file, which is recorded as `partial` rather than clean. The round is derived from the snapshot unless `--iteration` is given, and a round past `review.code.max_iterations` is refused (exit 3) unless `--force` — past `review.code.max_iterations + 1` on a snapshot `review.whole_change_recheck` took (`recheck: true`) — the round that reached the limit still gets its fix and re-test; only the re-review is refused. A round refused by the optimization gate (tests recorded as failing) also exits 3, and is recorded as `refused` so `optimization report` can count it. So is a change body over `review.context.max_chars` (400,000): nothing is reviewed, the message names the size, the limit and the ways under it, and the round is recorded with `refused_by: "context"` — `--force` runs it anyway and records the round as `over_budget` everywhere it is reported. Whether the body goes into the prompt or over as a path is `review.context.inline_chars` (400,000, the same number by default), and each reviewer entry records the value that decided it. A round is refused the same way once `budgets.max_runtime_seconds` of delegated execution has been spent — a panel is the largest consumer of it — and the message names which budget it was. `--only` runs a subset but still consolidates every reviewer's current report, so nothing is lost — except the report of a conditional reviewer this round left out, which is not consolidated. Each conditional reviewer is added or left out with a `note:` naming why (a high-risk path or, for a path-scoped one, one of its own patterns, `--high-risk` for a `when: high-risk` one, its own open accepted finding on an incremental round, or `--only` naming it), and the decisions are in the event and in `--json` under `optimization.conditional`, with `optimization.declared`. A `test` or `architecture` reviewer the round has nothing for -- or a `security` one that opts in with `relevance: security` -- is left out the same way, at every level, with a `note: <id> (when: relevance) left out: <reason>; --only <id> to include it` and a `when: relevance` record (see `references/reviews.md`, "Roles a round does not need"). `--high-risk` declares the change high-risk: it adds the `when: high-risk` reviewers, keeps the panel whole and keeps every role, and never changes the level, the findings cap or the gate, so a declared round on a red tree is refused like any other; with `--design` it adds the design panel's `when: high-risk` seats and keeps every role. On a round with a high-risk hit or `--high-risk`, a seat with a `high_risk_model` runs it, with a `note: high-risk round (<why>): <id> runs <model> instead of <model>`, and its reviewer entry gains `model_slot: high-risk`. With `review.context.surrounding: enclosing` the frozen symbols are adopted within `review.context.surrounding_chars` and what the diff leaves under both limits, a `Surrounding context:` line says how many were adopted and how many left out and why, `--json` carries the round's `surrounding` record, and the size the limit measures is the diff plus the context adopted. `--surrounding none\|enclosing` overrides `review.context.surrounding` for this run only, to review one snapshot with and without the context (see [Measuring what surrounding context does](limits.md#measuring-what-surrounding-context-does)); the setting is not changed, and the line reads `(--surrounding enclosing for this run)` or `Surrounding context: none (--surrounding none for this run; review.context.surrounding unchanged)`. It is refused with exit 2 before anything is charged: with `--design`; on an incremental round (the re-review prompt carries the accepted findings of the moment it runs, so two runs on it would differ in more than the context); with `enclosing` when nothing would be adopted, whatever the reason (a snapshot not frozen with `review snapshot --surrounding enclosing`, no candidates, file delivery, no budget); and on a second run of the same snapshot -- across a `budget reset` too -- when a finding's triage or triage note was set since the last run built it (one carried in from an earlier round does not count). A rerun of the same snapshot stays in its round and registers no findings signature, so the pair does not read as a fix that changed nothing; the first run registers it as usual. A run after a lineage change, or one whose `--iteration` names another round, is no rerun and registers its signature. The run event and `--json` gain a `measurement` block (`surrounding`, full `snapshot` sha256, frozen `tree`, `head`, `base`, `workflow` directory, budget `epoch`, `rerun`, and `inputs`: `context_sha256`, `max_findings`, `inline_chars`, `max_chars`, `force`), and `consolidated.json` gains `measurement` with `triage_at_build` (each finding's `triage` and `triage_note` by key). Without the flag none of this is written. `--progress` echoes each reviewer's tool uses to stderr while the round runs, as `[<reviewer> +mm:ss] <line>` -- the same lines, under the same rules, as a job's activity (see [jobs](#jobs)) -- up to 300 per reviewer, then `[<reviewer> +mm:ss] done: <status>` however the run ended. A reviewer that has shown no new tool line for `progress.quiet_notice_seconds` (600 by default; `0` turns it off) gets `[<reviewer> +mm:ss] may be stuck: no new tool line for 12m03s`, checked every `progress.interval_seconds` (180 by default) until its `done:` line; the note only informs. Nothing is written to a file, and stdout, `--json` included, is unchanged. It is meant for a round run in the background with its output redirected; without it stderr is as it always was. Before anything else, a `warning:` line names each setting the project file makes that was ignored (`design.require_approval`, a `workspace.dir` outside the repository) and each review gate it makes looser than the configuration without it (see `references/configuration.md`, "What the project file may not loosen"). |
| `review consolidate [--design] [--iteration N] [--json]` | Re-parse the existing reports and rebuild the consolidated result, over the panel of the stage (`--design`: the design panel). It leaves out the reports of the reviewers that the last round on the current snapshot or plan left out -- a conditional reviewer, or a role it had nothing for -- so it reads the reports that round did. A design round recorded before design rounds recorded who sat out leaves no one out. |
| `review show [--design] [<ids…>] [--accepted] [--brief] [--json]` | Show the consolidated review. `--brief` prints the report's head, the possible-duplicate pairs one per line, one line per finding (`F3  HIGH  path:line  [reviewers]  triage  <problem, first line, at most 140 characters>`) and a hint, without evidence or fixes (the head counts pre-existing findings when there are any, and a narrowed view lists only the pairs whose findings it shows); with `--json` it prints its own small object (see [json](json.md#review-show)). Finding ids print just those findings in full, or with `--json` the same document with `findings` and `duplicate_candidates` narrowed to them; an unknown id exits 2, one `--accepted` leaves out exits 2 saying it is not accepted, and pre-existing findings are never picked by id. A narrowed `--brief` view adds `- Shown: N of M finding(s)` under the head, whose counts are the whole report's. Both compose with `--accepted` and `--design`. `consolidated.md` is still the whole report. |
| `review triage [--design] <ids…> --status <status> [--note <text>]` | Record triage decisions. Each one stamps the finding with `triage_set_at`, `needs-triage` included, so putting a finding back is told apart from never deciding it. |
| `review fix-brief [--design] [--output <path>]` | Emit the accepted-findings brief for the fixer. |
| `review status [--design] [--json]` | Whether a re-review is warranted, the iteration budget, and the round's `coverage` — `round`, `change`, the `inline_chars` the round was measured against, plus the actions that would clear an `unverified` one: narrow the change, or raise `review.context.inline_chars`, then snapshot again — and once that limit has been raised past the size the round recorded, that the same snapshot would be inlined now and `review run` against it is all that is left. `over_budget` says the round only ran because `--force` sent it past `review.context.max_chars`. A round that carried surrounding context adds a `surrounding context:` line -- one per reviewer when they were not handed the same -- naming up to five symbols left out, and `--json` carries the report's `surrounding` block. Once the round budget is spent it also says where that round's last pass stands, read from the ledger, the run log and the approval state (nothing is cleared): `final_fix` — `pending` (fix once more), `retest` (fixed; record the re-test), `done`, `blocked` (no `review_fixer` attempt left) — or with `--design` `final_revision` — `pending` (revise once more), `done`, `blocked` (no `architect` attempt left), `approved`, `implemented` — each `null` before the limit and with a `final_fix_pending` / `final_revision_pending` flag; the last line names the next step and notes a round that repeated the previous one's findings. With `review.start_before_tests` on, a `tests on the reviewed tree:` line says whether the round the report holds may be fixed (`usable`, `pending`, `failed`, `changed`, or `unchecked` for a round that kept no tree), and while it may not, `next:` says what to do instead; `review triage --status accepted` and `review fix-brief` refuse such a round (exit 2), and `status` says the same on its `Review:` line. With `--design` the first line is `design review: <label>` — `on`, `off`, `auto -> run (<reason>)` or `auto -> skip (<reason>)`, the answer `status` gives — and the second `design panel: <ids> (<source>)`, followed by `; <id> left out (<reason>)` for each seat the next round would leave out; `--json` adds `enabled` (whether the stage runs), `mode` (`on`, `off`, `auto`), `reason` (`null` under `on` and `off`), `reviewers` (the design panel's ids), `panel_source` (`fit`, `code`, `global` or `project`) and `optimization` (what the next design round would decide). See `references/reviews.md`. |

`--design` switches every one of those to the *design* review: `.ai/plan.md`
judged by the design panel (`review.design.reviewers`, else the preset's
fitted design panel, else the code panel when a file lists `reviewers`)
before implementation, with its own reports, round
counter and triage under `.ai/reviews/design/`. `review run --design` freezes
the plan itself instead of a diff — there is no `review snapshot --design`,
and no git is needed — and hashes it with the request it answers
(`--request <path>`, default `.ai/execution/design-request.md`; a missing one
is noted, not fatal). No plan exits 2, a round past
`review.design.max_iterations` exits 3 unless `--force` (the round that
reached the limit still gets its revision; only the re-review is refused), and
every reviewer failing exits 1. `review.context.max_chars` is measured over the plan *and*
the request together, because both go into every reviewer's prompt, and the
round is refused before the plan is frozen — so the previous round's reports
and triage are still there to report on. The optimization gate and panel reduction do not apply.
On the code panel every reviewer runs whatever its `when`; a design panel of
its own honours `when: high-risk` against the plan. On either, a role the plan
has nothing for sits out, and `--high-risk` adds the `when: high-risk` seats,
keeps every role and switches seats to their `high_risk_model`. Each decision
is a `note:`, and the round's event gains an `optimization` block (`level`,
`high_risk`, `declared`, `conditional`, `files`). `--base` is ignored. Running it while `review.design.enabled` is false, or
`auto` and this plan would be skipped, prints a note (`note:
review.design.enabled is auto and this plan would be skipped (<reason>);
running because you asked`) and proceeds: the setting says whether the
orchestrator runs the stage, not whether you may. A round run that way is a
design round, so from then on `auto` answers run (`a design round already
ran`) and the loop proceeds as under `true`. See `references/reviews.md`.

A reviewer on `agy`, which has no read-only mode, is warned about before
either kind of round runs (`warning: reviewer <id>: read-only is NOT enforced
by agy -- ...`) when the panel comes from the global config, and fails in the
round with the refusal as its `error` -- the other reviewers still run -- when
the reviewers list comes from the project file -- as is a project reviewer on
any adapter whose installed CLI reports `unenforced` when asked before the
round. After the round, each reviewer's run warnings are printed as `warning:
reviewer <id>: ...` lines, less the enforcement warning already printed before
it, and all are kept as `warnings` on its entry.

`review status --json` reports the budget as `max_iterations`, from
`review.code.max_iterations` without `--design` and
`review.design.max_iterations` with it. Without `--design` the payload also
keeps `max_review_iterations`, the key it had before the setting was renamed,
with the same value. The rest of the payload is the same either way. `wanted` lists the unresolved
findings that keep the loop open: `blocking`, or with
`review.whole_change_recheck` on, everything above Low.

Without `--design` it also carries `whole_change_recheck` (the setting),
`round_scope` (`fix` or `whole`: what the reported round reviewed; `null`
with no report) and `next_review` (`fix`, `whole` or `null`: the round to run
next, as `review snapshot` will take it; always `null` with the setting off).
With `review.whole_change_recheck`
on, `re_review_recommended` and `iteration_budget_exhausted` follow its loop
-- anything above Low, and one whole-change round after a clean fix-only one,
which `review run` accepts as round `review.code.max_iterations + 1`; a review that
finished on a clean whole-change round is not exhausted -- and the text
output gains a `next:` line. On such a finish `final_fix` tracks the fix of
the accepted findings it left, and the `next:` line follows it. `review
snapshot` takes that whole-change round by
itself and says `scope: whole change (review.whole_change_recheck)`; its
`--json` and `review-target.json` carry `scope` and `recheck`. A snapshot
taken with `--full`, with `review.incremental_rounds` off, or against a base
naming another commit (compared by commit, not by name) is not that round: it
records `recheck: false` and gets no spare round. See
`references/reviews.md` ("Closing on the whole change").

Every write of `consolidated.json` -- `review run`, `review consolidate` and
`review triage`, with or without `--design` -- also writes a copy to
`reviews/rounds/<sha12>-<round_id>.json` (`reviews/design/rounds/` for the
design review), overwritten only by a later write to the same round, so a
round's findings and triage survive the next round. `optimization report`
reads them. A report with no snapshot behind it gets no copy, and nor does one
built after the current freeze under an earlier round's id -- a design round
no reviewer returned a review for, or a `review consolidate` before the
round's reviewers are back -- since for the same tree or plan frozen again that
is the earlier round's copy.

`review snapshot` gives every code snapshot a new `round_id` in
`reviews/review-target.json`, including a second snapshot of the same tree,
and `review run` copies it into the consolidated report's `snapshot` and its
run event. `review run --design` gives every round a new `round_id` in
`reviews/design/review-target.json`, including a re-run of the same plan;
`review consolidate --design` and `review triage --design` leave it alone. The
consolidated report names a round only once `review run --design` has had
every reviewer of it return; `review consolidate --design` keeps the round the
previous report named, even while a newer round is running. An approval is
given over the round that was current at the time.

## design

| Command | Description |
| --- | --- |
| `design approve [--json]` | Record the user's approval of `.ai/plan.md` as it is now (sha256 of the plan alone) together with the design review round it was given over. A later revision, or a design review that runs afterwards, needs approving again. The round is the last one with a consolidated report, read together with the findings it names; while a `review run --design` round has started but has no report yet (still running, or it crashed), nothing is recorded and it exits 2. A round that ran to the end with no reviewer's review -- every reviewer failed -- is approved over instead, with a note that the plan has no design review findings at all, so a panel that keeps failing never leaves the user unable to go ahead. Open design findings -- every one not rejected or marked a duplicate, whatever its severity -- are printed, not refused: approving over them is the user's call; findings from a review of an earlier revision of the plan (the frozen `review-target.md` differs from the plan) are labelled as such. Approving the same plan over the same round again says `already approved` and records nothing. While a recorded design question is open (with `design.ask_questions` not false) nothing is recorded and it exits 6, naming the open ids: unlike a finding, the answer is the user's to give; it is checked again, and the answers recorded with the approval are read, under the lock the approval is written under. Before the design round is read, and even over a plan already approved, the plan's `## Units` is checked as `units check` checks it, with `implementation.hub_paths` from the same settings: a block that cannot be read (`## Units` with no yaml block included) or units that cannot run print `not recording an approval: <plan>: ...`, one line per problem, and a hint to send the plan back to the architect to fix `## Units` or remove it for a single run, and it exits 2 with nothing recorded or re-recorded. Its warnings are printed as `warning:` and do not refuse; when git could not list the repository's files and the plan has `## Units`, a `warning:` says the overlap check was text-only, with an approval or a refusal alike. No plan exits 2. Run it only after the user said yes in conversation. |
| `design questions record --by orchestrator\|architect --file <path\|-> [--force]` | Record the `## Question` blocks in the file (`-` for stdin) as asked by the orchestrator or the architect, and print the ids given (`Q1`, `Q2`, ... across the workflow). All or none: a malformed block exits 2 naming the block and the field, and nothing is recorded. An architect question needs `Why it matters`, two options or more and a `Recommended` among them. A file that says exactly `No questions.` records an architect round with none; code fence lines, and a closing line after a block's last field, are ignored; prose with a field still to come in its block, and a list item that is not a field, are refused. An architect round past `design.max_question_rounds` exits 6 unless `--force`. With `design.ask_questions` false it records anyway and says the gate is off. |
| `design questions answer <id>... --option <key>\|--text <words>\|--delegate [--revise]` | Record the user's answer: the option they chose (kept as `B: <its text>`), their own words as given, or `--delegate` for "leave it to the architect". Exactly one of the three; several ids only with `--delegate`. A question already answered needs `--revise`, which keeps the earlier answer in its `history`. An unknown id or option, or a `--text` with a line break, exits 2; an id given twice counts once. Run it only with the user's answer. |
| `design questions show [--open] [--json]` | The recorded questions, their options and answers; `--open` only those not answered yet. The first line names the setting as written, `(design.ask_questions: true)` or `false`, `auto`, `grill`. `--json`: [json](json.md#design-questions-show). |

The approval lives in `state.json` under `design_approval`, written by this
command only, with a `design_approval` / `approved` event beside it; `state
record` cannot forge one. `budget reset` keeps it and `workflow remove` deletes
it. A round written before rounds had ids counts as no round: approving over it
records none, and the next `review run --design` makes the approval stale.
With design questions on record, the approval also keeps `decisions_sha256`,
the answers as they were; an answer revised afterwards makes it stale
(`decisions-changed`), and approving again records a new one.

The questions live in `state.json` under `design_questions`, written by
`record` and `answer` only, each write with a `design_questions` event
(`recorded`, `answered` or `revised`). `<Artifacts>/decisions.md` is rendered
from them after every write; do not edit it.

## status

| Command | Description |
| --- | --- |
| `status [--json]` | The one command that answers *continue or stop*. Reports a `continue` / `stop-and-report` verdict with reasons, stalled or abandoned stages, what is in flight, remaining budgets, and the open review findings. |

Reading it also clears in-flight entries whose process is gone, so a stage that
died without recording an outcome shows up as `abandoned` instead of appearing
to run forever.

A round refused for size is a `stop-and-report` reason until a round actually
reviews the change — code or design. Nothing else clears it: not a later
refusal of either kind, and not the `abandoned` entry `status` itself writes
when it clears a stage whose process is gone. A refusal leaves the previous
round's consolidation in place, so without that rule an oversized change would
keep answering `continue` out of a clean review of something else.
The reason names the size and the limit; `review.refused_for_size` and
`design_review.refused_for_size` carry the same two numbers in `--json`.

The `Optimization:` line is what the next `review run` would decide, and names
each conditional reviewer it would add or leave out, with the reason:
`; claude-security left out (no high-risk path matched)`,
`; claude-security added (has open accepted finding F3)`, or
`; codex-database left out (no path matches *migrate*/*, *.sql)`. `--json` carries the
same under `optimization.conditional`, a role the round has nothing for among
them (`; claude-test left out (docs-only change: ...)`). It is a prediction only: `status` reads
the configuration without validating it, so a panel `review run` would refuse
is reported by `config validate` and `doctor`, not here.

The `Design review:` line starts with whether the stage runs for this plan:
`on`, `off`, `auto -> run (<reason>)` or `auto -> skip (<reason>)`, as in
`Design review: auto -> skip (5 code files, none high-risk), round 0/2, 0
accepted, 0 blocking`. In `--json`, `design_review.enabled` is that answer
(whether the stage runs), `design_review.mode` is `on`, `off` or `auto`, and
`design_review.reason` is the reason, `null` under `on` and `off`. A skip is
not a reason and does not change the verdict. The line ends with
`; <id> left out (<reason>)` for each seat the next design round would leave
out, and `design_review.optimization` carries that round's decision.

`design_approval` and the `Plan approval:` line say whether the plan still has
to be put to the user (`references/workflow.md`). They are not a reason and do
not change the verdict: `run implementer` enforces them. The one exception runs
the other way: once the user has approved the current plan, a design review
budget spent with findings open is no longer a reason, because the user was
shown them and decided to go ahead.

`design_questions` and the `Design questions:` line say whether there are
questions to put to the user before the plan is written. They are never a
reason either: the plan run enforces them. The line is left out while
`design.ask_questions` is false and nothing is recorded; otherwise it reads,
for instance, `Design questions: 2 open of 5 (Q4, Q5), round 1/2 -- ask the
user; the plan run is refused until they are answered`, or, under `true` with
no architect round, `Design questions: true, no architect question round
recorded -- run architect --questions first`. Under `grill` the open,
answered and round-required lines begin `Design questions: grill,`, and the
open one says `ask the user one at a time, following up`. An `architect_questions`
budget with no attempts left is not a reason: the run itself refuses.

`progress` and the `Progress:` line say how the orchestrator reports on a long
run (`references/configuration.md`, `progress.*`): `Progress: auto, every 180s,
stuck notice after 600s (progress.*)`, or `no stuck notice` when
`progress.quiet_notice_seconds` is 0. In `--json`, `progress` holds `updates`
(`on`, `off` or `auto`), `interval_seconds`, `quiet_notice_seconds` and
`wait_seconds`; the text adds `, wait 540s` only when the wait of `jobs wait`
is not the interval. Never a
reason: it changes only what the user is told.

The `Instructions:` line names each role or reviewer seat with standing
instructions in force (`references/configuration.md`, `instructions`): its
layer, `inline` or the file's path, its characters, and why a file gave
nothing (not found, a link, outside the repository). When `instructions.orchestrator`
has text, an `Orchestrator instruction (follow it; the skill's rules come
first):` block follows with that text in full, indented. Both are left out when
no instruction is set. While any instruction is in force, a pending `Plan
approval:` line reads `pending -- present <plan> and the instructions in force
to the user and ask; …`, so the user sees the `Instructions:` line with the
plan; with none it is unchanged. A `Unit tests:
after_merge (…)` line appears only when `implementation.unit_tests` is
`after_merge`. A `Review order: before the tests (…)` line appears only when
`review.start_before_tests` is on. In `--json`, `instructions` is always present: `in_force` (one
row per source, with `role`, `layer`, `kind`, `path`, `chars` and `problem`)
and `orchestrator` (the joined text, `""` when none); `implementation.unit_tests`
and `review.start_before_tests` are always present too. None of these is a reason.

An `Accepted:` line appears only when `workflow accept` has recorded an
acceptance: `Accepted: tree <id> at <time>; the working tree still matches`,
`; the working tree has changed since (N file(s): …)` or `; could not compare
(git)` or `; could not compare: uncommitted changes inside submodule(s): <paths>`. Files under this workflow's folder (`<workspace.dir>/workflows/<id>`) are left out of the comparison, as `workflow check-accepted` leaves them out; other files under the workspace, other workflows included, still count. `--json` then carries `acceptance` ([json](json.md#status)); without a
record the key is `null` and the working tree is not hashed. It is not a
reason: `workflow check-accepted` is the gate.

A Project line appears only when the workspace has a Project
([project.md](project.md)), right after the `Accepted:` line (or where it
would be) and before `Progress:`. For a workflow linked to a task, current or
earlier, it reads `Project: demo, task t1 -- how to run it:
references/project.md`; for any other workflow, `Projects: <n> (project show)
-- how to run them: references/project.md`, counting every Project there. A
Project whose state cannot be read is skipped for the lookup, and no error
reading the Projects ever fails `status`: the line is then left out. It is not
a reason, and `--json` is unchanged.

A spent round budget is not a reason until the round that reached it has had
its last pass. Design (`design_review.final_revision`): `pending` — fold the
findings into the plan once more, no re-review — is `continue`; `done` (the
plan differs from the frozen one, or the architect answered after the round
with `--output` naming the plan)
is `stop-and-report` with `; revised after the last round, not re-reviewed --
present the plan and ask` or `; the architect left the plan unchanged …`;
`blocked` (no architect attempt left) stops at once; `approved` (an approval
recorded for this plan and round, whether or not `design.require_approval` is
on) gives no reason; `implemented` (the implementer already ran on this plan)
and `unaccepted` (none of the open findings is `accepted`, so there is nothing
to fold in) keep the plain reason. Code (`review.final_fix`): `pending` (fix
once more) and
`retest` (fixed; waiting for a `test` or `re-test` outcome recorded after the
fix) are `continue`; `done` is `stop-and-report` with `; fixed and re-tested
after the last round, not re-reviewed -- report`; `blocked` (no `review_fixer`
attempt left) stops at once; `unaccepted` (nothing accepted to fix) keeps the
plain reason. On a review that finished on a clean whole-change round
(`review.whole_change_recheck`), the same states track the fix of its accepted
findings: `done` is `stop-and-report` with `review finished with nothing above
Low (…); its accepted findings were fixed and re-tested, not re-reviewed --
report`, and `blocked` says that no `review_fixer` attempt is left. With a plan written, `architect has no attempts left` is a reason
only while a design round within its budget still has blocking findings to
revise for. The `Review:` and `Design review:` lines say when
a last pass is still owed.

Two reasons wait for it too. `the last (design) review round found exactly
what the previous one found` is held back while the revision or the fix and
its re-test are still owed — `identical_rounds` in `review` / `design_review`
carries the count meanwhile, and the human lines say `identical to the
previous round`. And `<stage> has no attempts left` is given only for a stage
still needed: `architect` only while there is no plan (a revision still owed
says so in its own reason, and a pending approval's line notes that no
attempt is left for changes), `review_fixer` only while the fix is not made.

```bash
dev-orchestra status --json
```

```json
{
  "verdict": "stop-and-report",
  "reasons": ["review budget spent (2/2 rounds) with 1 finding(s) still open; fixed and re-tested after the last round, not re-reviewed -- report"],
  "stalls": [],
  "review": {"iteration": 2, "max_iterations": 2, "max_review_iterations": 2, "blocking": ["F1"], "wanted": ["F1"], "accepted": 1, "refused_for_size": null, "identical_rounds": 1, "final_fix": "done", "final_fix_pending": false, "next_review": null},
  "design_review": {"enabled": true, "mode": "auto", "reason": "touches db/migrate/ (Files to Modify)", "iteration": 0, "max_iterations": 2, "blocking": [], "wanted": [], "accepted": 0, "identical_rounds": 0, "final_revision": null, "final_revision_pending": false},
  "budgets": {"implementer": {"used": 2, "limit": 5, "remaining": 3}}
}
```

## jobs

Detached runs. The deadlines bound how long an agent can misbehave, but while
one runs the caller is *inside* that call — for an orchestrator that is itself
an agent, a long block is indistinguishable from a crash. Detaching removes
that: the work runs elsewhere and the wait has a deadline of your own.

| Command | Description |
| --- | --- |
| `jobs list [--json]` | Every recorded job, newest first. |
| `jobs show <id> [--output] [--since <n>] [--activity <m>] [--json]` | One job, optionally with its output, and what it is doing (below). |
| `jobs wait <id>... [--any] [--timeout <s>] [--poll <s>] [--since [<id>=]<n>]... [--activity <m>] [--json]` | Wait, but never longer than `--timeout` (default `progress.wait_seconds`: `progress.interval_seconds`, 180s, or 540s under `progress.updates: false`; `0` looks once), checking every `--poll` seconds (1 by default; above 0). Both are at most 1,000,000,000; a negative, `nan`, `inf`, a larger number or a word in either is a usage error (exit 2). Exits 4 if the job was still running when the wait ended — a normal outcome, not an error. A job that turns `may be stuck` during the wait ends it early, within about 10 seconds, with exit 4; one already stuck when the wait began does not. Exits 1 if the job refused its `--output` write, as the foreground run would. With several ids it waits for all of them, or with `--any` until the first finishes, and reports each; it exits 4 if the wait ran out, 1 if a finished job failed or refused its `--output` write, otherwise 0. With one id the output is as before; with several, `--json` prints `{"jobs": [...]}`. Each job counts its tool uses on its own, so with several ids `--since` takes `<id>=<n>`, repeated, one per job (a job not named starts from 0), and a bare number is refused (exit 2), as is an id not waited for. An unknown id exits 2. |
| `jobs cancel <id>` | Stop a running job and its process tree. A worker it could not confirm stopped, while nothing says its pid is now another process's (see [limits](limits.md#what-is-still-not-covered)), leaves the job unfinished and exits 1. A work unit's job also has its worktree removed and the unit recorded as `cancelled`; a worktree that could not be removed is left for `units clean`, with a `warning:`. |

```bash
id=$(dev-orchestra run implementer --prompt-file plan.md --detach --json | jq -r .id)
dev-orchestra jobs wait "$id" --timeout 120   # exit 4 means "still going"
dev-orchestra jobs show "$id" --output
```

A job's whole life is one JSON file under `.ai/jobs/`, written by the worker, so
progress survives the parent dying. A job whose worker process is gone without
recording an outcome is reported as `abandoned` rather than appearing to run
forever.

While a job is not finished, `jobs show` and `jobs wait` print `elapsed:`, the
time since the worker claimed it. A worker also keeps one line per tool use its
CLI reports in `.ai/jobs/<id>.activity`, and once that file exists both
commands add an `activity:` line -- the number of tool uses and, where the CLI
reports it, the **context tokens**: the size of the context the model last saw,
not a running total -- then the latest lines, each with its time since the
start, and, while the job runs, a `next:` line naming the `--since` cursor for
the next wait. Waiting for several jobs, each running job's `next:` names its
own cursor as `--since <id>=<n>`, and a last `next:` line is the one command
that waits for the jobs still running, each with its cursor. Before a job's
`next:`, a running job that has shown no new tool line for
`progress.quiet_notice_seconds` (600 by default; `0` turns it off) gets
`note:     may be stuck: no new tool line for 12m03s`, again at every wait
while it stays silent. Only tool lines count: an entry carrying only a context
size does not. The note only informs; nothing is cancelled for it. `--since <n>` (0 to 1,000,000,000) lists only the tool uses after
the `n`th; `--activity <m>` (0 to 100, default 10) is how many of the latest to
list, and `(K earlier lines not shown)` counts the rest. `(some lines were
dropped)` means a number is missing: the file keeps 500 entries, then moves
them to `<id>.activity.1` and starts again, so a long run's oldest lines go,
and a line written while a reader held the file open on Windows is dropped.
Any other value of either flag is a usage error (exit 2). With `--json` the job
gains an `activity` key -- `count`, `context_tokens`, `elapsed_seconds`, `lines`
(`n`, `s`, `line`), `dropped`, `omitted`, `quiet_seconds` (how long the running
job has shown no new tool line; `null` once it has finished) and `may_be_stuck`
-- only when the file exists; the job record itself is unchanged.

What a line may say is an allowlist, never the model's text or a tool's
free-text arguments:

| Tool | Line |
| --- | --- |
| `Read`, `Edit`, `Write`, `NotebookEdit` | the tool and the path, relative to the project, or `<outside>/<file name>` |
| `Glob` | the pattern, only when it is relative and has no `..`, and the path searched as for `Read`: `Glob src/**/*.py`, `Glob src/**/*.py in src`, or `Glob` alone |
| `Grep` | the path searched, never the pattern |
| `Bash`, `PowerShell`, a Codex command | `Bash: <program>`, without its directory or `.exe`; `Bash: <program> <subcommand>` only for `git`, `gh`, `npm`, `pnpm`, `yarn`, `npx`, `cargo`, `go`, `docker`, `kubectl`, `pip`, `uv`, `poetry`, `make`, `dotnet` and `terraform`. Leading variable assignments (`FOO=1`, `$env:FOO='x';`) are skipped; a `;` inside quotes does not end one, and a `$` statement holding a backtick, `(` or `{` gives `Bash` alone. A program name that is not a plain word gives `Bash` alone. A command Codex wraps in a shell (`pwsh -Command '...'`, `bash -lc '...'`) is unwrapped first |
| `WebFetch` | scheme, host and port if given; never the path, where many APIs carry a token |
| an MCP tool | `<server>.<tool>` |
| a Codex file change | `Edit <path>`, one line per file |
| agy `view_file` or `read_file`, `write_to_file` | `Read <path>`, `Write <path>`, the path as for `Read` |
| agy `run_command` | as `Bash` |
| any other agy tool | the name alone when it is a plain name (a letter, then up to 63 letters, digits, `_`, `.` or `-`), `<server>.<tool>` for `mcp__<server>__<tool>`, and `tool` for any other name |
| anything else, including `Task` and Codex `web_search` | the name alone |

Every line is cut at its first line break and to 100 characters, stripped of
escape sequences and control characters, and redacted, before it is written
and again when it is read. Claude reports the context with every message.
agy shows each tool use when the step starts, and the context of each model
step when it finishes. Codex reports usage only when its turn ends, so a Codex
job shows no context tokens, and it streams its tool uses only on architect
runs, the ones run with `--json`: a Codex implementer or fixer job shows
`elapsed:` and nothing more.

A work unit's job shows a `unit:` line with the unit and its worktree, or `in
place`.

## units

A plan's work units: the `## Units` block of `.ai/plan.md`, whose units `run
implementer --unit` runs one at a time or side by side. The procedure is in
[workflow](workflow.md#implementation), the worktrees and the merge in
[architecture](architecture.md#work-units-and-worktrees). The state of each
unit is kept in `.ai/execution/units.json`, and records written for another
plan count as none.

| Command | Description |
| --- | --- |
| `units check` | Refuse (exit 2) units that cannot run: a block that cannot be read, a duplicate name, an unknown dependency, a cycle, a missing `### Unit: <name>` section, two units that may run side by side -- neither depends on the other, however indirectly -- with overlapping `files` (one path, a path and one under it, a glob matching a path, a path and a glob whose fixed prefix is under it, or nested glob prefixes), more than one `integration` unit or one that does not depend on every other, and, with two or more units, a file of `implementation.hub_paths` listed by any but the integration unit. Inside a git repository the repository's files (tracked, and untracked but not ignored) are read too: a path naming a directory also stands for the files under it, and a glob for the files it matches, so two entries naming a common file overlap and a directory holding a hub file counts as listing it. Otherwise print the schedule as waves, at most `implementation.max_parallel` units a wave. A unit file the plan's Files to Modify does not list is only a `warning:`. A plan without `## Units` is a single run (exit 0); no plan exits 2. |
| `units status [--json]` | Each unit's state (`pending`, `running`, `succeeded`, `failed`, `cancelled`, `conflicted` or `merged`), job, base commit and worktree (or `in place`); the units ready to start (pending, every dependency merged); and whether the implement stage failed (a unit failed). A unit recorded as `running` whose worker, or the foreground run that started it, is gone is first recorded `failed`, as `units clean` and `run implementer --unit` record it. Under `implementation.unit_tests: after_merge` a line says the units leave the tests to the merged tree; `--json` always carries `unit_tests`. |
| `units merge <name> [--resolved [--keep <path>]...] [--json]` | Merge a unit that succeeded into the working tree, file by file; never the index, `HEAD` or a branch. A file your tree has not changed since the unit started takes the unit's version; a text file both changed is merged three ways (`git merge-file`, markers `<<<<<<< main` and `>>>>>>> unit:<name>`); a binary file, a delete against a change, a symlink or a submodule is a conflict that keeps your version and saves the unit's under `.ai/execution/units/<name>/theirs/`. Clean, the unit is `merged` (exit 0). With conflicts it is `conflicted`, the brief `.ai/execution/units/<name>-conflicts.md` names the files, the plan sections of this unit and of each merged unit that changed them, and the saved copies, and it exits 7. `--resolved` then refuses (exit 2) while a `<<<<<<< main` or `>>>>>>> unit:` line is left in those files, or while a conflict that wrote no markers (a binary file, a delete against a change, a symlink, a submodule, a path that is not a regular file or lies under a linked directory) still holds exactly the version the merge kept, naming those files; `--keep <path>`, repeated, names such a file whose kept version is the resolution, and a path that is not one of the unit's conflicts is refused (exit 2). Otherwise it marks the unit `merged` with the conflicting files as its `resolved_files`. A unit that has not succeeded is refused (exit 2); one that ran in place is merged already, and this does nothing (exit 0). Files the unit changed outside its `files` are named and recorded as `outside_files`. |
| `units clean [<name>]` | Remove the worktrees units left behind: every unit's, or `<name>`'s. A unit still running keeps its worktree; one recorded as `running` whose worker, or the foreground run that started it, is gone is recorded `failed`, so it can be run again; `units status` and `run implementer --unit` record it so too. Exits 1 when a worktree could not be removed. |
| `units join --part <name>=<path>... --output <path>` | Join per-unit plans, from `run architect --unit`, into one plan at `--output`. Each part's own `## Units` must hold just its unit. The joined plan has a `## Goal` and a `## Files to Modify` holding each part's own, under a `### <name>` heading per part, then one `## Units` block listing the parts' entries in the order given, then each part under `### Unit: <name>`, its own `## Units` taken out and its headings moved down so its shallowest lands at level 4. Nothing is written when the joined units fail the rules of `units check` (exit 2). |

Merges are taken one at a time, under `.ai/execution/units/merge.lock`. Each
file is written as a checkout would write it, line endings included.
Each merge is recorded in `state.json` as an event of stage `units`, with the
status `merged`, `conflicted` or `resolved`. The next review snapshot carries
the units' `resolved_files` and `outside_files`, and every review round, the
first included, names them to the reviewers: a diff shows neither.

## budget

| Command | Description |
| --- | --- |
| `budget show [--json]` | Attempts spent per stage, delegated-run total, delegated runtime used, and a `pass open:` line per stage whose work units share an attempt: the units run in the pass and its plan hash. |
| `budget consume <stage> [--force]` | Claim an attempt at a stage the orchestrator runs itself (notably `test`). Exits 3 when the budget is spent. |
| `budget reset` | Start the budgets again, including the review round counter. The token account is kept — it is a record of what the work cost, not a budget, and no reset clears it. Also happens automatically once a ledger has been idle for `budgets.session_idle_reset_seconds`. |

`run` and `review run` consume their own budgets, so `budget consume` is only
needed for stages the orchestrator performs directly.

## tokens

| Command | Description |
| --- | --- |
| `tokens show [--json]` | What the workflow has spent, per stage and per reviewer. |

Accounting, not a budget: nothing here refuses a run. Deliberately separate from
`budget`, which is enforced -- reading one as the other is the mistake this
split exists to prevent.

The account covers the **whole workflow**, not the current budgets: `budget
reset` and the idle reset start the budgets again and carry the account across,
so the totals here span every reset the work has been through, and no reset
clears them; only deleting the workflow (`workflow remove`) does. A separate
account is therefore a separate workflow --
`dev-orchestra --workflow <id>` gives that work its own `.ai/workflows/<id>/`,
and with it its own ledger, budgets and account.

The numbers come from the delegated CLIs, so they are only as complete as the
CLIs are talkative. Claude Code reports input, output, cache-read and
cache-write counts plus a cost on its `result` event. Codex prints one total, in
prose, and a wording change makes it unreported rather than wrong. Every column
is therefore paired with `meas.` -- how many of that stage's runs reported
anything. When some did not, the output says the totals are a *floor*.

`billed` sums input + output + cache-write. Cache reads are excluded on purpose:
they cost about a tenth of fresh input, and folding them in would rank a
well-cached stage above an expensive one. Use `cost` for money.

`prompt_chars` is the size of the prompts dev-orchestra composed itself. It is
the only part of the input this repository can shorten, which is why it is
counted apart from the total.

`tools` and `tool out` are what the delegated agent did with its tools: how
many tool calls it made, and how many characters those tools printed back. They
come from Claude Code's event stream; **Codex reports neither**, and the footer
says how many runs the columns cover. In these two columns `-` means *the run
did not report* and `0` means *the run reported using no tools* — a distinction
the token columns do not make, and the one that makes a reviewer which opened
nothing visible.

agy counts tool calls, from its stream's tool steps, but not their output. The
account keeps only sums, so a row that only agy ran shows `tool out 0`, which
is not a measurement: read it as unreported. A row agy shares with Claude
counts Claude's output alone.

**`tool out` is observed tool output, not source read.** A reviewer that runs
`wc -l` on a two-hundred-line file is counted three characters; one that runs
`cat` on the same file is counted the whole of it. The two are
indistinguishable from outside the CLI, so **how much source a reviewer read is
not knowable from here at all** — these figures are a proxy, useful for
comparing like with like (the same reviewer id, before and after a change) and
not for stating what was read.

Every tool call is counted, whatever it is named, with the breakdown kept in
`tool_uses_by_name` (`--json`, and in each run's `usage`). Counting only `Read`
would undercount: a read-only Claude run has no `Bash`, but `Grep` and `Glob`
read files too, and an implement run has every tool — the run measured while
designing this, before read-only runs lost `Bash`, read a file with `wc -l` and
never called `Read`.

A Claude role configured with `options.output_format: json` reports no tool
activity either: that format prints one `result` object and never emits a tool
event, so its runs are `-` rather than a measured `0`.

```bash
dev-orchestra tokens show
dev-orchestra tokens show --json
```

## optimization

| Command | Description |
| --- | --- |
| `optimization report [--json]` | What `optimization.level` has decided, over every review round this project has recorded, which high-risk patterns escalated it, and what the reviewers billed. |

Read from the run log, not the ledger. A level's effect is a *rate* -- how
often it refused a round, how often it cut the panel -- and a rate needs
rounds; `budget reset` starts a fresh ledger, while the event log keeps
accumulating.

For the same reason it reads **every workflow** in `.ai/`, not just the current
one: one workflow is a handful of rounds, which is not a rate. `--workflow <id>`
narrows it to one, which answers "what did the level do in this piece of work"
rather than "in this repository".

```
Review rounds recorded: 14 (12 ran, 2 refused)
  levels in force        aggressive x14
  gate verdicts          allow x12, refuse x2
  panel reduced          5
  escalated (high risk)  3

Reviewer runs: 19 (19 reported usage), 823,104 billed
  68,592 billed per round that ran

Estimated saving from 2 refused round(s): ~137,184 billed tokens.
An estimate: what a round that did not happen would have cost is
unknowable, so this is the mean of the 12 that did.
```

With conditional reviewers configured, `when: high-risk` or path-scoped, a
`conditional reviewers` row
follows `panel reduced` -- `added x3, left out x7`, plus
`declared with --high-risk x2` when any round was declared -- counted over
every code round, refused ones included; `--json` has it as `conditional`
(`added`, `left_out`, `declared_rounds`). A log with no such decision prints no
row. A role a round had nothing for is not counted there but in a `roles
skipped` row beside it -- `left out x12 of 40 judged (balanced x7, quality
x5), est. 1,200,000 tokens` -- over the code rounds that ran, by the level in
force, the saving pricing each seat left out at the mean billed tokens per
reviewer run; design rounds get the same row, indented under `design review`
in the spend block. `--json` has them as `relevance` and `design_relevance`
(`judged`, `added`, `left_out`, `left_out_by_level`, `estimated_saving`); a
log with no such decision prints no row. `left_out_by_level` shows how much of
the saving comes from `quality` rounds, where a wrong skip would cost most. A
declared round is not an escalation and never appears under
`escalated (high risk)`; a hit on an `optimization.extra_high_risk_paths`
pattern is one, and its pattern is listed like any other. When every round
escalated, the advice names both `optimization.high_risk_paths` and
`optimization.extra_high_risk_paths`.

Everything above `Reviewer runs:` is code review's alone. `review.design`
rounds are reviewed against a plan, which has no diff to measure and no test
result to gate on, so no level decided anything for them -- they appear in the
cost and in no rate. With design review on, the spend splits:

```
Review rounds recorded: 4 (4 ran, 0 refused)
  levels in force        balanced x4
  gate verdicts          allow x4
  panel reduced          0
  escalated (high risk)  0

Reviewer runs: 12 (12 reported usage), 909,313 billed
  code review            8 (8 reported usage), 558,884 billed over 4 round(s), 139,721 each
  design review          4 (4 reported usage), 350,429 billed over 2 round(s), 175,214 each
```

The two are never averaged together: a round against a plan and a round against
a diff are not the same unit of work, so a figure spanning both describes
neither. With design review off there is no design row -- a `0` for a stage
that never ran is noise pretending to be a measurement. In `--json`,
`reviewer_runs`, `measured_runs`, `billed_tokens` and `billed_per_round` are
the code-review figures they have always been; the design ones are
`design_rounds`, `design_reviewer_runs`, `design_measured_runs`,
`design_billed_tokens` and `design_billed_per_round`. `design_rounds` counts
the rounds that *ran*: one that failed or was abandoned after a kill billed
nothing, so it is neither a round here nor a divisor under one.

Where the reviewers reported what they did with their tools, a block follows:

```
Tool activity, per run and only over the runs that reported it:
  code review            6.5 use(s)/run, 41,300.0 observed output chars/run (4 of 8 run(s) reported)
```

The denominator is `tool_reported_runs`, never `reviewer_runs`, and it is
printed for that reason: Codex reports no tool activity, so dividing by the
whole panel would halve the figure for no reason but the panel's composition —
and the comparison these numbers exist for would move whenever a reviewer is
added or dropped. Nothing reported means no row rather than a row of zeroes.
Output chars per run are divided by `tool_output_reported_runs`, the runs that
reported output: agy counts its calls but not their output. When that count
differs from the runs that reported tools, the row adds `, output chars over K
run(s)`; when no run reported output, the figure shows `-`.

**Observed output is what the tools printed back, not source read**; `wc -l`
returns three characters for a two-hundred-line file. In `--json`:
`tool_reported_runs`, `tool_output_reported_runs`, `tool_uses`,
`tool_output_chars`, `tool_uses_per_run`, `tool_output_chars_per_run`, and the
`design_`-prefixed six beside them. The context groups and each side of a
paired run carry `tool_output_reported_runs` too, and their per-1k output
figure is weighted by the runs that reported output.

Once a code round has carried [surrounding context](reviews.md#surrounding-context),
the code rounds that ran are split in two:

```
Surrounding context (review.context.surrounding), code review rounds only:
  with context           3 round(s), 6 run(s), 412,300 billed, 137,433 per round; 4.0 use(s)/run, 12,400.0 observed output chars/run (3 of 6 run(s) reported); 114,360 context chars adopted, 9,812 left out
                         per run and 1k chars of change (3 sized round(s), 61,200 chars): 3,368.5 billed over 6 billed run(s), 607.8 observed output chars over 3 reporting run(s)
  without context        9 round(s), 18 run(s), 1,522,880 billed, 169,208 per round; 9.6 use(s)/run, 44,120.0 observed output chars/run (9 of 18 run(s) reported)
                         per run and 1k chars of change (7 sized round(s), 210,400 chars): 2,851.7 billed over 14 billed run(s), 1,425.9 observed output chars over 7 reporting run(s)
```

A round is `with` only if some reviewer was actually shown context; a round
with the setting on that adopted nothing is `without`. **Compare the second
line of each, not the first.** The raw figures move with the size of each
change and with the size of the panel -- a small change is routinely cut to one
reviewer -- so the second divides by the change's size weighted by the runs
that reported each figure: billed over `change_chars × runs that reported
billed`, tool output over `change_chars × runs that reported output`, both over
the rounds that recorded their size. Nothing is printed until a round with
context exists. In `--json`, `by_context.with` and `by_context.without` are
always present, each with `rounds`, `reviewer_runs`, `measured_runs`,
`billed_tokens`, `billed_per_round`, the tool figures, `sized_rounds`,
`change_chars`, `sized_billed_tokens`, `billed_run_change_chars`,
`sized_billed_runs`, `sized_tool_output_chars`, `output_run_change_chars`,
`sized_output_runs`, `billed_per_run_per_1k_change_chars`,
`tool_output_chars_per_run_per_1k_change_chars`, `adopted_chars` and
`trimmed_chars`. `tokens show` is a ledger total and cannot split rounds, so it
is unchanged; the round-by-round comparison is this one.

That split compares different changes. Once one snapshot has been reviewed
both ways with `review run --surrounding none` and `--surrounding enclosing`
(see [Measuring what surrounding context does](limits.md#measuring-what-surrounding-context-does)),
a block pairs the two runs:

```
Paired on one snapshot (--surrounding none vs enclosing: the same frozen diff, tree, panel and prompt inputs):
  3f2a9c1b7e04 in issue-54   change 12,400 chars; panel claude-general (claude, opus), codex-general (codex, gpt-5); 3,100 context chars adopted (3,521 as carried), 0 left out
      with:    2 run(s), 41,200 billed, 20,600.0 per run; 3.0 use(s)/run, 9,800.0 observed output chars/run (1 of 2 run(s) reported)
      without: 2 run(s), 45,900 billed, 22,950.0 per run; 6.0 use(s)/run, 22,100.0 observed output chars/run (1 of 2 run(s) reported)
      delta:   -2,350.0 billed/run, -3.0 use(s)/run, -12,300.0 observed output chars/run
  total, 1 pair(s) counted   with: 20,600.0 billed/run, 3.0 use(s)/run, 9,800.0 observed output chars/run; without: 22,950.0, 6.0, 22,100.0; delta: -2,350.0, -3.0, -12,300.0
```

followed by a note on what a pair does and does not hold equal. Only runs made
with `--surrounding` are paired; the side is the flag's value, and the pair key
is the workflow directory, the full snapshot sha256, the frozen tree, `head` and
`base` -- never the budget epoch. The latest run of each side is the one
paired. Billed per run is over the runs that reported usage, the tool figures
over the runs that reported tools. A pair is listed but left out of the total,
with the reason at the end of its first line, when:

- its panels differ (`panels differ (without: ...)`): the sets of
  `(id, provider, model, role)` are not equal -- the role changes the prompt;
- a reviewer run on either side did not deliver (`not delivered (with: codex-general failed)`):
  any status but `ok`;
- the two runs had different prompt inputs (`inputs differ (context, max_findings)`);
- the enclosing run adopted nothing (`nothing adopted`).

In `--json`, `paired` is always present: `pairs` (each with `workflow`,
`epoch` for both sides, `snapshot`, `tree`, `same_panel`, `delivered`,
`same_inputs`, `nothing_adopted`, `counted`, `panel`, `without_panel`,
`undelivered`, `inputs_differ`, `change_chars`, `adopted_chars`,
`context_chars`, `trimmed_chars`, `with`, `without` and `delta`),
`pairs_total` (the counted pairs), `pairs_listed`, the totals `with`,
`without` and `delta` over the counted pairs, and `note`. Each side carries
`reviewer_runs`, `measured_runs`, `billed_tokens`, `billed_per_run`,
`tool_reported_runs`, `tool_uses`, `tool_output_chars`, `tool_uses_per_run` and
`tool_output_chars_per_run`; `delta` is with minus without per run, `null`
where either side has nothing to divide by. `by_context` is unchanged.

Once a round's report can be read, a scorecard follows for each stage: what
each reviewer reported, what the owner decided about it, and what its runs
cost. The findings and triage are read from the archived report of every
round (`reviews/rounds/`, see [Re-review](reviews.md#re-review)), the runs and
the cost from the run log, and the two are matched round by round:

```
Reviewer scorecard, code review: 18 of 27 recorded round(s) had a report to read.
  claude-general         49 reported: 43 accepted, 1 rejected, 4 duplicate, 1 open; 37 found alone (33 accepted)
                         18 run(s), 2,794,838 billed, $42.07 over 18 priced run(s); 2% rejected, 64,996 billed / $0.98 per accepted
    usual (sonnet)       30 reported: 27 accepted, 0 rejected, 2 duplicate, 1 open; 23 found alone (21 accepted)
                         12 run(s), 1,394,838 billed, 116,236 per run, $12.07 over 12 priced run(s), $1.01 per run; 0% rejected, 51,660 billed / $0.45 per accepted
    high-risk (opus)     19 reported: 16 accepted, 1 rejected, 2 duplicate, 0 open; 14 found alone (12 accepted)
                         6 run(s), 1,400,000 billed, 233,333 per run, $30.00 over 6 priced run(s), $5.00 per run; 5% rejected, 87,500 billed / $1.88 per accepted
  codex-general          25 reported: 15 accepted, 2 rejected, 6 duplicate, 2 open; 16 found alone (11 accepted)
                         17 run(s), 1,166,386 billed, no cost reported; 9% rejected, 77,759 billed per accepted, $ -
  localllm-qwen          22 reported: 1 accepted, 19 rejected, 2 duplicate, 0 open; 20 found alone (1 accepted)
                         9 run(s) (6 failed), nothing reported; 86% rejected, per accepted withheld under 10 accepted (when: high-risk; left out of 9 round(s))
  panel                  96 reported: 59 accepted, 22 rejected, 12 duplicate, 3 open
                         44 run(s), 3,961,224 billed, $42.07 over 18 of 44 run(s); 24% rejected, 67,139 billed / $0.71 per accepted

Review effort, code and design together: 128 accepted over 28 of 46 recorded round(s); 5,614,101 billed,
  $71.90 over 30 priced run(s); 43,860 billed / $0.56 per accepted
```

each block followed by notes on what its figures can claim. How a round is
told apart, and how its events find its report:

- **A round is a freeze**, named by the first twelve characters of the
  snapshot's sha256 and the `round_id` it was given. The same tree or plan
  frozen twice repeats the sha and is two rounds. A `--only` re-run and both
  runs of a `--surrounding` pair are one round: every event of it adds its
  cost, and the findings and triage are the last run's.
- **An event with a `round_id`** matches the report of exactly that round.
  One recorded before events carried it matches the report of its sha only
  when there is exactly one; two reports of one sha are two rounds, and taking
  the newer would pin the old round's cost on the new round's findings. An
  event whose reviewer entries carry no snapshot stamp matches the live report
  when their iterations agree and nothing more certain has taken it.
- **A round with no report to read is left out of every figure, its cost
  included**, so the cost and the findings describe the same rounds. Before
  0.11.0 only a workflow's last round was kept, and the lost rounds reviewed
  the change before its findings were fixed: a rate over what survives is
  biased, and the direction of the bias is not known. The header says how many
  recorded rounds could be read. A round no reviewer returned a review for is
  not a gap, and is not read even when it has a report -- a code round writes
  one whether or not anyone returned, and no reviewer of the round put what is
  in it there. Its runs and cost still count, and the header counts it apart.
- **A finding is counted once per workflow and stage**, by its `key`: one
  nobody fixed comes back in every round. The rounds are taken in the order
  their events were logged, and the last *explicit* triage wins --
  `accepted`, `rejected`, `duplicate`, `needs-investigation`, or anything
  carrying `triage_set_at`. A `needs-triage` without the stamp is the default
  a rebuilt report gives a finding, and does not undo an acceptance; one
  with it is `review triage --status needs-triage` and does. Undecided is
  `open`.
- **Found alone is an upper bound on what dropping the reviewer would lose**:
  reported by that reviewer alone, and not linked in any round, as a possible
  duplicate, to another reviewer's finding with either side triaged
  `duplicate`. A duplicate no candidate link joined is still counted.
- **The accepted count of found alone is split by severity**, as in
  `(12 accepted: 2 high, 8 medium, 2 low)`: the severity is the last one a
  round gave the finding, read without regard to case, a round that gave
  none leaving it as it was, and `other` is any severity but `critical`, `high`,
  `medium` or `low`, a missing one included. Only the severities with a
  finding are listed, most serious first, so the split always adds up to the
  accepted count.
- **Rates are printed from 10 decided findings** (`accepted`, `rejected`,
  `duplicate`), and per-accepted figures from 10 accepted; below that the
  counts stand alone. A per-accepted figure is over the readable rounds only,
  and the unread rounds could move it either way. The cost totals are floors:
  a run that reported nothing adds nothing, and one that reported tokens but
  no price adds no dollars, so a reviewer that prices nothing has no cost per
  accepted rather than `$0.00`.
- **The code and design figures are added only in the last line.** Its
  divisor is an accepted finding, one defect the owner decided to fix
  whichever stage found it, where a per-round figure divides by a round, which
  is a different unit of work for a plan and a diff. The mix of stages still
  moves it, so it is read beside the two stage blocks.
- **A conditional reviewer's cost line ends with its condition** and how many
  of the rounds whose cost is in it sat out, so "ran N, left out of M" says
  whether the condition is doing its job. A round is sat out once however
  many events it has, and not at all when one of them -- a `--only` re-run,
  say -- ran the reviewer. A reviewer left out of every round still gets a
  row, its counts zero. A round sat out has no run, so its cost per accepted
  is not diluted by it. A role a round had nothing for counts the same way,
  with `when` showing `relevance`; design rounds count too, once their events
  carry an `optimization` block. Events from before conditional reviewers, and
  design events from before that block, record none.
- **A seat that ran its `high_risk_model` gets a row per model slot** under its
  own two lines, `usual` then `high-risk`, each with its runs, cost, cost per
  run, findings and rates, the thresholds applied to each slot alone. A seat
  that only ever ran its usual model adds no rows. A run's slot is the one its
  entry recorded in `model_slot`; an entry without one, every run from before
  the high-risk model included, is `usual`. The slot is the seat's configured
  slot at the time, not a model: the label names the models the slot ran,
  `usual (sonnet x6, opus x4)` when it ran several, as a usual slot did across
  a change of preset. A finding counts for the slot of the run that first
  reported it, each reporter of a merged finding for its own; a reporter with
  no run in that round counts as `usual`. When two events of one round ran a
  seat on different slots (`--high-risk` on a `--only` re-run), each run's
  cost goes to its own slot and the findings to the later one that reviewed:
  a run that failed or timed out returned none. A label wider than the column
  goes on a line of its own above its figures.
- **A slot that ran several models gets a row per model** under its own two
  lines, indented two more spaces, most runs first, with the same figures and
  the thresholds applied to each model alone. A seat that only ran its usual
  slot gets the model rows directly under its own two lines, with no `usual`
  row, which would repeat them. A slot that ran one model adds no rows. A
  run's cost goes to the model it recorded; a finding counts for the model of
  the run that first reported it, chosen as its slot is, and never for a
  model a later round recorded. `?` is a run with no model recorded, and also
  a finding whose first-reporting round had no run of the reporter or a run
  with no model, so a slot can have a `?` row that holds findings and no runs.
  A `?` entry made only of failed runs that reported nothing prints no row,
  does not count as a model and is left out of the slot's label, so a seat
  that ran one model and had such a failure adds no rows; `--json` keeps it
  in `per_model` and `by_model`.

It says what review bought, not whether review got worse. A higher cost per
accepted finding is what better code under review looks like, and also what a
reviewer that has started missing defects looks like, and also what a price
rise looks like; the figure cannot tell the three apart.

A stage with no report to read prints no block. In `--json`, `scorecard` is
always present, with `code`, `design` and `total`. Each stage has
`rounds_recorded`, `rounds_read`, `rounds_unreviewed`, `rerun_rounds` (the
`--surrounding` pairs among the rounds whose cost is in), `workflows_read`,
`findings`, `reviewers` (by id) and `panel`. A reviewer carries `runs`,
`failed_runs`, `measured_runs`, `priced_runs`, `billed_tokens`, `cost_usd`,
`billed_per_run` (over the measured runs), `cost_per_run` (over the priced
runs), `reported`, `accepted`, `rejected`, `duplicate`, `open`, `alone`,
`alone_accepted`, `alone_accepted_by_severity`, `rejection_rate`,
`billed_per_accepted` and `cost_per_accepted`, the per-run pair `null` with
nothing to divide by and the last three `null` below their threshold.
`alone_accepted_by_severity` always holds `critical`, `high`, `medium`, `low`
and `other`, zero where nothing was found, and adds up to `alone_accepted`. A reviewer some counted round
recorded as conditional also carries `when` (`high-risk`, `paths` or
`relevance`, from the latest such round) and `left_out_rounds`. Every reviewer
carries `models`, keyed by slot (`usual`, `high-risk`) and holding only the
slots it ran or reported on -- `{}` for a seat that never ran: each slot has the
same figures as a reviewer without `when` and `left_out_rounds`, plus
`by_model`, its runs counted by the model each one ran, and `per_model`, keyed
by model (`?` for none recorded), each entry with the slot's figures without
`by_model` and `per_model`. `per_model` is there even when the slot ran one
model, though the text prints no model rows for it. `panel` and `total` are
the same as a reviewer without `alone`, `alone_accepted`,
`alone_accepted_by_severity` and `models`, a finding reported by two
reviewers counted once. `total` also sums the four
round counts.

When every round escalated, the report says so outright: the level as
configured never applied, and the patterns that did it are named. A dial
escalated out of existence on every round and a dial that never fires look
identical in a count, and only the pattern says which -- `*.tf` matches
constantly in an infrastructure repository, and `optimization.high_risk_paths`
is the setting to narrow.

The saving is an estimate and says so. What a refused round *would* have cost
cannot be known -- it did not happen -- so the figure is the mean of the rounds
that did run in the same repository, which is the closest honest stand-in.

A round recorded with no test result is reported too. The gate reads what
`state record test ok|failed` wrote, so a round where nothing was written had
nothing to act on and cannot have fired -- which is a different thing from a
level that had no effect, and the two are easy to confuse from the totals alone.

### Architect revisions

What revising the plan cost, split by whether the revision continued the
architect's session (`resumed`, from `run architect --resume`) or ran fresh.
Per workflow, only architect runs whose `--output` was that workflow's plan
count: the first that succeeded and answered is the initial design, and every
one after it is an attempt at a revision. Each revision is measured as its
cost against its own workflow's initial run, because plans differ in size far
more than the two kinds of run differ; an initial run that reported no cost
above zero (the mock reports `0.0`) gives no ratio. A group's line counts the
completed revisions, the mean ratio, and the ratio per completed revision
counting what the failed attempts on the way cost:

```
Architect revisions (cost against each workflow's initial design run):
  resumed: 3 revisions (3 priced, 3 with ratio) cost ratio to initial 0.21 mean, 0.27 per completed incl. 1 stalled + 0 rejected + 0 failed attempts (0 priced)
  fresh: 1 revisions (1 priced, 0 with ratio) cost ratio to initial n/a (initial run has no usable cost); 0 stalled + 0 rejected + 0 failed attempts (0 priced)
  --resume ran fresh because:
    no earlier architect run in this workflow x2
```

The reasons are counted as the fixed phrases `run --resume` records. The block
is printed whenever there is an attempt, with or without review rounds, and not
at all otherwise. In `--json` it is `architect_revisions`: `attempts`,
`resumed` and `fresh` (each with `runs`, `measured_runs`, `priced_runs`,
`ratio_runs`, `billed_tokens`, `cost_usd`, `cost_ratio_sum`,
`duration_seconds`, `context_runs`, `context_tokens`, the means
`billed_per_run`, `cost_per_run`, `cost_ratio_mean`, `duration_per_run`,
`context_per_run`, `failed_attempts` and `cost_per_completed_ratio`), and
`fallbacks` (`total`, `reasons`). The context figures count every run whose
CLI reported its context: Claude's, and agy's (the last model step's
`input_tokens + cache_read_tokens`); Codex reports none.

## progress

| Command | Description |
| --- | --- |
| `progress record <stage> --signature <text> [--json]` | Record what a stage produced. Identical consecutive signatures mean the last attempt changed nothing, and the command says to stop. |

```bash
dev-orchestra progress record test --signature "3 failed: test_totals, test_discount, test_coupon"
```

Reviews register their own signature automatically, from the set of open
findings.

## workflow

Artifacts live in `.ai/workflows/<id>/`, one directory per workflow, so two
sessions in the same checkout no longer share a plan, a report, a budget or a
round counter. The id is resolved per command, in order, from `--workflow`,
`DEV_ORCHESTRA_WORKFLOW`, the host's session id (hashed to twelve characters),
`current.json`, and finally a new id. `workflow show` says which rule answered.

A path written against the container is resolved inside the workflow:
`--output .ai/plan.md` means the plan of *this* workflow. Paths outside `.ai/`,
and paths that already name a workflow, are used as written. Only arguments
are resolved: a file written by hand or a shell redirect goes where its path
says, so put those under `workflow show`'s `Artifacts:` directory (`dir` in
`--json`), for example `review run --progress >
"<Artifacts>/execution/review-run.log" 2>&1`, quoted because the path may
hold a space. A `--prompt-file` whose resolved
path is missing but which exists as written says so in the error.

This separates the artifacts, not the working tree: one checkout has one set of
files, and the reviewers read `git diff` of it. For work that really runs at
the same time, give each workflow its own worktree (`git worktree add ../x x`),
which is a different root and therefore a different `.ai/`.

Workflow directories are never pruned. The first command of a new workflow
notes, once and on stderr, the other workflows that have not been active for
`workspace.stale_notice_days` days (default 30; `0` turns it off). A workflow
with a stage in flight is not named. Nothing is deleted: `workflow remove` is
still the only thing that deletes a workflow.

| Command | Description |
| --- | --- |
| `workflow list [--json]` | Every workflow here, most recently active first, marking the current one and any stage in flight. |
| `workflow show [--json]` | Which workflow this command is in, where its artifacts are, and which rule chose it. |
| `workflow use <id>` | Remember an id for this directory (`current.json`). For hosts that export no session id; a host that does export one still wins. |
| `workflow remove <id> --yes [--force]` | Delete one workflow's artifacts. Refuses without `--yes`, and refuses the workflow you are in. Also refuses (exit 2) a workflow with a stage in flight, or with a detached job under its `jobs/` that has not finished (one whose worker is gone is marked `abandoned` first and does not count, nor does one still recorded as starting, with no worker pid, five minutes after it was started), since a worker that finishes after the delete writes its state back into an otherwise empty workflow. Recent activity alone is no reason: a workflow finished a minute ago is deleted. `--force` deletes it anyway, for a mark a crashed stage left behind. A delete stopped part way, e.g. by a file another process holds open on Windows, exits 1 and says how many files are left. |
| `workflow accept [--note "<the user's words>"] [--json]` | Record the user's acceptance of the working tree as it is now: its git tree id (untracked files included, ignored ones and `.ai/` left out), HEAD (`null` with no commits) and the note, one line, redacted. Run it only after the user said yes in conversation. Prints `accepted tree <id> for workflow <id>`; a re-accept replaces the record and adds `replaces the acceptance of tree <id> at <time>`. A `Reviewed:` and a `Tested:` line say how the tree compares with the last reviewed snapshot and with the tree the tests were last recorded on: the same, the same except orchestrator/config files (listed), the files changed, or unknown with the cause. A difference is printed, never refused. The record is written under this workflow's folder (`<workspace.dir>/workflows/<id>`), so where that folder is tracked the tree changes right after; `status` and `workflow check-accepted` leave that folder out for that reason. Text lists stop at 20 paths, then `and N more`; `--json` lists them all -- [json](json.md#workflow-accept). Exit 2, with nothing recorded, outside a git repository, when git cannot write the tree, for a note with a line break, while a submodule has uncommitted or untracked changes inside it (named), or when git cannot check the submodules. |
| `workflow check-accepted <rev> [--json]` | The merge gate: exit 0 only when `<rev>`'s tree id is exactly the accepted one, or differs from it only under this workflow's folder (`<workspace.dir>/workflows/<id>`), where the acceptance record itself is written (`matches the accepted tree <id>`). A project config file, a Project definition and any other file under the workspace still count. Anything else -- the branch updated with main, rebased, or any file changed -- exits 1 with `differs from the accepted tree in N file(s):` and the paths (20 at most, then `and N more`), or `could not list the files (git)` when git cannot diff the trees (e.g. the accepted tree was pruned). With no acceptance recorded it exits 8, `no acceptance recorded for workflow <id>: ask the user, then workflow accept` on stderr and nothing on stdout, with or without `--json`. A `<rev>` that starts with `-` or names no tree exits 2. `--json`: [json](json.md#workflow-check-accepted). |

## state / summary

| Command | Description |
| --- | --- |
| `state show [--json]` | The recorded stage events for this project. |
| `state record <stage> <status> [--detail k=v …]` | Append a stage outcome (for stages not run through `run`). `state record test ok\|failed` is what the review gate reads; record a re-test the same way. For `test` and `re-test` the status is `ok` or `failed` and nothing else (exit 2), since the gate would read any other word as a pass. `--detail` cannot set `stage`, `status` or `at`, the event's own fields (exit 2). With `review.start_before_tests` on, a `test` or `re-test` result also records `tree`, the working tree as a git tree object, which `--detail` cannot set (exit 2). The stage `workflow_acceptance` is refused (exit 2): the acceptance is recorded by `workflow accept` only. |
| `summary [--json]` | The end-of-run stage + model summary, including `design_approval` once a plan was approved. `--json` holds `stages`, `counts` and `tokens`, and what the text shows besides ([json](json.md#summary)). An `Instructions:` block lists the standing instructions in force, one indented line each, only when there are some; `--json` always holds `instructions`. With an acceptance recorded, an `accepted` line under `Workflow:` reads `tree <id>, working tree matches`, `changed (N file(s))` or `not comparable`, and `--json` carries `acceptance`. When the workflow has a completed code review and no acceptance is recorded, one line `Acceptance: not recorded -- on the user's yes, workflow accept --note "<their words>"; before a merge, workflow check-accepted <rev>` stands just before `Resume:`; workflows without a code review keep their text unchanged, and `--json` is not changed by it. |

## project

How to run a Project -- splitting, decisions, acceptance -- is in
[project.md](project.md); `project init`, `project show` and `project task
start` end their text with that pointer, `How to run a Project:
references/project.md`, and `status` names it once a Project exists. Until
the first Project exists, this is the only pointer to it.

Experimental: the commands, their output and the files they write may change
in a later release. A Project is a goal broken into tasks. Its definition --
`project.md` and one `tasks/<task-id>.md` per task -- is kept in
`<workspace>/projects/<id>/`, or in `projects.dir` when that is set; the
Project's local `state.json` always stays in the workspace. `project init` and
`project task new` write the definition; `project list` and `project show`
only read; `project task start`, `link` and `report`, and the decisions
(`confirm`, `accept`, `reject`, `send-back`, `hold`, `resume`), write only the
Project's `state.json` and the active record, `<workspace>/project-active.json`. None of
them writes a workflow's files or `current.json`, and the global `--workflow`
is not used: `--project` names the Project, and may be left out when there is
exactly one.

| Command | Description |
| --- | --- |
| `project init <id> [--title <text>] [--json]` | Create `project.md` for a new Project: the title (default: the id), `created_at`, and a body with `## Goal` and `## Roadmap`. Refuses (exit 2, nothing written) an invalid id, an id that already has a definition or local state, and a configuration `config validate` refuses. While the definitions are kept in the workspace (no `projects.dir`), one line goes to stderr, with or without `--json`: `note: the definition is in <dir>/; deleting the workspace (<workspace.dir>) deletes it. Set projects.dir to keep definitions elsewhere (config set projects.dir <dir>).` `--json`: [json](json.md#project-init). |
| `project list [--json]` | Every Project here, with its status, its tasks counted by stored state, and how many drift and unreadable entries `project show` would list. Of the workflows it reads only their listing, as `workflow list` does. `--json`: [json](json.md#project-list). |
| `project show [--project <id>] [--json]` | Each task's state, which tasks can start next (with `project task start <task-id> --project <id>`), which wait on you and for what, the files and records that could not be read (the active record included), and the drift between the definition, the local state and the workspace. The linked workflows are read strictly read-only. A task whose file differs from the one hashed by its last confirmation (or a resume or hold since) gets the line `changed since confirmed (the task file differs from the one confirmed)`; it stays confirmed. `--json`: [json](json.md#project-show). |
| `project task new <task-id> [--project <id>] [--title <text>] [--depends-on <task-id>]... [--json]` | Add `tasks/<task-id>.md`: the title (default: the id), `depends_on`, and a body with `## What and why` and `## Done when`. `--depends-on` takes one task per flag; repeat it, and a task named twice is kept once. A dependency not defined yet is accepted, with one `note:` on stderr, and shows as drift until it is. Refuses (exit 2, nothing written) an unknown Project, one whose `project.md` cannot be read or is of another format, an invalid id, a task that already exists (or whose file could not be read), a task that depends on itself, a Project that already holds 500 tasks (`Project <id> already has <n> tasks, the most it can hold; nothing was written`), and a configuration `config validate` refuses. `--json`: [json](json.md#project-task-new). |
| `project task start <task-id> [--project <id>] [--force] [--json]` | Link a new workflow, `<project>.<task>-<n>`, to a `ready` task, or to one sent back with no workflow started since: `n` is one more than the highest of the task's own, skipping a folder that is already there. On the task's first start it records `base_commit` (the `HEAD` commit, `null` with no commit yet), and the working tree must be clean outside the workspace and `projects.dir` (`uncommitted changes outside the workspace: ...`; commit, or `git stash -u`). It takes the active record and prints the next step: continue in a new session, giving every command `--workflow <id>` (see [Continuing in a new session](workflow.md#continuing-in-a-new-session)), then run `project task report`. It makes no workflow folder: until that workflow runs, `project show` notes it as not started yet, not as drift. After a send-back, the first step is the reason given, `Sent back at <time>: <note> -- put this reason into the next request ...`, and `--json` carries it as `send_back`; a stored note that is not one line of at most 2000 characters without control characters is left out, with a note saying why. `--json`: [json](json.md#project-task-start). |
| `project task link <task-id> <workflow> [--project <id>] [--force] [--json]` | Attach a workflow started by hand, of any valid id, to a task, as its current workflow. The workflow must be in the workspace, not be reached through a link, not be linked to any task of any Project, and, when its id has the form `<project>.<task>-<n>`, name this task. A `ready`, sent-back or `running` task gets it as a new current workflow (the earlier ones stay linked) and the active record is taken; a `draft` task gets it linked and stays a draft, without the active record. On the first link it records `base_commit`; a dirty tree is allowed. `--json`: [json](json.md#project-task-link). |
| `project task report <task-id> [--project <id>] [--summary <text>] [--pr <url>] [--force] [--json]` | Copy the current workflow's result into the task's `results`: tokens and cost, the code review's findings counted as accepted, rejected and other, the files changed since `base_commit` (up to 200, with the total), the working tree's tree id and `HEAD`. It marks the workflow reported, so the task awaits acceptance, and releases the active record it held (a newer one is left as it is). `--summary` is one line of at most 2000 characters, with no control character, stored with credentials redacted; `--pr` is an `http` or `https` URL with no user info, query, fragment or credential. The workflow must have run (`has not started yet`), not be reached through a link, and the decision's time must have passed. When the active record cannot be released after the result is recorded, it still exits `0`, with a warning naming the file to delete. `--json`: [json](json.md#project-task-report). |
| `project task confirm <task-id> [--project <id>] [--note <text>] [--json]` | Confirm a `draft` task: it becomes `ready`. Records the task file's hash. `--json`: [json](json.md#project-task-confirm). |
| `project task accept <task-id> [--project <id>] [--json]` | Accept an `awaiting-acceptance` task: it becomes `done`. Only when its current workflow's `workflow accept` record, the last report's tree and the working tree are the same tree; exit `8` with no `workflow accept` recorded, with the step to run. Records the tree and the workflow; the human's words stay in the workflow's record, so it takes no `--note`. Releases the active record when this task holds it. `--json`: [json](json.md#project-task-accept). |
| `project task reject <task-id> [--project <id>] --note <text> [--json]` | Reject a `draft`, `ready`, `awaiting-acceptance` or `on-hold` task, with the reason. A `running` task is reported or held first. Records the task file's hash and releases the active record when this task holds it. `--json`: [json](json.md#project-task-reject). |
| `project task send-back <task-id> [--project <id>] --note <text> [--json]` | Send an `awaiting-acceptance` task back, with the reason: it is `running` again, and the next `project task start` takes a new workflow and shows the reason. Records the report's tree (`null`, with a note, when the report holds none). The active record is not taken. `--json`: [json](json.md#project-task-send-back). |
| `project task hold <task-id> [--project <id>] --note <text> [--json]` | Put a `ready`, `running` or `awaiting-acceptance` task on hold, with the reason. Records the task file's hash and releases the active record when this task holds it. `--json`: [json](json.md#project-task-hold). |
| `project task resume <task-id> [--project <id>] [--note <text>] [--json]` | Resume an `on-hold` or `rejected` task: it becomes `ready`, and its next start takes a new workflow. Records the task file's hash. `--json`: [json](json.md#project-task-resume). |

Each task has a stored `state`, worked out from the definition and
`state.json` alone: `draft` (not confirmed), `ready` (confirmed, no workflow
started since), `running`, `awaiting-acceptance` (reported), `done`
(accepted), `rejected` or `on-hold`. `shown` is what to read: the same, except
that a `running` task shows `waiting-for-answer` while its workflow has a plan
approval pending or design questions open, `awaiting-report` when `status`
says to stop and report, or `no-activity` while a stage of it is in flight
with its process gone or well past its deadline (a task sent back with no
workflow started since stays `running`, and is offered as next); and a `ready` task shows
`blocked` while one of its dependencies is not `done` (not accepted, rejected,
undefined, unreadable, or in a cycle). `awaiting-report` is not worked out
yet: a running task carries a hint to check with `dev-orchestra --workflow
<id> status` instead. A task whose older workflow still has a live stage
running is not offered as next until that run ends. A record in `state.json`
that cannot be used -- a decision of an unknown kind, or a time not written as
`YYYY-MM-DDTHH:MM:SSZ` -- is not acted on: the task's notes say why, and it is
listed as unreadable.

`project task start`, `link` and `report` need git. Before they write, they
look, read-only, for a run that may still be going: a job, a stage in flight
or a unit `running` in any workflow (for `report`, in the current one). A run
that may still be going refuses (`may still be running`, `is in flight`,
`unit <name> is running`, with the `jobs` or `units` command to wait for or
cancel it). A workflow whose `state.json`, `execution/units.json` or job file
cannot be read, is not a mapping or is a link refuses with `whether it runs is
not known`, and so does a stage more than 1.5 times past its deadline whose
process is still there (it may be at work again after the machine slept);
`--force` goes on all the same and lists those in `notes` and on stderr. `--force` overrides nothing else: not a live run, a dirty tree, a busy
lock or the active record held by another task. The active record names one
task at a time; another task holding it refuses (`P/T`), the same task may
start again. A lock another `project` command holds refuses (`another project
command holds ...; try again`); nothing is written unlocked. A decision whose
time is later than now refuses (`check the clock`).

The decisions -- `confirm`, `accept`, `reject`, `send-back`, `hold` and
`resume` -- each make one write: they replace the task's `decision` and add
the same entry to its `decision_history`, `kind`, `at`, `by`, `note`, the task
file's hash (`task_hash`, of the file with CRLF and CR read as LF) or the tree
(`tree`), and `workflow` (the current one, or `null`). The checks come in this
order, and the first that fails refuses with nothing written: `--note` (exit
2: required for `reject`, `send-back` and `hold`; one line, no control
character, at most 2000 characters counted before credentials are redacted;
stored redacted); the Project and the task (2); an unattended run, `CI` or
`DEV_ORCHESTRA_UNATTENDED` set as for `design.require_approval` (8: the task
stays waiting on a human, whatever its state); the task's stored state (2,
naming it and the decisions it takes; a `running` task is reported or held
before it is rejected, and one sent back is started or held first); the clock
(2 when now is before the last decision or the current report; the same second
is allowed). A decision that would land in another state, because a workflow
was linked in the same second, refuses (2) with `run the command again in a
second`. `by` is `model` when a host session variable (`DEV_ORCHESTRA_SESSION`,
`CLAUDE_CODE_SESSION_ID`, `CODEX_SESSION_ID`) is set, otherwise `human`.

`accept` refuses (2) a report with no valid tree (send the task back), a
workflow not in the workspace or reached through a link, a `state.json` that
cannot be read, a `workflow accept` record of another tree (accept again on
the reported tree), dirty submodules (`uncommitted changes inside
submodule(s): ...; commit them first`, or `git could not check the
submodules`), and a working tree that is not the reported one: the paths are
listed, those under `projects.dir` or the workspace apart as `Project
definition files edited after the report`; put only those files back as they
were reported (the message gives the `git restore --source=<reported tree>`
command; `git stash -u` or a `git checkout` would also take away what was
reported before it was committed), or send the task back and start and report it again -- a reported
task cannot be reported again. Under the state lock it reads the record, the
submodules and the working tree once more; a change refuses (2) with `changed
while accepting: ...`. A task file changed since the confirmation, `by:
model`, and a `workflow accept` record without a note are notes, never
refusals. Every decision lists the tasks that depend on this one, as `project
show` reads them (whether each can start now agrees with its `next`); the
other tasks' records are never written, so a task waiting on a rejected one
shows `blocked`.

These commands keep records; they do not authorize anyone. `by` is a label
the environment decides, `DEV_ORCHESTRA_UNATTENDED=0` turns off the exit 8,
and `workflow accept` is open to whoever runs it, a model included. A decision
a model made shows as `by: model` in the command's output and its `notes`, and
in `decision_history`. Before a merge, `workflow check-accepted <rev>`, run with
the task's `--workflow <id>`, stays the check.

Exit codes: `0`, also when `project list` or `project show` finds drift,
unreadable files or a missing definition; `2` for a refusal, an unknown or
invalid `--project`, no Project at all, or several when `--project` is left
out (each listed); `8` when `project task start`, `link` or `report` finds the
task waiting on you -- a draft to confirm, dependencies to accept, or a task
that is `on-hold`, `rejected`, `awaiting-acceptance` or `done` -- with what to
do, when a decision command runs unattended, and when `project task accept`
finds no `workflow accept` recorded. Text output shows every value read from a file with control
characters as `?`, cut to 200 characters; paths are relative to the
repository root, except a `projects.dir` outside it.

## agent

Experimental: the commands and their output may change in a later release.
Every seat of the configuration is shown as an agent: the four run roles and
their tiers, the code panel, the design panel that runs (a copy of the code
panel when none is set), and the judges whose blocks are set. Both commands
read the configuration unvalidated, as `doctor` does, and write nothing: a
configuration `config validate` refuses still lists every seat it can read
(exit `0`), and one that does not parse exits `2`.

| Command | Description |
| --- | --- |
| `agent list [--fast] [--json]` | One line per seat: `<id>  <does>  <provider>/<family>/<version>  <specialty>  <permission>`, then, for a read-only seat, `: ` and how its read-only runs are held, then the reviewer's marks as `reviewer list` prints them (`(when: …)`, the high-risk model, `(relevance: …)`, `(extra: <layer>)`), and `(from the code panel; when conditions ignored)` for a design seat copied from the code panel. Notes go to stderr as `note: <line>`. `--json`: [json](json.md#agent-list). |
| `agent show <id> [--fast] [--json]` | Every field of one seat: `Name`, `Kind`, `Does`, `Specialty`, `Model` (with `(resolved: <model>)`, or how it did not resolve), `Candidates` (a role's tiers, a reviewer's high-risk model), `Permission`, `Read-only enforcement`, `Timeout`, `Budgets`, `Instructions` (each source as `status` lists it, never the text), `Options` (names only), and `When` and `Origin` for a reviewer, `Of` for a tier. An unknown id exits `2` with `unknown agent '<id>'; close: <ids>`; a bare name such as `architect` suggests `role:architect`. `--json`: [json](json.md#agent-show). |

**Ids.** `role:<role>` (`orchestrator`, `architect`, `implementer`,
`review_fixer`); `tier:<role>.<tier>` for a run role's `model_tiers` entry
(judges take no tiers); `code-reviewer:<name>` and `design-reviewer:<name>`;
`judge:risk_judge` and `judge:units_judge`. A reviewer's name is its configured
id when that is a valid one; a missing, empty, non-string or invalid id gives
`#<place>`, its 1-based place in the panel as `reviewer list` numbers it, and
a second seat with the same id in one panel gets `#<place>` appended
(`code-reviewer:claude-general#3`). `#` is in no valid id, so a made name
never takes a configured one; an id that is not used is never shown.

**What is asked.** Without `--fast`, each provider is detected once, each
seat's model is resolved as `doctor` resolves it, and the read-only report is
read when the CLI is installed or the report is static. `--fast` has the same
meaning as for `doctor --fast`: no model is resolved (`not-checked`) and no
CLI is started, but each adapter is still built, and an adapter whose report
is static has it read. A seat on any other adapter shows `not checked
(--fast)`, and a seat the project file put on such a provider is not judged
until a live check: whether it is refused shows only without `--fast`, as on
the run path. A seat whose `options.args`, or whose provider with a static
warned report, comes with the project file is refused in both modes, with the
message `config validate` gives.

**What is shown.** The values read from the files pass through the same
redaction the logs use, which strips only credential-shaped strings (`sk-…`,
`gh*_…`, JWTs, `bearer …`, and `api_key`, `access_token`, `refresh_token`,
`authorization` or `secret` followed by `=` or `:` and 12 or more characters);
any other secret in a shown field is shown. Instruction text, option values
and an unused reviewer id are never shown, and a value that should be a string
and is not shows as `[invalid]`. An instructions `file:` outside the
repository, or reached through a link, is not read.

## Environment variables

| Variable | Effect |
| --- | --- |
| `DEV_ORCHESTRA_CONFIG` | Use this exact file as the global config layer |
| `DEV_ORCHESTRA_HOME` | Use this directory instead of the platform config directory |
| `DEV_ORCHESTRA_WORKFLOW` | The workflow to use, ahead of any host session id |
| `DEV_ORCHESTRA_SESSION` | A session id to derive the workflow from, for hosts that export none |
| `DEV_ORCHESTRA_NO_USER_PROVIDERS` | Set to `1` to skip the user adapters in `<config dir>/providers/` (see `references/providers.md`) |
| `DEV_ORCHESTRA_MOCK_DIR` | Canned responses for the mock provider |
| `DEV_ORCHESTRA_MOCK_RESPONSE` | Inline canned response for the mock provider |
| `DEV_ORCHESTRA_MOCK_FAIL` | Make mock runs fail (`1` = all, otherwise a prompt substring) |
| `DEV_ORCHESTRA_MOCK_ACTIVITY` | Tool lines a mock run reports to a job's activity or `review run --progress`, `\|`-separated; `<substring>=>line` only for a prompt containing the substring |
| `CODEX_HOME` | Respected when locating the Codex CLI's config and credentials |
| `CLAUDE_CONFIG_DIR` | Where Claude Code's user settings are, for `hooks install` and the commands that install or remove the hooks |
| `DEV_ORCHESTRA_TEST_ASSUME_NO_CLI` | Test-only, and no longer needed: the tests always hide the provider CLIs and never start one. Still accepted; changes nothing |

## Troubleshooting

Start with `dev-orchestra doctor`; `doctor --json` gives a machine-readable
version of all of this.

| Symptom | Cause and fix |
| --- | --- |
| `Source: built-in defaults, fitted as preset standard` | No config file yet; the built-in `standard` preset fitted to the installed CLIs is in force. `dev-orchestra config setup`, or `config setup --preset <name>`. |
| `note: no config file; running preset standard …` | The same, from `run` and `review run`; a new workflow also prints the whole configuration once. |
| `codex: … does not vouch for …` | A family this Codex CLI does not offer. Check `dev-orchestra model list`, use `recommended-coding`, or pin an exact id. |
| `claude: cannot resolve model family 'x'` | Not an advertised alias. `dev-orchestra model list`. |
| `Installed: no` | The CLI is not on PATH. Install it yourself; the skill will not. |
| `(stored at …\Packages\…)` after a path | This is the Microsoft Store Python: Windows keeps the files it writes under your AppData in its package folder, where Explorer, editors and other Pythons do not see them. Use a python.org Python (`py`), or set `DEV_ORCHESTRA_HOME` to a trusted folder you control outside `%USERPROFILE%\AppData` and outside any project checkout, then copy only `config.yaml` there. `doctor` has the details, and `references/configuration.md` ("Where it lives") the rest. |
| `Failed to authenticate` from a delegated CLI | Log in with that CLI directly (`claude`, `codex login`). `doctor` reports credential *presence*, not validity. |
| `review snapshot` says empty | Nothing changed vs `HEAD`. Use `--base <rev>`, or check the implementation ran. |
| `not a git repository` | Snapshots need git. `git init`, or review a committed repo. |
| One reviewer failed | Expected to be survivable. The workflow's `reviews/consolidated.md` gives the reason. |
| The implementer cannot run tests | `acceptEdits` auto-approves edits, not shell commands. Allow-list the command in the project's own CLI settings, or set `implementer.options.permission_mode`. |
| Two findings are obviously the same | Auto-merge is conservative by design. Check the "Possible duplicates" list and triage one as `duplicate`. |
| Reviews never finish | Lower `review.timeout_seconds`, or use `--sequential` to see which reviewer hangs. `review.timeout_seconds` bounds reviewers only; a role's `run` has `run.timeout_seconds.<role>`. |
| `… hit its Ns deadline (run.timeout_seconds.<role>, …) and was killed` | The run needed longer than its role's deadline. Raise it for one run with `--timeout`, or for good with `config set run.timeout_seconds.<role> N`. |
| Config parse error | The built-in YAML parser rejects anchors, aliases and block scalars. Simplify, or install PyYAML. |
| `—` appears as `\u2014` | The console cannot encode it -- cp932 on Japanese Windows, for instance. The character is escaped rather than dropped or fatal. `chcp 65001`, or `PYTHONIOENCODING=utf-8`, shows it properly. |
| Japanese is garbled when PowerShell captures the output (`$x = dev-orchestra ...`, or a pipe to another command) | A pipe or a file is written in UTF-8 on Windows, which is what Git Bash and Claude Code's Bash tool read. PowerShell, 5.1 and 7 alike, reads captured output in `[Console]::OutputEncoding`, which is the ANSI code page unless set otherwise. Set `[Console]::OutputEncoding = [Text.Encoding]::UTF8` in PowerShell (in your profile, to keep it), or set `PYTHONIOENCODING=cp932` (your code page) for the old output. Output shown on the console is not affected. |
