"""``release sweep|check|defer|fix-check``: is everything since the last tag fit to release?

A sweep reviews everything merged since the last tag once more, on two
vendors, in chunks (``range_review``), then once across the chunks: the pull
requests and the contracts they changed, side by side. Each chunk is a
workflow, ``sweep-<sha12>-cNN``, and the cross-change round is
``sweep-<sha12>-x``; a finding is named ``c01/F3``.

``.ai/releases/<NAME>/sweep.json`` says which workflows make up the sweep.
Its findings, deferrals and fix checks are a mirror for a reader, written
again after every command that changes one (:func:`refresh`). ``release
check`` takes from it only the name, the commits and the list of workflows,
and derives the rest from the workflows' own records and from git
(:class:`Judge`): the mirror is a file anyone can edit.

A sweep replaces no earlier one: under a name that is taken it is called
``NAME-2``. What an earlier sweep from the same commit found and nobody fixed
or deferred still blocks (:func:`earlier`), and is named ``NAME:c01/F3``.

Exits: ``release check`` gives 0, 2, or 9 with the first step that fails
(``failed_as``), and 10 under a recorded scope stop, as every command that
asks git; a workflow's own fix stop is step 5's to report. The others give
what ``range_review`` documents.
"""

from __future__ import annotations

import contextlib
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import cast as cast_mod
from . import (
    changeset,
    fix_check,
    fix_states,
    git_pointers,
    home_state,
    interventions,
    ledger,
    pipeline,
    project_store,
    range_review,
    records,
    review,
    stage_gate,
)
from . import review_snapshot as snapshot_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .pipeline import SWEEP, SWEEP_CROSS
from .range_review import Conclude, RangeError, resolve_commit
from .review_common import OUTSIDE_RANGE, PRE_EXISTING_CATEGORIES
from .review_consolidation import are_duplicates
from .review_fanout import fenced
from .stage_context import Context, note_refused, refuse, store_of
from .sweep_file import (
    BLOCKING,
    CROSS,
    DEFERRABLE,
    KEY_RE,
    SCHEMA,
    chunk_of,
    finding_key,
    reserve,
    sweep_named,
    sweep_of,
    sweep_path,
    sweeps,
)
from .sweep_file import dicts as _dicts

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_NOT_READY = pipeline.EXIT_NOT_READY

#: The module the cross-change round is shown under.
CROSS_MODULE = "(cross-change)"

#: The files of one pull request the inventory names.
MAX_PR_FILES = 20
#: The withheld files a line of output names; ``--json`` has them all.
MAX_WITHHELD = 20

_PR_RE = re.compile(r"#(\d+)")
_LINE_RE = re.compile(r"\d+")
#: A finding named in a triage note: by its id in the same report, or by its sweep key.
_NAMED_RE = re.compile(r"\b(?:(c\d+|x)/)?(F\d+)\b")


# --------------------------------------------------------------------------- the mirrors in sweep.json


def _workspace(ctx: Context, chunk: Mapping[str, Any]) -> ws.Workspace:
    """The workspace of a chunk ``sweep.json`` lists; ``WorkflowError`` for a name that is no workflow id."""
    name = workflow_mod.normalise(str(chunk.get("workflow") or ""))
    return ws.Workspace(ctx.workspace.root, ctx.workspace.container, name)


def finding_class(finding: Mapping[str, Any], reported_apart: bool = False) -> str:
    """The class of a finding for ``real_bugs`` (design 7.4): the first that matches.

    ``reported_apart``: one of the report's ``pre_existing`` notes (``P1``). A
    critical or high finding with that category is triaged like any other, and
    is of the same class once it is. ``release check`` goes by the triage alone.
    """
    if reported_apart:
        return "pre_existing"
    triage = str(finding.get("triage") or "needs-triage")
    if triage == "needs-triage":
        return "untriaged"
    if triage == OUTSIDE_RANGE:
        return "outside_range"
    if triage in ("rejected", "duplicate", "needs-investigation"):
        return "rejected"
    if finding.get("severity") == "low":
        return "low"
    category = str(finding.get("category") or "").strip().lower()
    if category in PRE_EXISTING_CATEGORIES:
        return "pre_existing"
    if category == "docs-style":
        return "docs_style"
    return "counted"


FILTERED = ("pre_existing", "untriaged", "outside_range", "rejected", "low", "docs_style")


