"""What the judge seats (the risk judge, the units judge) share: reading a model's answer, and one run.

``run_seat`` runs a judge once its attempt is spent and closes its ledger
entry exactly once: with the run's own status when it finishes, else as
``failed``. Each judge words its own notes and builds its own record.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, Generic, Optional, TypeVar

from . import config as config_mod
from . import ledger as ledger_mod
from .providers import MODE_REVIEW
from .workspace import redact

T = TypeVar("T")


def json_object(text: str) -> Optional[Dict[str, Any]]:
    """The last top-level JSON object in ``text``; None when there is none.

    Each ``{`` outside an object already read is tried as the start of one,
    so prose before or after the object, or a code fence around it, does not
    hide it; when the text holds several, the last one wins.
    """
    decoder = json.JSONDecoder()
    found: Optional[Dict[str, Any]] = None
    start = text.find("{")
    while start != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            found = value
        start = text.find("{", end)
    return found


def error_text(exc: BaseException) -> str:
    """``Type: message``, redacted, as a judge's record and ledger event carry an error."""
    return redact("%s: %s" % (type(exc).__name__, exc))


def failure_detail(result: Any) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else "exit code %s" % result.exit_code


def run_status(result: Any, parsed: Any) -> str:
    if result.ok:
        return "ok" if parsed is not None else "unparsed"
    if result.stalled:
        return "stalled"
    if result.timed_out:
        return "timed_out"
    return "failed"


class SeatFailed(Exception):
    """The attempt is spent and the seat did not finish; ``error`` says why, redacted."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


@dataclass(frozen=True)
class SeatRun(Generic[T]):
    """One finished run of a judge seat, its ledger entry closed."""

    result: Any
    parsed: Optional[T]
    status: str
    usage: Optional[Dict[str, Any]]
    model: Optional[str]
    duration: float


def run_seat(
    loaded: config_mod.LoadedConfig,
    root: str,
    book: ledger_mod.Ledger,
    role: str,
    provider: Any,
    spec: Dict[str, Any],
    prompt: str,
    *,
    begin_detail: Dict[str, Any],
    head: Dict[str, Any],
    parse: Callable[[str], Optional[T]],
) -> SeatRun[T]:
    """Run ``role`` once, its attempt already spent, and close its ledger entry once.

    ``begin_detail`` goes into the in-flight entry; ``head`` leads the detail
    of every ``end``. ``SeatFailed`` when the entry cannot be begun (no
    ``end``), or when anything raises before the run's own ``end`` returns:
    the entry is then closed as ``failed``, and an error from that is let go.
    What ``Exception`` does not cover (``KeyboardInterrupt``, ``SystemExit``)
    closes it the same way and goes on.
    """
    try:
        timeout = config_mod.run_timeout(loaded, role).seconds
        token = book.begin(role, begin_detail, deadline=timeout)
    except Exception as exc:
        raise SeatFailed(error_text(exc)) from exc
    closed = False
    measured: Dict[str, Any] = {}  # what the run took, once it has finished
    try:
        result = provider.run(
            prompt,
            MODE_REVIEW,
            root,
            spec.get("model"),
            timeout=timeout,
            options=spec.get("options"),
            idle_timeout=config_mod.idle_timeout(loaded, MODE_REVIEW).seconds,
        )
        duration = round(result.duration, 2)
        # Taken before anything below can raise, so a failed ``end`` still
        # carries what the finished run took.
        measured = {
            "detail": {"duration_seconds": duration},
            "charged_seconds": result.duration - result.suspended,
            "suspended_seconds": result.suspended,
        }
        usage = result.usage.to_dict() if result.invoked else None
        if usage is not None:
            book.record_usage(role, usage)
        parsed = parse(result.stdout) if result.ok else None
        status = run_status(result, parsed)
        model = result.resolved.display if result.resolved else None
        book.end(
            token,
            ledger_mod.end_status(result),
            {
                **head,
                "model": model,
                "judge_status": status,
                "duration_seconds": duration,
                "billed_tokens": result.usage.billed_tokens,
            },
            charged_seconds=measured["charged_seconds"],
            suspended_seconds=measured["suspended_seconds"],
        )
        closed = True
        return SeatRun(result, parsed, status, usage, model, duration)
    except Exception as exc:
        error = error_text(exc)
        if not closed:
            closed = True
            try:
                book.end(
                    token,
                    "failed",
                    {
                        **head,
                        "judge_status": "failed",
                        **measured.get("detail", {}),
                        "error": error,
                    },
                    charged_seconds=measured.get("charged_seconds", 0.0),
                    suspended_seconds=measured.get("suspended_seconds", 0.0),
                )
            except Exception:
                pass  # the caller's record must still say the attempt was spent
        raise SeatFailed(error) from exc
    finally:
        # Left by what ``except Exception`` does not catch: still closed, and
        # the interrupt goes on.
        if not closed:
            try:
                book.end(token, "failed", {**head, "judge_status": "failed"})
            except Exception:
                pass
