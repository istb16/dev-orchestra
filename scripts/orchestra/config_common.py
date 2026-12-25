"""What every part of the configuration reads: its constants, the built-in
defaults, ``ConfigError`` and the readers of a few values.

The lowest of the ``config_*`` modules; ``config`` re-exports its public names.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, TypeGuard

from . import config_trust
from . import optimization as opt_mod
from .clocks import MAX_SECONDS, is_seconds
from .review_common import DEFAULT_EXCLUDE

#: The version of the configuration format this code reads and composes.
#: Not what a writer stamps: see :data:`WRITE_VERSION`.
CONFIG_VERSION = 2

#: The version a writer stamps on a file that says none, unless that file
#: sets ``roles:`` (:func:`stamp_version`). 1.x reads the same project file
#: name and requires version 1, so until T10 no v2 mark goes into a file
#: that does not need one (T1 plan, Risks R6). A file a writer edits keeps
#: its own unless the edit gave it ``roles:`` (:func:`finish_layer`).
WRITE_VERSION = 1

#: The versions a configuration file may say, each file checked on its own
#: when it is read (T1 plan section 9). Version 1 is read so the configuration
#: the moved tests write still loads; it is no compatibility promise (T10).
ACCEPTED_VERSIONS = (1, 2)

#: The 2.0 block that seats a role on a provider: ``roles.<role>`` is
#: ``{provider, model}`` for a launched ``roles.ROLES`` name.
ROLES_KEY = "roles"

#: The version a file must say to set :data:`ROLES_KEY`: the file that sets
#: it, whatever another layer says.
ROLES_VERSION = 2


def stamp_version(layer: Dict[str, Any]) -> int:
    """The version a writer puts on ``layer`` when it says none:
    :data:`ROLES_VERSION` for a file that sets ``roles:``, else :data:`WRITE_VERSION`."""
    return ROLES_VERSION if layer.get(ROLES_KEY) is not None else WRITE_VERSION


def _is_write_version(version: Any) -> bool:
    """``version`` is :data:`WRITE_VERSION` itself: an int, not ``True`` or ``"1"``."""
    return type(version) is int and version == WRITE_VERSION


def finish_layer(layer: Dict[str, Any]) -> Dict[str, Any]:
    """``layer`` with the version it is saved under, decided after the edit.

    Every writer calls this last, on the layer as edited: whether it needs
    :data:`ROLES_VERSION` depends on whether it sets ``roles:``, which only
    the edit settles. A file with no version gets :func:`stamp_version`; one
    at :data:`WRITE_VERSION` that the edit gave ``roles:`` is raised to
    :data:`ROLES_VERSION`, as validation requires. Any other version is the
    file's own and is kept, for validation to judge.
    """
    if "version" not in layer:
        layer["version"] = stamp_version(layer)
    elif layer.get(ROLES_KEY) is not None and _is_write_version(layer["version"]):
        layer["version"] = ROLES_VERSION
    return layer


#: The keys a ``roles.<role>`` entry may have.
ROLES_ENTRY_KEYS = ("provider", "model")

#: The ``roles.<role>`` entries held strictly, as ``STRICT_READ_ONLY_BLOCKS``:
#: a provider whose read-only runs are only warned about is refused there.
STRICT_V2_ROLES = ("judge_units",)
#: Ceiling on ``workspace.stale_notice_days`` (100 years). Commands load the
#: configuration unvalidated, so an unbounded integer would reach every one.
STALE_NOTICE_MAX_DAYS = 36500

#: Bounds on ``progress.interval_seconds``: how often the orchestrator reports
#: on a long run, and so the default wait of ``jobs wait``. They bound
#: ``progress.wait_seconds`` too.
PROGRESS_INTERVAL_MIN = 30
PROGRESS_INTERVAL_MAX = 3600

#: The wait of ``jobs wait`` under ``progress.updates: false`` with no
#: ``wait_seconds``: no report is wanted, so the wait is as long as a host's
#: 600 s command limit allows with a margin, and below the default stuck notice.
PROGRESS_OFF_WAIT_SECONDS = 540

#: The longest default wait of ``jobs wait``. A host runs it as one command,
#: and Claude Code's Bash tool stops a command at 600 s, so a longer wait would
#: be cut off before it printed anything. ``--timeout`` can still go past it.
PROGRESS_WAIT_MAX = 570

#: Ceiling on ``implementation.max_parallel``: the number of concurrent ledger
#: charges measured to be safe.
MAX_PARALLEL_UNITS = 8

KNOWN_ROLES = ("orchestrator", "architect", "implementer", "review_fixer")

#: Roles whose runs are plan or review, never implement. Reviewers are too.
READ_ONLY_ROLES = ("orchestrator", "architect")

#: The write roles, which ``project_write_refusals`` looks at.
WRITE_ROLES = tuple(role for role in KNOWN_ROLES if role not in READ_ONLY_ROLES)

#: The roles whose run prompt carries their ``instructions``. The
#: orchestrator's are followed by the session from ``status`` instead.
PROMPTED_ROLES = tuple(role for role in KNOWN_ROLES if role != "orchestrator")

#: The keys of ``instructions``: the run roles, then the two review panels.
INSTRUCTION_ROLES = (*KNOWN_ROLES, "reviewers", "design_reviewers")

#: The total deadline of one ``run`` of each role, in seconds. The implementer
#: gets an hour: measured implementer runs went past half an hour, and one was
#: killed at 1800. Reviewers are bounded by ``review.timeout_seconds`` instead.
RUN_TIMEOUT_DEFAULTS = {
    "orchestrator": 1800,
    "architect": 1800,
    "implementer": 3600,
    "review_fixer": 1800,
}

#: The risk judge's role block: top-level, outside ``KNOWN_ROLES``, so it is
#: never required and stays out of presets, the wizard and ``run``.
RISK_JUDGE_ROLE = "risk_judge"

#: The values ``optimization.risk_judge`` accepts in stage 1: ``rules``
#: decides from the path patterns alone, ``record`` also runs the judge and
#: records its verdict beside theirs without acting on it.
RISK_JUDGE_MODES = ("rules", "record")

#: Values a later stage will accept, refused for now as not available yet.
RISK_JUDGE_LATER = ("ai-escalate", "ai")

#: The statuses of a risk judge record the judge ran for: its attempt was
#: spent and its answer, or how it failed, is the round's. ``failed`` counts
#: only with ``attempted`` (``risk_judge_ran``).
RISK_JUDGE_RAN = ("ok", "failed", "timed_out", "stalled", "unparsed")


def risk_judge_ran(record: Dict[str, Any]) -> bool:
    """Whether the judge ran for this saved risk judge record.

    ``failed`` is also what an error before any run gives, so it counts only
    with ``attempted``; a record saved before that marker existed never has
    it. The judge and ``optimization report`` both decide by this which of a
    round's records is its own.
    """
    status = record.get("status")
    if status == "failed":
        return record.get("attempted") is True
    return status in RISK_JUDGE_RAN


#: The total deadline of one risk judge run, in seconds, unless
#: ``run.timeout_seconds.risk_judge`` says otherwise.
RISK_JUDGE_TIMEOUT = 180

#: The units judge's role block: top-level and opt-in like the risk judge's.
#: When it is set, every plan ``run architect`` writes is judged for a
#: ``## Units`` split before design review. The block alone turns it on.
UNITS_JUDGE_ROLE = "units_judge"

#: The total deadline of one units judge run, in seconds, unless
#: ``run.timeout_seconds.units_judge`` says otherwise.
UNITS_JUDGE_TIMEOUT = 300

#: Every top-level role block that names a provider: the run roles, then the
#: judges. What reads role blocks reads them through this, so a judge is
#: never left out of one by hand.
ROLE_BLOCKS = (*KNOWN_ROLES, RISK_JUDGE_ROLE, UNITS_JUDGE_ROLE)

#: The ``ROLE_BLOCKS`` whose runs are read-only: the judges are.
READ_ONLY_BLOCKS = tuple(role for role in ROLE_BLOCKS if role not in WRITE_ROLES)

#: The ``READ_ONLY_BLOCKS`` that refuse a provider whose read-only runs are
#: only warned about, instead of running with the warning: the units judge
#: runs unattended on every plan. Read by ``config_policy`` (the run gate and
#: ``config validate``/``show``) and ``doctor``, both worded with
#: ``config_policy.STRICT_SEAT_SUFFIX``.
#: Seat labels, so the 2.0 seat ``roles.judge_units`` is here too.
STRICT_READ_ONLY_BLOCKS = (UNITS_JUDGE_ROLE, *("%s.%s" % (ROLES_KEY, role) for role in STRICT_V2_ROLES))

#: The default ``run.timeout_seconds`` of each of ``ROLE_BLOCKS``. Apart from
#: ``RUN_TIMEOUT_DEFAULTS``, which is what the default configuration writes.
ROLE_TIMEOUT_DEFAULTS = {
    **RUN_TIMEOUT_DEFAULTS,
    RISK_JUDGE_ROLE: RISK_JUDGE_TIMEOUT,
    UNITS_JUDGE_ROLE: UNITS_JUDGE_TIMEOUT,
}

#: The no-output deadline of a ``run`` that may change files, unless
#: ``review.idle_timeout_seconds`` is larger. Such a run runs the tests or a
#: build, which can be silent for longer than a reviewer ever is; with no
#: deadline at all, a wedged implementer would run until its total one (#273).
WRITE_RUN_IDLE_TIMEOUT_SECONDS = 1200

BUILTIN_ROLES = (
    "general",
    "security",
    "performance",
    "test",
    "architecture",
    "database",
    "frontend",
    "backend",
)

#: The specialist reviewer kinds: every built-in role but ``general``. The
#: risk judge is asked about each, and ``optimization report`` reads its
#: records by the same list.
SPECIALIST_KINDS = tuple(role for role in BUILTIN_ROLES if role != "general")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def is_valid_id(value: Any) -> TypeGuard[str]:
    """An id that is safe in a path and a command line: lower case, digits, ``.``, ``_`` and ``-``.

    The rule for any id this tool names things by (a reviewer's, a task's).
    """
    return isinstance(value, str) and bool(_ID_RE.match(value))


def is_valid_reviewer_id(value: Any) -> TypeGuard[str]:
    """The same rule ``validate`` applies, exposed for input-time checking."""
    return is_valid_id(value)


def whole_seconds(value: Any) -> bool:
    """A deadline in whole seconds: a positive int, not a bool, that a wait can hold."""
    return isinstance(value, int) and is_seconds(value)


def design_review_mode(value: Any) -> str:
    """``on``, ``off`` or ``auto`` for a ``review.design.enabled`` value.

    Null means the default, ``auto``. Anything else keeps the truth test the
    readers applied before ``auto`` existed, so a quoted ``"true"`` or a ``1``
    loaded without validation is still on and a ``0`` or ``""`` still off.
    """
    if value is None:
        return "auto"
    if isinstance(value, str) and value.strip().lower() == "auto":
        return "auto"
    return "on" if value else "off"


def approval_mode(value: Any) -> str:
    """``on``, ``off`` or ``auto`` for a ``design.require_approval`` value.

    Null means the default, ``auto``. Anything else keeps the truth test the
    readers applied before ``auto`` existed, as ``design_review_mode`` does.
    """
    if value is None:
        return "auto"
    if isinstance(value, str) and value.strip().lower() == "auto":
        return "auto"
    return "on" if value else "off"


def approval_mode_shown(mode: str) -> str:
    """How an ``approval_mode`` reads to the user, in ``config show`` and every note."""
    return {"on": "required", "off": "not required"}.get(
        mode, "auto (asks unless nobody is watching and the plan is low-risk)"
    )


#: The ``design.ask_questions`` modes, from the least to the most careful.
ASK_QUESTIONS_MODES = ("off", "auto", "on", "grill")

#: The modes a ``design.ask_questions`` string names; true and false are the others.
ASK_QUESTIONS_STRINGS = ("auto", "grill")

#: The modes under which the plan run needs an architect question round.
ROUND_REQUIRED_MODES = ("on", "grill")


def ask_questions_mode(value: Any) -> str:
    """One of ``ASK_QUESTIONS_MODES`` for a ``design.ask_questions`` value; null is off."""
    if isinstance(value, str) and value.strip().lower() in ASK_QUESTIONS_STRINGS:
        return value.strip().lower()
    if value is None:
        return "off"
    return "on" if value else "off"


def ask_questions_mode_shown(mode: str) -> str:
    """An ``ask_questions_mode`` as the setting is written: ``true``, ``false``, ``auto`` or ``grill``."""
    return {"on": "true", "off": "false"}.get(mode, mode)


def progress_updates_mode(value: Any) -> str:
    """``on``, ``off`` or ``auto`` for a ``progress.updates`` value.

    Null, and anything ``validate`` would refuse, is the default, ``auto``:
    the key has no older values to keep working, and the default is what the
    orchestrator did before the key existed.
    """
    if value is True:
        return "on"
    if value is False:
        return "off"
    return "auto"


class Progress(NamedTuple):
    """The ``progress`` block as ``progress_settings_of`` reads it."""

    #: ``on``, ``off`` or ``auto`` (``progress_updates_mode``).
    updates: str
    interval_seconds: int
    #: 0 means no stuck notice.
    quiet_notice_seconds: int
    #: The default wait of ``jobs wait``, null already resolved.
    wait_seconds: int


def progress_seconds(value: Any, maximum: int = PROGRESS_INTERVAL_MAX) -> Optional[int]:
    """``value`` when it is a usable ``interval_seconds`` (or, with ``maximum``, ``wait_seconds``), else None.

    The one test both the lenient reader and ``validate`` apply.
    """
    if isinstance(value, int) and not isinstance(value, bool) and PROGRESS_INTERVAL_MIN <= value <= maximum:
        return value
    return None


def progress_settings_of(data: Dict[str, Any]) -> Progress:
    """The ``progress`` block of ``data``, each value the default where it is absent or unusable.

    Read leniently, as ``stale_notice_days`` is: commands load unvalidated,
    and what the user is told must not hang on a value ``validate`` refuses.
    """
    defaults = default_config()["progress"]
    configured = data.get("progress")
    block = configured if isinstance(configured, dict) else {}
    interval = progress_seconds(block.get("interval_seconds"))
    if interval is None:
        interval = int(defaults["interval_seconds"])
    quiet = block.get("quiet_notice_seconds")
    if not (isinstance(quiet, int) and not isinstance(quiet, bool) and 0 <= quiet <= MAX_SECONDS):
        quiet = defaults["quiet_notice_seconds"]
    updates = progress_updates_mode(block.get("updates"))
    wait = progress_seconds(block.get("wait_seconds"), PROGRESS_WAIT_MAX)
    if wait is None:
        # Null: one report's worth, or under `off`, where no report is
        # wanted, the long wait; never past what a host lets one command run.
        wait = PROGRESS_OFF_WAIT_SECONDS if updates == "off" else min(interval, PROGRESS_WAIT_MAX)
    return Progress(updates, interval, quiet, wait)


class Implementation(NamedTuple):
    """The ``implementation`` block as ``implementation_settings_of`` reads it."""

    max_parallel: int
    hub_paths: List[str]
    #: ``worktree`` or ``after_merge``.
    unit_tests: str = "worktree"
    worktree_files: Tuple[str, ...] = ()


#: The values of ``implementation.unit_tests``.
UNIT_TESTS_MODES = ("worktree", "after_merge")


def implementation_settings_of(data: Dict[str, Any]) -> Implementation:
    """The ``implementation`` block of ``data``, each value the default where it is absent or unusable.

    Read leniently, as ``progress_settings_of`` is: commands load unvalidated.
    """
    defaults = default_config()["implementation"]
    configured = data.get("implementation")
    block = configured if isinstance(configured, dict) else {}
    cap = block.get("max_parallel")
    if not (isinstance(cap, int) and not isinstance(cap, bool) and 1 <= cap <= MAX_PARALLEL_UNITS):
        cap = defaults["max_parallel"]
    hubs = block.get("hub_paths")
    if not (isinstance(hubs, list) and all(isinstance(p, str) and p.strip() for p in hubs)):
        hubs = defaults["hub_paths"]
    unit_tests = block.get("unit_tests")
    if unit_tests not in UNIT_TESTS_MODES:
        unit_tests = defaults["unit_tests"]
    files = block.get("worktree_files")
    kept = tuple(p for p in files if isinstance(p, str) and p.strip()) if isinstance(files, list) else ()
    return Implementation(cap, list(hubs), unit_tests, kept)


#: ``budget.issue_usd`` when the global file sets none.
DEFAULT_ISSUE_USD = 20.0


def is_usd(value: Any) -> TypeGuard[float]:
    """A usable ``budget.issue_usd``: a finite number above zero, not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < math.inf


