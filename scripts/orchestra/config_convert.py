"""Turning a 1.x configuration file into 2.0's, once, when a command first meets it.

Nothing else in the package knows a 1.x name: ``config`` refuses one as a key
it does not know. ``dispatch`` calls :func:`before_load` before it loads the
configuration, so what is loaded is already 2.0's. A project file is rewritten
where it is and its original kept beside it (``config_paths.kept_name``). 1.x's
global file is only read, and the converted one written to 2.0's place while
none is there. What could not be taken over is said, and is written at the top
of the new file.

Converting grants nothing: the result is read, checked and refused as any file is.
"""

from __future__ import annotations

import contextlib
import copy
import os
import re
import shutil
import stat
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from . import atomic_file, config_paths, home_state, miniyaml
from . import config as config_mod
from . import optimization as opt_mod
from . import workspace as ws
from .config_common import (
    CONFIG_VERSION,
    DEFAULT_WAIT_SECONDS,
    PROGRESS_WAIT_MAX,
    PROGRESS_WAIT_MIN,
    ROLES_KEY,
    role_key,
)
from .config_keys import get_path, names_role, pop_path, set_path
from .console import err, plain
from .execution import DELEGATED_ENV
from .roles import LAUNCHED

#: 1.x's config directory, beside 2.0's. Its environment variables are not read.
OLD_APP_DIR = "dev-orchestra"
OLD_VERSION = 1

#: How long a command waits for another one that converts, or for a ``config set``.
_LOCK_SECONDS = 5.0

# --------------------------------------------------------------------------- the 1.x names

#: ``(block, role)``: a role's own block, now an entry of ``roles:``.
ROLE_BLOCKS: Tuple[Tuple[str, str], ...] = (
    ("architect", "architect"),
    ("implementer", "implementer"),
    ("review_fixer", "fixer"),
    ("orchestrator", "fix_checker"),
)

#: ``(old, new)``, the value as it is.
RENAMED_KEYS: Tuple[Tuple[str, str], ...] = (("review.max_review_iterations", "review.code.max_iterations"),)

#: Keys whose value is worked out into another one's (:func:`_move`).
MOVED_KEYS = (
    "optimization.level",
    "progress.updates",
    "progress.interval_seconds",
    "design.require_approval",
)

#: What each level stood for in 1.x. Not ``optimization``'s table, which 2.0 may change.
MAX_FINDINGS_BY_LEVEL = {"aggressive": 4, "balanced": 6, "quality": 10}

#: The longest ``progress.interval_seconds`` 1.x took.
_INTERVAL_MAX = 3600
#: The wait ``progress.updates: false`` stands for: within a host's 600 s command limit, with a margin.
_UPDATES_OFF_WAIT = 540

_APPROVAL_LEVELS = (
    "gates.level is C unless set (an approver may approve a design when the bar clears); "
    "set it to B to approve every design yourself"
)

#: Every list of reviewer entries a file may hold.
REVIEWER_LISTS = (
    "reviewers",
    "reviewers_extra",
    "review.design.reviewers",
    "review.design.reviewers_extra",
)

_REMOVED_REVIEWER_KEYS = (
    ("when", "this seat now runs on every task; a dangerous change gets a security seat by the path rule"),
    ("high_risk_model", "a dangerous change runs its judging seats on opus by itself"),
    ("relevance", "a dangerous change always gets a security seat, by the path rule"),
)

_LIGHTENED = "a small plan over its cost limit gets lighter models by itself"
_EVERY_PERSPECTIVE = "a small change keeps every perspective it requires"
_RISK_JUDGED = "the path rules and the casting judge decide what is dangerous"
_UNITS_JUDGED = "the casting judge reads the plan's units"

