"""What one run of a seat is expected to cost (T6 plan, 5). Pure over run dicts.

A price is the median of what the seat's own runs cost (:func:`medians`),
and the built-in table until there are :data:`MIN_SAMPLES` of them. A
provider whose runs carry no price (Codex) is charged the claude price of
the same stage and perspective, or its measured share of the opus one
(:data:`CODEX_SHARES`), marked as such: an unpriced run is never free. Stages
go by their run-log names (``pipeline.CAST_EVENTS``), as the runs and the
ledger name them.
"""

from __future__ import annotations

import statistics
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import ledger, pipeline
from . import workspace as ws

CLAUDE = "claude"
CODEX = "codex"

#: The claude families a display string may name, an alias (``opus``) or a full id (``claude-opus-…``).
CLAUDE_FAMILIES: Tuple[str, ...] = ("opus", "sonnet", "fable", "haiku")

#: The newest runs a median is taken over, and the fewest it is trusted with.
MAX_SAMPLES = 30
MIN_SAMPLES = 3

#: The most one run is believed to have cost. A record above it, below zero or
#: not finite is a damaged or forged one and is left out.
MAX_RUN_USD = 10000.0
#: The most runs one stage's ledger account is believed to hold.
MAX_ACCOUNT_RUNS = 100000

#: How an estimate was reached (a seat's ``est_basis``).
BASIS_MEDIAN = "median"
BASIS_STAGE_MEDIAN = "stage-median"
BASIS_TABLE = "table"
BASIS_CLAUDE = "claude-median"

#: In a :class:`Key`, any perspective or any family.
ANY = "*"

_QUESTIONS = pipeline.CAST_EVENTS["questions"]
_DESIGN = pipeline.CAST_EVENTS["design"]
_DESIGN_REVIEW = pipeline.CAST_EVENTS["design_review"]
_IMPLEMENT = pipeline.CAST_EVENTS["implement"]
_REVIEW = pipeline.CAST_EVENTS["review"]
_FIX = pipeline.CAST_EVENTS["fix"]
_FIX_CHECK = pipeline.CAST_EVENTS["fix_check"]

#: USD per run by (stage, perspective) and claude family, measured on this project's own runs.
#: Only the fable and sonnet prices of a seat that ran on them are listed; :data:`FACTORS` gives the rest.
TABLE: Mapping[Tuple[str, str], Mapping[str, float]] = {
    (_DESIGN, ""): {"opus": 1.11},
    (_QUESTIONS, ""): {"opus": 0.825},
    (_DESIGN_REVIEW, "correctness"): {"opus": 1.00},
    (_DESIGN_REVIEW, "architecture"): {"fable": 2.94},
    (_IMPLEMENT, ""): {"opus": 1.83, "sonnet": 0.74},
    (_REVIEW, "correctness"): {"opus": 1.04},
    (_REVIEW, "callers"): {"opus": 3.14},
    (_REVIEW, "tests"): {"sonnet": 0.67},
    (_REVIEW, "security"): {"sonnet": 0.29},
    (_REVIEW, "architecture"): {"fable": 1.74},
    (_REVIEW, "docs"): {"opus": 1.83},
    (_FIX, ""): {"opus": 2.42, "sonnet": 0.42},
}

#: The opus price of a reviewer seat with none of its own: a general reviewer's.
GENERAL: Mapping[str, float] = {_DESIGN_REVIEW: 1.00, _REVIEW: 0.64, _FIX_CHECK: 0.64}

#: A family's price as a share of the opus one, where the table has none (haiku's is assumed).
FACTORS: Mapping[str, float] = {"haiku": 0.2, "sonnet": 0.4, "fable": 2.3}

#: A Codex seat's price as a share of the opus one, by configured family and effort: measured in code
#: review, on the same diffs (#506), so charged in the reviewer stages only. ``sol`` at low was not measured
#: and is charged as at medium. The configured family decides, though a CLI that lists no such model runs
#: another: resolving it would start one.
CODEX_SHARES: Mapping[Tuple[str, str], float] = {
    ("sol", "low"): 0.21,
    ("sol", "medium"): 0.21,
    ("sol", "high"): 0.35,
    ("astra", "low"): 0.37,
    ("astra", "medium"): 0.58,
}

#: A run of a stage that seats nobody in the cast: the casting judge's, the approver's (assumed).
OTHER_RUN_USD = 0.10


class Key(NamedTuple):
    """What runs share a price: ``family`` is one function (:func:`key_of`), so effort can join it."""

    stage: str
    perspective: str
    provider: str
    family: str


class Estimate(NamedTuple):
    usd: float
    basis: str


class Spent(NamedTuple):
    usd: float
    #: How many of the runs in ``usd`` carried no price and are charged an estimate.
    estimated_runs: int


def cents(usd: float) -> float:
    """``usd`` to the cent, half up: what a cast shows is what its total adds."""
    exact = Decimal(str(round(usd, 6)))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def family_of(provider: str, model: Any) -> str:
    """The family of a model display string or a seat's ``model``; "" when it names none."""
    if isinstance(model, Mapping):
        model = model.get("family") or model.get("id")
    text = str(model or "").strip().lower()
    if provider != CLAUDE:
        return text
    return next((name for name in CLAUDE_FAMILIES if name in text), "")


