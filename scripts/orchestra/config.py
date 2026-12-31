"""Configuration loading, layering, validation and persistence.

Precedence (highest first):

1. project config   -- ``.dev-orchestra.yaml`` found by walking up from cwd
2. global config    -- OS-appropriate user config directory
3. the global file's preset (``standard`` when it names none), fitted to the
   installed CLIs -- minus every role a file sets and, when a file lists
   ``reviewers``, the panel (``compose``; see ``presets``)
4. built-in defaults

Only *model families* and a *version policy* are persisted. Concrete model ids
are resolved at run time by the provider adapters so that the configuration
keeps following whatever the CLI currently considers "latest".
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

from . import atomic_file, miniyaml
from .config_common import (  # noqa: F401 - re-exported
    ACCEPTED_VERSIONS,
    ASK_QUESTIONS_MODES,
    BUILTIN_ROLES,
    CONFIG_VERSION,
    FIX_CHECKER_KEY,
    KNOWN_ROLES,
    PROGRESS_WAIT_MAX,
    PROGRESS_WAIT_MIN,
    PROMPTED_ROLES,
    READ_ONLY_ROLES,
    ROLES_KEY,
    ROLES_VERSION,
    ROUND_REQUIRED_MODES,
    RUN_TIMEOUT_DEFAULTS,
    WRITE_ROLES,
    WRITE_RUN_IDLE_TIMEOUT_SECONDS,
    WRITE_VERSION,
    ConfigError,
    Implementation,
    Progress,
    TestsSettings,
    ask_questions_mode,
    ask_questions_mode_shown,
    default_config,
    design_review_mode,
    finish_layer,
    gate_level_of,
    implementation_settings_of,
    is_usd,
    is_valid_reviewer_id,
    issue_usd_of,
    join_workspace_dir,
    language_settings_of,
    normalise_language_tag,
    progress_settings_of,
    repository_entry,
    stamp_version,
    test_command_problem,
    tests_settings_of,
    vetted_project_layer,
    whole_seconds,
    workspace_dir_in,
    workspace_dir_of,
    workspace_dir_origin,
)
from .config_keys import (  # noqa: F401 - re-exported
    MOVED_KEYS,
    OLD_FIX_CHECKER,
    REMOVED_KEYS,
    RENAMED_KEYS,
    ROLE_SPELLINGS,
    FixCheckerOptions,
    coerce_scalar,
    current_name,
    drop_old_names,
    fix_checker_options,
    get_parts,
    get_path,
    names_role,
    normalised,
    normalised_layers,
    pop_path,
    removed_in,
    renamed_in,
    set_path,
    sets_fix_checker,
    split_path,
    with_current_names,
)
from .config_paths import (  # noqa: F401 - re-exported
    APP_DIR_NAME,
    CONFIG_ENV,
    HOME_ENV,
    PROJECT_CONFIG_NAMES,
    describe_location,
    find_project_config,
    global_config_dir,
    global_config_path,
    package_redirected,
    project_config_path,
    repository_root,
    shown_location,
    user_providers_dir,
    user_providers_hint,
)
from .config_reviewers import (  # noqa: F401 - re-exported
    CODE_PANEL,
    DESIGN_PANEL,
    PanelKeys,
    ReviewerOrigin,
    add_extra_reviewer,
    add_reviewer,
    default_reviewer_family,
    find_reviewer,
    make_reviewer,
    remove_reviewer,
    suggest_reviewer_id,
)
from .config_seats import (  # noqa: F401 - re-exported
    SeatRun,
    read_only_seats,
    reviewer_seats,
    role_seats,
    same_run,
    v2_role_seats,
)
from .config_trust import TESTS_REPOSITORIES
from .config_validation import (  # noqa: F401 - re-exported
    file_label,
    layer_version_problems,
    removed_key_warnings,
    rename_notes,
    unknown_key_warnings,
    unknown_keys,
    validate,
)
from .review_common import SEVERITIES

if TYPE_CHECKING:
    from .presets import Fit

# Two imports stay inside the functions that need them, and each one points
# back here. The provider registry: importing it runs its bootstrap, which asks
# ``config_paths`` for ``user_providers_dir`` and imports every user adapter, and
# configuration must stay loadable without the provider registry. Presets:
# ``presets`` builds its presets from ``default_config`` when it is imported,
# so it can only be imported once this module is complete.

_MISSING = object()


# --------------------------------------------------------------------------- io


def read_config_file(path: str) -> Dict[str, Any]:
    # utf-8-sig: Notepad and PowerShell 5's `Out-File -Encoding utf8` start the
    # file with a BOM, which would otherwise become part of the first key.
    with open(path, "r", encoding="utf-8-sig") as handle:
        raw = handle.read()
    try:
        data = miniyaml.loads(raw)
    except Exception as exc:
        raise ConfigError("%s: %s" % (path, exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("%s: top level must be a mapping" % path)
    return data


def read_layer_file(path: str, name: str) -> Dict[str, Any]:
    """One layer file (``global`` or ``project``) as written, its version checked on its own.

    Checked when it is read, validated or not (T1 plan section 9): a version
    outside ``ACCEPTED_VERSIONS``, or ``roles:`` in a file that does not say
    ``version: 2``, is a ``ConfigError`` naming that file. The merged view
    takes its version from no single file.
    """
    layer = read_config_file(path)
    problems = layer_version_problems(layer, file_label(name, path))
    if problems:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(problems))
    return layer


def layer_below(scope: str = "") -> str:
    """What a layer inherits from, named the way a message can use it.

    A project file sits on the global one, not on the built-in defaults, and it
    is the file that usually gets committed and read by the whole team -- so
    the header it carries has to say which of the two it follows.
    """
    if scope == "global":
        return "the built-in defaults"
    if scope == "project":
        return "the global layer"
    return "the layer below"


#: The first line of every header the tool ever wrote: never reworded.
_HEADER_FIRST = "# dev-orchestra configuration"

#: Every line the tool wrote under it, in any version. A reworded header adds
#: its lines here and keeps these: files written with the old ones stay.
_HEADER_LINES = re.compile(
    r"# Only what you set is stored; everything else follows .+\."
    r"|# Model families \+ a version policy are stored here on purpose: concrete"
    r"|# model ids are resolved by the provider adapters at run time\."
)


def file_header(scope: str = "") -> str:
    """The comment ``write_config_file`` opens a YAML file with, for ``scope`` as ``layer_below`` takes it."""
    return (
        _HEADER_FIRST + "\n"
        "# Only what you set is stored; everything else follows %s.\n"
        "# Model families + a version policy are stored here on purpose: concrete\n"
        "# model ids are resolved by the provider adapters at run time.\n" % layer_below(scope)
    )


def strip_tool_header(text: str) -> str:
    """A file's text less the comment the tool itself opens one with; any other comment stays."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != _HEADER_FIRST:
        return text
    end = 1
    while end < len(lines) and _HEADER_LINES.fullmatch(lines[end].rstrip()):
        end += 1
    return "".join(lines[end:])


