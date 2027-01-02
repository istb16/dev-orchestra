"""What decides whether a design may be approved without the human: the never-delegable paths, and the
bar.

:func:`match` is the one check: the plan's files before an approval is
delegated, and the diff after a delegated one (``stages_build``), are both
asked through it. It names classes of files by their names -- logins,
permissions, secrets, payments, database changes, deployment, configuration,
dependencies, the approval gate and the push guard themselves, adapters,
instruction files, hooks and CI -- so it cannot be complete; the high-risk
patterns in force are added to it. A project file can come with the branch
under review: it adds patterns (``extra_high_risk_paths``) and never takes
one out (``LoadedConfig.casting_patterns``), and replacing
``high_risk_paths`` in the global file leaves the built-in list in place.

What cannot be told is the human's to decide: :func:`plan_paths_problem`
says why a file list is not one to judge, and :func:`changed_since_head` is
None, never empty, when git cannot list the tree.

:func:`bar` is the rules' part of the decision, conditions 1 to 5, computed
from the records and the files as they are when it is called; ``design
delegate`` calls it before the approver runs and again before it records.
:func:`approver_condition` is the sixth: the approver's answer can only
take an approval away.

Nothing here writes.
"""

from __future__ import annotations

import os
import posixpath
import re
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from . import approval as approval_mod
from . import (
    approver,
    casting,
    changeset,
    diffcheck,
    instructions,
    protected,
    review_base,
    review_plan,
    stage_gate,
    stage_runner,
)
from . import cast as cast_mod
from . import optimization as opt_mod
from . import plan_text as plan_text_mod
from . import questions as questions_mod
from . import units as units_mod
from . import workspace as ws
from .config import CODE_PANEL, DESIGN_PANEL, LoadedConfig, get_path
from .review_common import SEVERITY_RANK, TRIAGE_STATUSES
from .review_snapshot import ReviewError
from .stage_context import Context

#: Logins, permissions, the database and deployment, beside ``optimization.DEFAULT_HIGH_RISK_PATHS``.
RISK_PATTERNS: Tuple[str, ...] = ("*role*", "*rbac*", "alembic/*", "*/alembic/*", "*deploy*")

#: Beside ``protected.is_secret``.
SECRET_PATTERNS: Tuple[str, ...] = ("*.env", "*.env.*")

#: The approval gate (the modules that hold or enforce its pinned records included), the push guard
#: and the adapters' flags.
GATE_PATTERNS: Tuple[str, ...] = (
    "*approv*",
    "*delegat*",
    "*recheck*",
    "*protected*",
    "*_gate*",
    "*gates*",
    "*diffcheck*",
    "*changeset*",
    "*optimization*",
    "*units_merge*",
    "*worktrees*",
    "*stage_runner*",
    "*stages_design*",
    "*stage_detach*",
    "*stages_build*",
    "*stop_kinds*",
    "*home_state*",
    "*guard*",
    "*sandbox*",
    "*trust*",
    "*acceptance*",
    "*fix_check*",
    "*fix_states*",
    "*git_pointers*",
    "*review_base*",
    "*review_tests*",
    "*round_state*",
    "*stage_context*",
    "*stage_worker*",
    "*stages_review*",
    "cast.py",
    "casting.py",
    "peers.py",
    "records.py",
    "*adapter*",
    "providers/*",
    "*/providers/*",
)

CONFIG_PATTERNS: Tuple[str, ...] = (
    "*config*",
    "*settings*",
    "*.conf",
    "*.toml",
    "*.ini",
    "*.cfg",
    "*.yaml",
    "*.yml",
    "*.properties",
    ".env*",
    ".*rc",
    ".*rc.*",
    ".flake8",
)

DEPENDENCY_PATTERNS: Tuple[str, ...] = (
    "requirements*.txt",
    "requirements/*",
    "*/requirements/*",
    "*.lock",
    "*-lock.*",
    "package.json",
    "npm-shrinkwrap.json",
    "composer.json",
    "go.mod",
    "go.sum",
    "Gemfile",
    "*.gemspec",
    "Pipfile*",
    "pom.xml",
    "*.gradle*",
    "*.csproj",
    "setup.py",
)

HOOK_PATTERNS: Tuple[str, ...] = ("*hook*",)