def issue_usd_of(data: Dict[str, Any]) -> float:
    """``budget.issue_usd`` of ``data``, or the default where it is absent or unusable."""
    block = data.get("budget")
    value = block.get("issue_usd") if isinstance(block, dict) else None
    return float(value) if is_usd(value) else DEFAULT_ISSUE_USD


class TestsSettings(NamedTuple):
    """The ``tests`` block as ``tests_settings_of`` reads it."""

    #: Each command's argv; empty when none is usable.
    commands: Tuple[Tuple[str, ...], ...]
    #: False only for an explicit ``guard: false``.
    guard: bool


def test_command_problem(command: Any) -> str:
    """Why ``command`` cannot be a ``tests.commands`` entry; "" when it can.

    An argv list of non-empty strings: nothing goes through a shell, so a
    string would be one program name with spaces in it.
    """
    if not isinstance(command, list) or not command:
        return "must be a non-empty list of strings (an argv; no shell)"
    if not all(isinstance(word, str) and word for word in command):
        return "every word must be a non-empty string"
    return ""


def tests_settings_of(data: Dict[str, Any]) -> TestsSettings:
    """The ``tests`` block of ``data``, read leniently and failing closed.

    A ``commands`` value with any unusable entry reads as no commands at all,
    which ``start`` refuses, rather than as the entries that happen to parse:
    running part of the suite and calling it tested is the worse answer.
    Anything but ``guard: false`` keeps the guard.
    """
    configured = data.get("tests")
    block = configured if isinstance(configured, dict) else {}
    commands = block.get("commands")
    usable: Tuple[Tuple[str, ...], ...] = ()
    if isinstance(commands, list) and not any(test_command_problem(command) for command in commands):
        usable = tuple(tuple(command) for command in commands)
    return TestsSettings(usable, block.get("guard") is not False)


