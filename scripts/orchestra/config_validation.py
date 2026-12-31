"""Checking a configuration: ``validate``, and the keys a file holds that nothing reads.

``config`` re-exports its public names.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from . import config_trust
from . import optimization as opt_mod
from . import roles as roles_mod
from . import workspace as ws
from .clocks import MAX_SECONDS
from .config_common import (
    ACCEPTED_VERSIONS,
    ASK_QUESTIONS_STRINGS,
    GATE_LEVELS,
    INSTRUCTION_ROLES,
    KNOWN_ROLES,
    MAX_PARALLEL_UNITS,
    PROGRESS_INTERVAL_MAX,
    PROGRESS_INTERVAL_MIN,
    PROGRESS_WAIT_MAX,
    RISK_JUDGE_LATER,
    RISK_JUDGE_MODES,
    RISK_JUDGE_ROLE,
    ROLE_BLOCKS,
    ROLES_ENTRY_KEYS,
    ROLES_KEY,
    ROLES_VERSION,
    STALE_NOTICE_MAX_DAYS,
    UNIT_TESTS_MODES,
    UNITS_JUDGE_ROLE,
    default_config,
    is_usd,
    is_valid_reviewer_id,
    normalise_language_tag,
    progress_seconds,
    test_command_problem,
    whole_seconds,
)
from .config_keys import (
    RENAMED_KEYS,
    ROLE_SPELLINGS,
    get_path,
    names_role,
    removed_in,
    renamed_in,
    set_path,
    without_removed,
)
from .config_paths import user_providers_hint
from .config_reviewers import CODE_PANEL, DESIGN_PANEL, PanelKeys, ReviewerOrigin
from .config_seats import merge_tier
from .review_common import SEVERITIES

# Three imports stay inside the functions that need them, and each one points
# back here. The provider registry: importing it runs its bootstrap, which asks
# ``config_paths`` for ``user_providers_dir`` and imports every user adapter, and
# configuration must stay loadable without the provider registry. Presets:
# it imports ``config``, which imports this module, so it can only be imported
# once both are complete.


#: How a deadline too long to wait for is refused.
_TOO_LONG = "must be %d or less" % MAX_SECONDS

#: Tier names are typed on a command line and read in a report, so they are
#: kept to the shape of a word rather than allowed to be a sentence.
_TIER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def _int_at_least(value: Any, minimum: int) -> bool:
    """An int, not a bool, and at least ``minimum``."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


_BOOL = "bool"  # true or false
_BOOL_OR_WORD = "bool-or-word"  # true, false or one of the check's words
_INT = "int"  # _int_at_least(value, minimum)
_SECONDS = "seconds"  # _INT, then whole_seconds, else _TOO_LONG
_GLOBS = "globs"  # a list of non-empty strings, each bad one by index


class _Check(NamedTuple):
    """What one value must be, and how a value that is not is reported."""

    kind: str
    message: str  # what follows "<path>: "; _SECONDS's second message is _TOO_LONG
    minimum: int = 0
    null_ok: bool = True  # None, read or defaulted, passes
    words: Tuple[str, ...] = ()  # _BOOL_OR_WORD's strings, case and surrounding spaces ignored


class _Rule(NamedTuple):
    """One row of a table: the key at the end of ``path``, read as ``block.get(key, default)``."""

    path: str
    check: _Check
    default: Any = None


def _check(block: Dict[str, Any], rules: Sequence[_Rule]) -> List[str]:
    """The problems of each rule's key in ``block``, in the order of ``rules``."""
    problems: List[str] = []
    for rule in rules:
        value = block.get(rule.path.rsplit(".", 1)[-1], rule.default)
        problems.extend(_check_value(rule.check, value, rule.path))
    return problems


def _check_value(check: _Check, value: Any, path: str) -> List[str]:
    """``check`` applied to one value, named ``path`` in each message."""
    if value is None and check.null_ok:
        return []
    if check.kind == _GLOBS:
        if not isinstance(value, list):
            return ["%s: %s" % (path, check.message)]
        return [
            "%s[%d]: must be a non-empty string (got %r)" % (path, index, pattern)
            for index, pattern in enumerate(value)
            if not isinstance(pattern, str) or not pattern.strip()
        ]
    if check.kind == _BOOL:
        ok = isinstance(value, bool)
    elif check.kind == _BOOL_OR_WORD:
        ok = value.strip().lower() in check.words if isinstance(value, str) else isinstance(value, bool)
    elif check.kind in (_INT, _SECONDS):
        ok = _int_at_least(value, check.minimum)
    else:
        raise ValueError(check.kind)
    if not ok:
        return ["%s: %s" % (path, check.message)]
    if check.kind == _SECONDS and not whole_seconds(value):
        return ["%s: %s" % (path, _TOO_LONG)]
    return []


_TRUE_OR_FALSE = _Check(_BOOL, "must be true or false, or null")
_TRUE_FALSE_OR_AUTO = _Check(_BOOL_OR_WORD, "must be true, false or auto, or null", words=("auto",))
_TRUE_FALSE_AUTO_OR_GRILL = _Check(
    _BOOL_OR_WORD, "must be true, false, auto or grill, or null", words=ASK_QUESTIONS_STRINGS
)
_NON_NEGATIVE = _Check(_INT, "must be a non-negative integer or null")
_POSITIVE = _Check(_INT, "must be a positive integer or null", 1)
_GLOB_LIST = _Check(_GLOBS, "must be a list of glob patterns or null (use [] for none)")

