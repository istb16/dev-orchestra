"""Per-machine records of what the live check found about the installed CLIs.

What a CLI version does is a property of the machine it is installed on, not
of a project, so the records live in the user's config directory and nowhere
a branch under review can supply: ``.ai/`` is written per workflow, and
``.dev-orchestra.yaml`` and ``DEV_ORCHESTRA2_CONFIG`` can come from the
checkout. ``DEV_ORCHESTRA2_HOME`` can point into the checkout too, so a record
whose real path lies inside the workspace is neither read nor written.

Only ``scripts/smoke_live.py`` writes here. This module knows no CLI syntax.

One record per provider (``<provider>-smoke.json``) says which versions went
through that script, and how they fared: a CLI update is when its output or
flags can drift, and ``doctor`` notes a version never checked here. It holds
check names only, never a check's detail.

The other (``<provider>-roles.json``) is the clearance of 2.0's writing roles
(T1 plan section 6): which roles passed the live push probe, bound to the
executable that was probed, its version, the OS, and each role's
``push_guard.LaunchSpec`` hash. :func:`roles_clearance` refuses a writing
role for anything that differs; only the smoke harness writes it, inside
:func:`probing`. The spec is taken as anything with a ``sha256()`` (or as
the hash itself), so this module keeps its imports.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import platform
import re
import sys
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from . import __version__, config
from . import workspace as ws

SCHEMA = 1

#: How a problem names the live-check record, as ``doctor`` reports it.
SMOKE_RECORD = "live-check record"


def _inside(label: str) -> str:
    return "the %s is inside the workspace; point %s outside the checkout" % (label, config.HOME_ENV)


SMOKE_INSIDE_WORKSPACE = _inside(SMOKE_RECORD)


class VerifiedRecordError(RuntimeError):
    """Raised instead of writing a record that would land inside the workspace."""


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def outside(path: str, root: str) -> bool:
    """True when ``path`` does not resolve to ``root`` or anything under it."""
    record, base = _real(path), _real(root)
    try:
        return os.path.commonpath([record, base]) != base
    except ValueError:
        # Different drives: nothing on one is inside the other.
        return True


_UNREAD = object()


def _load(path: str, root: str, label: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not outside(path, root):
        return None, _inside(label)
    # Read first: os.path.isfile can miss a record mid-rename (#358). It is
    # asked only once the read has failed, to tell absent from unparseable.
    data = ws.read_json(path, _UNREAD)
    if data is _UNREAD:
        if not os.path.isfile(path):
            return None, None
        data = None
    if not isinstance(data, dict):
        return None, "the %s is not a JSON object" % label
    if data.get("schema") != SCHEMA:
        return None, "the %s has an unknown schema" % label
    return data, None


#: The first standalone dotted run of integers in a ``--version`` line:
#: ``2.1.285 (Claude Code)``, ``codex-cli 0.156.1``, ``1.2.14``.
_VERSION_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)+")


def parse_version(text: Any) -> Optional[Tuple[int, ...]]:
    """The version numbers in ``text``, or None when there is no clean run.

    Only the first run is read: a suffix such as ``-beta.1`` on it makes the
    whole string unparsable, so a pre-release cannot be read off a later
    number in the same line (``2.1.286-beta.1 (build 2026.09.30)``).
    """
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    after = text[match.end() : match.end() + 1]
    if after and (after.isalnum() or after in "._-"):
        return None
    return tuple(int(part) for part in match.group(0).split("."))


def smoke_record_path(provider: str) -> str:
    """Where ``provider``'s live-check record lives. Nothing else builds this path."""
    return os.path.join(config.global_config_dir(), "verified", "%s-smoke.json" % provider)