#: A BCP 47 language tag, loosely: a primary subtag of two or three letters
#: and any number of further subtags. Enough to refuse a sentence or a typo
#: such as ``japanese``, without a registry to check every subtag against.
_LANGUAGE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")


def normalise_language_tag(value: Any) -> Optional[str]:
    """``value`` as a tag with its primary subtag in lower case, or None if it is not one."""
    if not isinstance(value, str) or not _LANGUAGE_TAG_RE.match(value):
        return None
    primary, _sep, rest = value.partition("-")
    return primary.lower() + ("-" + rest if rest else "")


def language_settings_of(data: Dict[str, Any]) -> Dict[str, Any]:
    """The ``language`` block of ``data``, with anything absent filled in.

    An explicit null means the default, as it does in ``design_settings``. A
    ``reply`` that is not a tag reads as unset, and only ``rewrite: false``
    turns the check off: commands and the hooks read the files unvalidated,
    and a value ``validate`` would refuse must not switch anything on.
    """
    settings = default_config()["language"]
    configured = data.get("language")
    if isinstance(configured, dict):
        settings["reply"] = normalise_language_tag(configured.get("reply"))
        settings["rewrite"] = configured.get("rewrite") is not False
    return settings


def workspace_dir_of(data: Dict[str, Any]) -> str:
    """``workspace.dir`` as written, or ``.ai`` for anything but a non-empty string.

    Commands and the hooks read the files unvalidated, and a ``dir: 5`` that
    ``validate`` refuses must not reach ``os.path`` and crash them.
    """
    workspace = data.get("workspace")
    directory = workspace.get("dir") if isinstance(workspace, dict) else None
    return directory if isinstance(directory, str) and directory.strip() else ".ai"


