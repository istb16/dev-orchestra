"""``config show`` and ``config set``: the settings in force, and changing one in a file.

``config show`` only reads: it needs no note, no store and no repository.
``config set`` is a human gate for every key, because a setting can open the
delegation, drop the test guard or widen where code is sent. It checks
everything before it writes, so a refusal leaves the file as it was, and it
records the change in the 2.0 home (``home_state.record_config_change``)
before it replaces the file. It reads both files and writes under one lock,
which every ``config set`` shares. Neither belongs to a workflow: they are
never observed and leave ``next.json`` alone.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
from typing import Any, Dict, Iterator, List, NamedTuple, Sequence

from . import config as config_mod
from . import config_keys, config_layers, config_policy, config_trust, home_state, miniyaml, stage_gate
from . import workflow as workflow_mod
from . import workspace as ws
from .config_common import tests_settings_of
from .console import emit_json, err, out, plain
from .stage_context import Context, redaction_refused, refuse, store_of

EXIT_OK = 0
EXIT_REFUSED = stage_gate.EXIT_REFUSED

SCOPES = ("global", "project")

_MISSING = object()

#: The path lists a project file can only add to (``LoadedConfig.casting_patterns``).
_PATTERNS = ("high_risk_paths", "security_paths", "architecture_paths")

#: How deep a value may nest: far past any setting, far short of what copying it can take.
_MAX_DEPTH = 20

#: How long ``config set`` waits for another one.
_LOCK_SECONDS = 5.0


def _line(text: str) -> str:
    """``text`` as one printable line with no secret in it."""
    return plain(ws.redact(text))


def _shown(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------- config show


class Setting(NamedTuple):
    """One value in force, and where it comes from."""

    key: str
    value: Any
    #: ``default``, ``preset <name>``, ``global`` or ``project``; a path list both files add to names both.
    origin: str


def settings(loaded: config_mod.LoadedConfig) -> List[Setting]:
    """Every value in force, in the order of the composed configuration.

    ``version`` is left out: it says how a file is written, not what is in
    force. So is a key nothing reads, which a warning names.
    """
    fit = config_mod.compose(loaded.global_written, loaded.project_written, loaded.installed or ())[1].values
    vetted = config_mod.vetted_project_layer(loaded.project_layer, loaded.root)
    unknown = {name for name, _close in config_mod.unknown_keys(loaded.data)}
    preset = "preset %s" % loaded.preset

    def origin(parts: Sequence[Any]) -> str:
        layer = loaded.layer_of(parts)
        written = config_mod.get_parts(loaded.project_layer, parts, _MISSING) is not _MISSING
        if layer == "project" and written and config_mod.get_parts(vetted, parts, _MISSING) is _MISSING:
            # Only the global file may set it, so the project's value was not merged.
            known = config_mod.get_parts(loaded.global_layer, parts, _MISSING) is not _MISSING
            layer = "global" if known else "default"
        if layer == "default" and config_mod.get_parts(fit, parts, _MISSING) is not _MISSING:
            return preset
        return layer

    def seat_origin(found: config_mod.ReviewerOrigin) -> str:
        fitted = found.layer == "default" and config_mod.get_path(fit, found.key) is not None
        return preset if fitted else found.layer

    special = _worked_out(loaded)

    def walk(node: Any, parts: List[Any]) -> Iterator[Setting]:
        name = ".".join(str(part) for part in parts)
        if name in unknown:
            return
        if name in special:
            yield special[name]
        elif name in (config_mod.CODE_PANEL.reviewers, config_mod.DESIGN_PANEL.reviewers) and node:
            design = name == config_mod.DESIGN_PANEL.reviewers
            found = loaded.design_reviewer_origin if design else loaded.reviewer_origin
            for index, seat in enumerate(node if isinstance(node, list) else [node]):
                yield Setting("%s[%d]" % (name, index), seat, seat_origin(found(index)))
        elif isinstance(node, dict) and node and name != config_trust.TESTS_REPOSITORIES:
            for key, item in node.items():
                yield from walk(item, [*parts, key])
        else:
            yield Setting(name, node, origin(parts))

    data = {key: value for key, value in loaded.data.items() if key not in ("version", "preset")}
    named = "global" if loaded.preset_source in ("global", "invalid") else "default"
    rows = [Setting("preset", loaded.data.get("preset") or loaded.preset, named)]
    for key, item in data.items():
        rows.extend(walk(item, [key]))
    # ``roles.fix_checker`` cannot hold these, so the composed data does not.
    options = loaded.fix_checker_options
    if isinstance(options.values, dict):
        for key, item in options.values.items():
            name = "%s.options.%s" % (config_mod.OLD_FIX_CHECKER, key)
            rows.append(Setting(name, item, options.layers.get(key, "default")))
    return rows


def _worked_out(loaded: config_mod.LoadedConfig) -> Dict[str, Setting]:
    """The settings whose value in force is not the merged one, by key."""
    found = [Setting(config_trust.WORKSPACE_DIR, *loaded.workspace_setting())]
    patterns = loaded.casting_patterns()

    def lists(layer: Dict[str, Any], *names: str) -> bool:
        return any(isinstance(config_mod.get_path(layer, "optimization." + name), list) for name in names)

    for name in _PATTERNS:
        extra = "extra_" + name
        base = "global" if lists(loaded.global_layer, name) else "default"
        found.append(Setting("optimization." + name, patterns[name], base))
        layers = ["global"] if lists(loaded.global_layer, extra) else []
        layers += ["project"] if lists(loaded.project_layer, name, extra) else []
        found.append(Setting("optimization." + extra, patterns[extra], ", ".join(layers) or "default"))
    if _own_tests(loaded):
        tests = loaded.tests_settings()
        found.append(Setting(config_trust.TESTS_COMMANDS, [list(c) for c in tests.commands], "global"))
        found.append(Setting(config_trust.TESTS_GUARD, tests.guard, "global"))
    return {setting.key: setting for setting in found}


def _own_tests(loaded: config_mod.LoadedConfig) -> bool:
    """Whether a ``tests.repositories`` entry changes what ``test`` runs in this repository."""
    return loaded.tests_settings() != tests_settings_of(loaded.data)


def _warnings(loaded: config_mod.LoadedConfig) -> List[str]:
    return [*config_policy.setting_warnings(loaded), *config_policy.read_only_arg_warnings(loaded)]


def show(ctx: Context) -> int:
    """``config show``: each value in force with its origin, then what is ignored, wrong or doubtful."""
    loaded = ctx.loaded
    notes = list(loaded.preset_notes)
    if _own_tests(loaded):
        notes.append("tests.commands and tests.guard are what tests.repositories gives this repository")
    rows = [
        {
            "key": ws.redact(row.key),
            "value": ws.redact_value(row.value, row.key.rpartition(".")[2]),
            "origin": row.origin,
        }
        for row in settings(loaded)
    ]
    files = {
        "global": loaded.global_path or config_mod.global_config_path(),
        "project": loaded.project_path,
    }
    said = {
        "ignored": [entry.line for entry in config_policy.project_ignored(loaded)],
        "problems": config_mod.validate_loaded(loaded),
        "warnings": _warnings(loaded),
        "notes": notes,
    }
    said = {name: [_line(line) for line in lines] for name, lines in said.items()}
    if ctx.as_json:
        emit_json({"files": files, "settings": rows, **said})
        return EXIT_OK
    absent = "" if loaded.global_path else " (not there: nothing is set)"
    out(plain("global file: %s%s" % (config_mod.shown_location(str(files["global"])), absent)))
    out(plain("project file: %s" % (files["project"] or "none")))
    for row in rows:
        out(plain("%s: %s  [%s]" % (row["key"], _shown(row["value"]), row["origin"])))
    for name, label in (("ignored", "ignored"), ("problems", "problem"), ("warnings", "warning")):
        for line in said[name]:
            out("%s: %s" % (label, line))
    for line in said["notes"]:
        out("note: %s" % line)
    return EXIT_OK


# --------------------------------------------------------------------------- config set


class _Refused(Exception):
    """Why ``config set`` writes nothing."""


class _Change(NamedTuple):
    """A checked write: the file, the text it will hold, and the value before and after, secrets masked."""

    path: str
    text: str
    old: Any
    new: Any


def set_(ctx: Context, key: str, text: str, note: Any, scope: str, drop_comments: bool) -> int:
    """``config set KEY VALUE --note W``: one key of one file, on the human's word."""
    store = store_of(ctx)
    refusal = stage_gate.human_gate_refusal(store, note)
    if refusal:
        return refuse(refusal)
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    try:
        for name, given in (("the key", key), ("--note", note)):
            if any("\ud800" <= char <= "\udfff" for char in given):
                raise _Refused("%s is not valid UTF-8 on the command line" % name)
        with _locked(store):
            # Read again: another `config set` may have changed either file before the lock was held.
            loaded = config_mod.load(ctx.loaded.start, validate_result=False)
            path = _target(ctx.root, loaded, scope)
            change = _checked(ctx.root, loaded, path, key, text, scope, drop_comments)
            entry = _record(store, change, key, note, scope)
            _write(store, change, entry)
    except (_Refused, config_mod.ConfigError) as exc:
        lines = [_line(line) for line in str(exc).splitlines()]
        return refuse(stage_gate.Refusal(EXIT_REFUSED, "\n".join(lines)))
    warnings = _after(loaded, key, scope)
    if ctx.as_json:
        payload = {name: entry[name] for name in ("scope", "file", "key", "old", "new")}
        emit_json({**payload, "warnings": warnings})
        return EXIT_OK
    where = "the %s file (%s)" % (scope, config_mod.shown_location(change.path))
    out(plain("%s in %s: %s -> %s" % (entry["key"], where, _shown(entry["old"]), _shown(entry["new"]))))
    for line in warnings:
        err("warning: %s" % line)
    return EXIT_OK


