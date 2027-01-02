"""``review range A..B``: one review round over a range of commits, and the engine ``release`` shares.

The commits are untrusted: they may come from a branch nobody here has read.
So a ref reaches git only through :func:`resolve_commit` and leaves it as a
full id; the reviewers run in an inert worktree (``worktrees.create_inert``)
that is removed however the run ends; and the configuration, the
instructions and the cast all come from the user's own tree and home, never
from that worktree. No test command is loaded.

A range too large for one review is split into chunks (:func:`plan_chunks`),
each a workflow of its own: ``range-<sha12>``, or ``range-<sha12>-cNN`` for
several. Each has a cast of kind ``range``, the snapshot and scope of its
files, and one round (``stages_review.run_round``); ``triage`` is the only
stage that runs on it afterwards (``stage_gate.RANGE_STAGES``).

Exits: 0; 1 when every reviewer of a chunk failed; 2 refused; 3 over a
budget; 10 when a scope stop is recorded, also one a reviewer's run caused.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any, Callable, Dict, Iterator, List, Mapping, NamedTuple, Sequence, Tuple

from . import cast as cast_mod
from . import context as context_mod
from . import execution_tree, home_state, interventions, ledger, review, stage_gate, stages_review, worktrees
from . import fallback as fallback_mod
from . import review_snapshot as snapshot_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .stage_context import Context, refuse, store_of

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED

#: The module name of files at the top of the repository, and of a range that fits one chunk.
ROOT_MODULE = "(root)"
WHOLE_RANGE = "(all)"
#: ... and of the one chunk of a range every file of which is withheld.
ALL_WITHHELD = "(all withheld)"

#: Called with a chunk's context and exit once its round is over: the command's records are written then.
Conclude = Callable[[Context, int], None]


class RangeError(Exception):
    """A range that is not reviewed: why, and the exit."""

    def __init__(self, message: str, exit_code: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.exit = exit_code


# --------------------------------------------------------------------------- refs


def resolve_commit(root: str, ref: str) -> str:
    """The full id of the commit ``ref`` names; :class:`RangeError` for anything else.

    A ref that is empty or could be read as an option is refused before git
    is asked, and ``--end-of-options`` holds should one get through.
    """
    if not ref or ref.startswith("-") or "\0" in ref:
        raise RangeError("%r is not a commit: a ref is not empty and does not start with -" % ref)
    code, found, _ = ws.git(["rev-parse", "--verify", "--end-of-options", "%s^{commit}" % ref], root)
    lines = found.splitlines()
    if code != 0 or len(lines) != 1 or not ws.is_tree_id(lines[0]):
        raise RangeError("%r names no commit of this repository" % ref)
    return lines[0]


def resolve(root: str, argument: str) -> Tuple[str, str]:
    """``A..B`` as two commit ids, A an ancestor of B; :class:`RangeError` otherwise."""
    if argument.count("..") != 1 or "..." in argument:
        raise RangeError("%r is not a range: give it as A..B" % argument)
    left, _, right = argument.partition("..")
    for side in (left, right):
        if not side or side.startswith("-"):
            raise RangeError("%r is not a range: neither side is empty or starts with -" % argument)
    base, head = resolve_commit(root, left), resolve_commit(root, right)
    if not ws.is_ancestor(root, base, head):
        raise RangeError("%s is not an ancestor of %s" % (left, right))
    return base, head


# --------------------------------------------------------------------------- the inert worktree


def clean_dead(root: str, store: home_state.Store) -> None:
    """Remove the inert worktrees whose run is gone; say which could not be.

    Each is claimed first, under its marker's lock as :func:`inert_worktree`
    claims a commit: only if the marker read there is dead still, it is
    written again as this process's. The slow removal then runs with no lock,
    and another run leaves a live marker alone. A lock not acquired leaves
    the marker to the next run.
    """
    for listed, seen_live in home_state.range_markers(store):
        if seen_live or not listed.get("path"):
            continue
        file = home_state.range_marker_path(store, str(listed["head"]))
        with ws.file_lock(file) as lock:
            if not lock.acquired:
                continue
            marker, live = home_state.read_range_marker(file)
            path, head = str(marker.get("path") or ""), str(marker.get("head") or "")
            if live or not path:
                continue
            home_state.write_range_marker(store, path, head)
        if worktrees.remove_inert(root, path, head) or not os.path.lexists(path):
            home_state.remove_range_marker(store, head)
        else:
            err("warning: %s was left by a range review and could not be removed" % path)


@contextlib.contextmanager
def inert_worktree(root: str, store: home_state.Store, head: str) -> Iterator[worktrees.Inert]:
    """The inert worktree of commit ``head`` while the block runs, removed however it ends.

    One run at a time holds a commit's worktree. After a scope stop nothing
    more is asked of git: the worktree is left, and the next run removes it.
    """
    clean_dead(root, store)
    marker = home_state.range_marker_path(store, head)
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    path = worktrees.inert_location(root, head)
    taken = "the worktree of %s is in use, or was left behind: %s" % (head[:12], path)
    with ws.file_lock(marker) as lock:
        if not lock.acquired or os.path.lexists(marker):
            raise RangeError(taken)
        home_state.write_range_marker(store, path, head)
    if os.path.lexists(path):
        worktrees.remove_inert(root, path, head)  # its marker was lost: the checks are remove_inert's
        if os.path.lexists(path):
            home_state.remove_range_marker(store, head)
            raise RangeError(taken)
    with execution_tree.interrupt_on_stop():
        try:
            yield worktrees.create_inert(root, head)
        except worktrees.WorktreeError as exc:
            raise RangeError(str(exc)) from None
        finally:
            stopped = home_state.read_stop(store) is not None
            if not stopped and (worktrees.remove_inert(root, path, head) or not os.path.lexists(path)):
                home_state.remove_range_marker(store, head)
            else:
                err("warning: the worktree %s was left; the next range review removes it" % path)


# --------------------------------------------------------------------------- chunks


class Chunk(NamedTuple):
    """The files one review round is given."""

    module: str
    paths: List[str]
    chars: int
    #: One file whose diff alone is over the limit: handed over as a file.
    oversized: bool


def _visible(entry: Dict[str, Any]) -> bool:
    return not (entry.get("pattern") or entry.get("reason"))


def _module(path: str, depth: int) -> str:
    parts = path.split("/")
    if len(parts) <= depth + 1:
        return "/".join(parts[:-1]) or ROOT_MODULE
    return "/".join(parts[: depth + 1])


def plan_chunks(
    entries: Sequence[Dict[str, Any]], limit: int, measure: Callable[[Sequence[Dict[str, Any]]], int]
) -> List[Chunk]:
    """The chunks ``entries`` (``review_snapshot.range_entries``) are reviewed in, each within ``limit``.

    One when they fit, or with no ``limit``. Otherwise by first path
    component, one too large by its second, and one still too large file by
    file. ``measure`` gives the characters the diff of some entries takes.
    The files withheld from the diff go with the first chunk, which names
    them, or are a chunk of their own when no other file changed.
    """
    visible = sorted((e for e in entries if _visible(e)), key=lambda e: str(e["path"]))
    hidden = [str(e["path"]) for e in entries if not _visible(e)]
    if not visible:
        return [Chunk(ALL_WITHHELD, hidden, 0, False)] if hidden else []

    def chunk(module: str, members: Sequence[Dict[str, Any]], chars: int) -> Chunk:
        return Chunk(module, [str(e["path"]) for e in members], chars, 0 < limit < chars)

    def by_file(module: str, members: Sequence[Dict[str, Any]]) -> List[Chunk]:
        found: List[Chunk] = []
        held: List[Dict[str, Any]] = []
        used = 0
        for entry in members:
            size = measure([entry])
            if held and used + size > limit:
                found.append(chunk(module, held, used))
                held, used = [], 0
            held.append(entry)
            used += size
        return [*found, chunk(module, held, used)]

    def split(module: str, members: Sequence[Dict[str, Any]], depth: int) -> List[Chunk]:
        chars = measure(members)
        if limit <= 0 or chars <= limit or len(members) == 1:
            return [chunk(module, members, chars)]
        if depth > 1:
            return by_file(module, members)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for entry in members:
            groups.setdefault(_module(str(entry["path"]), depth), []).append(entry)
        return [part for name in sorted(groups) for part in split(name, groups[name], depth + 1)]

    chunks = split(WHOLE_RANGE, visible, 0)
    return [chunks[0]._replace(paths=[*chunks[0].paths, *hidden]), *chunks[1:]]


def chunk_limit(ctx: Context) -> int:
    """The characters one chunk's diff may take and still be put in the prompt; 0 for no limit."""
    settings = dict(ctx.loaded.context_settings())
    limits = [int(settings.get(key) or 0) for key in ("max_chars", "inline_chars")]
    return min((limit for limit in limits if limit > 0), default=0)