def vetted_project_layer(project_layer: Dict[str, Any], root: Optional[str] = None) -> Dict[str, Any]:
    """The project layer less what only the global file may set (``config_trust``).

    The one place the rules are applied: ``compose`` merges this, the
    reply-language hook reads it, and ``config_policy`` reports what it left
    out. With ``root``, the repository a command runs in, a ``workspace.dir``
    a link takes out of it goes too; ``compose`` is not given one, so
    ``workspace_dir_in`` drops that one where the workspace is resolved.
    """
    return config_trust.without_ignored(project_layer, root)


def workspace_dir_in(
    root: str, data: Dict[str, Any], global_layer: Dict[str, Any], project_layer: Dict[str, Any]
) -> str:
    """``workspace.dir`` as the commands use it in ``root``, before it is joined to it.

    ``workspace_dir_of(data)``, unless that is the project file's value and
    ``vetted_project_layer`` drops it in ``root``: then the global file's
    value, or ``.ai``. The global file's value and the default are the user's
    own and are not checked, so a ``.ai`` the user links elsewhere keeps
    working.
    """
    directory = workspace_dir_of(data)
    if (config_trust.WORKSPACE_DIR, directory) in config_trust.ignored(project_layer, root):
        return workspace_dir_of(global_layer)
    return directory


