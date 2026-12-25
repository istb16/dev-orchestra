# `--json` output

<!-- contents: start -->

**Contents**

- [Reading the tables](#reading-the-tables)
- [Configuration and setup](#configuration-and-setup)
  - [`config show`](#config-show)
  - [`config validate`](#config-validate)
  - [`config suggest-roles`](#config-suggest-roles)
  - [`model list`](#model-list)
  - [`reviewer list`](#reviewer-list)
  - [`doctor`](#doctor)
  - [`hooks status`](#hooks-status)
- [Runs and jobs](#runs-and-jobs)
  - [`run`](#run)
  - [`jobs list`](#jobs-list)
  - [`jobs show`](#jobs-show)
  - [`jobs wait`](#jobs-wait)
  - [`units status`](#units-status)
  - [`units merge`](#units-merge)
- [Reviews](#reviews)
  - [`review snapshot`](#review-snapshot)
  - [`review run`](#review-run)
  - [`review consolidate`](#review-consolidate)
  - [`review show`](#review-show)
  - [`review status`](#review-status)
  - [`design approve`](#design-approve)
  - [`design questions show`](#design-questions-show)
- [Workflow state](#workflow-state)
  - [`status`](#status)
  - [`state show`](#state-show)
  - [`budget show`](#budget-show)
  - [`tokens show`](#tokens-show)
  - [`optimization report`](#optimization-report)
  - [`progress record`](#progress-record)
  - [`workflow list`](#workflow-list)
  - [`workflow show`](#workflow-show)
  - [`workflow accept`](#workflow-accept)
  - [`workflow check-accepted`](#workflow-check-accepted)
  - [`summary`](#summary)
- [Projects](#projects)
  - [`project init`](#project-init)
  - [`project task new`](#project-task-new)
  - [`project list`](#project-list)
  - [`project show`](#project-show)
  - [`project task start`](#project-task-start)
  - [`project task link`](#project-task-link)
  - [`project task report`](#project-task-report)
  - [`project task confirm`](#project-task-confirm)
  - [`project task accept`](#project-task-accept)
  - [`project task reject`](#project-task-reject)
  - [`project task send-back`](#project-task-send-back)
  - [`project task hold`](#project-task-hold)
  - [`project task resume`](#project-task-resume)
- [Agents](#agents)
  - [`agent list`](#agent-list)
  - [`agent show`](#agent-show)

<!-- contents: end -->

What each command prints with `--json`, in one place: the type of the value
on stdout, its top-level keys, and the values a key with a fixed set can take.
The commands are the ones [cli](cli.md) lists as taking `--json`; what a
command does, and what its text output says, is there.

What of this is promised is under "Compatibility" in the README: a key may be
added; a key is not removed, renamed or given a new meaning or type; the
values listed here for a key that takes one of a set are kept; the sentences
inside `notes` and `warnings` are text and are not.

## Reading the tables

- The value on stdout is one JSON value, printed after everything else has
  gone to stderr. It is an **object** unless the heading's first line says
  **list** (one entry per item, each an object) or **mapping** (an object
  keyed by a name, each value an object). For a list or a mapping the table
  gives the keys of each entry.
- A key whose meaning starts with **Only** is printed only then; every other
  key is always there, unless the text under the table names an exception.
  `tests/test_json_keys.py` holds each command to these tables: every key
  that is always there is printed, and every key the test sees printed is
  listed here.
- Types: `string`, `integer`, `number` (integer or fractional), `boolean`,
  `object`, `list`, and `null` where a key can be empty. A path is a
  `string`, absolute unless the meaning says relative. A time is a `string`
  in UTC, `2026-10-12T04:31:27Z`.
- A nested object's keys are named here where the list is short; the rest are
  in the command's section of [cli](cli.md) or the reference linked here.
  A `*_real` key beside a path (`global_real`, `path_real`, `record_real`,
  ...) appears only when the file is really stored somewhere else, as under
  a Microsoft Store Python on Windows ([configuration](configuration.md)).
- A command refused before it has anything to report -- a usage error, a
  refused run or round -- prints nothing on stdout: its exit code and stderr
  say why.

## Configuration and setup

### `config show`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `source` | string | Which configuration is shown: `effective (project: <path or none>, global: <path or none>)`, or the file of the `--scope` layer. |
| `config` | object | The configuration: merged, or the layer as it is on disk with `--scope`. |
| `providers` | object | Keyed by every provider the configuration refers to: where it comes from, `{"kind", "path"}` (`kind` `builtin` or `user`), or `null` for a name with no adapter. |
| `preset` | object | The preset in force: `name` (`null` when none), `source` (`implicit`, `global` or `invalid`) and `notes` (list of strings: what was refitted). |
| `project` | string or null | The project file in force. Not printed with `--scope`. |
| `global` | string or null | The global file in force. Not printed with `--scope`. |
| `reviewer_origins` | list of strings | Where each seat of the code panel was written, in panel order: `fit`, `global`, `project`, `global extra` or `project extra`. Not printed with `--scope`. |
| `design_reviewer_origins` | list of strings | Only in the effective view with a design panel the fit or a file sets: where each seat of it was written (`fit design`, `global design`, `project design`, `global design extra`, `project design extra`), or the code panel's label for a seat copied from it. |
| `source_real` | string | Only with `--scope global` when the file is stored elsewhere. |
| `global_real` | string | Only in the effective view when the global file is stored elsewhere. |

### `config validate`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `valid` | boolean | Whether the effective configuration is valid; the exit code is 1 when not. |
| `problems` | list of strings | What makes it invalid. |
| `warnings` | list of strings | What does not make it invalid but refuses or ignores something: see `config validate` in [cli](cli.md#config). |

### `config suggest-roles`

Object. Notes go to stderr as well.

| Key | Type | Meaning |
| --- | --- | --- |
| `root` | string | The listing root: the repository, or the directory outside one. |
| `source` | string | How the files were listed: `git` (`git ls-files`) or `walk`. |
| `files` | integer | How many files were listed. |
| `truncated` | boolean | Whether the listing stopped at its limit. |
| `notes` | list of strings | What the listing says about itself. |
| `suggestions` | list | One object per proposed reviewer: `role`, `id`, `provider`, `family`, `paths` (its `when.paths`), `evidence` (list of strings), `matches`, `withheld_matches` (integers). |
| `skipped` | list | One object per role not proposed: `role` and `reason`. |
| `written` | string or null | The project file `--write` appended to, `null` without `--write`. |

### `model list`

Mapping, keyed by provider name, every known provider (one with `--provider`).
The exit code is 1 when an adapter raised.

| Key | Type | Meaning |
| --- | --- | --- |
| `installed` | boolean | Whether its CLI is on PATH. |
| `version` | string or null | The CLI's version, `null` when not installed or not read. |
| `models` | list | The models it advertises, `[]` when not installed: `value` (what is passed to the CLI), `family`, `label`, `source` (`cli-help`, `cli-catalog`, `cli-config`, `cli-default` or `builtin-fallback`). |
| `families` | list | `{"family", "resolves_to"}` per family to put in a config for a CLI whose models are dated ids; `[]` otherwise. |
| `fallback_updated` | string or null | When the adapter's fallback list was last checked; `null` when the adapter raised first. |
| `adapter_error` | string or null | What the adapter raised, `null` when it worked. |
| `origin` | object or null | `{"kind", "path"}`: `kind` `builtin` or `user`, `path` the user module. |

### `reviewer list`

List, one entry per seat of the code panel (`--design`: the design panel),
in panel order.

| Key | Type | Meaning |
| --- | --- | --- |
| `id` | string | The seat's id. |
| `provider` | string | Its provider. |
| `model` | object | Its model as configured: `family`, `version`, and `id` when pinned. |
| `role` | string | Its role. |
| `origin` | string | Where it was written, as `config show`'s `reviewer_origins` names it. |

A seat also carries every other key it is configured with: `when`,
`high_risk_model`, `relevance`, `options`.

### `doctor`

Object. `--strict` exits 1 when `problems` is not empty.

| Key | Type | Meaning |
| --- | --- | --- |
| `platform` | object | `system`, `release`, `python`; `store_python: true` on a Microsoft Store Python. |
| `providers` | object | Keyed by provider name: its detection, `origin`, `read_only_enforcement`, `resume_support`, `live_check`, `adapter_error` and the rest -- see [doctor](cli.md#doctor). |
| `config` | object | `status` (`ok`, `invalid` or `error`), the files in force (`global`, `project_override`), `preset`, `problems`, `warnings`, `loosened`. |
| `roles` | object | Keyed by `orchestrator`, `architect`, `implementer`, `review_fixer`: each seat's provider, model and `status` (`ok`, `missing`, `unknown-provider`, `cli-missing`, `unresolvable-model` or `adapter-error`). |
| `reviewers` | list | The code panel, each seat as a role is, with `id`, `role`, `origin`, and `when`, `condition`, `paths`, `high_risk_model`, `relevance`, `read_only` where they apply. |
| `problems` | list of strings | What is wrong. |
| `notes` | list of strings | What is worth knowing and not wrong; never counted by `--strict`. |
| `user_providers` | object | The user adapter directory: `directory`, `enabled`, `present`, `loaded` (`name`, `path`, `module`), `errors` (`path`, `error`: files that failed to load) and `problems` (`path`, `name`, `problem`: adapters that loaded with something that will not work, such as a `_resolve_latest` not renamed). |
| `antigravity` | object | `root`, `live` (the install locations that are this checkout) and `autoload` (what Antigravity would load from it). |
| `design_panel_source` | string | Where the design panel comes from: `fit`, `code`, `global` or `project`. |
| `design_reviewers` | list | The design panel, diagnosed as `reviewers` is; a seat copied from the code panel carries only `id`, `role` and `origin`. |
| `language` | object | `reply` (a tag or `null`), `rewrite`, `layer` (`project`, `global` or `default`), `check` (`script`, `words`, `latin` or `none`) and `hosts` (`claude`: what `hooks status --json` prints; `codex`, `agy`: `status: not-enforced`). |

A configuration that cannot be read ends the diagnosis early: `config` is
`{"status": "error", "error", "global", "project_override"}`, `roles` and
`reviewers` are empty, and `design_panel_source`, `design_reviewers` and
`language` are not printed.

### `hooks status`

Object. Exit 0 whatever the status.

| Key | Type | Meaning |
| --- | --- | --- |
| `settings_path` | string | The Claude Code settings file looked at. |
| `status` | string | `installed`, `stale`, `not-installed` or `unreadable`. |
| `reasons` | list of strings | Why it is stale, any of: `python-differs`, `python-missing`, `relay-missing`, `relay-outdated`, `plugin-root-differs` (the record names another checkout), `record-differs` (the record is missing or names another config directory or file), `events-missing` (an event has no hook of ours, or more than one), `entries-differ` (one is not in a group of its own as `install` writes it: another matcher, timeout or arguments, or under another event). |
| `python` | string or null | The command the entries run. |
| `relay` | string | Where the relay script is, or would be. |
| `plugin_root` | string or null | The checkout the relay's record names. |
| `events` | list of strings | The events that have a hook of ours. |
| `hooks_disabled` | boolean | Whether the settings set `disableAllHooks`. |
| `error` | string or null | Why the settings file could not be read. |

## Runs and jobs

### `run`

Object: the outcome, after the run, in the keys a finished job record keeps it
under and when it keeps them. With `--detach` it is the job as started
instead (see `jobs show`). With `--print-command` the command line is printed
as text. The exit code is the same as without `--json`.

| Key | Type | Meaning |
| --- | --- | --- |
| `stage` | string | The role run. |
| `status` | string | `succeeded` or `failed`: how the run went. |
| `exit_code` | integer or null | The CLI's exit code. |
| `stalled` | boolean | Whether it was killed for producing no output. |
| `timed_out` | boolean | Whether it was killed at its total deadline. |
| `duration_seconds` | number | How long it ran. |
| `model` | string or null | The model it ran on, as resolved. |
| `session_id` | string or null | The CLI's session id, when it reported one. |
| `output` | string | Only without `--output`: the model's answer (a job keeps it in its `.out` file). |
| `answered` | boolean | `true` only for a `succeeded` run that printed something. |
| `error` | string | Only on a failed run that said something: the start of its stderr. |
| `resume` | object | Only with `--resume`: `requested`, `mode` (`resumed` or `fresh`), `resumed_from`, `reason` (one of the phrases in [cli](cli.md#revising-the-plan-in-the-architects-own-session---resume)), `outcome`, and `trust: "newer"` on a run resumed on trust. |
| `warnings` | list of strings | Only when the adapter had run warnings. |
| `suspended_seconds` | number | Only when the machine slept during the run. |
| `output_written` | boolean | Only when an `--output` write was refused or failed: `false`. |
| `write_failed` | boolean | Only when an `--output` write failed, not when it was refused: `true`. |
| `output_target` | string | Only when an `--output` write was refused or failed: the file left as it was. |
| `rejected_file` | string or null | Only when an `--output` write was refused or failed: where the text it would have written was kept (what the run printed, or the plan after the units judge when one ran), `null` when nothing was. |
| `units_judge` | object | Only when the units judge looked at the plan (`run architect` with a `units_judge` role, see [workflow](workflow.md#design)): `status`, `used`, `outcome` and `plan_written`, as in its record under `status`. |

### `jobs list`

List, one entry per recorded job, newest first: each the job record, as
`jobs show` prints it without `activity`.

| Key | Type | Meaning |
| --- | --- | --- |
| `id` | string | The job id. |
| `stage` | string | The role it runs. |
| `status` | string | `starting`, `running`, `succeeded`, `failed`, `cancelled` or `abandoned`. |
| `started_at` | string | When it was started. |
| `output_file` | string | Where the run's answer is written. |

### `jobs show`

Object: the job record.

| Key | Type | Meaning |
| --- | --- | --- |
| `id` | string | The job id. |
| `stage` | string | The role it runs. |
| `status` | string | As in `jobs list`. |
| `started_at` | string | When it was started. |
| `output_file` | string | Where the run's answer is written. |
| `activity` | object | Only once the job has an activity file: `count`, `context_tokens`, `elapsed_seconds`, `lines` (`n`, `s`, `line`), `dropped`, `omitted`, `quiet_seconds` (seconds with no new tool line; `null` once the job has finished), `may_be_stuck` (`quiet_seconds` has reached `progress.quiet_notice_seconds`, which `0` turns off) -- see [jobs](cli.md#jobs). |

The record also carries what the job recorded as it went: `command`,
`timeout_seconds`, `prompt_file`, `force`, `pid`, `claimed_at`,
`finished_at`, and, once finished, the outcome keys `run --json` has (less
`output` and `answered`). A work unit's job also carries `unit` and
`worktree` (`null` when the unit runs in place). A judged `run architect` job
carries `units_judge` among its outcome keys (its `detail`), as `run --json`
does; a job whose `--output` write was refused or failed carries `output_written: false`,
`output_target` and `rejected_file`, and `write_failed: true` when it failed.

### `jobs wait`

Object: the job record, as `jobs show` prints it, once it finished or the wait
ended.

| Key | Type | Meaning |
| --- | --- | --- |
| `id` | string | The job id. |
| `stage` | string | The role it runs. |
| `status` | string | As in `jobs list`. |
| `started_at` | string | When it was started. |
| `output_file` | string | Where the run's answer is written. |
| `waited_out` | boolean | Only when the wait ended while the job still ran: `true` (exit 4). |
| `activity` | object | Only once the job has an activity file, as in `jobs show`. |

With several job ids it is instead an object with the one key `jobs`: the
list of those records, each as above, in the order given.

### `units status`

Object: the plan's work units.

| Key | Type | Meaning |
| --- | --- | --- |
| `plan_sha256` | string | The plan's sha256; `""` without a plan. |
| `units` | list | One entry per unit, in the plan's order: `name`, `kind`, `status` (`pending`, `running`, `succeeded`, `failed`, `cancelled`, `conflicted` or `merged`), `job`, `base_commit`, `in_place`, `worktree`. |
| `ready` | list of strings | The units that can start now: pending, every dependency merged. |
| `failed` | boolean | Whether a unit failed, and with it the implement stage. |
| `unit_tests` | string | `implementation.unit_tests`: `worktree` or `after_merge`. |
| `units_judge` | object or null | The units judge's latest record with `for_current_plan`, as `units_judge` in `status`; `null` when no record exists. |

A unit's record in `.ai/execution/units.json` may also carry `copies_skipped`:
one `{"path", "reason"}` per `implementation.worktree_files` entry its
worktree did not get, and per file the CLI copies itself (a provider file, the
project file, the plan, the decisions) skipped as a link or as not a file; it
is set only when there is one.

### `units merge`

Object: how the merge went. A merge that conflicts exits 7 and prints it too.

| Key | Type | Meaning |
| --- | --- | --- |
| `unit` | string | The unit. |
| `status` | string | `merged` or `conflicted`. |
| `files` | integer | Only on a merge that ran clean: how many files it merged. |
| `conflicts` | list of strings | Only on a merge that conflicted: the files left to resolve. |
| `brief` | string | Only on a merge that conflicted: the conflict brief, relative to the project. |
| `outside_files` | list of strings | Only on a merge that ran: the files the unit changed outside its `files`. |
| `resolved_files` | list of strings | Only with `--resolved`: the files whose conflicts were resolved. |

## Reviews

### `review snapshot`

Object: the snapshot's metadata, as `reviews/review-target.json` holds it, and
three keys about the size limit.

| Key | Type | Meaning |
| --- | --- | --- |
| `generated_at` | string | When it was taken. |
| `round_id` | string | A new id for every snapshot. |
| `strategy` | string | How the diff was taken, such as `git diff HEAD`. |
| `base` | string or null | The `--base` given, `null` without one. |
| `head` | string | The commit `HEAD` was at. |
| `base_commit` | string | The commit the diff was taken against. |
| `tree` | string | The working tree, as a git tree object. |
| `incremental_from` | string | The tree of the round this one narrows to the fix from; `""` for a full snapshot. |
| `full_diff` | string | The whole change's diff on an incremental round; `""` otherwise. |
| `scope` | string | `fix` when the round narrows to the fix, `whole` otherwise. |
| `recheck` | boolean | Whether `review.whole_change_recheck` made this snapshot take the whole change. |
| `tested_tree` | string | Only with `review.start_before_tests` on: the working tree as a git tree object, kept whatever `review.incremental_rounds` says; the tree the round's tests have to pass on. |
| `files` | list of strings | The files a reviewer is shown. |
| `changed_paths` | list of strings | Every path the change touches, withheld files and rename sources included. |
| `condition_paths` | list of strings | The paths a path-scoped reviewer is matched against. |
| `untracked_included` | list of strings | The untracked files in the diff. |
| `withheld` | list | The files left out of the diff: each with its `path`, and the `pattern` that matched or the `reason` it was not read. |
| `exclude_patterns` | list of strings | The `review.exclude` patterns in force. |
| `bytes` | integer | The diff's size in bytes. |
| `lines_added` | integer | Lines added. |
| `lines_deleted` | integer | Lines deleted. |
| `sha256` | string | The diff's sha256. |
| `empty` | boolean | Whether nothing changed (exit 1). |
| `change_chars` | integer | The size `review.context.max_chars` measures. |
| `max_chars` | integer | `review.context.max_chars`. |
| `over_context` | boolean | Whether `change_chars` is over it. |
| `surrounding` | object | Only when the enclosing symbols were frozen: what was frozen and what was not extracted. |
| `instruction_changes` | list of strings | The project file and the instructions files whose content differs from `base_commit`, untracked ones included; any of them makes the round high-risk. |

### `review run`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `ok` | integer | Reviewers that came back `ok`. |
| `failed` | integer | Reviewers that failed. |
| `partial` | integer | Reviewers handed the change as a file. |
| `reviewers` | list | One entry per reviewer that ran: `id`, `provider`, `role`, `model`, `status` (`ok`, `partial`, `failed`, `stalled` or `unparsed`), `error`, `duration_seconds`, `findings`, `report`, `delivery` (`inline` or `file`), `change_chars`, `inline_chars`, `snapshot`, `over_budget`, `budget_chars`, `usage`, and `model_slot`, `warnings` where they apply. |
| `counts` | object | The consolidated report's counts, as `review show` has them. |
| `optimization` | object | What the round decided. Code: `requested_level`, `level` (`aggressive`, `balanced` or `quality`), `escalated`, `high_risk`, `gate` (`allow`, `warn` or `refuse`), `test_status`, `max_findings`, `reviewer_limit`, `files`, `lines`, `conditional`, `declared`, `alongside_tests` (whether `test_status` is the result recorded on the snapshot's own tree, `review.start_before_tests`). `--design`: `level`, `high_risk`, `declared`, `conditional`, `files`. |
| `plan` | string | Only with `--design`: the plan reviewed. |
| `surrounding` | object | Only on a code round with `review.context.surrounding: enclosing` in force: the context adopted and left out. |
| `measurement` | object | Only with `--surrounding`: `surrounding`, `snapshot`, `tree`, `head`, `base`, `workflow`, `epoch`, `rerun`, `inputs`. |

A refused round (exit 3) prints nothing on stdout.

### `review consolidate`

Object: the consolidated report, as `consolidated.json` holds it.

| Key | Type | Meaning |
| --- | --- | --- |
| `generated_at` | string | When it was built. |
| `iteration` | integer | The round. |
| `lineage` | string | The workflow, branch and base the round count is kept for. |
| `snapshot` | object | What was reviewed: `sha256`, `files`, `round_id`, `over_budget`, `budget_chars`, and `scope` and `recheck` when the snapshot recorded them. |
| `coverage` | object | `round` and `change`, each `complete`, `unverified` or `none`; `unverified_since`, `change_chars`, `inline_chars` -- see [Coverage](reviews.md#coverage). |
| `reviewers` | list | Every reviewer's entry, as in `review run`. |
| `counts` | object | `findings_total`, `by_severity`, `duplicates_merged`, `duplicate_candidates`, `reviewers_total`, `reviewers_ok`, `reviewers_partial`, `reviewers_failed`, and the same four with a `snapshot_` prefix. Findings under `pre_existing` are not counted. |
| `duplicate_candidates` | list | Pairs of findings that may be the same. |
| `findings` | list | One entry per finding: `id`, `key`, `severity` (`critical`, `high`, `medium` or `low`), `file`, `line`, `category`, `problem`, `impact`, `evidence`, `recommended_fix`, `reported_by`, `duplicate_count`, `triage` (`needs-triage`, `accepted`, `rejected`, `duplicate` or `needs-investigation`), `triage_note`, and `triage_set_at` once triaged; `merged_reports` on a merged finding, each report's `reviewer`, `severity`, `category`, `line` and text fields. Medium and low pre-existing findings are not here; they are under `pre_existing`. One merged with a report that is not pre-existing, one whose severity is critical, high or in `review.blocking_severities`, one that carries an earlier round's triage other than `rejected`, and any finding of a design round, is here with its `category`. |
| `pre_existing` | list | Medium and low findings of a code round every report of which says `Category: pre-existing`, other than those kept in `findings` above: as `findings` without triage fields; ids `P1..`; absent from reports written before this version. See [Triage](reviews.md#triage). |
| `surrounding` | object | Only when the round carried surrounding context. |
| `measurement` | object | Only after a `review run --surrounding`: with `triage_at_build`. |

### `review show`

Object: the consolidated report, as for `review consolidate`; with
`--accepted`, `findings` holds the accepted ones only, and with finding ids
(`review show F3 F5`) only those. With `--brief` it is instead a small object
of its own: `iteration`, `counts`, `duplicate_candidates`, `findings` (one
entry per finding: `id`, `severity`, `category`, `file`, `line`,
`reported_by`, `triage`, `problem`, `possible_duplicates`) and
`pre_existing_count`.

| Key | Type | Meaning |
| --- | --- | --- |
| `generated_at` | string | When it was built. |
| `iteration` | integer | The round. |
| `lineage` | string | The workflow, branch and base the round count is kept for. |
| `snapshot` | object | As in `review consolidate`. |
| `coverage` | object | As in `review consolidate`. |
| `reviewers` | list | As in `review consolidate`. |
| `counts` | object | As in `review consolidate`. |
| `duplicate_candidates` | list | As in `review consolidate`; with `--brief` or finding ids, only the pairs whose findings are all in `findings`. |
| `findings` | list | As in `review consolidate`; with `--brief`, the short entries above. |
| `pre_existing` | list | As in `review consolidate`; `--accepted` and finding ids leave it as it is. |
| `pre_existing_count` | integer | Only with `--brief`: how many pre-existing findings there are, in place of `pre_existing`. |
| `surrounding` | object | Only when the round carried surrounding context. |
| `measurement` | object | Only after a `review run --surrounding`. |

### `review status`

Object. With `--design` the last pass is `final_revision`, in place of the
code keys named below, and there is no `max_review_iterations`.

| Key | Type | Meaning |
| --- | --- | --- |
| `iteration` | integer | The round. |
| `max_iterations` | integer | The round budget: `review.code.max_iterations`, or with `--design` `review.design.max_iterations`. |
| `max_review_iterations` | integer | Without `--design` only: the same value as `max_iterations`, under the key it had before the setting was renamed. |
| `blocking` | list of strings | The ids of the unresolved blocking findings. |
| `blocking_count` | integer | How many. |
| `wanted` | list of strings | The ids of the unresolved findings that keep the loop open, which `re_review_recommended`, `iteration_budget_exhausted` and the final pass are about: `blocking`, or with `review.whole_change_recheck` on, everything above Low. |
| `accepted_count` | integer | How many findings are accepted. |
| `re_review_recommended` | boolean | Whether another round is warranted and within budget; with `review.whole_change_recheck` on, by its loop. |
| `iteration_budget_exhausted` | boolean | Whether the round budget is spent; false for a review that finished on a clean whole-change round (`review.whole_change_recheck`). |
| `coverage` | object or null | As in `review consolidate`; `null` for a report without one. |
| `reviewers_partial` | integer | Reviewers of this snapshot handed the change as a file. |
| `over_budget` | boolean | Whether the round ran only because `--force` sent it past `review.context.max_chars`. |
| `counts` | object | As in `review consolidate`. |
| `final_fix` | string or null | Where the last round's fix stands once the budget is spent, or once a review with `review.whole_change_recheck` finished with accepted findings left: `pending`, `retest`, `done`, `blocked` or `unaccepted`; `null` before. With `--design`: `final_revision` -- `pending`, `done`, `blocked`, `approved`, `implemented` or `unaccepted`. |
| `final_fix_pending` | boolean | Whether that pass is still owed. With `--design`: `final_revision_pending`. |
| `whole_change_recheck` | boolean | Only without `--design`: `review.whole_change_recheck`. |
| `round_scope` | string or null | Only without `--design`: `fix` or `whole`, what the reported round reviewed; `null` with no report. |
| `next_review` | string or null | Only without `--design`: the round to run next, `fix` or `whole`, as `review snapshot` will take it (`fix` only when findings are accepted); `null` when none is, and always with `review.whole_change_recheck` off. |
| `surrounding` | object | Only when the round carried surrounding context. |
| `round_tests` | object | Only without `--design`, with `review.start_before_tests` on and a report: `state` -- `usable`, `pending`, `failed`, `changed` or `unchecked` -- and `detail`, a sentence, about the round the report holds. Accepting a finding and the fix brief wait for `usable` (or `unchecked`). With `failed` or `changed` the round is not used, so while a round is left `re_review_recommended` is true and, with `review.whole_change_recheck` on, `next_review` is `whole` (as in `status`'s `review`), whatever the findings say; `pending` leaves both as the findings set them. `unchecked` is only for a report taken with the option off. |
| `enabled` | boolean | Only with `--design`: whether the stage runs. |
| `mode` | string | Only with `--design`: `on`, `off` or `auto`. |
| `reason` | string or null | Only with `--design`: why `auto` decided as it did; `null` under `on` and `off`. |
| `reviewers` | list of strings | Only with `--design`: the design panel's ids. |
| `panel_source` | string | Only with `--design`: `fit`, `code`, `global` or `project`. |
| `optimization` | object | Only with `--design`: what the next design round would decide. |

### `design approve`

Object: the approval, as `state.json` holds it under `design_approval`.

| Key | Type | Meaning |
| --- | --- | --- |
| `sha256` | string | The plan's sha256. |
| `plan` | string | The plan, relative to the repository. |
| `approved_at` | string | When it was approved. |
| `open_findings` | list of strings | The ids of the design findings still open. |
| `open_findings_of_current_plan` | boolean or null | Whether those come from a review of this plan text; `null` with none open. |
| `design_round` | string or null | The design round it was given over; `null` with none. |
| `decisions_sha256` | string or null | The sha256 of the answers to the design questions as they were; `null` when none were asked. |
| `already_approved` | boolean | Whether this plan was already approved over this round and these answers, so nothing was recorded. |
| `workflow` | string | The workflow. |

### `design questions show`

Object: the questions asked before the plan is written, as `state.json` holds
them under `design_questions` -- see [Design questions](workflow.md#design-questions).

| Key | Type | Meaning |
| --- | --- | --- |
| `mode` | string | `off`, `auto`, `on` or `grill`, from `design.ask_questions`. |
| `state` | string | `off`, `none`, `open`, `round-required` or `answered`. |
| `pending` | boolean | `true` only while a question is open. |
| `questions` | list | Each question, oldest first (only the open ones with `--open`): `id`, `round`, `by` (`orchestrator` or `architect`), `topic`, `question`, `why`, `options` (`key`, `text`), `recommended` (`key`, `reason`, or `null`), `asked_at`, `answer` (`kind` -- `option`, `text` or `delegated` --, `text`, `answered_at`, or `null` while open) and `history` (earlier answers, each with `revised_at`). |
| `rounds` | list | Each architect round: `round`, `by`, `recorded_at`, `count`. |
| `decisions_file` | string or null | `decisions.md`, relative to the repository; `null` until something is recorded. |
| `workflow` | string | The workflow. |

## Workflow state

### `status`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `verdict` | string | `continue` or `stop-and-report`. |
| `reasons` | list of strings | Why it is `stop-and-report`. |
| `stalls` | list | In-flight stages that look stuck or dead: `token`, `stage`, `started_at`, `elapsed_seconds`, `deadline_seconds`, `pid`, `process_alive`, `reason`. |
| `abandoned_stages` | list of strings | The stages this call found dead and marked `abandoned`. |
| `in_flight` | object | What is running now, keyed by token. |
| `review` | object | `iteration`, `max_iterations`, `max_review_iterations` (the same value), `blocking`, `wanted`, `accepted`, `refused_for_size`, `identical_rounds`, `final_fix`, `final_fix_pending`, `next_review`, `round_tests` (values as in `review status`; `round_tests` is `null` when that leaves it out), `start_before_tests` (always present, a bool: whether `review.start_before_tests` is on). |
| `design_review` | object | `enabled`, `mode`, `reason`, `iteration`, `max_iterations`, `blocking`, `wanted`, `accepted`, `refused_for_size`, `identical_rounds`, `final_revision`, `final_revision_pending`, `optimization` (values as in `review status --design`). |
| `design_approval` | object | `required`, `state` (`pending`, `stale`, `approved`, `no-plan`, `not-required` or `implemented-unapproved`), `pending`, `stale_reason` (`plan-changed`, `reviewed-since`, `decisions-changed` or `null`) and the rest -- see [Approval](workflow.md#approval). |
| `design_questions` | object | `mode` (`off`, `auto`, `on` or `grill`), `state` (`off`, `none`, `open`, `round-required` or `answered`), `pending`, `open`, `answered`, `total`, `architect_rounds`, `max_rounds`, `decisions_file` -- see [Design questions](workflow.md#design-questions). |
| `progress` | object | `updates` (`on`, `off` or `auto`), `interval_seconds`, `quiet_notice_seconds`, `wait_seconds` (the default wait of `jobs wait`, null already resolved) -- see [Progress reports](workflow.md#progress-reports). |
| `instructions` | object | `in_force`: one entry per instruction source, `role` (a role, or `reviewers.<id>` / `design_reviewers.<id>` for a seat), `layer` (`global` or `project`; a seat's is the layer its panel came from), `kind` (`inline` or `file`), `path` (relative; `""` for `inline`), `chars`, `problem` (why a file gave nothing; `""` when read); `orchestrator`: the orchestrator's joined text, `""` when none -- see [Standing instructions](configuration.md#standing-instructions-instructions). |
| `implementation` | object | `unit_tests` (`worktree` or `after_merge`). |
| `units_judge` | object or null | The units judge's latest record, as `state.json` keeps it under `units_judge` (see `state show`), plus `for_current_plan`: whether its `plan_sha256` -- the plan as the run wrote it -- is the plan's sha256 now (`false` after a hand edit or `units join`). `null` when no record exists, as with no `units_judge` role. |
| `budgets` | object | Per stage: `used`, `limit`, `remaining`. |
| `total_delegated_runs` | object | `used` and `limit`. |
| `runtime_remaining_seconds` | integer or null | The delegated runtime left, rounded up; `null` without a limit. |
| `runtime` | object | `used`, `limit`, `remaining`, `suspended`. |
| `tokens` | object | What `tokens show --json` prints. |
| `optimization` | object | What the next `review run` would decide, as in `review run`. A fix-only re-review round's `conditional` has records with `when: re-review` -- see [Roles a round does not need](reviews.md#roles-a-round-does-not-need). |
| `tiers` | object | `implementer` and `review_fixer`: the `tier_choice` the stage's last run recorded -- `tier` (a tier name, or `null` for the role's own model), `source` (`auto`, `explicit` or `off`), `reason` (display text), `cause` (`light`, `retry`, `size`, `risk`, `doubt` or `caller`; what to count on) -- or `null` when that run recorded none (no `light` tier and no `--tier`, or `optimization.auto_tier: false`). |
| `acceptance` | object or null | `null` when no acceptance is recorded; otherwise (`workflow accept`) the entry -- `tree`, `head`, `accepted_at`, `note`, `reviewed`, `tested`, as in [`workflow accept`](#workflow-accept) -- plus `matches_working_tree` (`true`, `false`, or `null` when git could not compare, or when a submodule has edits inside it, which are in no tree and so leave a match unknown), `changed_since` (the files changed since, those under this workflow's folder (`<workspace.dir>/workflows/<id>`) left out, `[]` when it matches, `null` when unknown) and `dirty_submodules` (the submodules with uncommitted or untracked changes inside, `[]` for none, `null` when git could not check them). |
| `workflow` | string | The workflow. |
| `also_active` | list of strings | Other workflows that look live in this working tree. |

### `state show`

Object: `state.json` as it is.

| Key | Type | Meaning |
| --- | --- | --- |
| `version` | integer | `1`. |
| `runs` | list | Kept for the file's format; nothing writes to it. |
| `ledger` | object | The budget ledger: `epoch`, `started_at`, `attempts`, `in_flight`, `signatures`, `total_delegated_runs`, `runtime_seconds`, `tokens` and the rest. |
| `updated_at` | string | When the file was last written. |
| `events` | list | Every recorded stage event, oldest first: `stage`, `status`, `at`, and what the stage recorded besides. A work unit's implementer end event carries `unit` and `in_place` (whether it ran in your tree rather than a worktree; events written before the key existed have none). |
| `design_approval` | object | Only once a plan was approved: as `design approve --json` prints it, less `already_approved` and `workflow`. |
| `design_questions` | object | Only once a design question or round was recorded: `questions` and `rounds`, as `design questions show --json` prints them. |
| `units_judge` | list | Only once the units judge ran: its records, oldest first, the last 20 kept. Each has `status` (`ok`, `unparsed`, `invalid`, `failed`, `timed_out`, `stalled`, `budget_spent` or `refused`), `attempted`, `answer` (`single`, `units` or `null`), `proposed` (the proposed units' `name`, `kind`, `files`, `depends_on`, `steps`, or `null`), `reason`, `architect` (`split` -- `single`, `units` or `unreadable` --, `units`, `error`), `used` (whether the plan as written reflects the answer), `outcome` (`applied`, `same`, `kept`, `not_applied` or `not_written`), `restored`, `plan_written`, `units_span_sha256`, `problems`, `plan_sha256_before`, `plan_sha256`, `resumed`, `provider`, `model`, `usage`, `duration`, `warnings`, `at`. Free text is redacted and capped; the judge's raw answer is never kept. These are not run-log events: the run's own `units_judge` event is the ledger's. |

### `budget show`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `started_at` | string | When the budgets started. |
| `budgets` | object | Per stage: `used`, `limit`, `remaining`. |
| `total_delegated_runs` | object | `used` and `limit`. |
| `runtime_remaining_seconds` | integer or null | The delegated runtime left, rounded up; `null` without a limit. |
| `runtime` | object | `used`, `limit`, `remaining`, `suspended`. |
| `signatures` | object | Per stage: how many times in a row it produced the same outcome. |
| `in_flight` | object | What is running now, keyed by token. |
| `stalls` | list | As in `status`. |
| `tokens` | object | What `tokens show --json` prints. |
| `passes` | object | Per stage whose work units share an attempt: `key` (the plan hash the pass is for) and `pieces` (the units run in it). |

### `tokens show`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `by_stage` | object | The account per stage. |
| `by_label` | object | The account per label: a reviewer id, `architect:resumed`, a tier label. |
| `totals` | object | The sums: `runs`, `measured_runs`, `priced_runs`, `tool_reported_runs`, `input_tokens`, `output_tokens`, `total_tokens`, `cache_read_tokens`, `cache_write_tokens`, `billed_tokens`, `cost_usd`, `prompt_chars`, `tool_uses`, `tool_output_chars`, `tool_uses_by_name`. |
| `complete` | boolean | Whether every run reported its tokens; `false` makes the sums a floor. |
| `priced` | boolean | Whether every run reported a cost. |

### `optimization report`

Object. The keys below `by_context` are described in [optimization](cli.md#optimization).

| Key | Type | Meaning |
| --- | --- | --- |
| `rounds` | integer | Code review rounds recorded. |
| `ran` | integer | Those that ran. |
| `refused` | integer | Those refused. |
| `refused_by` | object | Refusals by what refused them: `gate`, `context`. |
| `levels` | object | Rounds per level in force. |
| `gates` | object | Rounds per gate verdict: `allow`, `warn`, `refuse`. |
| `escalated` | integer | Rounds escalated by a high-risk path. |
| `escalation_patterns` | object | Escalations per pattern. |
| `always_escalated` | boolean | Whether every round escalated. |
| `panel_reduced` | integer | Rounds whose panel was cut. |
| `conditional` | object | `added`, `left_out`, `declared_rounds`. |
| `relevance` | object | Roles a code round had nothing for: `judged`, `added`, `left_out`, `left_out_by_level`, `estimated_saving`. |
| `design_relevance` | object | The same for design rounds. |
| `re_review` | object | The seats fix-only re-review rounds left out or kept for an open finding (`when: re-review` records), with the keys of `relevance`; counted apart from it and from `conditional`. |
| `tiers` | object | `implementer` and `review_fixer`, from the run events that recorded a `tier_choice`: `runs`, `by_source` (`auto`, `explicit`, `off`), `by_tier` (a tier name, or `own_model`), `light_failed` (runs on `light` that did not end `ok` or did not answer, a run whose model could not be resolved included), `retried_on_role_model` (runs the CLI sent to the role's own model after a failed light run, counted on the run event's `tier_choice.cause` -- `light`, `retry`, `size`, `risk`, `doubt` or `caller` -- never on its `reason`, which is display text). |
| `rounds_without_a_test_result` | integer | Rounds with no test result recorded for the gate. |
| `reviewer_runs` | integer | Code review reviewer runs. |
| `measured_runs` | integer | Those that reported usage. |
| `billed_tokens` | integer | What they billed. |
| `billed_per_round` | number or null | Per round that ran. |
| `estimated_saving` | number | The estimate for the refused rounds. |
| `design_rounds` | integer | Design rounds that ran. |
| `design_refused` | integer | Design rounds refused. |
| `design_reviewer_runs` | integer | Design reviewer runs. |
| `design_measured_runs` | integer | Those that reported usage. |
| `design_billed_tokens` | integer | What they billed. |
| `design_billed_per_round` | number or null | Per design round that ran. |
| `tool_reported_runs` | integer | Code runs that reported tool use. |
| `tool_output_reported_runs` | integer | Code runs that reported tool output. |
| `tool_uses` | integer | Their tool calls. |
| `tool_output_chars` | integer | Their observed tool output. |
| `tool_uses_per_run` | number or null | Per reporting run. |
| `tool_output_chars_per_run` | number or null | Per run that reported output. |
| `design_tool_reported_runs` | integer | `tool_reported_runs`, for design runs. |
| `design_tool_output_reported_runs` | integer | `tool_output_reported_runs`, for design runs. |
| `design_tool_uses` | integer | `tool_uses`, for design runs. |
| `design_tool_output_chars` | integer | `tool_output_chars`, for design runs. |
| `design_tool_uses_per_run` | number or null | `tool_uses_per_run`, for design runs. |
| `design_tool_output_chars_per_run` | number or null | `tool_output_chars_per_run`, for design runs. |
| `by_context` | object | Code rounds `with` and `without` surrounding context. |
| `paired` | object | Runs of one snapshot with and without it: `pairs`, `pairs_total`, `pairs_listed`, `with`, `without`, `delta`, `note`. |
| `scorecard` | object | `code`, `design` and `total`: what each reviewer reported, what was decided, what it cost. |
| `architect_revisions` | object | `attempts`, `resumed`, `fresh`, `fallbacks`. |
| `units` | object | Only when work units or the units judge left anything on record: the plans split out of the workflows with implementer runs, unit runs in parallel, in place or `unknown` (events from before `in_place`), merge conflicts, and the units judge's records by status, answer, outcome, `used` and `restored`, its architect-to-judge transitions and its usage. |

### `progress record`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `stage` | string | The stage recorded. |
| `repeats` | integer | How many times in a row it produced this signature. |
| `stop` | boolean | Whether that reached the limit, so the loop should stop. |

### `workflow list`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `current` | string | The workflow this command resolved to. |
| `workflows` | list | Every workflow here, most recently active first: `workflow`, `dir`, `started_at`, `updated_at`, `last_activity_monotonic`, `last_stage`, `last_status`, `in_flight` (list of stages), `runs`. |

### `workflow show`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `workflow` | string | The workflow id. |
| `origin` | string | Which rule chose it: `requested` (`--workflow`), `environment` (`DEV_ORCHESTRA_WORKFLOW`), `session` (the host's session id), `pointer` (`current.json`) or `new`. |
| `dir` | string | Its artifacts directory. |
| `container` | string | The `.ai/` directory. |
| `root` | string | The repository root. |
| `also_active` | list of strings | Other workflows that look live in this working tree. |

### `workflow accept`

Object: the acceptance, as `state.json` holds it under `workflow_acceptance`,
plus the workflow and what it replaced. `reviewed` and `tested` are relations:
`state` -- `same` (identical trees), `orchestrator-only` (only workspace or
project config files differ), `changed` (another file differs) or `unknown` (no
tree to compare with, or git failed) --, `tree` (the tree compared with, or
`null`), `files` (the differing files other than orchestrator/config ones) and
`orchestrator_files` (those ones); both lists are `null` when `unknown`. Paths
are escaped (`\xNN` for control characters) and listed in full.

| Key | Type | Meaning |
| --- | --- | --- |
| `tree` | string | The accepted git tree id of the working tree. |
| `head` | string or null | HEAD when it was accepted; `null` with no commits. |
| `accepted_at` | string | When it was accepted. |
| `note` | string or null | The user's words as passed with `--note`, redacted; `null` without one. |
| `reviewed` | object | How the tree compares with the last reviewed snapshot (`tree`, else `tested_tree`, of `review-target.json`). |
| `tested` | object | How the tree compares with the tree of the newest test result; `unknown` when that result has none, as without `review.start_before_tests`. |
| `replaced` | object or null | The acceptance this one replaced, `tree` and `accepted_at`; `null` for the first. |
| `workflow` | string | The workflow. |

### `workflow check-accepted`

Object. Nothing is printed when no acceptance is recorded (exit 8).

| Key | Type | Meaning |
| --- | --- | --- |
| `matches` | boolean | Whether `<rev>`'s tree id is exactly the accepted one, or differs from it only under this workflow's folder (`<workspace.dir>/workflows/<id>`) (exit 0; otherwise exit 1). A project config file and any other file under the workspace still count. |
| `rev` | string | The revision as given. |
| `rev_tree` | string | Its tree id. |
| `accepted_tree` | string | The accepted tree id. |
| `accepted_at` | string | When it was accepted. |
| `files` | list of strings or null | The files that differ outside this workflow's folder, in full and escaped; `[]` on a match; `null` when git could not list them. |
| `workflow` | string | The workflow. |

### `summary`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `stages` | object | The last status recorded for each stage; `workflow_acceptance` only beside a recorded acceptance. |
| `counts` | object | The code review's counts, as in `review consolidate`; `{}` without a report. |
| `design_counts` | object | `reviewers_ok` and `reviewers_total` of the design review; `{}` without a design report. |
| `tokens` | object | What `tokens show --json` prints. |
| `models` | object | Per role: `provider`, `family`, `version`. |
| `reviewers` | list | `id`, `provider`, `model` (as the text prints it), `status`, in the text's order. |
| `instructions` | list | The instruction sources in force, each as in `status`'s `instructions.in_force`; `[]` without any. |
| `skipped` | object | `refused`, `refused_by`, `design_refused`, `panel_reduced`, named as `optimization report --json` names them. |
| `resume` | object | How a new session continues this workflow: `workflow` (the id), `argument` (`--workflow <id>`), `env` (`{"DEV_ORCHESTRA_WORKFLOW": "<id>"}`); `null` without a workflow id -- see [Continuing in a new session](workflow.md#continuing-in-a-new-session). |
| `acceptance` | object or null | As in `status`; `null` when no acceptance is recorded. |

## Projects

Experimental: these commands and their keys may change in a later release
([cli](cli.md#project)). A path here is relative to the repository root, with
`/` separators, except one under a `projects.dir` outside the repository,
which is absolute. No pid, process state, deadline or plan hash is printed.

### `project init`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `title` | string | Its title. |
| `created_at` | string | When it was created. |
| `project_file` | string | Its `project.md`. |
| `definition_dir` | string | The folder of its definition. |
| `state_dir` | string | The folder of its local state, in the workspace. |
| `definitions_in_workspace` | boolean | Whether the definition is kept in the workspace (no `projects.dir`). |

### `project task new`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `task` | string | The task's id. |
| `title` | string | Its title. |
| `depends_on` | list of strings | Its dependencies, in the order given, each once. |
| `undefined_dependencies` | list of strings | Those not defined yet. |
| `task_file` | string | Its `tasks/<task-id>.md`. |

### `project list`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `projects` | list | One entry per Project, by id: `id`, `title`, `status` (`ok`, `missing`, `no_definition`, `unsupported_format` or `unreadable`), `tasks` (how many are defined), `states` (each stored state, `draft`, `ready`, `running`, `awaiting-acceptance`, `done`, `rejected` and `on-hold`, with how many tasks are in it, zeros included), `drift` and `unreadable` (how many entries `project show` lists). |
| `definitions_dir` | string or null | The folder the definitions are kept in; `null` when a link on the way refuses it. |
| `definitions_in_workspace` | boolean | Whether the definitions are kept in the workspace. |

### `project show`

Object. An entry with no value has `null`; every key is always printed.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `title` | string | Its title; `""` when its `project.md` could not be read. |
| `status` | string | As in `project list`. |
| `definition_dir` | string or null | The folder of its definition. |
| `state_file` | string or null | Its local `state.json`. |
| `tasks` | list | One entry per defined task, by id: `id`, `title`, `state` (the stored state), `shown` (what to read: the state, or `waiting-for-answer`, `awaiting-report`, `no-activity` or `blocked`), `depends_on`, `waiting_on` (the dependencies not `done`, for a `draft` or `ready` task), `milestone`, `issue`, `decision` (`kind` and `at`, or `null`), `workflow` (the current workflow, or `null`), `workflows` (the ids of every linked workflow), `human` (what you are asked to do, or `null`), `next_command`, `hint`, `notes` (list of strings) and `changed_since_confirmed` (`true` when the task file differs from the one hashed by its last confirmation, or a resume or hold since; `null` for a draft, for a task never confirmed with a hash, or when the file was not read). `workflow` holds `id`, `exists`, `not_started` (`true` for a workflow `project task start` linked that has not run yet: it is not drift), `in_flight` and `stalled_stages` (lists of stages), `plan_approval` (the approval state, or `null`), `plan_pending`, `questions_open` (how many), `verdict` (always `null` for now) and `status_command`. `metrics` holds what the task's linked workflows cost, each counted once ([project](project.md#reading-the-totals)): `workflows` and `send_backs` (how many), `cost_usd` and `priced` (`false` when a run had no price), `tokens` (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `total_tokens`, `billed_tokens`) and `tokens_complete`, `run_time_seconds` and `run_time_complete`, `from_copy` (the workflows taken from their `project task report` copy), `unread` (those neither read nor copied), `reviewers` (the reviewer runs: one entry per review stage and role, `stage` (`review` or `design_review`), `role`, `runs` and `ids` (the reviewer ids that ran, sorted); code review first, then by role) and `reviewers_complete`. A flag is `false` when its figure is only a lower bound. |
| `outcomes` | object | `accepted` and `rejected` (how many tasks are `done` and `rejected` now) and `success_rate` (`accepted / (accepted + rejected)`, rounded to 4 places; `null` when neither has any). |
| `next` | list | The tasks that can start now, by id: `task`, `command`. |
| `waiting_on_human` | list | The tasks waiting on you, by id: `task`, `shown`, `action`. |
| `unreadable` | list | What could not be read: `subject` (`project.md`, `tasks/<file>` or `state.json`), `reason`, `task` (`""` when it is about no one task). |
| `drift` | list | Where the definition, the local state and the workspace disagree: `kind`, `subject`, `message`, `hint`. |
| `active` | object | The task being worked on: `record` (or `null`) and `problem` (`""` when there is none). |

### `project task start`

Object. A refusal prints nothing on stdout.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `task` | string | The task's id. |
| `workflow` | string | The workflow linked: `<project>.<task>-<n>`. |
| `n` | integer | Its number. |
| `base_commit` | string or null | The commit the task started from, recorded on its first start; `null` when the repository had no commit then. |
| `first_start` | boolean | Whether this is the task's first workflow. |
| `active` | object | The active record taken: `project`, `task`, `workflow` and `claim` (a value new on every take). |
| `steps` | list of strings | What to do next: continue with `--workflow <id>` in a new session, then `project task report`. After a send-back with a reason, the reason comes first. |
| `notes` | list of strings | With `--force`, the workflows whose activity could not be read; after a send-back, why its stored note is left out. |
| `send_back` | object or null | After a send-back: `note` (the reason, or `null` when there is none or it is left out), `at`, `by` (`human`, `model`, or `null`). `null` for any other start. |

### `project task link`

Object. A refusal prints nothing on stdout.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `task` | string | The task's id. |
| `workflow` | string | The workflow linked. |
| `state` | string | The task's state now: `running`, or `draft` for a task not confirmed. |
| `base_commit` | string or null | The commit the task started from, as in `project task start`. |
| `active` | object or null | The active record taken, as in `project task start`; `null` for a draft. |
| `notes` | list of strings | That a draft stays a draft, and with `--force` the workflows whose activity could not be read. |

### `project task report`

Object. A refusal prints nothing on stdout.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `task` | string | The task's id. |
| `workflow` | string | The workflow reported. |
| `result` | object | The entry added to the task's `results` in `state.json`: `workflow`, `copied_at`, `pr_url` (or `null`), `summary` and `summary_author` (`"model"`; both `null` without `--summary`), `tree` (the working tree's tree id), `head` (or `null`), `base_commit`, `changed_files` (up to 200 paths changed since `base_commit`, or `null` when that is not recorded or not in the repository) and `changed_files_total`, `tokens` (the totals of `tokens show`, with `complete` and `priced`, or `null`), `findings` (`accepted`, `rejected` and `other`, counted from the code review; `null` without one), `run_time` (`seconds` and `complete`, the workflow's run time as `project show` counts it; `null` when its `state.json` could not be read; absent from copies made by older releases), `reviewer_runs` (`entries`, as `metrics.reviewers` of `project show`, and `complete`; `null` and absent as for `run_time`) and `dirty_submodules`. |
| `active_released` | boolean | Whether the active record was released; `false` when another task holds it or it could not be released (a warning on stderr says what to delete). |
| `notes` | list of strings | What could not be copied and why, that the active record was not held, and with `--force` the workflows whose activity could not be read. |

### `project task confirm`

Object. A refusal prints nothing on stdout. The six decision commands print
the same keys.

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | The Project's id. |
| `task` | string | The task's id. |
| `decision` | object | The entry written as the task's `decision` and added to its `decision_history`: `kind` (`confirmed`, `accepted`, `rejected`, `sent-back`, `held` or `resumed`), `at`, `by` (`human` or `model`), `note` (stored redacted, or `null`), then `task_hash` (the task file's sha256, for `confirm`, `reject`, `hold` and `resume`) or `tree` (the reported tree, for `accept` and `send-back`; `null` for a send-back whose report holds none), and `workflow` (the current workflow, or `null`). |
| `previous_state` | string | The task's stored state before. |
| `state` | string | Its stored state now. |
| `active_released` | boolean | Whether the active record was released: only `accept`, `reject` and `hold` release it, when this task holds it. |
| `dependents` | list | The tasks that depend on this one, by id: `task`, `shown` (as `project show` gives it) and `startable` (whether it is in `project show`'s `next`). |
| `steps` | list of strings | What to do next. |
| `notes` | list of strings | What to know: an earlier decision that was ignored, `by: model`, for `accept` a task file changed since the confirmation or a `workflow accept` record without a note, a send-back with no reported tree, an active record that could not be released. |

### `project task accept`

Object, with the keys of [`project task confirm`](#project-task-confirm).

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | As in `project task confirm`. |
| `task` | string | As in `project task confirm`. |
| `decision` | object | As in `project task confirm`, with `tree`. |
| `previous_state` | string | As in `project task confirm`. |
| `state` | string | As in `project task confirm`. |
| `active_released` | boolean | As in `project task confirm`. |
| `dependents` | list | As in `project task confirm`. |
| `steps` | list of strings | As in `project task confirm`. |
| `notes` | list of strings | As in `project task confirm`. |

### `project task reject`

Object, with the keys of [`project task confirm`](#project-task-confirm).

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | As in `project task confirm`. |
| `task` | string | As in `project task confirm`. |
| `decision` | object | As in `project task confirm`, with `task_hash`. |
| `previous_state` | string | As in `project task confirm`. |
| `state` | string | As in `project task confirm`. |
| `active_released` | boolean | As in `project task confirm`. |
| `dependents` | list | As in `project task confirm`. |
| `steps` | list of strings | As in `project task confirm`. |
| `notes` | list of strings | As in `project task confirm`. |

### `project task send-back`

Object, with the keys of [`project task confirm`](#project-task-confirm).

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | As in `project task confirm`. |
| `task` | string | As in `project task confirm`. |
| `decision` | object | As in `project task confirm`, with `tree`. |
| `previous_state` | string | As in `project task confirm`. |
| `state` | string | As in `project task confirm`. |
| `active_released` | boolean | Always `false`. |
| `dependents` | list | As in `project task confirm`. |
| `steps` | list of strings | As in `project task confirm`. |
| `notes` | list of strings | As in `project task confirm`. |

### `project task hold`

Object, with the keys of [`project task confirm`](#project-task-confirm).

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | As in `project task confirm`. |
| `task` | string | As in `project task confirm`. |
| `decision` | object | As in `project task confirm`, with `task_hash`. |
| `previous_state` | string | As in `project task confirm`. |
| `state` | string | As in `project task confirm`. |
| `active_released` | boolean | As in `project task confirm`. |
| `dependents` | list | As in `project task confirm`. |
| `steps` | list of strings | As in `project task confirm`. |
| `notes` | list of strings | As in `project task confirm`. |

### `project task resume`

Object, with the keys of [`project task confirm`](#project-task-confirm).

| Key | Type | Meaning |
| --- | --- | --- |
| `project` | string | As in `project task confirm`. |
| `task` | string | As in `project task confirm`. |
| `decision` | object | As in `project task confirm`, with `task_hash`. |
| `previous_state` | string | As in `project task confirm`. |
| `state` | string | As in `project task confirm`. |
| `active_released` | boolean | Always `false`. |
| `dependents` | list | As in `project task confirm`. |
| `steps` | list of strings | As in `project task confirm`. |
| `notes` | list of strings | As in `project task confirm`. |

## Agents

Experimental: these commands and their keys may change in a later release
([cli](cli.md#agent)). Each agent is an object with the same keys in both
commands:

- `id`, `name` (strings): the agent's id and the name in it.
- `kind` (string): `role`, `tier`, `code-reviewer`, `design-reviewer` or
  `judge`.
- `does` (string): `orchestrate`, `design`, `implement`, `fix`, `code review`,
  `design review` or `judge`.
- `specialty` (string): a reviewer's `role`, otherwise `general`.
- `provider` (string), `model` (object: `family`, `version`).
- `resolved` (string or null): the model it resolves to; `null` under
  `--fast` and when it does not resolve.
- `resolution` (string): `ok`, `not-checked` (`--fast`), `cli-missing`,
  `unknown-provider`, `unresolvable-model` or `adapter-error`.
- `candidates` (list): `id` (a tier's id, or `null` for a reviewer's
  high-risk model), `provider`, `family`.
- `permission` (string): `write` or `read-only`.
- `enforcement` (object): `status` (the provider's read-only report status,
  `not-checked`, `cli-missing`, `unknown-provider`, `error`, or `not-needed`
  for a write seat), `detail`, `line` (as `doctor` words the status),
  `problems` and `notes` (lists of strings: the refusals and the warning of
  this seat).
- `timeout` (object): `seconds`, `source` (`project`, `global` or `default`).
- `budgets` (object): each `budgets` key the seat spends, with its value.
- `instructions` (object): `present`, `chars`, and `sources`, each with
  `role`, `layer`, `kind`, `path`, `chars` and `problem`, as `status` lists
  them; a seat's own reads `reviewers.<name>` or `design_reviewers.<name>`.
  The text is never printed.
- `options` (list of strings): the names of the seat's options, never their
  values.
- Only for a reviewer: `when` (string or null; `null` for `always`), `origin`
  (string, as `reviewer list` labels it) and `from_code_panel` (boolean).
- Only for a tier: `of` (string, its role's id).

### `agent list`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `fast` | boolean | Whether `--fast` was given. |
| `agents` | list | Every seat, as above, in the order the text lists them. |
| `notes` | list of strings | What the providers and the model resolution said, each once. |

### `agent show`

Object.

| Key | Type | Meaning |
| --- | --- | --- |
| `fast` | boolean | Whether `--fast` was given. |
| `agent` | object | The seat, as above. |
| `notes` | list of strings | As in `agent list`, for this seat. |
