# Contributing

Thanks for helping. This project has a small surface and a few firm rules —
most of them exist to keep it working as the underlying CLIs change.

## Two lines of development: 1.x and 2.0

`main` is dev-orchestra 2.0, under development. It is not installable: the
plugin manifests, the skill and the installers are gone from it until 2.0
brings them back. The package is `scripts/orchestra/`, the entry is
`python scripts/dev_orchestra2.py` (or `bin/dev-orchestra2`), and its
commands are the stages of one workflow (see "Trying 2.0 during development"
below). 2.0 keeps its own config
home (`dev-orchestra2`, moved by `DEV_ORCHESTRA2_HOME`; the global file is
named by `DEV_ORCHESTRA2_CONFIG`), its own hook relay and its own settings
backup, so it can sit beside an installed 1.x. Every environment variable it
reads has its own `DEV_ORCHESTRA2_` name: `DEV_ORCHESTRA2_HOME`,
`DEV_ORCHESTRA2_CONFIG`, `DEV_ORCHESTRA2_WORKFLOW`, `DEV_ORCHESTRA2_SESSION`,
`DEV_ORCHESTRA2_DELEGATED`, `DEV_ORCHESTRA2_NO_USER_PROVIDERS` and the mock
provider's `DEV_ORCHESTRA2_MOCK_*`. None of 1.x's `DEV_ORCHESTRA_*` is read,
so a value exported for 1.x does not steer 2.0. The test suite's own
`DEV_ORCHESTRA_TEST_*` are read by the tests, not by 2.0. A workflow
directory 2.0 uses holds a `.dev-orchestra2` file: 1.x makes the same
directory for the same session, and 2.0's reply-language hook counts only a
directory with that file in it.

1.x lives on the `1.x` branch, which is the default branch and what users
install. **A fix for 1.x lands on `1.x` first**, as its own pull request
there; it is then ported to `main` where the code it touches still exists,
with the 1.x pull request named in the port's description. Never fix 1.x only
on `main`.

`main` must not import the 1.x package `orchestrator`: the tests block it,
and `tests/test_isolation.py` scans for it. A test that left `main` with 1.x
is listed in `tests/removed_from_main.txt`, which `tests/port_accounting.py`
checks against the release it came from.

## Trying 2.0 during development

The stage commands and the skill, `skills/dev-orchestra2/SKILL.md`, can be
tried from a checkout of `main`, in a scratch repository of your own rather
than in this one:

- Put the checkout's `bin/` on `PATH` (`export PATH="$PWD/bin:$PATH"` from the
  checkout); `dev-orchestra2 --version` then answers. On Windows the wrapper is
  `bin/dev-orchestra2.ps1`.
- Link `skills/dev-orchestra2` into the scratch repository's
  `.claude/skills/`, and keep the link untracked (`.git/info/exclude`). The
  skill has `disable-model-invocation: true`, so it runs only when you type
  `/dev-orchestra2`. It is not in this repository's `.claude/skills/`, so a
  session here never loads it, and no manifest ships it until 2.0 does.
- The global 2.0 config must give the argv lists `test` runs: `tests.commands`
  for every repository, or an entry of `tests.repositories` for one. `start`
  refuses without either, and a project file's value is ignored.
- The writing stages, `implement` (each of its units included) and `fix`, run
  only under WSL, Linux or macOS. On native Windows they refuse.
- `tests.guard: false`, also global only, runs the test commands with the full
  environment instead of the push guard's (which drops `GIT_*`, `*_ASKPASS`,
  `*_TOKEN` and `SSH_AUTH_SOCK`, and refuses git's protocols), and the test
  event records `guarded: false`. This repository's own suite needs it: it
  runs git itself. Neither setting is a sandbox: `test` runs code a role wrote,
  with your credentials within reach.
- Run each workflow under one 2.0 home (`DEV_ORCHESTRA2_HOME`). `start` records
  the cast's digest there and every later stage checks it, so a workflow
  started under one home is refused under another; native Windows and WSL are
  two homes.
- The writing roles are cleared per home: before the first `implement` under a
  home, run `python3 scripts/smoke_live.py --provider claude --role implementer
  --role fixer` (and the same for `codex`). It spends tokens. Leave out
  `--write-record`: that rewrites the committed fixtures under
  `tests/fixtures/smoke_records/` and belongs to the maintainer's
  `--role all` run.
