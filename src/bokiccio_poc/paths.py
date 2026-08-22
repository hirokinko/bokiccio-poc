"""Project-local path helpers for the PoC checkout."""

from __future__ import annotations

import os
from pathlib import Path


def project_root() -> Path:
    """Return the source checkout root used by ``uv run``.

    ``BOKICCIO_POC_ROOT`` can override the root for unusual launch layouts.
    """
    override = os.environ.get("BOKICCIO_POC_ROOT")
    if override:
        return Path(override).expanduser().resolve()

    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd().resolve()


def config_path(filename: str) -> Path:
    return project_root() / "config" / filename
