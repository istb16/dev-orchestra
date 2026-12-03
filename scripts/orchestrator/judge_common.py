"""What the judge seats (the risk judge, the units judge) share: reading a model's answer."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional


def json_object(text: str) -> Optional[Dict[str, Any]]:
    """The last top-level JSON object in ``text``; None when there is none.

    Each ``{`` outside an object already read is tried as the start of one,
    so prose before or after the object, or a code fence around it, does not
    hide it; when the text holds several, the last one wins.
    """
    decoder = json.JSONDecoder()
    found: Optional[Dict[str, Any]] = None
    start = text.find("{")
    while start != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            found = value
        start = text.find("{", end)
    return found
