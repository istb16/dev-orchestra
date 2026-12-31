"""What a change's paths say about it: how risky it is, and which specialists it has anything for.

Paths where a small diff is not a small change -- authentication, a migration,
a payment path, a deploy config -- are matched by patterns
(``high_risk_matches``). The patterns are configurable; that a match counts is
not. A plan's text is judged by the same patterns, token by token
(``token_matches``), and its Files to Modify section by ``plan_files``.

A relevance rule (``rule_answer``) says whether a change, or a plan, has
anything for a ``security``, ``test`` or ``architecture`` reviewer. Only
evidence of absence answers no: no security-relevant path, a docs-only change,
one small module with no contract path. What a caller makes of the answer, and
of evidence it cannot judge, is the caller's to say.

``findings_cap`` is how many findings a reviewer is asked for.
"""

from __future__ import annotations

import fnmatch
import glob
import posixpath
import re
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .workspace import is_int

#: Ordered least to most careful, so a comparison can ask "at least as careful
#: as", and so an escalation can be expressed as a maximum rather than a jump.
LEVELS = ("aggressive", "balanced", "quality")
DEFAULT_LEVEL = "balanced"

#: What each level asked a reviewer for: the ``review.max_findings`` a file's old
#: ``optimization.level`` stands for (``config_keys``), and each preset's own.
MAX_FINDINGS_BY_LEVEL = {"aggressive": 4, "balanced": 6, "quality": 10}

#: Paths where a small diff is not a small change.
#:
#: Every entry here was chosen because the damage is invisible in the diff: a
#: deleted permission check, a migration that locks a table, a secret moved
#: into a file that ships. Line count says nothing about any of them -- the
#: authorisation bug is routinely the one-line change -- so size alone can
#: never be the test.
#:
#: Matched against the whole path and, for a pattern with no slash, against the
#: basename too. Replace the list wholesale in config to suit a codebase whose
#: names differ, or add to it with ``extra_high_risk_paths``; that is the part
#: that is configurable.
DEFAULT_HIGH_RISK_PATHS = (
    # Authentication and authorisation.
    "*auth*",
    "*login*",
    "*session*",
    "*permission*",
    "*policy*",
    "*acl*",
    # Secrets.
    "*secret*",
    "*credential*",
    "*password*",
    ".env",
    ".env.*",
    # Money.
    "*payment*",
    "*billing*",
    "*checkout*",
    "*invoice*",
    # Data shape and data loss.
    "*.sql",
    "*migration*/*",
    "*/migration*/*",
    "*migrate*/*",
    "*/migrate*/*",
    "*schema*",
    # Cryptography.
    "*crypto*",
    "*cipher*",
    # What runs in production.
    "Dockerfile",
    "Dockerfile.*",
    "*.tf",
    # Both forms of every directory pattern. ``fnmatch`` has no ``**``, and a
    # pattern containing a slash is matched against the whole path, so
    # ``*/k8s/*`` needs something before the directory and misses it at the
    # repository root -- which is where it usually lives.
    "k8s/*",
    "*/k8s/*",
    "deploy/*",
    "*/deploy/*",
    ".github/workflows/*",
    "*/.github/workflows/*",
)

#: The model slot of a run that took another model because the round was
#: high-risk. A run record without one is ``usual``.
HIGH_RISK_SLOT = "high-risk"
USUAL_SLOT = "usual"