def _no_json_type(path: str) -> Callable[[Any], Any]:
    """``json.dumps``' ``default``: refuse a value JSON has no type for, naming it."""

    def refuse(value: Any) -> Any:
        raise ConfigError(
            "%s: JSON has no type for %r (%s); quote it to keep it as text, or keep the setting "
            "in a YAML file" % (shown_location(path), value, type(value).__name__)
        )

    return refuse


def render_config_file(path: str, data: Dict[str, Any], scope: str = "") -> str:
    """The text the file at ``path`` holds for ``data``; ``ConfigError`` for a value it cannot hold."""
    if path.lower().endswith(".json"):
        # A `.dev-orchestra.json` is also read by editors, jq and CI checks,
        # none of which take YAML or a comment; so JSON, and no header.
        # Strict JSON: `Infinity` and `NaN` are Python's, and jq, editors and
        # this tool's own reader would refuse the file. Nor a date, which
        # PyYAML reads `2026-10-06` in a block value as: JSON has no type for it.
        refuse = _no_json_type(path)
        try:
            text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False, default=refuse) + "\n"
        except ConfigError:
            raise  # `refuse`'s own, which names the value
        except ValueError:
            raise ConfigError(
                "%s: JSON has no infinite or not-a-number value (.inf, .nan); "
                "write a finite number, or keep the setting in a YAML file" % shown_location(path)
            ) from None
        except TypeError as exc:  # a key JSON cannot hold, which `default` is not asked about
            shown = shown_location(path)
            raise ConfigError("%s: %s; keep the setting in a YAML file" % (shown, exc)) from None
    else:
        text = file_header(scope) + miniyaml.dumps(data)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ConfigError("%s cannot hold this value: %s" % (shown_location(path), exc)) from None
    return text


def write_config_text(path: str, text: str) -> None:
    """Replace the file at ``path`` with ``text`` (:func:`render_config_file`) in one rename.

    A write that fails leaves the old content. A file that is a link -- a
    dotfile manager's, say -- stays one: its target is replaced. The file
    keeps its mode, and a new one gets what the umask gives. The one file not
    replaced by a rename is one a Microsoft Store Python would hide by it
    (:func:`_rename_would_hide`).
    """
    atomic_file.write(path, text, durable=True, keep_mode=True, follow_link=True, replace=_replace)


def _replace(temporary: str, target: str) -> None:
    """Move ``temporary`` over ``target``: a failed write leaves the old content."""
    if _rename_would_hide(temporary, target):
        _write_in_place(temporary, target)
        return
    if not os.path.exists(target):
        umask = os.umask(0o077)  # it can only be read by setting it
        os.umask(umask)
        with contextlib.suppress(OSError):
            os.chmod(temporary, 0o666 & ~umask)  # mkstemp made it 0600
    atomic_file.replace_with_retry(temporary, target, fallback=False)


def _rename_would_hide(temporary: str, target: str) -> bool:
    """Whether the rename would leave ``target`` as it is and put a copy over it that only this Python sees.

    Windows moves each file a Microsoft Store Python creates under AppData
    into the package's own folder, and a rename keeps ``temporary`` there. A
    write into a file that exists outside it does reach that file.
    """
    return (
        os.path.exists(target)
        and package_redirected(target) is None
        and package_redirected(temporary) is not None
    )


def _write_in_place(temporary: str, target: str) -> None:
    """Write what ``temporary`` holds into ``target``, putting the old content back if that fails."""
    with open(temporary, "rb") as source:
        new = source.read()
    with open(target, "rb") as source:
        old = source.read()
    try:
        _overwrite(target, new)
    except BaseException:
        with contextlib.suppress(OSError):
            _overwrite(target, old)
        raise
    os.remove(temporary)


