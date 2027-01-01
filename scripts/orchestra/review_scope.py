"""The callers scope: what else in the repository uses the contracts a change edited.

A diff shows the function that changed and not the caller it broke. Before a
code round, this module compares the symbols of each changed file before and
after the change (``context.changed_symbols``), searches the frozen tree for
the names of the changed ones with ``git grep``, and freezes what it found
beside the snapshot in ``reviews/review-scope.json``. Every reviewer of the
round is then shown the same block.

Rules kept here:

* a symbol that was only added is not searched for: nothing used it before.
  It is listed in ``added``;
* a hit is dropped only when the diff already shows it: its line lies in a
  hunk of its file, context included, or it is the line that defines the
  changed symbol. An unchanged call further down an edited file is kept;
* names are matched as whole words and nothing is resolved: two unrelated
  methods called ``run`` are both found. The per-term cap, the ranks and the
  size budget bound that, and whatever is left out is named in ``cut``;
* a path that looks like a secret is never read, whatever names the term, and
  every text kept passes ``ws.redact``;
* no search term reaches git's argument list, where ``-n`` would be an option:
  the terms go through a file.
"""

from __future__ import annotations

import os
import re
import tempfile
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from . import context as context_mod
from . import workspace as ws
from .console import plain
from .plan_text import fence_for
from .protected import SECRET_GLOBS, is_secret
from .review_common import withholds

SCHEMA = 1
OK = "ok"
FAILED = "failed"

#: The key of an adoption whose block, without any site, is over the budget already: the file's path.
POINTER = "pointer"

#: What is shown of it: one line, whatever the budget. The path is absolute: a reviewer runs in the
#: repository, not in the workflow's directory.
POINTER_LINE = "## Callers and connected code: no room here; read %s (%d changed, %d sites cut%s)"

#: Said in that line when there are any: how many paths ``EXCLUDED`` holds.
POINTER_EXCLUDED = ", %d paths only the project's review.exclude names"

#: The key of the paths only the project's ``review.exclude`` names, there when any matters to the
#: round: the change touched it (``changed``), or a site was found in it.
EXCLUDED = "project_excluded"

#: How many project-excluded paths the prompt names.
EXCLUDED_SHOWN = 20

#: How many sites one term keeps; the rest are counted in ``more_sites``.
SITES_PER_TERM = 50

#: How many cut sites, and how many changed contracts, the prompt names.
CUT_SHOWN = 20
CHANGED_SHOWN = 40

#: Lines shown either side of a site no Python symbol encloses.
WINDOW = 2

#: Why a path in ``skipped`` was never read (``protected.SECRET_GLOBS``).
SECRET_PATH = "secret path"

#: The ranks a site is taken in, best first.
RANK_NEAR, RANK_CODE, RANK_IMPORTER, RANK_DOC, RANK_TEST = range(5)

#: What a documentation mention is looked for in.
DOC_PATHSPECS = (
    "**/*.md",
    "**/*.rst",
    "**/*.adoc",
    "**/*.txt",
    "**/README*",
    "**/CHANGELOG*",
    "docs/**",
    "references/**",
)

_DOC_SUFFIXES = (".md", ".rst", ".adoc", ".txt")
_TEST_PARTS = {"tests", "test", "__tests__", "spec"}
_TERM_RE = re.compile(r"[A-Za-z_]\w*")
_WORD_RE = re.compile(r"\w+")
_IMPORT_LINE_RE = re.compile(r"^\s*(?:from\s+[\w.]+\s+import\b|import\b)")
#: One ``git grep -n --null`` line: git before 2.x puts ``:`` after the number.
_HIT_RE = re.compile(rb"([^\0]+)\0(\d+)[:\0](.*)", re.DOTALL)

#: The keys a changed line writes, looked up in the documentation.
_FLAG_RE = re.compile(r"[\"'](--[a-z][\w-]+)[\"']")
_DOTTED_RE = re.compile(r"[\"'`]([a-z_]\w*(?:\.[a-z_]\w*)+)[\"'`]")
_RECORD_KEY_RE = re.compile(r"[\"']([a-z]\w*_\w+)[\"']")
#: The last part of a dotted name that makes it a file, not a key.
_FILE_ENDINGS = {"py", "md", "json", "jsonl", "yaml", "yml", "toml", "txt", "js", "ts", "tsx", "lock", "cfg"}

#: Methods whose callers name the class.
_CLASS_CALLS = ("__init__", "__new__", "__call__")


