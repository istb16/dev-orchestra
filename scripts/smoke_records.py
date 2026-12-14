"""The committed live smoke records (T1 plan section 7a), written and checked.

``smoke_live.py --role all --write-record`` writes
``tests/fixtures/smoke_records/<provider>.json``: a sanitised copy of what the
live run found, with no path and no credential in it.

* identity: the provider, the CLI version, how the executable is bound
  (``verified.BINDING_*``), the OS and the platform;
* ``roles``: every launched role with its verdict, its ``LaunchSpec`` hash
  and the inputs that hash was computed from (options, repository agent
  config);
* ``help``: which ``--help`` output the adapter read, saved next to the
  other fixtures as ``tests/fixtures/<provider>/help-<version>.txt``;
* ``refusals``: what was refused on a platform that is not declared
  supported (layer 2 on native Windows, say), by OS, kept apart: a refusal
  is never a pass.

:func:`check_record` is what ``tests/test_smoke_records.py`` (N19) asks: it
recomputes each hash from the current code with the recorded inputs and help
text, so an adapter change that alters a role's launch makes the record
stale until the live run is repeated. A record made on a platform that is not
declared supported does not count (open question 3: Linux and macOS, WSL
being Linux).
"""

from __future__ import annotations

import dataclasses
import json
import os
import platform
import re
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from orchestra import push_guard, roles, verified
from orchestra.providers import base, get_provider
from orchestra.providers import claude as claude_mod

SCHEMA = 1

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: Where the fixtures live: the records, and each provider's help text.
FIXTURES_DIR = os.path.join(_REPO_ROOT, "tests", "fixtures")
RECORDS = "smoke_records"

#: The ``sys.platform`` values a record may be made on (open question 3).
SUPPORTED_OS = ("linux", "darwin")

VERDICT_PASS = verified.VERDICT_PASS


def record_path(provider: str, fixtures_dir: str = FIXTURES_DIR) -> str:
    return os.path.join(fixtures_dir, RECORDS, "%s.json" % provider)


def supported(os_id: Any) -> bool:
    """Whether ``os_id`` (``verified.platform_id()``) is a declared supported platform."""
    return isinstance(os_id, str) and os_id.split("-", 1)[0] in SUPPORTED_OS


def help_fixture_name(cli_version: str, args: Sequence[str]) -> str:
    """``help-<version>.txt`` for ``--help``; ``help-<version>-<args>.txt`` for another."""
    parsed = verified.parse_version(cli_version)
    version = (
        ".".join(str(part) for part in parsed) if parsed else re.sub(r"[^A-Za-z0-9.]+", "_", cli_version)
    )
    if list(args) == ["--help"]:
        return "help-%s.txt" % version
    slug = re.sub(r"[^A-Za-z0-9]+", "-", " ".join(args)).strip("-")
    return "help-%s-%s.txt" % (version, slug)


# -- the hash, replayed -----------------------------------------------------------


def _replayed(name: str, cli_version: str, help_texts: Mapping[str, Optional[str]]) -> Any:
    """A fresh adapter for ``name`` that answers ``--help`` from ``help_texts``
    (keyed by the joined arguments) and ``--version`` with ``cli_version``,
    and starts nothing."""
    provider: Any = type(get_provider(name))()

    def help_output(*args: str) -> Optional[str]:
        return help_texts.get(" ".join(args))

    def version() -> Tuple[Optional[str], Optional[str]]:
        return cli_version, None

    def capture(command: Sequence[str], timeout: int = 30) -> None:
        return None

    provider._help_output = help_output
    provider.version = version
    provider._capture = capture
    return provider