def _overwrite(path: str, content: bytes) -> None:
    with open(path, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def write_config_file(path: str, data: Dict[str, Any], scope: str = "") -> None:
    write_config_text(path, render_config_file(path, data, scope))


# --------------------------------------------------------------------------- merge


#: Keys an explicit null in the higher layer sets to null, where any other
#: null keeps the value below. A project's ``language.reply: null`` must undo
#: a global tag, so replies there follow the user's language again; this is
#: also why ``layer_of`` counts that null as the project's value.
_NULL_REPLACES = frozenset({("language", "reply")})


def _null_replaces(path: Sequence[Any]) -> bool:
    """Whether a null at ``path`` undoes the value below: a key of ``_NULL_REPLACES``, or a model's effort.

    ``effort: null`` is how a file asks for the CLI's own level again, in a
    role, in either of its spellings, and in a reviewer.
    """
    return tuple(path) in _NULL_REPLACES or tuple(path[-2:]) == ("model", "effort")


def _is_role_entry(path: Tuple[Any, ...]) -> bool:
    """Whether ``path`` is a 1.x role block or a ``roles.<name>`` entry."""
    return (len(path) == 1 and path[0] in KNOWN_ROLES) or (len(path) == 2 and path[0] == ROLES_KEY)


def _without_stale_effort(
    merged: Dict[str, Any], base: Dict[str, Any], override: Dict[str, Any]
) -> Dict[str, Any]:
    """``merged``, a role entry, without the effort of ``base`` when ``override`` changed its provider.

    The levels are the provider's own, and it may take none. An effort
    ``override`` sets itself stays.
    """
    old, model = base.get("provider"), merged.get("model")
    if not old or old == merged.get("provider") or not isinstance(model, dict):
        return merged
    if get_parts(override, ("model", "effort"), None) is not None:
        return merged
    return dict(merged, model={key: value for key, value in model.items() if key != "effort"})


def deep_merge(base: Any, override: Any, _path: Tuple[str, ...] = ()) -> Any:
    """Merge ``override`` onto ``base``.

    Mappings merge key-by-key. Lists (notably ``reviewers``) replace wholesale,
    so a project override can define a completely different review panel. A
    null keeps ``base``, except where ``_null_replaces``: a null effort drops
    the key. A role moved to another provider does not keep the
    ``model.effort`` set for the old one.
    """
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            if value is None and key == "effort" and _null_replaces((*_path, key)):
                merged.pop(key, None)
            elif key in base:
                merged[key] = deep_merge(base.get(key), value, (*_path, key))
            else:
                merged[key] = copy.deepcopy(value)
        return _without_stale_effort(merged, base, override) if _is_role_entry(_path) else merged
    if override is None:
        return None if _null_replaces(_path) else copy.deepcopy(base)
    return copy.deepcopy(override)


def _with_files(
    base: Dict[str, Any], global_layer: Dict[str, Any], project_layer: Dict[str, Any]
) -> Dict[str, Any]:
    """The two files, ``normalised_layers``, merged onto ``base``: the project's over the global one.

    A file's fix checker that names a provider replaces ``base``'s whole, and
    a project's that changes the provider drops the global entry's model, so
    the seat takes no model chosen for another provider.

    The project's spelling of a role displaces the global file's.
    ``roles.<role>`` is read before the 1.x block, so a project's
    ``architect:`` would lose to a global ``roles.architect``. That entry is
    dropped instead, whole: what it says was not written for the block.
    """
    provider = FIX_CHECKER_KEY + ".provider"
    below, chosen = get_path(global_layer, provider), get_path(project_layer, provider)
    # A global entry with a model alone chose it for the provider of ``base``.
    if chosen is not None and chosen != (get_path(base, provider) if below is None else below):
        global_layer = copy.deepcopy(global_layer)
        pop_path(global_layer, FIX_CHECKER_KEY + ".model")
    if below is not None or chosen is not None:
        base = copy.deepcopy(base)
        pop_path(base, FIX_CHECKER_KEY)
    data = deep_merge(deep_merge(base, global_layer), project_layer)
    for block, role in ROLE_SPELLINGS:
        named = "%s.%s" % (ROLES_KEY, role)
        if names_role(project_layer, block) and not names_role(project_layer, named):
            pop_path(data, named)
    return data


def fold_extras(
    base: Any,
    global_layer: Dict[str, Any],
    project_layer: Dict[str, Any],
    panel_keys: PanelKeys = CODE_PANEL,
    base_origins: Optional[Sequence[ReviewerOrigin]] = None,
) -> Tuple[Any, List[ReviewerOrigin], List[str]]:
    """The panel with each file's extras after it: ``(reviewers, origins, notes)``.

    ``base`` is the merged list at ``panel_keys.reviewers``: the project
    file's, else the global file's, else the fit. A project list replaces the
    global extras along with the global list; otherwise the global extras
    come first, then the project's. Only mapping entries are folded, and only
    from a file whose key is a list: ``validate`` reports the rest, once, per
    file. ``base_origins`` is where each base entry was written when no file
    lists the panel -- the design panel copied from the code panel keeps the
    code panel's.

    The base keeps every id. An extra whose id is already taken runs under a
    new one, with a note, and is never dropped for anything else.
    """
    original = base
    if base is None:
        base = []
    if not isinstance(base, list):
        return original, [], []
    if get_path(project_layer, panel_keys.reviewers) is not None:
        base_layer, sources = "project", (("project", project_layer),)
    else:
        base_layer = "global" if get_path(global_layer, panel_keys.reviewers) is not None else "default"
        sources = (("global", global_layer), ("project", project_layer))
    if base_layer == "default" and base_origins is not None:
        origins = list(base_origins)[: len(base)]
        origins += [
            ReviewerOrigin("default", CODE_PANEL.reviewers, i) for i in range(len(origins), len(base))
        ]
    else:
        origins = [ReviewerOrigin(base_layer, panel_keys.reviewers, index) for index in range(len(base))]
    panel = list(base)
    notes: List[str] = []
    owners: Dict[str, ReviewerOrigin] = {}
    for origin, reviewer in zip(origins, panel, strict=True):
        if isinstance(reviewer, dict) and isinstance(reviewer.get("id"), str):
            owners.setdefault(reviewer["id"], origin)
    layer_extras = [(name, get_path(layer, panel_keys.extras)) for name, layer in sources]
    # Every id an extra writes, folded yet or not: a new name never takes one,
    # or the extra that wrote it would be renamed in turn.
    written = [
        {"id": extra["id"]}
        for _name, extras in layer_extras
        if isinstance(extras, list)
        for extra in extras
        if isinstance(extra, dict) and isinstance(extra.get("id"), str)
    ]
    for layer_name, extras in layer_extras:
        if not isinstance(extras, list):
            continue
        for index, extra in enumerate(extras):
            if not isinstance(extra, dict):
                continue
            origin = ReviewerOrigin(layer_name, panel_keys.extras, index)
            entry = copy.deepcopy(extra)
            taken = entry.get("id")
            if isinstance(taken, str) and taken in owners:
                provider, role = str(entry.get("provider") or ""), str(entry.get("role") or "general")
                renamed = suggest_reviewer_id({"reviewers": panel + written}, provider, role)
                entry["id"] = renamed
                notes.append(
                    "%s[%d] in the %s file: id %s is taken by %s; it runs as %s "
                    "(reviewer set %s --id <name> keeps a name)"
                    % (panel_keys.extras, index, layer_name, taken, _owner(owners[taken]), renamed, renamed)
                )
            if isinstance(entry.get("id"), str):
                owners.setdefault(entry["id"], origin)
            panel.append(entry)
            origins.append(origin)
    if len(panel) == len(base):
        return original, origins, notes
    return panel, origins, notes


def _owner(origin: ReviewerOrigin) -> str:
    """The entry an id belongs to, the way a fold note names it."""
    if origin.extra:
        return "%s[%d] in the %s file" % (origin.key, origin.position, origin.layer)
    if origin.layer == "default":
        return "the fitted panel"
    if origin.design:
        return "the %s file's design reviewers" % origin.layer
    return "the %s file's reviewers" % origin.layer


def sets_design_panel(layer: Dict[str, Any]) -> bool:
    """Whether a file writes ``review.design.reviewers`` or ``reviewers_extra``."""
    return any(get_path(layer, key) is not None for key in DESIGN_PANEL)


def design_panel_follows_fit(global_layer: Dict[str, Any], project_layer: Dict[str, Any]) -> bool:
    """Whether the preset's design panel, when it has one, is the design panel's base.

    The one rule for it: a file that lists ``reviewers`` keeps the design
    rounds on its copy of them, as before presets had a design panel, and a
    file that lists ``review.design.reviewers`` replaces the fit's list. So
    either list, in either file, takes the fit's design panel out.
    """
    return not any(
        layer.get("reviewers") is not None or get_path(layer, DESIGN_PANEL.reviewers) is not None
        for layer in (global_layer, project_layer)
    )


def design_panel_is_fit(origins: Sequence["ReviewerOrigin"]) -> bool:
    """Whether a composed design panel's ``origins`` say its base is the preset's fit."""
    return any(origin.layer == "default" and origin.key == DESIGN_PANEL.reviewers for origin in origins)


def compose_design_panel(
    data: Dict[str, Any],
    code_origins: Sequence[ReviewerOrigin],
    global_layer: Dict[str, Any],
    project_layer: Dict[str, Any],
) -> Tuple[List[ReviewerOrigin], List[str]]:
    """Put the design panel into ``data`` when there is one: ``(origins, notes)``.

    With no file setting ``review.design.reviewers`` or ``reviewers_extra``
    and no design list from the fit there is no design panel, and nothing is
    written: a design round runs the code panel. Otherwise the base is the
    project file's list, else the global file's, else the fit's, else a copy
    of the composed code panel; then each file's design extras are folded in,
    as ``fold_extras`` folds the code panel's.
    """
    layers = (global_layer, project_layer)
    file_listed = any(get_path(layer, DESIGN_PANEL.reviewers) is not None for layer in layers)
    fitted = design_panel_follows_fit(global_layer, project_layer) and isinstance(
        get_path(data, DESIGN_PANEL.reviewers), list
    )
    if not (fitted or sets_design_panel(global_layer) or sets_design_panel(project_layer)):
        return [], []
    review = data.setdefault("review", {})
    if not isinstance(review, dict):
        return [], []
    design = review.get("design")
    if design is None:
        design = review["design"] = {}
    elif not isinstance(design, dict):
        # Left as it is, for validation to report: replacing it would hide
        # the mistake along with the design panel another file set.
        return [], []
    design.pop("reviewers_extra", None)
    base_origins: Optional[Sequence[ReviewerOrigin]] = None
    if file_listed or fitted:
        # The fit's list has no file origins, so ``fold_extras`` labels it the fit's.
        base = design.get("reviewers")
    else:
        code = data.get("reviewers")
        base = copy.deepcopy(code) if isinstance(code, list) else []
        base_origins = code_origins
    panel, origins, notes = fold_extras(base, global_layer, project_layer, DESIGN_PANEL, base_origins)
    design["reviewers"] = panel if panel is not None else []
    return origins, notes


class LoadedConfig:
    """A resolved configuration plus provenance about where it came from."""

    def __init__(
        self,
        data: Dict[str, Any],
        global_path: Optional[str],
        project_path: Optional[str],
        used_defaults: bool,
        global_layer: Optional[Dict[str, Any]] = None,
        project_layer: Optional[Dict[str, Any]] = None,
        preset: Optional[str] = None,
        preset_source: str = "implicit",
        preset_notes: Optional[List[str]] = None,
        files_data: Optional[Dict[str, Any]] = None,
        reviewer_origins: Optional[Sequence[ReviewerOrigin]] = None,
        design_reviewer_origins: Optional[Sequence[ReviewerOrigin]] = None,
        installed: Optional[Sequence[str]] = None,
        start: Optional[str] = None,
        global_written: Optional[Dict[str, Any]] = None,
        project_written: Optional[Dict[str, Any]] = None,
        fix_checker_options: Optional[FixCheckerOptions] = None,
    ) -> None:
        self.data = data
        self.global_path = global_path
        self.project_path = project_path
        self.used_defaults = used_defaults
        #: The options the fix checker's 1.x block gives it, with each one's
        #: file: ``roles.fix_checker`` cannot hold them, so ``data`` does not.
        self.fix_checker_options = fix_checker_options or FixCheckerOptions({}, {})
        #: Each file before merging, ``normalised_layers`` (old names moved,
        #: removed keys left out) -- kept to say where a merged value came from.
        self.global_layer = global_layer or {}
        self.project_layer = project_layer or {}
        #: Each file as it was written: what its version is checked on, and
        #: what a warning about an old or an unknown key reads.
        self.global_written = self.global_layer if global_written is None else global_written
        self.project_written = self.project_layer if project_written is None else project_written
        #: The preset in force, or None when the global file names an unknown
        #: one; ``global``, ``implicit`` (it names none) or ``invalid``.
        self.preset = preset
        self.preset_source = preset_source
        #: What the fit changed and why, for ``config show`` and ``doctor``.
        self.preset_notes = list(preset_notes or [])
        #: The defaults and the files, without the preset's expansion.
        self.files_data = files_data if files_data is not None else data
        #: Parallel to ``reviewers()``: where each one was written.
        self.reviewer_origins = list(reviewer_origins or [])
        #: Parallel to ``design_reviewers()`` when there is a design panel.
        self.design_reviewer_origins = list(design_reviewer_origins or [])
        #: The CLIs the preset was fitted to; None when not composed by ``compose_loaded``.
        self.installed = list(installed) if installed is not None else None
        #: Where this was loaded from: None is the working directory.
        self.start = start
        self._root: Optional[str] = None

    @property
    def root(self) -> str:
        """The repository the commands run in, from ``start``; git is asked once, on first use.

        Its top level, or ``start`` itself outside one. The workspace is
        resolved in it, and what the project file may not set there is
        reported against it, so the two cannot disagree.
        """
        if self._root is None:
            # lazy: only the commands that resolve a workspace pay for git
            from . import workspace as ws_mod

            self._root = ws_mod.repo_root(self.start)
        return self._root

    @property
    def exists(self) -> bool:
        """True when at least one config file was found on disk."""
        return bool(self.global_path or self.project_path)

    def layer_of(self, path: Union[str, Sequence[Any]]) -> str:
        """``project``, ``global`` or ``default``: the layer a value came from.

        Exact because of how layers merge: mappings merge key by key, and a
        list is replaced whole. So when the project file names the key, the
        merged value is the project's; otherwise it is the global file's, if
        that names it.

        ``path`` is dotted, or a list of literal keys: a key may contain a
        dot, and splitting it would look up a key nobody wrote -- labeling a
        project value ``default``.

        A value the preset's expansion supplied reads as ``default``: no file
        names it. Presets never set ``options``, so the raw-argument checks
        that ask this are unaffected.
        """
        parts = split_path(path) if isinstance(path, str) else list(path)
        for name, layer in (("project", self.project_layer), ("global", self.global_layer)):
            if get_parts(layer, parts, _MISSING) is not _MISSING or _names_null(layer, parts):
                return name
        return "default"

    def role(self, name: str) -> Dict[str, Any]:
        """One role's spec."""
        spec = self.data.get(name)
        if not isinstance(spec, dict):
            raise ConfigError("role %r is not configured" % name)
        return spec

    def reviewers(self) -> List[Dict[str, Any]]:
        return list(self.data.get("reviewers") or [])

    def reviewer_origin(self, index: int) -> ReviewerOrigin:
        """Where reviewer ``index`` was written.

        A ``LoadedConfig`` built without origins has folded nothing, so its
        whole panel came with the file that names ``reviewers``.
        """
        if 0 <= index < len(self.reviewer_origins):
            return self.reviewer_origins[index]
        return ReviewerOrigin(self.layer_of("reviewers"), "reviewers", index)

    def has_design_panel(self) -> bool:
        """Whether a file or the fit set a design panel, so ``review.design.reviewers`` is composed."""
        design = (self.data.get("review") or {}).get("design")
        return isinstance(design, dict) and design.get("reviewers") is not None

    def design_reviewers(self) -> List[Dict[str, Any]]:
        """The panel a design round runs.

        The composed ``review.design.reviewers`` when a file or the fit sets
        a design panel; otherwise a copy of the code panel.
        """
        if self.has_design_panel():
            panel = self.data["review"]["design"]["reviewers"]
            return list(panel) if isinstance(panel, list) else []
        return copy.deepcopy(self.reviewers())

    def design_reviewer_origin(self, index: int) -> ReviewerOrigin:
        """Where design reviewer ``index`` was written; a copied code seat keeps its own origin."""
        if not self.has_design_panel():
            return self.reviewer_origin(index)
        if 0 <= index < len(self.design_reviewer_origins):
            return self.design_reviewer_origins[index]
        return ReviewerOrigin(self.layer_of(DESIGN_PANEL.reviewers), DESIGN_PANEL.reviewers, index)

    @property
    def design_panel_source(self) -> str:
        """Where the design panel's base comes from: ``project``, ``global``, ``fit`` or ``code``.

        ``fit`` is the preset's design panel, when no file lists either panel.
        ``code`` is a copy of the code panel: the case with no design panel at
        all, and the one where a file adds design extras only.
        """
        layer = self.layer_of(DESIGN_PANEL.reviewers)
        if layer in ("project", "global"):
            return layer
        if design_panel_is_fit(self.design_reviewer_origins):
            return "fit"
        return "code"

    def review_settings(self) -> Dict[str, Any]:
        settings = default_config()["review"]
        settings.update(self.data.get("review") or {})
        return settings

    def blocking_severities(self) -> Tuple[str, ...]:
        """``review.re_review_severities`` in lower case, or the default for anything unusable.

        Commands load unvalidated, and a value ``validate`` would refuse must
        not stop gating: a scalar ``critical`` would otherwise be iterated a
        letter at a time, and ``[crit]`` would match no finding at all.
        """
        fallback = tuple(default_config()["review"]["re_review_severities"])
        review = self.data.get("review")
        value = review.get("re_review_severities") if isinstance(review, dict) else None
        if not isinstance(value, list) or not value:
            return fallback
        names = tuple(item.strip().lower() if isinstance(item, str) else item for item in value)
        if not all(name in SEVERITIES for name in names):
            return fallback
        return names

    def _review_flag(self, key: str) -> bool:
        """``review.<key>``, or its default for anything but a boolean.

        Commands load unvalidated, as for ``blocking_severities``: a string
        ``"false"`` would otherwise read as true.
        """
        review = self.data.get("review")
        value = review.get(key) if isinstance(review, dict) else None
        if not isinstance(value, bool):
            return bool(default_config()["review"][key])
        return value

    def whole_change_recheck(self) -> bool:
        """``review.whole_change_recheck``."""
        return self._review_flag("whole_change_recheck")

    def design_review_settings(self) -> Dict[str, Any]:
        """The ``review.design`` block, with anything absent filled in.

        Its own accessor rather than a lookup inside ``review_settings``: that
        one updates shallowly, so a file naming only ``enabled`` would drop
        ``max_iterations`` and refuse the first round.
        """
        settings = default_config()["review"]["design"]
        configured = (self.data.get("review") or {}).get("design")
        if isinstance(configured, dict):
            settings.update(configured)
        return settings

    def design_skip(self) -> Optional[Dict[str, Optional[str]]]:
        """The ``key``, ``from`` and ``file`` of a ``review.design.enabled: false``; None when it is on.

        ``from`` is ``project``, ``global`` or ``preset <name>``, and ``file``
        the name of the file, None for a preset. Not ``layer_of``: a null in a
        file sets nothing, so the value is the first layer's that writes one.
        """
        if design_review_mode(self.design_review_settings().get("enabled")) == "on":
            return None
        key = "review.design.enabled"
        for name, layer, path in (
            ("project", self.project_layer, self.project_path),
            ("global", self.global_layer, self.global_path),
        ):
            if get_path(layer, key) is not None:
                return {"key": key, "from": name, "file": os.path.basename(path or "") or None}
        return {"key": key, "from": "preset %s" % self.preset, "file": None}

    def code_review_settings(self) -> Dict[str, Any]:
        """The ``review.code`` block, with anything absent filled in, as ``design_review_settings``."""
        settings = default_config()["review"]["code"]
        configured = (self.data.get("review") or {}).get("code")
        if isinstance(configured, dict):
            settings.update(configured)
        return settings

    def code_max_iterations(self) -> int:
        """``review.code.max_iterations``: how many code review rounds the budget allows."""
        return int(self.code_review_settings()["max_iterations"])

    def design_max_iterations(self) -> int:
        """``review.design.max_iterations``: how many design review rounds the budget allows."""
        return int(self.design_review_settings()["max_iterations"])

    def design_settings(self) -> Dict[str, Any]:
        """The top-level ``design`` block, with anything absent filled in."""
        settings = default_config()["design"]
        configured = self.data.get("design")
        if isinstance(configured, dict):
            # An explicit ``null`` means "use the default", as it does in
            # ``context_settings``.
            settings.update({key: value for key, value in configured.items() if value is not None})
        return settings

    def context_settings(self) -> Dict[str, Any]:
        """The ``review.context`` block, with anything absent filled in.

        Its own accessor for the reason ``design_review_settings`` has one:
        ``review_settings`` updates shallowly, so a file naming one key of
        this block would drop the rest of it.
        """
        settings = default_config()["review"]["context"]
        configured = (self.data.get("review") or {}).get("context")
        if isinstance(configured, dict):
            # An explicit ``null`` means "use the default", which is what it
            # already means on ``review.max_findings`` next door, and the one
            # thing it must not mean is "no limit": the zero
            # ``over_context`` reads that way is for a configuration written
            # before the setting existed, and a file that names the key is not
            # that. Dropped here rather than rejected in ``validate`` so both
            # keys accept the same file.
            settings.update({key: value for key, value in configured.items() if value is not None})
        return settings

    def scope_settings(self) -> Dict[str, Any]:
        """The ``review.scope`` block, with anything absent or null filled in, as ``context_settings``."""
        settings = default_config()["review"]["scope"]
        configured = (self.data.get("review") or {}).get("scope")
        if isinstance(configured, dict):
            settings.update({key: value for key, value in configured.items() if value is not None})
        return settings

    def trusted_review_exclude(self) -> List[str]:
        """``review.exclude`` as the global config has it, or its default: never the project's.

        What the callers scope may leave out of its search, and what the diff
        of a range or a sweep withholds. The project file can come with the
        branch under review, and one that excluded a caller it broke would
        hide it; ``review_settings`` has the value a task's own diff is taken
        with.
        """
        section = self.global_layer.get("review")
        found = section.get("exclude") if isinstance(section, dict) else None
        if not isinstance(found, list):
            found = default_config()["review"]["exclude"]
        return [str(pattern) for pattern in found]

    def language_settings(self) -> Dict[str, Any]:
        """The ``language`` block, with anything absent filled in; see ``language_settings_of``."""
        return language_settings_of(self.data)

    def optimization_settings(self) -> Dict[str, Any]:
        settings = default_config()["optimization"]
        settings.update(self.data.get("optimization") or {})
        return settings

    def casting_patterns(self) -> Dict[str, Any]:
        """The path lists the casting rules match (``casting``), as ``optimization`` settings.

        Each of ``high_risk_paths``, ``security_paths`` and
        ``architecture_paths`` is the global file's with its ``extra_``
        entries, or the built-in list, plus whatever the project file lists
        under either name: a project file can come with the branch under
        review, and may add a path but not take one out.
        """

        def listed(layer: Dict[str, Any], key: str) -> Optional[List[Any]]:
            block = layer.get("optimization")
            found = block.get(key) if isinstance(block, dict) else None
            return list(found) if isinstance(found, list) else None

        settings: Dict[str, Any] = {}
        for key in ("high_risk_paths", "security_paths", "architecture_paths"):
            extra = "extra_" + key
            chosen = listed(self.global_layer, key)
            settings[key] = default_config()["optimization"][key] if chosen is None else chosen
            settings[extra] = [
                pattern
                for found in (
                    listed(self.global_layer, extra),
                    listed(self.project_layer, key),
                    listed(self.project_layer, extra),
                )
                for pattern in found or []
            ]
        return settings

    def issue_budget(self) -> Tuple[float, str]:
        """``(budget.issue_usd, "global" | "default")``: what one issue may cost, never the project's."""
        block = self.global_layer.get("budget")
        value = block.get("issue_usd") if isinstance(block, dict) else None
        return issue_usd_of(self.global_layer), "global" if is_usd(value) else "default"

    def gate_level(self) -> str:
        """``gates.level`` (``A``, ``B`` or ``C``), never the project's."""
        return gate_level_of(self.global_layer)

    def workspace_dir(self, root: Optional[str] = None) -> str:
        """The workspace container in ``root``, by default the commands' own (``root``)."""
        root = self.root if root is None else root
        workspace = workspace_dir_in(root, self.data, self.global_layer, self.project_layer)
        return join_workspace_dir(root, workspace)

    def workspace_origin(self, root: Optional[str] = None) -> str:
        """Which file ``workspace_dir(root)`` came from: ``project``, ``global`` or ``default``."""
        root = self.root if root is None else root
        return workspace_dir_origin(root, self.data, self.global_layer, self.project_layer)

    def workspace_setting(self, root: Optional[str] = None) -> Tuple[str, str]:
        """``(workspace.dir as it is used in root, its origin)``, before it is joined to ``root``."""
        root = self.root if root is None else root
        return (
            workspace_dir_in(root, self.data, self.global_layer, self.project_layer),
            workspace_dir_origin(root, self.data, self.global_layer, self.project_layer),
        )

    def progress_settings(self) -> Progress:
        """``progress_settings_of`` the composed data."""
        return progress_settings_of(self.data)

    def implementation_settings(self) -> Implementation:
        """``implementation_settings_of`` the composed data."""
        return implementation_settings_of(self.data)

    def tests_settings(self) -> TestsSettings:
        """``tests_settings_of`` the composed data, which holds no project ``tests`` value.

        With the ``tests.repositories`` entry of ``root``, or else the one of
        the main checkout ``root`` is a linked worktree of.
        """
        repositories = get_path(self.data, TESTS_REPOSITORIES)
        if not isinstance(repositories, dict) or not repositories:
            return tests_settings_of(self.data)
        entry = repository_entry(repositories, self.root)
        if entry is None:
            # lazy: home_state reaches the provider registry; see the note at the top of this module
            from . import home_state

            main = home_state.main_checkout(self.root)
            entry = repository_entry(repositories, main) if main else None
        return tests_settings_of(self.data, entry)

    def without_project(self) -> Optional["LoadedConfig"]:
        """The configuration the global file, its preset's fit and the defaults give alone.

        Fitted to the CLIs this one was, without asking for them again. None
        when the global file does not compose alone: ``validate`` reports it.
        """
        # lazy: presets; see the note at the top of this module
        from . import presets

        installed = self.installed if self.installed is not None else presets.installed_providers()
        try:
            return compose_loaded(self.global_written, {}, installed, self.global_path, None, self.start)
        except Exception:
            return None


def validate_loaded(loaded: LoadedConfig) -> List[str]:
    """``validate`` for a ``LoadedConfig``: its data, both its layers and both its panels' origins."""
    return validate(
        loaded.data,
        project_layer=loaded.project_layer,
        global_layer=loaded.global_layer,
        origins=loaded.reviewer_origins,
        design_origins=loaded.design_reviewer_origins,
        layer_paths={"global": loaded.global_path, "project": loaded.project_path},
        written_layers={"global": loaded.global_written, "project": loaded.project_written},
    )


class RunTimeout(NamedTuple):
    """The total deadline of one ``run`` of a role, and where it was set."""

    seconds: int
    #: ``project``, ``global`` or ``default``.
    source: str


def run_timeout(loaded: LoadedConfig, role: str) -> RunTimeout:
    """``run.timeout_seconds.<role>``, from the project file, else the global one, else the default.

    A value ``validate`` would refuse reads as the default: ``config show``
    loads unvalidated, and must not report a deadline no run would get. A
    null in a file merges to the default, and reads as one. ``role`` is any
    of ``KNOWN_ROLES``.
    """
    return _timeout_at(loaded, ["run", "timeout_seconds", role], RUN_TIMEOUT_DEFAULTS[role])


def review_timeout(loaded: LoadedConfig) -> RunTimeout:
    """``review.timeout_seconds``: the deadline of a review round, and of ``run <reviewer>``.

    Read the way ``run_timeout`` reads a role's, so a value ``validate``
    would refuse -- or a ``review`` that is not a mapping -- reads as the
    default rather than reaching a deadline or a summary line.
    """
    return _timeout_at(loaded, ["review", "timeout_seconds"], default_config()["review"]["timeout_seconds"])


#: The ``source`` of an idle deadline raised to ``WRITE_RUN_IDLE_TIMEOUT_SECONDS``.
WRITE_RUN_MINIMUM = "write-run minimum"


def idle_timeout(loaded: LoadedConfig, mode: str) -> RunTimeout:
    """The no-output deadline of a run in ``mode``, and where it was set.

    ``review.idle_timeout_seconds``, read as ``run_timeout`` reads a deadline:
    a null in a file, or a value ``validate`` would refuse, reads as the
    default. A run that may change files (``mode`` ``implement``) gets at least
    ``WRITE_RUN_IDLE_TIMEOUT_SECONDS``, with ``WRITE_RUN_MINIMUM`` as its
    source when that is what it got: such a run is expected to run the tests
    or a build, and Claude's stream is silent until a command returns, so a
    suite longer than the shared value would be killed as a stall (#273).

    A role's ``options.idle_timeout`` and ``--idle-timeout`` come before this,
    and are the caller's to apply.
    """
    # lazy: the provider registry; see the note at the top of this module
    from .providers import MODE_IMPLEMENT

    shared = _timeout_at(
        loaded, ["review", "idle_timeout_seconds"], default_config()["review"]["idle_timeout_seconds"]
    )
    if mode == MODE_IMPLEMENT and shared.seconds < WRITE_RUN_IDLE_TIMEOUT_SECONDS:
        return RunTimeout(WRITE_RUN_IDLE_TIMEOUT_SECONDS, WRITE_RUN_MINIMUM)
    return shared


def _timeout_at(loaded: LoadedConfig, key: List[str], fallback: int) -> RunTimeout:
    value = get_parts(loaded.data, key, None)
    if not whole_seconds(value):
        return RunTimeout(fallback, "default")
    for name, layer in (("project", loaded.project_layer), ("global", loaded.global_layer)):
        if get_parts(layer, key, None) is not None:
            return RunTimeout(value, name)
    return RunTimeout(value, "default")


def referenced_providers(data: Dict[str, Any]) -> List[str]:
    """Every provider name a configuration refers to: roles, in either spelling, and both reviewer panels."""
    names = set()
    specs: List[Any] = [data.get(role) for role in KNOWN_ROLES]
    named = data.get(ROLES_KEY)
    if isinstance(named, dict):
        specs.extend(named.values())
    for key in (CODE_PANEL.reviewers, DESIGN_PANEL.reviewers):
        reviewers = get_path(data, key)
        if isinstance(reviewers, list):
            specs.extend(reviewers)
    for spec in specs:
        provider = spec.get("provider") if isinstance(spec, dict) else None
        if isinstance(provider, str) and provider:
            names.add(provider)
    return sorted(names)


def prune_layer(layer: Dict[str, Any], base: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """``layer`` with everything ``base`` already says dropped from it.

    What an adjusted preset setup saves is what differs from the fit, so the
    setup wizard drops the governed values the fit already holds.

    ``base`` is what would be in force without this layer. Lists are dropped
    only when equal whole, because that is the unit ``deep_merge`` replaces.
    ``version`` identifies the file format rather than configuring anything,
    so it survives -- and is decided on the pruned layer (``finish_layer``).
    """
    dropped: List[Dict[str, Any]] = []

    def walk(current: Dict[str, Any], reference: Dict[str, Any], path: str) -> Dict[str, Any]:
        kept: Dict[str, Any] = {}
        for key, value in current.items():
            name = ("%s.%s" % (path, key)) if path else str(key)
            if not path and key == "version":
                kept[key] = value
                continue
            if key not in reference:
                kept[key] = value
                continue
            inherited = reference[key]
            if isinstance(value, dict) and isinstance(inherited, dict):
                remaining = walk(value, inherited, name)
                # A mapping emptied by its children is itself inherited, and an
                # empty one in the file would only read as "set to nothing".
                if remaining:
                    kept[key] = remaining
                continue
            if value == inherited:
                dropped.append({"setting": name, "value": value})
                continue
            kept[key] = value
        return kept

    pruned = walk(layer, base if isinstance(base, dict) else {}, "")
    return finish_layer(pruned), dropped


def compose(
    global_layer: Dict[str, Any],
    project_layer: Dict[str, Any],
    installed: Sequence[str],
    around: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Fit, Optional[str], str]:
    """The effective configuration: ``(data, fit, preset, source)``.

    The one place that knows the layer order: the defaults, then the global
    file's preset fitted to ``installed``, then the global file, then the
    project file. A project file's ``preset`` is never expanded (``validate``
    refuses it). The expansion loses every role a file sets any field of, and
    the whole panel when a file lists ``reviewers``: those resolve exactly as
    they did before presets existed, on the provider the files put them on.

    ``fit`` carries only the notes that still apply, plus one for each role a
    file took out of a fit that would have changed it. ``source`` is
    ``global``, ``implicit`` (the file names no preset, so ``standard``) or
    ``invalid`` (an unknown name, so nothing is expanded).

    ``around`` is a layer left out of the result whose implementer still
    counts when the panel is dealt: a writer's base is composed without the
    layer it edits, but the panel it copies is the one in force with it.
    """
    return _compose(global_layer, project_layer, installed, around)[0]


def _compose(
    global_layer: Dict[str, Any],
    project_layer: Dict[str, Any],
    installed: Sequence[str],
    around: Optional[Dict[str, Any]] = None,
) -> Tuple[Tuple[Dict[str, Any], Fit, Optional[str], str], Tuple[Dict[str, Any], Dict[str, Any]]]:
    """``compose``'s result, and the two files as it read them (``normalised_layers``)."""
    # lazy: presets; see the note at the top of this module
    from . import presets

    # Asked of the files as written: a block of options alone counts, and it is
    # gone once they are normalised.
    checker_set_by = next(
        (
            label
            for label, layer in (("the project file", project_layer), ("the global file", global_layer))
            if sets_fix_checker(layer)
        ),
        None,
    )
    # Every effective configuration is built here, so from this point on a
    # moved key is read under its new name and a removed one not at all
    # (config_keys.RENAMED_KEYS, MOVED_KEYS, REMOVED_KEYS).
    global_layer, project_layer = normalised_layers(global_layer, project_layer)
    if around is not None:
        around = normalised(around)
    named = global_layer.get("preset")
    if named is None:
        name: Optional[str] = presets.DEFAULT
        source = "implicit"
    elif isinstance(named, str) and named in presets.PRESETS:
        name = named
        source = "global"
    else:
        name = None
        source = "invalid"
    layers = (("the project file", project_layer), ("the global file", global_layer))
    # A file that sets the implementer takes it out of the fit, so the panel is
    # dealt around the provider the files put it on.
    implementer = None
    if any(names_role(layer, "implementer") for layer in (project_layer, global_layer, around or {})):
        files = deep_merge(
            deep_merge(deep_merge(default_config(), global_layer), project_layer), around or {}
        )
        spec = files.get("implementer")
        implementer = spec.get("provider") if isinstance(spec, dict) else None
    fit = presets.expand(name, installed, implementer) if name else presets.Fit({}, [], [])

    values = copy.deepcopy(fit.values)
    listed = any(layer.get("reviewers") is not None for _label, layer in layers)
    follows_fit = design_panel_follows_fit(global_layer, project_layer)
    if listed:
        values.pop("reviewers", None)
    if not follows_fit:
        # Either list, in either file, takes the fit's design panel out.
        pop_path(values, DESIGN_PANEL.reviewers)
    defaults = default_config()
    unfitted: List[str] = []
    for role in (FIX_CHECKER_KEY, *KNOWN_ROLES):
        if role == FIX_CHECKER_KEY:
            where = checker_set_by
        else:
            where = next((label for label, layer in layers if names_role(layer, role)), None)
        fitted = get_path(values, role)
        if where is None or fitted is None:
            continue
        unfitted.append(role)
        pop_path(values, role)
        if fitted != get_path(defaults, role):
            fit.notes.append("%s is set by %s and was not fitted" % (role, where))
            fit.subjects.append("")
    dropped = set(unfitted)
    if listed:
        dropped.add("reviewers")
    if not follows_fit:
        # The fit's design panel went, and its notes with it.
        dropped.add(DESIGN_PANEL.reviewers)
    kept = [
        (note, subject)
        for note, subject in zip(fit.notes, fit.subjects, strict=True)
        if subject not in dropped
    ]
    # Without what only the global file may set: a project file can come with
    # the branch under review (``config_trust``).
    project_overlay = vetted_project_layer(project_layer)
    data = _with_files(deep_merge(defaults, values), global_layer, project_overlay)
    # Each file's extras join the panel it inherits, so every reader of
    # ``reviewers`` sees them; ``origins`` keeps whose each one is.
    reviewers, origins, folded = fold_extras(data.get("reviewers"), global_layer, project_layer)
    data.pop("reviewers_extra", None)
    if reviewers is not data.get("reviewers"):
        data["reviewers"] = reviewers
    kept += [(note, "reviewers_extra") for note in folded]
    # The design panel, when a file or the fit sets one; built on the code panel just
    # composed, so a design panel that copies it copies the one in force.
    design_origins, design_folded = compose_design_panel(data, origins, global_layer, project_layer)
    kept += [(note, DESIGN_PANEL.extras) for note in design_folded]
    fit = presets.Fit(
        values,
        [note for note, _ in kept],
        [subject for _, subject in kept],
        tuple(origins),
        tuple(design_origins),
    )
    return (data, fit, name, source), (global_layer, project_layer)


def compose_loaded(
    global_layer: Dict[str, Any],
    project_layer: Dict[str, Any],
    installed: Sequence[str],
    global_path: Optional[str] = None,
    project_path: Optional[str] = None,
    start: Optional[str] = None,
) -> LoadedConfig:
    """``compose``'s result as a ``LoadedConfig``: the one place one is wired up from layers.

    ``load`` builds its result here, and ``config_policy`` the same files
    without the project one, so a field added to either is in both. The layers
    are taken as written, and kept both ways.
    """
    composed, (global_read, project_read) = _compose(global_layer, project_layer, installed)
    data, fit, preset, source = composed
    return LoadedConfig(
        data,
        global_path,
        project_path,
        not (global_path or project_path),
        global_layer=global_read,
        project_layer=project_read,
        preset=preset,
        preset_source=source,
        preset_notes=fit.notes,
        files_data=_with_files(default_config(), global_read, project_read),
        reviewer_origins=fit.origins,
        design_reviewer_origins=fit.design_origins,
        installed=installed,
        start=start,
        global_written=copy.deepcopy(global_layer),
        project_written=copy.deepcopy(project_layer),
        fix_checker_options=fix_checker_options(global_layer, project_layer),
    )


def load(start: Optional[str] = None, validate_result: bool = True) -> LoadedConfig:
    """Load the layered configuration for the project rooted at ``start``."""
    # lazy: presets; see the note at the top of this module
    from . import presets

    gpath = global_config_path()
    global_found = gpath if os.path.isfile(gpath) else None
    global_layer: Dict[str, Any] = {}
    if global_found:
        global_layer = read_layer_file(global_found, "global")

    ppath = find_project_config(start)
    project_layer: Dict[str, Any] = {}
    if ppath:
        project_layer = read_layer_file(ppath, "project")

    loaded = compose_loaded(
        global_layer, project_layer, presets.installed_providers(), global_found, ppath, start
    )
    if validate_result:
        problems = validate_loaded(loaded)
        if problems:
            raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(problems))
    return loaded


# --------------------------------------------------------------------------- editing


def _names_null(data: Dict[str, Any], parts: Sequence[Any]) -> bool:
    """Whether ``data`` writes a null at ``parts``, for a key whose null replaces."""
    if not _null_replaces(parts):
        return False
    parent = get_parts(data, parts[:-1], _MISSING)
    return isinstance(parent, dict) and parts[-1] in parent and parent[parts[-1]] is None
