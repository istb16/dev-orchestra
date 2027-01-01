"""The layer a ``config`` writer edits, composed and checked as it would be saved.

Only ``config_cmd`` writes a configuration file, so these helpers live apart.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from . import config as config_mod
from . import presets as presets_mod


def finish_layer(layer: Dict[str, Any]) -> Dict[str, Any]:
    """The edited ``layer`` with its version stamped: the last step before it is written."""
    return config_mod.finish_layer(layer)


def global_file() -> Dict[str, Any]:
    path = config_mod.global_config_path()
    return config_mod.read_config_file(path) if os.path.isfile(path) else {}


def compose_preview(
    scope: str, layer: Dict[str, Any], project: Optional[Dict[str, Any]] = None
) -> Tuple[Any, ...]:
    """``config.compose`` of this layer as it would be saved: ``(data, fit, preset, source)``.

    A global layer is composed alone, or under ``project``, a project file as written.
    """
    installed = presets_mod.installed_providers()
    if scope == "global":
        return config_mod.compose(layer, project or {}, installed)
    return config_mod.compose(global_file(), layer, installed)


class Draft(NamedTuple):
    """A layer as it would be saved: what it composes to, its fit, and ``validate``'s problems."""

    data: Dict[str, Any]
    fit: presets_mod.Fit
    problems: List[str]


def validate_draft(scope: str, layer: Dict[str, Any], project: Optional[Dict[str, Any]] = None) -> Draft:
    """``compose_preview`` of this layer, validated with both files as they would be on disk.

    A global layer is validated without a project file unless ``project`` gives one.
    """
    data, fit, _preset, _source = compose_preview(scope, layer, project)
    if scope != "global":
        written = {"global": global_file(), "project": layer}
    else:
        written = {"global": layer, "project": project} if project else {"global": layer}
    read = {name: config_mod.normalised(file) for name, file in written.items()}
    problems = config_mod.validate(
        data,
        project_layer=read.get("project"),
        global_layer=read["global"],
        origins=fit.origins,
        design_origins=fit.design_origins,
        written_layers=written,
    )
    return Draft(data, fit, problems)
