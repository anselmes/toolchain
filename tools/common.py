# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Shared helpers: logging, layered settings, and subprocess execution.

Settings resolve in this order: CLI flag, environment variable
``TOOLCHAIN_<TOOL>_<KEY>``, ``--config`` JSON file, built-in default.
"""

import argparse
import json
import logging
import os
import re
import shutil
import subprocess  # nosec B404 # argument lists only, never a shell
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

LOG = logging.getLogger("toolchain")

_MISSING: Any = object()
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class ToolError(Exception):
    """A recoverable failure; the message tells the user what to fix."""


def configure_logging(verbose: bool = False) -> None:
    """Log to stderr, keeping stdout for machine-readable output."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="[%(levelname)s] %(message)s",
        stream=sys.stderr,
        force=True,
    )


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    """Add ``--config`` and ``--verbose`` to a tool's parser."""
    parser.add_argument(
        "--config",
        type=Path,
        metavar="FILE",
        help="JSON configuration file (convert YAML first, e.g. `yq -o=json`)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")


def load_config(path: Path | None) -> dict[str, Any]:
    """Read a JSON object from ``path``; an absent path yields an empty config."""
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ToolError(f"config file not found: {path}") from error
    except UnicodeDecodeError as error:
        raise ToolError(f"config file {path} is not valid UTF-8 ({error})") from error
    except json.JSONDecodeError as error:
        raise ToolError(
            f"config file {path} is not valid JSON ({error}); convert YAML with `yq -o=json`"
        ) from error
    if not isinstance(data, dict):
        raise ToolError(f"config file {path} must contain a JSON object")
    return data


def to_bool(value: Any) -> bool:
    """Parse a boolean from JSON values or environment strings."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ToolError(f"not a boolean: {value!r}")


def to_list(value: Any) -> list[str]:
    """Parse a list from a JSON array or a comma-separated environment string."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if not isinstance(value, (list, tuple)):
        raise ToolError(f"not a list: {value!r}")
    return [str(item) for item in value]


def check_interface_name(value: str) -> str:
    """Return ``value`` if it is a single host network interface name (``en0``, ``br-lan``).

    Names end up inside comma- or space-separated option strings, so anything else is refused.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ToolError(f"expected a network interface name, not {value!r}")
    return value


def _cast_value[T](cast: Callable[[Any], T], value: Any, source: str) -> T:
    try:
        return cast(value)
    except (ToolError, ValueError, TypeError, AttributeError) as error:
        raise ToolError(f"invalid value {value!r} from {source}: {error}") from error


class Settings:
    """Layered lookup of one tool's settings (flag > env > config file > default)."""

    def __init__(
        self, tool: str, config: dict[str, Any], env: dict[str, str] | None = None
    ) -> None:
        self.tool = tool
        self.config = config
        self.env = os.environ if env is None else env

    def env_name(self, key: str) -> str:
        return f"TOOLCHAIN_{self.tool.upper().replace('-', '_')}_{key.upper()}"

    def get[T](
        self,
        key: str,
        flag: T | None = None,
        default: Any = _MISSING,
        cast: Callable[[Any], T] = str,  # type: ignore[assignment]  # str is the T == str case
    ) -> T:
        """Resolve ``key``; raise ``ToolError`` when unset everywhere and no default exists.

        ``cast`` converts environment and config values; the flag and the default are used as given.
        A value ``cast`` rejects raises ``ToolError`` naming where it came from.
        """
        if flag is not None:
            return flag
        env_value = self.env.get(self.env_name(key))
        if env_value not in (None, ""):
            return _cast_value(
                cast, env_value, f"environment variable {self.env_name(key)}"
            )
        if key in self.config and self.config[key] is not None:
            return _cast_value(cast, self.config[key], f"config key {key!r}")
        if default is _MISSING:
            raise ToolError(
                f"{key} is required: pass --{key.replace('_', '-')}, set {self.env_name(key)}, or add it to --config"
            )
        return default


def require_commands(*names: str) -> None:
    """Fail with one message listing every missing executable."""
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        raise ToolError(f"missing required commands: {', '.join(missing)}")


def run(
    command: Sequence[str | Path],
    *,
    capture: bool = False,
    check: bool = True,
    input_text: str | None = None,
    quiet: bool = False,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``command`` without a shell; log it and raise ``ToolError`` on failure."""
    argv = [str(part) for part in command]
    LOG.debug("$ %s", " ".join(argv))
    if not argv:
        raise ToolError("cannot run an empty command")
    try:
        result = subprocess.run(  # nosec B603
            argv,
            check=False,
            text=True,
            input=input_text,
            cwd=cwd,
            stdout=(
                subprocess.PIPE if capture else (subprocess.DEVNULL if quiet else None)
            ),
            # Probes (capture, no check) keep stderr for DEBUG logs instead of discarding it.
            stderr=subprocess.PIPE if capture and not check else None,
        )
    except FileNotFoundError as error:
        if cwd is not None and not Path(cwd).is_dir():
            raise ToolError(f"working directory not found: {cwd}") from error
        raise ToolError(f"command not found: {argv[0]}") from error
    except OSError as error:
        # NotADirectoryError (cwd is a file), PermissionError (not executable), exec format errors.
        raise ToolError(f"cannot run {argv[0]}: {error}") from error
    if result.stderr:
        LOG.debug("%s", result.stderr.strip())
    if check and result.returncode != 0:
        raise ToolError(f"command failed ({result.returncode}): {' '.join(argv)}")
    return result


class Main(Protocol):
    """A console-script function; ``argv`` defaults to the process arguments."""

    def __call__(self, argv: Sequence[str] | None = None) -> int: ...


def entrypoint(main_fn: Callable[[Sequence[str] | None], int]) -> Main:
    """Wrap a ``main(argv)`` so ``ToolError`` prints one line and exits 1."""

    def wrapper(argv: Sequence[str] | None = None) -> int:
        try:
            return main_fn(argv)
        except ToolError as error:
            LOG.error("%s", error)
            return 1
        except OSError as error:
            LOG.error("%s", error)
            return 1
        except KeyboardInterrupt:
            return 130

    return wrapper
