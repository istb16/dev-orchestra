"""``.ai/releases/<NAME>/sweep.json``: where it is, which sweep is the latest, and a finding's key.

A leaf under ``release``, which writes the file, and ``status``, which
proposes the release commands of the latest sweep's findings without loading
the range engine.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

from . import workspace as ws

SCHEMA = 1
FILE = "sweep.json"

#: The cross-change round's chunk id.
CROSS = "x"

#: A finding of a sweep, as :func:`finding_key` writes it.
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


def sweep_of(container: str, workflow: str) -> Optional[Dict[str, Any]]:
    """The latest sweep ``workflow`` is a chunk of."""
    for data in reversed(sweeps(container)):
        if chunk_of(data, workflow) is not None:
            return data
    return None


def chunk_of(data: Dict[str, Any], workflow: str) -> Optional[str]:
    """The id of the chunk of sweep ``data`` that ``workflow`` is, or None."""
    for chunk in dicts(data.get("chunks")):
        if chunk.get("workflow") == workflow:
            return str(chunk.get("id"))
    return None


def latest_chunk(container: str, workflow: str) -> Optional[str]:
    """:func:`chunk_of` in the latest sweep: the only one ``release defer`` and ``fix-check`` act on."""
    held = sweeps(container)
    return chunk_of(held[-1], workflow) if held else None