def _dir_setting(data: Dict[str, Any], block_name: str) -> Optional[str]:
    """``<block_name>.dir`` as written when it is a non-empty string, else None."""
    block = data.get(block_name)
    directory = block.get("dir") if isinstance(block, dict) else None
    return directory if isinstance(directory, str) and directory.strip() else None


def workspace_dir_origin(
    root: str, data: Dict[str, Any], global_layer: Dict[str, Any], project_layer: Dict[str, Any]
) -> str:
    """Which file the ``workspace_dir_in`` value came from: ``project``, ``global`` or ``default``.

    A project value ``vetted_project_layer`` drops in ``root`` is not the
    project's: the global file's value, or the default, is used instead.
    """
    directory = workspace_dir_in(root, data, global_layer, project_layer)
    if _dir_setting(project_layer, "workspace") == directory and (
        (config_trust.WORKSPACE_DIR, directory) not in config_trust.ignored(project_layer, root)
    ):
        return "project"
    if _dir_setting(global_layer, "workspace") == directory:
        return "global"
    return "default"


def projects_dir_of(data: Dict[str, Any]) -> Optional[str]:
    """``projects.dir`` as written, or None for anything but a non-empty string (experimental).

    Unset is the default: a Project's definition is kept in the workspace.
    """
    return _dir_setting(data, "projects")