#: ``(key, why)`` for each key 2.0 has nothing for. ``reviewers[].x`` is the key ``x`` of every entry.
REMOVED_KEYS: Tuple[Tuple[str, str], ...] = (
    *(("%s[].%s" % (entries, key), why) for key, why in _REMOVED_REVIEWER_KEYS for entries in REVIEWER_LISTS),
    *(("%s.model_tiers" % block, _LIGHTENED) for block, _role in ROLE_BLOCKS),
    ("optimization.auto_tier", _LIGHTENED),
    ("optimization.low_risk_max_files", _EVERY_PERSPECTIVE),
    ("optimization.low_risk_max_lines", _EVERY_PERSPECTIVE),
    ("optimization.skip_unneeded_roles", "the rules already decide which seats are added"),
    ("optimization.narrow_re_reviews", "a later review round already reads only the fix"),
    ("optimization.risk_judge", _RISK_JUDGED),
    ("design.resume", "each design run is a new session, given the plan and the findings"),
    ("workspace.stale_notice_days", "nothing reports quiet workflows any more"),
    ("review.start_before_tests", "a review always needs a passing test of the tree it reads"),
    ("risk_judge", _RISK_JUDGED),
    ("roles.judge_risk", _RISK_JUDGED),
    ("budgets.risk_judge", _RISK_JUDGED),
    ("run.timeout_seconds.risk_judge", _RISK_JUDGED),
    ("units_judge", _UNITS_JUDGED),
    ("roles.judge_units", _UNITS_JUDGED),
    ("budgets.units_judge", _UNITS_JUDGED),
    ("run.timeout_seconds.units_judge", _UNITS_JUDGED),
    ("run.timeout_seconds.orchestrator", "a fix check runs under review.timeout_seconds"),
    ("instructions.orchestrator", "the session follows its own instruction files, such as CLAUDE.md"),
)

_SETS_NOTHING = "it sets nothing"

# --------------------------------------------------------------------------- one file's mapping


class Converted(NamedTuple):
    """One file as 2.0 writes it, and what became of each 1.x name in it."""

    data: Dict[str, Any]
    #: ``old -> new``, a line apiece.
    changed: List[str]
    #: ``(key, why)`` for each key left out.
    dropped: List[Tuple[str, str]]


class Below(NamedTuple):
    """The global file that a project one is merged over."""

    data: Dict[str, Any]
    #: 1.x's own, which ``data`` may have been converted from.
    old: Dict[str, Any]

    def outranks(self, new: str) -> bool:
        """Whether the global file's own ``new`` beat, in 1.x, what a project file's old key stood for.

        One that conversion itself worked out from an old key did not: of
        two of those the project's won.
        """
        value = get_path(self.data, new)
        if value is None:
            return False
        if get_path(self.old, new) is not None:
            return True
        worked_out = copy.deepcopy(self.old)
        _move(worked_out, [], [], None)
        return get_path(worked_out, new) != value

    def silent(self) -> bool:
        """Whether 1.x's ``progress.updates: false``, which beat an interval, is still in force."""
        in_force = get_path(self.data, "progress.wait_seconds") is not None
        return in_force and get_path(self.old, "progress.updates") is False

    def interval(self) -> int:
        """The seconds between reports that 1.x's ``updates: false`` kept from counting."""
        seconds = get_path(self.old, "progress.interval_seconds")
        usable = type(seconds) is int and PROGRESS_WAIT_MIN <= seconds <= _INTERVAL_MAX
        return min(seconds, PROGRESS_WAIT_MAX) if usable else DEFAULT_WAIT_SECONDS


def is_old(data: Dict[str, Any]) -> bool:
    """Whether a file is 1.x's: it says so, or gives no version and uses a name only 1.x had."""
    if "version" in data:
        return type(data["version"]) is int and data["version"] == OLD_VERSION
    names = [block for block, _role in ROLE_BLOCKS]
    names += [old for old, _new in RENAMED_KEYS]
    names += [*MOVED_KEYS, *(key for key, _why in REMOVED_KEYS)]
    return any(_places(data, name) for name in names) or _design_auto(data)