#: Paths a security reviewer has something to read in. Deliberately broad:
#: the rule only ever leaves the seat out when nothing changed matches, and a
#: miss there is a missed finding rather than a saving. Same two-form
#: directory convention as ``DEFAULT_HIGH_RISK_PATHS``, every one of which is
#: included, so replacing ``high_risk_paths`` cannot drop security coverage.
DEFAULT_SECURITY_PATHS = (
    # Request handling and input.
    "*api*",
    "*route*",
    "*router*",
    "*controller*",
    "*handler*",
    "*endpoint*",
    "*middleware*",
    "*http*",
    "*request*",
    "*cookie*",
    "*cors*",
    "*header*",
    "*token*",
    "*jwt*",
    "*oauth*",
    "*upload*",
    "*download*",
    "*input*",
    "*valid*",
    "*sanitiz*",
    "*escape*",
    "*template*",
    # Files, network and data access.
    "*file*",
    "*path*",
    "*url*",
    "*fetch*",
    "*client*",
    "*query*",
    "*sql*",
    "*db*",
    # Execution and deserialisation.
    "*exec*",
    "*shell*",
    "*subprocess*",
    "*command*",
    "*serial*",
    "*pickle*",
    "*yaml*",
    "*xml*",
    "*eval*",
    # Configuration and supply chain.
    "*config*",
    "*setting*",
    "*.env*",
    "*.ini",
    "*.toml",
    "*.cfg",
    "requirements*.txt",
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
    "Gemfile*",
    "*.lock",
    "composer.json",
    "*.csproj",
    "*.gradle",
    "pom.xml",
    *DEFAULT_HIGH_RISK_PATHS,
)

#: Paths that are a contract, a module surface, a configuration or record
#: format, the CLI, or the build: what an architecture reviewer reads for.
#: Conservative too: in a repository whose names match these on most changes,
#: the seat sits out only single-module changes that touch none of them.
DEFAULT_ARCHITECTURE_PATHS = (
    # Contracts and schemas.
    "*schema*",
    "*.proto",
    "*openapi*",
    "*swagger*",
    "*.graphql",
    "*api*",
    "*interface*",
    "*contract*",
    "*types*",
    "*migration*/*",
    "*/migration*/*",
    "*.sql",
    # Module surface.
    "__init__.py",
    "index.ts",
    "index.js",
    "mod.rs",
    "lib.rs",
    "*public*",
    "*export*",
    # Configuration and formats.
    "*config*",
    "*setting*",
    "*format*",
    "*record*",
    "*state*",
    "*ledger*",
    "*.json",
    "*.yaml",
    "*.yml",
    "*.toml",
    # CLI surface.
    "*cli*",
    "*command*",
    "*arg*",
    "*option*",
    # Build.
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    "Makefile",
    "*.gradle",
    "CMakeLists.txt",
    "Dockerfile*",
)

#: A reviewed file with one of these basename suffixes is documentation, as is
#: one under ``DESIGN_DOCS_PREFIXES``.
DOC_SUFFIXES = (".md", ".rst", ".txt")


def normalise_level(value: Any) -> str:
    """A level we recognise, or the default. Never raises.

    Validation reports a bad level at ``config validate``; a run that reaches
    this point with one should be careful rather than broken, and the default
    is the careful-enough middle.
    """
    if isinstance(value, str) and value.strip().lower() in LEVELS:
        return value.strip().lower()
    return DEFAULT_LEVEL


def high_risk_matches(paths: Sequence[str], patterns: Sequence[str]) -> List[Tuple[str, str]]:
    """Every ``(path, pattern)`` pair that makes this change high-risk.

    Pairs rather than a boolean because a refusal to optimise has to be able
    to say which file caused it. "Running the full panel because this change
    touches `db/migrate/003_drop_orders.rb`" is a sentence someone can check;
    "running the full panel" is one they can only obey.
    """
    hits: List[Tuple[str, str]] = []
    for raw in paths:
        path = posixpath.normpath(str(raw).replace("\\", "/"))
        while path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        base = posixpath.basename(path)
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            if fnmatch.fnmatchcase(path, pattern) or (
                "/" not in pattern and fnmatch.fnmatchcase(base, pattern)
            ):
                hits.append((path, pattern))
                break
    return hits