def projects_dir_in(
    root: str, data: Dict[str, Any], global_layer: Dict[str, Any], project_layer: Dict[str, Any]
) -> Tuple[Optional[str], str]:
    """``projects.dir`` as the commands use it in ``root``, before it is joined to it, and its origin.

    ``(value, "project" | "global")``, or ``(None, "")`` when none is in
    force. The same rules as ``workspace_dir_in``: a project value
    ``vetted_project_layer`` drops in ``root`` gives way to the global
    file's, and to none when the global file sets none.
    """
    directory = projects_dir_of(data)
    if directory is None:
        return None, ""
    if (config_trust.PROJECTS_DIR, directory) in config_trust.ignored(project_layer, root):
        fallback = projects_dir_of(global_layer)
        return (fallback, "global") if fallback is not None else (None, "")
    if projects_dir_of(project_layer) == directory:
        return directory, "project"
    return directory, "global"


def join_workspace_dir(root: str, value: str) -> str:
    """``workspace.dir`` joined to ``root`` unless it is absolute."""
    return value if os.path.isabs(value) else os.path.join(root, value)


def join_projects_dir(root: str, value: str) -> str:
    """``projects.dir`` joined to ``root`` (never to the workspace), normalised."""
    return os.path.normpath(value if os.path.isabs(value) else os.path.join(root, value))


