"""Environment diagnostics.

Reports what is installed, what is configured, and whether each configured role
can actually be resolved to a model. Deliberately reports authentication as a
*state* ("available" / "unknown") and never echoes a credential value.
"""

from __future__ import annotations

import os
import platform
import sys
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from . import claude_hooks, config_paths, hosts, reply_language, verified
from . import config as config_mod
from . import config_policy as policy_mod
from . import instructions as instructions_mod
from . import optimization as opt_mod
from . import presets as presets_mod
from . import workspace as ws
from .providers import (
    OFFLINE,
    REFUSED_ENFORCEMENT,
    USER_PROVIDERS_DISABLED_ENV,
    WARNED_ENFORCEMENT,
    ModelResolutionError,
    ResolvedModel,
    available_providers,
    describe_exception,
    describe_origin,
    get_provider,
    origin_payload,
    provider_origin,
    redact,
    unenforced_warning,
    user_provider_report,
    user_providers_disabled,
)
from .summary import DESIGN_PANEL_SOURCES

ROLE_LABELS = (
    ("orchestrator", "Orchestrator"),
    ("architect", "Architect"),
    ("implementer", "Implementer"),
    ("review_fixer", "Review fixer"),
)

#: The optional risk judge role, listed after the others when a file sets it.
RISK_JUDGE_LABEL = (config_mod.RISK_JUDGE_ROLE, "Risk judge")

#: The optional units judge role, listed after the risk judge when a file sets it.
UNITS_JUDGE_LABEL = (config_mod.UNITS_JUDGE_ROLE, "Units judge")

#: The live check, next to this package: the same file from a plugin install.
SMOKE_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "smoke_live.py")

#: Read through this name, which tests replace, rather than ``hosts.PLUGIN_ROOT``.
PLUGIN_ROOT = hosts.PLUGIN_ROOT


def user_home() -> str:
    """The home the Antigravity global install is under; tests replace it."""
    return os.path.expanduser("~")


def store_python() -> bool:
    """Whether this is the Microsoft Store package of Python; tests replace it."""
    return config_paths.on_windows() and _is_store_path((sys.executable, sys.base_prefix))


def _is_store_path(values: Iterable[Optional[str]]) -> bool:
    """Whether any of ``values`` is inside a WindowsApps folder.

    ``sys.executable`` is the Store package's ``...\\Microsoft\\WindowsApps\\...``
    alias, and ``sys.base_prefix`` is under ``C:\\Program Files\\WindowsApps``,
    which also holds for a venv made from it. A Python from any other package
    there counts too: Windows redirects every packaged app's AppData writes the
    same way, and the note still waits for a redirect ``stored_elsewhere`` finds.
    """
    return any("\\windowsapps\\" in (value or "").lower().replace("/", "\\") for value in values)


def _add_real(target: Dict[str, Any], key: str, path: Any) -> None:
    """``target[key]``: where ``path`` really is, only when Windows keeps it elsewhere."""
    if not isinstance(path, str) or not path:
        return
    real = config_paths.stored_elsewhere(path)
    if real is not None:
        target[key] = real


def _stored_elsewhere_report(report: Dict[str, Any]) -> None:
    """Where this Python's files really are, and the note that says so (#235).

    A file read only, before the config is loaded, so a parse error does not
    hide it.
    """
    store = store_python()
    if store:
        report["platform"]["store_python"] = True
    user = report["user_providers"]
    _add_real(user, "directory_real", user.get("directory"))
    for item in [*(user.get("loaded") or []), *(user.get("errors") or []), *(user.get("problems") or [])]:
        _add_real(item, "path_real", item.get("path"))
    directory = config_paths.global_config_dir()
    real = config_paths.stored_elsewhere(directory)
    if real is None:
        return
    if not store:
        report["notes"].append(
            "%s is stored at %s; programs other than this Python open the files there." % (directory, real)
        )
        return
    message = (
        "This Python is the Microsoft Store package (%s). Windows keeps the files it writes under your "
        "AppData in the package's own folder: %s is really at %s. Explorer, editors and other Pythons "
        "don't see those files. Adapters and records in the package folder take precedence over "
        "same-named files in the real %%APPDATA%%, so inspect %s to see the adapter code that runs. "
        "To fix this, either use a python.org Python (`py`), or set DEV_ORCHESTRA_HOME to a trusted "
        "folder you control, outside %%USERPROFILE%%\\AppData and outside any project checkout.%s "
        "Review providers\\*.py before moving them, because they are code that is imported at "
        "startup. Let scripts/smoke_live.py regenerate the verified\\ records instead of copying them."
    )
    # DEV_ORCHESTRA_CONFIG names the global file, which is then not in this folder.
    copy = "" if os.environ.get("DEV_ORCHESTRA_CONFIG") else " Then copy only config.yaml from %s." % real
    providers = os.path.join(real, "providers")
    report["notes"].append(message % (sys.executable, directory, real, providers, copy))


def collect(start: Optional[str] = None, probe_models: bool = True) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "python": platform.python_version(),
        },
        "providers": {},
        "config": {},
        "roles": {},
        "reviewers": [],
        "problems": [],
        # Worth knowing, never wrong: they do not count towards exit_code.
        "notes": [],
    }
    report["user_providers"] = user_provider_report()
    for failure in report["user_providers"]["errors"]:
        report["problems"].append("user provider %s: %s" % (failure["path"], failure["error"]))
    for item in report["user_providers"].get("problems") or []:
        report["problems"].append("user provider %s: %s" % (item["path"], item["problem"]))
    _stored_elsewhere_report(report)

    # A resume record inside this directory is not trusted; see verified.py.
    # The repository root, as `run` uses, or a subdirectory would trust a
    # record that `run` refuses.
    root = ws.repo_root(start or os.getcwd())
    # Before anything that can return early: a filesystem read only, so a
    # config error or --fast does not hide it.
    _antigravity_live(report, root)
    detections, adapter_errors = _providers_report(report, root, probe_models)

    loaded = _config_report(report, start)
    if loaded is None:
        return report

    _roles_report(report, loaded, detections, adapter_errors)

    panel = loaded.data.get("reviewers")
    _reviewers_report(report, loaded, panel, detections, adapter_errors)
    _design_reviewers_report(report, loaded, detections, adapter_errors)

    # A non-list or all-broken panel is already one of validate's problems
    # above, and `review run` refuses it rather than skipping the stage.
    if panel is None or panel == []:
        report["problems"].append("no reviewers configured: the independent-review stage will be skipped")
    _default_patterns_note(report, loaded.optimization_settings())
    seats = [*loaded.reviewers(), *loaded.design_reviewers()]
    _role_patterns_problems(report, loaded.optimization_settings(), seats)
    _code_extras_note(report, loaded)
    _language_report(report, loaded)
    return report