#: Instruction, agent and CI files at any depth; ``ProtectedSet.reason`` knows them at the top only.
AGENT_PATTERNS: Tuple[str, ...] = (
    *(posixpath.basename(path) for path in (*protected.PROTECTED_FILES, *protected.CI_FILES)),
    *(
        pattern
        for name in (*protected.PROTECTED_DIRS, *protected.CI_DIRS)
        for pattern in (name + "/*", "*/" + name + "/*")
    ),
)


def patterns(loaded: LoadedConfig) -> Tuple[str, ...]:
    """What :func:`match` is given, case-folded: the built-in patterns and the high-risk ones in force."""
    found = (
        *opt_mod.DEFAULT_HIGH_RISK_PATHS,
        *opt_mod.risk_patterns(loaded.casting_patterns()),
        *RISK_PATTERNS,
        *SECRET_PATTERNS,
        *GATE_PATTERNS,
        *CONFIG_PATTERNS,
        *DEPENDENCY_PATTERNS,
        *HOOK_PATTERNS,
        *AGENT_PATTERNS,
    )
    return tuple(dict.fromkeys(pattern.replace("\\", "/").casefold() for pattern in found))


def match(
    paths: Iterable[str], found_patterns: Sequence[str], protected_set: changeset.Protected
) -> List[Tuple[str, str]]:
    """``(path, why)`` for each of ``paths`` that is never delegable, once each, in their order.

    ``found_patterns`` are :func:`patterns`'; names are compared case-folded,
    with ``/`` separators. A pattern with a ``/`` is read against the whole
    path, any other against the path or its base name.
    """
    matched: List[Tuple[str, str]] = []
    for path in dict.fromkeys(str(p).replace("\\", "/") for p in paths):
        why = protected_set.reason(path)
        if why:
            matched.append((path, "protected: %s" % why))
            continue
        hits = opt_mod.high_risk_matches([path.casefold()], found_patterns)
        if hits:
            matched.append((path, "matches %s" % hits[0][1]))
        elif protected.is_secret(path):
            matched.append((path, "looks like a secret"))
    return matched


#: The names of files that have no extension: a new one is a file, not a word of the explanation.
_BARE_FILE_RE = re.compile(
    r"(?:[A-Z][A-Za-z]*file|makefile|dockerfile|justfile|procfile|BUILD|WORKSPACE|CODEOWNERS|LICENSE)\Z"
)
#: Extensions a new file may bring in, beside those the repository's files have. ``drift_mod.check``
#: has none of them: it is a name in the code or a setting.
_FILE_EXTENSIONS = frozenset(
    "bash bat c cc cfg cjs clj cmd conf cpp cs csproj css csv cts cxx dart db diff env erb ex exs fish fs "
    "gemspec go gql gradle graphql groovy h hcl hpp hs htm html ini ipynb java jinja jinja2 js json json5 "
    "jsonc jsonl jsx kt kts less lock log lua m markdown md mdx mjs mk ml mm mts patch php pl plist pm png "
    "prisma properties proto ps1 psm1 py pyi pyx r rake rb rs rst sass scala scss sh sln sol sql sqlite "
    "svelte svg swift tcl tex tf tfvars tmpl toml ts tsv tsx txt vb vim vue xml xsd yaml yml zig zsh".split()
)
#: The only shape a word of the explanation has: an identifier, a dotted name, or a call of either. A
#: word with any other character (``package.json:12``, ``package.json#scripts``) counts as a file.
_NAME_RE = re.compile(r"[A-Za-z_]\w*(?:\.\w+)*(?:\(\))?\Z")


def _called(word: str) -> str:
    """``word`` without a call's brackets: ``parse`` for ``parse()``."""
    return word[:-2] if word.endswith("()") else word


#: Where :func:`_defined` looks, and the line it looks for (POSIX, for ``git grep -E`` on every system).
_CODE_FILES = tuple(
    "*." + suffix for suffix in "cjs cts go js jsx kt mjs mts php py rb rs swift ts tsx".split()
)
_DEFINITION = (
    "^[[:space:]]*((async|export|default|public|private|protected|static|pub)[[:space:]]+)*"
    "(def|class|func|function|fn|fun)[[:space:]]+%s[[:space:]]*([(:<{]|$)"
)

#: A call's name with its brackets, as :func:`prose_words` masks it.
_CALL_RE = re.compile(r"[A-Za-z_][\w.]*\(\)")