def _target(root: str, loaded: config_mod.LoadedConfig, scope: str) -> str:
    """The file to change; ``_Refused`` for a project file that is a link, or that a link takes elsewhere.

    A branch can commit a link, dangling or not, and the write would follow
    it, into ``.git`` too. The global file is the user's own and may be a link.
    """
    if scope == "global":
        return config_mod.global_config_path()
    path = loaded.project_path or config_mod.project_config_path(root)
    if os.path.islink(path):
        raise _Refused("%s is a link, so it is not written: make it a file" % path)
    if not config_trust.within(os.path.realpath(root), os.path.realpath(path)):
        raise _Refused("a link takes %s out of the repository, so it is not written" % path)
    return path


@contextlib.contextmanager
def _locked(store: home_state.Store) -> Iterator[None]:
    """Hold the one lock of ``config set``, so no other changes either file between read and write."""
    name = home_state.config_lock_path(store)
    try:
        os.makedirs(os.path.dirname(name), exist_ok=True)
    except OSError as exc:
        raise _Refused("%s.lock cannot be made, so nothing is changed: %s" % (name, exc)) from None
    with ws.owned_lock(name, timeout=_LOCK_SECONDS) as lock:
        if not lock.acquired:
            raise _Refused(
                "another `config set` is running: nothing is changed. Try again (lock: %s)" % lock.path
            )
        yield