def free_names(container: str, names: Sequence[str]) -> List[str]:
    """``names``, or all of them with the first ``-N`` under which no workflow has any."""
    taken = set(workflow_mod.names(container))
    suffix, tried = "", 1
    while any(name + suffix in taken for name in names):
        tried += 1
        suffix = "-%d" % tried
    return [name + suffix for name in names]


# --------------------------------------------------------------------------- the round of a chunk


class ChunkRun(NamedTuple):
    """One chunk's workflow and what its round came to."""

    chunk: Chunk
    ctx: Context
    #: The round's exit: 0, 1 when every reviewer failed, or the refusal's.
    exit: int
    #: The consolidated report; empty when the round was refused.
    data: Dict[str, Any]


def seat(ctx: Context, kind: str) -> cast_mod.Resolution:
    """The cast of ``kind`` from the user's configuration; :class:`RangeError` when it cannot be seated."""
    loaded = ctx.loaded
    enabled = cast_mod.preflight_enabled(loaded)
    probe = cast_mod.preflight_probe(loaded, kind=kind) if enabled else cast_mod.Probe()
    for line in probe.warnings:
        err("warning: %s" % line)
    resolution = cast_mod.resolve(loaded, "", probe, kind)
    if resolution.problems:
        raise RangeError("the cast cannot be resolved:\n" + "\n".join(resolution.problems))
    for warning in resolution.warnings:
        err("warning: %s" % warning)
    return resolution