def risk_patterns(settings: Dict[str, Any], literal_paths: Sequence[str] = ()) -> List[str]:
    """Every high-risk path pattern in force.

    ``high_risk_paths`` when configured as a list, the defaults otherwise,
    plus ``extra_high_risk_paths`` -- so a repository can add the one path
    the defaults miss without copying the thirty they already cover. Then
    each of ``literal_paths``, escaped so it matches only itself: unlike the
    settings' entries, these are paths, not patterns.
    """
    patterns = _patterns(settings, "high_risk_paths", DEFAULT_HIGH_RISK_PATHS)
    return patterns + [glob.escape(path) for path in literal_paths]


def security_patterns(settings: Dict[str, Any]) -> List[str]:
    """``security_paths`` or the defaults, plus ``extra_security_paths``."""
    return _patterns(settings, "security_paths", DEFAULT_SECURITY_PATHS)


def architecture_patterns(settings: Dict[str, Any]) -> List[str]:
    """``architecture_paths`` or the defaults, plus ``extra_architecture_paths``."""
    return _patterns(settings, "architecture_paths", DEFAULT_ARCHITECTURE_PATHS)


def _patterns(settings: Dict[str, Any], key: str, defaults: Sequence[str]) -> List[str]:
    """``settings[key]`` when a list, else ``defaults``; plus ``extra_<key>``; usable entries only."""
    patterns = settings.get(key)
    if not isinstance(patterns, (list, tuple)):
        patterns = defaults
    extra = settings.get("extra_" + key)
    if not isinstance(extra, (list, tuple)):
        extra = ()
    combined = list(patterns) + list(extra)
    return [pattern for pattern in combined if isinstance(pattern, str) and pattern.strip()]


def _and_more(more: int) -> str:
    return " (and %d more)" % more if more > 0 else ""


# --------------------------------------------------------------------------- role relevance


class Evidence(NamedTuple):
    """What a stage knows about its change, for ``rule_answer`` to judge from."""

    #: What the security patterns are matched against: a code round's changed
    #: paths, withheld ones included; every token of a plan.
    touched: Sequence[str]
    #: What size and directories are read from: a code round's reviewed files;
    #: a plan's code files in Files to Modify.
    files: Sequence[str]
    #: What the architecture patterns are matched against: a code round's
    #: changed paths; every file-shaped entry in a plan's Files to Modify.
    named: Sequence[str]
    #: A plan's Files to Modify entries under ``DESIGN_TESTS_PREFIXES``.
    tests: Sequence[str] = ()
    #: Why the evidence cannot be judged at all, or "". Doubt means run.
    doubt: str = ""


def is_doc(path: str) -> bool:
    """A ``.md``, ``.rst`` or ``.txt`` file, or one under ``DESIGN_DOCS_PREFIXES``."""
    normal = _plan_path(str(path))
    base = posixpath.basename(normal).lower()
    return normal.startswith(DESIGN_DOCS_PREFIXES) or base.endswith(DOC_SUFFIXES)


def _top_dirs(paths: Sequence[str]) -> List[str]:
    """The first path component of each path, ``.`` for a root file; once each, in order."""
    dirs: List[str] = []
    for path in paths:
        normal = _plan_path(str(path))
        top = normal.split("/", 1)[0] if "/" in normal else "."
        if top not in dirs:
            dirs.append(top)
    return dirs


def _matches(stage: str, paths: Sequence[str], patterns: Sequence[str]) -> List[Tuple[str, str]]:
    """``high_risk_matches`` on a diff's paths; case-insensitive on a plan's tokens."""
    if stage == "design":
        return token_matches(paths, patterns)
    return high_risk_matches(paths, patterns)


def _hit_reason(hits: Sequence[Tuple[str, str]]) -> str:
    return "%s matches %s%s" % (hits[0][0], hits[0][1], _and_more(len(hits) - 1))


def _security_needed(
    stage: str, evidence: Evidence, settings: Dict[str, Any], literal_paths: Sequence[str] = ()
) -> Tuple[bool, str]:
    hits = _matches(
        stage, evidence.touched, risk_patterns(settings, literal_paths) + security_patterns(settings)
    )
    if hits:
        return True, _hit_reason(hits)
    if stage == "design":
        return False, "no security-relevant token in the plan (optimization.security_paths)"
    return False, "no security-relevant path changed (optimization.security_paths)"