def _defined(root: str, name: str) -> bool:
    """Whether the repository's code defines a function or class ``name``; False when git cannot say.

    A line of a source file (:data:`_CODE_FILES`) that opens with the
    definition, so a sentence or a comment that says "the function
    ``api_token``" is none. Only for a name with an underscore inside:
    ``credentials`` alone is too likely a file.
    """
    if "_" not in name.strip("_") or "." in name:
        return False
    pattern = _DEFINITION % name
    return ws.git(["grep", "-qE", "-e", pattern, "--", *_CODE_FILES], root)[0] == 0


def prose_words(
    plan: str,
    known: Optional[Sequence[str]],
    found_patterns: Sequence[str],
    protected_set: changeset.Protected,
    root: str,
) -> FrozenSet[str]:
    """The words under Files to Modify that are explanation: a function's name in backticks, or the
    first word of a sentence.

    One is a plain name (:data:`_NAME_RE`) with no file extension that names
    nothing in the repository; ``module.function`` is one too, unless the
    list matches it. A name that could be a file still counts as one:
    ``Dockerfile`` and its like (``Dockerfile.prod`` too), a secret's name
    that is no call and that no code defines (:func:`_defined`), one that
    exists at ``root`` (ignored files included), and a name a unit lists. So
    does one that opens a list item at column 0, is no call, and
    has a dot or is on the never-delegable list. A call is judged by its
    name, without the brackets, and hides no file listed beside it under
    that name. For the bar alone; the approved set keeps
    them all (``diffcheck``).
    """
    if known is None:
        return frozenset()
    exact = {pattern.rstrip("*") for pattern in found_patterns if "/" not in pattern}
    named = {units_mod.normalise(entry) for unit in casting.units_of(plan) for entry in unit.files}
    plain = review_plan.files_entries(review_plan.BACKTICK_RE.sub(" ", plan))
    paths = ["/" + path for path in known]
    # The plan without its calls: a name still listed there stands for itself, not for a call.
    uncalled = _CALL_RE.sub("call", plan)
    openers = frozenset(review_plan.files_entries(uncalled, top=True))
    listed = {*units_mod.listed_files(uncalled), *casting.plan_paths(uncalled)}
    extensions = _FILE_EXTENSIONS | {posixpath.splitext(path)[1][1:].casefold() for path in known}

    def is_prose(word: str) -> bool:
        if not _NAME_RE.match(word):
            return False
        # Without a call's brackets: that name is what :func:`plan_files` leaves out too.
        name = _called(word)
        _, dot, suffix = name.rpartition(".")
        if dot and (suffix.casefold() in extensions or match([name], found_patterns, protected_set)):
            return False
        if word in named or name in named or name.casefold() in exact:
            return False
        if _BARE_FILE_RE.match(name.split(".", 1)[0]):
            return False
        if protected_set.reason(name):
            return False
        # ``token_report_of`` looks like a secret's name; brackets, or its definition, say it is code.
        if protected.is_secret(name) and not word.endswith("()") and not _defined(root, name):
            return False
        if os.path.lexists(os.path.join(root, name)):
            return False
        if word != name and name in listed and not is_prose(name):
            return False  # left out with the call (:func:`plan_files`), a file would be hidden
        if word == name and word in openers and (dot or match([name], found_patterns, protected_set)):
            return False
        return not any(path.endswith("/" + name) or "/" + name + "/" in path for path in paths)

    return frozenset(word for word in (*units_mod.listed_files(plan), *plain) if is_prose(word))


def plan_files(
    plan: str, approved_set: Optional[diffcheck.ApprovedSet], prose: Collection[str] = ()
) -> List[str]:
    """Every file a plan says it changes: Files to Modify (fenced lines included), its units' files and
    the resolved approved set. A path the plan only cites elsewhere is not one, nor is a ``prose``
    word (:func:`prose_words`)."""
    units = [entry for unit in casting.units_of(plan) for entry in unit.files]
    resolved = approved_set.paths.entries() if approved_set is not None else []
    found = dict.fromkeys(units_mod.normalise(p) for p in [*casting.plan_paths(plan), *units, *resolved])
    # A list entry's name comes without its edge punctuation: ``parse`` for `parse()`.
    ignored = {*prose, *(_called(word) for word in prose)}
    return [path for path in found if path not in ignored]


#: What a new file's path does not have, but a reference into a file does: ``web/package.json#scripts``.
_REFERENCE_RE = re.compile(r"[#:\s]")


