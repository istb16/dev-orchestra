# The 1.6.0 baseline: real bugs found after release

This list fixes the baseline that 2.0 is measured against (design 7.4). It
holds the 22 bugs that the two post-release reviews of 1.6.0 found and that
were fixed: the 19 of issue #451 (the review of #426-#449, fixed by #453) and
the 3 of issue #454 (the November review of #413 and #415, fixed by #455).

## Definition

A real bug in a release sweep (design 7.4) is a sweep finding that is

- triaged `accepted`,
- of severity `medium` or higher,
- of a category other than `pre-existing` and `docs-style`, and
- introduced within the release's range (not `pre-existing` under the
  ported split).

The 22 were found before this definition existed, by reviews that counted
every confirmed finding. Each row says whether it counts under 7.4.

## Totals

| Total | Count |
| --- | --- |
| Listed | 22 |
| Counts under 7.4 | 5 |
| Introduced inside `v1.5.0..66067261be` (the merge of #449) | 22 |

The target in `report metrics` is read against the listed total until the
owner fixes it before T5 (plan open question 1); T5 reads the in-range total
(open question 2).

## Method

From local git only, with the PR texts of the fix and introducing PRs:

- **Location** is the file and line at the fix merge's first parent
  (`git show <fix merge>^1`).
- **Introduced by** is the PR whose merge first brought the faulty lines to
  `main`: `git blame` of the lines the fix removed or changed, at the fix
  merge's first parent, then the first first-parent commit of `v1.6.0` that
  contains the blamed commit. Where the code was moved after it was written,
  `git log -L` follows it back to where it first appeared (`method` in the
  evidence file).
- **Introducing range** is the introducing merge's first parent to the merge,
  with the first release tag that contains it (`git tag --contains`).

Every sha is recorded in full in `baseline-1.6.0-evidence.tsv`: the blamed
commit with its subject line, the introducing merge, the fix merge, the
`location`, and (for `log -L`) the file the code first lived in
(`followed_from`).
`tests/test_baseline_doc.py` checks that this document and the file agree;
`scripts/check_baseline.py` checks the ancestry against the tags and that
`git blame` of the location names the blamed commit (CI, job
`port-accounting`).

Where git disagrees with the issue's attribution, the row follows git and
the Note says so: 451-1 (the gap came with #433's coverage check; #430 had
none), 451-3 (written in #432, moved by #433), 451-19 (the note text came
with #442).

## Scope relation

The callers scope of a 2.0 code round (`review-scope.json`) lists the sites
that name a contract the change edited. A bug of this list is
**caller-caused** when the faulty site is such a consumer and the fault is a
mismatch with the contract. `tests/test_baseline_scope.py` rebuilds each one
as a reduced copy (`tests/fixtures/baseline_scope/<id>/`) and checks that the
scope keeps the site among more than fifty others of the same name.

| ID | Contract | Site in the scope | Why |
| --- | --- | --- | --- |
| 451-2 | `project_store.Paths.projects_dir` | `scripts/orchestrator/project_drift.py:78`, `_definition_place` | caller |
| 451-8 | `project_store.read_active` | `scripts/orchestrator/cli_project.py:328`, `cmd_project_show` | caller |
| 451-10 | `project_store.release_active` | `scripts/orchestrator/cli_project_task.py:404`, `cmd_project_task_report` | caller |
| 451-14 | `workflow.listing` | `scripts/orchestrator/project_run.py:426`, `live_runs` | caller |
| 454-2 | `review_snapshot._untracked_gitlinks` | `scripts/orchestrator/review_snapshot.py:288`, `_tracked_diff` | caller |
| 451-18 | the config key `projects.dir` | `references/configuration.md:726` | doc-mention |

The site is the first line that names the contract, which is not always the
line in Location:

- 451-2, 451-14 and 454-2: the site is in the same function as the location,
  and the entry shows the whole function, the location's line included.
- 451-8: line 460 is in `_show_lines`, which reads a dictionary and names no
  function. The scope holds its caller, `cmd_project_show`, where the problem
  is read and handed on; a reviewer has to follow it from there.

Not caller-caused, so not expected in a scope: 451-7 and 451-9 (an omission),
451-17 (a mention of a command, which the scope does not search for), 451-3,
451-16, 454-1 and 454-3 (the fault is inside the called function), and 451-1,
451-4, 451-5, 451-6, 451-11, 451-12, 451-13, 451-15 and 451-19 (contained in
one function).

`review range` and `release sweep` give each part of a range the same scope,
searched at the range's head. A sweep's `real_bugs` is the count to hold
against the totals above.

## The list

| ID | Title | Location (at the fix's parent) | Fix PR | Introduced by (PR, merge sha) | Introducing range | Severity | Category (7.4) | Counts under 7.4 | Note (source issue) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 451-1 | units_judge accepts a short name as covering a same-named root file | `scripts/orchestrator/units_judge.py:856` | #453 | #433 `0529a560d3` | `0529a560d3^..0529a560d3` (v1.6.0) | medium | correctness | yes | #428; #430 had no coverage check; #433 added `_covers` with this gap |
| 451-2 | `projects.dir` overlapping `<workspace.dir>/projects` reports the only definition as a duplicate | `scripts/orchestrator/project_drift.py:93` | #453 | #441 `2a9de23be8` | `2a9de23be8^..2a9de23be8` (v1.6.0) | medium | correctness | yes | #434, #435; shown by `project show` (#442) |
| 451-3 | Recorded tree ids are passed to `git diff-tree` unchecked | `scripts/orchestrator/review_tests.py:82` | #453 | #432 `b7cda43e7c` | `b7cda43e7c^..b7cda43e7c` (v1.6.0) | low | security | no | #431; the code was `acceptance.diff_paths` in #432; #433 moved it to `review_tests.tree_diff_paths` |
| 451-4 | `agent list/show` prints non-numeric `budgets` values verbatim | `scripts/orchestrator/cli_agent.py:324` | #453 | #447 `fa5db46c4f` | `fa5db46c4f^..fa5db46c4f` (v1.6.0) | low | security | no | #439 |
| 451-5 | `agent list/show` text output passes control characters through | `scripts/orchestrator/cli_agent.py:391` | #453 | #447 `fa5db46c4f` | `fa5db46c4f^..fa5db46c4f` (v1.6.0) | low | security | no | #439 |
| 451-6 | `ensure_ignore` creates a file through a dangling symlink | `scripts/orchestrator/workspace.py:588` | #453 | #441 `2a9de23be8` | `2a9de23be8^..2a9de23be8` (v1.6.0) | low | security | no | #434 |
| 451-7 | `project task new` does not enforce `MAX_TASKS` | `scripts/orchestrator/cli_project.py:194` | #453 | #442 `95ad35e706` | `95ad35e706^..95ad35e706` (v1.6.0) | low | correctness | no | #435 |
| 451-8 | `project show` text omits the `project-active.json` problem | `scripts/orchestrator/cli_project.py:460` | #453 | #442 `95ad35e706` | `95ad35e706^..95ad35e706` (v1.6.0) | low | correctness | no | #435 |
| 451-9 | `--depends-on` ids are not length-checked with the Project id | `scripts/orchestrator/cli_project.py:171` | #453 | #442 `95ad35e706` | `95ad35e706^..95ad35e706` (v1.6.0) | low | correctness | no | #435 |
| 451-10 | `project task report` can release another operation's active claim | `scripts/orchestrator/cli_project_task.py:404` | #453 | #444 `d5af2391f6` | `d5af2391f6^..d5af2391f6` (v1.6.0) | low | concurrency | no | #436 |
| 451-11 | A workflow deleted after `link` is shown as not started yet | `scripts/orchestrator/project_state.py:338` | #453 | #444 `d5af2391f6` | `d5af2391f6^..d5af2391f6` (v1.6.0) | low | correctness | no | #436 |
| 451-12 | A clock set back makes `confirm` refuse with the wrong reason | `scripts/orchestrator/project_decide.py:142` | #453 | #445 `98ed83b690` | `98ed83b690^..98ed83b690` (v1.6.0) | low | correctness | no | #437 |
| 451-13 | A rejected task's 'changed since confirmed' base differs from the references | `scripts/orchestrator/project_state.py:181` | #453 | #445 `98ed83b690` | `98ed83b690^..98ed83b690` (v1.6.0) | low | correctness | no | #437 |
| 451-14 | `start` and `link` read the workflow listing without a size bound | `scripts/orchestrator/project_run.py:425` | #453 | #444 `d5af2391f6` | `d5af2391f6^..d5af2391f6` (v1.6.0) | low | performance | no | #436; through `project_run.live_runs` |
| 451-15 | A git-tracked `.ai/` shows 'changed since' right after acceptance | `scripts/orchestrator/acceptance.py:351` | #453 | #432 `b7cda43e7c` | `b7cda43e7c^..b7cda43e7c` (v1.6.0) | low | correctness | no | #431 |
| 451-16 | A failed snapshot that cannot remove the stale diff hides git's reason | `scripts/orchestrator/review_snapshot.py:627` | #453 | #449 `66067261be` | `66067261be^..66067261be` (v1.6.0) | low | correctness | no | #443 |
| 451-17 | references omit `workflow accept` exit 2 caused by submodules | `references/cli.md:1493` | #453 | #432 `b7cda43e7c` | `b7cda43e7c^..b7cda43e7c` (v1.6.0) | low | docs-style | no | #431 |
| 451-18 | references keep an outdated sentence on `projects.dir` | `references/configuration.md:726` | #453 | #441 `2a9de23be8` | `2a9de23be8^..2a9de23be8` (v1.6.0) | low | docs-style | no | #434 |
| 451-19 | `project_state` calls a live process 'a stopped run' | `scripts/orchestrator/project_state.py:496` | #453 | #442 `95ad35e706` | `95ad35e706^..95ad35e706` (v1.6.0) | low | docs-style | no | #436; the note text came with #442; the issue cites #436 |
| 454-1 | Removing a tracked submodule drops the removal from a fix-only round's diff | `scripts/orchestrator/review_snapshot.py:999` | #455 | #415 `cd3b2dd4e8` | `cd3b2dd4e8^..cd3b2dd4e8` (v1.6.0) | medium | correctness | yes | #415 |
| 454-2 | Excluding a nested repository also drops the files under it | `scripts/orchestrator/review_snapshot.py:287` | #455 | #415 `cd3b2dd4e8` | `cd3b2dd4e8^..cd3b2dd4e8` (v1.6.0) | medium | correctness | yes | #415 |
| 454-3 | A nested repository replaced by a same-named file drops that file | `scripts/orchestrator/review_snapshot.py:1012` | #455 | #415 `cd3b2dd4e8` | `cd3b2dd4e8^..cd3b2dd4e8` (v1.6.0) | medium | correctness | yes | #415 |