def convert(data: Dict[str, Any], scope: str, below: Optional[Below] = None) -> Converted:
    """``data``, one file's mapping, as a 2.0 file of ``scope`` (``global`` or ``project``).

    The keys keep their order. Whatever ``validate`` refuses of the file,
    a project one being taken over ``below``, is left out, so the result adds
    no problem of its own.
    """
    found = copy.deepcopy(data)
    changed: List[str] = []
    dropped: List[Tuple[str, str]] = []
    for key, why in REMOVED_KEYS:
        block, _, last = key.rpartition(".")
        for name, holder in _places(found, key):
            del holder[last]
            dropped.append((name, why))
            if not holder and block and not block.endswith("[]"):
                pop_path(found, block)
    found = _seat_roles(found, changed, dropped)
    for old, new in RENAMED_KEYS:
        if _places(found, old) and not _blocked(found, new):
            if _places(found, new):
                dropped.append((old, "%s is set too, and wins" % new))
            else:
                set_path(found, new, get_path(found, old))
                changed.append("%s -> %s" % (old, new))
            pop_path(found, old)
    _move(found, changed, dropped, below)
    if _design_auto(found):
        set_path(found, "review.design.enabled", True)
        changed.append("review.design.enabled: auto -> true")

    version = found.pop("version", None)
    if version is not None and version != CONFIG_VERSION:
        changed.append("version: %s -> %d" % (version, CONFIG_VERSION))

    def whole(rest: Any) -> Dict[str, Any]:
        return {"version": CONFIG_VERSION, **rest}

    def alone(whole_file: Dict[str, Any]) -> List[str]:
        return _problems(whole_file, scope)

    problems_of = _project_problems(below.data) if below is not None else alone
    rest = _fitted(found, whole, "", problems_of, dropped)
    return Converted(whole({} if rest is _LEFT_OUT else rest), changed, dropped)


def _seat_roles(found: Dict[str, Any], changed: List[str], dropped: List[Tuple[str, str]]) -> Dict[str, Any]:
    """``found`` with each role's block moved to its entry of ``roles:``, put where the first one was."""
    written = found.get(ROLES_KEY)
    if written is not None and not isinstance(written, dict):
        return found  # left to the check, which names what is wrong with it; the blocks go with it
    roles = dict(written or {})
    result: Dict[str, Any] = {}
    for key, value in found.items():
        role = dict(ROLE_BLOCKS).get(key)
        if role is None:
            result[key] = roles if key == ROLES_KEY else value
            continue
        if names_role(found, role_key(role)):
            dropped.append((key, "%s is set too, and wins" % role_key(role)))
        elif not names_role(found, key):
            dropped.append((key, _SETS_NOTHING))
        else:
            roles[role] = value
            result.setdefault(ROLES_KEY, roles)
            changed.append("%s -> %s" % (key, role_key(role)))
    return result