def _checked(
    root: str,
    loaded: config_mod.LoadedConfig,
    path: str,
    key: str,
    text: str,
    scope: str,
    drop_comments: bool,
) -> _Change:
    """The write ``config set`` asks for, once nothing speaks against it; ``_Refused`` otherwise."""
    parts = config_mod.split_path(key)
    if _dotted(parts) != key:
        raise _Refused("%s is not a key: write it as a.b.c, with list entries as a[0]" % key)
    if key.startswith((config_trust.TESTS_REPOSITORIES + ".", config_trust.TESTS_REPOSITORIES + "[")):
        raise _Refused(
            "a dotted key cannot name one repository, as its path may hold dots: set the whole of %s, "
            'as JSON: {"/path/to/checkout": {"commands": [["python", "-m", "pytest"]]}}'
            % config_trust.TESTS_REPOSITORIES
        )
    value = _value(text, key)
    fragment = _fragment(parts, value)
    problems = _name_problems(key, fragment)
    if problems:
        raise _Refused("\n".join(problems))

    if scope == "project":
        problems = _global_only(fragment, root, os.path.basename(path))
        if problems:
            raise _Refused("\n".join(problems))

    exists = os.path.isfile(path)
    try:
        layer = config_mod.read_config_file(path) if exists else {}
        written = _text(path) if exists else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise _Refused("%s cannot be read: %s" % (path, exc)) from None
    after = copy.deepcopy(layer)
    if not exists and scope == "global":
        after["version"] = config_mod.CONFIG_VERSION
    try:
        config_mod.set_path(after, key, copy.deepcopy(value))
    except (config_mod.ConfigError, IndexError, TypeError) as exc:
        hint = " -- set the whole list first" if any(isinstance(part, int) for part in parts) else ""
        raise _Refused("%s cannot be set in %s: %s%s" % (key, path, exc, hint)) from None
    config_mod.drop_old_names(after, key)
    if key != "version":  # a version the human names is theirs, for validation to judge
        config_layers.finish_layer(after)

    known = set(config_layers.validate_draft(scope, layer).problems)
    found = config_layers.validate_draft(scope, after).problems
    problems = [problem for problem in found if problem not in known or _is_about(problem, key, scope)]
    if not problems and scope == "global":
        problems = _problems_here(loaded, layer, after)
    if problems:
        raise _Refused("\n".join(problems))
    # Before the change is recorded: what the file cannot hold is refused here.
    rendered = config_mod.render_config_file(path, after, scope)
    if not drop_comments and miniyaml.has_comments(config_mod.strip_tool_header(written)):
        raise _Refused(
            "%s has comments, which this command cannot keep: nothing is changed. Edit the file by hand, "
            "or add --drop-comments to lose them" % path
        )
    return _Change(path, rendered, _replaced(layer, key), _masked(after, parts))