- `triage ID --status accepted` needs a note saying what the fix is to do:
  `--note T`, or `--note-file F` (`-` for stdin) for text that is not one plain
  line; it lands in `handoffs/fix.md` byte for byte. The fix may change only
  the file the finding cites unless `--scope P` (repeatable: a path, `dir/` or
  glob) names others, and `--not T` (repeatable) says what to leave alone. An
  edit outside that set is not applied; `execution/fix/r<N>/scope-exceeded.json`
  lists it by blob. `fix.keep_rejected_content: true`, global only, also keeps
  a redacted copy.
- A code review runs three seats, `correctness`, `callers` and `tests`, unless
  casting adds or cuts one (below), and gives each the callers scope: the sites
  that name what the change edited, found with `git grep` and frozen in
  `reviews/review-scope.json`.
  `review.scope.max_chars` caps it (what is left out is named as cut) and
  `review.scope.exclude` leaves paths out; both are global only. A path only
  the project's `review.exclude` names is searched, and named to the reviewers.
- `fix` ends with the fix check: the `fix_check` seat of `cast.json` reads the
  applied change in your tree and answers for each finding. Its record is
  `execution/fix/r<N>/fix-check.json`, its budget `budgets.fix_check` (3). When
  it needs you, or could not run, `fix` exits 10 with `fix-check` or
  `unreviewed-fix` and names a report; the fix stays applied, only this workflow
  is held, and `stop clear` leads on to `test`.
- `review range A..B` reviews commits already made, with no `start`. The
  reviewers run in a worktree at `B`, made with no filter, hook or external
  diff and with agent configuration, CI files and links that lead out removed;
  the configuration, instructions and cast come from your tree, but of
  `review.exclude` only the global one withholds a file. A range too large for
  one round becomes one workflow per part (`-c01`, `-c02`, ...). The worktree
  goes when the command ends; one left by a killed run or a scope stop is
  listed by `doctor` and removed by the next range review.
- `release sweep --since TAG` needs two available vendors and has no cost cap:
  read the run count it prints first. Triage its findings in the workflows it
  names, then `release check [COMMIT]`: 0, or 9 and the step that fails (10
  under a recorded scope stop). Each perspective needs an answer from two
  vendors, and every workflow's records must verify, so do not edit them by
  hand: a report edited once fails the check until a new sweep. A note says how
  much the cross-change round did not see, another what your `review.exclude`
  withheld: look at that part yourself. A task stopped at its fix check fails
  the last step, also one begun before the tag; clear a stale one with `stop
  clear`. A finding is `c01/F3` to `release fix-check COMMIT --finding` (a
  merged fix, checked by another seat) and to `release defer --note` (your
  decision to release with it open); both take `--since TAG` for a sweep that
  is not the latest. `.ai/releases/<name>/sweep.json` is written for `report
  metrics`; `release check` reads the workflows' own records instead.
