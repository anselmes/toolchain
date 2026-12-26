# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Resolves package version at runtime.

Resolution order:
1. `VERSION` environment variable
2. `git describe --tags --always --dirty` output
3. `"dev"` if neither is available
"""

import os
import subprocess

_HERE = os.path.abspath(os.path.dirname(__file__))


def _git_describe() -> str | None:
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            capture_output=True,
            text=True,
            cwd=_HERE,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def get_version() -> str:
    """Resolve package version from environment, git or fallback."""
    env_version = os.environ.get("VERSION")
    if env_version:
        return env_version

    git_version = _git_describe()
    if git_version:
        return git_version

    return "dev"


__version__ = get_version()