def _problems_here(
    loaded: config_mod.LoadedConfig, layer: Dict[str, Any], after: Dict[str, Any]
) -> List[str]:
    """The problems a global write brings only under this repository's project file.

    One that is there without the write, in the same words, is not its own,
    whatever key it is about. One whose words change with the write, as they
    name a value it sets, counts as brought by it.
    """
    project = loaded.project_written
    if not project:
        return []
    known = set(config_layers.validate_draft("global", layer, project).problems)
    name = os.path.basename(loaded.project_path or "")
    return [
        "%s (with this repository's project file, %s)" % (problem, name)
        for problem in config_layers.validate_draft("global", after, project).problems
        if problem not in known
    ]


def _replaced(layer: Dict[str, Any], key: str) -> Any:
    """The value a write of ``key`` replaces, masked, also when ``layer`` has it under an old name.

    An old name that meant something else (``MOVED_KEYS``) gives its value as
    written there.
    """
    if not any(old.startswith(key + ".") for old, _new in config_mod.RENAMED_KEYS):
        layer = config_mod.with_current_names(layer)
    found = _masked(layer, config_mod.split_path(key))
    moved = config_keys.settle_moved(layer, {}).get(key)
    if found is None and moved is not None and moved.old:
        return _masked(layer, config_mod.split_path(moved.old))
    return found


def _masked(layer: Dict[str, Any], parts: Sequence[Any]) -> Any:
    """The value at ``parts`` with its secrets masked; None when there is none.

    A list entry is masked with its whole list: the option before it may be
    all that says it is a secret.
    """
    end = len(parts)
    while end > 1 and isinstance(parts[end - 1], int):
        end -= 1
    whole = config_mod.get_parts(layer, parts[:end], None)
    return config_mod.get_parts(ws.redact_value(whole, str(parts[end - 1])), parts[end:], None)


