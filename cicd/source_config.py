"""Shared source workspace configuration for module exports."""

from pathlib import Path

import yaml


def load_source_workspace(root):
    path = Path(root) / "cicd" / "release" / "repo_config.yaml"
    with path.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    workspace = config.get("workspace") if isinstance(config, dict) else None
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError(f"{path}: workspace must be a nonempty string.")
    return workspace.strip()