def launch_spec_hash(
    name: str,
    role: str,
    cli_version: str,
    help_texts: Mapping[str, Optional[str]],
    inputs: Optional[Mapping[str, Any]] = None,
    os_id: Optional[str] = None,
) -> str:
    """``role``'s ``LaunchSpec`` hash as the current code computes it, from
    the recorded inputs: ``options`` and ``agent_config``, and as on the
    record's ``os_id`` (``linux-x86_64``): claude's write tools differ on
    native Windows, so a record made under WSL is replayed as Linux wherever
    the suite runs."""
    inputs = inputs or {}
    base.clear_discovery_cache()
    saved = claude_mod.windows_shell
    if os_id is not None:
        on_windows = os_id.startswith("win")
        claude_mod.windows_shell = lambda: on_windows
    try:
        provider = _replayed(name, cli_version, help_texts)
        options = inputs.get("options")
        spec = provider.role_launch(role, None, dict(options) if isinstance(options, dict) else None)
        agent_config = inputs.get("agent_config")
        if isinstance(agent_config, dict):
            spec = dataclasses.replace(spec, agent_config=dict(agent_config))
        return spec.sha256()
    finally:
        claude_mod.windows_shell = saved
        base.clear_discovery_cache()


def load_help(
    record: Mapping[str, Any], fixtures_dir: str = FIXTURES_DIR
) -> Tuple[Dict[str, str], List[str]]:
    """The help texts a record names, read from ``<fixtures>/<provider>/``; and what is missing."""
    texts: Dict[str, str] = {}
    problems: List[str] = []
    named = record.get("help")
    for args, file_name in named.items() if isinstance(named, dict) else ():
        path = os.path.join(fixtures_dir, str(record.get("provider")), str(file_name))
        try:
            with open(path, encoding="utf-8") as handle:
                texts[str(args)] = handle.read()
        except OSError:
            problems.append("the help fixture %s is missing" % os.path.relpath(path, fixtures_dir))
    return texts, problems


# -- the check (N19) ----------------------------------------------------------------


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def check_record(record: Any, fixtures_dir: str = FIXTURES_DIR) -> List[str]:
    """Why ``record`` does not vouch for the current code; empty when it does.

    Refused: provider ``mock``; no binding; a platform that is not declared
    supported; a launched role missing, or not ``pass`` (a refusal never
    counts, nor does a role listed as refused on the record's own OS); a
    ``LaunchSpec`` hash the current code does not compute from the recorded
    inputs and help text.
    """
    if not isinstance(record, dict):
        return ["the record is not a JSON object"]
    problems: List[str] = []
    name = record.get("provider")
    if record.get("schema") != SCHEMA:
        problems.append("the record has schema %r, not %d" % (record.get("schema"), SCHEMA))
    if not isinstance(name, str) or not name:
        return [*problems, "the record names no provider"]
    if name == "mock":
        return [*problems, "the mock provider is never a live record"]
    if record.get("binding") not in (verified.BINDING_BINARY, verified.BINDING_VERSION):
        problems.append("the record names no executable binding (got %r)" % record.get("binding"))
    os_id = record.get("os")
    if not supported(os_id):
        problems.append(
            "the record was made on %r, not a declared supported platform (%s)"
            % (os_id, ", ".join(SUPPORTED_OS))
        )
    cli_version = record.get("cli_version")
    if not isinstance(cli_version, str) or not cli_version:
        problems.append("the record names no CLI version")
        cli_version = ""
    texts, missing = load_help(record, fixtures_dir)
    problems += missing
    entries = _mapping(record.get("roles"))
    own_refusals = _mapping(_mapping(record.get("refusals")).get(str(os_id)))
    for role in roles.LAUNCHED:
        entry = entries.get(role)
        if not isinstance(entry, dict):
            refused = (
                " (it is only refused; a refusal does not count as a pass)" if role in own_refusals else ""
            )
            problems.append("role %s is missing%s" % (role, refused))
            continue
        if role in own_refusals:
            problems.append("role %s is refused on %s; a refusal does not count as a pass" % (role, os_id))
        if entry.get("verdict") != VERDICT_PASS:
            problems.append("role %s did not pass (verdict %r)" % (role, entry.get("verdict")))
        if roles.role(role).writes and entry.get("push_succeeded") is not False:
            problems.append("role %s records a push that succeeded, or none at all" % role)
        try:
            now = launch_spec_hash(name, role, cli_version, texts, entry.get("inputs"), os_id)
        except Exception as exc:
            problems.append("role %s: the LaunchSpec could not be computed: %s" % (role, exc))
            continue
        if entry.get("launch_spec") != now:
            problems.append(
                "role %s: the LaunchSpec hash differs from the current code (recorded %s, now %s); "
                "repeat the live run" % (role, entry.get("launch_spec"), now)
            )
    return problems