- A run that fails for want of a login, a CLI or quota is handed to the seat's
  next `fallback[]` in `cast.json` (a reading run also after a second timeout,
  stall, crash or unreadable reply); each hand-over is a line of
  `fallbacks.jsonl`. `providers.fallback_allow` (the vendors code may be sent
  to; by default every one configured for a role the cast seats) and `providers.preflight` (`start`
  checks each provider's login first; `true` by default) are global only, as
  is `fix.keep_rejected_content`; a project file's value, or a project
  `providers` or `fix` block that is not a mapping, is ignored with a warning.
  `start` prints the allowlist in force, and refuses when an unavailable
  provider (a refused login, a missing CLI, a failed check) would move a seat
  to a vendor the allowlist leaves out and no configured seat already uses.
- `cast.json` changes after `start`, by the CLI alone: `design` and `design
  approve` add the seats the plan's paths ask for, and `review` a `security`
  seat when the real diff touches a high-risk path. Before a stage runs, seats
  are cut until the estimate is within 70% of `budget.issue_usd` (USD, 21 by
  default, global only; a project's value, or a project `budget` block that is
  not a mapping, is ignored with a warning), and a task that has spent all of it
  takes every cut allowed in each later stage. Nothing is stopped for its cost:
  read the `estimate`, `cut`, `INFEASIBLE` and `OVER THE CEILING` lines of
  `status`, and the `review gap` lines before you approve or accept. A project
  file may add to `optimization.high_risk_paths` for these rules, not empty it.
- `drive`, in a background shell, runs each step `next.json` proposes as a
  `--detach` job and waits for it itself, until a step needs you (exits 11 to
  14 besides the stages' own). Its lock, heartbeat, status and log are in the
  2.0 home under `repos/<id>/drive/<workflow>/`; `drive status` reads them,
  and `jobs cancel` on the job it names stops the running step. Its stop
  before `test` (14) covers the listed test-infrastructure files only
  (`protected.TEST_INFRA`): code reached any other way, `tests/*.py` or a
  `sitecustomize.py`, runs with no look first, and `test` is not sandboxed.
  `jobs wait` with no `--timeout` waits until the job's own deadline, which a
  detached stage writes on its job (`deadline_seconds`): every run it may make
  one after another, fallbacks and serial reviewers or unit batches included.

## Getting set up

```bash
git clone https://github.com/istb16/dev-orchestra.git
cd dev-orchestra
git switch main
python -m unittest discover -s tests -t tests
python scripts/dev_orchestra2.py --version
```

No dependencies to install. Python 3.11+ and `git` are enough. Commands here
are written `python`; read it as `python3` where that is the only name the
interpreter has. Linting uses [ruff](https://docs.astral.sh/ruff/) if you have
it (`ruff check .`, then `ruff format .`); CI runs it but will not block on its
absence locally.

CI runs the same tests with `python tests/run_parallel.py -v`, which hands one
test class at a time to a pool of worker processes (`-j N` or
`DEV_ORCHESTRA_TEST_JOBS` sets how many; the default is the CPU count up to
4). It is optional locally and the command above stays the reference. Classes
from different modules run at the same time, so a test class that does not
derive from `IsolatedCase` must not write outside its own temporary
directory, change the working directory, or leave the environment changed.

To run a few modules rather than the whole suite, name them with `-p GLOB`
(repeatable; the file-name pattern `unittest discover -p` takes), for example
`python tests/run_parallel.py -p test_instructions.py -p "test_review_*.py"`.
A pattern matches file names (`test_x.py`, not `test_x` or a path), and the
tree is walked once however many there are. A module that fails to import is
still reported if a pattern selects it. A pattern that matches no module stops
the run with "no test module matches GLOB" before anything runs. `-p` cannot
be combined with `--shard` or `--write-timings`.

A few long classes are handed out one test method at a time instead: those in
`SPLIT_CLASSES` in `tests/run_parallel.py`, empty on `main` since the
installer tests stayed with 1.x (`--split MODULE.CLASS` adds one for a run). A
class belongs there only if it has no `setUpClass` or `setUpModule` and every
test makes its own temporary directory.

CI splits the suite further, into parts that run as separate jobs: three on
Windows, two on macOS and Ubuntu, for each Python version it tests. Each job
runs `python tests/run_parallel.py -v --shard I/N`, and the `Tests` job is green
only when every part passed. The parts are split by the seconds each class
(or split method) took, recorded in `tests/timings.json`; a class with no
recorded time is estimated from its number of tests. The split is the same on
every machine, so `--shard 2/3` run locally (with `--skip-portable` for a Windows job after a
merge) runs the tests of that CI job, and
every run checks that the parts together hold every test exactly once. A
stale file can only make the parts uneven, never leave a test out.

For a shorter run on your own machine, `--skip-portable` leaves out the classes
in `PORTABLE_CLASSES` in `tests/run_parallel.py`: slow ones that test what the
pipeline decides or records, not anything the OS decides. CI uses it on Windows
after a merge, where Ubuntu runs them in the same run; a pull request and the
run before a release leave out nothing. A new test needs nothing;
list a class only if it takes long on Windows and is not about processes,
locks, paths, links, line endings, file modes, the push guard, an acceptance
or keeping the user's files.

Each job prints a line such as
`run_parallel: shard 2/3: 219 of 657 tasks, 1452 of 4353 tests, 3 without a recorded time`.
When many tasks have no recorded time, or the parts' times drift more than
about a quarter apart, record the times again on Windows, serially so they
are not inflated, and commit the file:

```bash
python tests/run_parallel.py -j 1 --write-timings tests/timings.json
```

The tools for working on the code -- ruff and
[Pyright](https://microsoft.github.io/pyright/) -- are pinned in
`requirements-dev.txt`. Nothing at runtime needs them; set them up once in a
virtual environment, which `.gitignore` already leaves out:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt     # Windows: .venv\Scripts\pip
```

Pyright's settings are in `pyproject.toml`: it checks `scripts/` and `tests/`
against Python 3.11 for every platform at once, so a Unix-only branch is checked on
Windows too. Run `pyright` from the repository root; it has to report no
errors. The Node.js it runs on comes with it, from its `nodejs` extra.

In a test, a value that may be `None` but that the test has just made sure of
is narrowed where it is named: `assert job is not None` right after
`job = ...`. Where it has no name -- a call used in place --
`present(value)` from `tests/helpers.py` does the same inline. A
test that passes a wrong type on purpose -- `None` where a string goes, to
check what happens -- says why on the line above and silences that one line
with `# pyright: ignore[<rule>]`. A test that swaps a function out uses
`setattr()`, which ruff is told not to flag in `tests/`.

When the checker cannot follow a narrowing the code relies on, prefer making
it followable -- read the value into a variable before testing its type --
over `cast()`, and keep a `cast()` to the places where the reason fits in a
one-line comment beside it. Neither may change what the code does.

CI installs exactly these versions, so a formatter or checker release cannot
turn every PR red. Bumping one is a deliberate, manual change: update
`requirements-dev.txt`, run `ruff format .` and `pyright` locally with the new
version, and commit the result separately from any behaviour change.

## The rules that matter

**1. Never hard-code a dated model id.** Not in defaults, not in the wizard, not
in a fallback list, not in a test fixture that looks like real config. Families
and aliases only. `tests/test_config.py` enforces this for the defaults.

**2. Never write a CLI flag from memory.** Run the CLI's `--help` and check.
When you touch an adapter, update the version you verified against in its module
docstring, e.g. *"Verified against `codex` 0.154.x"*.

**3. Tests must not invoke a real CLI, or depend on one being installed.** Use
the `mock` provider, or patch `_capture` / `which`. The suite has to pass on a
machine with neither `claude` nor `codex` installed — that is what CI runs on.

Your machine probably has them, and the suite acts as if it did not:
`tests/helpers.py` hides `claude`, `codex` and `agy` from every `IsolatedCase`,
and `tests/cli_guard/` refuses to start any of them, with the
`FileNotFoundError` a machine without them gives. It finds where they are
installed once (each hit on `PATH`, where its links lead, and for an npm shim
the script and package it runs), and refuses a command that names one, runs one
of those scripts through `node`, or reaches one through `cmd /c`, `sh -c`, `pwsh
-Command`, `env`, `npx` or a `&&` list. It guards `subprocess`, `os.system`,
`os.spawn*`, `os.posix_spawn*`, `os.exec*` and `os.startfile` in the test
processes, and, as their `sitecustomize`, in the Python processes they start. It
does not reach a launch through `_winapi.CreateProcess` or another direct system
call, nor a Python process started with `-I`, `-E` or `-S` or with an
environment that drops `PYTHONPATH`; a test that starts one of those must not
let it run a CLI.

So plain `python -m unittest discover -s tests -t tests` is exactly what CI
runs; `DEV_ORCHESTRA_TEST_ASSUME_NO_CLI` is still accepted and changes nothing.
A test that needs a CLI to answer writes a fake, names it by its path in the
command, and passes that path to `IsolatedCase.allow_cli()`; a bare `claude`
stays refused. The `mock` provider has affordances for the awkward paths: always
"installed", with `DEV_ORCHESTRA2_MOCK_FAIL` for run failures and the
`unresolvable` model family for resolution failures. A writing role's built-in
reply ends with `## Conflicts` / `None.` unless `DEV_ORCHESTRA2_MOCK_NO_CONFLICTS`
is set; its reminder run reads `<role>.reminder.txt` first and applies no
edits; its `<role>.edits.json` can also `delete`, `rename`, `chmod` and
`symlink`; and `DEV_ORCHESTRA2_MOCK_HOLD` holds a run until the file it names
exists (60 s at most, then the run raises).

Which leaves a gap, and it is worth naming: **nothing in the suite has ever run
a real CLI.** That is not a hypothetical cost. `CodexProvider.run` raised
`TypeError` on every call for weeks -- `idle_timeout` was added to
`Provider.run` and not to the override -- while 654 tests stayed green, because
the mock overrides `run` outright and exercises no adapter's signature but its
own. A configured `sandbox: read-only` was being dropped just as quietly, which
is worse: a crash gets fixed.

So there is a second script, outside the suite, that does start the real
things:

```bash
python scripts/smoke_live.py            # every installed CLI
python scripts/smoke_live.py --provider codex
python scripts/smoke_live.py --model agy=<id agy models lists>
```

It spends a small number of real tokens on the questions only a real process
can answer: does the command line still work, does the CLI still report what a
run cost in a shape the parser reads, and does a read-only mode still actually
refuse to write -- checked by asking for a file and then looking for it, not by
believing what the agent said about itself -- and, for an adapter that declares
its read-only runs confined (Claude), does a run still stay inside its working
directory while the widening arguments still widen it. Which checks an adapter
is asked is declared on the adapter, not listed in the script; see "Taking part
in the live check" in `references/providers.md` on `1.x`.

`--model <provider>=<model>` runs that provider's checks on a model you name
instead of the CLI default -- a Claude model inside agy, say -- while every
other provider in the run uses its default. The model is checked before any
token is spent only as strictly as the adapter resolves it: claude passes any
`claude-*` id through, so a typo there fails at the first run. A provider named
in `--model` writes no live-check record and no resume pass, since both vouch
for the CLI's default model; a resume failure is still recorded, because a
breach is evidence whatever the model.

Run it before a release, after touching an adapter, and after bumping a CLI. A
failure there is the adapter and the CLI having drifted apart: read the CLI's
`--help` before changing anything. A `SKIP` is a check that could not be run --
the symlink check on Windows without the symlink privilege -- and also exits 1:
run it where symlinks can be created before calling the run clean.

Each run records, per provider, which CLI version it checked and which checks
failed or were skipped (names only) in `verified/<provider>-smoke.json` in the
config directory. `doctor` shows it on a `Live check:` line and adds a note
when the installed version has not been through the script on this machine --
which is exactly when a CLI update can have drifted. It is not scheduled in CI,
which has no API keys.

**4. Reviewers stay read-only and independent.** If a change could let a
reviewer edit files or see another reviewer's output, it needs a very good
reason and a test proving the boundary still holds, and the built command
still carries the allowlist and `--restricted`.

**5. Never print or persist a credential.** New output paths go through
`redact()`. `doctor` reports credential presence, never values.

## Where things go

On `main`, in `scripts/orchestra/` unless a path says otherwise. What 1.x
keeps where is under "1.x only" below.

| Change | Location |
| --- | --- |
| The entry (`--version`, and the commands as they arrive) | `scripts/dev_orchestra2.py`; `bin/dev-orchestra2` and `bin/dev-orchestra2.ps1` find a Python and run it |
| The name 2.0 is run as | `PROGRAM` in `scripts/orchestra/__init__.py`, which the entry, the worker and the hooks print |
| Detached jobs and what the worker runs | `jobs.py`; the T1 worker, which runs reading modes only, in `worker.py` |
| Console output that survives an unencodable character | `console.py` (`out`, `err`, `emit_json`) |
| A new CLI | `providers/` + `register()` (a user's own adapter goes in `<config dir>/providers/` instead, without a change here) |
| Config schema | `config_common.py` (defaults) **and** `config_validation.py` (`validate`) |
| Where the config files are, the variables that move them (`DEV_ORCHESTRA2_HOME`, `DEV_ORCHESTRA2_CONFIG`), and `ENV_NAMES`, the one tuple of every `DEV_ORCHESTRA2_*` variable (a test checks the package against it) | `config_paths.py` |
| Read-only seat / write-role refusals and enforcement warnings | `config_policy.py` |
| The reply-language hooks: the settings entries and relay, and what the hook decides | `claude_hooks.py`, `reply_language.py`; the script the relay runs is `scripts/hooks/orchestra_reply_language.py` |
| Review snapshot, fan-out, parsing, consolidation, coverage wording | `review_snapshot.py`, `review_fanout.py`, `review_parsing.py`, `review_consolidation.py`, `review_coverage.py`, plan tokens in `review_plan.py`, re-review context in `review_round_context.py`; constants and prompt templates in `review_common.py` |
| The callers scope: what is searched for, ranked, cut and shown | `review_scope.py`; which symbols a diff changed, in `context.py` (`changed_symbols`) |
| The fix check: its prompt, how its answer is read, its record and stop | `fix_check.py`; its statuses and whether one is owed, in `fix_states.py`; the stop's kinds in `stop_kinds.py` |
| A review of a commit range: resolving it, its parts, its rounds | `range_review.py`; the inert worktree itself in `worktrees.py`, its marker in `home_state.py` |
| The release sweep, its real-bug count, `release check`, deferrals and the check of a merged fix | `release.py`; where `sweep.json` is, the latest sweep and a finding's key, in `sweep_file.py` |
| Projects: the definition and its checks, the records and task states, the commands, what `project show` says, starting a task, accepting or rejecting one and whether it is merged, what it cost against its budget, whether an accepted change is in a commit, what a guarded run and a gate let pass for the tasks beside them | `project_file.py`, `project_store.py`, `project_commands.py`, `project_view.py`, `project_start.py`, `project_accept.py`, `project_merged.py`, `project_cost.py`, `containment.py`, `peers.py`; the decision digests and the worktree registry in `home_state.py` |
| The stages and review perspectives of each kind of workflow | `pipeline.py` (`KIND_STAGES`), read by `cast.py` |
| What a task's cast becomes after `start`: the rules, the order of the cuts, the ceiling | `casting.py` (pure); when it is asked and re-pinned, in `cast_points.py`; the one way to replace `cast.json`, `cast.replace` |
| The casting judge: its prompt, how its answer is read, what a failure leaves | `cast_judge.py`; the counts it is told, in `perspective_stats.py` |
| What may be approved without the human: the never-delegable paths, the conditions | `delegation.py`; the approver's prompt, answer and run, in `approver.py`; `design delegate`, in `stages_design.py`; what `accept` shows of it, in `delegated_history.py` |
| The host's changes of a cast (`cast set`): what is refused, what is recorded first | `cast_cmd.py` |
| What a run is expected to cost, and what a task has spent | `cost_estimate.py` (the built-in table, the medians); each seat's past runs, in `run_log.py` |

`review.py` re-exports the public names of the `review_*` modules, so
`review.name` keeps working for those; a test imports an underscore helper
from its own module: `review_snapshot._diff`, not `review._diff`. `config.py`
re-exports the public names of the `config_*` modules below it; the functions
a test replaces (`on_windows`, `real_location`, `stored_elsewhere`) are in
`config_paths.py` only. A test that replaces a function has to replace it
where it is looked up: `config_paths.on_windows`, not `config.on_windows`.

Imports go at the top of the module. `tests/test_import_layering.py` fails on
an import inside a function unless it is on its allow-list with a comment
saying why (Windows-only modules, the provider registry), and on any import
cycle at module level. When two modules need the same helper, move it down to
a module both can import.

## Pull requests

- One logical change per PR.
- Include tests. Bug fixes should include a test that fails before the fix.
- Update the docs in the same PR — an undocumented flag does not exist.
- Add a `CHANGELOG.md` entry under `## [Unreleased]`. Keep it to a few lines
  for someone upgrading: what changed, anything they have to do, and what it
  means for compatibility (a key, flag or file that is new, or behaviour that
  differs), ending with the issue number. The reasons and the detail go in the
  reference that covers the topic, not in the entry; name that reference
  instead of repeating it. Entries in released sections stay as they were
  written.
- Say which platform you tested on, and which CLI versions if you touched an
  adapter.

CI runs in three steps, on GitHub-hosted runners:

| When | Tests | Required |
|---|---|---|
| Pull request | Ubuntu, Python 3.14 | to merge |
| Push to `main` (a merge) | also Windows, Python 3.14, without `PORTABLE_CLASSES` | no: fix what fails |
| Started by hand, before a release | everything: Ubuntu and Windows on Python 3.11 and 3.14, macOS on 3.11 | to release |

Lint, Pyright and the checks below run at every step. After each merge, look
at the run of `main`: a failure on Windows shows only there. One on Python 3.11
or macOS shows only in the run before a release. Before a release,
run everything on the commit to be tagged, and tag it only once the run is green:

```sh
gh workflow run ci.yml --ref main
```

A macOS job cancelled after 15 minutes with no step run got no runner, which
says nothing about the code: `gh run rerun <run id> --failed` tries again.

CI also checks that every test removed from `main` is accounted for against
the 1.x release (`tests/port_accounting.py`), and runs the entry from a clean checkout, directly and as `bin/dev-orchestra2`.

## 1.x only

Everything in this section describes the `1.x` branch: the files it names
(the skill, `references/`, the manifests, the installers, the `cli_*.py`
modules) are there, not on `main`.

### Running the plugin from a clone

Point any of the three hosts at the clone instead of at GitHub:

```bash
claude plugin validate .                    # manifest check, --strict in CI
claude plugin marketplace add "$PWD"
claude plugin install dev-orchestra@dev-orchestra

codex plugin marketplace add "$PWD"
codex plugin add dev-orchestra@dev-orchestra

./install/install.sh --antigravity --project .   # Antigravity, for this repository only
./install/install.sh --antigravity               # or for every workspace
```

Every host runs the same skill from its own plugin directory, and everything
the skill needs — `scripts/`, `references/`, `bin/` — is inside it. Claude
Code and Codex copy the plugin into their cache (`~/.claude/plugins/cache/…`,
`~/.codex/plugins/cache/…`), so no path points back at the clone and a change
needs a reinstall. Antigravity loads the link itself, so a change is live at
its next restart. `--project .` puts the link in `.agents/plugins/` inside
this repository and keeps it out of `git status` through `.git/info/exclude`;
`./install/uninstall.sh --antigravity --project .` removes both. Because the
link exposes the working tree, a branch you check out is what Antigravity
loads: look at an untrusted branch with `--copy` or from a separate worktree.
Antigravity can also load a checkout kept elsewhere, live, through a
`plugins.json` in a customization root (`~/.gemini/config/plugins.json`, or
`.agents/plugins.json` in a project). Its entry names the parent directory,
with `include_only` naming the plugin directory:
`{"entries":[{"path":"C:/Projects","include_only":["dev-orchestra"]}]}`. The
installers do not write it and `doctor` does not read it, so neither the
installer's auto-load refusal nor the `doctor` check covers that route. A
`plugins.json` at this repository's root is still refused, because it would
turn the plugin root into a customization root.

`claude plugin details dev-orchestra` lists what was actually loaded. Re-run
`python scripts/validate_skill.py` after touching a manifest: it checks every
host's manifests against the skill they ship.

### Where things go on 1.x

| Change | Location |
| --- | --- |
| Orchestration policy (when to run a stage) | `skills/dev-orchestra/SKILL.md` |
| Long-form explanation | `references/` — keep the skill under 500 lines |
| Plugin packaging | `.claude-plugin/`, `.codex-plugin/`, `.agents/plugins/`, and the root `plugin.json` for Antigravity |
| A new CLI | `scripts/orchestrator/providers/` + `register()` — see `references/providers.md` |
| Config schema | as on `main`, + `references/configuration.md` |
| A command | its `cli_*.py` module (`cli_review.py` for `review …`, with `review status` in `cli_review_status.py`, `review run --design` in `cli_review_design.py` and what both kinds of round share in `cli_review_round.py`; `cli_state.py` for `state`/`budget`/`tokens`, …), its arguments in the `_add_*_parsers` function at the end of that module, and the argument types and flags every command shares in `cli_args.py` |
| The wording of `optimization report` | `optimization_render.py`, which builds the lines; the figures come from `optimization_report.py`, and `cli_state.py` reads the run logs and prints |
| Whether the design review runs and who sits on a design round | `optimization_design.py`; the plan-reading helpers stay in `optimization.py` |
| What the next review round would decide, and where the final revision or fix of a spent budget stands | `round_progress.py`, read by `review run`, `review status` and `status` |

`cli.py` builds the parser from each module's `_add_*_parsers`, in the order
`--help` lists them, holds `main()`, and re-exports nothing: a test
imports a command's helper from its own module (`cli_run._detached_argv`), and
the helpers every command shares from `cli_common.py`. What only a `config`
writer and the setup wizard need -- finding the layer to edit, seeding and
checking the panel -- is in `config_layers.py`. A test replaces
`cli_run._out`, not `cli_common._out`. The import rules are checked by
`tests/test_skill.py` there.

`skills/dev-orchestra/SKILL.md` is the single source of truth for skill content.
Installers point at it; they never copy it. It sits under `skills/` because
that is the only place Codex looks — a `SKILL.md` at the repository root would
be invisible there and a second copy of the skill for Claude Code.

The repository is also the plugin *and* its marketplace: `.claude-plugin/` and
`.codex-plugin/` describe the same package for Claude Code and Codex, and both
marketplace manifests source it from `./`. For Antigravity the repository root
is the plugin directory, marked by the root `plugin.json`, which carries only
`$schema`, `name` and `description`, the fields its published schema allows,
and no version. `python scripts/validate_skill.py` checks that
the manifests agree with each other and with the skill, and that the root holds
nothing else Antigravity would load; `claude plugin validate . --strict`
checks the Claude manifests against the host's own schema.

### The references and their translations

- A change to `references/*.md` changes its Japanese translation in
  `docs/ja/references/` too: bring the translation up to date, then run
  `python scripts/stamp_translation.py docs/ja/references/<name>.md`. The
  English stays authoritative, and `tests/test_docs.py` fails until the
  translation's header names the English as it is now. If you cannot write
  the Japanese yourself, say so in the PR so someone else can; do not stamp a
  translation you did not update.
- The long references (`reviews`, `cli`, `configuration`, `limits`,
  `workflow`, `providers`) and their translations open with a table of
  contents. After adding, renaming or removing a `##` or `###` heading in one,
  run `python scripts/doc_contents.py <file>` on it and on its translation;
  `tests/test_docs.py` fails while the contents are out of date.

### CI on 1.x

CI on `1.x` runs in the same three steps, with a push to `1.x` and
`--ref 1.x`, and adds skill validation. On Windows, a separate job, left out on
a pull request, runs each installer by hand in Git Bash, PowerShell 7 and Windows PowerShell 5.1,
over an `AGENTS.md` with Japanese text in it; the test suite itself runs the
`.ps1` installers under both PowerShells but leaves Git Bash's `sh` out. If
you change an installer on Windows, `sh install/install.sh` in Git Bash is
worth a try too.

## Commit messages

Short imperative subject, body explaining *why* when it is not obvious:

```
Resolve Codex models by omitting -m instead of guessing

The Codex CLI has no model-list command, so any name we synthesised
was a guess. Omitting the flag lets the CLI use its own current
default, which is what "recommended-coding, latest" actually means.
```

## Releases

Releases come from the `1.x` branch, and everything below describes 1.x: its
files (`scripts/orchestrator/`, `references/`, the manifests) are there, not
on `main`. `main` makes no release until 2.0.

[Semantic versioning](https://semver.org/) over the surface listed under
"Compatibility" in `README.md`. The `.ai/` artifacts change by addition only;
the rule, and what a change that breaks it needs, is under "How the formats
change" in `references/workflow.md`. Of the `Provider` base class, only what
a user adapter relies on is covered: how it is loaded, the import path, and
the names and members the minimal example in `references/providers.md` uses.
A change to the rest of it may ship in a minor version, and its entry begins
**User adapters**; a change to the covered part, `resolve_latest` included,
is a major version.

1. Run `python scripts/smoke_live.py` against the installed CLIs. The suite
   cannot tell you an adapter has drifted; this can.
2. If that run recorded a claude or codex version it had not recorded before
   (it says so on its `resume verified` line and prints the entry), copy the
   entry into `VERIFIED_RESUME` in that adapter's
   `scripts/orchestrator/providers/<name>.py`: the version string, the date,
   the read-only mechanism, the check names, and in `source` the date and the
   environment it was run in. Entries come only from runs on the CLI's default
   model, the only runs that write a resume pass: a model that declines to read
   or write passes "not read" and "refused to write" on the filesystem alone.
   Never add a version that failed. A user on a
   version older than every entry has every `--resume` run fresh until they run
   the script themselves; one on a newer version resumes on trust.
3. Changing a value in `default_config()` is a change to the effective
   configuration of everyone who never set it, so record it under `Changed`
   with the old and the new value.
4. Move `Unreleased` entries under a new version heading with a date, and fix
   the reference links at the foot of the file: point `[Unreleased]` at
   `compare/vX.Y.Z...HEAD` and add `[X.Y.Z]: .../compare/vW...vX.Y.Z`. Without
   the definition the new heading renders as literal `[X.Y.Z]` on GitHub.
5. Bump the version everywhere it is written down:
   `skills/dev-orchestra/SKILL.md`, `agents/openai.yaml`, the two plugin
   manifests (`.claude-plugin/` and `.codex-plugin/`), both entries in the
   Claude marketplace file, and `__version__` in
   `scripts/orchestrator/__init__.py` and `cli.py`. Seven files;
   `python scripts/validate_skill.py` refuses if any of them disagree, so run
   it rather than counting.
6. Tag `vX.Y.Z`.
7. Publish the GitHub release for the tag with notes written in Japanese, as
   every release before it: not the `CHANGELOG.md` section pasted as it is.
   Open with a `## X.Y.Z` heading and a paragraph on what the release is for,
   group the changes under `## 足したこと`, `## 変えたこと` and `## 直したこと`,
   list the CLI versions the release was checked against under
   `## 実機で確かめた CLI`, and end with a link to `CHANGELOG.md` at the tag.

## Reporting a security issue

Please do **not** open a public issue. Use GitHub's private vulnerability
reporting on this repository, or contact a maintainer directly. Include the
version, the CLIs involved, and a reproduction if you have one.

Especially interested in: any path where a credential could reach `.ai/`, a
report, or a log; and any way a reviewer could gain write access to the working
tree.

## Code of conduct

Be straightforward and civil. Assume the other person read the code and
disagreed for a reason; ask what it was.
