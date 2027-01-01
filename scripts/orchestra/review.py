"""Independent multi-model review: snapshot, fan-out, parse, consolidate, triage.

Design rules enforced here:

* every reviewer sees the *same frozen snapshot*, taken before any reviewer runs
* reviewers never see each other's output -- no cross-contamination
* reviewers run read-only; a reviewer that edits files is a configuration bug
* one reviewer failing does not fail the batch

The same fan-out reviews a plan before implementation (``design_digest``, then
``write_design_snapshot``), under those same rules and with its own artifacts
and round counter.

Deduplication is deliberately split in two. Auto-merge only collapses findings
whose wording is near-identical, because collapsing two distinct bugs hides one.
Cross-model duplicates almost never look alike in prose -- measured on real
two-provider output, a confirmed duplicate pair scored 0.03 text similarity
while an unrelated pair scored 0.29 -- so they are surfaced as *candidates*,
matched on the code they quote, for the orchestrator to confirm during triage.
"""

from __future__ import annotations

from .plan_text import FENCE_RE
from .review_common import (
    DEFAULT_EXCLUDE,
    DEFAULT_MAX_FINDINGS,
    MAX_EVIDENCE_LINES,
    MAX_FIX_LINES,
    REVIEW_PROMPT_TEMPLATE,
    ROLE_GUIDANCE,
    TRIAGE_STATUSES,
    accepted_findings,
    withholds,
)
from .review_consolidation import (
    NO_FINDINGS_SIGNATURE,
    are_duplicates,
    build_consolidation,
    consolidate_findings,
    duplicate_candidates,
    finding_key,
    findings_signature,
    next_iteration,
    read_reports,
    recorded_rounds,
    report_snapshot,
    review_lineage,
    round_key,
    save_consolidation,
    set_triage,
    summarise_runs,
    unresolved_blocking,
    update_consolidation,
)
from .review_coverage import coverage_state
from .review_fanout import (
    BuiltPrompt,
    FanoutOptions,
    ReviewerRun,
    build_design_review_prompt,
    build_review_prompt,
    default_inline_chars,
    delivery_of,
    over_budget_note,
    over_context,
    prompt_delivery,
    render_limits,
    run_reviews,
    snapshot_chars,
)
from .review_parsing import (
    parse_findings,
    unparsed_report_warning,
)
from .review_plan import (
    PlanToken,
    added_in_revision,
    plan_tokens,
)
from .review_render import render_consolidation
from .review_round_context import (
    carried_findings,
    render_round_context,
)
from .review_snapshot import (
    ReviewError,
    ScopeRequest,
    create_snapshot,
    current_snapshot_stamp,
    design_digest,
    nothing_shown_note,
    render_withheld,
    same_base,
    snapshot_stamp,
    write_design_snapshot,
)