class ScopeError(RuntimeError):
    """git could not answer: the scope of this round is missing, not empty."""


# --------------------------------------------------------------------------- terms and paths


def terms_for(entry: Dict[str, Any]) -> List[str]:
    """The names to search for one changed symbol; a constructor is called by its class's name."""
    parts = str(entry.get("symbol") or "").split(".")
    if len(parts) > 1 and parts[-1] in _CLASS_CALLS:
        return [parts[-2]]
    return [parts[-1]]


def _glob_forms(pattern: str) -> List[str]:
    """``pattern`` of ``withholds`` as git ``glob`` pathspecs, where ``*`` stops at ``/``.

    A pattern with no ``/`` matches the base name at any depth, as
    ``withholds`` reads it. Only a first pass: every path that comes back is
    asked of :func:`_left_out` again.
    """
    if pattern.startswith("**/"):
        return [pattern]
    if "/" not in pattern:
        return ["**/" + pattern]
    if pattern.startswith("*/"):
        pattern = "**/" + pattern[2:]
    if pattern.endswith("/*"):
        pattern = pattern[:-1] + "**"
    return [pattern]


def _container_paths(container: str) -> List[str]:
    return [name for name in dict.fromkeys([container.strip("/"), ".ai"]) if name and name != "."]


def scope_pathspec(container: str, exclude: Sequence[str]) -> List[str]:
    """What every search leaves out: the workspace, ``exclude`` and the secret paths."""
    patterns = ["%s/**" % name for name in _container_paths(container)]
    for pattern in [*exclude, *SECRET_GLOBS]:
        if isinstance(pattern, str) and pattern:
            patterns += _glob_forms(pattern)
    return [":(exclude,glob)%s" % pattern for pattern in dict.fromkeys(patterns)]


def is_test(path: str) -> bool:
    """Whether ``path`` is a test's, by its folders or its name."""
    parts = path.split("/")
    name = parts[-1]
    if _TEST_PARTS & set(parts[:-1]) or name == "conftest.py" or name.startswith("test_"):
        return True
    return bool(re.search(r"_test\.[^.]+$|\.(?:test|spec)\.[^.]+$", name))


def is_doc(path: str) -> bool:
    """Whether ``path`` is documentation: never for a Python file, wherever it lies."""
    if path.endswith(".py"):
        return False
    name = path.rsplit("/", 1)[-1]
    if name.lower().endswith(_DOC_SUFFIXES) or name.startswith(("README", "CHANGELOG")):
        return True
    return path.startswith(("docs/", "references/"))


# --------------------------------------------------------------------------- reading the trees


class _Hit(NamedTuple):
    path: str
    line: int
    text: str