def _move(
    found: Dict[str, Any], changed: List[str], dropped: List[Tuple[str, str]], below: Optional[Below]
) -> None:
    """Work ``MOVED_KEYS`` out into the settings that took their place, in ``found``."""

    def settle(old: str, new: str, value: Any, why: str = "") -> None:
        """``old`` becomes ``value`` at ``new``, or is left out: for ``why``, or as ``new`` is set."""
        if not _places(found, old):
            return
        said = get_path(found, old)
        if said is None:
            why = _SETS_NOTHING
        elif not why and get_path(found, new) is not None:
            why = "%s is set too, and wins" % new
        elif not why and below is not None and below.outranks(new):
            why = "%s is set in the global file, and wins" % new
        if not why and _blocked(found, new):
            return  # the check names what is wrong with the parent
        pop_path(found, old)
        if why:
            dropped.append((old, why))
            return
        set_path(found, new, value)
        changed.append("%s: %s -> %s: %s" % (old, _shown(said), new, value))

    level = get_path(found, "optimization.level")
    word = level.strip().lower() if isinstance(level, str) else ""
    cap = MAX_FINDINGS_BY_LEVEL.get(word, MAX_FINDINGS_BY_LEVEL[opt_mod.DEFAULT_LEVEL])
    settle("optimization.level", "review.max_findings", cap)

    updates = get_path(found, "progress.updates")
    on, wait_for = "a report after every wait is what 2.0 does", _UPDATES_OFF_WAIT
    if updates is False:
        on = ""
    elif updates is True and below is not None and below.silent():
        if get_path(found, "progress.interval_seconds") is None:
            on, wait_for = "", below.interval()  # the global file's wait stands for its ``updates: false``
    settle("progress.updates", "progress.wait_seconds", wait_for, on)

    seconds = get_path(found, "progress.interval_seconds")
    usable = type(seconds) is int and PROGRESS_WAIT_MIN <= seconds <= _INTERVAL_MAX
    why = "" if usable else "must be an integer from %d to %d" % (PROGRESS_WAIT_MIN, _INTERVAL_MAX)
    if not why and updates is None and below is not None and below.silent():
        why = "progress.updates is false in the global file, and wins"
    wait = min(seconds, PROGRESS_WAIT_MAX) if usable else None
    settle("progress.interval_seconds", "progress.wait_seconds", wait, why)

    why = "" if get_path(found, "design.require_approval") is True else _APPROVAL_LEVELS
    if below is not None:
        why = "only the global file sets it, as gates.level: " + _APPROVAL_LEVELS
    settle("design.require_approval", "gates.level", "B", why)


def _design_auto(data: Dict[str, Any]) -> bool:
    value = get_path(data, "review.design.enabled")
    return isinstance(value, str) and value.strip().lower() == "auto"


def _places(data: Dict[str, Any], key: str) -> List[Tuple[str, Dict[str, Any]]]:
    """``(name, the mapping that holds it)`` for each place ``data`` sets ``key``, null included."""
    *parents, last = key.split(".")
    nodes: List[Tuple[str, Any]] = [("", data)]
    for part in parents:
        name = part.removesuffix("[]")
        found: List[Tuple[str, Any]] = []
        for path, node in nodes:
            child = node.get(name) if isinstance(node, dict) else None
            if name == part:
                found.append((path + name + ".", child))
            elif isinstance(child, list):
                found.extend(("%s%s[%d]." % (path, name, i), entry) for i, entry in enumerate(child))
        nodes = found
    return [(path + last, node) for path, node in nodes if isinstance(node, dict) and last in node]


def _blocked(data: Dict[str, Any], dotted: str) -> bool:
    """True when a parent of ``dotted`` is set to something other than a mapping."""
    node: Any = data
    for part in dotted.split(".")[:-1]:
        node = node.get(part)
        if node is None:
            return False
        if not isinstance(node, dict):
            return True
    return False


# --------------------------------------------------------------------------- leaving out what is refused

_LEFT_OUT: Any = object()

_ROLE_PATHS = tuple(map(role_key, LAUNCHED))

#: Keys of one mapping that others are checked against, so they are taken first.
_FIRST = ("id", "provider", "family")


def _project_problems(below: Dict[str, Any]) -> Callable[[Dict[str, Any]], List[str]]:
    """What a project file brings that ``validate`` refuses, over ``below``, the global file.

    What the global file has wrong by itself does not count, unless the project file has it wrong too.
    """
    known = set(_problems({}, "project", below))

    def brought(data: Dict[str, Any]) -> List[str]:
        found = _problems(data, "project", below)
        alone = _problems(data, "project") if known.intersection(found) else []
        return [problem for problem in found if problem not in known or problem in alone]

    return brought


