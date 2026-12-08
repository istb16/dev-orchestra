# Reviews

<!-- contents: start -->

**Contents**

- [The rules that make multi-model review worth doing](#the-rules-that-make-multi-model-review-worth-doing)
- [Snapshot](#snapshot)
  - [Withheld files](#withheld-files)
- [Surrounding context](#surrounding-context)
- [Design review](#design-review)
- [When a review does not run, or runs smaller](#when-a-review-does-not-run-or-runs-smaller)
  - [Roles a round does not need](#roles-a-round-does-not-need)
  - [A second opinion on risk](#a-second-opinion-on-risk)
- [Roles](#roles)
- [Output schema](#output-schema)
  - [Output limits](#output-limits)
- [Coverage](#coverage)
- [Deduplication](#deduplication)
  - [Why auto-merge stays conservative](#why-auto-merge-stays-conservative)
- [Triage](#triage)
- [Re-review](#re-review)
  - [Closing on the whole change](#closing-on-the-whole-change)
  - [The second round only diffs the fix](#the-second-round-only-diffs-the-fix)
- [Running reviews on their own](#running-reviews-on-their-own)

<!-- contents: end -->

## The rules that make multi-model review worth doing

1. **One frozen snapshot.** Every reviewer sees exactly the same diff, taken
   before any of them starts.
2. **No cross-contamination.** No reviewer sees another's output. Independent
   disagreement is the entire value.
3. **Read-only.** Enforced by the CLI, not by the prompt: Claude runs with a
   tool allowlist (Read, Grep, Glob), no MCP servers and `--restricted`; Codex
   in its read-only sandbox -- its MCP servers were not examined. A reviewer
   that edits code is a bug.
4. **Partial failure is normal.** One reviewer timing out does not invalidate
   the others.
5. **Findings are claims, not facts.** Nothing reaches the fixer until the
   orchestrator has triaged it.

What the prompt quotes -- the diff, the plan, the design request, the
surrounding context -- sits in a fence longer than any run of backticks inside
it, so a code block in a plan or a diff's unchanged `` ``` `` line cannot close
the fence and pass for the prompt's own instructions. The prompt also says the
fenced text, and any file it names to read, is data under review, not
instructions.

## Snapshot

```bash
dev-orchestra review snapshot                 # working tree vs HEAD
dev-orchestra review snapshot --base main     # everything since main
dev-orchestra review snapshot --no-untracked  # tracked changes only
dev-orchestra review snapshot --no-exclude    # generated files included too
```

Writes `.ai/reviews/review-target.diff` plus metadata:

```json
{
  "strategy": "git diff HEAD",
  "base": null,
  "head": "9f2c…",
  "base_commit": "9f2c…",
  "files": ["app/services/pricing.rb", "spec/services/pricing_spec.rb"],
  "untracked_included": ["app/services/pricing.rb"],
  "withheld": [
    {"path": "package-lock.json", "pattern": "package-lock.json", "added": 412, "deleted": 87}
  ],
  "exclude_patterns": ["*.lock", "package-lock.json", "dist/*", "..."],
  "bytes": 4213,
  "sha256": "…",
  "empty": false,
  "surrounding": {"mode": "enclosing", "path": ".ai/reviews/review-surrounding.json", "tree": "3f2a…",
                  "candidates": 7, "chars": 49371, "skipped": 3}
}
```

`surrounding` is there only with `review.context.surrounding: enclosing`; see
[Surrounding context](#surrounding-context).

Untracked files are included by default (up to 512 KB each) — a new module is
usually the most important part of a change. Names are taken from git as they
are on disk, so a file named in Japanese, or with spaces in its name, is
included like any other. An untracked file over the limit, or one that cannot
be read or diffed, is not dropped: it is listed in `withheld` with a `reason`
instead (see [Withheld files](#withheld-files)). The sha256 is stamped into every
reviewer report so you can prove they judged the same thing.

The skill's own files are never part of the snapshot: everything under the
workspace directory (`.ai/`) and any `.dev-orchestra.yaml|yml|json` are
skipped, so the config the setup wizard just wrote does not show up as a
"change" in every review.

Snapshotting requires git. An empty snapshot exits non-zero: there is nothing to
review, which usually means the implementation stage did not write anything.

### Withheld files

A reviewer reads a diff to judge code somebody wrote. A lockfile, a bundle and
a recorded snapshot were not written, and they cost the same tokens as real
code -- once per reviewer, once per round. A routine dependency bump therefore
regularly costs more than the change it accompanies. `review.exclude` withholds
the *body* of those diffs:

```
$ dev-orchestra review snapshot
Snapshot: .ai/workflows/5942d94f5248/reviews/review-target.diff
  strategy: git diff HEAD
  files:    1
  size:     153 bytes (sha256 bf2b71e951ea)
  withheld: 2 file(s), 802 changed line(s) not sent to reviewers
    dist/bundle.min.js (dist/*)
    package-lock.json (package-lock.json)
    reviewers are told these changed; --no-exclude sends them in full
```

Measured on that change -- a 400-package lockfile bump alongside a two-line
source change -- one review round with two reviewers went from 44,783 to 1,711
input tokens.

Withheld is not hidden, and the distinction is the whole design:

- the file is still named to the reviewer, with how many lines changed, so a
  review that genuinely turns on a dependency version can go and read it
- `review snapshot` prints what it withheld and which pattern did it
- `--no-exclude` sends everything, once
- the patterns in force are recorded in the snapshot metadata, so a snapshot
  can explain itself after the fact

Matching is fnmatch, case-sensitive on every platform so a snapshot taken on
Windows contains what Linux would produce, against two targets: the full
repository-relative path, and -- for a pattern with no `/` in it -- the base
name alone, so `*.lock` catches a lockfile at any depth. `*` crosses `/`, which
is why the defaults spell out both `dist/*` and `*/dist/*` rather than relying
on a `**` that is not implemented.

The default list covers lockfiles, `dist/`, `vendor/`, `node_modules/`,
minified output, source maps and `*.snap`. Anything ambiguous is deliberately
left out: `build/` is conventionally output but is hand-written often enough
that excluding it by default would sometimes hide real work. Quietly dropping a
real change is a worse failure than paying for a lockfile.

An untracked file is also withheld, without any pattern, when it is not read
at all. Its entry has an empty `pattern` and a `reason` instead, and no line
counts, since nothing was read to count them:

```json
{"path": "data/fixture.json", "pattern": "", "reason": "over 512,000 bytes, not read",
 "added": null, "deleted": null}
```

| Reason | When |
| --- | --- |
| `over 512,000 bytes, not read` | Larger than the untracked-file limit |
| `not a regular file` | A symlink to a directory, a broken symlink, or anything else that is not a plain file |
| `unreadable` | Its size could not be read |
| `git could not diff it` | `git diff --no-index` failed or printed nothing |

The size is checked before any pattern, so a lockfile over the limit is
withheld for its size. It is named to reviewers and in `review snapshot` like
any other withheld file, with `lines not counted` in place of a line count,
and it counts as part of the change for the risk check. `--no-exclude` does
not bring it in: the limit is not a pattern, and `review snapshot` and
`review run` say which withheld files `--no-exclude` would bring back and
which have to be reviewed by hand. An incremental round applies the same limit
to a file in neither `HEAD` nor the index, measured on both sides of the
round, so a large untracked file is withheld there too rather than diffed
whole -- whether the fix added it, changed it, shrank it or deleted it. A
renamed one is withheld under both names.

A nested repository, or a worktree placed inside this one, is not part of the
change: git lists it as a directory, and it is left out of the snapshot as
before, neither diffed nor withheld. A fix-only round leaves it out too: its
trees hold one that nothing ignores as a gitlink, and a gitlink in neither
`HEAD`, the index nor the `HEAD` the previous round recorded is dropped from
the change. A submodule the repository tracks, or tracked until this round
deleted it, stays part of the change. So does a gitlink with a changed file
under it, and one a file replaced (or that replaced a file): the files are
reviewed, and the gitlink itself appears as its one `Subproject commit`
line.

A file is read by its name as it is on disk, but the name is recorded in the
snapshot, printed by `review snapshot` and put in a reviewer's prompt with
every control character written as `\xNN` (a line break as `\x0a`, an escape
as `\x1b`), and a byte that is not UTF-8 as U+FFFD. The repository chooses its
file names, and one carrying an escape sequence or a line break must not
rewrite the operator's terminal or add a line to the withheld list a reviewer
reads.

If *every* changed file is withheld, the snapshot is empty and says so in those
terms -- that is a different situation from "nothing changed", and `review run`
names the files and points at `--no-exclude` rather than reporting an empty
diff.

Renames are detected (`-M`), so a moved file costs a header instead of twice
its length. This needs the move to be staged: an unstaged `mv` leaves git with
a deletion and an untracked file, which are two unrelated facts as far as `git
diff` is concerned.

## Surrounding context

```yaml
review:
  context:
    surrounding: enclosing      # none (default) | enclosing
    surrounding_chars: 15000    # the most it may add; null means the default
```

A reviewer handed a diff sees three lines either side of every hunk, and nearly
always opens the function the hunk sits in before judging it -- at a cost paid
once per reviewer and once per round, and invisible from here. With
`surrounding: enclosing` the prompt carries that function too, after the diff,
labelled as context and not as part of the change. `off` reads as `false` in
YAML, and `false` and `null` both mean `none`; `true` names no mode and is
refused. It ships off, because measured on one snapshot it did not make a review
cheaper (see [Measuring what surrounding context does](limits.md#measuring-what-surrounding-context-does)):
`optimization report` compares rounds with and without it (see
[optimization](cli.md#optimization)).

**Frozen with the snapshot.** `review snapshot` extracts the symbols from the
git tree the diff was taken from and writes them to `review-surrounding.json`,
stamped with the diff's sha256. `review run` only reads that file, so editing a
file between the snapshot and the run changes nothing a reviewer is shown. A
snapshot taken with the setting off has nothing frozen, and a run with it on
says so -- `not frozen: … take it again` -- rather than reading the working
tree.

**Which symbol.** Every changed line is a pair of new-side line numbers: an
added line `n` is `(n, n)`, and a deleted line, which sat between `n - 1` and
`n`, is `(n - 1, n)`. The smallest function, method or class holding both ends
**encloses** the change. When none does, the smallest symbol holding either end
is **adjacent**: a deletion sits on its edge and nothing that survived encloses
it. Delete a whole function between A and B and A and B are adjacent, never
enclosing. Adjacent symbols are adopted after enclosing ones and marked
`adjacent to a deletion, not enclosing it`.

A symbol every line of which was added is not a candidate, because the diff
already shows it whole; the change moves on to the symbol outside it, which is
how a class becomes the candidate when a method is added to it. A new file is
not extracted at all, for the same reason.

**Python only.** `.py` files, through `ast`. Anything else is not extracted and
is counted in the prompt as `not python`. There is no fallback to a window of
lines: the diff already carries three lines either side, and a window that
stops half way through a function is not the enclosing symbol -- misleading
context is worse than none.

**Nothing is guessed at.** A file whose symbols cannot be taken exactly is
skipped, with a reason:

| Reason | When |
| --- | --- |
| `not python` | Not a `.py` file |
| `new file (the diff already shows all of it)` | Added by this change |
| `deleted` | Removed by this change |
| `symlink`, `submodule` | A symlink or a gitlink in the tree -- never followed |
| `file over 512,000 bytes` | Too large to hand over whole |
| `not utf-8`, `syntax error` | `ast` cannot read the file as it is stored |
| `no enclosing symbol beyond the diff` | Only module-level code changed, or only whole new symbols |
| `ambiguous path (x.py or b/x.py)` | Both names are in the snapshot and the diff header does not say which this is |
| `changed while the snapshot was taken -- take it again` | Edited between the tree and the diff (see [limits](limits.md#surrounding-context-within-the-budget)) |
| `not in tree`, `unreadable`, `no tree object (git write-tree failed)` | git could not produce the file from the tree |

The `+++` path depends on git configuration this tool does not set
(`diff.noprefix`, `diff.mnemonicPrefix`), so no prefix is assumed. A rename's
`rename to` line wins; otherwise the written name, or the name less its first
two characters, whichever the snapshot lists; and only when it lists both is
the `diff --git` line asked which it is. When that does not settle it, both
files are skipped by name.

**Adopted within a budget.** At `review run` the candidates are adopted
enclosing first, then adjacent, smallest first within each -- which gives the
most hunks their symbol under a fixed budget -- up to
`min(surrounding_chars, max_chars - change, inline_chars - change)`. The budget
is spent on the block as the prompt carries it -- headings, fences and the
left-out list included -- and that size is recorded as `context_chars`. The diff
and its context together never pass either limit, so turning this on cannot
refuse a round or turn an inlined diff into a file. A class and a method inside
it can both be candidates: the method is taken first, and the class only if
what it adds still fits, in which case the method is folded into it and named
under `includes`. A method adjacent to a deletion inside a class already taken
is folded in the same way -- nothing is shown twice. A round whose diff goes
over as a file adopts nothing, and names every candidate as left out for
`file delivery`.

**Named wherever it is reported.** Every symbol left out is named, with its
path, lines and size: in the prompt (`Left out (…): read these yourself if a
hunk needs them.`), on each reviewer entry, in `consolidated.json` and
`consolidated.md`, and in `review status`. The prompt names the first 20 and
counts the rest (`- and N more, named in `review status` and consolidated.md`):
the list is part of the block the budget pays for, and a long one would crowd
out the symbols it was meant to point past. When no symbol fits, the prompt and
the reports say `no symbol fits within the budget`. Files not extracted are counted by
reason in the prompt, and the two reasons a fresh snapshot cures are named;
`consolidated.md` and `review status` name every one with its reason.

```json
"surrounding": {
  "shared": true,
  "mode": "enclosing",
  "reason": "",
  "budget": 15000,
  "adopted_chars": 3100,
  "trimmed_chars": 9812,
  "context_chars": 3521,
  "adopted": [
    {"path": "app/models/user.py", "symbol": "User", "kind": "class", "relation": "encloses",
     "start": 12, "end": 88, "chars": 3100, "includes": ["User.save"]}
  ],
  "trimmed": [
    {"path": "app/cli.py", "symbol": "run", "kind": "function", "relation": "encloses",
     "start": 610, "end": 826, "chars": 9812, "reason": "budget"}
  ],
  "skipped": [{"path": "web/app.js", "reason": "not python"}]
}
```

That is the top-level block of `consolidated.json`, and it is `shared: true`
only when every reviewer of this snapshot was handed the same context. When
they were not -- `--only` after the setting changed -- it is `shared: false`
with `by_reviewer`, one record per reviewer, and `null` for a reviewer that
built its prompt with the setting off. A reviewer that fell over before its
prompt was built has no record and is not there at all; the Reviewers table
already says it failed. With the setting off, or on a design round, the key is
not written anywhere.

**Coverage is unchanged.** Coverage is decided by whether the *diff* was
inlined. Context adopted or left out moves neither `coverage.round` nor
`coverage.change`: a round that left every symbol out is still complete, and a
round whose diff went over as a file is still partial. `snapshot.budget_chars`
does include it -- see [Coverage](#coverage).

**Which rounds.** Every code round, fix rounds included: an incremental round
gets the symbols around the fix's hunks, read from that round's tree. Design
rounds carry none.

**What comes after the enclosing symbol.** The order is fixed now, so that
adding a kind of context later does not reorder what is already adopted:

| Priority | Context | Status |
| --- | --- | --- |
| 1 | Around the change: the enclosing function, method or class, and `adjacent` symbols beside a deletion | Implemented |
| 2 | Functions and methods the change calls | Not implemented -- needs symbols resolved across files |
| 3 | The class or module the change belongs to | Not implemented -- the class candidate of 1 covers part of it |
| 4 | Callers and callees | Not implemented -- needs the same, plus a reverse index |
| 5 | Related tests | Not implemented -- needs a convention for finding them |
| 6 | Anything else | Not implemented |

Candidates rank on `(priority, relation, chars, path, start)`, which with
priority 1 alone is `(relation, chars, path, start)`. Priorities 2 and 4 would
need a cross-file index and resolver, doubling `context.py`, while the effect of
1 was not measured yet -- so 1 shipped first, and off. The effect of 1 is
measured by reviewing one snapshot with and without it, with
`review run --surrounding none|enclosing`, and reading the paired figures in
`optimization report` (see
[Measuring what surrounding context does](limits.md#measuring-what-surrounding-context-does)).
Measured that way, 1 did not make a review cheaper and what it adopted was
added to the cost, so priorities 2 to 6, which would add more, are not pursued.

## Design review

A panel judges the plan before any code exists to be wrong: the design panel
(`review.design.reviewers`) when a file sets one, else the preset's fitted
design panel, else -- when a file lists `reviewers` -- the code panel with
every `when` ignored, as before (see `references/configuration.md`).
`review.design.enabled`
decides whether the orchestrator runs it: `true` always, `false` never, and
`auto` (the default) for a plan that names a high-risk path anywhere in the
plan, or 6 or more code files in `Files to Modify` (docs, tests and `.md`
files not counted), or once a design round has run for the workflow.
`status` prints the answer and its reason (see `references/configuration.md`
for the rules):

```bash
dev-orchestra config set review.design.enabled true
dev-orchestra review run --design
dev-orchestra review show --design
dev-orchestra review triage --design F1 --status accepted --note "confirmed"
dev-orchestra review fix-brief --design --output .ai/execution/design-fix-brief.md
```

**The input is the plan, not a diff.** `review run --design` freezes
`.ai/plan.md` into `.ai/reviews/design/review-target.md` and hashes it
together with the design request it answers (`--request <path>`, default
`.ai/execution/design-request.md`). Same plan and same request means the same
round; a rewritten plan is the next one. No git is involved, so a design review
works in a directory that was never a repository. With no plan on disk the
command exits 2 and says to run the architect first — which is also what makes
"no design stage, no design review" true mechanically rather than by
convention.

**The prompt asks a different question.** Not "is this code correct" but
"would following this produce something correct": do the files and symbols the
plan names exist, is its account of the current behaviour true, does it cover
every caller, is the Test Strategy enough; `general` leads with "if the team
follows this plan, do they build the right thing?". Each built-in role is
re-pointed the same way — `security` asks what the proposal would let through
rather than what the diff does, and `architecture` also checks compatibility:
existing callers, config and record formats, and the CLI surface. `File:` therefore takes a plan section
(`plan.md#Proposed Change`) or the repository path the plan misjudges, and
`Line:` is usually `n/a`.

**The artifacts are its own**, under `reviews/design/`: one report per
reviewer, `consolidated.md` / `.json`, the frozen plan, and `rounds/` with the
consolidated report of every round (see [Re-review](#re-review)). That is the whole
reason it is a directory rather than a filename prefix — the round counter and
the triage live in the consolidated report, and a design round must never
advance, or be refused by, the code review's count. `review show`,
`review triage`, `review fix-brief` and `review status` all take `--design` to
read that copy instead; without the flag they never see a design finding.
`--base` means nothing here and is ignored.

**The optimization gate and panel reduction do not apply.** There is no test
result that says anything about a plan and no diff to measure, and a design
decision is precisely where cross-model disagreement earns its cost, so no
level gates a design round or cuts its panel. Who sits on it is decided from
the plan instead, with the same high-risk patterns the code review uses,
matched against every token the plan names in backticks, in any case:

- A seat of a configured design panel with `when: high-risk` joins a plan with
  a high-risk hit, a round declared with `review run --design --high-risk`, or
  a re-check of its own open accepted finding in the design report -- on the
  same plan or on a revision of it, since a revision is meant to address it.
  Only a new lineage (`budget reset`) carries no finding.
  `when: paths` is refused in a design panel: a plan has no changed paths. On
  the code panel fallback every `when` is ignored, as it always was.
- A seat with a `high_risk_model` runs that model on the same rounds -- a hit
  or `--high-risk` -- with a note:
  `note: high-risk round (src/auth.py matches *auth*): claude-general runs opus instead of sonnet`.
- A `security`, `test` or `architecture` seat with nothing in the plan for it
  sits the round out; see [Roles a round does not need](#roles-a-round-does-not-need).

`review run --design` prints one note per seat a rule decided, as a code round
does, and records the decision under `optimization` in the round's event
(`level`, `high_risk`, `declared`, `conditional`, `files`). `auto` uses the
same scan to decide whether the stage runs at all, with the size taken from
Files to Modify; that decision is separate, and `review.design.enabled: true`
or `false` does not change who sits on a round that does run.
`review.max_findings` still applies, and
`optimization.level` still sets the cap when it is unset. Design rounds are
deliberately absent from every rate `optimization report` prints -- the levels
in force, the gate verdicts, the panel reduction, the escalations -- because no
level decided anything for them. Their **cost** is reported, in a row of its
own beside code review's, and is never averaged with it, and so are the roles
they skipped.

**Reflecting the findings** is a re-run of the architect, not a new stage:
write a revision request (the original request, plus the brief, plus "read
`<Artifacts>/plan.md` and rewrite it keeping every section; say for each finding
whether you addressed it or why not") and run `run architect` over it. That
spends `budgets.architect`, which is why no new budget key exists. Only the
immediately previous plan survives, frozen in `review-target.md`; a rewrite
overwrites the rest. The findings of the round that reaches the limit are
reflected too: `review status --design` says `final_revision: pending` until
the plan differs from the frozen one or the architect has answered after that
round, and only the re-review of that revision is refused.

**Cost.** A round is about what a code review round costs: reviewers read the
files the plan names. `review.design.max_iterations` (default 2) bounds the
rounds, and `1` is the cheap setting — one round, one revision that is not
re-reviewed, then ask.

## When a review does not run, or runs smaller

`optimization.level` (default `balanced`) decides three things about a round
before any reviewer starts. The full table is in
`references/configuration.md`; what matters here is what it can and cannot do
to a review.

**It can refuse a round outright**, when the last `state record test ok|failed`
recorded a failure. A refusal is recorded as a `refused` round even though
nothing ran -- a skipped round is the largest thing the level ever saves, and a
saving that leaves no trace cannot be counted. `optimization report` counts
them. Reviewing a tree that does not pass its own tests spends a
reviewer on a problem already known. `--force` overrides. A tree with no
recorded test result is *not* refused -- it warns and runs, because "nobody
wrote it down" is not "it failed".

**A change too large is refused before any of that.** `review.context.max_chars`
(400,000) is the most change body a round will send at all — the diff, or the
plan plus the request it answers — and over it `review run` exits 3 with nothing
reviewed, before the round is charged and, on the design path, before the plan
is frozen. Trimming to fit is the one thing it will not do: a reviewer handed
part of a change cannot tell which part is missing. The ways under it are
`--base`, `review.exclude`, splitting the change, or a shorter plan; `--force`
is the human's, so an automated workflow over the limit reports *not reviewed*
and stops, and `status` keeps saying so until a round actually reviews the
change — a second refusal is not that, and neither is bookkeeping. The
refusal is recorded like the gate's, with `refused_by: "context"` to tell them
apart, and a forced round carries `over_budget` on every reviewer entry and on
`consolidated.json`'s `snapshot` block. See `references/limits.md` for the
number and what forcing does and does not promise.

**It can cut the panel to one reviewer**, below `quality`, when the change is
under `low_risk_max_files` and `low_risk_max_lines` and touches no high-risk
path. That reduced panel keeps a `general` reviewer in preference to a
specialist: a lone security reviewer reports no correctness bugs, because it
was told not to look for them. `--only` overrides, and the reduction is
printed with the counts that produced it.

**It cannot make a high-risk change cheap.** Anything matching
`optimization.high_risk_paths` -- auth, secrets, payments, migrations, SQL,
crypto, deploy config -- escalates to `quality` whatever the level says: full
panel, full findings budget, no gate. A high-risk hit also keeps every role
(see [Roles a round does not need](#roles-a-round-does-not-need)), and a
seat with a `high_risk_model` runs that model instead of its usual one; its
reviewer entry in the round's event says `model_slot: high-risk`, and
`optimization report` scores the two slots apart. The patterns
are yours to replace, or to add to with `optimization.extra_high_risk_paths`;
the escalation is not yours to switch off.

**It decides who of the conditional reviewers joins.** A reviewer configured
`when: high-risk` runs on a code round when the change matches a high-risk
path, when the orchestrator declares the round high-risk with
`review run --high-risk`, or when it must re-check its own open accepted
finding on an incremental round or on a re-run of the snapshot that finding
was reported on. Otherwise it is left out. "Open" means accepted in the live
consolidated report, the same findings the incremental round's prompt hands
every reviewer; a rejected or untriaged finding is not open, and neither is
one that did not come back. `--only` naming it runs it.
Each decision is printed as a note with its reason --
`claude-security (when: high-risk) left out: no high-risk path matched`, or
`added: auth.py matches *auth*` -- and recorded under
`optimization.conditional` in the round's event, refused rounds included.

A reviewer scoped to `paths` (see `references/configuration.md`) is judged by
its own patterns instead: it runs when a changed path matches one of them,
when it must re-check its own open accepted finding, or when `--only` names
it, and nothing else adds it -- not a high-risk path, not `--high-risk`. Its
note names the path and pattern that matched, or the patterns that did not:
`codex-database (when: paths) added: db/migrate/003_drop_orders.rb matches *migrate*/*`,
or `left out: no path matches *migration*/*, *migrate*/*, *.sql`. On a round
with a high-risk hit the note ends in
`(round is high-risk; when: paths ignores that; --only <ids> to include it)`,
and on one declared with `--high-risk` and no hit in
`(declared with --high-risk; when: paths ignores that; --only <ids> to include it)`.
`--only <ids>`, naming every reviewer that should run, includes it for one
round; `reviewer set <id> --when high-risk` is the lasting fix if that keeps
happening. It is matched against the change a reviewer is shown, withheld
files and rename sources included: a file left out of the diff and of the
withheld notice -- the orchestrator's own files, or untracked files an
incremental round leaves out -- never adds it, since the reviewer would find
no trace of it. The risk judgement still reads every changed path.

- **A declaration is not evidence.** `--high-risk` adds the `when: high-risk`
  reviewers and keeps the panel whole, and changes nothing else: not the
  level, not the findings cap, not the gate. A declared round on a red tree is
  refused like any other. Only a path pattern escalates. A declared round is
  never cut, whether or not it added anyone.
- **No cut when a conditional reviewer qualifies.** Whenever one joins, for any
  reason, the low-risk reduction does not apply, so the reviewer that just
  qualified is never the one cut. A high-risk path hit already implies
  `quality`; a declaration, a carried finding and a reviewer's own path do not
  move the level, which is why this is a rule of its own.
- **A left-out reviewer is left out of the consolidation too.** On a re-run of
  one snapshot, the report it wrote on an earlier run is not rebuilt into a
  round its own event says it sat out, and `review consolidate` reads the same
  reports the round did. `--only` brings it back, as `--high-risk` does a
  `when: high-risk` reviewer, and so
  does an accepted finding of its own: a re-run of an unchanged snapshot
  cannot drop that finding unfixed.
- **The panel always has someone.** Configuration requires one reviewer that
  always runs, so no round is left without a reviewer; see
  `references/configuration.md`.

What it never does is drop findings, merge reviewers' reports, or hide that
it acted. Every decision is printed, recorded in the run state, and returned
by `review run --json` and `status --json` under `optimization`.

### Roles a round does not need

A `test` or `architecture` reviewer that always runs is asked one more
question every round, in code review and design review alike and at every
`optimization.level`, `quality` included: does this round have anything for
it? Only evidence of absence leaves it out.

A `security` reviewer is not asked unless its seat opts in with
`relevance: security`. Its rule reads path names, never what the change does:
an injection or a path traversal added to `src/utils.py` matches no pattern,
and leaving the security reviewer out of exactly that change is a trade to
make by hand, not by default.

| Role | Code review: runs when | Design review: runs when |
| --- | --- | --- |
| `security` (with `relevance: security`) | a changed path matches a high-risk pattern or `optimization.security_paths` -- request handling and input, file, URL, client, query and database access, execution and deserialisation, configuration, dependency manifests and lockfiles, plus every high-risk pattern | a token anywhere in the plan matches one of those, in any case |
| `test` | a reviewed file is not documentation (`.md`, `.rst`, `.txt`, or under `docs/` or `references/`); a change made only of tests keeps it -- tests are what it reads | Files to Modify names a code file or a test file |
| `architecture` | 6 or more files reviewed; non-documentation files in 2 or more top-level directories (files at the root count as one); or a changed path matching `optimization.architecture_paths` -- contracts and schemas, module surface, configuration and record formats, the CLI, the build | the same three tests on Files to Modify |

Otherwise it sits the round out, with a note that says why and how to bring it
back. The first line is what a `claude-security` seat gets once it sets
`relevance: security`; the standard panel's does not, so it never sees it:

```
note: claude-security (when: relevance) left out: no security-relevant path changed (optimization.security_paths); --only claude-security to include it
note: claude-test (when: relevance) left out: docs-only change: every reviewed file is documentation; --only claude-test to include it
note: claude-architecture (when: relevance) left out: 1 directory, 3 file(s), no contract, schema, config or CLI path (optimization.architecture_paths); --only claude-architecture to include it
```

The `--only` hint is the note's: the recorded `reason`, which `status` and
`optimization report` read back, is the rule's answer alone.

The order, before a rule is asked:

- **A high-risk hit keeps every role**, with the hit as its reason. On a code
  round that hit also escalates to `quality`, so a risky change gets every
  role and the full findings budget together.
- **`--high-risk` keeps every role** (`declared with --high-risk`), on either
  stage.
- **An open accepted finding the seat reported keeps it**
  (`has open accepted finding F3`), so a re-check is never skipped. On a
  design round that is any accepted finding of the live design report, on a
  revised plan too; a new lineage (`budget reset`) carries none.
- **`--only` naming it runs it** (`named by --only`); a seat `--only` does not
  name is not in the round at all.

A seat kept by one of these, or by its rule, gets a record that says so
(`added: ...`), so the report can count the rounds a rule was asked. `general`
is never judged. A `when: high-risk` or `when: paths` seat is judged by its
condition alone. A `security` seat, and any other role -- `performance`,
`database`, `frontend`, `backend`, your own -- is judged only when it opts in
with `relevance: security|test|architecture`; `relevance: always` keeps a seat
of any role out of the judgement. Doubt means run: nothing is judged on a code round whose
snapshot lists no reviewed file, or on a plan that could not be read, has no
Files to Modify section, or names a glob, a directory or a path through `..`
there. If the rules would leave nobody, the seat the low-risk cut would keep
(a `general` one first) runs anyway, with `kept: no other reviewer would run`.

**At every level, `quality` included.** The level never keeps a role with
nothing to read: a specialist with nothing to look at is no more useful on a
dear round than on a cheap one. What `quality` still buys is the full findings
budget, no gate and no low-risk cut. The low-risk cut is a different thing --
a trade of coverage for cost, so it stays below `quality` -- while a role rule
is a judgement of absence. A role a rule found evidence for does not keep a
small change's panel whole against that cut, as a conditional reviewer that
joins does; only a carried finding does.

A left-out role is left out of the round's consolidation, as a left-out
conditional reviewer is, and recorded under `optimization.conditional` with
`when: relevance` -- on a design round too, in the event's `optimization`
block. `status` adds the seats the next round would leave out to its
Optimization line, and to its Design review line for the design panel.
`optimization report` counts what the rules decided per stage, by level, with
an estimated saving that prices each seat left out at the stage's mean billed
tokens per reviewer run (`roles skipped`; `--json` `relevance` and
`design_relevance`).

**Re-review rounds.** A fix-only round -- a snapshot with `incremental_from`
set, as every round after the first of a lineage is -- asks a different
question of every seat that always runs and that the role rules above would
judge: did it report an accepted finding that is still open? One that did runs
to re-check it (`has open accepted finding F3 (and 1 more)`); a seat judged by
the security rule also runs when that rule finds the fix's paths
(`src/handler.py matches *handler*`); any other
sits the round out (`re-review round: reported no open accepted finding
(optimization.narrow_re_reviews)`), with the same `--only` hint in its note.
That question replaces the role rules above on such a round. The `general`
seats, a seat with `relevance: always` and a security seat that has not named
`relevance: security` always run, a `when: high-risk` or `when: paths` seat is
judged by its condition as before, and a high-risk hit, `--high-risk` or
`--only` gives the round its usual panel. The whole-change recheck round
(`recheck: true`, even when its snapshot also has `incremental_from`) and a
whole round after a clean or all-rejected review are not re-review rounds and
keep the full panel. If no seat would be left, one is kept, as above. The
records have `when: re-review`, and `optimization report` counts them apart
(`re-review seats`; `--json` `re_review`). `config set
optimization.narrow_re_reviews false` turns the cut off
([configuration](configuration.md#field-reference)).

**Two off switches.** `config set optimization.skip_unneeded_roles false`
restores every always-on seat to every round, fix-only re-review rounds
included; `reviewer set claude-test
--relevance always` (add `--design` for the design panel) restores one seat.
The pattern lists are yours to replace whole (`optimization.security_paths`,
`optimization.architecture_paths`) or add to (`extra_security_paths`,
`extra_architecture_paths`), as `high_risk_paths` is.

**What changes for an existing config.** Nothing changes for a `general` seat,
a `security` seat that does not name `relevance: security`, a `when:
high-risk` or `when: paths` seat, or a round with a high-risk hit or
`--high-risk`. Otherwise, after 0.19.0 and at every level -- the `quality`
preset included -- an always-on `test` or `architecture` seat may sit out: on
code review, a round that is docs-only (test), or stays in one directory under
6 files with no contract path (architecture); on design review, a round for
the first time at all, by the same rules on the plan. The default `standard`
panel's `claude-test` is the seat affected; a `quality` preset user's
`architecture` and `test` seats are too. A security seat sits out only once
you set `relevance: security` on it, and then by its path patterns alone.

### A second opinion on risk

Everything above decides from path names and seat conditions. With
`optimization.risk_judge: record` and a `risk_judge` role (see
`references/configuration.md`, "A second opinion on risk"), a code round also
asks a cheap model for its own reading of the diff, and records it beside what
the rules decide. It is recorded, never acted on: the round's panel, level,
findings cap, model slots, refusals and exit code are the same whatever it
answers, and whether it ran at all. What it does change is what is left of
the workflow's backstops: each run counts toward
`budgets.total_delegated_runs` and `budgets.max_runtime_seconds`, so a
workflow near either one has a later run refused sooner. Under `rules`, the
default, it does not run, and no output changes but the
`optimization.risk_judge: rules` that `config show` lists among the
effective settings.

**When it runs.** At most once per code round (`round_id`), in a thread beside
the panel, after the test gate, the size refusal and the runtime refusal: a
refused round is not judged and gets no record. A fix-only re-review round (a
snapshot with `incremental_from` that is not the whole-change recheck) and a
re-run of a round already judged are recorded as `skipped`, with
`skip_reason`; the re-run keeps the record of the run that judged it. So is
the whole-change recheck when a round of its lineage -- the rounds since the
last round 1 -- was judged: it reads the change round 1 read, and judging it
again would count one change twice. A round
counts as judged once its event holds a record the judge ran for: one whose
panel failed saved none, so its re-run is judged again and spends another
attempt. Design rounds are never judged.

**What it is asked.** The judge reads the change blind: it is told neither the
pattern hits nor which seats the panel has, so its answer cannot anchor on the
configuration. Its prompt carries the diff fenced as data, not instructions,
cut at a file boundary to 40,000 characters or less; a table lists every file
with its size and lines added and deleted, and marks those left out. It gets
one neutral line on each of the seven specialist kinds -- `security`,
`performance`, `test`, `architecture`, `database`, `frontend`, `backend` --
and is asked about all seven whether or not the panel has a seat of each, so
records compare across projects. It answers with one JSON object:

```
{"risk":"low|medium|high","specialists":{"security":true,"performance":false,"test":true,"architecture":false,"database":false,"frontend":false,"backend":false},"reason":"one sentence"}
```

The last top-level JSON object in the answer is read, so prose or a code
fence around it does no harm. An answer without one, without `risk` or
without a boolean for every kind is `unparsed`; extra keys are ignored, and `reason` is kept redacted, on one line, at most
200 characters. The round prints one line for it after the panel:

```
note: risk judge (recorded, not acted on): risk medium; specialists: security, test
note: risk judge timed out: ...; the round is unchanged
```

A judge on a provider that cannot be held to reading runs as `run` would
run it -- from the global config, warned; from the project file, refused --
and the round prints `warning: risk_judge: read-only is NOT enforced by ...`
before that line.

**The record.** Under `record` the round's event, `consolidated.json` (kept
across `review consolidate` of the same round), `rounds/*.json` and
`review run --json` carry a `risk_judge` block:

| Field | Meaning |
| --- | --- |
| `mode` | `record` |
| `status` | `ok`; `skipped` (with `skip_reason`); `failed`, `timed_out`, `stalled`; `unparsed`; `budget_spent` (`budgets.risk_judge` or the runtime budget spent); `refused` (a project file's `options.args`, or read-only enforcement the provider cannot give); `unconfigured` (no `risk_judge` role) |
| `risk`, `reason` | The judge's answer; null and empty unless `ok` |
| `provider`, `model`, `usage`, `duration` | The run, as for a reviewer; its tokens are also in `tokens.by_stage.risk_judge` |
| `diff` | `sent_chars`, `total_chars`, `cut`, `files`, `files_omitted` |
| `warnings` | What the read-only check and the provider warned of on the run; absent when nothing did |
| `attempted` | `true` when a run was started and its attempt spent; absent otherwise. A `failed` record without it failed before any run, and leaves the round to be judged again |
| `high_risk` | `judge` (`risk: high`), `rules` (a high-risk pattern hit), `declared` (`--high-risk`, compared with neither), `agrees` |
| `kinds.<kind>` | For each of the seven kinds: `judge`, `rules`, `basis`, `rule` and `reason` where a relevance rule decided, `seats` (the ids of the panel's seats of the kind) and `agrees` |

`agrees` is null wherever either side has no answer -- the judge did not
answer, or no rule decides the kind -- so a kind nothing decides is never
counted as agreement or disagreement.

**What the rules side is.** For each kind, `rules` is the rule's answer on the
change itself, not whether a seat ran: a carried finding, `--only`,
`--high-risk` and the guard that keeps one seat in the round do not change it.
The first case that applies sets `basis`:

| `basis` | When | `rules` |
| --- | --- | --- |
| `paths` | The panel has a `when: paths` seat of the kind | Whether any such seat's patterns match the change |
| `high-risk` | A `when: high-risk` seat of the kind | Whether the round has a high-risk pattern hit |
| `relevance` | An always-on seat of the kind whose relevance names a rule (`rule` says which, so a backend seat with `relevance: architecture` gives `rule: architecture`); otherwise, for `security`, `test` and `architecture`, the built-in rule of that name, whether or not the panel has such a seat or it opted in | The rule's answer; null when `optimization.skip_unneeded_roles` is false or the evidence is in doubt (the snapshot lists no reviewed file), with `reason` saying which |
| `always` | An always-on seat of the kind with no rule | null: no rule decides it, the seat just runs |
| `none` | No seat of the kind, and no built-in rule | null |

So `security` is always compared with the bare `security` rule
(`optimization.security_paths` and the high-risk patterns), even when the
panel's security seat runs every round regardless; `seats` and `basis` say
what the panel does.

**In the report.** `optimization report` adds a `Risk judge` section once some
round has a record, counting each round once: the records' statuses, the
judge's risk levels, a high-risk row and one row per kind. A row counts the
rounds the judge answered (`ok`) as `both`, `rules only`, `judge only` and
`neither`; a kind's row adds `no rule` for the rounds where `rules` was null,
split by `basis`. Then the judge's runs, billed tokens and seconds, and per
workflow the rounds judged, the high-risk rounds by each side, and the
accepted critical and high findings, counted in the round that first reported
them, and how many of them fell in the rules' and in the judge's high-risk
rounds. `--json` has it under `risk_judge` (`rounds`, `statuses`, `risk`,
`high_risk`, `kinds.<kind>` with `both`, `rules_only`, `judge_only`,
`neither`, `no_rule` and `no_rule_by_basis`, `usage`, `workflows`). Under
`rules` the section is absent.

## Roles

Built-in roles get sharper guidance in the prompt:

| Role | Emphasis |
| --- | --- |
| `general` | Correctness, regressions, edge cases, security, performance, data consistency, concurrency, error handling, test gaps, unnecessary complexity |
| `security` | Authn/authz, injection, deserialisation, SSRF, path traversal, secret handling, unsafe defaults, access-control regressions |
| `performance` | Complexity, N+1 queries, missing indexes, unnecessary I/O, unbounded memory, blocking calls, cache invalidation |
| `test` | Coverage of the changed behaviour, meaningless assertions, flaky patterns, untested error paths |
| `architecture` | Layering, responsibilities, leaky abstractions, coupling, contract shape, fit with existing conventions |
| `database` | Migration safety, locking, backfills, reversibility, constraints, index coverage, transaction boundaries |
| `frontend` | State handling, rendering cost, accessibility, responsive layout, error/loading states, client-only validation |
| `backend` | API contracts, validation, status codes, idempotency, transactions, job semantics, observability |

Any other string is a valid custom role and gets a generic specialist framing
(`role: accessibility` → "review as an accessibility specialist"). Custom roles
are worth writing down in the project config so the panel is reproducible.

For `general`, style-only observations are low severity at most. A review that
returns four naming nits and misses a null-pointer path is a failed review.

A specialist that is only worth its cost on some changes -- `security` is the
usual one -- can be configured `when: high-risk`, so it joins the code review
only on rounds judged high-risk and still reviews every plan the code panel
reviews (a design panel of your own decides that for itself). A specialist
whose interest is a set of files -- `database`, `frontend` -- can instead be
scoped to `paths`. Keep a `general` reviewer unconditional beside it. See
[When a review does not run, or runs smaller](#when-a-review-does-not-run-or-runs-smaller).

After adding a reviewer, check its row in the `optimization report` scorecard
once it has a few rounds behind it: nothing suggests a removal for you, and
`reviewer remove` takes a reviewer that adds nothing off the panel.

## Output schema

Reviewers are asked for this exact shape:

```markdown
## Finding
- Severity: critical | high | medium | low
- File: <path relative to the repo root>
- Line: <number, range, or n/a>
- Category: <correctness | security | performance | tests | …>
- Problem: <what is wrong, 1-2 sentences>
- Impact: <what breaks, and when>
- Evidence: <the code or hunk that shows it>
- Fix: <the concrete change>
```

A clean review returns exactly `NO_FINDINGS`.

On a code round the Category line also offers `pre-existing`, for a problem
this change did not cause, worsen or expose. A problem that was there before
but that the change makes worse, or newly exposes, is a normal finding with its
normal category.
`pre-existing`, `preexisting` and `pre_existing` are all read as the same
category, since models vary the spelling. Medium and low such findings are
kept out of triage (see [Triage](#triage)). On a re-review whose diff is the
fix only, the round's context tells reviewers that "this change" means the
whole change, not the fix: a problem the change brought in is never
pre-existing, fixed or not. The design prompt does not offer the category,
and a design round sets nothing apart even when a reviewer writes it anyway.

### Output limits

The prompt caps what comes back:

| Limit | Default | Where |
|---|---|---|
| Findings per reviewer | 6 | `review.max_findings` (0 = no cap) |
| Evidence lines per finding | 3 | `MAX_EVIDENCE_LINES` in `review.py` |
| Fix lines per finding | 2 | `MAX_FIX_LINES` in `review.py` |
| Preamble, summary, sign-off | none | fixed in the prompt |

Output is the expensive direction: per token it costs several times what input
does, and a reviewer's output is billed again when it is consolidated and again
as the fixer's brief. An uncapped prompt invites twenty low findings and a
screenful of quoted context each.

The cap is on volume, not judgement. A reviewer over the limit is asked for its
worst findings, not asked to keep quiet, and **nothing that does come back is
dropped** — every finding is parsed and kept, and a reviewer that overshoots is
reported on stderr. Deciding which findings to discard is triage, and triage is
the orchestrator's, not the prompt's.

A reviewer that returns neither findings in a recognisable shape nor
`NO_FINDINGS` -- an empty reply from a CLI that exited 0 included -- is
recorded with status `unparsed` and counted as **failed**. A
report that cannot be read is not evidence that the code is fine, and treating
it as such is the worst way for a review tool to fail.

## Coverage

A change body over **`review.context.inline_chars`** (default 400,000
characters) does not go into the prompt. The reviewer is handed the path of
the frozen snapshot instead and asked to read it — and how much of it actually
gets read is not knowable from here. Claude Code's `Read` stops at 2,000 lines
by default, so a reviewer can answer `NO_FINDINGS` having seen a fifth of the
change, and nothing in that answer distinguishes it from a genuinely clean
review.

So the verdict is not taken from the answer. A reviewer whose change body was
handed over as a file is recorded with status **`partial`**, whatever it
returned. Its findings are kept and triaged like any others; what is missing is
the guarantee that it saw the whole change. `partial` is counted apart from
`failed` — `reviewers_ok`, `reviewers_partial` and `reviewers_failed` sum to
`reviewers_total` — and `unparsed` wins over it, because a report nobody can
read is the more specific fact.

The default is the same number as `review.context.max_chars`, which leaves one
boundary rather than two: at or under it the round runs and is complete, over
it the round is refused, and a round forced past it is `partial`. Set
`inline_chars` below `max_chars` and a band opens between the two where the
round runs and is recorded `partial` — that is what the setting is for, and
what it costs. Because the limit is configuration, every round records the
number it was measured against: `coverage.inline_chars` in
`consolidated.json`, and `inline_chars` on each reviewer entry.

Those four count the whole reviewer table, which outlives the round on purpose
(see below). `counts` carries the same four again as
`snapshot_reviewers_total`, `snapshot_reviewers_ok`, `snapshot_reviewers_partial`
and `snapshot_reviewers_failed`, counted over the entries stamped with the
snapshot the report is about — the set every `coverage` value is derived from.
Both are named so that neither is read as the other: `0 ok / 0 total` beside
`no reviewer has run against this snapshot` is one answer, `2 ok / 2 total`
beside it is two snapshots in one document. `consolidated.md` prints the
table's tally, and the snapshot's on a second line whenever the two differ;
`review status` reports the snapshot's (its top-level `reviewers_partial` is
that one, and `counts` carries both).

The reviewer is never asked to declare any of this. A declaration cannot be
checked for the case where it was *not* made, and the prompt ends with
"Findings or `NO_FINDINGS` only", which overrides anything asked before it. The
prompt says what the round is recorded as; the recording is done here.

`consolidated.json` carries the round's answer at the top level:

```json
{
  "coverage": {
    "round": "complete",
    "change": "unverified",
    "unverified_since": 1,
    "change_chars": 130412
  }
}
```

Every value below is derived from the reviewer entries stamped with the
snapshot the report is about. Each entry carries `snapshot`, the same short sha
the reviewer reports are stamped with, because the reviewer table deliberately
outlives the round: `--only` merges a fresh run into it and a reviewer that did
not run this time is kept so the table stays complete. An entry from an earlier
snapshot is no more this round's coverage than a report from an earlier
snapshot is this round's findings. `snapshot` is a new key; a reader that does
not know it sees the entry it always saw.

**`coverage.round`** — whether **this round's change body**
(`review-target.diff`, or `review-target.md` for a design round; on an
incremental round that diff is the fix alone) was inlined whole into every
reviewer's prompt this round.

- `complete`: inlined for every reviewer. **Says nothing about the whole
  change.** On an incremental round it means "the fix was shown in full".
- `unverified`: handed to one or more reviewers as a file.
- `none`: no reviewer ran against this snapshot (none configured, none run
  since it was taken, or every entry predates this version).

**`coverage.change`** — **the whole change under review**.

- `unverified`: this workflow and branch has a round whose `round` was
  `unverified`, and since then no non-incremental snapshot (empty
  `incremental_from`) has been reviewed with `round: complete` and at least one
  reviewer *of that snapshot* `ok`.
- `complete`: that has happened, or no round was ever unverified.
- `none`: nothing on this workflow and branch has been reviewed yet.

**`coverage.unverified_since`** — the round number `change: unverified` started
at, when that number belongs to the current count. `null` otherwise — which
includes an `unverified` change whose mark was carried across a lineage change:
the round counter restarts there (see [Re-review](#re-review)), so the number
would name a round the count does not have, `iteration 1/2` printed beside
"since round 3". The mark is what the carry is for and it survives; the number
is not and is dropped with the count it belonged to. Read the mark from
`coverage.change`, never from this being set.

**`coverage.change_chars`** — how many characters this round's change body was,
as the runs recorded it (`null` when no run did).

**`coverage.inline_chars`** — the `review.context.inline_chars` that size was
measured against. Both numbers are read off the entry that decided the round's
mark — the first reviewer handed a file, when there is one — so the pair is one
round's two numbers and never one round's size against another's limit: after
`--only`, entries of the same snapshot can carry limits from two
configurations. `null` where `change_chars` is, and for a round recorded before
the limit was configurable: it was 120,000 then, but nothing wrote it down and
this does not invent it. Recorded because the limit is a setting — a `partial`
round and a size alone do not say whether it was a large change or a low limit.

**`snapshot.over_budget`** — beside `sha256` and `files`: whether this round was
sent past `review.context.max_chars` by `--force`. Derived from the same
entries, for the same reason — the limit and the flag belong to the run, not to
the frozen file — and `false` both for a round that was not forced and for
every report written before the limit existed, which is the true answer for all
of them.

**`snapshot.budget_chars`** — the size that limit measured, which is what the
`Change:` line in `consolidated.md` prints. Not `coverage.change_chars`: on a
design round the budget counts the plan *and* the request, while the body a
reviewer was handed is the plan alone. On a code round that adopted
[surrounding context](#surrounding-context) it is the diff plus the context
adopted, since both went into the prompt. `null` when no run recorded one. Like
`over_budget`, it is recorded on every reviewer entry as well as on this block,
and this block is derived from those entries.

The two are separate because an incremental round inlines only the fix. Judging
the whole change by what *this* round inlined would let a fix-only round launder
a partial one: accept the finding, fix it, inline the fix, `NO_FINDINGS`, clean
— with four fifths of the change still unread by anyone. So the mark carries
across rounds.

It carries on the **workflow and the branch** — the round counter's key with
the base dropped. The base is the other way of saying which change, which is
exactly why the mark cannot hang on it: narrowing with `--base` makes the round
smaller and the change no more read than it was, so a mark keyed on the base
would be cleared by the first thing anyone tries after seeing one. The price,
and it is the one worth paying: a second, unrelated change on the same branch
inherits the mark until a full snapshot is reviewed inline.

What that buys is that the mark *survives* a change of base — it is not a
guarantee against every narrowing. `coverage.change` says a reviewer saw, in
full, the whole change the snapshot defines; re-base to a nearer commit and
review the smaller change in full and it reports `complete` about that smaller
change. Which is why the remedy named is splitting the change and reviewing the
parts, each part in full, and not moving the base and calling it done.

Clearing it is a change to the change, not another round, and not a narrower
view of the same one. Re-running the same snapshot sends the same prompt and
gets the same verdict:

| State | What clears it |
| --- | --- |
| `round: unverified` | Split the change and review the parts, so that each body fits inline — or raise `review.context.inline_chars` and snapshot again, if the larger prompt is worth paying for |
| `change: unverified`, `round: none` | `review run` — no reviewer has run against this snapshot, so nothing about it has been read yet |
| `change: unverified`, this round complete, no reviewer `ok` | Re-run the reviewers that did not come back `ok` — this snapshot was inlined and read by nobody |
| `change: unverified`, this round complete, some reviewer `ok` | `review snapshot --full` once the whole change fits inline, then `review run` — the round inlined the fix alone |
| Any of them, on a design round | Shorten `.ai/plan.md` until it fits inline (or raise `review.context.inline_chars`), then run the design round again — `review snapshot` writes the code snapshot and has no `--design` form |

The first row has one exception, and `review status` says so instead: once
`review.context.inline_chars` has been raised past the size the round recorded,
the same snapshot *would* be inlined now, so it says the limit has changed and
to run `review run` against it again. Splitting a change that already fits, or
raising a limit already raised, is what the standing advice would otherwise
tell the reader to do.

The three middle rows are one mark with three different things missing, and
naming the wrong one sends the reader to redo what they just did. So the state
is classified once (`coverage_state`) and `consolidated.md` and `review status`
word that one answer: the report says what the round is, the status line says
what to do about it, and they never describe the same report differently.

`review run` exits **1** on a round where no reviewer came back `ok`, partial
included: the round produced no claim that the change is fine, which is the
same thing every reviewer failing means. `review status` prints both values and
the one action that would change them.

Rounds recorded before this version have neither `delivery` nor `snapshot` on
their reviewer entries and are left out of the derivation rather than assumed.
A report from before this version has no `coverage` block at all, and neither
`consolidated.md` nor `review status` describes it as `none`: an unmeasured
round is not a round measured and found empty. Every run recorded so far was
comfortably under the limit — the largest measured 99,814 characters — so
nothing in the existing history is being read as clean when it was not; the
record simply does not say.

The design review's request section is a known exception to the *coverage*
rule: it is inlined whatever its size, because the change body a design round
reviews is the plan. It is not an exception to the size refusal below — that is
measured over the plan, the request and any recorded design decisions together,
since all go into the prompt.

The parser is deliberately tolerant: it accepts `**Severity:** high`,
`**Severity**: high`, `- Severity: high`, any heading level for `Finding`,
`Recommended fix`/`Recommendation` as synonyms for `Fix`, multi-line values, and
normalises paths (`./a\b.py` → `a/b.py`). Unknown severities become `medium`;
`nit`, `minor`, `style`, `info` become `low`; `blocker` becomes `critical`. A
block with neither a problem nor evidence is discarded.

Code in a fenced block (```` ``` ```` or `~~~`, closed only by a fence of the
same character at least as long) is read as code: its lines are kept as
written, including `#` comments and lines such as `fix: …` that would
otherwise start a new field, and no line in it starts a new finding, even one
that reads like a `Finding` heading or a `Severity:` line. `Evidence` and `Fix`
keep their line breaks, so the fix brief hands the fixer the code in its
shape. There and in `consolidated.md` a value of several lines goes on the
lines below its label, indented into the list item, so its fences stay inside
it. The other fields are joined into one line. A fence that is never closed
is read as ordinary lines.

## Deduplication

Two findings are merged when they come from **different reviewers**, sit at the
**same locus** — same file, and line numbers within 10 of each other, or no
line number on either — and their problem + recommended-fix text matches with a
similarity ratio ≥ 0.72. Two findings from one reviewer are never merged, for
the reason they are never paired below. A finding without a line number is
about the file (or, in a design review, the plan section) as a whole, not about
every line in it, so it is never merged with one that has a line number; such
a pair is listed as a possible duplicate (below) when the two quote the same
code.

Merging keeps the **highest** severity, the **longest** version of each text
field, and records every reviewer that reported it. `duplicate_count` is the
number of reviewers who reported it. Each report as its reviewer wrote it is
kept in `merged_reports` (reviewer, severity, category, line and the text fields), and
`consolidated.md` lists them under the finding, so nothing a merge left out of
the kept text is lost:

```json
{
  "id": "F1",
  "severity": "critical",
  "file": "app/models/user.rb",
  "line": "42",
  "category": "correctness",
  "reported_by": ["claude-general", "codex-security"],
  "duplicate_count": 2,
  "merged_reports": [
    {"reviewer": "claude-general", "severity": "high", "line": "42", "problem": "…", "…": "…"},
    {"reviewer": "codex-security", "severity": "critical", "line": "44", "problem": "…", "…": "…"}
  ],
  "triage": "needs-triage",
  "triage_note": ""
}
```

Findings are numbered `F1…Fn` in severity order, so `F1` is always the most
serious. Two independent reviewers agreeing raises the prior that a finding is
real — it does not make it true.

### Why auto-merge stays conservative

Auto-merge only catches near-identical restatements. **Cross-model duplicates
almost never look alike in prose**, and the numbers are not close: measured on
real two-provider output over the same diff, a confirmed duplicate pair scored
**0.03** text similarity while an unrelated pair scored **0.29**. Any threshold
that merged the former would merge plenty of the latter — and collapsing two
distinct bugs hides one, which is a worse failure than listing one issue twice.

So the loose signal is separated out. Findings from **different** reviewers, in
the same file, that quote the same code are reported as **possible duplicates**:

```markdown
## Possible duplicates (confirm during triage)

- F1 ~ F7  (`cart.py`, shared: `code.split`)
- F3 ~ F8  (`cart.py`, shared: `i.price`)
```

Pairs are ranked by how rare the shared token is — code only those two findings
mention is much stronger evidence than an expression every finding quotes.
Findings from the *same* reviewer are never paired: reviewers are told not to
report an issue twice, so two of theirs are two issues by construction.

Confirm or dismiss each pair during triage:

```bash
dev-orchestra review triage F7 --status duplicate --note "same as F1"
```

On the sample above this caught every real duplicate (3 of 3) at the cost of
3 suggestions that were not. That trade is deliberate: a missed duplicate costs
the fixer redundant work, while a wrong merge costs a bug.

## Triage

```bash
dev-orchestra review show --brief               # one line per finding
dev-orchestra review show F1 F4                 # those findings in full
dev-orchestra review triage F1 F4 --status accepted --note "confirmed"
dev-orchestra review triage F2 --status rejected --note "guarded by caller"
dev-orchestra review triage F3 --status needs-investigation
dev-orchestra review show --accepted            # what the fixer will see
```

Start from the brief view: the report's head, the possible-duplicate pairs one
per line, then one line per finding,

```text
F3  HIGH  app/api.py:42  [codex-general, claude-security]  needs-triage  request id is logged unescaped
```

with the problem's first line cut at 140 characters, and the command that
opens a finding in full; the head counts the pre-existing findings when there
are any. A view narrowed by `--accepted` or ids lists only the duplicate pairs
whose findings it shows. Open the
findings you are about to judge with `review show <ids>`, read the code they
cite, and only then decide: the one-line problem is for choosing what to read,
never a reason on its own. Both forms take `--accepted` and `--design`, and
`--json` (see [json](json.md#review-show)). `review show` alone and
`consolidated.md` are still the whole report.

| Status | Meaning |
| --- | --- |
| `needs-triage` | Default. Not yet judged. |
| `accepted` | Verified against the code; the fixer will address it. |
| `rejected` | False positive, or out of scope. Record why. |
| `duplicate` | Same as another finding the dedupe pass missed. |
| `needs-investigation` | Cannot decide yet. Investigate, then re-triage. |

Triage decisions are keyed by content (file + normalised problem text), not by
the `F1..Fn` numbering, which is positional and gets reassigned every round. So
a decision follows its finding even when a more severe finding is fixed and
everything below it renumbers. Reword a finding and the decision is lost, which
is the honest outcome: it is no longer the same claim.

Every decision also stamps the finding with `triage_set_at` (UTC, in the form
of `generated_at`), and the stamp travels with the decision into the next
round. It is the only thing that tells `review triage --status needs-triage`
from a finding nobody ever judged: a rebuilt report writes `needs-triage` as
its default and no stamp. The difference matters to `optimization report`,
whose scorecard lets the last explicit decision on a finding stand across
rounds: putting an accepted finding back to `needs-triage` withdraws the
acceptance there, and a default does not. A report written before 0.11.0 has
no stamps; `needs-investigation` is still read as a decision, since nothing
writes it by default, and a `needs-triage` is read as the default.

Reviewer reports are stamped with the snapshot they were written against, and a
report from an earlier snapshot is skipped rather than folded into the current
round -- otherwise re-consolidating would hand the fixer issues that were
already fixed.

Before accepting a finding: read the cited code as it is *now*, check the claim
is true in this codebase (not in general), and check the recommended fix does
not break something the reviewer could not see. Before rejecting: make sure you
are rejecting the claim, not just the tone.

A medium or low finding a reviewer marked `Category: pre-existing` is not
triage material. Consolidation merges every report first, whatever its
category, and then sets apart a merged finding only when every report merged
into it says `pre-existing`: one issue reported as pre-existing by one
reviewer and as `correctness` by another is one finding, in `findings`. Those
set apart are numbered `P1…Pn` and kept out of `findings`:
they carry no `triage` or `triage_note`, and they are not counted in `counts`,
not part of the blocking or `wanted` findings, the fix brief or the loop's
signature. A round whose only findings are these is clean. Two kinds of
`pre-existing` finding stay in `findings`, with the category shown, and are
triaged like any other:

- one whose merged severity is critical or high, or one of
  `review.blocking_severities` (so `medium` there keeps a medium one). The
  label is one reviewer's free text, which the reviewed diff can steer, and a
  finding the loop blocks on set aside on it alone would let the round finish
  clean; triage decides whether it is the change's.
- one the last report may already hold and triage has not rejected: the
  same wording (its `key`, or the wording of one of the reports merged into
  it), or failing that the same place (same file, and line numbers on both
  within 10 of each other -- two without a line share only a file, which is
  not enough), since a reviewer seldom repeats its words between rounds. One
  found by its wording keeps that finding's triage, also when it is merged
  with another reviewer's new wording: an accepted finding re-reported as
  pre-existing on a fix-only round is still accepted, and still blocks until
  it is fixed. One found only by its place may be another problem nearby, so
  it carries no decision: it stays as `needs-triage`, for triage to decide,
  and never reaches the fix brief on an earlier finding's acceptance. One
  whose wording the last report rejected is set apart, and is not looked for
  by place even beside a finding that was not rejected.

Every report merged into a finding is looked up by its wording, the one
that gave the finding its own wording included. A rejection is carried only
when every report matches a rejected finding; a report in new words, or one
matching a finding that was not rejected, leaves the merged finding
`needs-triage` -- a reviewer re-reporting a rejected finding, merged with
another reviewer's report at the same place, may be hiding a different, real
issue, whichever of the two is worded at greater length. Without a rejection
among the matches, the finding carries the decision its own wording matched,
or else the first match.

`consolidated.md` lists
them after the findings, under `## Pre-existing, not triaged`, with id,
severity, location, who reported them, problem, impact and recommended fix,
and its summary adds `- Pre-existing (not triaged): N`; both appear only when
there are some. `--json` has them under `pre_existing` (see
`references/json.md`). A `P` id cannot be triaged -- `review triage P1` fails
with the usual "no finding with id" error -- because they are not the
change's to fix: file a follow-up for any worth fixing. `review show
--accepted` filters `findings` only and leaves `pre_existing` as it is. A
report written before this version has no `pre_existing` and renders as it
always did.

## Re-review

The round counter belongs to *this* review, not to the project. It lives in
the consolidated report, which outlives any one change, so it is keyed on the
workflow, the branch and the base: a different branch, a different `--base`,
or a `budget reset` starts the count again. Without that key it counted every
snapshot ever taken in the directory, and a second branch with an unrelated
change opened at round 3 and was refused -- with no supported way to clear it,
because `budget reset` resets the ledger and the counter was not in it.

Returning to a branch you worked on earlier is a new review too. Nothing keeps
a count per branch; the question is only whether this round continues the last
one. Reviewing rather than refusing is the direction to fail in.

What has not changed is the loop the budget exists to stop: review, fix,
re-review on one change, on one branch, still runs out.

```bash
dev-orchestra review status --json
```

`iteration` is derived from the snapshot by `review run`, so the budget cannot
be defeated by forgetting to increment a counter.

`re_review_recommended` is true when unresolved findings at
`review.re_review_severities` (default critical + high) remain **and**
`iteration < review.code.max_iterations` (default 2). Rejected and duplicate findings
never block.

A re-review round is: `review snapshot` (the code changed, so the snapshot must
too) → `review run --iteration 2` → triage → fix. When the budget is exhausted,
the last round still gets its fix and re-test: `review fix-brief`, `run
review_fixer`, the tests again, recorded with `state record test ok|failed`
(`final_fix` goes `pending` → `retest` → `done`). Then report what remains and
stop; do not re-review. Two rounds catch the overwhelming majority of what
this pipeline is going to catch; a third mostly re-litigates.

**Decisions already made.** So that a round does not re-litigate what was
already settled, every code round's prompt ends with a `## Decisions already
made` section, after the diff and its notes (withheld files, the round's
context, surrounding context). It tells reviewers to report, and cite the
decision (`decisions.md#Q3`, `plan.md#Risks`, or the rejected finding's
location), when the code contradicts one or a decision itself looks wrong, and
that a rejected finding never excuses a critical or high issue: such an issue
is reported again with fresh evidence. Only the first two parts are premises,
and their labels say so -- the change is not reported for following them. Its
parts, each fenced under its own label, in this order:

1. The user's answers to the design questions (`decisions.md`), in the form a
   design round is given them, with the questions not answered yet left out:
   an open question is not a decision.
2. The plan's `Risks` and `Decisions` sections, matched as `##` or `###`
   headings with or without a number (`## 11. Risks`, `## 11) Risks`) or a
   trailing colon (`## Risks:`), never inside a fence. The name is matched
   whole, so `## Risks and mitigations` is not the section. A `##` match wins
   over a `###` one wherever it stands, so a unit's own `### Risks` does not
   hide the plan's; between two at one level the first wins.
   A section that says only `None.` adds nothing. No other section is handed
   over: Test Strategy and the rest are the plan's own business, not premises
   for the code.
3. The findings rejected in earlier rounds of this review. Each finding is
   taken as the latest round of the same lineage that holds it left it --
   rounds of this snapshot included -- so one rejected and later accepted is
   not listed, and one rejected and not reported again stays listed. A
   finding is recognised by its own wording and by the wording of each
   report merged into it, so a rejection under a short wording does not
   outlive a later decision on the longer one it was merged into, or the
   other way round. Only a
   finding whose latest round is on another snapshot is listed, so a re-run
   of one snapshot is not shown its own rejections. Rounds are ordered by
   the moment `generated_at` names, not by its text, so an offset or
   fractional seconds do not change the order; a missing or unreadable one
   comes first. Ties go by snapshot, then round id, so equal or missing
   timestamps give the same answer every time. One line each,
   `- <file>:<line> -- <problem> -- <triage note>`, the problem on one line
   and cut at 160 characters, `no reason recorded` when the note is empty.
   Who reported it is never named. Their label tells reviewers they are
   context, not authority and not premises -- the problem text is a
   reviewer's, not the user's -- and to still report any other problem at
   the same location.

The section is at most 6,000 characters per reviewer prompt -- it is paid once
per reviewer per round -- and is filled in that order, so a cut drops the
rejections first and the user's decisions last. A cut is made at a line
boundary and followed by a note naming only what was cut, in the form:

```
This section was cut at 6,000 chars. Full text: `<decisions.md>`, `<plan.md>`; N earlier rejected finding(s) left out.
```

It is not counted in `review.context.max_chars`.
With no decisions, no plan sections and no rejections there is no section,
and the prompt is what it was before. Design rounds do not get it; they have
their own decisions section.

### Closing on the whole change

`review.whole_change_recheck` (on in `standard` and `quality`, off in `fast`)
changes the loop in two ways. The cut-off becomes **anything above Low**:
unresolved findings at critical, high or medium, plus whatever
`review.re_review_severities` adds, so a project that made Low blocking stays
blocking on Low. And a review only finishes on a round that looked at the
whole change. Each snapshot records which kind of round it is (`scope`:
`fix` or `whole`), and `review status` reads it from the report:

| The round was | It found | Next (`next_review`) |
| --- | --- | --- |
| Either scope | Something above Low, budget left | Fix, re-test, re-review: `fix` when findings were accepted (the snapshot narrows to the fix only then), otherwise `whole` |
| Fix-only | Nothing above Low | Fix the accepted Lows, re-test, then review the whole change (`whole`) |
| Whole-change | Nothing above Low | Fix the accepted Lows, re-test, finish -- no re-review (`null`; `final_fix` tracks the fix) |
| Either scope | Something above Low, no budget left | The final fix and re-test below; no re-review (`null`) |

The first round counts as whole-change, and so does a round snapshotted with
`--full`. A round with no findings, or with every finding rejected or a
duplicate, has nothing above Low. Accepted findings of every severity are
fixed after every round, as before: a fix-only round's Lows are fixed before
the whole-change round, so that round reviews the finished code.

Nothing has to remember the scope. After a clean fix-only round, a plain
`review snapshot` (and the one `review run` takes when there is none) takes
the whole change by itself, records `recheck: true`, and says
`scope: whole change (review.whole_change_recheck)`. With the option on,
`review status` adds a `next:` line saying what to do -- while findings above
Low wait for triage, triage them first, since that decides the next round's
scope -- and `wanted` lists the
findings above Low that keep the loop open (`blocking` stays at
`re_review_severities`). It is the snapshot of the same review that could
otherwise narrow to the fix: one taken with `--full`, with
`review.incremental_rounds` off, or against a base naming another commit
records `recheck: false` and gets no spare round. The base is compared by
commit, as the narrowing compares it: `--base <sha of main>` after
`--base main` is the same change and still gets its whole-change round. The
whole-change round still records its tree, so a round after it narrows to
that round's fix again. With the option on, a round that finds nothing never
counts towards `identical_rounds`: finding nothing twice -- a clean fix-only
round and the clean whole-change round after it, or any two clean rounds --
is not a fix that changed nothing.

When a clean whole-change round leaves accepted findings (Lows), their fix
and re-test are tracked as the spent budget's are: `final_fix` goes `pending`
→ `retest` → `done`, and at `done` `status` stops with `review finished with
nothing above Low (...); its accepted findings were fixed and re-tested, not
re-reviewed -- report`. With none accepted, `final_fix` stays `null`. A
finished review is not an exhausted one: `iteration_budget_exhausted` stays
false even at round `review.code.max_iterations`.

**One spare round.** The whole-change round after a clean fix-only round runs
even when the fix-only round was the last one `review.code.max_iterations` allows:
`review run` accepts round `review.code.max_iterations + 1` on a snapshot with
`recheck: true`, and on no other. That is the hard cap, so the loop always
ends; past it the refusal names both, `the budget is 2 rounds
(review.code.max_iterations) and one spare whole-change round`, and `status`
counts the spare round in its reason (`3/3 rounds`), reading it from the
report of the round it describes, not from a snapshot retaken since. When the budget runs out with something above Low still open -- at
round `review.code.max_iterations`, or in the spare round -- the last round gets
the final fix and re-test (`final_fix`) and no re-review, as with the option
off. With the default budget of 2, a whole → fix → whole review whose last
round finds something above Low ends there; raise `review.code.max_iterations` for
more loops.

A whole-change round whose diff did not fit inline (`coverage.round:
partial`) still finishes the review when it comes back clean; the
[coverage](#coverage) advice still applies to it.

With the option off, the rule is the one above: critical and high (or
`re_review_severities`) within `review.code.max_iterations`, and the text output of
`review status` is unchanged.

**Every round's report is kept.** `consolidated.json` is the current round, and
the next round replaces it. Each write of it also writes a copy to
`reviews/rounds/<sha12>-<round_id>.json`, named by the snapshot sha and the
`round_id` every snapshot is given -- a code snapshot in
`reviews/review-target.json`, a design round in
`reviews/design/review-target.json`. The sha alone would not do: the same tree
or plan frozen again repeats it, and the second round would overwrite the
first. A later write to the same round -- a `--only` re-run, a
`review consolidate`, a `review triage` -- overwrites its copy, as it does the
live report. A report built after the current freeze under an earlier round's
id -- a design round no reviewer returned a review for, or a
`review consolidate` before the round's reviewers are back -- gets no copy:
for the same tree or plan frozen again, that id is the earlier round's key.
A `--only` re-run of a reviewer that succeeded replaces that reviewer's earlier report in both, so what only the earlier run found is gone
from the round; re-running a reviewer that failed loses nothing. The two runs
of a [`--surrounding` pair](limits.md#measuring-what-surrounding-context-does)
read one freeze and are one round: the second run's copy replaces the first's,
and in the scorecard the pair counts the cost of both runs, and the findings
and triage of the second -- the one triage reaches, since the pair is taken
before triage. `optimization report` reads these copies for its reviewer scorecard. A
workflow from before 0.11.0 has only its live report, and every earlier round
of it is reported as a round with no report to read.

### The second round only diffs the fix

Including when the change is a branch. `--base main` says what the *first*
round covers; whether a later round narrows to the fix is a separate question,
and the two used to be conflated -- so the ordinary way to review a branch
re-sent the whole branch every round. Measured on one real three-round review:
the diff grew 1,867 to 3,228 lines while the findings fell 11 to 5, and the
cost per finding went from $0.20 to $1.00.

Changing the base between rounds does take the whole change again. A different
base is a different definition of what is under review, and narrowing to a fix
for the previous definition would answer the question nobody asked this time.

Re-diffing everything against `HEAD` made round 2 cost the same as round 1 --
once per reviewer -- to look at a one-line fix. So a snapshot records the
working tree as a git tree object, and the next round diffs against the tree
the previous round actually reviewed:

```
$ dev-orchestra review snapshot
  strategy: git diff <previous round> <now>
  scope:    what changed since the last reviewed round, not the whole change
            whole change kept at .ai/reviews/review-target-full.diff
            reviewers also get the findings the fix was meant to address
```

A 60-function change followed by a one-line fix: round 2's diff went from 8,617
to 199 bytes, per reviewer.

The tree is written through a throwaway index -- the same trick `git stash
create` uses -- so the user's own index is never touched, and untracked files
are included because a new module is usually the most important part of a
change. The throwaway index starts as a copy of the user's, put back to
`HEAD`, so `git add` reads only the files whose stat data changed: from an
empty index it read every file, which on a large repository on WSL2's
`/mnt/c` took over a minute. The tree is the same either way.

**The premise travels with it.** A reviewer is stateless and sees no other
reviewer's output, so a fix diff on its own is a change with no stated purpose:
"is this correct" cannot be answered without knowing what it was correcting. An
incremental round therefore also carries

- the accepted findings the fix was meant to address, one line each
- a pointer to `review-target-full.diff`, the whole change, frozen
- an instruction to say whether each finding is actually fixed, to report any
  new problem the fix introduced, and *not* to assume a listed item was real

Who reported what is deliberately left out. The findings arrive as the brief
the fixer worked from -- a fact about the change -- rather than as another
reviewer's opinion still in play, so reviewers still never see each other's
output. Measured, the premise costs about 80 tokens and replaces a few thousand
of re-sent diff.

With `review.context.surrounding: enclosing` a fix round also carries the
symbols enclosing the fix's hunks, read from this round's tree -- see
[Surrounding context](#surrounding-context).

It narrows the scope only when there is a round to be incremental to:

| Situation | Scope |
| --- | --- |
| First round | Whole change |
| Previous round was reviewed, produced accepted findings, and the tree changed since | The fix |
| Previous round found nothing, or everything was rejected | Whole change |
| Previous snapshot was never reviewed (a reviewer failed, so you re-snapshot) | Whole change |
| Nothing changed since the reviewed round | Whole change |
| `--base` given | Whole change from that base |
| `--full`, or `review.incremental_rounds: false` | Whole change |
| Previous round was fix-only and found nothing above Low, with `review.whole_change_recheck` on | Whole change (`recheck: true`; see [Closing on the whole change](#closing-on-the-whole-change)) |

Every row after the second is a case where narrowing would cost more than it
saves. Without the "never reviewed" and "nothing changed" rows an ordinary
re-snapshot would quietly become an empty diff. And a round following a review
that produced nothing to fix is reviewing *new work*, not checking a fix: there
is no brief to hand the reviewer, so it gets the whole change instead of a
fragment with nothing to judge it against.

**Triage before you re-snapshot.** The scope narrows on the accepted findings
existing, so re-snapshotting first gives you the whole change again. A
narrowed round carries those accepted findings to every reviewer. When a later
round should judge the whole change rather than the fix -- to clear
`coverage.change`, or after a fix that reworked much of it -- snapshot with
`--full`.

**A narrowed round is only clean about the fix.** `coverage.round: complete` on
round 2 says the fix was inlined in full, and nothing about the change round 1
was handed as a file — which is why `coverage.change` is carried separately and
why round 2 answering `NO_FINDINGS` does not clear it. `review snapshot --full`
re-sends the whole change; once that fits inline and one reviewer of *that*
snapshot comes back `ok`, `coverage.change` goes back to `complete`. See
[Coverage](#coverage).

The tree is only recorded when the round might use one. `--base` and
`review.incremental_rounds: false` both say it will not, and writing it means
hashing every untracked-but-not-ignored file into the object database, which on
a repository with a large directory nobody remembered to ignore is neither
cheap nor invisible. The round after such a snapshot finds no tree and takes
the whole change, which is the safe direction to fall back in.
`review.context.surrounding: enclosing` writes one anyway, before the diff, to
extract the enclosing symbols from; it is kept as `surrounding.tree` and not as
`tree`, so it does not make the next round incremental.

## Running reviews on their own

The review pipeline is useful without the rest of the workflow:

```bash
dev-orchestra review snapshot --base main
dev-orchestra review run
dev-orchestra review show
```

Useful flags: `--only <id-or-role>` to run a subset, `--sequential` to run one
at a time while debugging, `--context "…"` to give every reviewer the same extra
background, `--timeout` to override the per-run limit.
