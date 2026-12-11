"""AI Development Orchestrator -- supporting library for the Agent Skill.

The skill itself is prompt-driven; this package holds only the parts that
benefit from being deterministic: configuration, provider adapters, and the
mechanical half of the review pipeline.
"""

from __future__ import annotations

__all__ = ["PROGRAM", "__version__"]
__version__ = "2.0.0.dev0"

#: The command 2.0 is run as, which the entry, the worker and the hooks name;
#: 1.x is ``dev-orchestra``, and the two stay apart when both are on PATH.
PROGRAM = "dev-orchestra2"