def _dotted(parts: Sequence[Any]) -> str:
    """``split_path`` undone."""
    text = ""
    for part in parts:
        if isinstance(part, int):
            text += "[%d]" % part
        else:
            text += "." + part if text else part
    return text


def _value(text: str, key: str) -> Any:
    """``coerce_scalar``'s value, or else the JSON list or object ``text`` holds.

    The project's YAML has no nested inline list and no inline mapping, which
    ``tests.commands`` and ``tests.repositories`` need on a command line.
    """
    try:
        return config_mod.coerce_scalar(text, key)
    except config_mod.ConfigError:
        why = "not a list or a mapping"
        try:
            found = json.loads(text)
        except (ValueError, RecursionError) as exc:  # not JSON, or nested past what Python reads
            found, why = None, str(exc)
        if isinstance(found, (list, dict)):
            if _too_deep(found):
                raise _Refused("%s: the value nests more than %d deep" % (key, _MAX_DEPTH)) from None
            return found
        # Not the YAML reader's words, which quote the value: it may hold a secret nothing can tell.
        raise _Refused(
            "%s: the value cannot be read -- a nested list or a mapping is given as JSON (read as JSON: %s)"
            % (key, why)
        ) from None


def _too_deep(value: Any) -> bool:
    """Whether ``value`` nests past ``_MAX_DEPTH``, found without recursion."""
    level = [value]
    for _depth in range(_MAX_DEPTH + 1):
        level = [
            item
            for node in level
            if isinstance(node, (list, dict))
            for item in (node.values() if isinstance(node, dict) else node)
        ]
        if not level:
            return False
    return True


def _fragment(parts: Sequence[Any], value: Any) -> Dict[str, Any]:
    """A file that holds the write and nothing else; any list index in the key becomes its only entry."""
    node = value
    for part in reversed(parts):
        node = [node] if isinstance(part, int) else {part: node}
    return node if isinstance(node, dict) else {}


def _name_problems(key: str, fragment: Dict[str, Any]) -> List[str]:
    """Each name the write uses that a file may still hold but nobody should write anew, or that is unknown.

    ``fragment`` is the write alone (:func:`_fragment`), so nothing else in the file is blamed on it.
    """

    def any_entry(name: str) -> str:
        return re.sub(r"\[\d+\]", "[]", name)

    found = ["%s was removed: %s" % (any_entry(name), why) for name, why in config_keys.removed_in(fragment)]
    kept = config_keys.without_removed(fragment)
    for old, new, _both in config_keys.renamed_in(kept):
        found.append("%s is now %s: set that instead" % (old, new))
    moved = config_keys.settle_moved(kept, {})
    for old, new in config_keys.moved_in(kept):
        same = " (%d is what this value meant)" % moved[new].value if moved[new].old == old else ""
        found.append("%s is now %s: set that instead%s" % (old, new, same))
    block = kept.get(config_keys.OLD_FIX_CHECKER, _MISSING)
    if isinstance(block, dict) and "options" in block:
        found.append(
            "%s is now %s, which takes no options: only this old block, edited by hand, holds them"
            % (config_keys.OLD_FIX_CHECKER, config_mod.FIX_CHECKER_KEY)
        )
    elif block is not _MISSING:
        new = config_mod.FIX_CHECKER_KEY + key[len(config_keys.OLD_FIX_CHECKER) :]
        found.append("%s is now %s: set that instead" % (key, new))
    design = kept.get("design")
    if isinstance(design, dict) and "require_approval" in design:
        found.append(config_trust.APPROVAL_REMOVED)
    for name, close in config_mod.unknown_keys(kept):
        hint = " (did you mean %s?)" % any_entry(close) if close else ""
        found.append("%s: unknown key%s" % (any_entry(name), hint))
    return found