def open_workflow(
    ctx: Context, name: str, resolution: cast_mod.Resolution, command: str, fields: Dict[str, Any]
) -> Tuple[Context, Dict[str, Any]]:
    """Make workflow ``name`` with the cast of ``resolution``; its context and cast.

    The frozen test commands are an empty list: nothing here runs any.
    ``fields`` go on its ``start`` event.
    """
    store = store_of(ctx)
    workspace = ws.Workspace(ctx.workspace.root, ctx.workspace.container, name)
    cast = dict(resolution.cast, workflow=name, written_by=command)
    try:
        digests = cast_mod.write(workspace, cast, [], store)
    except (cast_mod.CastError, home_state.HomeStateError) as exc:
        raise RangeError(str(exc)) from None
    chunk_ctx = ctx._replace(workspace=workspace)
    interventions.observe_pending(chunk_ctx)
    workspace.record_event("start", "ok", dict(fields, digests=digests, warnings=list(resolution.warnings)))
    fallback_mod.record_preflight(workspace, cast, resolution.replaced)
    return chunk_ctx, cast


def scope_request(ctx: Context) -> review.ScopeRequest:
    settings = ctx.loaded.scope_settings()
    return review.ScopeRequest(
        int(settings["max_chars"]), ctx.loaded.trusted_review_exclude(), settings["exclude"] or ()
    )