def _problems(data: Dict[str, Any], scope: str, below: Optional[Dict[str, Any]] = None) -> List[str]:
    """What ``validate`` refuses of one file of ``scope``, whatever CLI is installed.

    A project file is taken over ``below``, the global one, when it is given.
    """
    layers = (data, {}) if scope == "global" else (below or {}, data)
    composed, fit, _preset, _source = config_mod.compose(*layers, installed=())
    return config_mod.validate(
        composed,
        global_layer=layers[0],
        project_layer=layers[1],
        origins=fit.origins,
        design_origins=fit.design_origins,
    )


def _fitted(
    value: Any,
    whole: Callable[[Any], Dict[str, Any]],
    path: str,
    problems_of: Callable[[Dict[str, Any]], List[str]],
    dropped: List[Tuple[str, str]],
) -> Any:
    """``value`` less what makes ``whole(value)``, the file holding it at ``path``, invalid.

    A mapping is taken key by key and a reviewer list entry by entry, each
    added to what was already taken, and what is refused goes to ``dropped``
    with the reason. ``_LEFT_OUT`` when nothing of ``value`` is left.
    """
    problems = problems_of(whole(value))
    if not problems:
        return value
    if isinstance(value, dict) and path in _ROLE_PATHS and value.get("provider") is not None:
        # The model and the options were written for that provider: none goes to another.
        refused = problems_of(whole({"provider": value["provider"]}))
        if refused:
            dropped.append((path, _reason(refused[0], path)))
            return _LEFT_OUT
    if isinstance(value, dict) and value and not problems_of(whole({})):
        return _fitted_mapping(value, {}, whole, path, problems_of, dropped)
    if isinstance(value, list) and path in REVIEWER_LISTS:
        taken: List[Any] = []
        for index, entry in enumerate(value):
            name = "%s[%d]" % (path, index)

            def grown(item: Any, before: List[Any] = taken) -> Dict[str, Any]:
                return whole([*before, item])

            seat = entry
            if isinstance(entry, dict):
                seat = {key: entry[key] for key in ("id", "provider") if key in entry}
            refused = problems_of(grown(seat))
            if refused:
                dropped.append((name, _reason(refused[0], name)))
            elif isinstance(entry, dict):
                taken.append(_fitted_mapping(entry, seat, grown, name, problems_of, dropped))
        return taken or _LEFT_OUT
    dropped.append((path, _reason(problems[0], path)))
    return _LEFT_OUT


def _fitted_mapping(
    value: Dict[Any, Any],
    taken: Dict[Any, Any],
    whole: Callable[[Any], Dict[str, Any]],
    path: str,
    problems_of: Callable[[Dict[str, Any]], List[str]],
    dropped: List[Tuple[str, str]],
) -> Any:
    """:func:`_fitted` of a mapping's keys, onto those already ``taken``."""
    for key in sorted(value, key=lambda key: key not in _FIRST):
        if key in taken:
            continue

        def grown(item: Any, name: Any = key) -> Dict[str, Any]:
            return whole({**taken, name: item})

        if path == config_mod.TESTS_REPOSITORIES:
            name = "%s[%s]" % (path, key)
        else:
            name = "%s.%s" % (path, key) if path else str(key)
        kept = _fitted(value[key], grown, name, problems_of, dropped)
        if kept is not _LEFT_OUT:
            taken[key] = kept
    return {key: taken[key] for key in value if key in taken} or _LEFT_OUT


def _reason(problem: str, path: str) -> str:
    """``validate``'s ``problem`` less the place it names, which is said before it."""
    head, sep, rest = problem.partition(": ")
    place = re.sub(r" in the \w+ file$", "", head)
    if sep and (path.startswith(place) or re.fullmatch(r"[\w.]+\[\d+\]", place)):
        return rest
    return problem.removeprefix(path + " ")


# --------------------------------------------------------------------------- the files


class _Refused(Exception):
    """Why a file is not converted."""