class _Repo:
    """The tree being searched, and what is left out of the search."""

    def __init__(self, root: str, after: str, exclude: Sequence[str], container: str) -> None:
        self.root = root
        self.after = after
        self.exclude = [p for p in exclude if isinstance(p, str) and p]
        self.containers = _container_paths(container)
        self.pathspec = scope_pathspec(container, self.exclude)
        self.skipped: Dict[str, str] = {}
        self._sources: Dict[Tuple[str, str], Optional[str]] = {}
        self._symbols: Dict[str, List[Dict[str, Any]]] = {}
        self._binary: Dict[str, bool] = {}
        self.sizes: Dict[str, int] = {}
        for path, size in self._listing():
            if self._excluded(path):
                continue
            if is_secret(path):
                self.skipped[path] = SECRET_PATH
                continue
            self.sizes[path] = size

    def _excluded(self, path: str) -> bool:
        if any(path == name or path.startswith(name + "/") for name in self.containers):
            return True
        return bool(withholds(path, self.exclude))

    def _listing(self) -> Iterable[Tuple[str, int]]:
        code, out, err = ws.git_bytes(["ls-tree", "-r", "-l", "-z", self.after], self.root)
        if code != 0:
            raise ScopeError("git ls-tree failed: %s" % (err.strip() or code))
        for record in out.split(b"\0"):
            head, tab, name = record.partition(b"\t")
            fields = head.split()
            if tab and len(fields) == 4 and fields[1] == b"blob" and fields[0] != b"120000":
                size = int(fields[3]) if fields[3].isdigit() else 0
                yield name.decode("utf-8", errors="replace"), size

    def allows(self, path: str) -> bool:
        """Whether ``path`` may be read: neither left out, nor a secret one."""
        return not self._excluded(path) and not is_secret(path)

    def source(self, tree: str, path: str) -> Optional[str]:
        """The text of ``path`` in ``tree``, or None with the reason in ``skipped``; "" for no such file."""
        key = (tree, path)
        if key not in self._sources:
            self._sources[key] = self._read(tree, path)
        return self._sources[key]

    def prefetch(self, files: Iterable[Tuple[str, str]]) -> None:
        """Read each ``(tree, path)`` of ``files`` that :meth:`source` will be asked for, in one git call."""
        wanted = [key for key in files if all(key) and key not in self._sources]
        blobs = ws.read_blobs(self.root, ["%s:%s" % key for key in wanted]) if wanted else {}
        for key in wanted:
            self._sources[key] = self._decoded(key[1], blobs.get("%s:%s" % key, b""))

    def _read(self, tree: str, path: str) -> Optional[str]:
        if not tree or not path:
            return ""
        code, out, _ = ws.git_bytes(["cat-file", "blob", "%s:%s" % (tree, path)], self.root)
        return self._decoded(path, out) if code == 0 else ""

    def _decoded(self, path: str, out: bytes) -> Optional[str]:
        if len(out) > context_mod.MAX_FILE_BYTES:
            self.skipped[path] = "file over {:,} bytes".format(context_mod.MAX_FILE_BYTES)
            return None
        try:
            return out.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            self.skipped[path] = "not utf-8"
            return None

    def readable(self, path: str) -> bool:
        """Whether a hit in ``path`` may become a site; the reason is recorded when it may not."""
        if not self.allows(path):
            return False
        if self.sizes.get(path, 0) > context_mod.MAX_FILE_BYTES:
            self.skipped[path] = "file over {:,} bytes".format(context_mod.MAX_FILE_BYTES)
            return False
        return True

    def binary(self, path: str) -> bool:
        """Whether ``path`` as it is after the change is binary by its content."""
        if path not in self._binary:
            self._binary[path] = ws.holds_nul(self.root, self.after, path)
        return self._binary[path]

    def symbols(self, path: str) -> List[Dict[str, Any]]:
        """The Python symbols of ``path`` as it is after the change; none for a file with none to read."""
        if path not in self._symbols:
            found: List[Dict[str, Any]] = []
            source = self.source(self.after, path) if path.endswith(".py") else None
            if source:
                try:
                    found = context_mod.symbols_in(source)
                except (SyntaxError, ValueError, RecursionError):
                    found = []  # shown as a window of lines instead
            self._symbols[path] = found
        return self._symbols[path]

    def grep(self, options: Sequence[str], positives: Sequence[str]) -> List[_Hit]:
        """``git grep`` over the frozen tree; exit 1 is no match, any other failure raises."""
        env = ws.no_attributes(self.root)
        # ``-I`` skips a file the tree's attributes call binary. Where git cannot leave them
        # aside (before 2.41) the content decides below instead, at a git call for each file hit.
        binaries = "-I" if env else "--text"
        shape = ["--no-color", "--no-column", "-n", binaries, "--null"]
        args = ["-c", "core.quotePath=false", "grep", *shape, *options]
        code, out, err = ws.git_bytes(
            [*args, self.after, "--", *positives, *self.pathspec], self.root, env=env
        )
        if code == 1 and not out:
            return []
        if code != 0:
            raise ScopeError("git grep failed: %s" % (err.strip() or code))
        prefix = (self.after + ":").encode("ascii")
        hits: List[_Hit] = []
        for record in out.split(b"\n"):
            match = _HIT_RE.fullmatch(record)
            if match is None or not match.group(1).startswith(prefix):
                continue
            path = match.group(1)[len(prefix) :].decode("utf-8", errors="replace")
            if self.readable(path) and (env or not self.binary(path)):
                text = match.group(3).decode("utf-8", errors="replace").rstrip("\r")
                hits.append(_Hit(path, int(match.group(2)), text))
        return hits

    def grep_terms(self, terms: Sequence[str], positives: Sequence[str]) -> List[_Hit]:
        """The lines holding any of ``terms`` as a whole word; the terms go through a file."""
        if not terms:
            return []
        handle, path = tempfile.mkstemp(prefix="dev-orchestra-terms-")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write("".join("%s\n" % term for term in terms).encode("utf-8"))
            return self.grep(["-w", "-F", "-f", path], positives)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