def _providers_report(
    report: Dict[str, Any], root: str, probe_models: bool
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Each provider's block, and ``(detections, adapter_errors)`` for the seats below."""
    detections = {}
    adapter_errors: Dict[str, str] = {}
    for name in available_providers():
        # One adapter at a time: a user adapter that raises is reported against
        # its file instead of taking the whole diagnosis down with it.
        try:
            provider = get_provider(name)
            detection = provider.detect()
            entry = detection.to_dict()
            entry["display_name"] = provider.display_name
            entry["model_selection"] = "supported"
            if type(provider).static_enforcement:
                # A constant, so it is known in both modes and whether or not
                # the CLI is there -- and the seats below are noted from it. A
                # user adapter's can raise; the rest of its block still stands.
                try:
                    entry["read_only_enforcement"] = dict(provider.read_only_enforcement())
                except Exception as exc:
                    message = describe_exception(exc)
                    entry["read_only_enforcement"] = {"status": "error", "detail": message}
                    report["problems"].append(enforcement_raised(name, message))
            origin = provider_origin(name)
            if origin is not None and origin.kind == "user":
                entry["preset_fit"] = presets_mod.user_fit(provider)._asdict()
            if probe_models and detection.installed:
                candidates = provider.list_models()
                entry["models"] = [candidate.to_dict() for candidate in candidates]
                entry["model_discovery"] = candidates[0].source if candidates else "none"
                if not type(provider).static_enforcement:
                    # A static report was read above, and would be the same.
                    entry["read_only_enforcement"] = dict(provider.read_only_enforcement())
                entry["resume_support"] = dict(provider.resume_support(root))
                _add_real(entry["resume_support"], "record_real", entry["resume_support"].get("record"))
            elif not probe_models:
                # --fast skips this probe. It does not promise that no --help
                # is read: validating options.permission_mode reads one.
                entry.setdefault("read_only_enforcement", {"status": "not-checked"})
                entry["resume_support"] = {"status": "not-checked"}
            if detection.installed and name not in OFFLINE:
                if detection.version:
                    # A file read only, so --fast reports it too.
                    entry["live_check"] = verified.smoke_status(name, detection.version, root)
                    _live_check_note(name, detection.version, entry["live_check"], report)
                else:
                    # No version to look up or to ask a check of.
                    entry["live_check"] = {"status": "version-unavailable"}
            detections[name] = detection
        except Exception as exc:
            message = describe_exception(exc)
            adapter_errors[name] = message
            entry = {"installed": False, "display_name": name, "adapter_error": message}
            report["problems"].append(
                "provider %s (%s): adapter failed during diagnosis: %s"
                % (name, describe_origin(name), message)
            )
        entry["origin"] = origin_payload(name)
        report["providers"][name] = entry
    return detections, adapter_errors


def enforcement_raised(name: str, message: str) -> str:
    """The one wording for an adapter whose ``read_only_enforcement()`` raised ``message``."""
    return "provider %s (%s): read_only_enforcement() raised %s" % (name, describe_origin(name), message)


def _config_report(report: Dict[str, Any], start: Optional[str]) -> Optional[config_mod.LoadedConfig]:
    """The ``config`` block and its problems and notes; None when the config does not load."""
    try:
        loaded = config_mod.load(start, validate_result=False)
    except config_mod.ConfigError as exc:
        global_path = config_paths.global_config_path()
        exists = os.path.isfile(global_path)
        # The error may be in either file; both are named, as when it loads.
        report["config"] = {
            "status": "error",
            "error": str(exc),
            "global": global_path if exists else "not found",
            "project_override": config_paths.find_project_config(start) or "none",
        }
        if exists:
            _add_real(report["config"], "global_real", global_path)
        report["problems"].append(str(exc))
        return None

    problems = config_mod.validate_loaded(loaded)
    installed = presets_mod.installed_providers()
    report["config"] = {
        "status": "ok" if not problems else "invalid",
        "global": loaded.global_path or "not found",
        "project_override": loaded.project_path or "none",
        "using_builtin_defaults": loaded.used_defaults,
        "preset": {
            "name": loaded.preset,
            "source": loaded.preset_source,
            "fitted_to": installed,
            "notes": loaded.preset_notes,
        },
        "problems": problems,
    }
    # A missing file has no real location to report; the note names its folder.
    _add_real(report["config"], "global_real", loaded.global_path)
    report["problems"].extend(problems)
    report["notes"].extend(loaded.preset_notes)
    # Problems for doctor, warnings for `config validate`: these runs are
    # refused, or a setting the project file makes is ignored where it would
    # have loosened what is in force, and --strict should say so before a run
    # is attempted. An ignored setting that would have changed nothing -- a
    # project `design.require_approval: true` over `true` in the global file -- is
    # only a note: it is still left out, but --strict has nothing to fail on.
    ignored = policy_mod.project_ignored(loaded)
    warnings = policy_mod.read_only_arg_warnings(loaded)
    warnings += [entry.line for entry in ignored if entry.loosens]
    report["config"]["warnings"] = warnings
    report["problems"].extend(warnings)
    report["notes"].extend(entry.line for entry in ignored if not entry.loosens)
    # A note, not a problem: an unknown key changes nothing, so --strict
    # passes a file it would have passed before such keys were reported.
    report["notes"].extend(config_mod.unknown_key_warnings(loaded.global_layer, loaded.project_layer))
    report["notes"].extend(config_mod.rename_notes(loaded.global_layer, loaded.project_layer))
    # Notes, not problems: these take effect, and a repository may mean them.
    loosened = policy_mod.project_loosening_notices(loaded)
    report["config"]["loosened"] = loosened
    report["notes"].extend(loosened)
    # Notes, not problems: a run goes on without an instruction it cannot read.
    for row in instructions_mod.describe(loaded):
        if row["problem"]:
            report["notes"].append(
                "instructions for %s (%s file): %s %s; runs go on without it"
                % (row["role"], row["layer"], row["path"], row["problem"])
            )
    # Approval off is how a file says nobody is watching; questions asked
    # there are recorded but not waited for. Under `auto` that depends on
    # the environment of each run, so it is not a setting to warn about.
    design = loaded.design_settings()
    asking = config_mod.ask_questions_mode(design.get("ask_questions"))
    if config_mod.approval_mode(design.get("require_approval")) == "off" and asking != "off":
        report["notes"].append(
            "design.ask_questions is %s while design.require_approval is false: the questions are "
            "asked and recorded, but the plan run leaves any still open to the architect"
            % config_mod.ask_questions_mode_shown(asking)
        )
    return loaded


def _roles_report(
    report: Dict[str, Any],
    loaded: config_mod.LoadedConfig,
    detections: Dict[str, Any],
    adapter_errors: Dict[str, str],
) -> None:
    """Each role's seat, and the read-only enforcement of its tiers."""
    load_errors = len(report["user_providers"]["errors"])
    # A seat refused for coming with the project file is a problem above, and
    # not also a note below.
    refused = policy_mod.project_raw_arg_refusals(loaded)
    layers = (loaded.global_layer, loaded.project_layer)
    for key, label in ROLE_LABELS:
        spec = loaded.data.get(key)
        hint = ""
        # A role a file sets is not fitted, so a missing CLI there is the file's.
        if loaded.preset and any(config_mod.mentions(layer, key) for layer in layers):
            hint = (
                "set %s.provider to an installed CLI, or remove the role from the file so "
                "preset %s's fit applies" % (key, loaded.preset)
            )
        report["roles"][key] = _describe_role(
            label,
            spec,
            detections,
            report["problems"],
            adapter_errors,
            load_errors,
            missing_hint=hint,
            read_only=key in config_mod.READ_ONLY_ROLES,
        )
        if key in config_mod.READ_ONLY_ROLES:
            _enforcement_report(label, spec, report, report["roles"][key], key in refused, key=key)
            # A tier can switch provider, and its runs are refused by that
            # provider's enforcement, not the base role's. One that keeps the
            # provider is refused for the same reason the role already was, so
            # it is not reported a second time.
            for seat in config_mod.role_seats(loaded.data, (key,)):
                if seat.kind != "tier":
                    continue
                tier_label = "%s (tier %s)" % (label, seat.tier)
                # Only the tier's own options: the role's were reported above.
                tier_options = (seat.entry or {}).get("options")
                if isinstance(tier_options, dict):
                    _ignored_options(tier_label, tier_options, report["problems"])
                if not seat.same_provider:
                    _enforcement_report(
                        tier_label, seat.spec, report, None, seat.label in refused, key=seat.label
                    )
    # The risk judge, only when a file sets its block: it is optional, and
    # read-only like the seats above.
    judge = loaded.risk_judge_spec()
    if judge is not None:
        key, label = RISK_JUDGE_LABEL
        entry = _describe_role(
            label, judge, detections, report["problems"], adapter_errors, load_errors, read_only=True
        )
        entry["mode"] = loaded.risk_judge_mode()
        report["roles"][key] = entry
        _enforcement_report(label, judge, report, entry, key in refused, key=key)
    # The units judge, the same way; ``_enforcement_report`` refuses a warned
    # provider for it by its key (``config_policy.STRICT_READ_ONLY_BLOCKS``).
    units_judge = loaded.units_judge_spec()
    if units_judge is not None:
        key, label = UNITS_JUDGE_LABEL
        entry = _describe_role(
            label, units_judge, detections, report["problems"], adapter_errors, load_errors, read_only=True
        )
        report["roles"][key] = entry
        _enforcement_report(label, units_judge, report, entry, key in refused, key=key)


def _reviewers_report(
    report: Dict[str, Any],
    loaded: config_mod.LoadedConfig,
    panel: Any,
    detections: Dict[str, Any],
    adapter_errors: Dict[str, str],
) -> None:
    """The code panel's seats."""
    # Refused as in `_roles_report`: a problem above, not also a note.
    reviewer_refused = policy_mod.reviewer_raw_arg_refusals(loaded)
    # A broken entry is skipped, but still counted, so each valid one keeps
    # the origin of its own position.
    for index, reviewer in enumerate(loaded.reviewers() if isinstance(panel, list) else []):
        if not isinstance(reviewer, dict):
            continue
        label = "Reviewer %s" % reviewer.get("id")
        entry = _reviewer_entry(label, reviewer, detections, report, adapter_errors)
        entry["origin"] = loaded.reviewer_origin(index).label()
        report["reviewers"].append(entry)
        from_project = str(reviewer.get("id") or "") in reviewer_refused
        _enforcement_report(label, reviewer, report, entry, from_project)


def _design_reviewers_report(
    report: Dict[str, Any],
    loaded: config_mod.LoadedConfig,
    detections: Dict[str, Any],
    adapter_errors: Dict[str, str],
) -> None:
    """The design panel's source and seats."""
    # The design panel: its own seats, when a file sets one, are diagnosed as
    # the code seats are; a copy of a code seat was diagnosed above.
    report["design_panel_source"] = loaded.design_panel_source
    report["design_reviewers"] = []
    # Refused as in `_roles_report`: a problem above, not also a note.
    design_refused = policy_mod.reviewer_raw_arg_refusals(loaded, "design")
    for index, reviewer in enumerate(loaded.design_reviewers()):
        if not isinstance(reviewer, dict):
            continue
        origin = loaded.design_reviewer_origin(index)
        if not origin.design:
            entry = {"id": reviewer.get("id"), "role": reviewer.get("role", "general")}
            entry["origin"] = origin.label()
            report["design_reviewers"].append(entry)
            continue
        label = "Design reviewer %s" % reviewer.get("id")
        entry = _reviewer_entry(label, reviewer, detections, report, adapter_errors)
        entry["origin"] = origin.label()
        report["design_reviewers"].append(entry)
        from_project = str(reviewer.get("id") or "") in design_refused
        _enforcement_report(label, reviewer, report, entry, from_project)


def _language_report(report: Dict[str, Any], loaded: config_mod.LoadedConfig) -> None:
    """``language.reply``, and what enforces it on each host."""
    settings = loaded.language_settings()
    tag = settings["reply"]
    claude = claude_hooks.status(PLUGIN_ROOT)
    check = reply_language.check_kind(tag)
    report["language"] = {
        "reply": tag,
        "rewrite": settings["rewrite"],
        "layer": loaded.layer_of("language.reply"),
        "check": check,
        "hosts": {"claude": claude, "codex": {"status": "not-enforced"}, "agy": {"status": "not-enforced"}},
    }
    if tag and check == "words":
        report["notes"].append(
            "language.reply %s (%s) is written in the Latin script: the Stop-hook check tells %s apart by "
            "their common words only, and passes a short reply"
            % (tag, reply_language.language_name(tag), ", ".join(reply_language.word_languages()))
        )
    elif tag and check == "latin":
        report["notes"].append(
            "language.reply %s (%s) is written in the Latin script: the Stop-hook check only catches a "
            "reply mostly in another script, and cannot tell one Latin-script language (English, French, "
            "German, ...) from another" % (tag, reply_language.language_name(tag))
        )
    elif tag and check == "none":
        report["notes"].append(
            "language.reply %s is not a language the Stop-hook check knows the script of: Claude Code gets "
            "the reminder only, and no reply is checked" % tag
        )
    _claude_hooks_notes(report, tag, claude)


def _claude_hooks_notes(report: Dict[str, Any], tag: Optional[str], claude: Dict[str, Any]) -> None:
    """Notes, not problems: the hooks are the user's to install, and replies work without them."""
    state = claude["status"]
    where = claude["settings_path"]
    if state == claude_hooks.STATUS_UNREADABLE:
        report["notes"].append("Claude Code settings: %s" % claude["error"])
    elif tag and state == claude_hooks.STATUS_NOT_INSTALLED:
        report["notes"].append(
            "language.reply is set, but the reply-language hooks are not in %s; run: %s"
            % (where, claude_hooks.FIX_COMMAND)
        )
    elif tag and state == claude_hooks.STATUS_STALE:
        report["notes"].append(
            "the reply-language hooks in %s are out of date (%s); run: %s"
            % (where, ", ".join(claude["reasons"]), claude_hooks.FIX_COMMAND)
        )
    elif not tag and claude_hooks.installed(claude):
        report["notes"].append(
            "the reply-language hooks are in %s but no language.reply is set: they stay silent; "
            "`%s` removes them" % (where, claude_hooks.UNINSTALL_COMMAND)
        )
    if claude.get("hooks_disabled"):
        report["notes"].append("%s sets disableAllHooks: Claude Code runs none of its hooks" % where)


def _reviewer_entry(
    label: str,
    reviewer: Dict[str, Any],
    detections: Dict[str, Any],
    report: Dict[str, Any],
    adapter_errors: Dict[str, str],
) -> Dict[str, Any]:
    """One reviewer as doctor reports it, of either panel.

    Its model is resolved as a role's is, and so is its ``high_risk_model``,
    against the same provider: a family that will not resolve fails the
    high-risk rounds, which are the ones that matter most.
    """
    load_errors = len(report["user_providers"]["errors"])
    # Every seat of either panel runs read-only, whatever its label says.
    entry = _describe_role(
        label, reviewer, detections, report["problems"], adapter_errors, load_errors, read_only=True
    )
    entry["id"] = reviewer.get("id")
    entry["role"] = reviewer.get("role", "general")
    when = opt_mod.reviewer_condition(reviewer)
    if when != opt_mod.WHEN_ALWAYS:
        entry["when"] = when
        # The label is kept on the entry, so the renderer never has to
        # rebuild one from the bare kind.
        entry["condition"] = opt_mod.condition_label(reviewer)
        if when == opt_mod.WHEN_PATHS:
            entry["paths"] = [redact(pattern) for pattern in opt_mod.reviewer_paths(reviewer)]
    if reviewer.get("relevance") is not None:
        entry["relevance"] = reviewer.get("relevance")
    risk_model = reviewer.get("high_risk_model")
    if isinstance(risk_model, dict):
        shown: Dict[str, Any] = {"family": risk_model.get("family", "")}
        # Only once the seat itself resolved: a missing CLI or a broken
        # adapter is already a problem above, and would only be said twice.
        if entry.get("status") == "ok":
            switched = {"provider": reviewer.get("provider"), "model": risk_model}
            described = _describe_role(
                "%s (high-risk model)" % label,
                switched,
                detections,
                report["problems"],
                adapter_errors,
                load_errors,
                read_only=True,
            )
            shown.update({key: described[key] for key in ("status", "resolved") if key in described})
        entry["high_risk_model"] = shown
    return entry


def _role_patterns_problems(report: Dict[str, Any], settings: Dict[str, Any], seats: Sequence[Any]) -> None:
    """A role relevance rule with no pattern of its own to judge by.

    ``config validate`` accepts ``security_paths: []`` -- a list replaced on
    purpose may be empty -- but with the rule on, it leaves a security seat
    that opts in (``relevance: security``) out of every round no high-risk
    path reaches, which is worth a problem
    here as no high-risk pattern at all is for a ``when: high-risk`` seat.
    A rule no seat of either panel is judged by leaves nobody out, so its
    empty list is no problem.
    """
    if not opt_mod.skip_unneeded_roles(settings):
        return
    rules = {opt_mod.relevance_rule(seat) for seat in seats}
    for key, patterns in (
        ("security_paths", opt_mod.security_patterns(settings)),
        ("architecture_paths", opt_mod.architecture_patterns(settings)),
    ):
        if key.split("_")[0] in rules and not patterns:
            report["problems"].append(
                "optimization.%s: no pattern in force, so the %s rule finds nothing to keep its seat "
                "for; add patterns to %s or extra_%s, or set optimization.skip_unneeded_roles false"
                % (key, key.split("_")[0], key, key)
            )


def _code_extras_note(report: Dict[str, Any], loaded: config_mod.LoadedConfig) -> None:
    """Code extras that do not review designs, because the fit's design panel does.

    A design round with no design panel runs the code panel, extras
    included; one on the preset's design panel runs that panel alone. A
    note, since an extra meant for code review alone is a fine choice.
    """
    if loaded.design_panel_source != "fit":
        return
    designing = {reviewer.get("id") for reviewer in loaded.design_reviewers() if isinstance(reviewer, dict)}
    files = ((loaded.global_path, loaded.global_layer), (loaded.project_path, loaded.project_layer))
    for path, layer in files:
        extras = layer.get(config_mod.CODE_PANEL.extras)
        if not path or not isinstance(extras, list):
            continue
        ids = [
            str(extra.get("id"))
            for extra in extras
            if isinstance(extra, dict) and extra.get("id") not in designing
        ]
        if not ids:
            continue
        message = (
            "%s in %s: %s review code only; design rounds run preset %s's design panel "
            "(add them to %s as well to review designs too)"
        )
        keys = config_mod.CODE_PANEL.extras, config_mod.DESIGN_PANEL.extras
        report["notes"].append(message % (keys[0], path, ", ".join(ids), loaded.preset, keys[1]))


def _antigravity_live(
    report: Dict[str, Any],
    project_root: str,
    plugin_root: Optional[str] = None,
    home: Optional[str] = None,
) -> None:
    """An Antigravity install that is this checkout, and what else it would load.

    The installer refuses to link a checkout whose root holds something
    Antigravity loads on its own, but only at link time; a later checkout can
    add one, and it goes live on the next restart. A location is live when it
    resolves to this root: a link or junction to it, or the checkout itself
    sitting there. A copy elsewhere never does. A checkout registered through
    a plugins.json entry, or a copy staged by `agy plugin install`, is not
    checked: the docs say so.
    """
    plugin_root = PLUGIN_ROOT if plugin_root is None else plugin_root
    home = user_home() if home is None else home
    info: Dict[str, Any] = {"root": plugin_root, "live": [], "autoload": []}
    report["antigravity"] = info
    for _scope, location in hosts.antigravity_install_locations(project_root, home):
        if hosts.resolves_to(location, plugin_root):
            info["live"].append(location)
    if not info["live"]:
        return
    scan = hosts.antigravity_autoload(plugin_root)
    info["autoload"] = scan.entries
    report["problems"].extend(scan.errors)
    if not scan.entries:
        return
    shown = ", ".join("rules/" if entry == "rules" else entry for entry in scan.entries)
    for location in info["live"]:
        report["problems"].append(
            "Antigravity loads this checkout through %s and would also load %s on its next start; "
            "remove them, or replace it with a copy install (--copy, or -Copy in PowerShell)"
            % (location, shown)
        )


def _live_check_note(name: str, version: str, status: Dict[str, Any], report: Dict[str, Any]) -> None:
    """A CLI version that never went through scripts/smoke_live.py here.

    A CLI update is when its output or flags can drift from the adapter. Not
    for a failed check: whoever ran it has seen the failure. Not for a record
    inside the workspace either: the script would refuse to write it.
    """
    if status["status"] != "absent" or status.get("problem") == verified.SMOKE_INSIDE_WORKSPACE:
        return
    last = status.get("last_passed")
    report["notes"].append(
        "%s %s has not been live-checked on this machine (last passed: %s); "
        "run %s -- it spends a few real tokens"
        % (name, version, last["version"] if last else "never", _smoke(name))
    )


def _smoke(name: str) -> str:
    """The live check's command line for ``name``, by the script's absolute path.

    ``scripts/smoke_live.py`` relative to the current directory exists only
    in a checkout run from its root; an installed plugin is elsewhere (#297).
    """
    script = '"%s"' % SMOKE_SCRIPT if " " in SMOKE_SCRIPT else SMOKE_SCRIPT
    return "python %s --provider %s" % (script, name)


def _default_patterns_note(report: Dict[str, Any], settings: Dict[str, Any]) -> None:
    """A high-risk reviewer judged by patterns nobody chose for this repository.

    A note, not a problem: the defaults can be exactly right. They fit the
    common names and miss a repository's own, and a reviewer that then almost
    never runs looks no different from one that has nothing to say. No pattern
    in force at all is a validation problem already.
    """
    conditional = [
        str(entry.get("id")) for entry in report["reviewers"] if entry.get("when") == opt_mod.WHEN_HIGH_RISK
    ]
    if not conditional or not opt_mod.default_patterns_only(settings):
        return
    report["notes"].append(
        "%s: when: high-risk, judged by the built-in high_risk_paths only. If this repository's "
        "sensitive paths have other names, add them to optimization.extra_high_risk_paths."
        % ", ".join(conditional)
    )


def _describe_role(
    label: str,
    spec: Any,
    detections: Dict[str, Any],
    problems: List[str],
    adapter_errors: Dict[str, str],
    load_errors: int,
    missing_hint: str = "",
    read_only: bool = False,
) -> Dict[str, Any]:
    """One seat as doctor reports it.

    ``read_only`` is whether the seat always runs read-only -- the
    orchestrator, the architect, and every seat of either review panel -- and
    is passed by the caller, which knows what it is describing. It used to be
    read off the label, which missed "Design reviewer ..." (#295).
    """
    entry: Dict[str, Any] = {"label": label}
    if not isinstance(spec, dict):
        entry["status"] = "missing"
        problems.append("%s: not configured" % label)
        return entry
    provider_name = str(spec.get("provider") or "")
    entry["provider"] = provider_name
    model_spec = spec.get("model") or {}
    entry["family"] = model_spec.get("family", "")
    entry["version_policy"] = model_spec.get("version", "latest")

    # Reported before the CLI checks below: whether an option is going to be
    # ignored is a fact about the configuration, true whether or not the CLI
    # that would have honoured it happens to be installed.
    _describe_options(entry, spec, label, problems, read_only)

    detection = detections.get(provider_name)
    if detection is None and provider_name in adapter_errors:
        entry["status"] = "adapter-error"
        entry["error"] = adapter_errors[provider_name]
        problems.append(
            "%s: %s adapter failed during diagnosis (see the provider block above)" % (label, provider_name)
        )
        return entry
    if detection is None:
        entry["status"] = "unknown-provider"
        problem = "%s: unknown provider %r" % (label, provider_name)
        if load_errors:
            problem += "; %d user provider module(s) failed to load, see User providers" % load_errors
        if user_providers_disabled():
            problem += "; user adapters are disabled by %s" % USER_PROVIDERS_DISABLED_ENV
        problems.append(problem)
        return entry
    if not detection.installed:
        entry["status"] = "cli-missing"
        problem = "%s: %s CLI is not installed" % (label, provider_name)
        problems.append(problem + ("; %s" % missing_hint if missing_hint else ""))
        return entry

    try:
        resolved = get_provider(provider_name).resolve_model(model_spec)
        if not isinstance(resolved, ResolvedModel):
            raise TypeError("resolve_model() returned %s, not a ResolvedModel" % type(resolved).__name__)
    except ModelResolutionError as exc:
        entry["status"] = "unresolvable-model"
        entry["error"] = str(exc)
        problems.append("%s: %s" % (label, exc))
        return entry
    except Exception as exc:
        # A user adapter can raise anything from its resolution code; the
        # point of doctor is to say so rather than to fall over with it.
        entry["status"] = "adapter-error"
        entry["error"] = describe_exception(exc)
        problems.append("%s: %s adapter raised %s" % (label, provider_name, entry["error"]))
        return entry
    entry["status"] = "ok"
    entry["resolved"] = resolved.display
    entry["resolution_source"] = resolved.source
    return entry


def _describe_options(
    entry: Dict[str, Any], spec: Dict[str, Any], label: str, problems: List[str], read_only: bool
) -> None:
    options = spec.get("options")
    if not isinstance(options, dict):
        return
    entry["options"] = {key: value for key, value in options.items() if key != "args"}
    if read_only:
        ignored = _ignored_options(label, options, problems)
        if ignored:
            entry["ignored_options"] = ignored


def _ignored_options(label: str, options: Dict[str, Any], problems: List[str]) -> List[str]:
    """Report the options a read-only seat drops at run time; return their names.

    For a role, a reviewer of either panel, and a read-only role's
    ``model_tiers`` entry, whose ``options`` replace the role's for its runs
    and are dropped the same way (#295).
    """
    ignored = sorted(set(options) & READ_ONLY_IGNORED_OPTIONS)
    if ignored:
        problems.append(
            "%s: %s ignored -- planning and review stages always run read-only"
            % (label, ", ".join("options.%s" % key for key in ignored))
        )
    return ignored


#: Options that would loosen a sandbox. Harmless on the implementer and fixer,
#: silently overridden everywhere else -- so say so out loud instead.
READ_ONLY_IGNORED_OPTIONS = {"permission_mode", "sandbox", "approve", "skip_permissions", "tools"}


class SeatEnforcement(NamedTuple):
    """What one read-only seat's provider enforcement makes of it."""

    problems: List[str]
    notes: List[str]
    #: The warned status the seat runs under, or None.
    read_only: Optional[str]


def seat_enforcement(
    label: str, provider_name: str, enforcement: Dict[str, Any], refused: bool = False, key: str = ""
) -> SeatEnforcement:
    """A read-only seat on a provider whose read-only runs are refused, or warned about.

    Refused is a problem. Warned is a note -- the run goes ahead, from the
    global file or the global preset's fit -- unless the seat came with the
    project file (``refused``), which ``read_only_arg_warnings`` has already
    made a problem of. Any other status, ``error`` included, is neither. A
    seat whose block ``key`` is in ``config_policy.STRICT_READ_ONLY_BLOCKS``
    refuses warned providers, so for it warned is a problem too, worded as
    ``config_policy`` words it.
    """
    problems: List[str] = []
    notes: List[str] = []
    read_only: Optional[str] = None
    status = enforcement.get("status")
    if status in REFUSED_ENFORCEMENT:
        problems.append("%s: read-only runs are refused -- %s" % (label, enforcement.get("detail")))
    elif status in WARNED_ENFORCEMENT:
        read_only = status
        if key in policy_mod.STRICT_READ_ONLY_BLOCKS and not refused:
            problems.append(
                "%s: %s%s"
                % (label, unenforced_warning(provider_name, enforcement), policy_mod.STRICT_SEAT_SUFFIX)
            )
        elif not refused:
            notes.append(
                "%s: read-only runs are NOT enforced by %s (allowed, warned) -- %s"
                % (label, provider_name, enforcement.get("detail"))
            )
    return SeatEnforcement(problems, notes, read_only)


def _enforcement_report(
    label: str,
    spec: Any,
    report: Dict[str, Any],
    seat: Optional[Dict[str, Any]] = None,
    refused: bool = False,
    key: str = "",
) -> None:
    """``seat_enforcement`` of a seat, added to ``report``; ``seat["read_only"]`` set when warned."""
    if not isinstance(spec, dict):
        return
    name = str(spec.get("provider") or "")
    entry = report["providers"].get(name) or {}
    found = seat_enforcement(label, name, entry.get("read_only_enforcement") or {}, refused, key)
    report["problems"].extend(found.problems)
    report["notes"].extend(found.notes)
    if seat is not None and found.read_only is not None:
        seat["read_only"] = found.read_only


def enforcement_line(enforcement: Dict[str, Any]) -> str:
    """How an enforcement status reads on the provider's line.

    ``partial`` carries its detail on the line itself: what it does not cover
    is the part a reader must not miss.
    """
    status = enforcement.get("status")
    mechanism = enforcement.get("mechanism") or ""
    detail = enforcement.get("detail") or ""
    if status == "verified":
        return "enforced by %s" % mechanism
    if status == "partial":
        return "enforced by %s; %s" % (mechanism, detail)
    if status == "unenforced":
        return "NOT ENFORCED (runs allowed, warned) -- %s" % detail
    if status == "unsupported":
        return "NOT ENFORCEABLE -- %s" % detail
    if status == "unverified":
        return "UNVERIFIED -- %s" % detail
    if status == "not-checked":
        return "not checked (--fast)"
    if status == "error":
        return "adapter error -- %s" % detail
    return "not reported by this adapter"


def _resume_line(name: str, support: Dict[str, Any]) -> str:
    """Whether ``run architect --resume`` continues a session on this CLI.

    Not a problem either way: a run that cannot resume runs fresh.
    """
    status = support.get("status")
    detail = support.get("detail") or ""
    if status == "verified":
        if not support.get("version"):
            return "verified (%s)" % detail
        where = "built-in" if support.get("source") == "built-in" else "record: %s" % _record(support)
        version, verified_at = support["version"], support.get("verified_at")
        return "verified for %s %s on %s (%s)" % (name, version, verified_at, where)
    if status == "trusted":
        where = "built-in" if support.get("source") == "built-in" else "record: %s" % _record(support)
        version, newer_than = support.get("version"), support.get("newer_than")
        smoke = _smoke(name)
        return "trusted for %s %s as newer than %s (verified on %s, %s); not verified itself -- run %s" % (
            name,
            version,
            newer_than,
            support.get("verified_at"),
            where,
            smoke,
        )
    if status == "unverified":
        return "UNVERIFIED -- %s; --resume runs fresh until then" % detail
    if status == "unsupported":
        return "NOT SUPPORTED -- %s" % detail
    if status == "not-checked":
        return "not checked (--fast)"
    return "not reported by this adapter"


def _record(support: Dict[str, Any]) -> str:
    return config_paths.describe_location(support.get("record"), support.get("record_real"))


def _live_check_line(version: Any, status: Dict[str, Any]) -> str:
    """Whether scripts/smoke_live.py has run this CLI version on this machine."""
    if status.get("status") == "version-unavailable":
        return "version unavailable"
    if status.get("problem"):
        return str(status["problem"])
    entry = status.get("entry") or {}
    day = str(entry.get("checked_at") or "")[:10]
    if status.get("status") == "passed":
        skipped = len(entry.get("skipped") or [])
        return "passed for %s on %s%s" % (version, day, ", %d skipped" % skipped if skipped else "")
    if status.get("status") == "failed":
        return "FAILED for %s on %s (%s)" % (version, day, ", ".join(entry.get("failed") or []))
    last = status.get("last_passed")
    if last:
        last_day = str(last.get("checked_at") or "")[:10]
        return "not run for %s (last passed: %s on %s)" % (version, last.get("version"), last_day)
    return "never run on this machine"


def render(report: Dict[str, Any]) -> str:
    lines = _environment_lines(report)
    for name, entry in report["providers"].items():
        lines += _provider_lines(name, entry)
    store = bool(report["platform"].get("store_python"))
    lines += _user_provider_lines(report.get("user_providers") or {}, store)
    lines.append("")
    lines += _config_lines(report["config"], report.get("language"))
    lines += _roles_lines(report)
    lines += _closing_lines(report)
    return "\n".join(lines) + "\n"


def _environment_lines(report: Dict[str, Any]) -> List[str]:
    """The title and the platform, each followed by a blank line."""
    lines: List[str] = ["AI Development Orchestrator -- doctor", ""]
    platform_info = report["platform"]
    lines.append(
        "Environment: %s %s / Python %s%s"
        % (
            platform_info["system"],
            platform_info["release"],
            platform_info["python"],
            " (Microsoft Store package)" if platform_info.get("store_python") else "",
        )
    )
    lines.append("")
    return lines


def _provider_lines(name: str, entry: Dict[str, Any]) -> List[str]:
    """One provider's block, ending in a blank line."""
    lines = ["%s (%s)" % (entry.get("display_name", name), name)]
    if entry.get("adapter_error"):
        lines.append("  Installed: unknown (adapter failed)")
    else:
        lines.append("  Installed: %s" % ("yes" if entry.get("installed") else "no"))
    lines.append("  Source: %s" % describe_origin(name))
    if entry.get("adapter_error"):
        lines.append("  Adapter error: %s" % entry["adapter_error"])
    elif entry.get("installed"):
        lines.append("  Version: %s" % (entry.get("version") or "unknown"))
        lines.append(
            "  Authentication: %s (credential presence only, not verified)"
            % entry.get("authentication", "unknown")
        )
        lines.append("  Model selection: %s" % entry.get("model_selection", "unknown"))
        models = entry.get("models") or []
        if models:
            shown = ", ".join(m["label"] for m in models[:6])
            lines.append("  Models (%s): %s" % (entry.get("model_discovery", "?"), shown))
        if entry.get("read_only_enforcement"):
            lines.append("  Read-only runs: %s" % enforcement_line(entry["read_only_enforcement"]))
        if entry.get("resume_support"):
            lines.append("  Resume: %s" % _resume_line(name, entry["resume_support"]))
        if entry.get("live_check"):
            live = _live_check_line(entry.get("version"), entry["live_check"])
            lines.append("  Live check: %s" % live)
    else:
        if entry.get("error"):
            lines.append("  Detail: %s" % entry["error"])
        # Only a static report reaches here: what an absent CLI's
        # enforcement would be is otherwise not known.
        enforcement = entry.get("read_only_enforcement") or {}
        if enforcement.get("status") not in (None, "not-checked"):
            lines.append("  Read-only runs: %s" % enforcement_line(enforcement))
    # A user adapter's declaration, known whether or not its CLI is there.
    fit_note = (entry.get("preset_fit") or {}).get("note")
    if fit_note:
        lines.append("  Preset fitting: %s" % fit_note)
    lines.append("")
    return lines


def _home_relative(path: str) -> str:
    """``path`` with the user's home spelled ``~``, and forward slashes."""
    home = os.path.expanduser("~")
    if os.path.normcase(path).startswith(os.path.normcase(home + os.sep)):
        path = "~" + path[len(home) :]
    return path.replace("\\", "/")


def _language_line(language: Dict[str, Any]) -> str:
    """``ja (global) -- Claude Code: Stop-hook rewrite + reminder (hooks in ~/.claude/settings.json);
    Codex, Antigravity: rule 11 only``."""
    tag = language.get("reply")
    if not tag:
        return "not set (language.reply; replies follow the user's language)"
    claude = (language.get("hosts") or {}).get("claude") or {}
    status = claude.get("status")
    where = "hooks in %s" % _home_relative(str(claude.get("settings_path") or "settings.json"))
    if status == claude_hooks.STATUS_UNREADABLE:
        enforced = "rule 11 only (its settings file does not parse)"
    elif status == claude_hooks.STATUS_STALE:
        reasons = ", ".join(claude.get("reasons") or [])
        enforced = "hooks out of date (%s) -- run: %s" % (reasons, claude_hooks.FIX_COMMAND)
    elif status != claude_hooks.STATUS_INSTALLED:
        enforced = "rule 11 only (no hooks installed -- run: %s)" % claude_hooks.FIX_COMMAND
    elif claude.get("hooks_disabled"):
        enforced = "rule 11 only (disableAllHooks is set)"
    elif language.get("rewrite") and language.get("check") != "none":
        enforced = "Stop-hook rewrite + reminder (%s)" % where
    else:
        enforced = "reminder only (%s)" % where
    return "%s (%s) -- Claude Code: %s; Codex, Antigravity: rule 11 only" % (
        tag,
        language.get("layer", "default"),
        enforced,
    )


def _config_lines(config_info: Dict[str, Any], language: Optional[Dict[str, Any]] = None) -> List[str]:
    """The config files, the preset in force and the reply language, ending in a blank line."""
    lines = ["Config"]
    real = config_info.get("global_real")
    lines.append("  Global: %s" % config_paths.describe_location(config_info.get("global"), real))
    lines.append("  Project override: %s" % config_info.get("project_override"))
    preset = config_info.get("preset") or {}
    preset_name = preset.get("name")
    if preset:
        installed = preset.get("fitted_to") or []
        described = presets_mod.describe(preset_name, preset.get("source") or "", installed)
        lines.append("  Preset: %s" % described)
    if config_info.get("using_builtin_defaults"):
        source = "built-in defaults, fitted as preset %s" % (preset_name or presets_mod.DEFAULT)
        lines.append("  Source: %s (`config setup --preset <name>` saves one)" % source)
    if language is not None:
        lines.append("  Reply language: %s" % _language_line(language))
    lines.append("")
    return lines


def _roles_lines(report: Dict[str, Any]) -> List[str]:
    """Each role, its options, and the reviewer panel."""
    lines = ["Roles"]
    shown = ROLE_LABELS
    for judge_label in (RISK_JUDGE_LABEL, UNITS_JUDGE_LABEL):
        if judge_label[0] in report["roles"]:
            shown = (*shown, judge_label)
    for key, _label in shown:
        entry = report["roles"].get(key, {})
        mode = " (mode: %s)" % entry["mode"] if "mode" in entry else ""
        lines.append("  %-13s %s%s" % (entry.get("label", key) + ":", _role_line(entry), mode))
    for key, _label in shown:
        entry = report["roles"].get(key, {})
        if entry.get("options"):
            lines.append("      %s options: %s" % (key, entry["options"]))
    reviewers = report["reviewers"]
    lines.append("  %-13s %d" % ("Reviewers:", len(reviewers)))
    for index, entry in enumerate(reviewers, 1):
        role = entry.get("role", "general")
        if entry.get("when"):
            role += " (when: %s)" % entry.get("condition", entry["when"])
        origin = str(entry.get("origin") or "")
        if origin.endswith(" extra"):
            role += " (extra: %s)" % origin[: -len(" extra")]
        lines.append("    %d. %s / %s / %s" % (index, entry.get("id"), _role_line(entry), role))
    # Only once a file sets a design panel: without one a design round runs
    # the panel listed above, and saying so on every report is noise. Read
    # with .get, as a report built before the design panel had neither key.
    design = report.get("design_reviewers") or []
    source = str(report.get("design_panel_source") or "code")
    if source != "code" or any("status" in entry for entry in design):
        lines.append("  %-13s %d (%s)" % ("Design:", len(design), DESIGN_PANEL_SOURCES.get(source, source)))
        for index, entry in enumerate(design, 1):
            # A seat copied from the code panel is that seat, diagnosed above.
            seat = _role_line(entry) if "status" in entry else "as in Reviewers"
            role = entry.get("role", "general")
            lines.append("    %d. %s / %s / %s" % (index, entry.get("id"), seat, role))
    return lines


def _closing_lines(report: Dict[str, Any]) -> List[str]:
    """The problems, or that there are none, then any notes; each after a blank line."""
    lines: List[str] = []
    if report["problems"]:
        lines += ["", "Problems"]
        for problem in report["problems"]:
            lines.append("  - %s" % problem)
    else:
        lines += ["", "No problems found."]
    if report.get("notes"):
        lines += ["", "Notes"]
        for note in report["notes"]:
            lines.append("  - %s" % note)
    return lines


def _user_provider_lines(info: Dict[str, Any], store: bool = False) -> List[str]:
    """Always shown, so the extension point and its path are never a secret.

    ``store``: a Microsoft Store Python, whose private copy is merged with the
    directory; any other redirect, such as a link, simply moves it.
    """
    lines = ["User providers"]
    directory = info.get("directory")
    real = info.get("directory_real")
    if not info.get("enabled", True):
        lines.append("  Directory: %s" % config_paths.describe_location(directory, real))
        lines.append("  Disabled by %s; nothing imported" % USER_PROVIDERS_DISABLED_ENV)
        return lines
    if not info.get("present"):
        shown = config_paths.describe_location(directory, real)
        lines.append("  Directory: %s (not present; nothing imported)" % shown)
        return lines
    if real is not None and store:
        merged = "merged with this Python's private copy at %s (the private copy wins for a name in both)"
        lines.append("  Directory: %s, %s" % (directory, merged % real))
    else:
        lines.append("  Directory: %s" % config_paths.describe_location(directory, real))
    lines.append("  Code in this directory is imported at startup, from outside the plugin.")
    loaded = info.get("loaded") or []
    if not loaded:
        lines.append("  Imported: none")
    for item in loaded:
        path = config_paths.describe_location(item["path"], item.get("path_real"))
        lines.append("  Imported: %s  <- %s" % (item["name"], path))
    for failure in info.get("errors") or []:
        path = config_paths.describe_location(failure["path"], failure.get("path_real"))
        lines.append("  Failed:   %s -- %s" % (path, failure["error"]))
    for item in info.get("problems") or []:
        path = config_paths.describe_location(item["path"], item.get("path_real"))
        lines.append("  Problem:  %s -- %s" % (path, item["problem"]))
    return lines


def _role_line(entry: Dict[str, Any]) -> str:
    if entry.get("status") == "ok":
        return "%s / %s / %s" % (
            entry.get("provider"),
            entry.get("family") or "default",
            entry.get("version_policy", "latest"),
        )
    return "%s / %s (%s)" % (
        entry.get("provider", "?"),
        entry.get("family") or "default",
        entry.get("status", "unknown"),
    )


def exit_code(report: Dict[str, Any]) -> int:
    return 1 if report.get("problems") else 0
