"""Reading and writing a configuration by dotted path, such as ``reviewers[0].role``.

``config`` re-exports its public names.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, NamedTuple, Sequence, Tuple

from . import miniyaml
from . import optimization as opt_mod
from .config_common import (
    FIX_CHECKER_KEY,
    KNOWN_ROLES,
    PROGRESS_WAIT_MAX,
    ROLES_ENTRY_KEYS,
    ROLES_KEY,
    ConfigError,
    default_config,
    progress_seconds,
)
from .roles import LAUNCHED

#: ``(old, new)`` for each key that moved. The old name is still read from a
#: file, as the new one, whenever the same file does not set the new one.
RENAMED_KEYS: Tuple[Tuple[str, str], ...] = (("review.max_review_iterations", "review.code.max_iterations"),)

#: ``(old, new)`` for each old key whose new value is worked out from both files
#: together (``settle_moved``): read whenever neither file sets the new one.
MOVED_KEYS: Tuple[Tuple[str, str], ...] = (
    ("optimization.level", "review.max_findings"),
    ("progress.interval_seconds", "progress.wait_seconds"),
    ("progress.updates", "progress.wait_seconds"),
)

#: The longest ``progress.interval_seconds`` a file could set.
_INTERVAL_MAX = 3600

#: The wait an old ``progress.updates: false`` stands for: no report is wanted,
#: so it is as long as a host's 600 s command limit allows with a margin, and
#: below the default stuck notice.
_UPDATES_OFF_WAIT = 540

#: The 1.x block that seats the fix checker. Its provider and model are read as
#: ``FIX_CHECKER_KEY``, which takes no options: those are kept apart
#: (``fix_checker_options``).
OLD_FIX_CHECKER = "orchestrator"

#: Every list of reviewer entries a file may hold, as ``REMOVED_KEYS`` names its entries.
_REVIEWER_ENTRIES = (
    "reviewers[]",
    "reviewers_extra[]",
    "review.design.reviewers[]",
    "review.design.reviewers_extra[]",
)

#: ``(key, why)`` for each key a reviewer entry no longer has.
_REMOVED_REVIEWER_KEYS = (
    ("when", "this seat now runs on every task; a dangerous change gets a security seat by the path rule"),
    ("high_risk_model", "a dangerous change runs its judging seats on opus by itself"),
    ("relevance", "a dangerous change always gets a security seat, by the path rule"),
)

_LIGHTENED = "a small plan over its cost limit gets lighter models by itself"
_EVERY_PERSPECTIVE = "a small change keeps every perspective it requires"
_RISK_JUDGED = "the path rules and the casting judge decide what is dangerous"
_UNITS_JUDGED = "the casting judge reads the plan's units"

#: ``(key, why)`` for each key that no longer has an effect. A file may still
#: set one, to any value: it is left out before anything reads the file, and
#: said. ``reviewers[].x`` is the key ``x`` of every entry of that list.
REMOVED_KEYS: Tuple[Tuple[str, str], ...] = (
    *(("%s.%s" % (entry, key), why) for key, why in _REMOVED_REVIEWER_KEYS for entry in _REVIEWER_ENTRIES),
    *(("%s.model_tiers" % block, _LIGHTENED) for block in (OLD_FIX_CHECKER, *KNOWN_ROLES)),
    ("optimization.auto_tier", _LIGHTENED),
    ("optimization.low_risk_max_files", _EVERY_PERSPECTIVE),
    ("optimization.low_risk_max_lines", _EVERY_PERSPECTIVE),
    ("optimization.skip_unneeded_roles", "the rules already decide which seats are added"),
    ("optimization.narrow_re_reviews", "a later review round already reads only the fix"),
    ("design.resume", "each design run is a new session, given the plan and the findings"),
    ("workspace.stale_notice_days", "nothing reports quiet workflows any more"),
    ("review.start_before_tests", "a review always needs a passing test of the tree it reads"),
    ("optimization.risk_judge", _RISK_JUDGED),
    ("risk_judge", _RISK_JUDGED),
    ("roles.judge_risk", _RISK_JUDGED),
    ("budgets.risk_judge", _RISK_JUDGED),
    ("run.timeout_seconds.risk_judge", _RISK_JUDGED),
    ("units_judge", _UNITS_JUDGED),
    ("roles.judge_units", _UNITS_JUDGED),
    ("budgets.units_judge", _UNITS_JUDGED),
    ("run.timeout_seconds.units_judge", _UNITS_JUDGED),
    ("run.timeout_seconds.%s" % OLD_FIX_CHECKER, "a fix check runs under review.timeout_seconds"),
    ("instructions.%s" % OLD_FIX_CHECKER, "the session follows its own instruction files, such as CLAUDE.md"),
)

#: ``(1.x block, role)``: the roles a file may name either way, as a block of its own or under ``roles:``.
ROLE_SPELLINGS: Tuple[Tuple[str, str], ...] = (
    ("architect", "architect"),
    ("implementer", "implementer"),
    ("review_fixer", "fixer"),
    (OLD_FIX_CHECKER, "fix_checker"),
)


def current_name(dotted: str) -> str:
    """``dotted``, or the name it was renamed to."""
    for old, new in RENAMED_KEYS:
        if dotted == old:
            return new
    return dotted


def renamed_in(layer: Dict[str, Any]) -> List[Tuple[str, str, bool]]:
    """``(old, new, both_set)`` for each old name ``layer`` still uses.

    ``both_set`` is true when the same layer sets the new name too, so the
    old one is ignored. An old name whose new parent is not a mapping is left
    out: it is not read at all, and ``validate`` reports that parent.
    """
    found = []
    for old, new in RENAMED_KEYS:
        if _present(layer, old) and not _blocked(layer, new):
            found.append((old, new, _present(layer, new)))
    return found


def with_current_names(layer: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of ``layer`` with each old name moved to its new one.

    The new name wins when both are set, even to null; the old one is dropped
    either way. A null parent of the new name counts as absent. A parent that
    is set to anything else but a mapping leaves the layer as it is, for
    ``validate`` to refuse.
    """
    result = copy.deepcopy(layer)
    for old, new in RENAMED_KEYS:
        if not _present(result, old) or _blocked(result, new):
            continue
        if not _present(result, new):
            set_path(result, new, get_path(result, old))
        pop_path(result, old)
    return result