def blame_hint(root: str, base: str, head: str, finding: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The commit that last wrote the finding's line, and whether ``base`` already had it.

    Shown to whoever triages, and applied by nothing: a line older than the
    range can still be made wrong by it. None when git cannot say.
    """
    parts = ws.repository_parts(str(finding.get("file") or ""))
    line = _LINE_RE.search(str(finding.get("line") or ""))
    if parts is None or line is None or int(line.group()) < 1:
        return None
    where = "%d,%d" % (int(line.group()), int(line.group()))
    code, text, _ = ws.git(["blame", "--porcelain", "-L", where, head, "--", "/".join(parts)], root)
    commit = text.split(" ", 1)[0] if code == 0 else ""
    if not ws.is_tree_id(commit):
        return None
    return {"commit": commit, "before_base": ws.is_ancestor(root, commit, base)}


def _deferrals(workspace: ws.Workspace, data: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The workflow's ``release_defer`` lines for this sweep."""
    return [
        line
        for line in ws.read_jsonl(workspace.approvals_path)
        if isinstance(line, dict)
        and line.get("gate") == "release_defer"
        and line.get("release") == data.get("release")
        and line.get("sweep_head") == data.get("head_sha")
    ]


def _cost(ctx: Context, workspace: ws.Workspace) -> float:
    book = ledger.book_of(workspace, ctx.loaded)
    try:
        return float((book.token_report().get("totals") or {}).get("cost_usd") or 0)
    except (ValueError, TypeError, AttributeError):
        return 0.0  # a hand-edited account


def refresh(ctx: Context, data: Dict[str, Any]) -> Dict[str, Any]:
    """Write ``sweep.json`` again, its mirrors read from the sweep's workflows; what was written."""
    root = ctx.root
    base, head = str(data["base_sha"]), str(data["head_sha"])
    hints = {str(f.get("key")): f.get("blame_hint") for f in _dicts(data.get("findings"))}
    findings: List[Dict[str, Any]] = []
    deferred: List[Dict[str, Any]] = []
    checks: List[Dict[str, Any]] = []
    filtered = dict.fromkeys(FILTERED, 0)
    counted, cost = 0, 0.0
    for chunk in _dicts(data.get("chunks")):
        workspace = _workspace(ctx, chunk)
        report = stage_gate.code_report(workspace)
        chunk["coverage"] = _coverage_word(report)
        cost += _cost(ctx, workspace)
        apart = [(f, True) for f in _dicts(report.get("pre_existing"))]
        for finding, noted in [*((f, False) for f in _dicts(report.get("findings"))), *apart]:
            key = finding_key(chunk.get("id"), finding.get("id"))
            klass = finding_class(finding, noted)
            if klass in filtered:
                filtered[klass] += 1
            else:
                counted += 1
            hint = hints[key] if key in hints else blame_hint(root, base, head, finding)
            findings.append(
                {
                    "key": key,
                    "severity": finding.get("severity"),
                    "category": finding.get("category"),
                    "triage": None if noted else finding.get("triage") or "needs-triage",
                    "file": finding.get("file"),
                    "line": finding.get("line"),
                    "class": klass,
                    "blame_hint": hint,
                }
            )
        for line in _deferrals(workspace, data):
            deferred.append(
                {"key": line.get("finding"), "seq": line.get("seq"), "workflow": workspace.workflow}
            )
        records_dir = os.path.relpath(fix_check.commit_records_dir(workspace), workspace.dir)
        for name, record in fix_check.commit_records(workspace):
            if record.get("release") != data["release"] or record.get("sweep_head") != head:
                continue
            answers = {
                finding_key(chunk.get("id"), v.get("finding")): v.get("answer")
                for v in _dicts(record.get("verdicts"))
            }
            checks.append(
                {
                    "commit": record.get("commit"),
                    "workflow": workspace.workflow,
                    "record": "%s/%s" % (records_dir.replace(os.sep, "/"), name),
                    "findings": record.get("findings"),
                    "answers": answers,
                }
            )
    data.update(
        generated_at=data.get("generated_at") or ws.utcnow(),
        findings=findings,
        real_bugs=counted,
        filtered=filtered,
        deferred=deferred,
        fix_checks=checks,
        cost_usd=round(cost, 4),
    )
    path = sweep_path(ctx.workspace.container, str(data["release"]))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with ws.file_lock(path):
        ws.write_json(path, data)
    return data


def _coverage_word(report: Mapping[str, Any]) -> str:
    """``complete``, or the state the report's coverage is in; ``none`` with no report."""
    if not report.get("snapshot"):
        return "none"
    coverage, counts = report.get("coverage"), report.get("counts")
    state = review.coverage_state(
        coverage if isinstance(coverage, dict) else {}, counts if isinstance(counts, dict) else {}
    )
    return state or "complete"


def after_triage(ctx: Context) -> None:
    """Bring the sweep the triaged workflow belongs to up to date, and show each finding's blame hint.

    On stderr with ``--json``: stdout is ``triage``'s one document then.
    """
    data = sweep_of(ctx.workspace.container, ctx.workspace.workflow)
    if data is None:
        return
    say = err if ctx.as_json else out
    chunk = chunk_of(data, ctx.workspace.workflow)
    data = refresh(ctx, data)
    say("%s: %d real bug(s) so far" % (data["release"], data["real_bugs"]))
    for line in _hint_lines([f for f in data["findings"] if str(f["key"]).startswith("%s/" % chunk)]):
        say(line)


def _hint_lines(findings: Sequence[Mapping[str, Any]]) -> List[str]:
    """What the blame hints of the untriaged ``findings`` say, one line each."""
    lines: List[str] = []
    for finding in findings:
        hint = finding.get("blame_hint")
        if finding.get("class") == "untriaged" and isinstance(hint, dict):
            when = "before the range" if hint.get("before_base") else "in the range"
            commit = str(hint["commit"])[:12]
            lines.append("  %s: the line was last written %s (%s)" % (finding["key"], when, commit))
    return lines


# --------------------------------------------------------------------------- the pull requests of a range


def pull_requests(root: str, base: str, head: str) -> List[Dict[str, Any]]:
    """What was merged between the two commits, the newest first: one entry per first-parent merge.

    A range with no merge gives its first-parent commits, ``pr`` None.
    """
    for merges in (True, False):
        only = ["--merges"] if merges else []
        code, text, err_text = ws.git(
            ["log", *only, "--first-parent", "--format=%H%x00%s%x00%b%x1e", "%s..%s" % (base, head)], root
        )
        if code != 0:
            raise RangeError("git log failed: %s" % err_text.strip())
        entries = [entry.strip("\n") for entry in text.split("\x1e") if entry.strip("\n")]
        if entries:
            break
    found: List[Dict[str, Any]] = []
    for entry in entries:
        sha, _, rest = entry.partition("\0")
        subject, _, body = rest.partition("\0")
        number = _PR_RE.search(subject) or _PR_RE.search(body) if merges else None
        # GitHub's merge commit has the branch as its subject, and the title in its body.
        title = next((line for line in body.splitlines() if line.strip()), subject) if merges else subject
        found.append(
            {
                "pr": int(number.group(1)) if number else None,
                "merge_sha": sha,
                "title": ws.redact(title.strip()),
                "files": changed_paths(root, sha) or [],
            }
        )
    return found


def first_parent(root: str, commit: str) -> str:
    """The id of ``commit``'s first parent; "" for a root commit."""
    code, text, _ = ws.git(["rev-parse", "--verify", "--quiet", "--end-of-options", "%s^1" % commit], root)
    parent = text.strip()
    return parent if code == 0 and ws.is_tree_id(parent) else ""


def changed_paths(root: str, commit: str) -> Optional[List[str]]:
    """The paths ``commit`` changed against its first parent (both of a rename); None when git cannot say."""
    parent = first_parent(root, commit)
    if not parent:
        return None
    code, raw, _ = ws.git_bytes(["diff", "--name-only", "--no-renames", "-z", parent, commit, "--"], root)
    if code != 0:
        return None
    return [ws.decode_name(name) for name in raw.split(b"\0") if name]


# --------------------------------------------------------------------------- the contract inventory


class _Contract(NamedTuple):
    """One changed or added symbol of a chunk, as the inventory shows it."""

    rank: Tuple[int, int]
    name: str
    text: str


#: The order contracts are shown in: a changed signature (or a removal), a changed body, an added one.
_CHANGE_RANK = {"body": 1, "added": 2}


def _contracts(chunks: Sequence[Tuple[str, Sequence[str], Mapping[str, Any]]]) -> List[_Contract]:
    """Every contract the chunks' scopes hold: ``(chunk id, its files, its review-scope.json)`` each."""
    owner = {path: chunk for chunk, paths, _ in chunks for path in paths}
    found: List[_Contract] = []
    for chunk, _, scope in chunks:
        uses: Dict[str, List[str]] = {}
        # A site the size budget cut is a use too; a cut with no ``site`` only counts more of them.
        for entry in [*_dicts(scope.get("entries")), *_dicts(scope.get("cut"))]:
            site = str(entry.get("site") or "")
            if owner.get(site.rpartition(":")[0], chunk) != chunk:
                uses.setdefault(str(entry.get("symbol")), []).append(site)
        for item in [*_dicts(scope.get("changed")), *_dicts(scope.get("added"))]:
            symbol, change = str(item.get("symbol")), str(item.get("change"))
            sites = uses.get(symbol, [])
            where = "%s:%s-%s" % (item.get("path"), item.get("start"), item.get("end"))
            lines = ["### %s `%s` (%s) -- %s, chunk %s" % (item.get("kind"), symbol, change, where, chunk)]
            if sites:
                lines.append("Used from another chunk: %s" % ", ".join(sites[:10]))
            for label, key in (("Before", "before_text"), ("After", "after_text")):
                if item.get(key):
                    lines += ["%s:" % label, fenced(str(item[key]), "text")]
            rank = (_CHANGE_RANK.get(change, 0), 0 if sites else 1)
            found.append(_Contract(rank, symbol, "\n".join(lines) + "\n\n"))
    return sorted(found, key=lambda contract: contract.rank)


def inventory(
    prs: Sequence[Mapping[str, Any]],
    chunks: Sequence[Tuple[str, Sequence[str], Mapping[str, Any]]],
    limit: int,
) -> Tuple[str, Dict[str, List[str]]]:
    """The cross-change round's text within ``limit`` characters (0: none), and what was left out of it.

    The pull requests may take half of it; the contracts, in their order,
    the rest. A chunk whose scope could not be computed is named, as its
    contracts are missing. What was left out is ``{prs, contracts}``, by name.
    """
    parts = ["# Merged in this range\n\n"]
    cut: Dict[str, List[str]] = {"prs": [], "contracts": []}
    used = len(parts[0])
    for entry in prs:
        files = [str(path) for path in entry.get("files") or []]
        more = " and %d more" % (len(files) - MAX_PR_FILES) if len(files) > MAX_PR_FILES else ""
        number = "#%s" % entry["pr"] if entry.get("pr") else str(entry.get("merge_sha"))[:12]
        line = "- %s %s: %s%s\n" % (number, entry.get("title"), ", ".join(files[:MAX_PR_FILES]), more)
        line = ws.redact(line)
        if limit > 0 and used + len(line) > limit // 2:
            cut["prs"].append(number)
            continue
        parts.append(line)
        used += len(line)
    heading = "\n# Contracts changed or added\n\n"
    for chunk, _, scope in chunks:
        if scope.get("status") != "ok":
            heading += "The contracts of chunk %s could not be read.\n\n" % chunk
    parts.append(heading)
    used += len(heading)
    for contract in _contracts(chunks):
        text = ws.redact(contract.text)
        if limit > 0 and used + len(text) > limit:
            cut["contracts"].append(contract.name)
            continue
        parts.append(text)
        used += len(text)
    return "".join(parts), cut


def _cut_line(cut: Any) -> str:
    """How much the cross-change round was not shown, or "" when it was shown everything.

    Said and never a failure: the inventory is bounded, so a large release
    always leaves some out, and coverage cannot be deferred.
    """
    given = cut if isinstance(cut, dict) else {}
    contracts, prs = (len(given.get(key) or []) for key in ("contracts", "prs"))
    if not contracts and not prs:
        return ""
    return "the cross-change round did not see %d contract(s) and %d pull request(s)" % (contracts, prs)


def _withheld(metas: Sequence[Mapping[str, Any]]) -> List[str]:
    """The files the user's own ``review.exclude`` kept from the reviewers of these snapshots."""
    found = {
        "%s (%s)" % (plain(str(entry.get("path"))), plain(str(entry["pattern"])))
        for meta in metas
        for entry in _dicts(meta.get("withheld"))
        if entry.get("pattern")
    }
    return sorted(found)


def _withheld_line(withheld: Sequence[str]) -> str:
    """:func:`_withheld` as one line; "" for none."""
    if not withheld:
        return ""
    more = " and %d more" % (len(withheld) - MAX_WITHHELD) if len(withheld) > MAX_WITHHELD else ""
    names = ", ".join(withheld[:MAX_WITHHELD])
    return "not reviewed, withheld (your review.exclude, or not read): %s%s" % (names, more)


# --------------------------------------------------------------------------- release sweep


def _binding(chunk: str, release: str, head: str) -> Dict[str, str]:
    """What a sweep's workflow says of itself on its ``start`` event: ``release check`` reads it there."""
    return {"chunk": chunk, "release": release, "sweep_head": head}


def _release_name(container: str, since: str, given: Optional[str]) -> str:
    """The sweep's directory name: ``--name``, or ``after-<tag>`` made fit for a file name; none that is
    taken. Its directory is made: a sweep started beside this one takes another (``sweep_file.reserve``)."""
    name = given if given is not None else "after-%s" % re.sub(r"[^A-Za-z0-9._-]", "-", since)
    try:
        return workflow_mod.normalise(reserve(container, workflow_mod.normalise(name)))
    except workflow_mod.WorkflowError as exc:
        raise RangeError("--name: %s" % exc) from None


def _seat_vendors(cast: Mapping[str, Any]) -> Dict[str, List[str]]:
    found: Dict[str, List[str]] = {}
    for seat in cast_mod.seats(dict(cast), "review"):
        found.setdefault(str(seat.get("name")), []).append(str(seat.get("provider")))
    return found


def sweep(ctx: Context, since: str, name: Optional[str], conclude: Conclude) -> int:
    """``release sweep --since TAG [--name NAME]``: review everything since the tag, on two vendors."""
    try:
        return _sweep(ctx, since, name, conclude)
    except RangeError as exc:
        for line in str(exc).splitlines():
            err(line)
        return exc.exit


def _sweep(ctx: Context, since: str, name: Optional[str], conclude: Conclude) -> int:
    store, root = store_of(ctx), ctx.root
    refusal = stage_gate.check("review_range", ctx.workspace, None, ctx.loaded, store)
    if refusal:
        return refuse(refusal)
    base, head = resolve_commit(root, since), resolve_commit(root, "HEAD")
    if not ws.is_ancestor(root, base, head):
        raise RangeError("%s is not an ancestor of HEAD" % since)
    release = _release_name(ctx.workspace.container, since, name)
    try:
        return _run_sweep(ctx, store, since, release, base, head, conclude)
    finally:
        # Only the name's reservation, when no sweep was written there.
        with contextlib.suppress(OSError):
            os.rmdir(os.path.dirname(sweep_path(ctx.workspace.container, release)))


def _run_sweep(
    ctx: Context, store: home_state.Store, since: str, release: str, base: str, head: str, conclude: Conclude
) -> int:
    root = ctx.root
    # Both before any workflow is made: a sweep on one vendor leaves nothing behind.
    seated, crossed = range_review.seat(ctx, SWEEP), range_review.seat(ctx, SWEEP_CROSS)
    chunks = range_review.chunks_of(ctx, base, head)
    prs = pull_requests(root, base, head)
    ids = ["c%02d" % number for number in range(1, len(chunks) + 1)]
    names = range_review.free_names(
        ctx.workspace.container, ["sweep-%s-%s" % (head[:12], chunk) for chunk in [*ids, CROSS]]
    )
    vendors = _seat_vendors(seated.cast)
    per_chunk = sum(len(providers) for providers in vendors.values())
    crossing = _seat_vendors(crossed.cast)
    total = per_chunk * len(chunks) + sum(len(providers) for providers in crossing.values())
    # On stderr, first: the sweep has no cost cap, so its size is said before anything runs.
    err("release sweep %s: %d chunk(s), %d reviewer run(s)" % (release, len(chunks), total))
    data: Dict[str, Any] = {
        "schema": SCHEMA,
        "release": release,
        "since": since,
        "base_sha": base,
        "head_sha": head,
        "generated_at": ws.utcnow(),
        "prs": prs,
        "vendors": list(dict.fromkeys(vendor for group in vendors.values() for vendor in group)),
        "chunks": [],
    }
    with range_review.inert_worktree(root, store, head) as inert:
        runs = range_review.run(
            ctx,
            base,
            head,
            chunks,
            names[:-1],
            seated,
            inert.path,
            "release sweep",
            conclude,
            [_binding(chunk, release, head) for chunk in ids],
        )
        for chunk_id, done in zip(ids, runs, strict=False):
            entry = _chunk_entry(chunk_id, done, done.chunk.module, SWEEP, vendors)
            data["chunks"].append({**entry, "files": len(done.chunk.paths), "chars": done.chunk.chars})
        code = range_review.exit_of(runs)
        if code in (EXIT_OK, EXIT_FAILED):
            crossed_run, cut = _cross(ctx, data, runs, ids, names[-1], crossed, inert.path)
            conclude(crossed_run.ctx, crossed_run.exit)
            entry = _chunk_entry(CROSS, crossed_run, CROSS_MODULE, SWEEP_CROSS, crossing)
            frozen = crossed_run.ctx.workspace.read_snapshot_meta().get("sha256")
            data["chunks"].append({**entry, "snapshot_sha256": frozen, "cut": cut})
            code = range_review.exit_of([*runs, crossed_run])
    if code == stage_gate.EXIT_SCOPE_STOP:
        return code  # no git after a scope stop, and the mirrors ask it for the blame hints
    data["withheld"] = _withheld([done.ctx.workspace.read_snapshot_meta() for done in runs])
    _say_sweep(ctx, refresh(ctx, data))
    return code


def _chunk_entry(
    chunk_id: str, done: range_review.ChunkRun, module: str, kind: str, perspectives: Mapping[str, Any]
) -> Dict[str, Any]:
    """What ``sweep.json`` lists of one workflow of the sweep; its coverage is filled by :func:`refresh`."""
    return {
        "id": chunk_id,
        "module": module,
        "workflow": done.ctx.workspace.workflow,
        "kind": kind,
        "coverage": None,
        "perspectives": perspectives,
    }


def _say_sweep(ctx: Context, data: Dict[str, Any]) -> None:
    """Print the finished sweep ``data``, as JSON or as text."""
    if ctx.as_json:
        emit_json(data)
        return
    release = str(data["release"])
    out("release sweep %s: %d finding(s), $%.2f" % (release, len(data["findings"]), data["cost_usd"]))
    for chunk in data["chunks"]:
        module = plain(chunk["module"])
        out("  %-4s %-14s %s (%s)" % (chunk["id"], chunk["coverage"], chunk["workflow"], module))
        if _cut_line(chunk.get("cut")):
            out("       %s" % _cut_line(chunk["cut"]))
    if data["withheld"]:
        out("  %s" % _withheld_line(data["withheld"]))
    for line in _hint_lines(data["findings"]):
        out(line)
    out("%s" % ctx.workspace.relative(sweep_path(ctx.workspace.container, release)))
    out("next: triage <ID> --workflow <workflow> for each finding, then release check")


def _cross(
    ctx: Context,
    data: Mapping[str, Any],
    runs: Sequence[range_review.ChunkRun],
    ids: Sequence[str],
    name: str,
    resolution: cast_mod.Resolution,
    root: str,
) -> Tuple[range_review.ChunkRun, Dict[str, List[str]]]:
    """The cross-change round, over what the chunks' snapshots froze; and what its inventory left out."""
    base, head = str(data["base_sha"]), str(data["head_sha"])
    scopes: List[Tuple[str, Sequence[str], Mapping[str, Any]]] = []
    for chunk_id, done in zip(ids, runs, strict=True):
        scopes.append((chunk_id, done.chunk.paths, ws.read_object(done.ctx.workspace.scope_path) or {}))
    text, cut = inventory(data["prs"], scopes, range_review.chunk_limit(ctx))
    bound = _binding(CROSS, str(data["release"]), head)
    fields = {"base": base, "head": head, "module": CROSS_MODULE, **bound}
    crossed, cast = range_review.open_workflow(ctx, name, resolution, "release sweep", fields)
    meta = snapshot_mod.create_cross_snapshot(crossed.workspace, base, head, text, ids, cut)
    return range_review.first_round(crossed, cast, meta, root, False), cut


# --------------------------------------------------------------------------- fix-check records


class FixRecord(NamedTuple):
    """A fix-check record that ``release check`` relies on."""

    #: The finding keys it lists.
    findings: List[str]
    commit: str
    answers: Dict[str, str]
    new_problems: int
    changed: List[str]


def _verified(workspace: ws.Workspace) -> bool:
    """Whether the workflow's records verify; one whose records cannot be read does not."""
    try:
        return records.verify(workspace, dry_run=True).clean
    except (records.RecordsError, OSError):
        return False


def _edited(workspace: ws.Workspace) -> str:
    """Which file ``release check`` judges by was edited by hand, though the records verify; "" for none.

    The next command records such an edit and takes it in, so the journal
    alone no longer shows it. A break of the journal could hide any edit.
    """
    judged = {
        os.path.relpath(path, workspace.dir).replace(os.sep, "/")
        for path in (workspace.consolidated_json_path, workspace.snapshot_meta_path, workspace.state_path)
    }
    for line in ws.read_jsonl(workspace.interventions_path):
        detail = line.get("detail")
        if line.get("kind") != records.ARTIFACT_EDIT or not isinstance(detail, dict):
            continue
        if detail.get("chain") == "broken":
            return "its journal"
        if str(detail.get("path")).replace("\\", "/") in judged:
            return str(detail["path"])
    return ""


def _bound(workspace: ws.Workspace) -> Dict[str, Any]:
    """The :func:`_binding` on the workflow's ``start`` event; its values are None on one of no sweep."""
    events = _dicts(workspace.read_state().get("events"))
    start = next((event for event in events if event.get("stage") == "start"), {})
    return {key: start.get(key) for key in _binding("", "", "")}


# --------------------------------------------------------------------------- release check


class Member(NamedTuple):
    """One workflow of the sweep, as ``release check`` reads it."""

    id: str
    workspace: ws.Workspace
    report: Dict[str, Any]
    meta: Dict[str, Any]
    #: Why nothing of it is used, and step 2 fails; "" when it may be relied on.
    problem: str

    @property
    def trusted(self) -> bool:
        return not self.problem

    def findings(self) -> Dict[str, Dict[str, Any]]:
        return {finding_key(self.id, f.get("id")): f for f in _dicts(self.report.get("findings"))}


class Failure(NamedTuple):
    step: int
    failed_as: str
    detail: List[str]


def cited(finding: Mapping[str, Any]) -> str:
    """The repository path a finding cites."""
    return "/".join(ws.repository_parts(str(finding.get("file") or "").strip()) or [])


#: :meth:`Judge._fix_problem` of a commit no fix check of the sweep names.
_NONE = "none"


class Judge:
    """The five steps of ``release check`` for one sweep, one tag and one candidate.

    Nothing is read from ``sweep.json`` but the commits and the workflows it
    lists; every answer is derived again from those workflows and from git.
    A workflow whose records do not verify, that was edited by hand, or that
    is not the chunk the file says it is, fails step 2, and nothing of its
    report is used before that (:meth:`_problem`).
    """

    def __init__(self, ctx: Context, data: Mapping[str, Any], tag_sha: str, candidate: str) -> None:
        self.ctx = ctx
        self.root = ctx.root
        self.data = data
        self.tag_sha = tag_sha
        self.candidate = candidate
        self.head = str(data.get("head_sha") or "")
        self.members: List[Member] = []
        listed = [(str(chunk.get("id")), _workspace(ctx, chunk)) for chunk in _dicts(data.get("chunks"))]
        ids = [chunk_id for chunk_id, _ in listed]
        names = [workspace.workflow for _, workspace in listed]
        for chunk_id, workspace in listed:
            found = workspace.read_snapshot_meta()
            meta: Dict[str, Any] = found if isinstance(found, dict) else {}
            if ids.count(chunk_id) > 1 or names.count(workspace.workflow) > 1:
                problem = "sweep.json lists it, or the id %s, more than once" % plain(chunk_id)
            else:
                problem = self._problem(chunk_id, workspace)
            self.members.append(Member(chunk_id, workspace, stage_gate.code_report(workspace), meta, problem))
        self.findings: Dict[str, Dict[str, Any]] = {}
        for member in self.members:
            if member.trusted:
                self.findings.update(member.findings())
        self.fixes = [fix for member in self.members for fix in self._valid_fixes(member)]
        #: What earlier sweeps left open, one line each (:func:`earlier`): step 4 fails on them too.
        self.carried: List[str] = []
        #: Those sweeps' own judges: a commit may be the fix of a finding only one of them has.
        self.before: List[Judge] = []

    def _problem(self, chunk_id: str, workspace: ws.Workspace) -> str:
        """Why the workflow cannot be relied on as chunk ``chunk_id`` of this sweep; "" when it can."""
        if not _verified(workspace):
            return "its records do not verify: it was edited by hand, or is damaged"
        edited = _edited(workspace)
        if edited:
            return "%s was edited by hand: run release sweep again" % plain(edited)
        if _bound(workspace) != _binding(chunk_id, str(self.data.get("release")), self.head):
            return "it was not made as %s of this sweep: run release sweep again" % plain(chunk_id)
        return ""

    def withheld(self) -> List[str]:
        """What the user's own ``review.exclude`` kept from the reviewers."""
        return _withheld([member.meta for member in self.members if member.trusted])

    def first_failure(self) -> Optional[Failure]:
        for step in (self.current, self.covered, self.triaged, self.settled, self.checked):
            failure = step()
            if failure is not None:
                return failure
        return None

    def cross_change_cut(self) -> Optional[Dict[str, Any]]:
        """What the cross-change round's inventory left out, ``{prs, contracts}``; None when unknown."""
        for member in self.members:
            if member.trusted and member.meta.get("kind") == snapshot_mod.CROSS_CHANGE:
                cut = member.meta.get("cut")
                return cut if isinstance(cut, dict) else None
        return None

    # -- the fix records

    def _valid_fixes(self, member: Member) -> List[FixRecord]:
        """The member's fix-check records that hold, in the order they were made."""
        if not member.trusted:
            return []
        by_name = dict(fix_check.commit_records(member.workspace))
        found: List[FixRecord] = []
        for event in _dicts(member.workspace.read_state().get("events")):
            if event.get("stage") != fix_states.STAGE:
                continue
            detail = event.get("detail") if isinstance(event.get("detail"), dict) else event
            assert isinstance(detail, dict)
            name = str(detail.get("record") or "").replace("\\", "/").rpartition("/")[2]
            data = by_name.get(name)
            if data is None or data.get("status") != fix_check.OK:
                continue
            path = os.path.join(fix_check.commit_records_dir(member.workspace), name)
            if home_state.file_sha256(path) != detail.get("record_sha256"):
                continue
            fix = self._fix(member, data)
            if fix is not None:
                found.append(fix)
        return found

    def _fix(self, member: Member, data: Mapping[str, Any]) -> Optional[FixRecord]:
        commit = data.get("commit")
        if data.get("release") != self.data.get("release") or data.get("sweep_head") != self.head:
            return None
        if not ws.is_tree_id(commit) or not ws.is_ancestor(self.root, str(commit), self.candidate):
            return None
        keys = [str(key) for key in data.get("findings") or []]
        if not keys or any(key not in member.findings() for key in keys):
            return None
        verdicts = _dicts(data.get("verdicts"))
        answers = {finding_key(member.id, v.get("finding")): str(v.get("answer")) for v in verdicts}
        new_problems = len(data.get("new_findings") or [])
        changed = changed_paths(self.root, str(commit))
        if changed is None:
            return None
        return FixRecord(keys, str(commit), answers, new_problems, changed)

    def _within_scope(self, keys: Iterable[str], changed: Sequence[str]) -> bool:
        """Whether a commit ``changed`` nothing outside the files the findings cite or their triage scope."""
        findings = [self.findings[key] for key in keys]
        scopes = [str(p) for finding in findings for p in finding.get("triage_scope") or []]
        paths = changeset.PathSet.of(scopes, files=[cited(finding) for finding in findings])
        return all(paths.covers(path) for path in changed)

    def fixed(self, key: str) -> bool:
        """Whether the last valid record of ``key`` says it is fixed, by a commit that touched its file."""
        listing = [fix for fix in self.fixes if key in fix.findings]
        if not listing or listing[-1].answers.get(key) != fix_check.FIXED:
            return False
        return changeset.PathSet.of((), files=listing[-1].changed).covers(cited(self.findings[key]))

    # -- the steps

    def current(self) -> Optional[Failure]:
        """Step 1: the sweep is of this tag, whole, and of the candidate or of all but its checked fixes."""
        problems: List[str] = []
        if self.data.get("base_sha") != self.tag_sha:
            problems.append("the sweep starts at %s, not at the tag" % str(self.data.get("base_sha"))[:12])
        if not ws.is_tree_id(self.head):
            return Failure(1, "stale", ["the sweep names no head commit"])
        for member in self.members:
            meta = member.meta
            if meta.get("base_commit") != self.tag_sha or meta.get("head") != self.head:
                problems.append("%s reviewed another range" % member.workspace.workflow)
        if not problems and self.head != self.candidate:
            problems = self._unchecked_commits()
        return Failure(1, "stale", problems) if problems else None

    def _unchecked_commits(self) -> List[str]:
        """The commits after the sweep that no fix check cleared, each with why.

        A commit may fix findings of several chunks, each with a check of its
        own: they are judged together, each finding by the last that lists it.
        One that no check of this sweep names may fix what an earlier one left.
        """
        if not ws.is_ancestor(self.root, self.head, self.candidate):
            return ["the sweep's head %s is not in the candidate" % self.head[:12]]
        code, text, _ = ws.git(
            ["rev-list", "--first-parent", "%s..%s" % (self.head, self.candidate)], self.root
        )
        if code != 0:
            return ["git could not list the commits after the sweep"]
        problems: List[str] = []
        for commit in text.split():
            said = [
                why for why in (judge._fix_problem(commit) for judge in [self, *self.before]) if why != _NONE
            ]
            if not said:
                problems.append("%s came after the sweep and no fix check names it" % commit[:12])
            elif any(said):
                problems.append("%s%s" % (commit[:12], next(why for why in said if why)))
        return problems

    def _fix_problem(self, commit: str) -> str:
        """Why this sweep's fix checks do not clear ``commit``; "" when they do, ``_NONE`` for no check."""
        records_of = [fix for fix in self.fixes if fix.commit == commit]
        if not records_of:
            return _NONE
        latest = {key: fix for fix in records_of for key in fix.findings}
        if any(fix.answers.get(key) != fix_check.FIXED for key, fix in latest.items()):
            return ": a finding it was to fix is not fixed"
        if any(fix.new_problems for fix in latest.values()):
            return ": its fix check found new problems"
        if not self._within_scope(latest, records_of[-1].changed):
            return " changed files outside its findings' scope"
        return ""

    def covered(self) -> Optional[Failure]:
        """Step 2: every file of the range was reviewed, whole, from every perspective, each on two vendors.

        The vendors of a perspective are those that answered: a seat may have
        fallen back onto the other one's.
        """
        failed: List[str] = []
        partial = self._unreviewed_files()
        kinds: List[str] = []
        for member in self.members:
            name = member.workspace.workflow
            if not member.trusted:
                failed.append("%s: %s" % (name, member.problem))
                continue
            try:
                cast = cast_mod.load(member.workspace, store_of(self.ctx))
                kinds.append(cast_mod.kind_of(cast))
                seats = cast_mod.seats(cast, "review")
            except (cast_mod.CastError, home_state.HomeStateError) as exc:
                failed.append("%s: %s" % (name, exc))
                continue
            snapshot = member.report.get("snapshot")
            if not isinstance(snapshot, dict) or snapshot.get("sha256") != member.meta.get("sha256"):
                failed.append("%s: no report of its snapshot" % name)
                continue
            stamp = review.snapshot_stamp(snapshot)
            runs = [r for r in _dicts(member.report.get("reviewers")) if r.get("snapshot") == stamp]
            kind = cast_mod.kind_of(cast)
            perspective = {
                str(cast_mod.reviewer_of("review", seat, kind)["id"]): str(seat.get("name")) for seat in seats
            }
            ok = [r for r in runs if r.get("status") == "ok"]
            shown_partly = [str(r.get("id")) for r in runs if r.get("status") == "partial"]
            if shown_partly:
                partial.append("%s: reviewed in part by %s" % (name, ", ".join(shown_partly)))
                continue
            vendors: Dict[str, Set[str]] = {named: set() for named in perspective.values()}
            for run in ok:
                if str(run.get("id")) in perspective:
                    vendors[perspective[str(run.get("id"))]].add(str(run.get("provider")))
            missing = [named for named, providers in vendors.items() if not providers]
            single = [named for named, providers in vendors.items() if len(providers) == 1]
            if missing:
                failed.append("%s: no review from %s" % (name, ", ".join(missing)))
            if single:
                failed.append("%s: reviewed on one vendor only: %s" % (name, ", ".join(single)))
            if missing or single:
                continue
            # A chunk whose files were all withheld has nothing more to cover; ``withheld`` names them.
            if _coverage_word(member.report) not in ("complete", "withheld"):
                partial.append("%s: coverage is %s" % (name, _coverage_word(member.report)))
        if kinds.count(SWEEP_CROSS) != 1 and not failed:
            failed.append("the sweep has no cross-change round")
        if failed:
            return Failure(2, "failed", [*failed, *partial])
        return Failure(2, "partial", partial) if partial else None

    def _unreviewed_files(self) -> List[str]:
        """The files of the range no workflow's snapshot names: a chunk taken out of the list hides them."""
        try:
            entries = snapshot_mod.range_entries(self.root, self.tag_sha, self.head, ())
        except review.ReviewError as exc:
            return [str(exc)]
        seen: Set[str] = set()
        for member in self.members:
            seen.update(str(path) for path in member.meta.get("changed_paths") or [])
        left = [plain(str(entry["path"])) for entry in entries]
        return ["%s is in no chunk of the sweep" % path for path in left if path not in seen]

    def triaged(self) -> Optional[Failure]:
        """Step 3: no finding waits for a decision."""
        waiting = [
            key for key, f in self.findings.items() if f.get("triage", "needs-triage") in stage_gate.UNSETTLED
        ]
        return Failure(3, "untriaged", waiting) if waiting else None

    def settled(self) -> Optional[Failure]:
        """Step 4: every critical or high finding is fixed, or deferred by the human."""
        still_open = [line for _, line in self.open_blocking()] + self.carried
        return Failure(4, "open-blocking", still_open) if still_open else None

    def open_blocking(self) -> List[Tuple[str, str]]:
        """Each critical or high finding neither fixed nor deferred: its key, and the line that says so."""
        deferred: Set[str] = set()
        for member in self.members:
            deferred.update(str(d.get("finding")) for d in _deferrals(member.workspace, self.data))
        still_open: List[Tuple[str, str]] = []
        for key, finding in self.findings.items():
            triage = finding.get("triage")
            if finding.get("severity") not in BLOCKING or key in deferred:
                continue
            if triage == "duplicate":
                if not self._primary(key, finding):
                    line = "%s (duplicate, and its note names no blocking finding)" % key
                    still_open.append((key, line))
            elif not (triage == "accepted" and self.fixed(key)):
                still_open.append((key, "%s (%s)" % (key, triage or "needs-triage")))
        return still_open

    def _primary(self, key: str, finding: Mapping[str, Any]) -> str:
        """The blocking finding ``key`` was triaged a duplicate of; "" when there is none.

        The one its note names, or with none named, one the consolidation
        paired it with. That finding is held to step 4 itself, so the
        duplicate need not be.
        """
        chunk = key.partition("/")[0]
        note = str(finding.get("triage_note") or "")
        named = [finding_key(found.group(1) or chunk, found.group(2)) for found in _NAMED_RE.finditer(note)]
        if not named:
            named = [finding_key(chunk, other) for other in _ids_in(finding.get("possible_duplicates"))]
        for other in named:
            primary = self.findings.get(other)
            if other == key or primary is None or primary.get("severity") not in BLOCKING:
                continue
            if primary.get("triage") in DEFERRABLE:
                return other
        return ""

    def checked(self) -> Optional[Failure]:
        """Step 5: no workflow that may be in the candidate is stopped at its fix check.

        Counted: one whose base is in the candidate's history, or unknown. A
        base before the tag is no reason to leave it out: it may have been
        merged after the tag. The owner clears a stale one with ``stop clear``.
        A Project's tasks run in worktrees of their own, and count as well.
        """
        found: List[str] = []
        store = store_of(self.ctx)
        stopped = [(item, stop, "") for item, stop in stage_gate.fix_stopped(self.ctx.workspace, store)]
        here = {item.workflow for item, _, _ in stopped}
        try:
            runs = _project_runs(self.root)
        except project_store.ProjectError as exc:
            return Failure(5, "open-fix-check", ["the Projects could not be read: %s" % plain(str(exc))])
        for item in runs:
            elsewhere = stage_gate.recorded_fix_stop(item, store)
            if elsewhere is not None and item.workflow not in here:
                stopped.append((item, elsewhere, " (in %s)" % plain(item.root)))
        for workspace, stop, where in stopped:
            name = workspace.workflow
            base = workflow_mod.read_task(workspace.dir, name)[1].get("base_sha")
            if ws.is_tree_id(base) and not ws.is_ancestor(self.root, str(base), self.candidate):
                continue
            found.append("%s%s: %s" % (name, where, stop.note))
        if not found:
            return None
        stale = "a workflow that is not in this release counts too, until its owner clears it: stop clear"
        return Failure(5, "open-fix-check", [*found, stale])


def _project_runs(root: str) -> List[ws.Workspace]:
    """The workflows of this repository's Projects whose worktree is there; none where no Project can be.

    ``ProjectError`` when there may be some and they cannot be read.
    """
    try:
        if git_pointers.main_of(home_state.common_dir(root)) is None:
            return []
    except home_state.HomeStateError:
        return []
    place = project_store.locate(root)
    unread = project_store.unreadable(place)
    if unread:
        raise project_store.ProjectError("%s is damaged" % ", ".join(unread))
    return project_store.run_workspaces(place)


def earlier(judge: Judge) -> Tuple[List[str], List[str]]:
    """What the sweeps before ``judge``'s, from the same commit, left open: the lines that block, and notes.

    A finding a later sweep found again, critical or high, is that sweep's to
    settle and is left out, so none counts twice. A sweep that is not in the
    candidate's history, or a workflow that cannot be relied on, blocks
    nothing -- no command could clear it -- and is said in a note.
    """
    lines: List[str] = []
    notes: List[str] = []
    later = [f for f in judge.findings.values() if f.get("severity") in BLOCKING]
    for data in reversed(sweeps(judge.ctx.workspace.container)):
        name = str(data["release"])
        if data.get("base_sha") != judge.tag_sha or name == judge.data.get("release"):
            continue
        try:
            old = Judge(judge.ctx, data, judge.tag_sha, judge.candidate)
        except workflow_mod.WorkflowError as exc:
            notes.append("the earlier sweep %s was not read: %s" % (name, exc))
            continue
        for member in old.members:
            if not member.trusted:
                notes.append(
                    "%s of the earlier sweep %s was not read: %s" % (member.id, name, member.problem)
                )
        still_open = [
            (key, line)
            for key, line in old.open_blocking()
            if not any(_found_again(old.findings[key], other) for other in later)
        ]
        if not ws.is_tree_id(old.head) or not ws.is_ancestor(judge.root, old.head, judge.candidate):
            if still_open:
                keys = ", ".join(key for key, _ in still_open)
                notes.append("the earlier sweep %s is not of this candidate; it left open %s" % (name, keys))
            continue
        judge.before.append(old)
        lines += ["%s:%s" % (name, line) for _, line in still_open]
        later += [f for f in old.findings.values() if f.get("severity") in BLOCKING]
    return lines, [plain(note) for note in notes]


def _found_again(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Whether two sweeps' findings are one: the same place and words, whichever seats reported them."""
    return are_duplicates(dict(old, reported_by=["earlier"]), dict(new, reported_by=["later"]))


def _ids_in(value: Any) -> List[str]:
    """The finding ids of a report's ``possible_duplicates``: ids, or entries that name one."""
    found: List[str] = []
    for item in value if isinstance(value, list) else []:
        name = item.get("id") if isinstance(item, dict) else item
        if isinstance(name, str):
            found.append(name)
    return found


def last_tag(root: str, candidate: str) -> str:
    """The last tag before ``candidate``: not one that names the candidate itself."""
    refs = [candidate, first_parent(root, candidate)]
    for ref in refs:
        if not ref:
            break
        code, text, _ = ws.git(["describe", "--tags", "--abbrev=0", ref], root)
        tag = text.strip()
        if code != 0 or not tag:
            break
        if resolve_commit(root, "refs/tags/%s" % tag) != candidate:
            return tag
    raise RangeError("no tag before %s: give one with --since" % candidate[:12])


def check(ctx: Context, candidate: Optional[str], since: Optional[str]) -> int:
    """``release check [CANDIDATE] [--since TAG]``: the five steps; 9 with the first that fails."""
    root = ctx.root
    cut: Optional[Dict[str, Any]] = None
    withheld: List[str] = []
    passed_over: List[str] = []
    try:
        head = resolve_commit(root, "HEAD" if candidate is None else candidate)
        tag = last_tag(root, head) if since is None else since
        tag_sha = resolve_commit(root, tag)
        if not ws.is_ancestor(root, tag_sha, head):
            raise RangeError("%s is not an ancestor of the candidate" % tag)
        data = sweep_of(ctx.workspace.container, base=tag_sha) or {}
        if data:
            judge = Judge(ctx, data, tag_sha, head)
            cut, withheld = judge.cross_change_cut(), judge.withheld()
            judge.carried, passed_over = earlier(judge)
            failure = judge.first_failure()
        else:
            failure = Failure(1, "missing", ["no sweep since %s: run release sweep --since %s" % (tag, tag)])
    except RangeError as exc:
        err(str(exc))
        return exc.exit
    except workflow_mod.WorkflowError as exc:
        data, tag, head = {}, str(since or ""), str(candidate or "")
        failure = Failure(1, "stale", ["the sweep lists a workflow that is none: %s" % exc])
    if ctx.as_json:
        emit_json(
            {
                "ok": failure is None,
                "candidate": head,
                "since": tag,
                "release": data.get("release"),
                "step": None if failure is None else failure.step,
                "failed_as": None if failure is None else failure.failed_as,
                "detail": [] if failure is None else failure.detail,
                "cross_change_cut": cut,
                "withheld": withheld,
                "earlier": passed_over,
            }
        )
    notes = [line for line in (_cut_line(cut), _withheld_line(withheld), *passed_over) if line]
    if failure is None:
        if not ctx.as_json:
            out("release check: %s is ready (%s, since %s)" % (head[:12], data.get("release"), tag))
            for line in notes:
                out("  note: %s" % line)
        return EXIT_OK
    err("release check: step %d fails: %s" % (failure.step, failure.failed_as))
    for line in failure.detail:
        err("  %s" % line)
    for line in notes:
        err("  note: %s" % line)
    return EXIT_NOT_READY


# --------------------------------------------------------------------------- the findings of one sweep


class _Found(NamedTuple):
    data: Dict[str, Any]
    ctx: Context
    cast: Dict[str, Any]
    #: Each finding asked for, by its key.
    findings: Dict[str, Dict[str, Any]]


def _find(ctx: Context, keys: Sequence[str], since: Optional[str]) -> _Found:
    """The findings ``keys`` name, all of one chunk; :class:`RangeError` otherwise.

    They are of the latest sweep, or with ``since`` of the one ``release check --since`` reads;
    ``NAME:c01/F3`` is of the sweep called ``NAME``, whichever is the latest.
    """
    names = {key.rpartition(":")[0] for key in keys}
    if len(names) > 1:
        raise RangeError("the findings are of several sweeps (%s): one at a time" % ", ".join(sorted(names)))
    (name,) = names or {""}
    keys = [key.rpartition(":")[2] for key in keys]
    base = None if since is None else resolve_commit(ctx.root, since)
    container = ctx.workspace.container
    data = sweep_named(container, name) if name else sweep_of(container, base=base)
    if data is None:
        where = " %s" % plain(name) if name else "" if since is None else " since %s" % since
        raise RangeError("no sweep%s: run release sweep first" % where)
    parsed = [KEY_RE.match(key) for key in keys]
    bad = [key for key, match in zip(keys, parsed, strict=True) if match is None]
    if bad or not keys:
        raise RangeError("not a finding of a sweep (c01/F3): %s" % (", ".join(bad) or "none given"))
    ids = {match.group(1) for match in parsed if match is not None}
    if len(ids) != 1:
        raise RangeError("the findings are of several chunks (%s): one at a time" % ", ".join(sorted(ids)))
    (chunk_id,) = ids
    chunk = next((c for c in _dicts(data.get("chunks")) if c.get("id") == chunk_id), None)
    if chunk is None:
        raise RangeError("%s has no chunk %s" % (data["release"], chunk_id))
    try:
        chunk_ctx = ctx._replace(workspace=_workspace(ctx, chunk))
        cast = cast_mod.load(chunk_ctx.workspace, store_of(ctx))
        interventions.observe_pending(chunk_ctx)
    except (workflow_mod.WorkflowError, cast_mod.CastError, records.RecordsError) as exc:
        raise RangeError(str(exc)) from None
    reported = _dicts(stage_gate.code_report(chunk_ctx.workspace).get("findings"))
    known = {finding_key(chunk_id, f.get("id")): f for f in reported}
    unknown = [key for key in keys if key not in known]
    if unknown:
        raise RangeError("not a finding of %s: %s" % (data["release"], ", ".join(unknown)))
    return _Found(data, chunk_ctx, cast, {key: known[key] for key in keys})


def _run_on(
    ctx: Context,
    keys: Sequence[str],
    since: Optional[str],
    conclude: Conclude,
    act: Callable[[_Found], int],
) -> int:
    """``act`` on the findings ``keys`` name, its chunk's records concluded and the mirror written after."""
    found: Optional[_Found] = None
    try:
        found = _find(ctx, keys, since)
        code = act(found)
    except RangeError as exc:
        for line in str(exc).splitlines():
            err(line)
        if found is not None:
            conclude(found.ctx, exc.exit)
        return exc.exit
    conclude(found.ctx, code)
    if code not in (EXIT_REFUSED, stage_gate.EXIT_SCOPE_STOP):
        refresh(ctx, found.data)
    return code


# --------------------------------------------------------------------------- release defer


def defer(
    ctx: Context,
    keys: Sequence[str],
    note: Any,
    conclude: Conclude,
    since: Optional[str] = None,
) -> int:
    """``release defer <chunk>/<ID> --note T``: the human releases with this finding open, in their words."""
    refused = note_refused(store_of(ctx), note)
    if refused is not None:
        return refused

    def act(found: _Found) -> int:
        for key, finding in found.findings.items():
            severity, triage = finding.get("severity"), finding.get("triage")
            if severity not in BLOCKING:
                raise RangeError("%s is %s: only a critical or high finding is deferred" % (key, severity))
            if triage not in DEFERRABLE:
                raise RangeError(
                    "%s is triaged %s: only accepted, pre-existing or rejected is deferred" % (key, triage)
                )
        for key, finding in found.findings.items():
            deferral = interventions.Deferral(
                finding=key,
                severity=finding.get("severity"),
                triage=finding.get("triage"),
                release=str(found.data["release"]),
                sweep_head=str(found.data["head_sha"]),
            )
            try:
                interventions.record_approval(found.ctx, "release_defer", str(note), deferral=deferral)
            except records.RecordsError as exc:
                raise RangeError("the deferral was not recorded: %s" % exc) from None
            out("%s: deferred from %s" % (key, found.data["release"]))
        return EXIT_OK

    return _run_on(ctx, keys, since, conclude, act)


# --------------------------------------------------------------------------- release fix-check


def fix_check_commit(
    ctx: Context, ref: str, keys: Sequence[str], conclude: Conclude, since: Optional[str] = None
) -> int:
    """``release fix-check COMMIT --finding <chunk>/<ID>…``: does the merged commit fix what the sweep found?

    Exits: 0 when the check was made, whatever it answered; 1 when every run
    failed; 2 refused; 3 with the chunk's fix-check budget spent; 10 under a
    scope stop, also one recorded while the checker ran.
    """

    def act(found: _Found) -> int:
        store, root = store_of(ctx), ctx.root
        stop = stage_gate.scope_stop_refusal(found.ctx.workspace, store)
        if stop:
            return refuse(stop)
        if fix_check.STAGE not in cast_mod.stages_of(found.cast):
            raise RangeError(
                "the findings of the cross-change round have no fix checker: sweep again, or defer them"
            )
        undecided = [key for key, f in found.findings.items() if f.get("triage") != "accepted"]
        if undecided:
            raise RangeError("not accepted: %s" % ", ".join(undecided))
        commit = resolve_commit(root, ref)
        head = str(found.data["head_sha"])
        parent = first_parent(root, commit)
        if not parent or commit == head or not ws.is_ancestor(root, head, commit):
            raise RangeError("%s does not come after the sweep's head %s" % (ref, head[:12]))
        tree = snapshot_mod.tree_of(root, commit)
        changed = changed_paths(root, commit)
        if not tree or changed is None:
            raise RangeError("git could not read what %s changed" % ref)
        with range_review.inert_worktree(root, store, commit) as inert:
            view = fix_check.Commit(
                commit, inert.path, tree, str(found.data["release"]), head, list(found.findings)
            )
            inputs = fix_check.Inputs(1, list(found.findings.values()), changed, parent, commit=view)
            data = fix_check.run(found.ctx, found.cast, inputs).data
        # A stop recorded while the checker ran: nothing after it may run, git least of all.
        stop = stage_gate.scope_stop_refusal(found.ctx.workspace, store)
        if stop:
            return refuse(stop)
        if ctx.as_json:
            emit_json(data)
        else:
            answers = ", ".join("%s %s" % (v["finding"], v["answer"]) for v in data["verdicts"])
            out("fix check of %s: %s" % (commit[:12], answers or data.get("reason") or data["status"]))
            for line in data["to_human"]:
                out("  %s" % line)
        if data["status"] == fix_check.BUDGET_SPENT:
            return ledger.EXIT_BUDGET_EXHAUSTED
        return EXIT_OK if data["status"] == fix_check.OK else EXIT_FAILED

    return _run_on(ctx, keys, since, conclude, act)