def key_of(stage: str, perspective: Optional[str], provider: Any, model: Any) -> Key:
    """The price key of a run or a seat; ``stage`` is the run-log name."""
    name = str(provider or "")
    return Key(stage, perspective or "", name, family_of(name, model))


def medians(runs: Iterable[Mapping[str, Any]]) -> Dict[Key, float]:
    """The median price per key with enough samples, over ``run_log.runs_of``'s dicts.

    Each run also counts for its stage over any perspective, and over any
    family. Failed, unpriced and implausible runs are left out.
    """
    priced = [
        run
        for run in runs
        if run.get("status") != "failed" and _believable(run.get("cost_usd")) and run["cost_usd"] > 0
    ]
    priced.sort(key=lambda run: str(run.get("at") or ""), reverse=True)
    samples: Dict[Key, List[float]] = {}
    for run in priced:
        key = key_of(str(run.get("stage")), run.get("perspective"), run.get("provider"), run.get("model"))
        for shared in {
            key,
            key._replace(perspective=ANY),
            key._replace(family=ANY),
            key._replace(perspective=ANY, family=ANY),
        }:
            found = samples.setdefault(shared, [])
            if len(found) < MAX_SAMPLES:
                found.append(float(run["cost_usd"]))
    return {key: statistics.median(found) for key, found in samples.items() if len(found) >= MIN_SAMPLES}


def _believable(usd: Any, runs: int = 1) -> bool:
    """Whether ``usd`` can be what ``runs`` runs cost."""
    return ws.is_number(usd) and 0 <= usd <= MAX_RUN_USD * runs


def table_price(stage: str, perspective: str, family: str) -> float:
    """The built-in price of a claude run; a family with no factor is charged as opus.

    A stage with no opus price is charged :data:`OTHER_RUN_USD` whatever the
    family: that price is already a light run's.
    """
    own = TABLE.get((stage, perspective), {})
    if family in own:
        return own[family]
    opus = own.get("opus", GENERAL.get(stage))
    return OTHER_RUN_USD if opus is None else opus * FACTORS.get(family, 1.0)


def estimate(
    stage: str, perspective: Optional[str], provider: Any, model: Any, known: Mapping[Key, float]
) -> Estimate:
    """What one run is expected to cost, to the cent; ``known`` is :func:`medians`'.

    A Codex reviewer with no median of its own is charged its share of the
    opus price (:data:`CODEX_SHARES`); one with no share, and every other
    Codex seat, the claude price.
    The efforts of a Claude seat are not told apart: a family has one price.
    """
    key = key_of(stage, perspective, provider, model)
    if key in known:
        return Estimate(cents(known[key]), BASIS_MEDIAN)
    over_stage = key._replace(perspective=ANY)
    if over_stage in known:
        return Estimate(cents(known[over_stage]), BASIS_STAGE_MEDIAN)
    if key.provider == CLAUDE:
        return Estimate(cents(table_price(stage, key.perspective, key.family)), BASIS_TABLE)
    effort = model.get("effort") if isinstance(model, Mapping) else None
    share = CODEX_SHARES.get((key.family, str(effort))) if key.provider == CODEX else None
    if share is not None and stage in GENERAL:
        return Estimate(cents(share * _opus_price(stage, key.perspective, known)), BASIS_CLAUDE)
    return Estimate(cents(_claude_price(stage, key.perspective, known)), BASIS_CLAUDE)


def _opus_price(stage: str, perspective: str, known: Mapping[Key, float]) -> float:
    """The opus median of a stage and perspective, else of the stage, else the table's opus price."""
    for wanted in (perspective, ANY):
        found = known.get(Key(stage, wanted, CLAUDE, "opus"))
        if found is not None:
            return found
    return table_price(stage, perspective, "opus")


def _claude_price(stage: str, perspective: str, known: Mapping[Key, float]) -> float:
    """The claude median of a stage and perspective whatever the family, else the table's opus price."""
    for wanted in (perspective, ANY):
        found = known.get(Key(stage, wanted, CLAUDE, ANY))
        if found is not None:
            return found
    return table_price(stage, perspective, "opus")


def spent(ledgers: Sequence[Any], known: Mapping[Key, float]) -> Spent:
    """What the workflows whose stored ``ledgers`` these are have cost.

    The ledger's own USD, which holds retries, fallbacks and runs of no cast
    seat, and the claude price of the stage for each run it counts as
    unpriced. A ledger that cannot be read counts nothing, and neither does a
    stage with an implausible count of runs; an implausible cost is left out.
    """
    usd, estimated = 0.0, 0
    for stored in ledgers:
        try:
            by_stage = ledger.token_report_of(stored if isinstance(stored, dict) else {})["by_stage"]
            for stage, account in by_stage.items():
                runs = int(account.get("runs") or 0)
                if not 0 <= runs <= MAX_ACCOUNT_RUNS:
                    continue
                unpriced = max(runs - max(int(account.get("priced_runs") or 0), 0), 0)
                cost = account.get("cost_usd")
                usd += float(cost) if _believable(cost, max(runs, 1)) else 0.0
                usd += unpriced * _claude_price(stage, "", known)
                estimated += unpriced
        except (ValueError, TypeError, AttributeError, OverflowError):
            continue
    return Spent(cents(usd), estimated)