def _global_below() -> Below:
    """The global file in force, and 1.x's own where that one may have come from it."""
    path, source = config_paths.global_config_path(), old_global_path()
    data = config_mod.read_layer_file(path, "global") if os.path.isfile(path) else {}
    old: Dict[str, Any] = {}
    if data and not os.environ.get(config_paths.CONFIG_ENV) and os.path.isfile(source):
        with contextlib.suppress(config_mod.ConfigError):
            old = config_mod.read_config_file(source)
    return Below(data, old)


def old_global_path() -> str:
    """Where 1.x keeps its global file when nothing moves it."""
    return os.path.join(config_paths.user_config_base(), OLD_APP_DIR, "config.yaml")


def _pending_global() -> str:
    """1.x's global file when 2.0 has none and looks where it does by default; "" otherwise."""
    if os.environ.get(config_paths.CONFIG_ENV) or os.path.lexists(config_paths.global_config_path()):
        return ""
    path = old_global_path()
    return path if os.path.isfile(path) and os.path.getsize(path) else ""


def pending_project(start: str) -> str:
    """The project file in force at ``start`` when it is 1.x's; "" otherwise.

    One that cannot be read is the loader's to report. Outside a repository
    nothing is rewritten: the file found there is no project's.
    """
    path = config_paths.find_project_config(start) if config_paths.repository_root(start) else None
    try:
        return path if path and is_old(config_mod.read_config_file(path)) else ""
    except config_mod.ConfigError:
        return ""


def before_load(start: str) -> str:
    """Convert what a command run from ``start`` would load; why it must not go on, or "".

    Only a project file ends the command, as it cannot be loaded as it is. A
    global file that cannot be converted is said, and the command goes on
    without one. A role's own process converts nothing, and nothing changes
    while a guarded run is live in this repository or a scope stop is recorded.
    """
    if os.environ.get(DELEGATED_ENV):
        return ""
    project, old_global = pending_project(start), _pending_global()
    if not project and not old_global:
        return ""
    store = home_state.Store(home_state.home_dir(), "")
    if config_paths.repository_root(start):
        try:
            store = home_state.open_store(start)
        except home_state.HomeStateError as exc:
            return _not_yet(project, str(exc)) if project else ""
        if home_state.read_stop(store):
            if project:
                err(
                    _not_yet(project, "a scope stop is recorded")
                    + ". To clear the stop first, move the file away until then"
                )
            else:
                err(_not_yet(old_global, "a scope stop is recorded"))
            return ""
        live = home_state.live_markers(store)
        if live:
            why = "a run is live in this repository (%s, pid %s); it is converted once that ended" % (
                live[0].get("stage"),
                live[0].get("pid"),
            )
            if project:
                return _not_yet(project, why)
            err(_not_yet(old_global, why))
            return ""
    try:
        with ws.owned_lock(home_state.config_lock_path(store), timeout=_LOCK_SECONDS) as lock:
            if not lock.acquired:
                return _not_yet(
                    project or old_global, "another command is changing the configuration: try again"
                )
            # Asked again: another command may have converted either before the lock was held.
            old_global = _pending_global()
            if old_global:
                try:
                    _convert_global(old_global)
                except _Refused as exc:
                    err(_not_yet(old_global, str(exc)))
            project = pending_project(start)
            if project:
                try:
                    _convert_project(project, str(config_paths.repository_root(start)))
                except _Refused as exc:
                    return _not_yet(project, str(exc))
    except OSError as exc:
        return _not_yet(project or old_global, str(exc))
    return ""


def _not_yet(path: str, why: str) -> str:
    return _line("%s is a 1.x configuration file and was not converted: %s" % (path, why))