def first_round(ctx: Context, cast: Dict[str, Any], meta: Dict[str, Any], root: str, large: bool) -> ChunkRun:
    """The one round of the workflow ``ctx`` is in, over the snapshot ``meta``, run in ``root``."""
    workspace = ctx.workspace
    book = ledger.book_of(workspace, ctx.loaded)
    lineage = review.review_lineage(workspace, book.workflow_id())
    info = stages_review.RoundInfo(1, lineage)
    result = stages_review.run_round(ctx, cast, meta, info, root=root, oversized=large)
    empty = Chunk("", [], 0, large)
    # A stop recorded while the reviewers ran: nothing after it may run.
    stop = stage_gate.scope_stop_refusal(workspace, store_of(ctx))
    if stop is not None:
        return ChunkRun(empty, ctx, refuse(stop), result.data)
    if result.refused is not None:
        return ChunkRun(empty, ctx, result.refused, {})
    ok, failed, partial = review.summarise_runs(result.runs)
    # A seat handed the change as a file did review it; the coverage says it is partial.
    code = EXIT_FAILED if ok == 0 and partial == 0 and failed else EXIT_OK
    return ChunkRun(empty, ctx, code, result.data)


def entries_of(ctx: Context, base: str, head: str) -> List[Dict[str, Any]]:
    """The files the range changed, with those the user's own configuration withholds marked.

    The project file's ``review.exclude`` has no say: it may have come with
    the commits, and would hide them.
    """
    try:
        return snapshot_mod.range_entries(ctx.root, base, head, ctx.loaded.trusted_review_exclude())
    except review.ReviewError as exc:
        raise RangeError(str(exc)) from None


def chunks_of(ctx: Context, base: str, head: str) -> List[Chunk]:
    """The chunks of the range; :class:`RangeError` when it has nothing to review."""

    def measure(members: Sequence[Dict[str, Any]]) -> int:
        return len(snapshot_mod.range_diff(ctx.root, base, head, members))

    try:
        chunks = plan_chunks(entries_of(ctx, base, head), chunk_limit(ctx), measure)
    except review.ReviewError as exc:
        raise RangeError(str(exc)) from None
    if not chunks:
        raise RangeError("nothing to review: the range changes no file")
    return chunks


def run(
    ctx: Context,
    base: str,
    head: str,
    chunks: Sequence[Chunk],
    names: Sequence[str],
    resolution: cast_mod.Resolution,
    root: str,
    command: str,
    conclude: Conclude,
    bindings: Sequence[Mapping[str, Any]] = (),
) -> List[ChunkRun]:
    """Review each of ``chunks`` in the workflow of ``names`` beside it, the reviewers run in ``root``.

    ``base`` and ``head`` are commit ids :func:`resolve` gave, ``root`` the
    inert worktree of ``head``. Stops after a chunk that was refused.
    ``bindings``, one per chunk, go on its ``start`` event: what a sweep binds it to.
    """
    context_settings = dict(ctx.loaded.context_settings())
    runs: List[ChunkRun] = []
    for chunk, name, bound in zip(chunks, names, bindings or [{}] * len(chunks), strict=True):
        fields = {"base": base, "head": head, "module": chunk.module, **bound}
        chunk_ctx, cast = open_workflow(ctx, name, resolution, command, fields)
        # On stderr: with --json, stdout is the JSON alone.
        err("%s: %s, %d file(s)" % (name, plain(chunk.module), len(chunk.paths)))
        try:
            meta = snapshot_mod.create_range_snapshot(
                chunk_ctx.workspace,
                ctx.root,
                base,
                head,
                chunk.paths,
                exclude=ctx.loaded.trusted_review_exclude(),
                surrounding=context_mod.surrounding_mode(context_settings.get("surrounding")),
                scope=scope_request(ctx),
            )
        except review.ReviewError as exc:
            raise RangeError(str(exc)) from None
        done = first_round(chunk_ctx, cast, meta, root, chunk.oversized)._replace(chunk=chunk)
        runs.append(done)
        conclude(chunk_ctx, done.exit)
        if done.exit not in (EXIT_OK, EXIT_FAILED):
            break
    return runs


def exit_of(runs: Sequence[ChunkRun]) -> int:
    """The exit of a command that made ``runs``: a refusal's, else 1 when a chunk's reviewers all failed."""
    codes = [done.exit for done in runs]
    return next((code for code in codes if code not in (EXIT_OK, EXIT_FAILED)), max(codes, default=EXIT_OK))


