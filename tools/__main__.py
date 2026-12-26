# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Unified `tools` command: dispatch `tools <command> [args...]` to one tool."""

import importlib
import sys
from collections.abc import Sequence

from tools.__about__ import get_version

# Command (also the module name in this package) -> one-line summary. Modules are imported only when run.
COMMANDS: dict[str, str] = {
    "chart": "Lint, package and push Helm charts",
    "container": "Build, push and sign container images",
    "genca": "Create a root and an intermediate CA",
    "libvirt": "Define and start a libvirt VM",
    "qemu": "Launch a QEMU VM",
    "sandbox": "Manage a development sandbox container",
}


def usage() -> str:
    """Return the help text listing every command."""
    return "\n".join(
        [
            "usage: tools <command> [args...]",
            "",
            *(f"  {name:<12}{summary}" for name, summary in COMMANDS.items()),
            "",
            "Run `tools <command> --help` for a command's options.",
            "`tools --version` prints the version.",
        ]
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command named by the first word of ``argv`` with the remaining arguments."""
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else None

    if command in COMMANDS:
        return importlib.import_module(f"tools.{command}").main(args[1:])
    if command == "--version":
        print(get_version())
        return 0
    if command in ("-h", "--help"):
        print(usage())
        return 0
    if command is not None:
        print(f"tools: unknown command: {command}", file=sys.stderr)
    print(usage(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