def default_config() -> Dict[str, Any]:
    """Recommended out-of-the-box configuration."""
    return {
        "version": CONFIG_VERSION,
        "orchestrator": {
            "provider": "claude",
            "model": {"family": "sonnet", "version": "latest"},
        },
        "architect": {
            "provider": "claude",
            "model": {"family": "fable", "version": "latest"},
        },
        "implementer": {
            "provider": "claude",
            "model": {"family": "opus", "version": "latest"},
        },
        "review_fixer": {
            "provider": "claude",
            "model": {"family": "opus", "version": "latest"},
        },
        "reviewers": [
            {
                "id": "claude-general",
                "provider": "claude",
                "model": {"family": "opus", "version": "latest"},
                "role": "general",
            },
            {
                "id": "codex-general",
                "provider": "codex",
                "model": {"family": "recommended-coding", "version": "latest"},
                "role": "general",
            },
            {
                "id": "claude-security",
                "provider": "claude",
                "model": {"family": "sonnet", "version": "latest"},
                "high_risk_model": {"family": "opus", "version": "latest"},
                "role": "security",
            },
            {
                "id": "claude-test",
                "provider": "claude",
                "model": {"family": "sonnet", "version": "latest"},
                "role": "test",
            },
        ],
        # The total deadline of one `run`, per role. Top-level rather than in
        # the role's block: a preset owns those blocks whole, and a deadline is
        # not what a preset chooses.
        "run": {"timeout_seconds": dict(RUN_TIMEOUT_DEFAULTS)},
        "review": {
            # How many code review rounds the budget allows. A file may still
            # name it review.max_review_iterations, its old name
            # (config_keys.RENAMED_KEYS).
            "code": {"max_iterations": 2},
            "parallel": True,
            "re_review_severities": ["critical", "high"],
            # Reviewers only: `review run` and `run <reviewer-id>`.
            "timeout_seconds": 1800,
            # A wedged agent stops producing output while a slow one keeps
            # ticking, so this catches a stall in minutes instead of half an
            # hour -- but only for providers that stream progress at all.
            # Shared with `run`; a run that may change files gets at least
            # WRITE_RUN_IDLE_TIMEOUT_SECONDS (#273).
            "idle_timeout_seconds": 300,
            # Generated and vendored files whose diff body is withheld from
            # reviewers. A list replaces this wholesale, so [] reviews
            # everything; see review.DEFAULT_EXCLUDE for why these.
            "exclude": list(DEFAULT_EXCLUDE),
            # A second round diffs against what the first round reviewed, so
            # re-review sees the fix instead of the whole change again. The
            # findings the fix was meant to address ride along with it.
            "incremental_rounds": True,
            # After a fix-only round leaves nothing above Low, one more round
            # reviews the whole change before the loop finishes.
            "whole_change_recheck": True,
            # Start a code review round without waiting for the tests. The
            # round is used only once the tests pass on the very tree it
            # reviewed; see review_tests.
            "start_before_tests": False,
            # How many findings each reviewer is asked for. Output costs several
            # times what input does, and a reviewer's output is billed again as
            # the fixer's brief, so an uncapped reviewer costs twice over. 0
            # lifts the cap, and null lets optimization.level decide. Nothing
            # that comes back is ever dropped.
            "max_findings": None,
            # max_chars: the largest change body a review round will send at
            # all -- the diff, or the plan and the request it answers. 400,000
            # chars is roughly 100k tokens -- half a 200k window spent on the
            # change alone -- and four times the largest prompt this repository
            # has recorded (99,814 chars), so it refuses nothing anyone has
            # run. Over it, `review run` exits 3 rather than reviewing part of
            # a change and calling the round complete.
            #
            # inline_chars: how much of that body goes into the prompt itself.
            # Equal to max_chars, and deliberately so: the 120,000 this
            # replaces had no measured basis -- the prompt reaches the CLI on
            # stdin, so no argv length is involved -- and what handing the body
            # over as a file buys is a review this tool cannot verify. Equal
            # means one boundary: at or under it the round runs and is
            # complete, over it the round is refused, and a forced round is
            # partial. Setting it lower is the explicit choice of somebody who
            # will not pay for very large prompts, and costs them a `partial`
            # round for every change between the two numbers; setting it higher
            # than max_chars is allowed and means the same thing it always did.
            #
            # surrounding: "enclosing" also hands each reviewer the Python
            # function, method or class enclosing every hunk, frozen with the
            # snapshot; "none" hands over the diff alone. Off: measured on one snapshot at
            # a time (#130), it did not make a review cheaper.
            # surrounding_chars caps what that adds. Measured on one snapshot
            # (#130), 15,000 left the cost per run where it was, while 60,000
            # added what it carried -- about 29% on a 90,000-character change.
            "context": {
                "max_chars": 400_000,
                "inline_chars": 400_000,
                "surrounding": "none",
                "surrounding_chars": 15_000,
            },
            # The callers scope of 2.0's code rounds (review_scope): the sites
            # that use what the change edited, found with git grep and frozen
            # with the snapshot. ``max_chars`` caps what it adds to a prompt;
            # what does not fit is named there as cut. ``exclude`` leaves more
            # paths out of the search than ``review.exclude`` does. Both are
            # taken from the global config only (config_trust).
            "scope": {"max_chars": 30_000, "exclude": []},
            # Review the plan with the same panel before any code is written.
            # "auto" by default: a round runs for a plan that names a
            # high-risk path anywhere or 6 or more code files in Files to
            # Modify, or once a round has already run for the workflow, and
            # is skipped for the rest. Measured, the
            # design loop was 40-50% of each workflow that had one, which a
            # risky or large plan earns and a small, contained one does not.
            # `true` always reviews the plan, `false` never does. A file may
            # give the design round a panel of its own with `reviewers` here,
            # or add to the one it inherits with `reviewers_extra`; with
            # neither, a design round runs the preset's fitted design panel,
            # or the code panel with `when` ignored where a file lists one.
            "design": {"enabled": "auto", "max_iterations": 2},
        },
        # Implementation waits for the user's explicit approval of the plan.
        # `auto` by default: it waits unless nobody is watching, the plan
        # touches nothing high-risk and
        # the design review left nothing above Low -- see approval_auto.py.
        # `true` always waits, to catch a plan the user never saw; `false`
        # never does, for pipelines where nobody could answer the question
        # anyway. Top-level rather than under review.design: approval matters
        # whether or not the panel reviewed the plan.
        #
        # ``resume`` bounds `run architect --resume`, which continues the
        # architect's last session to revise the plan. An hour is how long the
        # CLI kept the prompt cache when this was measured; past it, a resumed
        # run pays to rebuild the context anyway. No context cap until one is
        # measured to hurt a revision.
        #
        # ``ask_questions`` puts the user's answers in front of the plan: the
        # orchestrator asks its own questions, then `run architect --questions`
        # asks the architect's, and the run that writes the plan is refused
        # until every one is answered. Off by default, so a workflow runs as it
        # did before; `auto` asks when the orchestrator finds something worth
        # asking, `true` always runs one architect round first.
        "design": {
            "require_approval": "auto",
            "ask_questions": False,
            "max_question_rounds": 2,
            "resume": {"max_age_seconds": 3600, "max_context_tokens": None},
        },
        # How hard to try to be cheap. See orchestra/optimization.py: the
        # level gates a review of a tree whose tests are recorded as failing,
        # decides whether a small change gets one reviewer or the whole panel,
        # and sets the findings cap when review.max_findings is unset. A
        # change touching a high-risk path escalates to `quality` whatever is
        # configured here -- that part is not negotiable, only its patterns.
        "optimization": {
            "level": opt_mod.DEFAULT_LEVEL,
            "high_risk_paths": list(opt_mod.DEFAULT_HIGH_RISK_PATHS),
            # Added to high_risk_paths rather than replacing it, so a
            # repository can name the one path the defaults miss. Its hits
            # escalate exactly as the others do.
            "extra_high_risk_paths": [],
            "low_risk_max_files": opt_mod.DEFAULT_LOW_RISK_MAX_FILES,
            "low_risk_max_lines": opt_mod.DEFAULT_LOW_RISK_MAX_LINES,
            # A security, test or architecture reviewer sits out a round with
            # nothing for it, in both stages and at every level -- see
            # optimization.relevance_records. false runs every seat as before.
            "skip_unneeded_roles": True,
            # run picks a role's light tier itself when no --tier is given.
            "auto_tier": True,
            # A fix-only re-review round runs only the seats with open findings.
            "narrow_re_reviews": True,
            # What the security and architecture rules look for. Replaced whole
            # by a list, or added to by the extra_ keys, as high_risk_paths is.
            "security_paths": list(opt_mod.DEFAULT_SECURITY_PATHS),
            "extra_security_paths": [],
            "architecture_paths": list(opt_mod.DEFAULT_ARCHITECTURE_PATHS),
            "extra_architecture_paths": [],
            # `record` also asks the risk_judge role for its own verdict on
            # each round's diff and records it beside the patterns' verdict.
            # It never changes the round; `rules` does not run it.
            "risk_judge": "rules",
        },
        # What one issue may cost, in USD, over all its workflows (2.0's
        # casting): the cast is fitted to 70% of it, and spending is checked
        # against the whole. Taken from the global config only (config_trust).
        "budget": {"issue_usd": DEFAULT_ISSUE_USD},
        "budgets": {
            "architect": 3,
            "architect_questions": 3,
            "implementer": 5,
            "review_fixer": 4,
            "fix_check": 3,
            "test": 8,
            "total_delegated_runs": 40,
            "max_runtime_seconds": 14400,
            "max_repeats_without_progress": 2,
        },
        # Work units of a plan's ``## Units`` block (orchestra/units.py).
        # ``max_parallel`` is how many run at once, up to
        # MAX_PARALLEL_UNITS. ``hub_paths`` are
        # files every unit tends to touch, so with two or more units only the
        # integration unit may list them. ``unit_tests: after_merge`` has units
        # skip tests so they run once on the merged tree. ``worktree_files``
        # are git-ignored files a unit's worktree gets a copy of.
        "implementation": {
            "max_parallel": 2,
            "hub_paths": ["CHANGELOG*", "**/CHANGELOG*"],
            "unit_tests": "worktree",
            "worktree_files": [],
        },
        # What 2.0's `test` stage runs: ``commands`` is a list of argv lists,
        # run in order, none through a shell. Taken from the global config
        # only (config_trust): a project file can come with the branch under
        # review, and would then choose the code `test` runs. Empty by
        # default, and `start` refuses a workflow with none. ``guard: false``
        # runs them without the push guard's environment, and is recorded so.
        "tests": {"commands": [], "guard": True},
        "workspace": {
            "dir": ".ai",
            # The first command of a new workflow notes the others quiet for
            # this many days or more. Nothing is deleted; 0 turns it off.
            "stale_notice_days": 30,
        },
        # The language the orchestrator answers the user in, as a BCP 47 tag
        # (`ja`, `zh-TW`, `ko`, `en`). Null leaves it to SKILL.md rule 11 and
        # keeps the Claude Code hooks silent. ``rewrite: false`` keeps
        # the reminders and drops the Stop-hook check, for a check that
        # misjudges someone's replies.
        "language": {"reply": None, "rewrite": True},
        # What the orchestrator tells the user during a long run. ``updates``:
        # `auto` reports as SKILL.md "Long stages" says, `true` also detaches
        # every architect run and every `review run`, `false` keeps only the
        # stuck notice. ``interval_seconds`` is how often. ``wait_seconds`` is
        # the default wait of `jobs wait`; null is ``interval_seconds``, or 540
        # under `false`. ``quiet_notice_seconds`` adds "may be stuck" to a
        # report once a run has shown no new tool line for that long; 0 = off.
        "progress": {
            "updates": "auto",
            "interval_seconds": 180,
            "wait_seconds": None,
            "quiet_notice_seconds": 600,
        },
    }


class ConfigError(ValueError):
    """Raised for malformed or invalid configuration."""
