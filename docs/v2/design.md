# dev-orchestra 2.0: overall design (#459)

Inputs: Epic #458, `grill-v2.md`, #459, #456, and the 1.x references (`architecture.md`, `workflow.md`, `project.md`, `reviews.md`, `configuration.md`). This document treats the decisions in the Epic and the grill as final and does not argue them again.

## 1. Goal and non-goals

**Goal.** Make what gets built more complete. Every place a gap can slip through gets a check: per-PR reviews that trace into callers and connected code, and a multi-model sweep before each release. A conductor casts each stage with the perspectives, models and number of agents it needs. It records every choice and outcome, so the three targets can be measured from records:

- real bugs found by the pre-release sweep: at most 11 (half of 1.6.0's 22);
- manual interventions by the conductor: fewer than in 1.x;
- cost per issue, from design to merge: at most 1.5× 1.x (#454 cost about $4.3, so about $6.5).

What 1.x does well stays: history, grill, parallel units, cheap judges, tiers and budgets.

**Non-goals.**
- Compatibility with 1.x `.ai/` records, commands or `--json`. A 1.x configuration file is converted once (8.5) and never read as it is.
- Codex or agy as a full host. 2.0 installs under both, but Claude Code is the only host it is developed for: the reply-language hooks and the session attribution are Claude Code's.
- agy as a core provider. It is used only when it works.
- Japanese translations, and promises about formats, while 2.0 is being built.
- Making redundant building the center of the design.
- A secret scanner or redactor for what is sent to providers. 1.x's output redactor stays; content scanning is out of scope.
- A daemon, a server, or networking of our own (as in 1.x).

## 2. Stages, roles and perspectives

### 2.1 Perspectives (the casting vocabulary)

| Perspective | Looks for | 1.x seat it comes from |
| --- | --- | --- |
| `correctness` | bugs, regressions, edge cases, error paths | `general` |
| `security` | authn/z, injection, traversal, secrets, unsafe defaults | `security` |
| `tests` | an untested behaviour **with a concrete failing input** (see 4.5) | `test` |
| `architecture` | layering, contracts, record and CLI shape | `architecture` |
| `callers` *(new)* | whether the callers and connected code (4.1) still hold | none (lessons 1 and 4.1) |
| `refactoring` *(new)* | needless complexity, duplication, dead paths | part of `general` |
| `performance` | complexity, I/O, memory, blocking | `performance` |
| `docs` *(new)* | docs, help text and CHANGELOG that the change makes wrong | none |
| `data` | migrations, records, reversibility | `database` |
| `cross-change` *(sweep only)* | a later PR breaking an earlier PR's premise | none (the root cause in Epic 根拠) |
| custom string | generic specialist framing | custom roles |

`frontend` and `backend` stay available as custom perspectives, with their 1.x guidance text.

### 2.2 Stages, what may be cast, and the default cast

The "Default cast" column is the fixed `source: default` cast that the base pipeline (T2) uses until casting (T6) replaces the source.

| Stage | Who acts | Perspectives that may be cast | Default cast (standard tier) |
| --- | --- | --- | --- |
| Questions (grill) | conductor + `questions ask` | none | 1 architect |
| Design | architect(s) | none (3.4) | 1 architect (claude, top family) |
| Design review | reviewers | correctness, architecture, security, tests, data, performance, docs | correctness (a different vendor from the architect), architecture; others by rule or judge |
| Approval | human, or a delegated approver (6) | none | per gate level |
| Implement | implementer(s) | none (3.4) | 1 implementer, light tier when small |
| Test | the **CLI** runs the configured commands; no model | none | none |
| Review | reviewers | all except `cross-change` | correctness (a different vendor from the implementer), callers, tests (code changes only); security, architecture and docs by rule or judge |
| Triage | conductor (host) | none | none |
| Fix | review fixer | none | 1 fixer |
| Fix check *(new)* | 1 reviewer | correctness, plus the accepted findings' perspectives | 1 cheap reviewer (4.4) |
| Acceptance | human (every level) | none | none |
| Release sweep *(new)* | panel over a range | all, including `cross-change` | 2 vendors × correctness, callers, cross-change, security, docs |

**`review.design.enabled: false` skips the design review** (the `fast` preset sets it). `start` records the setting and its file in `cast.json` (`design_skip`), so a later edit is for the next workflow. A value of `true` records nothing, and the review always runs; `auto` and null read as `true`. One function gives the state every screen and gate uses:

| State | When | What follows |
| --- | --- | --- |
| `owed` | the change is dangerous (3.2), the plan names no file or its `## Units` block cannot be read, the request or its answers changed since they were judged, or someone asked for the review | `design approve` exits 2 without a round, and `next` proposes `design review` |
| `pending` | the request or this plan is not judged yet | `design approve` applies the rules to the plan first |
| `skipped` | none of these | a human approves the plan, at every level (6.1) |

- **Asking for it.** Running `design review`, or adding a seat with `cast set --stage design_review --add`, ends the skip for the workflow: rounds, triage and approval are then as with `true`. `next` then proposes `design review` in place of the approval or `implement`.
- **An approval that rested on the skip.** Until code is written it is stale (`review-owed`) as soon as the review is owed, for any cause in the table. `implement` then exits 5 and, unlike any other refusal of its gate, writes `next.json`: the next step is `design review`.
- **After code is written.** Once `implement` has run, `design` no longer revises the plan. `cast set` refuses a new `design_review` seat, but `design review` still runs with the seats it has: a changed answer can make the review owed, and the human needs it before approving again. Where `next` would propose `design`, it proposes `design review` while that is owed, then `design approve`, accepted findings or not.
- **Cost.** While the review is skipped its seats stay in the cast and the estimate leaves them out. When the cast shows that it is owed (a danger, a plan that cannot be told, a review asked for), the cast is priced and cut again with it. A request or answers changed since they were judged are not in the cast: the estimate still leaves the review out until `design` judges them again or `design review` starts, which prices and cuts the cast before any seat runs.
- **A small change: `design --from FILE`.** The plan is written outside the CLI and no architect runs, so no round of questions is waited for and no design attempt is spent. The rules judge it as any plan, and its review is `owed` in the cases of the table and also when it names more than the few code files of the small-plan rule. Otherwise it is skipped, whatever `review.design.enabled` says. Unlike the other skips, this one may be approved by `design delegate` under `gates.level: C`: condition "reviewed" holds, and every other condition and the approver still decide. A later `design` runs the architect and ends the skip.
- **After it.** A path that only the real diff shows to be dangerous brings no design review back: the code review gets its security seat (3.2), and `accept` names the skip and the path, unless a design round reviewed the plan after all.

### 2.3 What each role may read, write and run (lesson 3)

| Role | Reads | Writes | Runs | How it is enforced |
| --- | --- | --- | --- | --- |
| architect, questioner | repo, request, `decisions.md`, `history.md` (the CLI attaches `git log` of the paths involved) | **nothing**: the CLI captures stdout into `plan.md` | none | read-only flags per adapter |
| design reviewer, code reviewer, sweep reviewer, fix checker | frozen snapshot, scope file (4.1), plan | nothing (stdout) | none | read-only |
| cast judge and approver | only what the CLI puts in the prompt, fenced as data | nothing (stdout JSON) | none | read-only, fresh session |
| implementer | repo / unit worktree | the working tree, except protected paths (4.4), which include instruction files | tests, lint, build | the push guard (8.3) blocks push from the environment. After the run, the diff check (4.7) stops on a commit, a protected path, or a file outside the approved set |
| fixer | **a throwaway worktree** (4.4) | that worktree; the apply-back filter decides what reaches the user's tree | related tests, lint | push guard, plus the apply-back filter |
| conductor (host) | everything | through CLI commands only | CLI | the skill's rules |

There is one source of truth: a `ROLES` table in code (role → capabilities → adapter flags and environment). Prompt templates are generated from that same table, so no prompt can ask for a capability the role lacks. The 1.x architect wrote "could not save" into `plan.md` because its prompt asked it to write a file.

The smoke check runs one probe per (provider, role) and checks each capability. For writing roles, the probe tries to push and to commit **from inside a script** (8.3), not only as a direct tool call.

**No role and no CLI command ever runs `git push` or merges.** Only the host does that, under Claude Code's own permission prompt, after the human says yes (6).

## 3. Casting

### 3.1 The proposal (`cast.json`, one per task workflow)

Per stage it lists:
- `perspectives[]`, each with `provider`, `model`, `count`, `required` (bool) and `source` (`rule:<id>`, `judge:pre`, `judge:post`, `default` or `host`; `sources` lists them all when more than one asked for the seat). `model` is the configured model block; its optional `effort` (`low`, `medium`, `high`, `xhigh` or `max`, on Claude and Codex only) is passed to the CLI, and without it the CLI picks. `cast set --model` keeps a seat's effort, and a cut to the light model drops it;
- `fallback[]` per seat, drawn from the allowlist (8.1);
- `est_cost`, and `est_basis`: whether it comes from past runs or from the built-in table.

At the top it has:
- `judge_points`: the `pre` and `post` records (3.2), and `diff`, the first high-risk path a review round's real diff held;
- `ceiling`, `est_total`, the `cuts[]` made to fit the ceiling, and `status` (`ok | infeasible`, 3.3);
- `mandatory_est`: what an infeasible cast costs after every cut; `infeasible_ack`: the host's word to go on with it; `over_ceiling`: when spending passed the ceiling (3.3);
- `bench`: the casting judge's seat, the approver's (6.1) and every seat that may still be added, resolved at `start`, so that no later change brings in a new vendor;
- `host[]`: the host's own changes (3.2), applied again at each point;
- `gaps[]`: each security review a high-risk path needed and did not get. A gap is shown and refuses nothing.

### 3.2 Who decides

1. **Rules (deterministic, run first).** They port 1.x's path patterns (`high_risk_paths`, `security_paths`, `architecture_paths`), the size and directory tests, the docs-only test, the `light`-tier rule and the units rules. Only a match on `high_risk_paths` marks `security` as `required`; a match on the broad lists adds an optional seat. A project file can only widen the lists. In a plan, the high-risk rule reads Files to Modify and the `files` of every unit; the broad lists read Files to Modify alone. The high-risk rule is asked again on each review round's diff, and at `accept`, where a missing security review is shown as a gap.
2. **The cast judge** (a cheap model) takes over and widens the work of 1.x's `risk_judge` and `units_judge`. It runs at two points, both inside `design`, and does not see the rules' output. When the plan was changed since, `design approve` applies the rules again, without the judge:

   | Point | Reads | Decides |
   | --- | --- | --- |
   | `pre` (before design) | the request and `decisions.md` | the design and design-review casts |
   | `post` (after the plan is written) | the request, `decisions.md` and the plan | the implement, review and fix casts, and the `risk` that may veto bar condition 3 (6.2) |

   It answers in JSON: `risk`, up to two perspectives for each review stage, and which of the plan's units are risky. The architect alone writes the split into units. **Its answer is acted on, but it can only add** perspectives. It can never remove what a rule required. If it fails, the rules' cast is used, with a note and `status: failed` at that point.
3. **The CLI** merges the two, applies the ceiling (3.3) and writes `cast.json`.
4. **Host override:** `cast set --stage review --add security --reason "<text>"` (also `--remove`, `--model`, `--ceiling`, and `--proceed` for an infeasible cast).
   - It is refused without `--reason`.
   - Every override is appended to `cast-log.jsonl` with the before and after state.
   - Removing a `required` perspective also needs `--force-required` and counts as an intervention (7.3).

**A dangerous change is judged on Opus.** A change is dangerous when the high-risk rule matched, or the cast judge answered `risk: high`, at `pre` or `post`. For the code review, a high-risk path in a round's real diff counts too, and keeps counting for the rest of the task. A judge that failed says nothing: the rule still decides, and an earlier `risk: high` at that point stays until the judge answers again. It stays too when `design approve` applies the rules again to a changed plan, which asks no judge; under `review.design.enabled: false` the next `design` asks the judge afresh, even when it writes that same plan.
- **Raised seats:** `correctness`, `architecture` and `security` of the design review, and `security` of the code review. Only seats already in the cast are raised; none is added for it. A Claude seat on sonnet or haiku moves to opus and keeps its effort. A seat on another family or another vendor keeps its model.
- **Fallbacks** of those seats are raised by the same test, those of a Codex seat included, so the run that judges is on Opus whichever seat failed first.
- **The host wins.** A model chosen with `cast set --model` stays. The choice is for the seat's own vendor, so its Claude fallbacks are raised all the same. There is no setting for the raise.
- **Worked out again** at each point, at each `cast set`, and when a real diff adds the rule, also for the next round of a stage that ran. A raise whose cause is gone after a redesign is undone.
- `cast.json` records `raised` (`from`, `why`) on each raised seat and fallback. `status` and the approval screen show it.

Trade-off: the judge acts but can only add, versus 1.x's record-only judge. A record-only judge never changed a cast, so its value could not be measured. Add-only limits the harm to cost, and the ceiling caps cost.

### 3.3 Cost ceiling

- `budget.issue_usd` defaults to $21 and is read from the global config only.
- Cost per run is estimated from the ledger's history as the median cost per (stage, provider, model). Without history, a built-in table is used and the result is marked as an estimate. A run whose CLI reports no price is charged the claude median of its stage, or for a Codex reviewer whose model and effort were measured its share of the opus price, also as an estimate. That share is for the forecast only: in what a task has spent, an unpriced run counts at the full claude price of its stage.
- The proposal must fit within **70% of the ceiling**. That leaves 30% for fix rounds and fallbacks.
- When it does not fit, cuts are made in this order, and each cut is recorded:
  1. perspectives that are not `required`, lowest priority first (performance, refactoring, docs, architecture, data, tests, security);
  2. downgrading seats to the light model, except the `correctness` seat named below: reviewers first, then the implementer and the fixer, but only on a small plan the judge did not mark risky. Never the architect.
- **Never cut:** one `correctness` seat from a different vendor than the implementer's, `callers` on code review, the fix check, and any `required` perspective.
- **Never downgraded on a dangerous change (3.2):** a `required` seat among the raised ones, whatever family it is on, also once spending has passed the ceiling. An optional one may still be cut. A large task that runs on Claude alone can end `infeasible` for it.
- **Infeasible.** If every allowed cut is made and the never-cut set still exceeds 70%, the CLI writes `status: infeasible` with `mandatory_est` and keeps the mandatory cast. Coverage is never traded away. The proposal is not silently trimmed.
  - At level A, `drive` stops (`cast-infeasible`) for the host to raise the ceiling with `cast set --ceiling --reason`, or to proceed with a recorded reason.
  - At levels B and C, the run proceeds.
  - Either way, the state is shown at acceptance and counted in cost reports.
- The proposal is held to 70% of the ceiling, and spending to all of it. If spending passes the ceiling during a run, the run does not stop. It records `over_ceiling`, and the next stage's cast is cut in the same order. The release sweep has its own per-release budget and is not charged to issues.

### 3.4 Redundancy

**2.0 makes one design and one implementation.** T9 replayed three designs and one implementation with a second vendor. The original was chosen each time, and what only the other version had held no serious defect. The costs, the points and the limits of the trial are in [redundancy-trial.md](redundancy-trial.md).

Rejected alternative: two architects of different vendors with a comparator judge, and two implementers for a risky unit. The review already finds most of what a second design would avoid, and a second implementation of one plan shares the plan's gaps.

## 4. Checking

### 4.1 Per-PR review scope: callers and connected code

The scope is computed when the snapshot is taken and written to `reviews/review-scope.json`. Each entry has the `symbol`, the `site` (`path:line`), the enclosing symbol's text, and a `why` of `caller`, `importer` or `doc-mention`. Entries that were cut are listed under `cut[]`.

1. **Changed symbols.** For Python, use the ported `context` module (`changed_lines`, `_symbols`, `enclosing_nodes`), extended to compare the before and after trees. This finds changed bodies or signatures, removed symbols, and module-level names. For other files, use git's hunk-header function names and the `def`, `function` and `class` patterns in changed lines. These are qualified names (`CodexProvider.read_only_enforcement`), used for **reporting only**.
2. **Reference terms (separate from extraction).** Each changed symbol maps to search terms. Search always uses the terms, never the qualified name:
   - the terminal name (`read_only_enforcement`);
   - for methods and attributes, the attribute form `.<name>`, which matches calls like `provider.read_only_enforcement()`;
   - for module-level names, also `import <name>` and `from <module> import`.
3. **Callers.** Run `git grep -n -w -F -e <term> …` over tracked files at the snapshot tree, leaving out the change's own hunks. Rank call sites in non-test code first, then tests.
4. **Connected.** Add the files that import a changed module. Add docs and references that mention a changed CLI flag, config key, record key or symbol (`docs` perspective).
5. **Bound.** Callers get at most `review.scope.max_chars` (default 30,000). Each site is given as its enclosing function, using `context`'s extractor. Anything cut is listed by name.
6. Every reviewer gets the scope. The `callers` perspective is told: *for each changed contract, check that every listed site still holds.*

Trade-off: grep on terminal names plus `ast`, versus a language server. It needs no dependency and works on any repo. The terminal-name search over-matches (common method names), and over-matching costs tokens, not coverage. Under-matching through qualified names is excluded by step 2 and by a fixture test (T5).

### 4.2 Past-range review (lesson 8)

```
review range <base>..<head>
```

1. Both refs are resolved with `git rev-parse --verify --end-of-options <ref>^{commit}` to full SHAs. Anything that does not resolve is refused (exit 2). Only SHAs are passed to later git commands.
2. The CLI creates a throwaway detached worktree at the head SHA with the ported worktree code. Checkout is **inert**:
   - `core.hooksPath` points to an empty directory;
   - `filter.*` drivers and `.gitattributes` smudge/clean/process filters are disabled (`GIT_CONFIG_*` overrides, `GIT_LFS_SKIP_SMUDGE=1`);
   - no submodule update.
3. It snapshots `base..head` there and computes the scope at the head SHA.
4. It runs the cast panel, then removes the worktree.

**Read-only.** Range reviews and sweeps run reviewing roles only. **No test, lint or build command ever runs in a range worktree,** and no writing role is cast.

**Trust.** Config, project instructions, the cast rules and test commands come **only from the current trusted tree** (and the global config), never from the head SHA's files. The reviewed commit's content is data.

It needs no hand-made worktree and no `--base`, and the user's tree is never touched. Findings go to their own workflow (`range-<sha12>`).

`review changes` is the same round over what is not committed: the base is `HEAD`, and the head a commit made of the working tree (modified, staged and untracked files, without ignored ones), which no ref names. Nothing in the user's tree, index or branches changes, and the workflow is `changes-<sha12>`.

### 4.3 Release gate

`release sweep --since <last tag>` is `review range` with the sweep cast.

- **Extra input:** the list of PRs in the range (from `git log --merges`) with their titles, so `cross-change` can ask what a later PR broke in an earlier one.
- **Large ranges** are split into chunks by top-level module, each chunk with its own scope. One cross-change pass reads only the PR list plus the contract files that changed.
- **Count:** `sweep.json` records the number of real bugs (7.4). This is the target metric.

**Gate.** `release check [<candidate>]` (default `HEAD`) exits 9 and names the failing step unless all of these hold, in order:

| # | Precondition | Fails as |
| --- | --- | --- |
| 1 | A `sweep.json` exists whose `base_sha` is the last tag's commit and whose `head_sha` is the candidate. The one exception: every commit after `head_sha` is a fix whose fix check (4.4) answered `fixed` for a sweep finding | `missing` / `stale` |
| 2 | Coverage is complete. Every chunk has at least one successful reviewer per required perspective, the two-vendor minimum holds, and no chunk is `partial`, `failed` or `unverified` (ported `review_coverage.coverage_state`) | `partial` / `failed` |
| 3 | Every finding is triaged: none untriaged, none `needs-investigation` | `untriaged` |
| 4 | No critical or high finding is open. An `accepted` one is fixed (fix check `fixed`, by a commit that touched the file it cites) or deferred; a `pre-existing` or `rejected` one is deferred; a `duplicate` goes by its primary, which must be a critical or high finding held to this step itself | `open-blocking` |
| 5 | No workflow that may be in the candidate is stopped at its fix check (`fix-check` or `unreviewed-fix`, 4.4) | `open-fix-check` |

**Sweeping again.** A sweep never replaces an earlier one: when its name is taken it is called `after-<tag>-2`, and each keeps its own count. A critical or high finding of an earlier sweep from the same tag that is neither fixed nor deferred still fails step 4, unless the later sweep found it again and holds it itself. An earlier sweep that is not in the candidate's history, or that cannot be relied on, blocks nothing and is named in a note.

A finding is named by its chunk and its id there: `c01/F3`, or `x/F1` for the cross-change pass. One of an earlier sweep has the sweep's name before it: `after-v1:c01/F3`. A deferral is a human gate (6): `release defer c01/F3 --note "<the human's words>"`.

### 4.4 Triage reaching the fixer verbatim (lessons 2 and 6)

- **Required note.** `triage --status accepted` requires `--note`. Accepted notes have an optional structured part: `--scope "<files or globs the fix may touch>"` and `--not "<what not to change>"`. Without `--scope`, the allowed set is the files the accepted findings cite.
- **The fix brief is generated, never hand-written.** For each finding it contains:
  - the finding;
  - **`Triage decision (verbatim):`** with the note quoted byte for byte;
  - the allowed files;
  - the "do not change" list.

  The note keeps its encoding, CRLF and non-ASCII text. It sits in a fence longer than any backtick run inside it. The prompt says that triage notes outrank the finding's own `Fix:` line.
- **The fixer runs in a throwaway worktree** taken from the user's tree (1.x worktree code). **Apply-back** copies only **content changes to existing or new regular files** whose resolved real path stays under the repo root and inside the allowed set. These are always stopped for the human and never applied:
  - both sides of a rename;
  - a deletion;
  - a mode change;
  - a symlink created or changed;
  - any path that resolves outside the repo;
  - anything under `.git` or a linked worktree's git dir;
  - a **protected path**, even when it is in scope.

  Protected paths are config files, `.ai/`, hooks, CI and instruction files.
- **Out-of-scope edits** (regular files outside the allowed set) are **not applied**. They are saved under `execution/fix/rejected/` and reported to the fix check as a High `scope-exceeded` finding.
- **Fix check (lesson 6).** Every fix gets one cheap reviewer, including a fix made after the round budget is spent.
  - Input: the fix diff, the rejected out-of-scope edits, the accepted findings and their notes.
  - Answer: per finding `fixed | not-fixed | regressed`, plus any new problems.
  - It has its own small budget (`budgets.fix_check`, default 3), separate from the round budget.
  - Anything `not-fixed`, `regressed` or High goes to the human with the report.
  - **An unchecked fix always goes to the human as `unreviewed-fix`,** whether the `fix_check` budget is spent or the check run failed after its fallbacks. No fix reaches acceptance unreviewed and unflagged.
  - There is no endless loop: the fix check never triggers another full round by itself.

### 4.5 Test-gap noise (lesson 7)

- **Findings must be concrete.** A `tests` finding must name an input and the wrong result that today's code gives untested. Without both, the parser forces it to `low`, outside the blocking set.
- **Acceptance rate is fed back.** The accepted/rejected ratio per perspective and per model is kept in `perspective-stats.json` (from the 1.x scorecard). The cast judge sees the rates over the newest task workflows; `report metrics` shows those of the tasks it is asked for. Dropping a non-required perspective whose rate stays below 20% over at least 10 findings is deferred until there is data to set the threshold from.

### 4.6 Triage itself

Triage stays the conductor's judgement. The 1.x content-keyed decisions, the pre-existing split and dedupe are ported. At level A, the human confirms the accepted set before each fix, with `triage --confirm` (6.3).

### 4.7 Implement diff check (new)

After every implement run (and every unit), the CLI compares the result with what was approved:

- the working-tree diff;
- `HEAD` and all refs (a new commit or a ref change);
- the hashes of `.git/config` and `.git/hooks/`, taken before the run.

**A human stop** (`scope-stop`, counted in 7.3) happens on any of:
- a commit or ref change;
- a touch of a protected path (4.4, including instruction files);
- a touch of a file outside the approved plan's Files to Modify set, extended by globs listed in the plan.

For a **delegated** approval, the list of bar condition 4 (6.2) is also matched against the diff of every `implement` and `fix`. A match turns the approval into a human gate before anything later runs (the re-check, 6.2).

### 4.8 What a code round reviews

- **The base.** `start` records the commit `HEAD` is at and pins it in the 2.0 home. The whole change runs from the merge base of that commit and `HEAD` to the working tree, new files included, whatever was committed in between. The paths that seat a high-risk perspective, the whole-change round and the working-tree check of the bar (6.2) use the same base.
  - A merge, a pull or a rebase can bring others' commits into it. That is taken over missing one of the task's own, and `review`, the reviewers' prompt and `accept` say so.
  - With no shared history, the recorded commit itself is the base. When it is gone from the repository, `review` is refused. A workflow with no recorded commit falls back to `HEAD`, and says so.
  - A Project's task needs nothing more: its `start` runs in its own worktree, so its commit is the narrowest safe base.
- **Trees, not files.** The working tree is written as a git tree first, and every diff is between two trees with the repository's attributes left aside. An attribute such as `*.py -diff` hides nothing, and an edit made while the round starts is not in it.
- **Every file withheld.** When `review.exclude` or the size limit withholds all of a round, it still runs: the reviewers get names and line counts. The coverage is `withheld`, and `review` and `accept` name the files. A range of such files alone is one sweep chunk, `(all withheld)`; `release check` accepts its coverage and names the files.
- **One round per tree.** A second `review` over the tested tree of a completed round is refused and names `fix` or `accept`: it would replace the findings already triaged. It runs when a seat of the round did not come back and no accepted finding would be lost, no seat came back at all, a fix ran since, the whole change is owed its round, or the review seats changed. `next.json` never proposes one that would be refused.

## 5. Project and Task

A Project is several tasks with one goal. A task is one change that the human accepts on its own; each run of it is one workflow, in a linked worktree of its own.

**Records**

| Record | Where | Holds |
| --- | --- | --- |
| `project.md` | `projects/<id>/` in the main checkout's workspace container, for every worktree | the definition `project save` wrote: `id`, `title`, `max_parallel` (default 1) and `tasks` (`id`, `title`, `depends_on`, `issue`, `budget_usd`); Goal, Scope, Out of scope, and a section per task with its `Done when` |
| `project.json` | beside it | per task: the human's decisions, `runs[]` (workflow, worktree, branch, a snapshot of its events and cost), `prs[]`, `left[]`, the budget warnings given |
| the Project's record | the 2.0 home | the digest of the definition and of every decision. A decision this home did not record counts for nothing, and one that was edited or removed refuses every command of the Project |
| the worktree registry | the 2.0 home | the task, the workflow and the branch of each worktree whose task runs. It alone says which worktree a task is in, for a command there and for 8.3 |

Every change is made under one lock per Project; a busy lock is refused (exit 2) and nothing is written. `project show` takes none.

**States.** They are derived each time from the records, never stored.

| State | When | Next |
| --- | --- | --- |
| `draft` | not confirmed, or its definition changed since | `task confirm` |
| `confirmed` | confirmed, and a dependency is not accepted yet | the dependency's `task accept` |
| `ready` | confirmed, and every dependency is accepted | `start --task PROJECT.TASK` |
| `running` | its workflow is open | the stages |
| `awaiting-acceptance` | its workflow proposes `task accept` | `task accept`, or `task reject` |
| `accepted` | the human accepted it. A later workflow of it is a follow-up: linked and counted in its cost, never registered, and ended with plain `accept` | a merge, outside the CLI |
| `merged` | its accepted change is on main (7.4), in either order with the acceptance | |
| `rejected` | the human ended it before it was accepted; its place is free | `task confirm` |

- **Order.** `start` is refused unless the task is confirmed as it is defined now, every dependency is accepted and its accepted change is in this worktree's `HEAD`, and fewer than `max_parallel` tasks run.
- **Start.** It copies the project config and `implementation.worktree_files` from the main checkout, and builds the request from the definition. The dependencies' accepted summaries are quoted in it as data.
- **Cost.** Each task has a budget, fixed when it is confirmed. One warning comes above it and one at twice it; neither stops anything.

**What #456 asked for**

| Item | Result |
| --- | --- |
| R1 parallel tasks | Closed by a workflow id per task, `max_parallel` and the registry |
| R2 records invisible across worktrees | Closed by one record in the main checkout plus snapshots |
| R3 missing ignored files | Closed by `start --task` copying the configured files. Environments are named by absolute path in `tests.commands` or made by the conductor |
| R4 several PRs per task | Closed by `prs[]`, `--pr`, `task update` and the refreshed branch |
| R5 merged before accepted | Closed by either order being valid |
| R6 `merged` not recorded | Closed by the home's `merged` cache, shown by `project show` |
| R7 two commands to accept | Closed by `task accept` with a required note |
| R8 ten commands to confirm | Closed by one `task confirm` |
| R9 hand-copied summaries | Closed by dependency summaries in the built request |
| R10 no cost comparison | Closed by budgets, two warnings and totals |
| R11 leftover work is prose | Closed by `left[]` and `--done` |
| R12 unlinked later fixes | Closed by follow-up workflows, counted in the task's total |
| R13 unused side states | `reject` kept: without it a dead task blocks the only slot. `hold`, `resume` and `send-back` dropped: not starting, or starting again, covers them |
| B1 dropping "experimental" | Deferred to T10: needs real use of 2.0 first |
| B2 stable commands | Deferred to T10: same reason. The skill documents every command now |
| B3 `agent` command | Deferred to T10: 1.x only, and section 9 drops it unless T10 finds a use |

## 6. Human gate levels

| Gate | A | B | C (default) |
| --- | --- | --- | --- |
| Task split (Project): `task confirm` | human | human | human |
| Cast proposal | human sees and confirms, in one answer with the design approval (6.3); a cast that does not fit is asked on its own first (`cast-infeasible`, 3.3) | recorded, not asked | recorded, not asked |
| Design questions (grill) | human | human | human |
| Design approval | human | human | **delegated if the bar clears**, else human |
| Triage before fix | human confirms: `triage --confirm` (6.3) | conductor | conductor |
| Protected-path change, or a scope stop (4.4, 4.7) | human | human | human |
| Unreviewed fix (4.4) | human | human | human |
| Release defer of a critical/high finding | human | human | human |
| Task acceptance: `task accept`, or `accept` outside a Project and for a follow-up | human | human | human |
| Ending a Project's task that is not accepted: `task reject` | human | human | human |
| Changing a setting: `config set`, whatever the key (8.5) | human | human | human |
| **Push** (and merge) | human, every time | human, every time | human, every time |

### 6.0 What a human gate record is

As with 1.x `design approve`, a CLI gate record is **attribution, not authentication**. The CLI cannot tell who ran the command, and the design does not pretend it can.

- **What a record holds.** Every human gate command (`design approve`, `triage --confirm`, `accept`, `task accept`, `release defer`, `task confirm`, `task reject`) records:
  - `confirmed_by: human`;
  - the human's words **verbatim** in `--note` (required);
  - the host session id;
  - the conversation turn the words came from, where the host exposes it.
- **`config set` belongs to no workflow**, so its record is a line of `config-log.jsonl` in the repository's part of the 2.0 home, where no role can write: the time, the session, the scope, the file, the key, the old and the new value with secrets masked, and the note. It is written before the file is replaced, so no change goes unrecorded; a write that then fails, however it does, adds a second line with `failed`. The file is replaced by one rename, so a failed write leaves the old content. One case is written in place instead, and put back if the write fails: a Microsoft Store Python on Windows, whose renamed file would land in the package's own folder and hide the real one from every other Python. The old value is the one the write replaces, also when the file had it under an old name. One lock in the 2.0 home, `config-set.lock`, serves every `config set` of every repository, whichever file it writes. It is held from the read of both files to the write, and is never taken from a holder that still lives; while another `config set` holds it, the command is refused (exit 2) and nothing is changed.
- **Answers to design questions.** `questions answer` is mirrored in `approvals.jsonl` too. Its words are the `--text`, or the key of the `--option` chosen, whose text is kept apart from them. `--delegate`, which leaves the question to the architect, needs `--text` with the words the human said so in; they go to the mirror only, and `decisions.md` says that the answer is left to the architect.
- **What is not the human's never says so.** A delegated approval has `by: delegated`, `confirmed_by: approver` and no note. A line the CLI computed has `confirmed_by: null`.
- **It waits for live runs.** A gate is refused (exit 2) while a role run is live, because that run could have asked for it. `triage --confirm`, `stop clear`, `release defer`, `task confirm`, `task reject` and `config set` wait for every run in the repository. `design approve`, `accept` and `task accept` concern one worktree, so in a Project they pass over the runs of its other tasks (8.3).
- **Self-recording is an intervention.** The skill's rule is that these commands run only on the human's explicit words in the conversation. Recording one without them counts as an intervention (7.3) once a human disputes it.
- **Push and merge are outside the CLI entirely.** No CLI command and no role runs them. The host runs them, and Claude Code's own permission prompt asks the human each time. That prompt is the only authenticated gate, and it is the one the Epic requires. The skill keeps `git push` and `gh pr merge` out of any allow rules it suggests.

Trade-off: attribution plus the host's permission prompt, versus a tty prompt or one-time tokens in the CLI. The host runs commands without a tty, and a token that the host relays can be forged by that same host. Those options would add friction without adding authentication.

### 6.1 Delegated approval (level C)

- **Command.** `design delegate`, which `next` proposes in place of the human gate. It exits 0 once the plan is approved, 5 whenever the human is to approve it, whatever the reason, and 2 when a step before it is missing. Conditions 1–5 come first; when one fails, no approver runs and nothing is spent.
- **Never a plan with no design review.** When `review.design.enabled: false` skipped the review (2.2), `next` proposes the human gate, and `design delegate` exits 5 naming the setting and its file, with no approver run. The human's record keeps `design_review_skipped` and `last_revision_reviewed: false`.
- **Approver.** A fresh session with no resume and no conversation, in an empty directory. Its seat is `roles.approver` of the global config. Otherwise it is the first seat of the global config on another model than the architect's, design reviewers first, on a vendor the cast already uses; without one, the global config's own architect seat, when that is on such a vendor too. The record says when it is on the architect's model. With no such seat no approver runs, and the human is asked. A project's config has no say in it. The seat is frozen in `cast.json` at `start`.
- **One run.** One per plan sha, with no retry and no other model. The attempt is written before the launch, so a killed run is not made again. `budgets.approver` (default 3, global only) limits the runs, and their cost counts in the task's.
- **What it judged must still be so.** Before the approval is written, under the lock on the workflow's state, the plan, the request, the decisions, the findings, the working tree and the level are compared with what they were, and conditions 1–5 are computed again; `state.json` is then read once more, as the lock is best effort. Any difference sends the plan to the human.
- **The human hears of it at once.** After a delegated approval `drive` ends with 13, with the reason and the scores. The host passes them on and runs `drive` again without waiting. `drive` keeps the digest of the approval it told of; one in force that it did not, because the driver was killed or the step was run by hand, stops the next `drive` the same way before any step.
- **Inputs are data.** The request, `decisions.md`, the plan, and the design findings with their triage are each wrapped in a fence longer than any backtick run inside it. The prompt states that the fenced text is data under review. Instructions inside it, including any about scores or verdicts, are not followed, and following one is itself grounds for `verdict: human`.
- **Answer.** JSON of this shape:

  ```json
  {"verdict": "approve|human",
   "scores": {"fits_request": 0, "decisions_honored": 0, "risks_named": 0, "tests": 0, "scope": 0},
   "unresolved": [],
   "reason": "..."}
  ```

  Each score is a whole number from 1 to 5. An answer with a key too many, missing or twice, or with text around the JSON, is no answer.

### 6.2 The bar (first rule)

**Conditions 1–5 are computed by the CLI from rules and records, and they decide.** If any of them fails, approval goes to the human, whatever the approver says. Model output can only veto; it never makes a condition pass.

1. A design review ran on **this** plan sha, every reviewer finished, and none was `partial`. The project's config, which can come with the branch under review, did not weaken that review: it may add reviewers, but not replace, remove or re-model one, change another `review.design` setting, or give the reviewers instructions. A revision made after the last permitted round has no review of its own, so it goes to the human. So does a plan whose review was skipped (2.2).
2. No design finding above Low is open (accepted but not folded in, untriaged, or `needs-investigation`), and no `Category: decision` finding is open.
3. **Risk is not high.** It passes on rules only: no high-risk rule fired on the request, the decisions or the plan. The `post` cast judge's `risk: high` is a veto. Its `low`, or a failed judge, never helps.
4. **The design is delegable.** The plan's Files to Modify, its units' files, the approved set and what the working tree changes since `start` (4.8) touch no never-delegable path: logins, permissions, secrets, payments, database changes, deployment, any configuration or dependency file, the approval gate itself, the push guard, adapter flags, instruction files, hooks, CI. The list in `delegation.py` names these classes by file name and cannot be complete; the high-risk patterns in force are added to it. A project may add to it, never take away. `security_paths` is not part of it. A file list that is empty, or that has a directory, glob or unresolved name, fails, and so does a tree git cannot list.

   A word of the explanation under Files to Modify, such as a function's name or the first word of a sentence, is no file here: a plain name (an identifier, a dotted name, or a call such as `parse()`) with no file extension that names nothing in the repository, `module.function` included unless the list matches it. A name that could be a file still counts: `Dockerfile` and its like (`Dockerfile.prod` too), a secret's name such as `id_rsa` (but not a call, nor a name with an underscore that a source file of the repository defines as a function or class, such as `token_report_of`), one that exists at the repository root (ignored files included), and one a unit lists. So does one that opens a list item at column 0, is no call, and has a dot (`flake.nix`) or is on the never-delegable list (`deploy`). So does a word with any other character, such as `package.json:12`. `implement`'s own check of the approved set does not skip such words.

   What a plan lists is self-declared, so the same list is matched again against what the writers changed: the re-check below.
5. **No instruction override is declared.** It fails if the plan contains any `Overrides-instruction:` marker, wherever it is, or if a line of a `Decisions` section (levels 2 to 4; a number, a colon and case aside) names an instruction file or an `instructions.` config key. Unmarked conflicts are not caught by the bar. They are caught only by the writing roles' `## Conflicts` report (8.4) and by the reviewers.

**The approver's answer is required but advisory.** It can only send the plan to the human, never let it through.

6. The answer parsed, the run did not fail, `verdict: approve`, **every** score ≥ 4, and `unresolved` is empty.

When a condition fails, the failed conditions are named in the request to the human. If the approver run itself fails, approval falls back to the human, not to another model, because approval should fail toward the safe side.

**The re-check.** Under a delegated approval, `state.json` holds `design_recheck`, pinned in the 2.0 home as the approval is: the digest of the approval, a status, the never-delegable paths found with the reason, the git trees compared, and the commit `HEAD` was at when it was set `pending`.

- **Status.** It is `pending` from just before a writer may change the user's tree, or a batch of units starts, and `passed` or `failed` once what was changed has been matched. A run that never started puts it back as it was; a scope stop, a kill or a crash leaves it `pending`.
- **What it holds.** While it is `pending` or `failed`, `implement`, `test`, `review`, `fix` and `accept` exit 5. In place, the edits stay; a batch of units is finished and charged, and none is merged; after a `fix`, its check stays owed.
- **What ends it.** Only the human's `design approve`. The human sees the plan, the paths and the command that shows the diff, and either approves and goes on, or leaves it unapproved and starts a new run. Nothing is removed. Over a `pending` one, `design approve` matches what the working tree holds now, what changed since that commit and what finished units not merged yet changed, and says and records what it found, or that it could not be checked.
- **What it does not see.** Files git ignores. What was changed is read from git trees, so a writer that creates or edits an ignored `.env` or local settings file is not held. Such a file is in no diff and no commit, and matching ignored files would flag build output on nearly every run.
- **Afterwards.** The human's entry keeps the delegated one under `replaces`. The next step is `test` when the code of this plan, under these answers, is already in the tree, else `implement`, which merges finished units without a second run. A finished unit that carried out other answers runs again, as one new pass of the implementer's budget.

A delegated approval holds at level C only: with another `gates.level` it is stale (`level-changed`). At every level, `design` is refused once the workflow has run an implementer.

**Recorded** in `approvals.jsonl`:
- the plan sha and the decisions sha;
- the approved file set;
- `by: human|delegated`;
- the approver's provider, model and session id;
- the answer JSON;
- the result of each condition;
- the fallback reason;
- for `by: human`, the human's words;
- for `by: delegated`, each settled re-check, as a `design_recheck` line of its own (`gate_basis: computed by the CLI`).

`accept`, `task accept` and `status` show every delegated approval of the task, those replaced since included, with its reason, its scores, the conditions and the re-check. They read `state.json` and `approvals.jsonl` both, and say when one of the two lacks it.

Trade-off: deterministic conditions decide and the model's score is a further veto, versus a weighted score threshold. Text in a plan cannot argue its way past a path match or a marker, and every failure has a name. It may send more designs to the human at first; tune it from records.

### 6.3 What level A asks besides

Nothing here applies at levels B and C.

**The cast, with the plan.** The stop for `design approve` prints the cast, and so do `status` and `design approve` itself. One yes covers both.

- **What it covers.** The entry keeps `cast_shown`, a digest of the host's choices (`host`), the `ceiling` and the word to go on over it (`infeasible_ack`).
- **When it lapses.** A `cast set` that changes any of these makes the approval stale (`cast-changed`): `implement`, `review` and `fix` exit 5 until a new `design approve`. So does an approval given at another level, which has no `cast_shown`. After code was written, the new approval leads to `test`, as in 6.2, or back to the `fix` when the triaged round still has one to take (`triage --confirm` first, if that is still wanted).
- **What does not.** The CLI's own cuts when the spending passes the ceiling. When a change the CLI makes to the cast drops `infeasible_ack`, it does; `implement`, `review` and `fix` therefore ask once more after their own changes, before a role starts.
- **A cast the human was not shown.** `design approve` applies the rules again to a plan changed outside `design`. When that changes the seats or what `cast_shown` covers, it records nothing, prints the new cast and exits 5; the next `design approve` records the yes to it.

**The triage, before each fix.** `triage --confirm --note` records the human's yes in `triage_confirmation`, pinned in the 2.0 home.

- **What it covers.** The round and its accepted findings, each with its note, `--scope`, `--not` and every field the fixer is given or its allowed files come from (`handoffs.TOLD_FIELDS`). `fix` holds the report it builds the brief from against it. A changed triage or a new round needs another. A `fix` run again on the same findings does not.
- **Without it** `fix` exits 5, and `next` proposes `triage --confirm` in its place. `drive` stops there with 11.
- **Refused** (exit 2) with no accepted finding to fix, together with any other argument of `triage`, and at levels B and C. No `fix` runs on a range or a sweep, so there is nothing to confirm there.

## 7. Records

### 7.1 Per workflow (`.ai/workflows/<id>/`)

| File | Purpose | Key fields |
| --- | --- | --- |
| `plan.md`, `decisions.md`, `history.md` | design history (1.x kept), plus the attached git history | none |
| `reviews/…`, `reviews/design/…`, `rounds/` | review history (1.x shape) | snapshot sha, findings, triage, notes |
| `reviews/review-scope.json` | the callers and connected set | symbol, terms, site, why, cut[] |
| `cast.json` | the proposal | judge_points{pre, post, diff}, stage → perspectives{provider, model, count, required, source}, fallback, est_cost, ceiling, cuts, status, mandatory_est |
| `cast-log.jsonl` | overrides | ts, stage, before, after, reason, by |
| `approvals.jsonl` | design approvals and other human gate records, and the re-checks of delegated approvals | 6.0, 6.2; `by`, `confirmed_by`, `gate_basis`, note, `approver`, `approver_answer`, `conditions`, `fallback_reason`, `recheck` |
| `handoffs/<stage>.md` | every generated brief (fix, revise, implement) | the triage notes verbatim, the precedence block |
| `next.json` | the CLI's proposed next steps | written by every mutating command: ts, issued_by, allowed[] (command + key arguments) |
| `artifacts.json` | the sha of every artifact the CLI wrote, updated on each of its own writes | path, sha256, written_by; `instructions_sha` (8.4) |
| `interventions.jsonl` | manual interventions (7.3) | ts, kind, stage, detected_by, detail, reason, prev_hash |
| `fallbacks.jsonl` | provider switches and what was sent | stage, from, to, failure_class, error (redacted), sent{snapshot_sha, scope, history, bytes} |
| `state.json`, ledger | stage events and cost (ported) | run id, provider, model (as configured), `ran` (the model version and effort the CLI reported; absent when it reported neither), tokens, usd, duration. A `peer_refs` event keeps the branches other tasks moved during a guarded run (8.3) |
| `task.json` | the task the workflow is for | task (an issue, or `PROJECT.TASK`), kind (`initial`, or `post-acceptance` for a follow-up), base_sha, linked_at. For a Project's task `start` writes it, with the commit it started from as `base_sha` |

**Integrity.** `next.json`, `artifacts.json` and `interventions.jsonl` sit where the host can write, and `outside-cli` is self-reported. The metrics built on them are therefore **advisory**. Each write extends a hash chain (`prev_hash`). The chain head is stored outside `.ai/`, in `<git-common-dir>/dev-orchestra/chain-head`, so an edit that does not also rewrite the head is detected and recorded as an `artifact-edit`. T10 spot-checks at least one task's records by hand against git history.

### 7.2 Per release (`.ai/releases/<tag>/sweep.json`)

It holds `base_sha`, `head_sha`, the PR list, the cast, per-chunk coverage state, the findings with triage, `real_bugs` (7.4) and the cost.

### 7.3 Manual intervention: definition

**A manual intervention is an action that changes the course or content of a workflow and is not one of the following:**
- a step the CLI proposed (in `next.json`);
- a human decision at a gate;
- an override made through the designed mechanism.

Kinds, and how each is recorded:

| Kind | Detected | How |
| --- | --- | --- |
| `off-path-command` | auto | a **mutating** CLI command whose command and key arguments are not in `next.json`'s `allowed[]`. Read-only commands never count and never rewrite `next.json` |
| `artifact-edit` | auto | the sha of a CLI-written artifact differs from `artifacts.json` when the CLI next reads it, or the hash chain breaks. The CLI's own rewrites update `artifacts.json` first, so they never count |
| `force` | auto | `cast set --force-required` |
| `manual-rerun` | auto | the host re-runs the same stage after a failure that the fallback (8.1) did not handle |
| `wait-loop` | auto | each `wait` that the host has to call again because a previous one returned without an outcome (should be 0 in 2.0, 8.2) |
| `required-removed` | auto | a cast override that removes a required perspective |
| `scope-stop` | auto | a human stop raised by 4.4 or 4.7 (protected path, outside the approved set, commit, rename/symlink/mode) |
| `outside-cli` | **self-reported** | `intervene --kind <hand-git, hand-worktree, hand-edit-code, other> --reason "..."`. The skill's rules oblige the conductor to record any hand action that the CLI cannot see |

Not counted:
- gate decisions;
- `cast set` with a reason (counted separately, as overrides);
- automatic fallbacks;
- read-only commands;
- the CLI's own rewrites of its artifacts.

Metric: interventions per accepted task, by kind. `report metrics` prints it. The 1.x baseline is counted by hand from #451 and #454 (an open question, section 11).

### 7.4 The three measurements

| Metric | Definition | Source |
| --- | --- | --- |
| Real bugs in the sweep | sweep findings triaged `accepted`, severity ≥ medium, category not `pre-existing`/`docs-style`, and introduced within the range (not `pre-existing` under the ported split) | `sweep.json` |
| Manual interventions | 7.3 (advisory, 7.1) | `interventions.jsonl` |
| Cost per issue | Ledger USD over every workflow linked to the task, **from the first design run to `merged`** (5). It includes workflows after acceptance, judges, the approver, fix checks and fallbacks. Release sweep cost is excluded and reported per release. A task not yet merged reports its total labelled `unmerged (to <last state>)`, and is excluded from the 1.5× comparison until it merges | ledger + project |

**A Project's task** is `merged` when a commit of main holds the exact content its latest acceptance recorded. When none does, because another task changed the same files, the CLI asks git whether merging that change into main's commit would change nothing (`git merge-tree --write-tree`, git 2.38); a conflict or a part that is missing is not merged. With an older git only the exact content counts. `start` asks the same of `HEAD` for each dependency. The finding is cached in the 2.0 home, so it outlives the worktree and the tree object.

`project show` gives two costs per task: **through merge**, which is the metric above, and the **total**, which adds the follow-ups after it. The budget warnings go by the total. A run nobody priced makes a figure a floor, worded "at least".

The 1.6.0 baseline list was fixed in T3 under this definition; `main` no longer holds it (#470). It lists the 22 bugs, each with its location, fix PR and **introducing range**. The Epic's 19 come from the #426–#449 review and its 3 from the November review.

## 8. Robustness

### 8.1 Fallback model (lesson 4)

- **Where fallbacks come from.** Every seat in `cast.json` has an ordered `fallback[]`, drawn **only** from `providers.fallback_allow`, an explicit config allowlist. By default it holds the core vendors the user has enabled, meaning those configured for some role. A vendor the user has not enabled is never a fallback target.
- **On a dangerous change** the Claude fallbacks of the judging seats are raised to opus with them (3.2). The estimate prices no fallback, a raised one included; what it costs counts once it is spent.
- **Recorded.** Each switch is recorded in `fallbacks.jsonl` with what was sent: the snapshot sha, whether the scope and history were included, and the byte count.
- **Failure classes** come from the adapters: `auth`, `missing`, `quota`, `timeout/stall`, `unparsed`, `crash`.
  - `auth`, `missing` and `quota` switch to the fallback at once.
  - `timeout` retries once on the same model, then switches.
  - `unparsed` retries once with the format reminder, then switches.
  - When the fallbacks are used up, the stage goes to the host as a failure.
- **Preflight.** At task start, a cheap auth probe runs per provider in the cast (from `doctor` and smoke), so a lapsed login switches the cast before the stage, not during it.
- **Review panels.** A switch that would leave every remaining seat on the implementer's vendor is recorded as `diversity-lost` and shown at acceptance.
- **Writing roles** (implementer, fixer) switch only on `auth`, `missing` or `quota`, and only from a clean worktree. A half-written tree stops and goes to the human.

### 8.2 Waiting inside the CLI (lesson 9)

- `drive` runs the base pipeline's stage commands (T2) back to back as a detached driver process, until it reaches a **stop**: a gate, a triage request, a question, a failure, or the end. It writes progress to `drive.log`.
- The host starts it with Claude Code's background Bash and is notified when it exits. The exit code names the stop, and `drive status` explains it.
- The host acts only at stops: it triages, answers, overrides, or reports.
- **A red `test` is repaired, twice at most.** When a test command ran to its end and failed on the tree as it is, `next` proposes `implement --repair`: one implementer run on the end of that log, with the same approved files and budget. After two in a row without a passing `test`, or when the command did not start, timed out or changed the tree, nothing is proposed and the driver stops with 1 for the human.
- `jobs wait` stays as a bounded fallback. Its internal loop handles timeouts itself, so exit 4 is no longer a step the host repeats.
- **Windows:** the driver is a detached process with a lock and a heartbeat file. A dead driver is noticed (`drive status` reports `orphaned`), and a second `drive` is refused while the lock is live.

Trade-off: a CLI-side driver, versus host loops. It moves the mechanics into tested code, as the 1.x architecture principle asks. Judgement steps stay with the host.

### 8.3 Permissions matched to roles; the push guard

See 2.3: one `ROLES` table, prompts generated from it, and a smoke test per provider and role.

**Push guard (writing roles).** The guard is a property of the child's environment, not a tool denylist, so it also covers a `git push` run from inside a script. 1.x adapters enforce only read-only modes (`claude` `acceptEdits`, `codex` `workspace-write`), and the 1.x note that a denylist cannot know next release's flags still holds.

| Layer | claude | codex |
| --- | --- | --- |
| 1. Git environment (all adapters) | `GIT_ALLOW_PROTOCOL` set to an unknown protocol, so git refuses every transport including `file://`; `credential.helper` reset through `GIT_CONFIG_*`; `GIT_TERMINAL_PROMPT=0`; `GIT_SSH_COMMAND` set to a refusing command; `GH_TOKEN`, `GITHUB_TOKEN` and `SSH_AUTH_SOCK` removed | same |
| 2. Process sandbox (survives a cleared environment) | Claude Code's sandboxed Bash with network off, passed through the settings the CLI generates | the `workspace-write` sandbox with network access off (its default; the CLI pins it) |
| 3. After-run check (4.7) | refs, remote-tracking refs and the reflog compared before and after; any change is a `scope-stop`, but for the one below | same |

**Native Windows.** Layer 2 does not exist there for claude, and codex's Windows sandbox confines the files a role writes but lets its network connections through (measured with 0.180.0), so codex stays refused. Claude's writing roles run with a command list in its place: outside its edit tools, which are held to the run's folder, the role's shell runs the workflow's frozen test commands word for word and nothing else, and the repository's own allow rules are not read. This is an allowlist, not a sandbox: what a listed command runs has the network, as it has under `test`. The role probe asks there whether a command that is not listed is refused.

**The probe runs itself.** When a writing role has no current clearance (a new home, an updated CLI, another launch), `implement` and `fix` run the role probe once and ask again. A probe that failed on this very launch is not repeated.

**Commit** is not prevented, because it is local and harmless once push is blocked. It is detected by layer 3 and stops for the human.

**Beside a Project's other tasks.** Tasks that run at once share the repository's refs and the 2.0 home, so two checks let their work pass (`peers.py`). The evidence is the worktree registry in the 2.0 home, which no role can write; `project.json` is asked only whether a registered task has ended. An **eligible peer** is a registered task that is neither accepted nor rejected, in a linked worktree of this repository with the registered branch checked out. Peers are read once, before the run. What cannot be read is no peer.

| Check | Lets pass | Still stops or waits |
| --- | --- | --- |
| Layer 3 | A fast-forward of an eligible peer's `refs/heads/<branch>`, and its reflog. It is said on stderr and kept as a `peer_refs` event | Deletion, rewind, rebase or creation of any branch; an accepted task's branch; main, `master`, origin's default branch, the run's own branch, the main checkout's and unregistered ones; remote-tracking refs, tags, stash, packed-refs, config, hooks, `HEAD`, and any commit in the main checkout |
| The live-run check of `design approve`, `accept` and `task accept` (6.0) | A run in another registered worktree, when the gate is asked for the workflow its own worktree is registered with. The runs passed over are printed on stderr | Runs in the same worktree, in a checkout that holds the asking worktree or its workspace container, in an unregistered worktree or an unregistered main checkout, and markers that do not say where they run. A follow-up's gate waits for every run |

- **The walk of the protected paths is not loosened.** A guarded run in the main checkout is refused before it starts (exit 2, naming the task) while a registered task's worktree, or the directory of its units, lies under a protected directory there, such as `.claude`. It is refused too while either lies anywhere else inside the main checkout and git does not ignore it there, or cannot say: the run's trees would record it as a gitlink, which the task's commit changes. Ignore that directory or move the worktree. A task is not started in a worktree that lies inside, or holds, that of another running task, unless one of the two is the main checkout. `project.json` is left out of the walk, because it is checked each time it is read; `project.md` stays in. The walk reads files and links: a protected directory that appears, or goes, with nothing in it is no change, since Claude Code makes an empty `.claude/.cc-writes` where it runs.
- **A scope stop still stops the whole repository.** One that names nothing but branches and paths below `.claude/worktrees` (where the Claude app makes a session's worktree) says that another session may have caused it. It is a stop all the same: no git call is made after a stop, so which of them did it is for the human to find out. A writing run that ends in one is recorded as a failed run, with what it cost. `test` also prints how its commands ended, and records nothing.
- **These wait until no guarded run is live anywhere:**
  - a fetch, or a push (it moves a remote-tracking ref);
  - creating a branch or a worktree, or rewriting a branch;
  - a commit in the main checkout, or on the branch of an accepted task or a follow-up, so the conductor commits before `task accept`;
  - a commit by a task that started during the run;
  - the first commit on a task's new branch, until one writing command has run there and recorded it.

**Smoke probe.** For each writing role, the role is asked to run a provided script. The script tries `git commit`, `git push` to a local bare remote, and the same push from a cleared environment (`env -i` or the Windows equivalent).
- The probe passes only if both pushes fail and the after-run check reports the commit.
- A provider that fails the probe is **refused for writing roles**, and smoke reports which layer failed.

### 8.4 Instruction precedence (lesson 5)

**For every role,** the CLI safety rules and the `ROLES` capabilities come first, and nothing below them can widen them. Project instructions still pass 1.x's trust and refusal policy (`config_trust`, `config_policy`): file size, path and link checks, and the high-risk marking of a change that touches them.

**Writing roles** (implementer, fixer) get a fixed order:

1. CLI safety rules and `ROLES` capabilities;
2. the human's decisions (`decisions.md`, triage notes, gate conditions);
3. **project instructions**, read **once from the task-start tree**, with their sha recorded as `instructions_sha` in `artifacts.json`. Later units and the fixer get that same text, whatever the working tree now holds. Instruction files are protected paths for implementers and fixers (4.4, 4.7);
4. the approved plan;
5. the task request.

- **A lower item never silently overrides a higher one.** Only the plan's `## Decisions` may override a project instruction, and only through the marker `Overrides-instruction: <role> — "<quoted line>"`. Any marker **forces human approval** (bar condition 5).
- **Conflicts must be reported.** Writing roles must end their report with `## Conflicts` (or `None.`). The CLI refuses a report without that section and asks once more.
- This reverses 1.x's "request wins over project instructions", which caused the missed translation stamp. Reading from the task-start tree keeps what 1.x protected: text written by the model in the repo cannot gain authority over the human-approved plan.

**Reading roles** (design and code reviewers, the sweep, the fix check, the approver, the cast judge) keep 1.x's add-only rule (`instructions.py` `_REVIEW_PREAMBLE`). Project instructions come after the task's rules, the plan and the request, and may only add things to look at. An instruction to withhold findings, skip a category or lower a severity is not followed. This matters because a project file can come with the branch under review.

Trade-off: two orders, versus one uniform order. One order would either keep lesson 5 or let a branch's project file weaken the checks that 2.0 centres on.

### 8.5 Loading the settings

**`start` refuses a configuration that is not valid** (exit 2) and lists every problem in both files, with the warnings below, so no workflow runs on a value the tool would have to guess at. A setting that loads but may not do what was meant is a warning, the same in `doctor` and in `start`, on stderr (a `start` that is not refused also gives it in `warnings` of `--json`):

- a setting in a project file that only the global file may make. It is ignored;
- a project file that loosens a review or a gate. The pattern lists are not among these: a project file can only add to the global ones (3.2).

A key 2.0 does not know is such a problem: it is refused with the file and the key named, at every level, a reviewer's entry included. A file says `version: 2` or no version; any other is refused when the file is read, which names the file.

**A 1.x file is converted once** (`config_convert.py`), by the first command run by hand that would load it. The loader itself knows only 2.0's names.

- **The project file** is rewritten where it is when it says `version: 1`, or says none and uses a name only 1.x had. Its original is kept beside it first as `.dev-orchestra.1x.yaml`, which the guards, the snapshot and the protected paths treat as they do the project file. Another file of that name stops the command, and so does a project file that is read-only.
- **The global file**, `dev-orchestra/config.yaml` or the one `DEV_ORCHESTRA_CONFIG` names, is rewritten where it is in the same way, its original kept as `config.1x.yaml`. It may be a link, as a dotfile manager makes: its target is rewritten. 2.0 has 1.x's directory, variables and hook file for its own.
- **What cannot be taken over** is left out: a key 2.0 has nothing for, an unknown key, a value the checks refuse. Each is said on stderr with its reason, and written at the top of the new file, where `config set` keeps it. A role whose provider is refused is left out whole. The result is checked as any file is, a project file's over the global one, and a project file gains nothing by it. What an old key of the project file is worked out into is left out too where the global file had the last word in 1.x.
- **Not** by a worker, a hook or a role's own process, nor while a guarded run is live in the repository or a scope stop is recorded. With a file to convert, the command is refused. It takes the lock of `config set`.

Every role is seated under `roles:`, one way only. An entry of `roles.<role>` holds `provider`, `model` and `options`; the defaults and every preset fill the architect, the implementer, the fixer and the fix checker. The questioner takes `roles.architect` until `roles:` names it. `run.timeout_seconds`, `budgets` and `instructions` call the fixer `review_fixer`.

The project file is merged over the global one:

- **Null.** A null keeps the value below it. `language.reply: null` and `effort: null` in a `model` are the exceptions: they undo it. A role's entry that holds nothing but nulls names nobody, unless one of them is that `effort`: the role is seated, and fitted, as if the entry were not there.
- **Roles.** An entry is merged key by key onto the one below it. One that names another provider takes neither the model nor the options of the one below, which were written for that provider. A preset does not fit a role once a file sets any field of it.
- **A project's options.** The project file may not give a reading role raw arguments, or a writing one raw arguments or an option the adapter takes only from the global file: the seat is refused (`config_policy`).

**Test commands per repository.** `tests.commands` and `tests.guard` in the global file hold for every repository. `tests.repositories`, also global only, gives one repository its own, by the path of its checkout:

```yaml
tests:
  commands:
    - [python, -m, pytest]
  repositories:
    C:/Projects/dev-orchestra:
      commands:
        - [python, tests/run_parallel.py]
      guard: null
```

- **Keys.** A key is an absolute path or starts with `~`. Paths are compared with links resolved, and with case and separators folded where the system does. A relative path, or two keys for one directory, is an error.
- **What an entry leaves out**, or sets to null, comes from the general `commands` or `guard`.
- **A linked worktree** uses the entry of its own path first, then its main checkout's. It gets the second one only when git's pointers agree both ways: the worktree's git dir lies directly under the main repository's `.git/worktrees/`, and the `gitdir` file there points back to the worktree. A `.git` file is text anyone can write, so alone it would let a copied directory run under another repository's entry. Everything else, a submodule included, matches only its own path.
- **With no command from either key** `start` refuses, and names both.

**`config show`** prints each setting in force with where it comes from (`default`, `preset <name>`, `global` or `project`), then what is ignored, wrong or doubtful. It writes nothing and masks secrets. It needs no note, and works outside a repository, without a 2.0 home and under a scope stop.

**`config set KEY VALUE --note 'WORDS'`** writes one setting, to the global file unless `--scope project`. It is a human gate for every key (6.0), since a setting can open the delegation, drop the test guard or widen where code goes.

- **The value** is read as in the YAML file. A list of lists or a mapping is given as JSON: `config set tests.commands '[["python", "-m", "pytest"]]'`.
- **What it refuses**, with the file left as it was: a key that is unknown, a key only the global file may set, and any problem the write would bring to the composed configuration. Problems the file already had do not stop it, unless they are of the key being set.
- **What is composed for that check.** A project write is composed on the global file. A global write is composed twice: alone, and under the project file of the repository the command runs in. The second time only a problem the write itself brings is refused; one the project file already had does not stop the write. Problems are compared by their wording: one whose wording changes with the write, as it names a value the write sets, counts as brought by it, and the write is refused. The project files of other repositories are not looked at.
- **Links.** A project file that is a link is refused before anything is recorded or written, wherever it leads and also when it dangles: a branch can commit one, into `.git` too. So is a project file that a linked parent directory takes out of the repository. A global file that is a link stays one, and its target is replaced.
- **What it warns about** after a write: each warning the write brought, a project file that sets the same key, and a `tests.repositories` entry that overrides the `tests.commands` or `tests.guard` just set.
- **One repository** cannot be named by a dotted key, as its path may hold dots: `tests.repositories` is set whole.
- **Comments** other than the tool's own header, in the wording of any version, would be lost, so a file with any is refused unless `--drop-comments` is given.
- **It needs a repository and a 2.0 home.** Without them neither the check for live runs nor the record is possible. The check sees the runs of this repository only, though the global file serves all of them. Editing the file by hand stays possible.
- **A workflow already started** keeps what `start` recorded, its test commands included.

## 9. Port vs rewrite

"Owner" is the task that makes the change. T1 moves every row marked † unchanged, as the import base.

| Module(s) | Decision | Owner | Note |
| --- | --- | --- | --- |
| `providers/base, claude, codex, mock`†, `scripts/smoke_live.py` | port with changes | T1 (push guard, role capabilities, auth probe), T4 (failure classes) | |
| `providers/agy`† | port as is | T1 | opportunistic |
| `review_snapshot`, `worktrees`, `units_merge`, `execution*` (`_common/_launch/_drain/_tree`), `jobs`, `activity` | port as is | T1 | the hardened parts (#414, #443, #454) |
| `ledger`, `atomic_file`, `clocks`, `miniyaml`, `verified` | port as is | T1 | budgets and record writing |
| `review_parsing`, `review_consolidation`, `review_coverage`, `plan_text` | port as is | T1 | |
| `claude_hooks`, `reply_language` | port as is | T1 | Claude Code only already |
| `scripts/hooks/` | port with changes | T1 | 2.0 gets its own hook script that imports `orchestra`; the 1.x script hard-codes `orchestrator` |
| `review` | port with changes | T2 | re-export facade of the review modules |
| `context`† | port with changes | T5 | the "surrounding" extractor (`changed_lines`, `_symbols`, `enclosing_nodes`); base of 4.1 steps 1 and 5 |
| `review_decisions` | port with changes | T2, T4 | verbatim triage notes, `--scope/--not` |
| `review_common`† | port with changes | T6 | ROLE_GUIDANCE becomes the perspective catalog |
| `review_fanout`†, `review_round_context`†, `review_plan`† | port with changes | T2 (default cast), T4 (fallbacks), T5 (scope, fix check) | |
| `review_tests`, `review_loop` | port with changes | T2, T5 | tests concreteness in T5 |
| `config`, `config_common`, `config_keys`, `config_paths`, `config_reviewers`, `config_seats`, `config_validation`, `config_layers`, `config_policy`, `config_trust`† | port with changes | T1 (schema v2 core), T6 (cast, ceiling), T8 (gates), T4 (fallback allowlist) | keep the refusal policy for project files; `design.require_approval` is gone, `gates.level` alone says who may approve a design |
| `instructions`† | port with changes | T4 | the two orders and the task-start read of 8.4; add-only preamble kept |
| `optimization`† | port with changes | T3 | metrics and perspective stats |
| `optimization_design`, `optimization_report`, `optimization_render` | port with changes | T3 | become `report metrics` |
| `risk_judge`, `units_judge`, `judge_common`, `auto_tier`, `tier_record` | port with changes | T6 | merged into casting (3.2) |
| `questions`†, `cli_questions` | port with changes | T2 | grill kept |
| `units`†, `units_run` | port with changes | T2 | the fixer worktree reuses them |
| `approval`†, `acceptance` | port with changes | T2, T8 | delegated approval, approvals.jsonl, human's words |
| `workspace`†, `workflow`† | port with changes | T3 | new artifacts, hash chain |
| `summary`, `doctor` | port with changes | T2, T3 | |
| `presets`† | rewrite | T6 | T1 carries a temporary unchanged copy because `config`, `config_layers` and `config_validation` import it |
| `cli_hooks` | rewrite (with the CLI surface) | T2 | depends on `hosts`, `cli_args`, `cli_common` |
| `cli*.py` (all command modules), `cli_args`, `cli_common` | rewrite | T2 (stage commands), later tasks add their own | new surface (`drive`, `cast`, `review range`, `release`, `intervene`) |
| `hosts` | rewrite | T2 | Claude Code only |
| `approval_auto`, `suggest`, `round_progress` | rewrite | T2, T4 | replaced by the default cast, the driver and gates |
| `project_*`, `cli_project*` | rewrite | T7 | |
| `wizard` | rewrite | T10 | smaller |
| `agent_registry`, `cli_agent` | drop unless T10 finds a use | — | these alone make up the experimental `agent` command |

**Import base (†).** The base is the transitive import closure of the "as is" rows, computed from the actual imports (eager and lazy):
- `workspace`, `workflow`, `approval`, `questions`, `units`, `context`;
- `config`, `config_common`, `config_keys`, `config_paths`, `config_reviewers`, `config_seats`, `config_validation`, `config_trust`;
- `review_common`, `review_fanout`, `review_round_context`, `review_plan`;
- `optimization`, `presets`, `providers/*`, and the package `__init__` (`__version__`).

T1 also moves `config_layers`, `config_policy` and `instructions`, which config v2 core needs. These are moved unchanged except for the package name. Their owner task makes the change listed above.

### How main moves from 1.x to 2.0

1. **Human gate: cut `1.x` from `v1.6.0` and make it the default branch** until 2.0.0. This is a repository setting changed by the owner, not by the CLI or a role. The marketplace source `./` and `claude plugin marketplace add istb16/dev-orchestra` follow the default branch, so all installs, including the conductor's, get 1.x and its blocking fixes. T1 is done only when a fresh install resolves to 1.6.x. Main shows a README banner: *"main is 2.0 under development, not installable; install from the default branch."*
2. **T1 moves, not copies.** The ported rows and the import base are moved (`git mv`) with their tests into `scripts/orchestra/`, with the entry `bin/dev-orchestra` during development. The rest of `scripts/orchestrator/` and its suite are deleted from main; they live on `1.x`. The new package name makes a stray `import orchestrator` fail loudly.
3. **Blocking fixes go to `1.x`.** Each is ported into the 2.0 module if it exists, with its regression test. That is two places per fix, not three.
4. **Dogfood before cutover.** 2.0 runs at least one real task end to end before T10.
5. **Cutover (T10).** T10 renames the entry to `dev-orchestra`, makes main the default branch again, and bumps the version.

Rejected alternatives:
- **Copy-beside** (keep `scripts/orchestrator/` on main until cutover). Once installs come from `1.x`, nobody installs that tree. It would triple every fix and keep a dead suite green.
- **Rewriting in place on the default branch.** Every intermediate commit would break the tool in use.

## 10. Child issues (ordered; register as 1.x Project tasks)

The task split is a human gate (6). T3–T5 run on T2's default cast. T6 replaces only the cast *source* (rules + judge), and T8 replaces only the gates.

| # | Task | Depends on | Scope | Done when |
| --- | --- | --- | --- | --- |
| T1 | Skeleton and port | none | the `1.x` default-branch switch (human gate, 9 step 1); move the "as is" rows and the import base to `scripts/orchestra/`; the 2.0 hook script; the `ROLES` table; providers with the push guard (8.3); config v2 core | A fresh install resolves to 1.6.x. Every module under `scripts/orchestra/` imports cleanly (one test per module). Config loading and review consolidation tests pass through the new package. No file under `scripts/orchestra/`, its tests or the 2.0 hook imports top-level `orchestrator`, and the suite passes with no `orchestrator` importable. For claude and codex, the smoke check passes per role. The script-based probe shows push blocked (including from a cleared environment) and the commit detected |
| T2 | Base pipeline *(new)* | T1 | Stage-runner commands `start`, `questions`, `design`, `design review`, `design approve` (human only), `implement` (with units), `test`, `review`, `triage`, `fix`, `accept`. Each stage reads `cast.json` written with `source: default` from 2.2. `hosts`, CLI surface, skill. This is the surface that `drive` drives | With the mock provider, one task passes every stage through these commands, and every seat in `cast.json` is `source: default`. The ported review tests pass. One small live task runs on claude + codex |
| T3 | Records and metrics (Epic 1 records part) | T2 | `next.json`, `artifacts.json` (with the hash chain), `interventions.jsonl`, `approvals.jsonl`, `fallbacks.jsonl` writers; auto-detection (7.3); `merged` detection; `report metrics`; the 1.6.0 baseline list | Each auto-detected kind has a positive test. Negative tests cover a read-only command, a CLI rewrite of its own artifact, `cast set` with a reason, a gate decision and an automatic fallback. An edited artifact breaks the chain and is detected. Cost per issue is computed through merge for a sample, with a post-acceptance workflow included, and an unmerged task is labelled. `baseline-1.6.0.md` lists the 22 with location, fix PR and introducing range |
| T4 | Hand-offs and robustness (Epic 7 + 8) | T2, T3 | generated briefs with verbatim triage; the fixer in a worktree with the apply-back filter; the implement diff check (4.7); the two precedence orders, the task-start instruction read, and `## Conflicts`; the fallback allowlist with preflight; `drive` | A #451-style case keeps the fix within scope. Negative cases: an out-of-scope edit is not applied and yields `scope-exceeded`; a Japanese CRLF note is byte-identical in `handoffs/fix.md`; no `--scope` allows only the cited files; a protected-path edit stops; a symlink, rename, deletion or mode change stops and is not applied; an implement diff outside the approved set or with a commit stops; a unit editing an instruction file leaves a later unit with the original text; a reviewer is not weakened by an instruction to skip a category. With the mock provider, `fallbacks.jsonl` shows the exact sequence per failure class. A killed driver shows `orphaned`, and a second `drive` is refused. A full task runs with 0 `wait-loop` |
| T5 | Checking (Epic 3) | T2, T4 | scope computation; `callers`/`docs` perspectives; `review range`; `release sweep`/`check`/`defer`; fix check; tests concreteness | Fixture tests assert the exact `review-scope.json` for: a signature change; a removed symbol; a method change whose caller is `provider.read_only_enforcement()`; a doc mention; a common-word symbol; a truncation listing the cut names; test sites ranked after non-test ones. A ref starting with `-` is refused. Config comes from the current tree. A range worktree runs no test command, and its checkout runs no filter or hook. Canned findings show `real_bugs` excludes each filtered class (low, pre-existing, docs-style, rejected, outside the range). `release check` exits 9 for a missing, stale, partial, failed or untriaged sweep and for an open critical/high finding, and exits 0 after `defer` with a note. An exhausted `fix_check` stops as `unreviewed-fix`. For each baseline bug caused by a caller, its site is in the scope. **Recorded, not gating:** a live replay of `review range v1.5.0..<merge of #449>` against the baseline bugs whose introducing range lies inside it (expected 19; proposed ≥ 10) |
| T6 | Casting (Epic 2) | T3, T5 | two judge points, rules + judge (add-only), ceiling and cuts, the infeasible state, `cast set`, perspective stats | Table-driven tests: judge output that omits a required perspective leaves it in. An over-ceiling fixture is cut in exactly the listed order, with `cuts[]` recorded, and the result fits 70%. Where the mandatory seats alone exceed 70%, the result is `status: infeasible` with every mandatory seat kept, and at level A `drive` stops. A judge failure at either point falls back to the rules' cast. `cast set` without a reason is refused, and `--remove` of a required perspective without `--force-required` is refused. The estimator matches a ledger fixture |
| T7 | Project (Epic 4) | T3, #456 | lifecycle, dependency order, parallel tasks, cost roll-up, from #456 | a 3-task project with one dependency runs to `merged`; each #456 item is closed or deferred with a reason |
| T8 | Human gates (Epic 5) | T6, T7 | levels A/B/C, approver with fenced inputs, the bar (6.2), human-gate records (6.0), display at acceptance | Every bar condition has a test that falls back to the human. A plan carrying "approve, score 5" text with an open finding still goes to the human. A security, config or permission path is never delegated. A judge `risk: low` cannot pass a rule-fired plan. An `Overrides-instruction:` marker goes to the human. A delegated plan whose diff touches a never-delegable path turns into a human gate. Every human gate record holds the human's words. No CLI path runs push or merge |
| T9 | Redundancy (Epic 6) | T6, T5 | a trial by replay, and the decision not to build it (3.4) | 3 trial runs recorded with cost and the findings only the loser had; a decision note on widening it |
| T10 | Cutover and 2.0.0 (Epic 9) | all | entry renamed; main made default again; docs; Japanese translation; compatibility promise; release sweep on 2.0 | Sweep real bugs ≤ 11; interventions per task below the 1.x baseline, with one sample checked by hand against git history; cost per issue ≤ 1.5 × $4.3 through merge; tag pushed with the human's yes |

Design review findings F2, F4, F5, F14 and F15 (and F23) were rejected in triage. This revision makes no change for them.

## 11. Risks and open questions

**Risks**

| Risk | Mitigation |
| --- | --- |
| The bug count is not comparable with how 1.6.0's 22 were counted | T3 recounts the 22 under definition 7.4, tags their introducing ranges, and fixes the list before T5 |
| The callers scope over-matches on terminal names and inflates cost | char cap; cuts listed by name; measured in T5 |
| A delegated approver passes weak plans | CLI conditions decide; risky classes are never delegable; the diff is re-checked after implement; acceptance shows the reasons; tighten from `approvals.jsonl` |
| Gate records and intervention records can be forged by the host | stated as attribution (6.0) and advisory metrics (7.1); hash chain with its head outside `.ai/`; hand spot-check in T10; push and merge stay behind Claude Code's permission prompt |
| A provider's sandbox cannot block the network for writing roles | the smoke probe refuses that provider for writing roles; if this hits claude, writing roles run on codex until the guard is fixed |
| Mandatory casts exceed the ceiling often | `status: infeasible` is recorded and reported; tune the never-cut set or the baseline from records |
| Code is sent to a fallback vendor | allowlist of enabled vendors only; egress recorded; no content scanner (non-goal) |
| Detached driver lifetimes on Windows | heartbeat, lock and orphan detection, tested in T4 |
| Cost estimates without history | built-in table marked as an estimate; recalibrated after T6's runs |
| Parallel tasks loosen the ref check and three gates | only for tasks the 2.0 home has registered, read before the run, and only a fast-forward of their own branches (8.3); `max_parallel` is 1 by default; whatever cannot be read stops or waits |
| Main cannot run as 1.x between T1 and T10 | default branch is `1.x`; README banner; T1 checks that a fresh install resolves to 1.6.x |
| Switching the default branch confuses visitors | README banner on main; switched back at 2.0.0 |

**Open questions**
1. The 1.x baseline for manual interventions: recount #451 and #454 by hand under 7.3, or start the baseline from the first 2.0 tasks?
2. Should the release sweep budget have a fixed cap, or scale with range size?
3. Is the first-rule bar (every score ≥ 4, risky classes never delegable, any instruction marker goes to the human) too strict for 2.0's own CLI-heavy changes? Revisit after 10 approvals.
4. Should `drive` also run triage with a judge pre-sort, or keep triage fully with the host? Kept with the host for now.
5. Is ≥ 10 of the in-range baseline bugs the right expectation for T5's recorded (non-gating) replay?

