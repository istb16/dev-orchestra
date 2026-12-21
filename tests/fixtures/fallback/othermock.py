"""A second offline vendor for the fallback tests: the mock provider under another name.

Installed as a user adapter (``<DEV_ORCHESTRA2_HOME>/providers/othermock.py``),
so a seat can be handed from ``mock`` to another vendor and every worker the
test starts loads it too. ``$DEV_ORCHESTRA2_MOCK_FAILURES`` scripts it under
its own name.
"""

from __future__ import annotations

from typing import Optional

from orchestra.providers.mock import MockProvider


class OtherMockProvider(MockProvider):
    name = "othermock"
    display_name = "Other mock (offline)"
    executable = "othermock"


def build_provider(executable: Optional[str] = None) -> OtherMockProvider:
    return OtherMockProvider(executable)