def _global_only(fragment: Dict[str, Any], root: str, file_name: str) -> List[str]:
    """Why the project file may not hold the write: what ``config_trust`` would leave out of it."""
    return [
        config_policy.global_only_write(name, value, file_name)
        or "%s: a link takes this directory out of the repository, so it is taken only from the global config"
        % name
        for name, value in config_trust.ignored(fragment, root)
    ]


def _is_about(problem: str, key: str, scope: str) -> bool:
    """Whether ``problem`` is of the value at ``key``: the write's own, even when the old value had it too.

    A problem of a role or a reviewer names its seat first, as ``architect:
    model.family must be ...``, and an extra reviewer's the file it is in too.
    """
    names = [key]
    for dot in re.finditer(r"\.", key):
        seat, rest = key[: dot.start()], key[dot.end() :]
        names += ["%s: %s" % (seat, rest), "%s in the %s file: %s" % (seat, scope, rest)]
    return problem.startswith(tuple(name + end for name in names for end in (":", ".", "[", " ")))


def _text(path: str) -> str:
    with open(path, encoding="utf-8-sig") as handle:
        return handle.read()


def _record(store: home_state.Store, change: _Change, key: str, note: str, scope: str) -> Dict[str, Any]:
    """The change's line in the home, written before the file is: no change goes unrecorded."""
    entry = {
        "schema": home_state.SCHEMA,
        "ts": ws.utcnow(),
        "session_id": workflow_mod.session_id() or None,
        "scope": scope,
        "file": plain(change.path),
        "key": ws.redact(key),
        "old": change.old,
        "new": change.new,
        "note": note,
    }
    try:
        home_state.record_config_change(store, entry)
    except OSError as exc:
        raise _Refused("the change could not be recorded, so nothing is changed: %s" % exc) from None
    return entry


def _write(store: home_state.Store, change: _Change, entry: Dict[str, Any]) -> None:
    """Replace the file; a write that fails is recorded too, as the line before it says it was made."""
    try:
        config_mod.write_config_text(change.path, change.text)
    except Exception as exc:  # whatever stopped it, the record must say so
        try:
            home_state.record_config_change(store, dict(entry, failed=_line(str(exc))))
        except OSError:
            pass  # the refusal below still says it
        raise _Refused("%s could not be written: %s" % (change.path, exc)) from None


def _after(old: config_mod.LoadedConfig, key: str, scope: str) -> List[str]:
    """What the human should know of the configuration as it is now: warnings the write brought, and whether
    the project file, or this repository's ``tests.repositories`` entry, has the last word on the key here."""
    before = [*config_policy.file_warnings(old), *config_policy.read_only_arg_warnings(old)]
    loaded = config_mod.load(old.start, validate_result=False)
    now = [*config_policy.file_warnings(loaded), *config_policy.read_only_arg_warnings(loaded)]
    found = [line for line in now if line not in before]
    if scope == "global":
        vetted = config_mod.vetted_project_layer(loaded.project_layer, loaded.root)
        if config_mod.get_path(vetted, key) is not None:
            name = os.path.basename(loaded.project_path or "")
            found.append("%s is set in the project file (%s) too, which has the last word here" % (key, name))
        found.extend(
            "%s: this repository's entry in %s sets it too, which has the last word here"
            % (name, config_trust.TESTS_REPOSITORIES)
            for name in _own_tests_keys(loaded)
            if key.partition("[")[0] in (name, config_trust.TESTS)
        )
    return [_line(line) for line in found]


def _own_tests_keys(loaded: config_mod.LoadedConfig) -> List[str]:
    """``tests.commands`` and ``tests.guard``, each when a ``tests.repositories`` entry changes it here."""
    own, general = loaded.tests_settings(), tests_settings_of(loaded.data)
    keys = []
    if own.commands != general.commands:
        keys.append(config_trust.TESTS_COMMANDS)
    if own.guard != general.guard:
        keys.append(config_trust.TESTS_GUARD)
    return keys
