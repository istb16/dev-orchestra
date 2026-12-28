# Redundant design and implementation: the trial and the decision

T9 (#469), 2026-12-28. **Decision: 2.0 makes one design and one implementation. Redundancy is not built, and not widened.**

## What was tried

Four replays of past tasks of this repository. Codex was given the same request and the same base commit as the claude architect or implementer had been, in an isolated copy. Design: T6, T7 and T8, against the first plan claude had written. Implementation: the third PR of T8, one run, against the first version of its code.

| Replay | Chosen | Why | Cost or time of the original | Codex (reports no price) | Comparing and reviewing the Codex version |
| --- | --- | --- | --- | --- | --- |
| Design of T6 | claude | smaller; the other added mechanisms nobody asked for | $5.72 | 605 s | $0.35 + $5.62 |
| Design of T7 | claude | smaller; answers concrete obstacles in the code | $4.57 | 312 s | $0.34 + $5.69 |
| Design of T8 | claude | smaller; keeps what the user had decided | $4.55 | 295 s | $0.34 + $5.38 |
| Implementation of T8, PR 3 | claude | tests: 701 passed, against 1 failure and 4 errors in 705 | $12.08, 834 s | 1,111 s | $4.82 |

A comparator (a claude model with no tools, the order of the plans alternated) chose between the designs without seeing any review. Every Codex version then had the review panel the original had.

## What the second version gave

- **Design.** The comparator named 27 points only the losing plans had (listed below). The review of the chosen plan had not raised 19 of them, and its final version still lacked 11 of those. Checked against the code and the design, none of the 11 is a serious defect.
- **Design, the other way round.** Of the 68 accepted findings on the chosen plans' first review, the losing plan avoided 34. That is a count of what the review had already found. A model matched the two lists; not every match was checked by hand.
- **Implementation.** Of the 6 accepted findings on the original's first review, 5 hold for the second version too. Both followed one plan, and both had its gaps. No finding on the second version pointed at a defect of the original.
- **Tests found what six reviewers did not:** in the second version, the new `triage --confirm` always raised.

## Why it is not built

- The review finds what a second design would have avoided, and it runs anyway.
- A second implementation shares the plan, and so its gaps.
- A second implementer run costs $12 to $16 here, plus a review. All seats of a cast together may take $14 (70% of $20), so the second run would be the first thing cut.

## Limits of the trial

- Three designs and one implementation, all from this repository, and the original won each time.
- The comparator is of the same vendor as the winner.
- The findings on the Codex versions were counted, not triaged.
- The Codex sandbox could not run the tests, so that run had no chance to repair its failures.

Look again if plans start to be rejected because their approach is wrong, not because something is missing. None of the four was such a case.

## Points only the losing designs had

"Review" says whether the first review of the chosen plan had raised the point; "final" whether that plan's final version covers it. Severity is the comparator's.

| Task | Severity | Point | Review | Final |
| --- | --- | --- | --- | --- |
| T6 | high | the judge must be unable to read files, not only be given none | no | no |
| T6 | medium | a recast can race with a stage that is queued or launching | yes | partly |
| T6 | medium | new risk evidence should bring back a required seat removed by force | no | no |
| T6 | medium | fallback attempts recorded one by one, for the cost estimate | no | partly |
| T6 | medium | path rules run again on the whole change's real paths | yes | partly |
| T6 | low | a size limit on the judge's input | no | no |
| T6 | low | duplicate keys and trailing prose in an answer refused | no | partly |
| T6 | low | no acceptance rate below ten decided findings | no | no |
| T6 | low | a test that proposed redundancy is only recorded | yes | partly |
| T7 | high | no exemption for sibling refs in unsandboxed test runs | no | no |
| T7 | high | a peer registered during a run gains no exemption for it | yes | yes |
| T7 | medium | the exemption covers only the move of an existing branch | yes | yes |
| T7 | medium | an accepted follow-up reopens the task's merge evidence | no | no |
| T7 | medium | a refusal when the dependency search is capped or unreadable | no | yes |
| T7 | medium | fault injection at every write of an acceptance | yes | partly |
| T7 | medium | Windows and WSL at once detected and refused | no | partly |
| T7 | medium | `Done when` conditions checked at acceptance | no | no |
| T7 | low | a bare repository or missing main checkout refused | no | no |
| T7 | low | nested worktree roots refused | no | partly |
| T7 | low | a test that unpriced runs never look complete | no | partly |
| T8 | medium | the approval notice may arrive late from a background `drive` | no | yes |
| T8 | medium | the removed `design.require_approval` refused in a project file, and when null | no | no |
| T8 | medium | permission code has no fixed name in a user's repository | no | partly |
| T8 | medium | approving again bound to the exact result kept | no | no |
| T8 | low | more configuration and build files never delegable | yes | partly |
| T8 | low | the human's words never filled in from an option's text | yes | yes |
| T8 | low | a test that a design approval cannot clear a scope stop | no | no |