def _convert_global(source: str) -> None:
    target = config_paths.global_config_path()
    try:
        data = config_mod.read_config_file(source)
        if not data:
            return
        converted = convert(data, "global")
        # No more open than the original, which may be the user's alone, at any moment.
        mode = stat.S_IMODE(os.stat(source).st_mode) & 0o666 | stat.S_IRUSR | stat.S_IWUSR
        config_mod.write_config_text(target, _rendered(target, converted, "global"), mode=mode)
    except (config_mod.ConfigError, OSError) as exc:
        why = str(exc).removeprefix(source + ": ")
        raise _Refused("%s. Going on without it" % why) from None
    _say(
        converted,
        "1.x's global configuration was converted to 2.0's: %s" % config_mod.shown_location(target),
        "the original is unchanged: %s" % config_mod.shown_location(source),
        _comments(source),
    )


def _convert_project(path: str, root: str) -> None:
    """Rewrite the project file at ``path``, its original kept beside it first."""
    name = os.path.basename(path)
    kept = os.path.join(os.path.dirname(path), config_paths.kept_name(name))
    # A branch can commit a link, and the write would follow it.
    if os.path.islink(path) or os.path.islink(kept):
        raise _Refused("%s is a link: make it a file" % (path if os.path.islink(path) else kept))
    if not ws.inside_root(os.path.realpath(path), os.path.realpath(root)):
        raise _Refused("a link takes it out of the repository")
    if not os.access(path, os.W_OK):
        raise _Refused("it is read-only")
    made = False
    original: Optional[bytes] = None
    try:
        with open(path, "rb") as handle:
            original = handle.read()
        converted = convert(config_mod.read_config_file(path), "project", _global_below())
        text = _rendered(path, converted, "project")
        comments = _comments(path)
        before = atomic_file.current_bytes(kept)
        if before is not None and before != original:
            raise _Refused("its original goes to %s, which holds something else: move it away" % kept)
        if before is None:
            atomic_file.write(kept, original, durable=True, expected=None)
            made = True
            shutil.copymode(path, kept)
        if atomic_file.current_bytes(path) != original:
            raise _Refused("it changed meanwhile: try again")
        config_mod.write_config_text(path, text, expected=original)
    except (_Refused, config_mod.ConfigError, OSError, atomic_file.Raced) as exc:
        if made and atomic_file.current_bytes(path) == original:
            os.remove(kept)
        if isinstance(exc, atomic_file.Raced):
            raise _Refused("it changed meanwhile: try again") from None
        raise exc if isinstance(exc, _Refused) else _Refused(str(exc)) from None
    _say(
        converted,
        "the project file was converted from 1.x's to 2.0's: %s" % path,
        "1.x cannot read it any more. The original is kept as %s; put it back in its place to use 1.x"
        % os.path.basename(kept),
        comments,
    )


def _rendered(path: str, converted: Converted, scope: str) -> str:
    """The text of the converted file, with what was left out under its header; JSON has no place for it."""
    # A project file may be committed: the place of this user's adapters is none of its business.
    private = "; " + config_paths.user_providers_hint()
    notes = "".join(
        "%s%s\n" % (config_mod.NOT_TAKEN_OVER, _line("%s: %s" % (key, why.replace(private, ""))))
        for key, why in converted.dropped
    )
    return config_mod.render_config_file(path, converted.data, scope, notes)


def _comments(path: str) -> bool:
    """Whether the file holds a comment of the user's, which is not taken over."""
    with open(path, encoding="utf-8-sig") as handle:
        return miniyaml.has_comments(config_mod.strip_tool_header(handle.read()))


def _say(converted: Converted, what: str, original: str, comments: bool) -> None:
    """Say on stderr what was converted, so ``--json`` prints only its own."""
    err(_line(what))
    err("  " + _line(original))
    for line in converted.changed:
        err("  changed: " + _line(line))
    for key, why in converted.dropped:
        err("  not taken over: " + _line("%s: %s" % (key, why)))
    if comments:
        err("  not taken over: its comments")


def _shown(value: Any) -> str:
    return {True: "true", False: "false"}[value] if isinstance(value, bool) else str(value)


def _line(text: str) -> str:
    """``text`` as one printable line with no secret in it."""
    return plain(ws.redact(text))
