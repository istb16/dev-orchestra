"""``.ai/releases/<NAME>/sweep.json``: where it is, which sweep is the latest, and a finding's key.

A leaf under ``release``, which writes the file, ``status``, which proposes
the release commands of a sweep's findings without loading the range engine,
and ``metrics``. Which sweep a command means is :func:`sweep_of`'s alone to say.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from . import workspace as ws
from .review_common import OUTSIDE_RANGE

SCHEMA = 1
FILE = "sweep.json"

#: The severities of a finding that holds a release until it is fixed or deferred.
BLOCKING = ("critical", "high")
#: The triages such a finding may be deferred under.
DEFERRABLE = ("accepted", OUTSIDE_RANGE, "rejected")

#: The cross-change round's chunk id.
CROSS = "x"

#: A finding of a sweep, as :func:`finding_key` writes it. ``release defer`` and ``fix-check`` also take
#: ``NAME:c01/F3``, of the sweep called ``NAME``.
KEY_RE = re.compile(r"^(c\d+|x)/(F\d+)$")


def finding_key(chunk: Any, finding: Any) -> str:
    """``c01/F3``: finding ``F3`` of chunk ``c01``."""
    return "%s/%s" % (chunk, finding)


def releases_dir(container: str) -> str:
    return os.path.join(container, "releases")


def sweep_path(container: str, name: str) -> str:
    return os.path.join(releases_dir(container), name, FILE)


def dicts(value: Any) -> List[Dict[str, Any]]:
    """The mappings of a list read from a file; [] for anything else."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def sweeps(container: str) -> List[Dict[str, Any]]:
    """Every readable ``sweep.json``, the oldest first."""
    try:
        names = sorted(os.listdir(releases_dir(container)))
    except OSError:
        return []
    found: List[Dict[str, Any]] = []
    for name in names:
        data = ws.read_json(sweep_path(container, name), None)
        if isinstance(data, dict) and data.get("schema") == SCHEMA and data.get("release") == name:
            found.append(data)
    return sorted(found, key=lambda data: str(data.get("generated_at") or ""))


def sweep_named(container: str, name: str) -> Optional[Dict[str, Any]]:
    """The sweep called ``name``, or None."""
    return next((data for data in sweeps(container) if data["release"] == name), None)


def reserve(container: str, name: str) -> str:
    """Make the directory of a new sweep: ``name``, or it with the first ``-N`` that is not there.

    So a sweep never replaces an earlier one, nor one that is still running.
    """
    os.makedirs(releases_dir(container), exist_ok=True)
    found, tried = name, 1
    while True:
        try:
            os.mkdir(os.path.dirname(sweep_path(container, found)))
            return found
        except FileExistsError:
            tried += 1
            found = "%s-%d" % (name, tried)


def sweep_of(
    container: str, workflow: Optional[str] = None, base: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """The latest sweep: of those that list ``workflow``, or that start at commit ``base``, when given."""
    for data in reversed(sweeps(container)):
        if workflow is not None and chunk_of(data, workflow) is None:
            continue
        if base is None or data.get("base_sha") == base:
            return data
    return None


def chunk_of(data: Dict[str, Any], workflow: str) -> Optional[str]:
    """The id of the chunk of sweep ``data`` that ``workflow`` is, or None."""
    for chunk in dicts(data.get("chunks")):
        if chunk.get("workflow") == workflow:
            return str(chunk.get("id"))
    return None


def addressed(container: str, workflow: str) -> Optional[Tuple[str, str]]:
    """How ``release defer`` and ``fix-check`` reach ``workflow``: its chunk id, and their ``--since``.

    "" for a workflow of the latest sweep, which they take with no ``--since``.
    Of a sweep that a newer one from the same commit came after, the chunk id
    is ``NAME:c01``: it names the sweep. None for a workflow of no sweep.
    """
    own = sweep_of(container, workflow)
    if own is None:
        return None
    chunk = str(chunk_of(own, workflow))

    def is_own(found: Optional[Dict[str, Any]]) -> bool:
        return found is not None and found.get("release") == own.get("release")

    if is_own(sweep_of(container)):
        return chunk, ""
    since = own.get("since")
    if isinstance(since, str) and since and is_own(sweep_of(container, base=str(own.get("base_sha")))):
        return chunk, since
    return "%s:%s" % (own["release"], chunk), ""