def _test_needed(stage: str, evidence: Evidence) -> Tuple[bool, str]:
    if stage == "design":
        if evidence.files:
            return True, "Files to Modify names code: %s" % evidence.files[0]
        if evidence.tests:
            return True, "Files to Modify names a test: %s" % evidence.tests[0]
        return False, "docs-only plan: Files to Modify names no code or test file"
    code = [path for path in evidence.files if not is_doc(path)]
    if code:
        return True, "%s is not documentation" % code[0]
    return False, "docs-only change: every reviewed file is documentation"


def _architecture_needed(stage: str, evidence: Evidence, settings: Dict[str, Any]) -> Tuple[bool, str]:
    count = len(evidence.files)
    design = stage == "design"
    if count >= DESIGN_LARGE_PLAN_FILES:
        return True, "%d %s" % (count, "code files in Files to Modify" if design else "files reviewed")
    dirs = _top_dirs([path for path in evidence.files if not is_doc(path)])
    if len(dirs) >= 2:
        return True, "spans %d directories (%s)" % (len(dirs), ", ".join(dirs))
    hits = _matches(stage, evidence.named, architecture_patterns(settings))
    if hits:
        return True, _hit_reason(hits)
    where = "%d director%s" % (len(dirs), "y" if len(dirs) == 1 else "ies")
    reason = "%s, %d %s, no contract, schema, config or CLI path" % (
        where,
        count,
        "code file(s)" if design else "file(s)",
    )
    return False, reason + " (optimization.architecture_paths)"


def rule_answer(
    rule: str, stage: str, evidence: Evidence, settings: Dict[str, Any], literal_paths: Sequence[str] = ()
) -> Tuple[bool, str]:
    """A relevance rule's bare answer on ``evidence``: ``(needed, reason)``.

    What the rule says about the change alone. ``stage`` is ``code`` or
    ``design``. The reason is not redacted.
    """
    if rule == "security":
        return _security_needed(stage, evidence, settings, literal_paths)
    if rule == "test":
        return _test_needed(stage, evidence)
    return _architecture_needed(stage, evidence, settings)


def code_evidence(paths: Sequence[str], reviewed: Optional[Sequence[str]]) -> Evidence:
    """A code round's evidence: ``paths`` the whole change, ``reviewed`` the
    snapshot's ``files`` (None when it has none)."""
    if reviewed is None:
        return Evidence((), (), (), doubt="the snapshot lists no reviewed files")
    if not reviewed:
        return Evidence((), (), (), doubt="no file was reviewed")
    touched = [str(path) for path in paths]
    return Evidence(touched, [str(path) for path in reviewed], touched)


#: Under ``review.design.enabled: auto``, a plan whose Files to Modify names
#: this many code files or more gets a design round. Drawn from six measured
#: plans: the one low-risk plan counted 5, every other 7 or more.
DESIGN_LARGE_PLAN_FILES = 6

#: Files to Modify entries under these, or with a ``.md`` basename, are docs
#: or tests and do not count toward the size of a plan.
DESIGN_DOCS_PREFIXES = ("docs/", "references/")
DESIGN_TESTS_PREFIXES = ("tests/",)

_GLOB_CHARS = ("*", "?", "[", "{", "}")
#: Underscores included, so a config key such as ``design.max_question_rounds``
#: counts like the file names beside it; that over-count only moves toward run.
_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9_]+$")


def _plan_path(token: str) -> str:
    path = token.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _has_extension(path: str) -> bool:
    return bool(_EXTENSION_RE.search(posixpath.basename(path.rstrip("/"))))