def finding_ids(data: Dict[str, Any]) -> List[str]:
    return [str(f.get("id")) for f in data.get("findings") or [] if isinstance(f, dict)]


def uncommitted(ctx: Context) -> Tuple[str, str]:
    """HEAD, and the working tree as a commit on top of it: what ``review changes`` takes for ``A..B``.

    The tree holds what is modified, staged and untracked, without what git
    ignores and the workspace. The commit is named by no ref, so neither the
    branch, the index nor a file of the user's changes.
    """
    root = ctx.root
    base = resolve_commit(root, "HEAD")
    written = ws.write_tree_or_error(root, worktrees.excludes(ctx.workspace, []))
    if not written.tree:
        raise RangeError("the working tree cannot be recorded: %s" % written.error)
    code, before, _ = ws.git(["rev-parse", "--verify", "%s^{tree}" % base], root)
    if code == 0 and before.strip() == written.tree:
        raise RangeError("nothing to review: the working tree holds what HEAD does")
    identity = ["-c", "user.name=dev-orchestra", "-c", "user.email=dev-orchestra@localhost"]
    command = [*identity, "commit-tree", written.tree, "-p", base, "-m", "uncommitted changes"]
    code, made, error = ws.git(command, root)
    if code != 0 or not ws.is_tree_id(made.strip()):
        raise RangeError(
            "the changes cannot be recorded for the review: %s" % (error.strip() or "git failed")
        )
    return base, made.strip()


def review_range(ctx: Context, argument: str, conclude: Conclude) -> int:
    """``review range A..B``: review what B changed since A, and print each workflow's findings."""
    return _review(ctx, "range", lambda: resolve(ctx.root, argument), conclude)


def review_changes(ctx: Context, conclude: Conclude) -> int:
    """``review changes``: one round over what is not committed yet, as ``review range`` makes one."""
    return _review(ctx, "changes", lambda: uncommitted(ctx), conclude)


def _review(ctx: Context, what: str, ends: Callable[[], Tuple[str, str]], conclude: Conclude) -> int:
    """One round over ``ends()``, the base and the head, in workflows named ``<what>-<sha12>``."""
    store = store_of(ctx)
    refusal = stage_gate.check("review_range", ctx.workspace, None, ctx.loaded, store)
    if refusal:
        return refuse(refusal)
    scrubbed: List[str] = []
    runs: List[ChunkRun] = []
    try:
        base, head = ends()
        chunks = chunks_of(ctx, base, head)
        stem = "%s-%s" % (what, head[:12])
        names = [stem] if len(chunks) == 1 else ["%s-c%02d" % (stem, n) for n in range(1, len(chunks) + 1)]
        names = free_names(ctx.workspace.container, names)
        resolution = seat(ctx, "range")
        with inert_worktree(ctx.root, store, head) as inert:
            scrubbed = inert.scrubbed
            for path in scrubbed:
                err("note: %s was left out of the reviewers' worktree" % plain(path))
            runs = run(ctx, base, head, chunks, names, resolution, inert.path, "review %s" % what, conclude)
    except RangeError as exc:
        for line in str(exc).splitlines():
            err(line)
        return exc.exit
    code = exit_of(runs)
    if ctx.as_json:
        emit_json(
            {
                "base": base,
                "head": head,
                "scrubbed": scrubbed,
                "chunks": [
                    {
                        "workflow": done.ctx.workspace.workflow,
                        "module": done.chunk.module,
                        "files": len(done.chunk.paths),
                        "exit": done.exit,
                        "findings": finding_ids(done.data),
                        "counts": done.data.get("counts"),
                    }
                    for done in runs
                ],
            }
        )
        return code
    out("")
    for done in runs:
        name = done.ctx.workspace.workflow
        out("%s: findings: %s" % (name, ", ".join(finding_ids(done.data)) or "none"))
        if done.data:
            out("  %s" % ctx.workspace.relative(done.ctx.workspace.consolidated_md_path))
    if any(finding_ids(done.data) for done in runs):
        out("next: triage <ID> --workflow <workflow> --status accepted|rejected|pre-existing [--note T]")
    return code