_REVIEW_RULES = (_Rule("review.parallel", _TRUE_OR_FALSE),)
_REVIEW_CODE_RULES = (
    _Rule(
        "review.code.max_iterations",
        _Check(_INT, "must be a positive integer", 1, null_ok=False),
        default=2,
    ),
)
_REVIEW_LIMIT_RULES = (
    _Rule(
        "review.timeout_seconds",
        _Check(_SECONDS, "must be a positive integer", 1, null_ok=False),
        default=1800,
    ),
    _Rule("review.idle_timeout_seconds", _Check(_SECONDS, "must be a positive integer or null", 1)),
    _Rule("review.incremental_rounds", _TRUE_OR_FALSE),
    _Rule("review.whole_change_recheck", _TRUE_OR_FALSE),
    _Rule("review.start_before_tests", _TRUE_OR_FALSE),
    _Rule("review.max_findings", _Check(_INT, "must be a non-negative integer or null (0 = no cap)")),
)
_REVIEW_DESIGN_RULES = (
    _Rule("review.design.enabled", _TRUE_FALSE_OR_AUTO),
    _Rule("review.design.max_iterations", _POSITIVE),
)
_REVIEW_CONTEXT_RULES = (
    _Rule("review.context.max_chars", _POSITIVE),
    _Rule("review.context.inline_chars", _POSITIVE),
    _Rule("review.context.surrounding_chars", _POSITIVE),
)
_REVIEW_SCOPE_RULES = (
    _Rule("review.scope.max_chars", _POSITIVE),
    _Rule("review.scope.exclude", _GLOB_LIST),
)
_DESIGN_RULES = (
    _Rule("design.ask_questions", _TRUE_FALSE_AUTO_OR_GRILL),
    _Rule("design.max_question_rounds", _POSITIVE),
)
_RESUME_RULES = (
    _Rule("design.resume.max_age_seconds", _NON_NEGATIVE),
    _Rule("design.resume.max_context_tokens", _POSITIVE),
)
_LANGUAGE_RULES = (_Rule("language.rewrite", _TRUE_OR_FALSE),)
_PROGRESS_RULES = (_Rule("progress.updates", _TRUE_FALSE_OR_AUTO),)
_REVIEW_EXCLUDE_RULES = (_Rule("review.exclude", _GLOB_LIST),)
_OPTIMIZATION_RULES = (
    _Rule("optimization.skip_unneeded_roles", _TRUE_OR_FALSE),
    _Rule("optimization.auto_tier", _TRUE_OR_FALSE),
    _Rule("optimization.narrow_re_reviews", _TRUE_OR_FALSE),
    _Rule("optimization.high_risk_paths", _GLOB_LIST),
    _Rule("optimization.extra_high_risk_paths", _GLOB_LIST),
    _Rule("optimization.security_paths", _GLOB_LIST),
    _Rule("optimization.extra_security_paths", _GLOB_LIST),
    _Rule("optimization.architecture_paths", _GLOB_LIST),
    _Rule("optimization.extra_architecture_paths", _GLOB_LIST),
    _Rule("optimization.low_risk_max_files", _NON_NEGATIVE),
    _Rule("optimization.low_risk_max_lines", _NON_NEGATIVE),
)
_IMPLEMENTATION_RULES = (_Rule("implementation.hub_paths", _GLOB_LIST),)
_TESTS_RULES = (_Rule("tests.guard", _TRUE_OR_FALSE),)
#: Every table above, for the tests that hold each row to its key and default.
_RULE_TABLES = (
    _REVIEW_RULES,
    _REVIEW_CODE_RULES,
    _REVIEW_LIMIT_RULES,
    _REVIEW_DESIGN_RULES,
    _REVIEW_CONTEXT_RULES,
    _REVIEW_SCOPE_RULES,
    _DESIGN_RULES,
    _RESUME_RULES,
    _LANGUAGE_RULES,
    _PROGRESS_RULES,
    _REVIEW_EXCLUDE_RULES,
    _OPTIMIZATION_RULES,
    _IMPLEMENTATION_RULES,
    _TESTS_RULES,
)

# Applied in a loop, to keys the user names, with the path built per key.
_BUDGET = _Check(_INT, "must be a non-negative integer or null")
_RUN_TIMEOUT = _Check(_SECONDS, "must be a positive integer", 1, null_ok=False)
#: Every check, in a table or applied in a loop, for the tests that hold a message to its check.
_CHECKS = (*(rule.check for table in _RULE_TABLES for rule in table), _BUDGET, _RUN_TIMEOUT)