def _risk_candidates(token: str) -> List[str]:
    """What a plan token is matched as against the high-risk patterns.

    Lower-cased, since the plan's spelling of ``src/Auth.py`` says nothing
    about the risk. ``normpath`` would drop the trailing slash the directory
    patterns need, so a directory gets a child; so does a name with a ``/``
    and no extension, which may be one (``db/migrate``).
    """
    path = _plan_path(token).lower()
    if path.endswith("/"):
        return [path + "_"]
    if "/" in path and not _has_extension(path):
        return [path, path + "/_"]
    return [path]


def _folded_patterns(patterns: Sequence[str]) -> Dict[str, str]:
    """Each pattern lower-cased, mapped back to the first one written that way."""
    folded: Dict[str, str] = {}
    for pattern in patterns:
        folded.setdefault(pattern.lower(), pattern)
    return folded


def token_matches(tokens: Sequence[str], patterns: Sequence[str]) -> List[Tuple[str, str]]:
    """``(token, pattern)`` for each plan token one of ``patterns`` matches.

    Case-insensitive, through ``_risk_candidates``: the plan's spelling of a
    path says nothing about what it is. Each token is matched once.
    """
    folded = _folded_patterns(patterns)
    seen = set()
    hits: List[Tuple[str, str]] = []
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        matched = high_risk_matches(_risk_candidates(token), list(folded))
        if matched:
            hits.append((token, folded[matched[0][1]]))
    return hits


class PlanFiles(NamedTuple):
    """What a plan's Files to Modify names, each entry a path."""

    #: Every file-shaped entry, normalised, in order and once each.
    shaped: List[str]
    #: The entries that are neither docs nor tests.
    code: List[str]
    #: Why the section cannot be judged (no section, a glob, a directory, a
    #: path through ``..``, a name that may be a directory, no file), or "".
    doubt: str


def plan_files(scan: Any) -> PlanFiles:
    """The Files to Modify section of ``scan``, and whether it can be judged at all.

    Only file-shaped tokens (a ``/`` or an extension) are judged as globs or
    directories, so ``payload["mode"]`` there is code, not a pattern. The
    first doubt found is the one reported.
    """
    if scan is None:
        return PlanFiles([], [], "plan could not be read")
    if not scan.has_files_section:
        return PlanFiles([], [], "no Files to Modify section")
    entries = [(item.token, item.prose) for item in scan.tokens if item.in_files]
    return _judge_entries(entries, empty="Files to Modify names no file")


def _judge_entries(entries: Sequence[Tuple[str, bool]], empty: str) -> PlanFiles:
    """``(token, prose)`` entries judged as files, read out of a plan's text.

    A token with no ``/`` and no extension is a word there, not a file. The
    first doubt found is the one reported.
    """
    shaped: List[str] = []
    for token, prose in entries:
        path = _plan_path(token)
        extension = _has_extension(path)
        if "/" not in path and not extension:
            continue
        if any(ch in path for ch in _GLOB_CHARS):
            return PlanFiles(shaped, [], "names a glob: %s" % token)
        if path.endswith("/"):
            return PlanFiles(shaped, [], "names a directory: %s" % token)
        if ".." in path.split("/"):
            return PlanFiles(shaped, [], "names a path through ..: %s" % token)
        if not extension:
            if prose:
                continue
            return PlanFiles(shaped, [], "may name a directory: %s" % token)
        if path not in shaped:
            shaped.append(path)
    if not shaped:
        return PlanFiles(shaped, [], empty)
    code = [path for path in shaped if not path.startswith(DESIGN_TESTS_PREFIXES) and not is_doc(path)]
    return PlanFiles(shaped, code, "")


def findings_cap(review_settings: Dict[str, Any]) -> int:
    """How many findings a reviewer is asked for: ``review.max_findings``, else its default.

    For the code review and the design review alike.
    """
    return _positive(review_settings.get("max_findings"), MAX_FINDINGS_BY_LEVEL[DEFAULT_LEVEL])


def _positive(value: Any, fallback: int) -> int:
    """``value`` when it is a non-negative int (a bool is not one), else ``fallback``."""
    return value if is_int(value) and value >= 0 else fallback
