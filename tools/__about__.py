# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Resolves the package version at runtime.

Resolution order:
1. `VERSION` environment variable
2. `git describe` of this repository, only when running from its checkout
3. Version of the installed `toolchain` distribution
4. `"dev"` if none is available
"""

import os
import subprocess  # nosec B404 # argument lists only, never a shell
from importlib import metadata
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _git_describe() -> str | None:
    # An installed copy may sit inside an unrelated repository (a project's .venv),
    # so ask git only when the package's parent is itself a checkout.
    if not (_ROOT / ".git").exists():
        return None
    try:
        result = subprocess.run(  # nosec B603 B607
            ["git", "describe", "--tags", "--match", "v*", "--always", "--dirty"],
            capture_output=True,
            text=True,
            cwd=_ROOT,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _installed_version() -> str | None:
    try:
        return metadata.version("toolchain")
    except metadata.PackageNotFoundError:
        return None


def get_version() -> str:
    """Resolve the version from the environment, git, package metadata or the fallback."""
    return os.environ.get("VERSION") or _git_describe() or _installed_version() or "dev"