def removed_in(layer: Dict[str, Any]) -> List[Tuple[str, str]]:
    """``(key, why)`` for each removed key ``layer`` still sets, a list entry's with its index."""
    return [(name, why) for key, why in REMOVED_KEYS for name, _holder in _places(layer, key)]


def without_removed(layer: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of ``layer`` with every key of ``REMOVED_KEYS`` left out.

    A block that held nothing else goes too: an empty ``risk_judge`` would be
    refused for having no provider. A reviewer entry stays, as its place counts.
    """
    result = copy.deepcopy(layer)
    for key, _why in REMOVED_KEYS:
        block, _, last = key.rpartition(".")
        for _name, holder in _places(result, key):
            del holder[last]
            if not holder and not block.endswith("[]"):
                pop_path(result, block)
    return result


def normalised(layer: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of one ``layer``, taken alone, as everything but the version check reads it."""
    return normalised_layers(layer, {})[0]


def normalised_layers(
    global_layer: Dict[str, Any], project_layer: Dict[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Copies of the two files as everything but the version check reads them.

    Each old name is moved to its new one, and the removed keys are left out,
    as is an entry of ``roles:`` that seats nobody (``names_role``). The keys
    of ``MOVED_KEYS`` are settled over both files, and the value goes to the
    file whose key decided it. When the two files name the fix checker in
    different spellings, the project's entry displaces the global one whole.
    """
    read = [without_removed(layer) for layer in (global_layer, project_layer)]
    spelled = [fix_checker_spelling(layer) for layer in read]
    moved = settle_moved(*read)
    read = [_with_fix_checker(with_current_names(layer)) for layer in read]
    for layer in read:
        # Only a role's own name: any other one is ``validate``'s to refuse.
        for role in LAUNCHED:
            if not names_role(layer, "%s.%s" % (ROLES_KEY, role)):
                pop_path(layer, "%s.%s" % (ROLES_KEY, role))
        for old, _new in MOVED_KEYS:
            pop_path(layer, old)
    for new, found in moved.items():
        layer = read[0] if found.layer == "global" else read[1]
        if found.old and not _blocked(layer, new):
            set_path(layer, new, found.value)
    if spelled[1] and spelled[0] and spelled[0] != spelled[1]:
        pop_path(read[0], FIX_CHECKER_KEY)
    return read[0], read[1]


class Moved(NamedTuple):
    """What a key of ``MOVED_KEYS`` comes to over both files."""

    #: None when neither file decides it: the default stands.
    value: Any
    #: The old key that decided it; "" when a file sets the new one, or no old one says anything.
    old: str
    #: ``global`` or ``project``: the file that decided it; "" for the default.
    layer: str


def settle_moved(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> Dict[str, Moved]:
    """``review.max_findings`` and ``progress.wait_seconds`` as the two files give them, by key.

    The new key in either file decides. Else the old ones do, the project's
    over the global one's: ``progress.updates: false`` before
    ``progress.interval_seconds``, since together they never meant one wait
    per file. An unknown level is the default one's cap, and an interval
    nothing could use the default wait: an old key refuses nothing.
    """
    layers = (("project", project_layer), ("global", global_layer))

    def first(key: str) -> Tuple[Any, str]:
        return next(
            ((get_path(layer, key), name) for name, layer in layers if get_path(layer, key) is not None),
            (None, ""),
        )

    def settled(new: str, *old: Tuple[str, Any, str]) -> Moved:
        value, layer = first(new)
        if value is not None:
            return Moved(value, "", layer)
        return next(
            (Moved(value, key, layer) for key, value, layer in old if value is not None),
            Moved(None, "", ""),
        )

    level, level_layer = first("optimization.level")
    cap = None if level is None else opt_mod.MAX_FINDINGS_BY_LEVEL[opt_mod.normalise_level(level)]
    updates, updates_layer = first("progress.updates")
    interval, interval_layer = first("progress.interval_seconds")
    seconds = progress_seconds(interval, _INTERVAL_MAX)
    return {
        "review.max_findings": settled("review.max_findings", ("optimization.level", cap, level_layer)),
        "progress.wait_seconds": settled(
            "progress.wait_seconds",
            ("progress.updates", _UPDATES_OFF_WAIT if updates is False else None, updates_layer),
            (
                "progress.interval_seconds",
                None if seconds is None else min(seconds, PROGRESS_WAIT_MAX),
                interval_layer,
            ),
        ),
    }


def fix_checker_spelling(layer: Dict[str, Any]) -> str:
    """The key ``layer`` seats the fix checker by, or "": a block with options alone seats nobody."""
    if names_role(layer, FIX_CHECKER_KEY):
        return FIX_CHECKER_KEY
    return OLD_FIX_CHECKER if _names_seat(_old_seat(layer)) else ""


def _old_seat(layer: Dict[str, Any]) -> Any:
    """What ``layer``'s old block says of the seat: its provider and model, or a value that is no mapping."""
    block = layer.get(OLD_FIX_CHECKER)
    if not isinstance(block, dict):
        return block
    return {key: block[key] for key in ROLES_ENTRY_KEYS if key in block}


def _with_fix_checker(layer: Dict[str, Any]) -> Dict[str, Any]:
    """``layer``, changed in place, with its old block's seat at ``FIX_CHECKER_KEY`` unless that is set."""
    if fix_checker_spelling(layer) == OLD_FIX_CHECKER and not _blocked(layer, FIX_CHECKER_KEY):
        set_path(layer, FIX_CHECKER_KEY, _old_seat(layer))
    layer.pop(OLD_FIX_CHECKER, None)
    return layer


def sets_fix_checker(layer: Dict[str, Any]) -> bool:
    """Whether a file, as written, sets any field of the fix checker, in either spelling."""
    layer = without_removed(layer)
    return names_role(layer, OLD_FIX_CHECKER) or names_role(layer, FIX_CHECKER_KEY)


class FixCheckerOptions(NamedTuple):
    """The options the fix checker runs with, which only its 1.x block can hold."""

    #: The options, or what a file wrote in their place, for ``validate`` to refuse.
    values: Any
    #: ``global`` or ``project`` for each key of ``values``: the file it came from.
    layers: Dict[str, str]


def changes_fix_checker_provider(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> bool:
    """Whether the project's 1.x block names another provider than the global one's options were written for.

    A global block that names none wrote them for the default's.
    """
    provider = OLD_FIX_CHECKER + ".provider"
    below, chosen = get_path(global_layer, provider), get_path(project_layer, provider)
    if below is None:
        below = get_path(default_config(), FIX_CHECKER_KEY + ".provider")
    return chosen is not None and chosen != below


def fix_checker_options(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> FixCheckerOptions:
    """The fix checker's options, from the two files as written: the project's over the global one's.

    Empty when the file whose ``FIX_CHECKER_KEY`` is in force wrote that name
    itself: what the old block says was not written for that entry. The global
    options go too when the project's block changes the provider.
    """
    layers = (("global", without_removed(global_layer)), ("project", without_removed(project_layer)))
    seated = [spelling for _name, layer in layers for spelling in [fix_checker_spelling(layer)] if spelling]
    if seated and seated[-1] == FIX_CHECKER_KEY:
        return FixCheckerOptions({}, {})
    if changes_fix_checker_provider(global_layer, project_layer):
        layers = layers[1:]
    values: Dict[str, Any] = {}
    origins: Dict[str, str] = {}
    for name, layer in layers:
        block = layer.get(OLD_FIX_CHECKER)
        written = block.get("options") if isinstance(block, dict) else None
        if written is None or names_role(layer, FIX_CHECKER_KEY):
            continue
        if not isinstance(written, dict):
            return FixCheckerOptions(written, {})
        given = {key: value for key, value in written.items() if value is not None}
        values.update(copy.deepcopy(given))
        origins.update(dict.fromkeys(given, name))
    return FixCheckerOptions(values, origins)


def moved_in(layer: Dict[str, Any]) -> List[Tuple[str, str]]:
    """``(old, new)`` for each key of ``MOVED_KEYS`` that ``layer`` still sets."""
    return [(old, new) for old, new in MOVED_KEYS if _present(layer, old)]


def _places(layer: Dict[str, Any], key: str) -> List[Tuple[str, Dict[str, Any]]]:
    """``(name, the mapping that holds it)`` for each place ``layer`` sets ``key``."""
    *parents, last = key.split(".")
    nodes: List[Tuple[str, Any]] = [("", layer)]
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


def names_role(layer: Dict[str, Any], key: str) -> bool:
    """Whether ``layer`` seats a role at ``key``, one of its spellings.

    Null, ``{}`` and a block of nothing but those seat nobody: a null keeps
    the value below it. A null ``model.effort`` counts, as it undoes one.
    """
    return _names_seat(get_path(layer, key))


def _names_seat(entry: Any) -> bool:
    """``names_role`` for what is written at the key."""
    return _holds_value(entry) or _present(entry, "model.effort")


def _holds_value(node: Any) -> bool:
    if isinstance(node, dict):
        return any(_holds_value(value) for value in node.values())
    return node is not None


def drop_old_names(layer: Dict[str, Any], written: str) -> None:
    """Remove from ``layer``, in place, each old name that a write of ``written`` replaced.

    That is each old name whose new one is ``written`` or lies under it, and
    which the write left set, so a write of ``review.code`` that sets
    ``max_iterations`` clears ``review.max_review_iterations`` too. The file
    then sets the new name, and an old one there would only be ignored. A
    write that leaves the new name unset keeps the old one, still read as it.
    """
    for old, new in RENAMED_KEYS:
        if (new == written or new.startswith(written + ".")) and _present(layer, new):
            pop_path(layer, old)


def _present(layer: Dict[str, Any], dotted: str) -> bool:
    parent, _, last = dotted.rpartition(".")
    node = get_path(layer, parent) if parent else layer
    return isinstance(node, dict) and last in node


def _blocked(layer: Dict[str, Any], dotted: str) -> bool:
    """True when a parent of ``dotted`` is set to something other than a mapping."""
    node: Any = layer
    for part in dotted.split(".")[:-1]:
        node = node.get(part)
        if node is None:
            return False
        if not isinstance(node, dict):
            return True
    return False


def set_path(data: Dict[str, Any], dotted: str, value: Any) -> Dict[str, Any]:
    """Set ``a.b.c`` (and ``reviewers[0].role``) to ``value`` in place."""
    node: Any = data
    parts = split_path(dotted)
    for part in parts[:-1]:
        node = _descend(node, part, create=True)
    last = parts[-1]
    if isinstance(last, int):
        if not isinstance(node, list):
            raise ConfigError("%s: not a list" % dotted)
        node[last] = value
    else:
        if not isinstance(node, dict):
            raise ConfigError("%s: not a mapping" % dotted)
        node[last] = value
    return data


def pop_path(data: Dict[str, Any], dotted: str) -> None:
    """Remove the mapping key at ``a.b.c`` in place, and each parent it leaves empty.

    A path that is not there, or runs through something other than a
    mapping, is left as it is.
    """
    parts = dotted.split(".")
    parents = [data]
    for part in parts[:-1]:
        child = parents[-1].get(part)
        if not isinstance(child, dict):
            return
        parents.append(child)
    parents[-1].pop(parts[-1], None)
    for depth in range(len(parents) - 1, 0, -1):
        if not parents[depth]:
            parents[depth - 1].pop(parts[depth - 1], None)


def get_path(data: Dict[str, Any], dotted: str, default: Any = None) -> Any:
    try:
        parts = split_path(dotted)
    except ConfigError:
        return default
    return get_parts(data, parts, default)


def get_parts(data: Dict[str, Any], parts: Sequence[Any], default: Any) -> Any:
    """``get_path`` for a path already split, as ``split_path`` returns it."""
    node: Any = data
    try:
        for part in parts:
            node = _descend(node, part, create=False)
    except (KeyError, IndexError, TypeError, ConfigError):
        return default
    return node


def split_path(dotted: str) -> List[Any]:
    """``a.b[0].c`` as ``["a", "b", 0, "c"]``; a malformed path is a ``ConfigError``."""
    parts: List[Any] = []
    for chunk in dotted.split("."):
        match = re.match(r"^([^\[\]]*)((?:\[\d+\])*)$", chunk)
        if not match:
            raise ConfigError("malformed path segment %r" % chunk)
        name, indexes = match.groups()
        if name:
            parts.append(name)
        for raw_index in re.findall(r"\[(\d+)\]", indexes or ""):
            parts.append(int(raw_index))
    if not parts:
        raise ConfigError("empty configuration path")
    return parts


def _descend(node: Any, part: Any, create: bool) -> Any:
    if isinstance(part, int):
        if not isinstance(node, list):
            raise ConfigError("expected a list at index %d" % part)
        return node[part]
    if not isinstance(node, dict):
        raise ConfigError("expected a mapping at %r" % part)
    if part not in node or node[part] is None:
        if not create:
            raise KeyError(part)
        node[part] = {}
    return node[part]


def coerce_scalar(text: str, path: str = "") -> Any:
    """Turn a CLI-supplied string into the natural scalar (int, bool, list, str).

    A value that does not parse -- a block with an alias or a tab in its
    indentation, say -- is a ``ConfigError`` naming ``path``, the key it was
    given for, so a command refuses it with a message and not a traceback.
    """
    if not text.strip():
        return ""
    try:
        if "\n" in text:
            return miniyaml.loads(text)
        return miniyaml.parse_scalar(text)
    except Exception as exc:  # the subset's YamlError, JSON's or PyYAML's own
        raise ConfigError("%s: %s" % (path or "value", exc)) from exc