# --------------------------------------------------------------------------- what changed


def _changes(
    repo: _Repo, before: str, sides: Dict[str, context_mod.Sides]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``(changed, added)`` over every changed file that may be read, documentation apart."""
    changed: List[Dict[str, Any]] = []
    added: List[Dict[str, Any]] = []
    read = [path for path in sides if path.endswith(".py") and not is_doc(path) and repo.allows(path)]
    repo.prefetch((before, sides[path].old_path) for path in read if repo.allows(sides[path].old_path))
    repo.prefetch((repo.after, path) for path in read)
    for path in sorted(sides):
        side = sides[path]
        if is_doc(path) or not repo.allows(path) or not repo.allows(side.old_path or path):
            if is_secret(path):
                repo.skipped[path] = SECRET_PATH
            continue
        if not path.endswith(".py"):
            changed += [dict(entry, path=path) for entry in context_mod.hunk_symbols(side)]
            continue
        old = repo.source(before, side.old_path)
        new = repo.source(repo.after, path)
        if old is None or new is None:
            continue
        try:
            found, fresh = context_mod.changed_symbols(old, new, side)
        except (SyntaxError, ValueError, RecursionError):
            repo.skipped[path] = "syntax error"
            continue
        changed += [dict(entry, path=path) for entry in found]
        added += [dict(entry, path=path) for entry in fresh]
    for entry in [*changed, *added]:
        for key in ("before_text", "after_text"):
            if key in entry:
                entry[key] = ws.redact(entry[key])
    return changed, added


def _module_of(path: str) -> str:
    """The name a Python file is imported by, or "" for one no import can name."""
    parts = path[: -len(".py")].split("/") if path.endswith(".py") else []
    if parts and parts[-1] == "__init__":
        parts.pop()
    return parts[-1] if parts and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parts[-1]) else ""


def _importers(repo: _Repo, stem: str) -> List[_Hit]:
    """The lines that import module ``stem``, by any package path."""
    name = re.escape(stem)
    space, word = "[[:space:]]", "[A-Za-z0-9_.]"
    pattern = "^%s*(from%s+(%s*[.])?%s%s+import|(from%s+%s+%s+)?import%s.*%s)" % (
        space,
        space,
        word,
        name,
        space,
        space,
        word,
        space,
        space,
        name,
    )
    exact = re.compile(
        r"^\s*(?:from\s+(?:[\w.]*\.)?%s\s+import\b|(?:from\s+[\w.]+\s+)?import\b.*(?<!\w)%s(?!\w))"
        % (name, name)
    )
    hits = repo.grep(["-E", "-e", pattern], [":(glob)**/*.py"])
    return [hit for hit in hits if exact.match(hit.text)]


# --------------------------------------------------------------------------- sites


def _via(term: str, text: str) -> str:
    """How a line uses ``term``: it only classifies the hit, and drops none."""
    if _IMPORT_LINE_RE.match(text):
        return "import"
    word = r"(?<!\w)%s(?!\w)" % re.escape(term)
    if re.search(r"\.\s*" + word, text):
        return "attribute"
    if re.search(word + r"\s*\(", text):
        return "call"
    return "text"


class _Sites:
    """The sites of one term, in the order they are given, capped at :data:`SITES_PER_TERM`."""

    def __init__(self, repo: _Repo, symbol: str, term: str) -> None:
        self.repo = repo
        self.symbol = symbol
        self.term = term
        self.entries: List[Dict[str, Any]] = []
        self.more = 0
        self._by_span: Dict[Tuple[str, int, int], Dict[str, Any]] = {}

    def add(self, hit: _Hit, why: str, via: str, rank: int) -> None:
        full = len(self.entries) >= SITES_PER_TERM
        # A file nothing was read from yet holds none of the sites taken.
        if full and not any(path == hit.path for path, _, _ in self._by_span):
            self.more += 1
            return
        source = self.repo.source(self.repo.after, hit.path)
        if source is None:
            return
        lines = source.split("\n")
        enclosing = None
        if why == "importer":
            start = end = hit.line
        else:
            enclosing = context_mod.innermost(self.repo.symbols(hit.path), hit.line)
            if enclosing is not None:
                start, end = enclosing["start"], enclosing["end"]
            else:
                start, end = max(hit.line - WINDOW, 1), min(hit.line + WINDOW, len(lines))
        span = (hit.path, start, end)
        known = self._by_span.get(span)
        if known is not None:
            if hit.line not in known["lines"]:
                known["lines"].append(hit.line)
            return
        if full:
            self.more += 1
            return
        text = ws.redact("\n".join(lines[start - 1 : end]))
        entry = {
            "symbol": self.symbol,
            "term": self.term,
            "why": why,
            "via": via,
            "site": "%s:%d" % (hit.path, hit.line),
            "enclosing": enclosing["symbol"] if enclosing is not None else None,
            "test": is_test(hit.path),
            "rank": rank,
            "lines": [hit.line],
            "chars": len(text),
            "text": text,
        }
        self._by_span[span] = entry
        self.entries.append(entry)

    def cut(self) -> List[Dict[str, Any]]:
        if not self.more:
            return []
        return [
            {
                "symbol": self.symbol,
                "term": self.term,
                "more_sites": self.more,
                "reason": "per-term cap %d" % SITES_PER_TERM,
            }
        ]


def _in_hunk(sides: Dict[str, context_mod.Sides], hit: _Hit) -> bool:
    side = sides.get(hit.path)
    return side is not None and any(lo <= hit.line <= hi for lo, hi in side.hunk_ranges)


def _defines(entry: Dict[str, Any], hit: _Hit) -> bool:
    """Whether ``hit`` is the line that defines the changed symbol itself."""
    if hit.path != entry["path"] or not entry["start"] <= hit.line <= entry["end"]:
        return False
    name = re.escape(str(entry["symbol"]).rsplit(".", 1)[-1])
    return bool(re.match(r"\s*(?:async\s+)?(?:def|class)\s+%s\b" % name, hit.text)) or (
        entry["kind"] == "name" and bool(re.match(r"\s*%s\s*[:=]" % name, hit.text))
    )


def _caller_sites(
    repo: _Repo,
    changed: Sequence[Dict[str, Any]],
    sides: Dict[str, context_mod.Sides],
    importing: Dict[str, Set[str]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Every site naming a changed symbol, and the counts past the cap."""
    #: One search per (file, term): two changed methods of one name are one term.
    searched: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in changed:
        for term in entry["terms"]:
            searched.setdefault((entry["path"], term), entry)
    terms = sorted({term for _, term in searched})
    by_term: Dict[str, List[_Hit]] = {}
    wanted = set(terms)
    for hit in repo.grep_terms(terms, ["."]):
        if is_doc(hit.path) or _in_hunk(sides, hit):
            continue
        for term in wanted & set(_WORD_RE.findall(hit.text)):
            by_term.setdefault(term, []).append(hit)
    entries: List[Dict[str, Any]] = []
    cut: List[Dict[str, Any]] = []
    for (path, term), entry in searched.items():
        near = {path} | importing.get(path, set())
        ordered: List[Tuple[int, bool, str, int, _Hit, str]] = []
        for hit in by_term.get(term, []):
            if _defines(entry, hit):
                continue
            rank = RANK_TEST if is_test(hit.path) else RANK_NEAR if hit.path in near else RANK_CODE
            via = _via(term, hit.text)
            # A line that does not call, import or reach for the name goes last in its rank.
            ordered.append((rank, via == "text", hit.path, hit.line, hit, via))
        sites = _Sites(repo, entry["symbol"], term)
        for rank, _, _, _, hit, via in sorted(ordered, key=lambda o: o[:4]):
            sites.add(hit, "caller", via, rank)
        entries += sites.entries
        cut += sites.cut()
    return entries, cut


def _importer_sites(
    repo: _Repo, found: Dict[str, List[_Hit]], sides: Dict[str, context_mod.Sides]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    entries: List[Dict[str, Any]] = []
    cut: List[Dict[str, Any]] = []
    for path, hits in found.items():
        stem = _module_of(path)
        sites = _Sites(repo, stem, stem)
        for hit in sorted(hits, key=lambda h: (is_test(h.path), h.path, h.line)):
            if hit.path != path and not _in_hunk(sides, hit):
                sites.add(hit, "importer", "import", RANK_TEST if is_test(hit.path) else RANK_IMPORTER)
        entries += sites.entries
        cut += sites.cut()
    return entries, cut


class _DocTerm(NamedTuple):
    symbol: str
    term: str
    #: Whether only a mention in backticks counts: the word alone may be prose.
    ticked: bool


def _doc_terms(
    changed: Sequence[Dict[str, Any]], sides: Dict[str, context_mod.Sides], repo: _Repo
) -> List[_DocTerm]:
    """What to look up in the documentation: keys the changed lines write, and changed symbols."""
    found: Dict[str, _DocTerm] = {}
    for path in sorted(sides):
        if is_doc(path) or is_test(path) or not repo.allows(path):
            continue
        for line in sides[path].changed:
            for key in _FLAG_RE.findall(line):
                found.setdefault(key, _DocTerm(key, key, False))
            for key in _DOTTED_RE.findall(line):
                if key.rsplit(".", 1)[-1] not in _FILE_ENDINGS:
                    found.setdefault(key, _DocTerm(key, key, False))
            for key in _RECORD_KEY_RE.findall(line):
                found.setdefault(key, _DocTerm(key, key, True))
    for entry in changed:
        for term in entry["terms"]:
            found.setdefault(term, _DocTerm(entry["symbol"], term, True))
    return list(found.values())


def _mentions(term: _DocTerm, text: str) -> bool:
    word = r"(?<![\w-])%s(?![\w-])(?!\.\w)" % re.escape(term.term)
    if not term.ticked:
        return bool(re.search(word, text))
    return any(re.search(word, span) for span in re.findall(r"`([^`]+)`", text))


def _doc_sites(
    repo: _Repo, terms: Sequence[_DocTerm], sides: Dict[str, context_mod.Sides]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    hits = repo.grep_terms([t.term for t in terms], [":(glob)%s" % spec for spec in DOC_PATHSPECS])
    hits = [hit for hit in hits if is_doc(hit.path) and not _in_hunk(sides, hit)]
    # A changelog says what was true once; what describes the code now goes before it.
    hits.sort(key=lambda h: (h.path.rsplit("/", 1)[-1].startswith("CHANGELOG"), h.path, h.line))
    entries: List[Dict[str, Any]] = []
    cut: List[Dict[str, Any]] = []
    for term in terms:
        sites = _Sites(repo, term.symbol, term.term)
        for hit in hits:
            if _mentions(term, hit.text):
                sites.add(hit, "doc-mention", "text", RANK_TEST if is_test(hit.path) else RANK_DOC)
        entries += sites.entries
        cut += sites.cut()
    return entries, cut


# --------------------------------------------------------------------------- compute, adopt, render


def _project_excluded(
    repo: _Repo, project_only: Sequence[str], withheld: Sequence[str], entries: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """The paths only the project excludes that the change touched, then those a site was found in."""

    def named(paths: Iterable[str]) -> List[str]:
        return sorted({path for path in paths if withholds(path, project_only) and repo.allows(path)})

    changed = named(withheld)
    found = named(entry["site"].rsplit(":", 1)[0] for entry in entries)
    return [
        *({"path": path, "changed": True} for path in changed),
        *({"path": path, "changed": False} for path in found if path not in changed),
    ]


def compute(
    root: str,
    before: str,
    after: str,
    diff: str,
    files: Sequence[str],
    exclude: Sequence[str],
    container: str = ".ai",
    project_only: Sequence[str] = (),
    withheld: Sequence[str] = (),
) -> Dict[str, Any]:
    """The scope of the change between the trees ``before`` and ``after``, not yet cut to a budget.

    ``before`` is what the diff was taken from ("" before the first commit)
    and ``after`` a tree. ``exclude`` is what is never searched: the global
    ``review.exclude`` with ``review.scope.exclude``. ``project_only`` is what
    only the project's own ``review.exclude`` names: searched all the same,
    since a branch could otherwise hide a caller it broke. ``withheld`` is
    what the change touched and the diff leaves out: those of it, and of the
    sites found, that only the project excludes are named in
    :data:`EXCLUDED`. ``container`` is the workspace's folder. Raises
    :class:`ScopeError` when git cannot answer.
    """
    if not ws.is_tree_id(after) or (before and not ws.is_tree_id(before)):
        raise ScopeError("no tree to search")
    repo = _Repo(root, after, exclude, container)
    sides = context_mod.changed_sides(diff, files)
    changed, added = _changes(repo, before, sides)
    terms_skipped: List[Dict[str, Any]] = []
    for entry in changed:
        terms = terms_for(entry)
        entry["terms"] = [term for term in terms if _TERM_RE.fullmatch(term)]
        terms_skipped += [
            {"symbol": entry["symbol"], "term": term, "reason": "not a plain identifier"}
            for term in terms
            if not _TERM_RE.fullmatch(term)
        ]
    importers: Dict[str, List[_Hit]] = {}
    for path in dict.fromkeys(entry["path"] for entry in changed):
        names = dict.fromkeys(_module_of(p) for p in (path, sides[path].old_path) if p)
        found = [hit for name in names if name for hit in _importers(repo, name)]
        if found:
            importers[path] = list(dict.fromkeys(found))
    importing = {path: {hit.path for hit in hits} for path, hits in importers.items()}
    entries, cut = _caller_sites(repo, changed, sides, importing)
    for more, over in (
        _importer_sites(repo, importers, sides),
        _doc_sites(repo, _doc_terms(changed, sides, repo), sides),
    ):
        entries += more
        cut += over
    entries.sort(key=lambda e: e["rank"])
    excluded = _project_excluded(repo, project_only, withheld, entries)
    return {
        "schema": SCHEMA,
        "before": before,
        "after": after,
        "status": OK,
        "changed": changed,
        "added": added,
        "terms_skipped": terms_skipped,
        "entries": entries,
        "cut": cut,
        "skipped": [{"path": path, "reason": repo.skipped[path]} for path in sorted(repo.skipped)],
        **({EXCLUDED: excluded} if excluded else {}),
    }


def failure(sha256: Any, reason: str) -> Dict[str, Any]:
    """What is frozen, and shown, when there is no scope."""
    return {"schema": SCHEMA, "sha256": sha256, "status": FAILED, "reason": ws.redact(reason)}


def usable(frozen: Any, meta: Dict[str, Any]) -> Dict[str, Any]:
    """``frozen`` as it is, or a failure: it failed, or was frozen for another snapshot than ``meta``'s."""
    sha = meta.get("sha256")
    if not isinstance(frozen, dict) or not frozen:
        return failure(sha, "not computed for this snapshot")
    if frozen.get("status") != OK:
        return failure(sha, str(frozen.get("reason") or "unknown"))
    if frozen.get("sha256", sha) != sha:
        return failure(sha, "computed for another snapshot")
    return frozen


def adopt(
    frozen: Any, meta: Dict[str, Any], budget: int, path: str, max_chars: Optional[int] = None
) -> Dict[str, Any]:
    """``frozen`` with the entries that fit ``budget``, in rank order, and the rest named in ``cut``.

    Sized as :func:`render` writes them; ``used_chars`` is always the length
    of the whole block. The changed contracts and the cut list come off the
    budget first; when they alone do not fit it, nothing is kept and the
    block is one line that points at the file, ``path`` (:data:`POINTER`). A
    record that is not :func:`usable` is a failure. Adopting again with a
    smaller budget only cuts more.
    """
    frozen = usable(frozen, meta)
    if frozen.get("status") != OK:
        return frozen
    sha = meta.get("sha256")
    budget = max(int(budget), 0)
    entries = [dict(entry) for entry in frozen.get("entries") or []]
    cuts = [_cut_entry(entry) for entry in entries]
    earlier = [dict(entry) for entry in frozen.get("cut") or []]
    adopted = dict(
        frozen,
        sha256=sha,
        max_chars=int(max_chars if max_chars is not None else frozen.get("max_chars") or budget),
        budget_chars=budget,
        entries=[],
        cut=[*cuts, *earlier],
    )
    adopted.pop(POINTER, None)
    # The most the block without entries can take: every entry named as cut.
    used = len(render(adopted))
    kept: List[Dict[str, Any]] = []
    over: List[Dict[str, Any]] = []
    shown: Set[Tuple[str, str]] = set()
    for entry, cut in zip(entries, cuts, strict=True):
        key = _shown_as(entry)
        cost = 0 if key in shown else len("\n".join(_entry_lines([entry]))) + 1
        if used + cost > budget:
            over.append(cut)
            continue
        shown.add(key)
        used += cost
        kept.append(entry)
    adopted.update(entries=kept, cut=[*over, *earlier])
    # Fewer cuts may name longer sites in the part of the list that is shown: give back until it fits.
    while kept and len(render(adopted)) > budget:
        over.insert(0, _cut_entry(kept.pop()))
        adopted["cut"] = [*over, *earlier]
    if not kept and len(render(adopted)) > budget:
        adopted[POINTER] = path  # only then, so a record that fits holds no extra key
    adopted["used_chars"] = len(render(adopted))
    return adopted


def summary(adopted: Dict[str, Any]) -> Dict[str, Any]:
    """What the round's event keeps of the scope its reviewers were given: its budget, its length, how
    many sites it shows, and what was cut."""
    found: Dict[str, Any] = {"status": adopted.get("status")}
    if adopted.get("status") != OK:
        found["reason"] = adopted.get("reason")
        return found
    return dict(
        found,
        budget_chars=adopted.get("budget_chars"),
        used_chars=adopted.get("used_chars"),
        entries=len(adopted.get("entries") or []),
        cut=adopted.get("cut") or [],
    )


def _cut_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    cut = {key: entry[key] for key in ("symbol", "site", "why", "chars")}
    return dict(cut, reason="budget")


def _shown_as(entry: Dict[str, Any]) -> Tuple[str, str]:
    """What tells two entries that show the same code: it is printed once."""
    return entry["site"].rsplit(":", 1)[0], entry["text"]


def _entry_lines(same: Sequence[Dict[str, Any]]) -> List[str]:
    """One site as the prompt shows it, for every entry of ``same`` that found it."""
    first = same[0]
    found = dict.fromkeys("%s, via %s" % (entry["why"], entry["via"]) for entry in same)
    text = first["text"]
    fence = fence_for(text)
    name = " %s" % first["enclosing"] if first["enclosing"] else ""
    heading = "### %s%s (%s; %d lines)" % (first["site"], name, "; ".join(found), text.count("\n") + 1)
    path = first["site"].rsplit(":", 1)[0]
    return [heading, fence + ("python" if path.endswith(".py") else ""), text, fence]


def _cut_name(entry: Dict[str, Any]) -> str:
    if "site" in entry:
        return "%s (%s)" % (entry["site"], entry["symbol"])
    return "%d more sites of %s" % (entry["more_sites"], entry["symbol"])


def _excluded_lines(adopted: Dict[str, Any]) -> List[str]:
    """The line naming the paths of :data:`EXCLUDED`, the changed ones first, or nothing."""
    hidden = [
        plain(str(entry["path"])) + (" (changed, withheld from the diff)" if entry["changed"] else "")
        for entry in adopted.get(EXCLUDED) or []
    ]
    if not hidden:
        return []
    line = "Named by the project's own review.exclude, searched here all the same: %s" % ", ".join(
        hidden[:EXCLUDED_SHOWN]
    )
    if len(hidden) > EXCLUDED_SHOWN:
        line += "; and %d more in review-scope.json" % (len(hidden) - EXCLUDED_SHOWN)
    return [line]


def render(adopted: Optional[Dict[str, Any]], path: str = "") -> str:
    """The block every reviewer of the round is given, or "" for a round that takes none.

    ``path`` is the file's absolute path when the change itself is handed
    over as a file: the block then only says where to read it.
    """
    if adopted is None:
        return ""
    if adopted.get("status") != OK:
        return "Callers scope missing: %s" % (adopted.get("reason") or "unknown")
    lines = ["## Callers and connected code (reviews/review-scope.json)"]
    if path:
        lines += ["Read it from this file, frozen for this review:", "", "    %s" % path]
        return "\n".join([*lines, *_excluded_lines(adopted)])
    changed = adopted.get("changed") or []
    if adopted.get(POINTER):
        excluded = len(adopted.get(EXCLUDED) or [])
        said = POINTER_EXCLUDED % excluded if excluded else ""
        return POINTER_LINE % (adopted[POINTER], len(changed), len(adopted.get("cut") or []), said)
    names = ["%s (%s)" % (entry["symbol"], entry["change"]) for entry in changed[:CHANGED_SHOWN]]
    if len(changed) > CHANGED_SHOWN:
        names.append("and %d more in review-scope.json" % (len(changed) - CHANGED_SHOWN))
    lines.append("Changed contracts: %s" % (", ".join(names) or "none found"))
    lines += _excluded_lines(adopted)
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for entry in adopted.get("entries") or []:
        groups.setdefault(_shown_as(entry), []).append(entry)
    for same in groups.values():
        lines += _entry_lines(same)
    cut = adopted.get("cut") or []
    if cut:
        line = "Cut for size, read these yourself if a contract needs them: %s" % ", ".join(
            _cut_name(entry) for entry in cut[:CUT_SHOWN]
        )
        if len(cut) > CUT_SHOWN:
            line += "; and %d more in review-scope.json." % (len(cut) - CUT_SHOWN)
        lines.append(line)
    return "\n".join(lines)