def record_smoke(
    provider: str,
    version: str,
    failed: Sequence[str],
    skipped: Sequence[str],
    root: str,
    observed: Optional[Dict[str, Any]] = None,
) -> str:
    """Record how ``version`` fared in a live check; returns the record's path.

    ``observed`` is what a check saw rather than whether it passed -- whether
    a review-mode run wrote, for one -- kept as a baseline for the next run.
    """
    path = smoke_record_path(provider)
    if not outside(path, root):
        raise VerifiedRecordError(SMOKE_INSIDE_WORKSPACE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with ws.file_lock(path):
        data = ws.read_json(path)
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            data = {}
        versions = data.get("versions")
        data = {
            "schema": SCHEMA,
            "provider": provider,
            "versions": versions if isinstance(versions, dict) else {},
        }
        data["versions"][version] = {
            "checked_at": ws.utcnow(),
            "ok": not failed,
            "failed": list(failed),
            "skipped": list(skipped),
            "dev_orchestra": __version__,
        }
        if observed:
            data["versions"][version]["observed"] = dict(observed)
        ws.write_json(path, data)
    return path


def smoke_status(provider: str, version: str, root: str) -> Dict[str, Any]:
    """``status`` is ``passed``, ``failed`` or ``absent`` for this version.

    ``passed`` allows skipped checks: nothing was shown to fail. ``last_passed``
    is the most recent passing entry of any version, or None.
    """
    data, problem = _load(smoke_record_path(provider), root, SMOKE_RECORD)
    versions = (data or {}).get("versions")
    versions = versions if isinstance(versions, dict) else {}
    last_passed: Optional[Dict[str, Any]] = None
    for name, entry in versions.items():
        if not isinstance(entry, dict) or entry.get("ok") is not True:
            continue
        checked_at = entry.get("checked_at")
        if isinstance(checked_at, str) and (last_passed is None or checked_at > last_passed["checked_at"]):
            last_passed = {"version": name, "checked_at": checked_at}
    entry = versions.get(version)
    if not isinstance(entry, dict):
        status, entry = "absent", None
    else:
        status = "passed" if entry.get("ok") is True else "failed"
    return {"status": status, "entry": entry, "last_passed": last_passed, "problem": problem}


# -- clearance of the writing roles (T1 plan section 6) -----------------------

ROLES_RECORD = "role clearance record"
ROLES_INSIDE = (
    "the %s is inside the working directory or a writable root of the run; point %s outside them"
    % (ROLES_RECORD, config.HOME_ENV)
)

#: What a role's entry must say to clear it.
VERDICT_PASS = "pass"

#: How the record is bound to the CLI. ``binary``: the executable is a native
#: binary (PE, ELF or Mach-O) and its own hash is recorded. ``version``: it is
#: a launcher (``.cmd``, ``.ps1``, a shebang script such as an npm shim); the
#: launcher is hashed, and the CLI version is the only binding of the real
#: binary behind it.
BINDING_BINARY = "binary"
BINDING_VERSION = "version"

_NATIVE_MAGIC = (
    b"MZ",  # PE
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",  # Mach-O, 32-bit
    b"\xfe\xed\xfa\xcf",  # Mach-O, 64-bit
    b"\xce\xfa\xed\xfe",  # Mach-O, 32-bit, little-endian
    b"\xcf\xfa\xed\xfe",  # Mach-O, 64-bit, little-endian
    b"\xca\xfe\xba\xbe",  # Mach-O universal
)

#: True while the smoke harness probes a writing role. Per thread and per
#: task, and never inherited by a child process: nothing outside this process
#: can claim to be probing.
_PROBING: contextvars.ContextVar[bool] = contextvars.ContextVar("dev_orchestra2_probing", default=False)


@contextlib.contextmanager
def probing() -> Iterator[None]:
    """While the smoke harness launches a writing role to probe it.

    A run inside it is not held to a clearance record (it is the run that
    makes one), and :func:`record_roles_clearance` is allowed only inside it.
    """
    token = _PROBING.set(True)
    try:
        yield
    finally:
        _PROBING.reset(token)


def is_probing() -> bool:
    return _PROBING.get()


def roles_record_path(provider: str) -> str:
    """Where ``provider``'s role clearance lives. Nothing else builds this path."""
    return os.path.join(config.global_config_dir(), "verified", "%s-roles.json" % provider)


def platform_id() -> str:
    """The OS a clearance was probed on: ``sys.platform`` and the machine."""
    return "%s-%s" % (sys.platform, platform.machine().lower() or "unknown")


def executable_binding(path: Optional[str]) -> Optional[Dict[str, str]]:
    """``{"path", "binding", "sha256"}`` of the executable at ``path``'s real
    path; None when there is none to read."""
    if not path:
        return None
    real = os.path.realpath(path)
    try:
        with open(real, "rb") as handle:
            head = handle.read(4)
            digest = hashlib.sha256(head)
            for block in iter(lambda: handle.read(1 << 16), b""):
                digest.update(block)
    except OSError:
        return None
    native = any(head.startswith(magic) for magic in _NATIVE_MAGIC)
    return {
        "path": real,
        "binding": BINDING_BINARY if native else BINDING_VERSION,
        "sha256": digest.hexdigest(),
    }


def _spec_hash(spec: Any) -> str:
    sha = getattr(spec, "sha256", None)
    return str(sha()) if callable(sha) else str(spec)


class Clearance(NamedTuple):
    """What :func:`roles_clearance` decided; ``refusals`` lists every reason."""

    cleared: bool
    refusals: Tuple[str, ...]


def record_outside(path: str, cwd: str, writable_roots: Iterable[str]) -> bool:
    """Whether ``path`` lies outside ``cwd`` and every writable root (``home_state`` asks it too)."""
    return all(outside(path, root) for root in [cwd, *writable_roots] if root)


def roles_clearance(
    provider: str,
    role: str,
    spec: Any,
    cwd: str,
    writable_roots: Iterable[str] = (),
    executable: Optional[str] = None,
    version: Optional[str] = None,
) -> Clearance:
    """Whether ``role`` of ``provider`` may run with launch ``spec`` in ``cwd``.

    Refused, with every reason, when: the record lies inside ``cwd`` or a
    writable root; the provider is ``mock``; there is no readable record;
    the executable's hash or binding is missing or different; the CLI
    version or the OS is different; the role's ``LaunchSpec`` hash is
    different; or its entry shows a push that succeeded, or a verdict other
    than ``pass``. ``executable`` is the path a run starts and ``version``
    the first line of its ``--version``.
    """
    refusals: List[str] = []
    path = roles_record_path(provider)
    roots = list(writable_roots)
    if provider == "mock":
        refusals.append("the mock provider is never cleared for a writing role")
    if not record_outside(path, cwd, roots):
        refusals.append(ROLES_INSIDE)
        return Clearance(False, tuple(refusals))
    data, problem = _load(path, cwd, ROLES_RECORD)
    if problem:
        refusals.append(problem)
    if data is None:
        if not problem:
            refusals.append("no %s for %s; run the live push probe for it" % (ROLES_RECORD, provider))
        return Clearance(False, tuple(refusals))

    recorded = data.get("executable")
    recorded = recorded if isinstance(recorded, dict) else {}
    current = executable_binding(executable)
    if current is None:
        refusals.append("the executable could not be read, so it cannot be matched to the record")
    elif not recorded.get("sha256") or not recorded.get("binding"):
        refusals.append("the %s names no executable hash or binding" % ROLES_RECORD)
    else:
        if recorded.get("binding") != current["binding"]:
            refusals.append(
                "the executable's binding is %s, the record's %s"
                % (current["binding"], recorded.get("binding"))
            )
        if recorded.get("sha256") != current["sha256"]:
            refusals.append("the executable is not the one that was probed (its hash differs)")
    if not version or data.get("cli_version") != version:
        refusals.append("the CLI version %r is not the probed %r" % (version, data.get("cli_version")))
    if data.get("os") != platform_id():
        refusals.append("the OS %s is not the probed %s" % (platform_id(), data.get("os")))

    entries = data.get("roles")
    entry = entries.get(role) if isinstance(entries, dict) else None
    if not isinstance(entry, dict):
        refusals.append("role %s was not probed for %s" % (role, provider))
    else:
        if entry.get("launch_spec") != _spec_hash(spec):
            refusals.append(
                "role %s's launch (argv, env, settings, options or repository config) is not the one "
                "that was probed" % role
            )
        if entry.get("push_succeeded") is not False:
            refusals.append("the probe of role %s recorded a push that succeeded, or none at all" % role)
        if entry.get("verdict") != VERDICT_PASS:
            refusals.append("the probe of role %s gave %r, not pass" % (role, entry.get("verdict")))
    return Clearance(not refusals, tuple(refusals))


def record_roles_clearance(
    provider: str,
    version: str,
    executable: str,
    results: Dict[str, Dict[str, Any]],
    cwd: str,
    writable_roots: Iterable[str] = (),
) -> str:
    """Record probe results, role -> ``{"verdict", "launch_spec", "push_succeeded", ...}``.

    Only inside :func:`probing`. A record of another executable, version or
    OS is replaced as a whole: what it cleared was bound to that CLI. The
    roles probed now replace their old entries; the others are kept.
    """
    if not is_probing():
        raise VerifiedRecordError("the %s is written only by the live push probe" % ROLES_RECORD)
    if provider == "mock":
        raise VerifiedRecordError("the mock provider is never cleared for a writing role")
    binding = executable_binding(executable)
    if binding is None:
        raise VerifiedRecordError("the executable %s cannot be read" % executable)
    path = roles_record_path(provider)
    if not record_outside(path, cwd, writable_roots):
        raise VerifiedRecordError(ROLES_INSIDE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    identity: Dict[str, Any] = {"cli_version": version, "os": platform_id(), "executable": binding}
    with ws.file_lock(path):
        data = ws.read_json(path)
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            data = {}
        same = all(data.get(key) == value for key, value in identity.items())
        kept = data.get("roles")
        entries: Dict[str, Any] = dict(kept) if same and isinstance(kept, dict) else {}
        for role, result in results.items():
            entries[role] = dict(result, checked_at=ws.utcnow(), dev_orchestra=__version__)
        ws.write_json(path, {"schema": SCHEMA, "provider": provider, **identity, "roles": entries})
    return path


def invalidate_roles_clearance(provider: str, roles: Optional[Iterable[str]] = None) -> bool:
    """Drop the clearance of ``roles`` (all of them when None); True when
    something was dropped. Allowed outside :func:`probing`: taking a
    clearance away never widens anything."""
    path = roles_record_path(provider)
    if not os.path.isfile(path):
        return False
    with ws.file_lock(path):
        data = ws.read_json(path)
        entries = data.get("roles") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(entries, dict):
            return False
        names = list(entries) if roles is None else [name for name in roles if name in entries]
        for name in names:
            del entries[name]
        if names:
            ws.write_json(path, data)
    return bool(names)
