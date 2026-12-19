# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Flash an ESP-IDF project build to an ESP32 over USB with esptool."""

import argparse
import logging
import re
import shutil
from collections.abc import Sequence
from pathlib import Path

from tools.common import (
    Settings,
    ToolError,
    add_common_arguments,
    configure_logging,
    entrypoint,
    load_config,
    run,
)

LOG = logging.getLogger("toolchain.flash-esp")

DEFAULTS = {
    "chip": "esp32c6",
    "baud": 460800,
    "flash_mode": "dio",
    "flash_size": "2MB",
    "flash_freq": "80m",
    "bootloader_offset": "0x0",
    "partition_offset": "0x8000",
    "app_offset": "0x10000",
}
_BRACKET_COMMENT = re.compile(r"#\[(=*)\[.*?\]\1\]", re.DOTALL)
_PROJECT = re.compile(
    r'^[ \t]*project[ \t]*\(\s*"?([A-Za-z0-9_][A-Za-z0-9_.+-]*)"?[\s)]',
    re.IGNORECASE | re.MULTILINE,
)


def project_name(cmake_lists: Path) -> str:
    """Name from the first ``project(...)`` command in CMakeLists.txt, ignoring comments."""
    text = _BRACKET_COMMENT.sub("", cmake_lists.read_text(encoding="utf-8"))
    match = _PROJECT.search(text)
    if match is None:
        raise ToolError(f"no project() call found in {cmake_lists}")
    return match.group(1)


def flash_command(
    esptool: str, device: str, name: str, opts: dict[str, object]
) -> list[str]:
    """The ``esptool write-flash`` argv, spelled with hyphens (v4.7 and later, including v5)."""
    return [
        esptool,
        "-b",
        str(opts["baud"]),
        "-p",
        device,
        "--after",
        "hard-reset",
        "--before",
        "default-reset",
        "--chip",
        str(opts["chip"]),
        "write-flash",
        "--flash-mode",
        str(opts["flash_mode"]),
        "--flash-size",
        str(opts["flash_size"]),
        "--flash-freq",
        str(opts["flash_freq"]),
        str(opts["bootloader_offset"]),
        "build/bootloader/bootloader.bin",
        str(opts["partition_offset"]),
        "build/partition_table/partition-table.bin",
        str(opts["app_offset"]),
        f"build/{name}.bin",
    ]


def cli(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="flash-esp", description=__doc__)
    add_common_arguments(parser)
    parser.add_argument(
        "project_dir",
        type=Path,
        help="ESP-IDF project directory (contains CMakeLists.txt)",
    )
    parser.add_argument("device", help="USB serial device")
    for key, default in DEFAULTS.items():
        parser.add_argument(f"--{key.replace('_', '-')}", help=f"default {default}")
    opts = parser.parse_args(argv)
    configure_logging(opts.verbose)
    s = Settings("flash-esp", load_config(opts.config))
    resolved = {
        key: s.get(key, getattr(opts, key), default=default)
        for key, default in DEFAULTS.items()
    }
    cmake = opts.project_dir / "CMakeLists.txt"
    if not cmake.is_file():
        raise ToolError(
            f"invalid project directory (no CMakeLists.txt): {opts.project_dir}"
        )
    esptool = shutil.which("esptool") or shutil.which("esptool.py")
    if esptool is None:
        raise ToolError(
            "esptool not found on PATH (install it with `uv tool install esptool`)"
        )
    command = flash_command(esptool, opts.device, project_name(cmake), resolved)
    # Check the images before esptool starts resetting the board.
    missing = [
        image
        for image in command
        if image.startswith("build/") and not (opts.project_dir / image).is_file()
    ]
    if missing:
        raise ToolError(
            f"build output missing in {opts.project_dir}: {', '.join(missing)}; build the project first"
        )
    LOG.info("Flashing %s to %s", opts.project_dir, opts.device)
    run(command, cwd=opts.project_dir)
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