def plan_paths_problem(
    plan: str,
    approved_set: Optional[diffcheck.ApprovedSet],
    known: Optional[Sequence[str]],
    prose: Collection[str] = (),
) -> str:
    """Why the plan's file list cannot be judged by :func:`match`; "" when it can.

    ``known`` are the repository's files (``units.known_files``), None when
    git could not list them. A directory, a glob, an unresolved name or an
    empty list could stand for any file. ``prose`` words are no names.
    """
    if known is None:
        return "git could not list the repository's files"
    if approved_set is None or not [path for path in approved_set.paths.entries() if path not in prose]:
        return "the plan lists no file"
    ignored = {diffcheck.unresolved_problem(word) for word in prose}
    problems = [problem for problem in approved_set.problems if problem not in ignored]
    if problems:
        return problems[0]
    files = set(known)
    for entry in plan_files(plan, approved_set, prose):
        if entry in files:
            continue
        if units_mod.is_glob(entry):
            return "`%s` is a glob" % entry
        directory = entry.rstrip("/") + "/"
        if entry.endswith("/") or any(path.startswith(directory) for path in known):
            return "`%s` is a directory" % entry
        if "/" not in entry:
            return "`%s` is no file of the repository" % entry
        if _REFERENCE_RE.search(entry):
            return "`%s` is no plain path" % entry
    return ""