def validate(
    data: Dict[str, Any],
    known_providers: Optional[List[str]] = None,
    project_layer: Optional[Dict[str, Any]] = None,
    global_layer: Optional[Dict[str, Any]] = None,
    origins: Optional[Sequence[ReviewerOrigin]] = None,
    design_origins: Optional[Sequence[ReviewerOrigin]] = None,
    layer_paths: Optional[Dict[str, Optional[str]]] = None,
    written_layers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """Return a list of human-readable problems; empty means valid.

    ``project_layer`` is the project file on its own, for the rules merged
    data cannot express: only the global file can name a preset, and each
    file's version is its own (:func:`layer_version_problems`). It and
    ``global_layer`` also have their ``reviewers_extra`` checked, entry by
    entry, whether or not the extras made it into the panel. ``origins`` is
    parallel to the folded ``reviewers``: an extra's entry is checked there
    and not again here, while the panel-wide rules cover it.
    ``design_origins`` is the same for ``review.design.reviewers``, whose
    design extras are checked per file too. ``layer_paths`` names each
    file (``global``, ``project``) in a version problem. ``written_layers``
    holds each file as it was written, when a layer is ``normalised``: the
    version and ``roles:`` are checked on that, so a file is never blamed for
    a name it did not write.

    With neither layer, ``data`` is taken for one file and its own version
    is checked; with either, the merged version is not: it is no file's.
    """
    # lazy: presets and the provider registry; see the note at the top of this module
    from . import presets
    from .providers import available_providers

    providers = known_providers if known_providers is not None else available_providers()
    problems = _validate_version_and_preset(
        data, project_layer, presets.NAMES, global_layer, layer_paths, written_layers
    )
    for name, layer in (("global", global_layer), ("project", project_layer)):
        problems.extend(_validate_spellings(layer or {}, file_label(name, (layer_paths or {}).get(name))))
    problems.extend(_validate_roles(data, providers))
    problems.extend(_validate_v2_roles(data, providers))
    problems.extend(_validate_risk_judge_role(data, providers))
    problems.extend(_validate_units_judge_role(data, providers))
    problems.extend(_validate_reviewers(data, providers, origins, global_layer, project_layer))
    problems.extend(_validate_design_panel(data, providers, design_origins, global_layer, project_layer))
    for key, check in (
        ("run", _validate_run),
        ("review", _validate_review),
        ("design", _validate_design),
        ("optimization", _validate_optimization),
        ("budget", _validate_budget),
        ("gates", _validate_gates),
        ("budgets", _validate_budgets),
        ("workspace", _validate_workspace),
        ("language", _validate_language),
        ("progress", _validate_progress),
        ("implementation", _validate_implementation),
        ("tests", _validate_tests),
        ("instructions", _validate_instructions),
    ):
        block = data.get(key)
        if block is not None:
            problems.extend(check(block))
    if data.get("providers") is not None:
        problems.extend(_validate_providers(data["providers"], providers))
    return problems


def _validate_providers(block: Any, providers: List[str]) -> List[str]:
    """``providers.fallback_allow`` (a list of provider names) and ``providers.preflight`` (a bool)."""
    if not isinstance(block, dict):
        return ["providers must be a mapping"]
    problems: List[str] = []
    allow = block.get("fallback_allow")
    if allow is not None:
        if not isinstance(allow, list) or not all(isinstance(name, str) and name for name in allow):
            problems.append("providers.fallback_allow must be a list of provider names")
        else:
            problems.extend(
                "providers.fallback_allow: unknown provider %r" % name
                for name in allow
                if name not in providers
            )
    preflight = block.get("preflight")
    if preflight is not None and not isinstance(preflight, bool):
        problems.append("providers.preflight must be true or false")
    return problems


#: A mapping whose keys are the user's own: provider options, which the
#: adapter validates, tier names, and run timeouts, whose keys ``validate``
#: already checks as roles.
_FREE = "free"

#: The ``budgets`` keys the ledger reads (``ledger.DEFAULT_BUDGETS``) that ``default_config`` leaves out.
_UNLISTED_BUDGETS = ("risk_judge", "units_judge", "session_idle_reset_seconds")


def _key_schema() -> Dict[str, Any]:
    """The keys a file may hold, as nested mappings; None is a leaf, ``_FREE`` any keys.

    A list of reviewer entries is ``[schema]``. Built from ``default_config``,
    so a key added there is known here without a second list to keep.
    ``instructions`` is not in the defaults, so nothing merges it; it is added by hand.
    """

    def shape(value: Any) -> Any:
        return {key: shape(item) for key, item in value.items()} if isinstance(value, dict) else None

    model = {"family": None, "version": None, "id": None, "effort": None}
    role = {"provider": None, "model": model, "options": _FREE, "model_tiers": _FREE}
    # when is a leaf: its keys are validate's to refuse. high_risk_model is a
    # model block; the provider and options validate refuses in it are known
    # here, so they are reported once.
    reviewer = {
        "id": None,
        "provider": None,
        "model": model,
        "options": _FREE,
        "role": None,
        "high_risk_model": dict(model, provider=None, options=None),
        "when": None,
        "relevance": None,
        "instructions": None,
    }
    schema = shape(default_config())
    schema.update(dict.fromkeys(KNOWN_ROLES, role))
    schema[RISK_JUDGE_ROLE] = role
    schema[UNITS_JUDGE_ROLE] = role
    schema.update({"preset": None, "reviewers": [reviewer], "reviewers_extra": [reviewer]})
    schema["budgets"].update(dict.fromkeys(_UNLISTED_BUDGETS))
    schema["run"]["timeout_seconds"] = _FREE
    schema["review"]["design"].update({"reviewers": [reviewer], "reviewers_extra": [reviewer]})
    # Old names are still read, so not unknown; rename_notes reports them.
    for old, _new in RENAMED_KEYS:
        set_path(schema, old, None)
    # Removed (T8): ``validate`` and ``config_policy`` say so, not the unknown-key warning.
    set_path(schema, config_trust.APPROVAL, None)
    schema["instructions"] = dict.fromkeys(INSTRUCTION_ROLES)
    # T4: read from the global file only (``stages_build``); a project file's is ignored.
    schema["fix"] = {"keep_rejected_content": None}
    # T4: the fallback allowlist and preflight, global-only as ``fix`` is (``config_trust``).
    schema["providers"] = {"fallback_allow": None, "preflight": None}
    # 2.0's seats; ``validate`` refuses an unknown or never-launched role.
    schema[ROLES_KEY] = {name: {"provider": None, "model": model} for name in roles_mod.LAUNCHED}
    return schema


def unknown_keys(layer: Dict[str, Any]) -> List[Tuple[str, Optional[str]]]:
    """Each key in ``layer`` nothing reads, dotted, with the known key it most resembles.

    A typo such as ``reveiw`` or ``review.timout_seconds`` is otherwise valid
    and silently ignored. Reported, never refused: a key a later release adds
    must not make an older one reject the file. Only mappings are walked; a
    value of the wrong type is ``validate``'s to report.
    """
    found: List[Tuple[str, Optional[str]]] = []

    def walk(node: Any, schema: Any, path: str) -> None:
        if isinstance(schema, list) and isinstance(node, list):
            for index, entry in enumerate(node):
                walk(entry, schema[0], "%s[%d]" % (path, index))
            return
        if not isinstance(schema, dict) or not isinstance(node, dict):
            return
        for key, value in node.items():
            name = "%s.%s" % (path, key) if path else str(key)
            if key in schema:
                walk(value, schema[key], name)
                continue
            close = difflib.get_close_matches(str(key), [str(known) for known in schema], n=1, cutoff=0.75)
            found.append((name, ("%s.%s" % (path, close[0]) if path else close[0]) if close else None))

    walk(layer, _key_schema(), "")
    return found


def unknown_key_warnings(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> List[str]:
    """``unknown_keys`` of each file, one line apiece, naming the file.

    Of the file as written; a removed key is ``removed_key_warnings``' to say.
    """
    warnings: List[str] = []
    for name, layer in (("global", global_layer), ("project", project_layer)):
        for key, close in unknown_keys(without_removed(layer)):
            hint = " (did you mean %s?)" % close if close else ""
            warnings.append("%s in the %s file: unknown key, ignored%s" % (key, name, hint))
    return warnings


def removed_key_warnings(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> List[str]:
    """One line for each removed key a file, as written, still sets: ignored, never refused."""
    return [
        "%s in the %s file: removed, ignored -- %s" % (key, name, why)
        for name, layer in (("global", global_layer), ("project", project_layer))
        for key, why in removed_in(layer)
    ]


def rename_notes(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> List[str]:
    """One line for each old key name a file, as written, still uses, naming the file.

    Reported, never refused, as ``unknown_key_warnings``: the old name is
    still read unless the same file sets the new one.
    """
    notes: List[str] = []
    for name, layer in (("global", global_layer), ("project", project_layer)):
        for old, new, both_set in renamed_in(layer):
            if both_set:
                notes.append(
                    "%s in the %s file: renamed %s; ignored -- %s is set in the same file"
                    % (old, name, new, new)
                )
            else:
                notes.append(
                    "%s in the %s file: renamed %s; still read -- write %s in that file instead"
                    % (old, name, new, new)
                )
    return notes


def _accepted_version(version: Any) -> bool:
    return isinstance(version, int) and not isinstance(version, bool) and version in ACCEPTED_VERSIONS


_ACCEPTED_SHOWN = " or ".join(str(version) for version in ACCEPTED_VERSIONS)


def file_label(name: str, path: Optional[str] = None) -> str:
    """How a problem names the ``global`` or ``project`` file, with its path when known."""
    return "the %s file (%s)" % (name, path) if path else "the %s file" % name


def layer_version_problems(layer: Dict[str, Any], label: str) -> List[str]:
    """One file's version, checked on its own (T1 plan section 9).

    A version, when the file says one, must be in ``ACCEPTED_VERSIONS``; a
    file that says none is read as before. ``roles:`` needs ``version: 2``
    in the file that sets it, so a version-1 file cannot borrow another
    layer's version to set it. ``label`` names the file
    (:func:`file_label`).
    """
    if not isinstance(layer, dict):
        return []
    problems: List[str] = []
    if "version" in layer and not _accepted_version(layer["version"]):
        problems.append("version in %s must be %s (got %r)" % (label, _ACCEPTED_SHOWN, layer["version"]))
    if layer.get(ROLES_KEY) is not None and layer.get("version") != ROLES_VERSION:
        problems.append(
            "%s: needs version: %d in %s, the file that sets it (it says %s)"
            % (ROLES_KEY, ROLES_VERSION, label, repr(layer["version"]) if "version" in layer else "none")
        )
    return problems


def _validate_version_and_preset(
    data: Dict[str, Any],
    project_layer: Optional[Dict[str, Any]],
    preset_names: Sequence[str],
    global_layer: Optional[Dict[str, Any]] = None,
    layer_paths: Optional[Dict[str, Optional[str]]] = None,
    written_layers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    problems: List[str] = []
    if project_layer is None and global_layer is None:
        version = data.get("version")
        if not _accepted_version(version):
            problems.append("version must be %s (got %r)" % (_ACCEPTED_SHOWN, version))
        elif data.get(ROLES_KEY) is not None and version != ROLES_VERSION:
            problems.append("%s: needs version: %d (got %r)" % (ROLES_KEY, ROLES_VERSION, version))
    else:
        paths, written = layer_paths or {}, written_layers or {}
        for name, layer in (("global", global_layer), ("project", project_layer)):
            if layer is not None:
                label = file_label(name, paths.get(name))
                problems.extend(layer_version_problems(written.get(name, layer), label))

    preset = data.get("preset")
    if preset is not None and not (isinstance(preset, str) and preset in preset_names):
        problems.append("preset: unknown %r (known: %s)" % (preset, ", ".join(preset_names)))
    if project_layer and project_layer.get("preset") is not None:
        problems.append("preset: only the global file can name a preset for now")
    return problems


def _validate_spellings(layer: Dict[str, Any], label: str) -> List[str]:
    """A role one file names both ways, by its 1.x block and under ``roles:``: it cannot mean both."""
    return [
        "%s and %s.%s in %s name the same role: keep one" % (block, ROLES_KEY, role, label)
        for block, role in ROLE_SPELLINGS
        if names_role(layer, block) and names_role(layer, "%s.%s" % (ROLES_KEY, role))
    ]


def _validate_roles(data: Dict[str, Any], providers: List[str]) -> List[str]:
    problems: List[str] = []
    for role in KNOWN_ROLES:
        spec = data.get(role)
        if not isinstance(spec, dict):
            problems.append("%s: missing role definition" % role)
            continue
        problems.extend("%s: %s" % (role, msg) for msg in _validate_role(spec, providers))
        problems.extend(_validate_tiers(spec, role, providers))
    return problems


def _validate_v2_roles(data: Dict[str, Any], providers: List[str]) -> List[str]:
    """``roles.<role>``: a launched ``roles.ROLES`` name, ``{provider, model}``.

    The conductor is refused (it is never launched), as is any name the
    table does not know. The model is the 1.x spec shape. Which provider a
    seat may use -- the read-only refusals, the writing-role allowlists -- is
    ``config_policy``'s and ``config_v2``'s, when the seat is built.
    """
    block = data.get(ROLES_KEY)
    if block is None:
        return []
    if not isinstance(block, dict):
        return ["%s: must be a mapping of role to {provider, model}" % ROLES_KEY]
    problems: List[str] = []
    for name, entry in block.items():
        label = "%s.%s" % (ROLES_KEY, name)
        try:
            roles_mod.role(name)
        except roles_mod.RoleError as exc:
            problems.append("%s: %s" % (label, exc))
            continue
        if not isinstance(entry, dict):
            problems.append("%s: must be a mapping with provider and model" % label)
            continue
        unknown = sorted(str(key) for key in entry if key not in ROLES_ENTRY_KEYS)
        if unknown:
            allowed = " and ".join(ROLES_ENTRY_KEYS)
            problems.append("%s: only %s can be set (got %s)" % (label, allowed, ", ".join(unknown)))
        problems.extend("%s: %s" % (label, message) for message in _validate_role(entry, providers))
    return problems


def _validate_reviewers(
    data: Dict[str, Any],
    providers: List[str],
    origins: Optional[Sequence[ReviewerOrigin]],
    global_layer: Optional[Dict[str, Any]],
    project_layer: Optional[Dict[str, Any]],
) -> List[str]:
    problems: List[str] = []
    reviewers = data.get("reviewers")
    if reviewers is None:
        reviewers = []
    if not isinstance(reviewers, list):
        problems.append("reviewers: must be a list (use [] for none)")
    else:
        problems.extend(_validate_panel_entries(reviewers, origins, providers, CODE_PANEL))
        problems.extend(_validate_conditions(reviewers, data.get("optimization"), origins))
    for name, layer in (("global", global_layer), ("project", project_layer)):
        if layer:
            problems.extend(_validate_extras_file(layer, name, providers))
    return problems


def _entry_identity(reviewer: Any, label: str, seen: Set[str], own: bool = True) -> Tuple[bool, List[str]]:
    """``(is_mapping, problems)``: an entry's shape and id, its id added to ``seen``.

    A duplicate id is always reported; a missing mapping or a malformed id
    only for an ``own`` entry.
    """
    if not isinstance(reviewer, dict):
        return False, ["%s: must be a mapping" % label] if own else []
    problems: List[str] = []
    rid = reviewer.get("id")
    if not is_valid_reviewer_id(rid):
        if own:
            problems.append("%s: id must match [a-z0-9][a-z0-9._-]* (got %r)" % (label, rid))
    elif rid in seen:
        problems.append("%s: duplicate reviewer id %r" % (label, rid))
    else:
        seen.add(rid)
    return True, problems


def _origin_label(origin: ReviewerOrigin, index: int) -> str:
    """How a problem names a panel entry: its file for an extra, else ``reviewers[i]``."""
    if origin.extra:
        return "%s[%d] in the %s file" % (origin.key, origin.position, origin.layer)
    if origin.design:
        return "%s[%d]" % (DESIGN_PANEL.reviewers, index)
    return "reviewers[%d]" % index


def _validate_panel_entries(
    reviewers: List[Any],
    origins: Optional[Sequence[ReviewerOrigin]],
    providers: List[str],
    keys: PanelKeys,
) -> List[str]:
    """Each entry of a composed panel: its shape, its id, and the entry itself.

    Every id counts toward the duplicates. Only the panel's own entries are
    checked further, by their origin: an extra is checked in its file, and a
    design panel's seat copied from the code panel was checked with the code
    panel. Without origins -- data that was never composed -- every entry is
    the panel's own, as a file wrote it.
    """
    design = keys == DESIGN_PANEL
    problems: List[str] = []
    seen: Set[str] = set()
    for index, reviewer in enumerate(reviewers):
        origin = origins[index] if origins is not None and index < len(origins) else None
        own = origin is None or (not origin.extra and origin.design == design)
        if origin is not None and origin.extra:
            label = _origin_label(origin, index)
        else:
            label = "%s[%d]" % (keys.reviewers, index)
        mapping, identity = _entry_identity(reviewer, label, seen, own)
        problems.extend(identity)
        if not mapping:
            continue
        if own:
            problems.extend(_validate_reviewer_entry(reviewer, label, label + ".", providers, design=design))
    return problems


def _validate_design_panel(
    data: Dict[str, Any],
    providers: List[str],
    origins: Optional[Sequence[ReviewerOrigin]],
    global_layer: Optional[Dict[str, Any]],
    project_layer: Optional[Dict[str, Any]],
) -> List[str]:
    """The design panel, when a file sets one: what ``_validate_reviewers`` checks of the code panel.

    Its own entries are checked here; a seat it copied from the code panel was
    checked there, and a design extra in its file -- both known by their
    origin (``_validate_panel_entries``). A plan has no changed paths, so
    ``when: paths`` is refused; and one seat must always run.
    """
    problems: List[str] = []
    review = data.get("review")
    design = review.get("design") if isinstance(review, dict) else None
    reviewers = design.get("reviewers") if isinstance(design, dict) else None
    # A design panel that is not a list is ``_validate_review_design``'s to report.
    if isinstance(reviewers, list):
        problems.extend(_validate_panel_entries(reviewers, origins, providers, DESIGN_PANEL))
        problems.extend(_validate_conditions(reviewers, data.get("optimization"), origins, design=True))
    for name, layer in (("global", global_layer), ("project", project_layer)):
        if layer:
            problems.extend(_validate_extras_file(layer, name, providers, DESIGN_PANEL))
    return problems


def _validate_run(run: Any) -> List[str]:
    if not isinstance(run, dict):
        return ["run: must be a mapping"]
    timeouts = run.get("timeout_seconds", {})
    if not isinstance(timeouts, dict):
        return ["run.timeout_seconds: must be a mapping of role to seconds"]
    problems: List[str] = []
    for role, value in timeouts.items():
        if role not in ROLE_BLOCKS:
            problems.append(
                "run.timeout_seconds.%s: unknown role (known: %s)" % (role, ", ".join(ROLE_BLOCKS))
            )
        else:
            problems.extend(_check_value(_RUN_TIMEOUT, value, "run.timeout_seconds.%s" % role))
    return problems


def _validate_review(review: Any) -> List[str]:
    if not isinstance(review, dict):
        return ["review: must be a mapping"]
    # The code review's budget first, where it was before it moved to review.code.
    code = review.get("code")
    problems = _validate_review_code(code) if code is not None else []
    problems.extend(_check(review, _REVIEW_RULES))
    problems.extend(_validate_severities(review.get("re_review_severities")))
    problems.extend(_check(review, _REVIEW_LIMIT_RULES))
    design = review.get("design")
    if design is not None:
        problems.extend(_validate_review_design(design))
    context = review.get("context")
    if context is not None:
        problems.extend(_validate_review_context(context))
    scope = review.get("scope")
    if scope is not None:
        if isinstance(scope, dict):
            problems.extend(_check(scope, _REVIEW_SCOPE_RULES))
        else:
            problems.append("review.scope: must be a mapping")
    problems.extend(_check(review, _REVIEW_EXCLUDE_RULES))
    return problems


def _validate_severities(severities: Any) -> List[str]:
    """``review.re_review_severities``: a non-empty list drawn from ``SEVERITIES``, in any case.

    ``[]`` is refused rather than read as "block nothing": a review that
    blocks on nothing is not one somebody should get from an empty list.
    """
    if severities is None:
        return []
    choices = ", ".join(SEVERITIES)
    if not isinstance(severities, list):
        return ["review.re_review_severities: must be a list of %s, or null (got %r)" % (choices, severities)]
    if not severities:
        return ["review.re_review_severities: must name at least one severity; [] would block nothing"]
    return [
        "review.re_review_severities[%d]: must be one of %s (got %r)" % (index, choices, name)
        for index, name in enumerate(severities)
        if not isinstance(name, str) or name.strip().lower() not in SEVERITIES
    ]


def _validate_review_code(code: Any) -> List[str]:
    if not isinstance(code, dict):
        return ["review.code: must be a mapping"]
    return _check(code, _REVIEW_CODE_RULES)


def _validate_review_design(design: Any) -> List[str]:
    if not isinstance(design, dict):
        return ["review.design: must be a mapping"]
    problems = _check(design, _REVIEW_DESIGN_RULES)
    # The entries are checked with the panel; here only the shape, for data
    # validated without being composed.
    for key in ("reviewers", "reviewers_extra"):
        value = design.get(key)
        if value is not None and not isinstance(value, list):
            problems.append("review.design.%s: must be a list (use [] for none)" % key)
    return problems


def _validate_review_context(context: Any) -> List[str]:
    if not isinstance(context, dict):
        return ["review.context: must be a mapping"]
    # No cross-check between the two. `inline_chars` above
    # `max_chars` only says "nothing is ever handed over as a
    # file except a forced round", and below it says "I will
    # not pay for a prompt that large" -- both are things
    # somebody means, and neither is a mistake to warn about.
    problems = _check(context, _REVIEW_CONTEXT_RULES)
    # `off` is read as false by YAML, so false means none too;
    # true names no mode and is refused rather than guessed at.
    surrounding = context.get("surrounding")
    if isinstance(surrounding, str):
        known = surrounding.strip().lower() in ("none", "enclosing")
    else:
        known = surrounding is None or surrounding is False
    if not known:
        problems.append("review.context.surrounding: must be one of enclosing, none, or null")
    return problems


def _validate_design(design: Any) -> List[str]:
    if not isinstance(design, dict):
        return ["design: must be a mapping"]
    problems = [config_trust.APPROVAL_REMOVED] if design.get("require_approval") is not None else []
    problems.extend(_check(design, _DESIGN_RULES))
    resume = design.get("resume")
    if resume is not None:
        if not isinstance(resume, dict):
            problems.append("design.resume: must be a mapping")
        else:
            problems.extend(_check(resume, _RESUME_RULES))
    return problems


def _validate_budget(budget: Any) -> List[str]:
    if not isinstance(budget, dict):
        return ["budget: must be a mapping"]
    value = budget.get("issue_usd")
    if value is None or is_usd(value):
        return []
    return ["budget.issue_usd: must be a number of USD above 0, or null"]


def _validate_gates(gates: Any) -> List[str]:
    if not isinstance(gates, dict):
        return ["gates: must be a mapping"]
    value = gates.get("level")
    if value is None or (isinstance(value, str) and value in GATE_LEVELS):
        return []
    return ["gates.level: must be one of %s, or null" % ", ".join(GATE_LEVELS)]


def _validate_budgets(budgets: Any) -> List[str]:
    if not isinstance(budgets, dict):
        return ["budgets: must be a mapping"]
    problems: List[str] = []
    for key, value in budgets.items():
        problems.extend(_check_value(_BUDGET, value, "budgets.%s" % key))
    return problems


def _validate_workspace(workspace: Any) -> List[str]:
    if not isinstance(workspace, dict):
        return ["workspace: must be a mapping"]
    problems: List[str] = []
    directory = workspace.get("dir")
    if directory is not None and not (isinstance(directory, str) and directory.strip()):
        problems.append("workspace.dir: must be a non-empty string or null (got %r)" % (directory,))
    days = workspace.get("stale_notice_days")
    if days is not None:
        if not _int_at_least(days, 0):
            problems.append("workspace.stale_notice_days: must be a non-negative integer or null (0 = off)")
        elif days > STALE_NOTICE_MAX_DAYS:
            problems.append(
                "workspace.stale_notice_days: must be %d or less (100 years)" % STALE_NOTICE_MAX_DAYS
            )
    return problems


def _validate_language(language: Any) -> List[str]:
    if not isinstance(language, dict):
        return ["language: must be a mapping"]
    problems: List[str] = []
    reply = language.get("reply")
    if reply is not None and normalise_language_tag(reply) is None:
        message = "language.reply: must be a language tag such as ja, zh-TW, ko or en, or null"
        if isinstance(reply, bool):
            # YAML reads a bare no, yes, on or off as a boolean; `no` is Norwegian.
            message += ' (got %s: quote a tag such as "no" to keep it a string)' % str(reply).lower()
        problems.append(message)
    problems.extend(_check(language, _LANGUAGE_RULES))
    return problems


def _validate_progress(progress: Any) -> List[str]:
    if not isinstance(progress, dict):
        return ["progress: must be a mapping"]
    problems = _check(progress, _PROGRESS_RULES)
    for key, maximum in (("interval_seconds", PROGRESS_INTERVAL_MAX), ("wait_seconds", PROGRESS_WAIT_MAX)):
        seconds = progress.get(key)
        if seconds is not None and progress_seconds(seconds, maximum) is None:
            problems.append(
                "progress.%s: must be an integer from %d to %d or null"
                % (key, PROGRESS_INTERVAL_MIN, maximum)
            )
    quiet = progress.get("quiet_notice_seconds")
    if quiet is not None:
        if not _int_at_least(quiet, 0):
            problems.append("progress.quiet_notice_seconds: must be a non-negative integer or null (0 = off)")
        elif quiet > MAX_SECONDS:
            problems.append("progress.quiet_notice_seconds: %s" % _TOO_LONG)
    return problems


def _validate_implementation(implementation: Any) -> List[str]:
    if not isinstance(implementation, dict):
        return ["implementation: must be a mapping"]
    problems: List[str] = []
    cap = implementation.get("max_parallel")
    if cap is not None and not (_int_at_least(cap, 1) and cap <= MAX_PARALLEL_UNITS):
        problems.append(
            "implementation.max_parallel: must be an integer from 1 to %d or null" % MAX_PARALLEL_UNITS
        )
    problems.extend(_check(implementation, _IMPLEMENTATION_RULES))
    unit_tests = implementation.get("unit_tests")
    if unit_tests is not None and unit_tests not in UNIT_TESTS_MODES:
        problems.append("implementation.unit_tests: must be worktree or after_merge, or null")
    files = implementation.get("worktree_files")
    if files is not None and not isinstance(files, list):
        problems.append(
            "implementation.worktree_files: must be a list of file paths or null (use [] for none)"
        )
    elif files is not None:
        for index, path in enumerate(files):
            problem = _worktree_file_problem(path)
            if problem:
                problems.append("implementation.worktree_files[%d]: %s (got %r)" % (index, problem, path))
    return problems


def _validate_tests(tests: Any) -> List[str]:
    """``tests.commands``, a list of argv lists, and ``tests.guard``, true or false.

    Checked in whichever file sets them; a project file's are then left out
    (``config_trust``) and reported as such, not as invalid.
    """
    if not isinstance(tests, dict):
        return ["tests: must be a mapping"]
    problems = _check(tests, _TESTS_RULES)
    commands = tests.get("commands")
    if commands is not None and not isinstance(commands, list):
        problems.append("tests.commands: must be a list of argv lists or null (use [] for none)")
    elif commands is not None:
        for index, command in enumerate(commands):
            problem = test_command_problem(command)
            if problem:
                problems.append("tests.commands[%d]: %s (got %r)" % (index, problem, command))
    return problems


def _worktree_file_problem(path: Any) -> str:
    """Why ``path`` cannot be a ``worktree_files`` entry; "" when it can."""
    if not isinstance(path, str) or not path.strip():
        return "must be a non-empty string"
    if any(char in path for char in "*?[{}"):
        return "must be a file path, not a glob"
    if path.endswith(("/", "\\")):
        return "must name a file, not a directory"
    if not ws.inside_repository(path):
        return "must be a path inside the repository, without .."
    return ""


def _instruction_problems(value: Any, label: str) -> List[str]:
    """The problems of one instructions value: a string, ``{file: <path>}`` or null."""
    if value is None or isinstance(value, str):
        return []
    if not isinstance(value, dict) or set(value) != {"file"}:
        return ["%s: must be a string or {file: <path>}, or null" % label]
    path = value["file"]
    if not isinstance(path, str) or not path.strip():
        return ["%s.file: must be a non-empty string" % label]
    if not ws.inside_repository(path):
        return ["%s.file: must be a path inside the repository, without .. (got %r)" % (label, path)]
    return []


def _validate_instructions(block: Any) -> List[str]:
    if not isinstance(block, dict):
        return ["instructions: must be a mapping"]
    problems: List[str] = []
    for role, value in block.items():
        if role not in INSTRUCTION_ROLES:
            problems.append(
                "instructions.%s: unknown role (known: %s)" % (role, ", ".join(INSTRUCTION_ROLES))
            )
            continue
        problems.extend(_instruction_problems(value, "instructions.%s" % role))
    return problems


def _validate_reviewer_entry(
    reviewer: Dict[str, Any], label: str, when_prefix: str, providers: List[str], design: bool = False
) -> List[str]:
    """One reviewer entry's role, provider, model, ``high_risk_model``, ``relevance`` and ``when``.

    Its id is the caller's to check, against the list it is unique in.
    ``when_prefix`` is what goes before the ``when`` key in a message.
    ``design`` is a design panel's entry, which may not be ``when: paths``.
    """
    problems: List[str] = []
    role_name = reviewer.get("role", "general")
    if not isinstance(role_name, str) or not role_name.strip():
        problems.append("%s: role must be a non-empty string" % label)
    problems.extend("%s: %s" % (label, msg) for msg in _validate_role(reviewer, providers))
    if "high_risk_model" in reviewer:
        found = _validate_high_risk_model(reviewer["high_risk_model"], reviewer.get("provider"), providers)
        problems.extend("%s: %s" % (label, msg) for msg in found)
    problems.extend(_validate_relevance(reviewer, when_prefix))
    problems.extend(_instruction_problems(reviewer.get("instructions"), "%s: instructions" % label))
    when = reviewer.get("when")
    if design and opt_mod.is_paths_condition(when):
        problems.append(
            "%swhen: a design reviewer cannot be when: paths -- a plan has no changed paths "
            "(use when: high-risk, or list it under reviewers for the code review)" % when_prefix
        )
    else:
        problems.extend(_validate_when(when, when_prefix))
    return problems


def _validate_high_risk_model(model: Any, provider: Any, providers: List[str]) -> List[str]:
    """A seat's ``high_risk_model``: a model block, as ``model`` is, and nothing else.

    The provider never changes on a high-risk round and the options stay the
    seat's, so a ``provider`` or ``options`` inside it is refused rather than
    ignored. ``provider`` is the seat's own.
    """
    if not isinstance(model, dict):
        return ["high_risk_model must be a mapping with 'family' and 'version'"]
    problems = [
        "high_risk_model.%s: not allowed -- the provider and options stay the seat's own" % key
        for key in ("provider", "options")
        if key in model
    ]
    problems.extend("high_risk_" + message for message in _validate_model(model, provider, providers))
    return problems


def _validate_relevance(reviewer: Dict[str, Any], prefix: str) -> List[str]:
    """A seat's ``relevance``: one of the rules or ``always``, and no rule on a general seat."""
    if "relevance" not in reviewer:
        return []
    value = reviewer.get("relevance")
    choices = (*opt_mod.RELEVANCE_RULES, opt_mod.RELEVANCE_ALWAYS)
    if not isinstance(value, str) or value.strip().lower() not in choices:
        return ["%srelevance: must be one of %s (got %r)" % (prefix, ", ".join(choices), value)]
    role = reviewer.get("role", "general")
    if value.strip().lower() != opt_mod.RELEVANCE_ALWAYS and str(role).strip().lower() == "general":
        return [
            "%srelevance: a general reviewer is never skipped, so it takes no relevance rule (got %s)"
            % (prefix, value)
        ]
    return []


def _validate_when(when: Any, prefix: str) -> List[str]:
    """A reviewer's ``when``: one of the strings, or a mapping with ``paths``.

    Refuses exactly the forms ``optimization.reviewer_condition`` reads as
    ``always``, by asking the same predicate, so a config that validates is
    never read differently from how it was written. ``prefix`` goes before
    the key in each message.
    """
    if when is None:
        return []
    if isinstance(when, str):
        if when.strip().lower() in opt_mod.REVIEWER_CONDITIONS:
            return []
    elif isinstance(when, dict):
        if opt_mod.is_paths_condition(when):
            return []
        if set(when) != {"paths"}:
            keys = ", ".join(sorted(str(key) for key in when)) or "none"
            return ["%swhen: a when mapping takes paths only (got keys: %s)" % (prefix, keys)]
        patterns = when.get("paths")
        if not isinstance(patterns, list) or not patterns:
            return ["%swhen.paths: must be a non-empty list of glob patterns" % prefix]
        return [
            "%swhen.paths[%d]: must be a non-empty string (got %r)" % (prefix, index, pattern)
            for index, pattern in enumerate(patterns)
            if not isinstance(pattern, str) or not pattern.strip()
        ]
    conditions = ", ".join(opt_mod.REVIEWER_CONDITIONS)
    return ["%swhen: must be one of %s, or a mapping with paths" % (prefix, conditions)]


def _validate_extras_file(
    layer: Dict[str, Any], name: str, providers: List[str], panel_keys: PanelKeys = CODE_PANEL
) -> List[str]:
    """One file's extras of one panel, entry by entry: the only check of an extra's entry.

    Run on each file whether or not its extras joined the panel, so a global
    list that a project ``reviewers`` list replaces is still checked.
    """
    extras = get_path(layer, panel_keys.extras)
    if extras is None:
        return []
    if not isinstance(extras, list):
        return ["%s in the %s file: must be a list (use [] for none)" % (panel_keys.extras, name)]
    design = panel_keys == DESIGN_PANEL
    problems: List[str] = []
    seen: Set[str] = set()
    for index, reviewer in enumerate(extras):
        label = "%s[%d] in the %s file" % (panel_keys.extras, index, name)
        mapping, identity = _entry_identity(reviewer, label, seen)
        problems.extend(identity)
        if not mapping:
            continue
        # The label names the file, so the key is said after it.
        problems.extend(_validate_reviewer_entry(reviewer, label, label + ": ", providers, design=design))
    return problems


def _validate_conditions(
    reviewers: List[Any],
    optimization: Any,
    origins: Optional[Sequence[ReviewerOrigin]] = None,
    design: bool = False,
) -> List[str]:
    """What a panel of conditional reviewers needs to be able to run at all.

    One reviewer that always runs, or a round that matched nothing would have
    nobody to review it; and a pattern for the high-risk ones to be judged
    by, or they would never run. A path-scoped reviewer brings its own
    patterns, so only the first rule applies to it. ``review run`` validates
    before it reads a snapshot, so either mistake stops there rather than
    inside a round.

    The second rule holds only for a reviewer a file wrote. A seat from the
    fit or the built-in panel stays without patterns and runs on the rounds
    declared with ``review run --high-risk``; without ``origins`` every
    reviewer counts as written. ``design`` checks a design panel, named as such.
    """
    entries = [(index, reviewer) for index, reviewer in enumerate(reviewers) if isinstance(reviewer, dict)]
    always = opt_mod.WHEN_ALWAYS
    conditional = [index for index, reviewer in entries if opt_mod.reviewer_condition(reviewer) != always]
    high_risk = [
        index
        for index, reviewer in entries
        if opt_mod.reviewer_condition(reviewer) == opt_mod.WHEN_HIGH_RISK
        and not (origins is not None and index < len(origins) and origins[index].layer == "default")
    ]
    problems: List[str] = []
    key = DESIGN_PANEL.reviewers if design else CODE_PANEL.reviewers
    if entries and len(conditional) == len(entries):
        problems.append(
            "%s: at least one reviewer must run always; every reviewer is conditional "
            "(when: high-risk or when: paths)" % key
        )
    if high_risk and isinstance(optimization, dict) and not opt_mod.risk_patterns(optimization):
        first = high_risk[0]
        origin = origins[first] if origins is not None and first < len(origins) else None
        if origin is not None and (origin.extra or not design):
            label = _origin_label(origin, first)
        else:
            label = "%s[%d]" % (key, first)
        problems.append(
            "optimization.high_risk_paths: no pattern in force, but %s is when: high-risk "
            "and would never run; add patterns to high_risk_paths or extra_high_risk_paths" % label
        )
    return problems


def _validate_optimization(data: Any) -> List[str]:
    problems: List[str] = []
    if not isinstance(data, dict):
        return ["optimization: must be a mapping"]
    levels = opt_mod.LEVELS
    level = data.get("level")
    if level is not None and (not isinstance(level, str) or level.strip().lower() not in levels):
        problems.append("optimization.level: must be one of %s, or null" % ", ".join(sorted(levels)))
    problems.extend(_validate_risk_judge_mode(data.get("risk_judge")))
    problems.extend(_check(data, _OPTIMIZATION_RULES))
    return problems


def _validate_risk_judge_mode(mode: Any) -> List[str]:
    """``optimization.risk_judge``: one of ``RISK_JUDGE_MODES``, or null.

    A later stage's value is refused as not available yet. A boolean is what
    an unquoted ``off`` reads as, so it gets a hint to write ``rules``.
    """
    if mode is None or mode in RISK_JUDGE_MODES:
        return []
    accepted = ", ".join(RISK_JUDGE_MODES)
    if mode in RISK_JUDGE_LATER:
        return ["optimization.risk_judge: %s is not available yet (stage 1 accepts %s)" % (mode, accepted)]
    hint = " -- write `rules` to leave the decision to the path patterns" if isinstance(mode, bool) else ""
    return ["optimization.risk_judge: must be one of %s, or null (got %r)%s" % (accepted, mode, hint)]


def _validate_risk_judge_role(data: Dict[str, Any], providers: List[str]) -> List[str]:
    """The top-level ``risk_judge`` role block, which ``record`` needs.

    Checked as a role is, but optional, since it is not in ``KNOWN_ROLES``,
    and with no ``model_tiers``: the judge runs one model.
    """
    spec = data.get(RISK_JUDGE_ROLE)
    optimization = data.get("optimization")
    mode = optimization.get("risk_judge") if isinstance(optimization, dict) else None
    if spec is None:
        if mode == "record":
            return [
                "optimization.risk_judge: record needs a %s role (set %s.provider and %s.model)"
                % (RISK_JUDGE_ROLE, RISK_JUDGE_ROLE, RISK_JUDGE_ROLE)
            ]
        return []
    if not isinstance(spec, dict):
        return ["%s: must be a mapping with provider and model" % RISK_JUDGE_ROLE]
    problems = ["%s: %s" % (RISK_JUDGE_ROLE, msg) for msg in _validate_role(spec, providers)]
    if spec.get("model_tiers") is not None:
        problems.append("%s.model_tiers: not supported; the judge runs one model" % RISK_JUDGE_ROLE)
    return problems


def _validate_units_judge_role(data: Dict[str, Any], providers: List[str]) -> List[str]:
    """The top-level ``units_judge`` role block, optional.

    Checked as the risk judge's is, with no ``model_tiers``: the judge runs
    one model. It has no mode either: the block alone turns the judge on, so
    a ``mode`` in it is refused rather than read as a switch it is not.
    """
    spec = data.get(UNITS_JUDGE_ROLE)
    if spec is None:
        return []
    if not isinstance(spec, dict):
        return ["%s: must be a mapping with provider and model" % UNITS_JUDGE_ROLE]
    problems = ["%s: %s" % (UNITS_JUDGE_ROLE, msg) for msg in _validate_role(spec, providers)]
    if spec.get("model_tiers") is not None:
        problems.append("%s.model_tiers: not supported; the judge runs one model" % UNITS_JUDGE_ROLE)
    if "mode" in spec:
        problems.append("%s.mode: not supported; the role block alone turns the judge on" % UNITS_JUDGE_ROLE)
    return problems


def _validate_tiers(spec: Dict[str, Any], label: str, providers: List[str]) -> List[str]:
    """Every tier is checked as the role it would become.

    A tier is only ever used by name, so a broken one fails at the moment
    somebody routes work to it -- which is the worst moment to find out. It
    is validated here as a whole merged role, by the same rules.
    """
    tiers = spec.get("model_tiers")
    if tiers is None:
        return []
    if not isinstance(tiers, dict):
        return ["%s.model_tiers: must be a mapping of tier name to overrides" % label]
    problems: List[str] = []
    for name, entry in tiers.items():
        if not isinstance(name, str) or not _TIER_NAME_RE.match(name):
            problems.append("%s.model_tiers: %r is not a usable tier name" % (label, name))
            continue
        if not isinstance(entry, dict):
            problems.append("%s.model_tiers.%s: must be a mapping" % (label, name))
            continue
        if not entry:
            problems.append("%s.model_tiers.%s: sets nothing, so it is not a tier" % (label, name))
            continue
        unknown = sorted(set(entry) - {"provider", "model", "options"})
        if unknown:
            problems.append(
                "%s.model_tiers.%s: only provider, model and options can be overridden (got %s)"
                % (label, name, ", ".join(unknown))
            )
            continue
        problems.extend(
            "%s.model_tiers.%s: %s" % (label, name, message)
            for message in _validate_role(merge_tier(spec, entry), providers)
        )
    return problems


def _validate_role(spec: Dict[str, Any], providers: List[str]) -> List[str]:
    problems: List[str] = []
    provider = spec.get("provider")
    if not isinstance(provider, str) or not provider:
        problems.append("provider is required")
    elif provider not in providers:
        problems.append(
            "unknown provider %r (known: %s; %s)" % (provider, ", ".join(providers), user_providers_hint())
        )

    # Options first, because the model checks below return early. A role may
    # legitimately omit `model` -- that is how you let a CLI pick its own --
    # and doing so used to skip option validation entirely, so a typo in a
    # sandbox policy passed `config validate` and was discovered at run time.
    problems.extend(_validate_role_options(spec, provider, providers))

    model = spec.get("model")
    if model is None:
        return problems
    if not isinstance(model, dict):
        problems.append("model must be a mapping with 'family' and 'version'")
        return problems
    problems.extend(_validate_model(model, provider, providers))
    return problems


def _validate_model(model: Dict[str, Any], provider: Any, providers: List[str]) -> List[str]:
    """A model block's family, version and effort; each message starts ``model``."""
    problems: List[str] = []
    family = model.get("family")
    if family is not None and (not isinstance(family, str) or not family.strip()):
        problems.append("model.family must be a non-empty string")
    version = model.get("version", "latest")
    if not isinstance(version, str) or version not in ("latest", "pinned"):
        problems.append("model.version must be 'latest' or 'pinned' (got %r)" % (version,))
    if version == "pinned" and not model.get("id"):
        problems.append("model.version is 'pinned' but model.id is missing")
    problems.extend(_validate_effort(model.get("effort"), provider, providers))
    return problems


def _validate_effort(effort: Any, provider: Any, providers: List[str]) -> List[str]:
    """A model block's ``effort``, against the levels its provider's adapter declares; starts no CLI."""
    if effort is None:
        return []
    if not isinstance(provider, str) or provider not in providers:
        return [] if isinstance(effort, str) else ["model.effort must be a string (got %r)" % (effort,)]
    # lazy: the provider registry; see the note at the top of this module
    from .providers import get_provider

    try:
        problem = get_provider(provider).effort_problem(effort)
    except Exception as exc:  # a broken adapter must not hide the rest of the report
        return ["model.effort could not be validated: %s" % exc]
    return ["model.%s" % problem] if problem else []


def _validate_role_options(spec: Dict[str, Any], provider: Any, providers: List[str]) -> List[str]:
    """Options are provider-specific, so the adapter validates them.

    Only consulted when a role actually sets ``options``: for the common case
    this keeps configuration checks from shelling out to a CLI at all.
    """
    if "options" not in spec:
        return []
    if not isinstance(provider, str) or provider not in providers:
        return []
    # lazy: the provider registry; see the note at the top of this module
    from .providers import get_provider

    try:
        return get_provider(provider).validate_options(spec.get("options"))
    except Exception as exc:  # a broken adapter must not hide the rest of the report
        return ["options could not be validated: %s" % exc]