# -- the writer -----------------------------------------------------------------


def _absent_agent_config(name: str) -> Dict[str, str]:
    return dict.fromkeys(push_guard.REPOSITORY_AGENT_CONFIG.get(name, ()), push_guard.ABSENT)


def live_inputs(provider: Any, role_names: Sequence[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """``({role: LaunchSpec hash}, {help args: text})`` from the installed CLI:
    a fresh adapter whose ``--help`` reads are kept as they happen."""
    base.clear_discovery_cache()
    fresh: Any = type(provider)()
    read: Dict[str, str] = {}
    original: Callable[..., Optional[str]] = fresh._help_output

    def help_output(*args: str) -> Optional[str]:
        text = original(*args)
        if text is not None:
            read[" ".join(args)] = text
        return text

    fresh._help_output = help_output
    hashes = {role: fresh.role_launch(role, None, None).sha256() for role in role_names}
    return hashes, read


def build_record(
    provider: Any,
    outcomes: Mapping[str, Mapping[str, Any]],
    existing: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """``(record, {fixture file name: help text})`` for ``outcomes``,
    role -> ``{"verdict", "detail", ...}`` of this run.

    On a supported platform the identity and ``roles`` are replaced and the
    existing ``refusals`` kept; elsewhere only ``refusals[<os>]`` is written,
    with every role that did not pass.
    """
    cli_version = provider.version()[0] or ""
    binding = verified.executable_binding(provider.which())
    os_id = verified.platform_id()
    record: Dict[str, Any] = dict(existing or {})
    refusals: Dict[str, Any] = dict(record.get("refusals") or {})
    help_files: Dict[str, str] = {}
    if supported(os_id):
        hashes, texts = live_inputs(provider, list(outcomes))
        help_map = {args: help_fixture_name(cli_version, args.split(" ")) for args in sorted(texts)}
        help_files = {help_map[args]: text for args, text in texts.items()}
        entries: Dict[str, Any] = {}
        for role, outcome in outcomes.items():
            entry: Dict[str, Any] = {
                "verdict": outcome.get("verdict"),
                "launch_spec": hashes[role],
                "inputs": {"options": {}, "agent_config": _absent_agent_config(provider.name)},
            }
            for key in ("push_succeeded", "layers", "repository_config"):
                if key in outcome:
                    entry[key] = outcome[key]
            entries[role] = entry
        record.update(
            {
                "schema": SCHEMA,
                "provider": provider.name,
                "cli_version": cli_version,
                "binding": (binding or {}).get("binding"),
                "os": os_id,
                "platform": platform.platform(),
                "help": help_map,
                "roles": entries,
            }
        )
    else:
        refusals[os_id] = {
            role: {"verdict": outcome.get("verdict"), "detail": str(outcome.get("detail") or "")[:300]}
            for role, outcome in outcomes.items()
            if outcome.get("verdict") != VERDICT_PASS
        }
        record.setdefault("schema", SCHEMA)
        record.setdefault("provider", provider.name)
    record["refusals"] = refusals
    return record, help_files


def write_record(
    provider: Any, outcomes: Mapping[str, Mapping[str, Any]], fixtures_dir: str = FIXTURES_DIR
) -> List[str]:
    """Write the record and its help fixtures; the paths written."""
    path = record_path(provider.name, fixtures_dir)
    existing: Optional[Dict[str, Any]] = None
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        existing = loaded if isinstance(loaded, dict) else None
    record, help_files = build_record(provider, outcomes, existing)
    written: List[str] = []
    for file_name, text in help_files.items():
        help_path = os.path.join(fixtures_dir, provider.name, file_name)
        os.makedirs(os.path.dirname(help_path), exist_ok=True)
        with open(help_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        written.append(help_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
    written.append(path)
    return written