def changed_since_head(workspace: ws.Workspace, base: str = "HEAD") -> Optional[List[str]]:
    """The uncommitted changes of the working tree, untracked files included, without the workspace's own.

    With ``base``, a commit, what changed from it to the working tree, so
    what was committed since is listed too. Both names of a rename. None
    when git cannot list them all: no repository, no ``base``, or a nested
    repository git lists as one entry. Files git ignores are not in the list.
    """
    root = workspace.root
    found: List[str] = []
    for args in (
        # Of a submodule, not what it has untracked: no commit takes that.
        ["diff", "--ignore-submodules=untracked", "--name-only", "--no-renames", "-z", base, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        code, raw, _ = ws.git_bytes(args, root)
        if code != 0:
            return None
        found += [ws.decode_name(name) for name in raw.split(b"\0") if name]
    container = ws.inside_root(workspace.container, root)
    own = container.rstrip("/") + "/" if container else ""
    kept = [path for path in dict.fromkeys(found) if not (own and path.startswith(own))]
    return None if any(path.endswith("/") for path in kept) else sorted(kept)


# --------------------------------------------------------------------------- the bar


class Condition(NamedTuple):
    """One row of the bar: its name, whether it holds, and why not ("" when it does)."""

    name: str
    ok: bool
    why: str = ""


class Inputs(NamedTuple):
    """What the rules judge, read once for all of them."""

    ctx: Context
    cast: Mapping[str, Any]
    plan: str
    plan_sha256: str
    #: The consolidated design report.
    data: Dict[str, Any]
    state: Dict[str, Any]


def request_text(workspace: ws.Workspace) -> str:
    """The recorded request; ``ValueError`` when it is missing, blank or unreadable."""
    text = ws.read_text_strict(stage_gate.request_path(workspace))
    if not text or not text.strip():
        raise ValueError("the recorded request cannot be read")
    return text


def design_report(workspace: ws.Workspace) -> Dict[str, Any]:
    """The consolidated design report; ``ValueError`` when there is none to read."""
    data = ws.read_json(workspace.design_review().consolidated_json_path, None)
    if not isinstance(data, dict):
        raise ValueError("the design review's report cannot be read")
    return data


def _panel_problem(loaded: LoadedConfig) -> str:
    """How the project's configuration weakens the design review; "" when it does not.

    A project file can come with the branch whose plan is under review. It
    may add reviewers, and nothing else.
    """
    own = loaded.without_project()
    if own is None:
        return "the global configuration cannot be read without the project's"
    lost = cast_mod.lost_design_reviewers(own, loaded)
    if lost:
        return "the project's configuration replaces or removes a design reviewer (%s)" % lost[0]
    panel = [name.rsplit(".", 1)[1] for name in DESIGN_PANEL]
    settings = [
        {name: value for name, value in config.design_review_settings().items() if name not in panel}
        for config in (own, loaded)
    ]
    if settings[0] != settings[1]:
        return "the project's configuration changes review.design"
    project = loaded.project_layer
    told = [get_path(project, "instructions.%s" % role) for role in ("reviewers", "design_reviewers")]
    for name in (*CODE_PANEL, *DESIGN_PANEL):
        entries = get_path(project, name)
        if isinstance(entries, list):
            told += [entry.get("instructions") for entry in entries if isinstance(entry, dict)]
    if any(value is not None for value in told):
        return "the project's configuration gives the reviewers instructions"
    return ""


def _reviewed(given: Inputs) -> str:
    workspace = given.ctx.workspace
    skip = stage_gate.approval_skip(workspace, given.state, given.cast, given.plan_sha256)
    if stage_gate.small_change_stands(skip, given.cast):
        return ""
    if skip is not None:
        return "the design review %s %s" % ("was" if skip.state == stage_gate.SKIPPED else "is", skip.reason)
    bound = stage_gate.approval_round(workspace, given.data)
    if not bound.round_id or bound.unreviewed or not bound.reported:
        return "no finished design round reviewed this plan"
    if approval_mod.findings_of_current_plan(workspace, given.plan, given.state) is not True:
        return "the latest design round reviewed another plan"
    statuses = stage_gate.round_statuses(given.data)
    if not statuses:
        return "the design report names no reviewer"
    short = [str(status) for status in statuses if status != "ok"]
    if short:
        return "%d of %d reviewers did not finish (%s)" % (len(short), len(statuses), ", ".join(short))
    return _panel_problem(given.ctx.loaded)


def _findings(given: Inputs) -> str:
    listed = given.data.get("findings")
    if not isinstance(listed, list) or not all(isinstance(finding, dict) for finding in listed):
        return "the design report's findings cannot be read"
    for finding in listed:
        name, status = finding.get("id") or "a finding", finding.get("triage")
        if status not in TRIAGE_STATUSES:
            return "%s has an unknown status" % name
        if status in ("rejected", "duplicate"):
            continue
        severity = str(finding.get("severity") or "").strip().lower()
        if severity not in SEVERITY_RANK:
            return "%s has an unknown severity" % name
        if SEVERITY_RANK[severity] < SEVERITY_RANK["low"]:
            return "%s (%s) is open" % (name, severity)
        reports = finding.get("merged_reports")
        for report in (finding, *(reports if isinstance(reports, list) else ())):
            if str(report.get("category") or "").strip().lower() == "decision":
                return "%s asks for a decision" % name
    return ""


def _risk(given: Inputs) -> str:
    loaded, cast = given.ctx.loaded, given.cast
    texts = (
        ("the request", casting.text_paths(request_text(given.ctx.workspace))),
        ("the decisions", casting.text_paths(questions_mod.decisions_text(given.state))),
        ("the plan", casting.plan_paths(given.plan)),
    )
    for what, paths in texts:
        risky = casting.high_risk_matches(paths, loaded.casting_patterns())
        if risky:
            return "%s names a high-risk path: %s" % (what, risky[0])
    post = casting.point_of(cast, casting.POST)
    if post.get("plan_sha256") != given.plan_sha256:
        return "the casting rules were not applied to this plan"
    # A judge that failed, or said low, is no help: the rules decide without it.
    if post.get("risk") not in (None, "low", "medium"):
        return "the casting judge calls the plan's risk %s" % post.get("risk")
    if casting.rule_matches(cast, casting.POST, casting.HIGH_RISK):
        return "a high-risk rule fired on the plan"
    return ""


def _paths(given: Inputs) -> str:
    workspace, loaded = given.ctx.workspace, given.ctx.loaded
    protected_set = protected.ProtectedSet.build(
        workspace, loaded, stage_runner.repository_hooks(workspace.root)
    )
    found_patterns = patterns(loaded)
    known = units_mod.known_files(workspace.root)
    approved_set = diffcheck.approved_set(given.plan, known)
    prose = prose_words(given.plan, known, found_patterns, protected_set, workspace.root)
    planned = match(plan_files(given.plan, approved_set, prose), found_patterns, protected_set)
    if planned:
        return "the plan changes %s, which only a human may approve (%s)" % planned[0]
    problem = plan_paths_problem(given.plan, approved_set, known, prose)
    if problem:
        return problem
    # From where the workflow started: a change is no less there for having been committed.
    try:
        base = review_base.of_workflow(given.ctx.store, workspace).commit or ws.empty_tree(workspace.root)
    except ReviewError as exc:
        return str(exc)
    changed = changed_since_head(workspace, base)
    if changed is None:
        return "git could not list what is changed in the working tree"
    touched = match(changed, found_patterns, protected_set)
    if touched:
        return "the working tree already changes %s, which only a human may approve (%s)" % touched[0]
    return ""


_OVERRIDE_RE = re.compile(r"overrides-instruction\s*:", re.IGNORECASE)
_INSTRUCTION_KEY_RE = re.compile(r"(?<![\w/])instructions\.\w")


#: A heading's title that is ``Decisions``, its number (``5.``, ``5.1``), a colon and case aside.
_DECISIONS_RE = re.compile(r"(?:\d+(?:\.\d+)*[.)]?\s*)?decisions\s*:?\s*\Z", re.IGNORECASE)
_DECISION_LEVELS = (2, 3, 4)


def _decision_lines(plan: str) -> List[str]:
    """The lines of every Decisions section of the plan, at :data:`_DECISION_LEVELS`.

    Fenced lines are included, and a fenced heading opens a section as any
    other does; only one outside the fences ends it. Reading too much asks
    the human.
    """
    found: List[str] = []
    level = 0
    for line in plan_text_mod.fenced_lines(plan.splitlines()):
        heading = plan_text_mod.HEADING_TEXT_RE.match(line.text)
        if heading:
            depth = len(heading.group(1))
            title = plan_text_mod.heading_title(heading.group(2))
            if depth in _DECISION_LEVELS and _DECISIONS_RE.match(title):
                level = min(level or depth, depth)
                continue
            if level and depth <= level and not line.part:
                level = 0
        if level:
            found.append(line.text)
    return found


def _instructions(given: Inputs) -> str:
    if _OVERRIDE_RE.search(given.plan):
        return "the plan declares that it overrides an instruction"
    frozen = ws.read_json(instructions.frozen_path(given.ctx.workspace), None)
    if not isinstance(frozen, dict) or not isinstance(frozen.get("roles"), dict):
        return "the instructions frozen at `start` cannot be read"
    sources = [
        *protected.PROTECTED_FILES,
        *protected.frozen_sources(given.ctx.workspace),
        *instructions.watched_paths(given.ctx.loaded),
    ]
    # A path ends in its base name, so the base name alone finds both.
    names = dict.fromkeys(posixpath.basename(path).casefold() for path in sources)
    for line in _decision_lines(given.plan):
        folded = line.replace("\\", "/").casefold()
        if _INSTRUCTION_KEY_RE.search(folded):
            return "a decision of the plan names an `instructions.` setting"
        for name in names:
            if name and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(name), folded):
                return "a decision of the plan names the instruction file %s" % name
    return ""


#: Conditions 1 to 5, in the order they are shown.
_RULES: Tuple[Tuple[str, Callable[[Inputs], str]], ...] = (
    ("reviewed", _reviewed),
    ("findings", _findings),
    ("risk", _risk),
    ("paths", _paths),
    ("instructions", _instructions),
)

#: Condition 6.
APPROVER = approval_mod.APPROVER_CONDITION


def bar(ctx: Context, cast: Mapping[str, Any]) -> List[Condition]:
    """Conditions 1 to 5 as the records and the files say now; every one of them, failed or not.

    A condition that cannot be told fails: whatever a rule raises is its reason.
    With no design round under ``review.design.enabled: false`` there is no report
    to read: "reviewed" fails, naming the setting, and the report has no findings.
    A small change planned with ``design --from`` has none either, and passes.
    """
    try:
        plan, digest = approval_mod.read_plan(ctx.workspace)
        if not plan:
            raise ValueError("there is no plan")
        state = ctx.workspace.read_state()
        skipped = stage_gate.approval_skip(ctx.workspace, state, cast, digest) is not None
        report = {"findings": []} if skipped else design_report(ctx.workspace)
        given = Inputs(ctx, cast, plan, digest, report, state)
    except Exception as exc:
        return [Condition(name, False, "cannot be told: %s" % exc) for name, _ in _RULES]
    rows: List[Condition] = []
    for name, rule in _RULES:
        try:
            why = rule(given)
        except Exception as exc:
            why = "cannot be told: %s" % (str(exc) or type(exc).__name__)
        rows.append(Condition(name, not why, why))
    return rows


def approver_condition(run: stage_runner.JudgeRun) -> Condition:
    """Condition 6: the approver ran, answered as it must, and leaves nothing to the human."""
    if run.answer is None:
        error = run.error or "no reason given"
        return Condition(APPROVER, False, "the approver gave no answer: %s" % error)
    why = approver.refusal(run.answer)
    return Condition(APPROVER, not why, why)
