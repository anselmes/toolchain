# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Manage a privileged sandbox container for development and testing.

It runs on Docker (the default) or Apple's `container` (--runtime container).
Actions run in this order when combined: --init, --shell, --exec, --cleanup.
"""

import argparse
import json
import logging
import time
from collections.abc import Sequence
from pathlib import Path

from tools.common import (
    Settings,
    ToolError,
    add_common_arguments,
    configure_logging,
    entrypoint,
    load_config,
    require_commands,
    run,
)

LOG = logging.getLogger("toolchain.sandbox")

DEFAULT_NAME = "sandbox"
DEFAULT_IMAGE = "ghcr.io/labsonline/devcontainer/lang/rust:24.04"
DEFAULT_CONTAINER_WORKSPACE = "/home/ubuntu/workspace"
DEFAULT_USER = "ubuntu"
DEFAULT_SHELL = "/bin/zsh"
DEFAULT_INIT = "/lib/systemd/systemd"
DEFAULT_WAIT_S = 3
# Runtime name (also its executable) -> words that precede a container subcommand.
RUNTIMES = {"docker": ["docker", "container"], "container": ["container"]}
DEFAULT_RUNTIME = "docker"


def parse_runtime(value: object) -> str:
    """Return ``value`` if it names a supported container runtime."""
    if str(value) not in RUNTIMES:
        raise ToolError(f"runtime must be one of {', '.join(RUNTIMES)}, not {value!r}")
    return str(value)


def privilege_args(runtime: str) -> list[str]:
    """``run`` options that give the sandbox the privileges it needs."""
    if runtime == "container":
        # Each container is its own VM: there is no host cgroup tree or /dev to share.
        return ["--cap-add", "ALL"]
    return [
        "--privileged",
        "--cgroupns",
        "host",
        "--volume",
        "/dev:/dev",
        "--volume",
        "/sys/fs/cgroup:/sys/fs/cgroup:rw",
    ]


def run_command(
    name: str,
    image: str,
    workspace: Path,
    container_workspace: str,
    init: str,
    runtime: str = DEFAULT_RUNTIME,
) -> list[str]:
    """``run`` argv for the sandbox."""
    return [
        *RUNTIMES[runtime],
        "run",
        "--rm",
        "--detach",
        "--interactive",
        "--tty",
        "--name",
        name,
        "--user",
        "root",
        *privilege_args(runtime),
        "--volume",
        f"{workspace}:{container_workspace}",
        "--workdir",
        container_workspace,
        image,
        init,
    ]


def inspect(runtime: str, name: str) -> dict | None:
    """The runtime's description of the container, or None when it does not exist."""
    result = run([*RUNTIMES[runtime], "inspect", name], capture=True, check=False)
    if result.returncode != 0:
        return None
    try:
        found = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ToolError(f"unexpected output from {runtime} inspect: {error}") from error
    # Some `container` releases report a missing container as an empty list.
    return found[0] if found else None


def is_running(runtime: str, name: str) -> bool:
    info = inspect(runtime, name)
    if info is None:
        return False
    if runtime == "docker":
        return bool(info.get("State", {}).get("Running"))
    status = info.get("status")
    # Older `container` releases give the state as a plain string.
    state = status.get("state") if isinstance(status, dict) else status
    return state == "running"


def exists(runtime: str, name: str) -> bool:
    return inspect(runtime, name) is not None


def require_runtime(runtime: str) -> None:
    """Fail with the runtime's own explanation when it cannot be used."""
    require_commands(runtime)
    probe = (
        ["docker", "info"] if runtime == "docker" else ["container", "system", "status"]
    )
    info = run(probe, capture=True, check=False)
    if info.returncode != 0:
        detail = (info.stderr or info.stdout or "").strip().splitlines()
        hint = (
            "the daemon is not running"
            if runtime == "docker"
            else "run `container system start`"
        )
        raise ToolError(f"cannot use {runtime}: {detail[-1] if detail else hint}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools sandbox", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    add_common_arguments(parser)
    parser.add_argument(
        "--runtime",
        choices=RUNTIMES,
        help=f"container runtime (default {DEFAULT_RUNTIME})",
    )
    parser.add_argument(
        "--init", action="store_true", help="create and start the sandbox"
    )
    parser.add_argument(
        "--shell", action="store_true", help="enter an interactive shell"
    )
    parser.add_argument(
        "--exec", dest="command", metavar="CMD", help="run a command in the sandbox"
    )
    parser.add_argument(
        "--cleanup", action="store_true", help="stop and remove the sandbox"
    )
    parser.add_argument("--name", help=f"container name (default {DEFAULT_NAME})")
    parser.add_argument("--image", help=f"image (default {DEFAULT_IMAGE})")
    parser.add_argument(
        "--workspace",
        type=Path,
        help="host directory to mount (default: current directory)",
    )
    parser.add_argument(
        "--container-workspace",
        help=f"mount point (default {DEFAULT_CONTAINER_WORKSPACE})",
    )
    parser.add_argument("--user", help=f"user for shell/exec (default {DEFAULT_USER})")
    parser.add_argument(
        "--login-shell", help=f"shell for --shell (default {DEFAULT_SHELL})"
    )
    return parser


def cli(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    opts = parser.parse_args(argv)
    configure_logging(opts.verbose)
    if opts.command is not None and not opts.command.strip():
        parser.error("--exec needs a command")
    if not (opts.init or opts.shell or opts.command or opts.cleanup):
        parser.print_help()
        return 0
    s = Settings("sandbox", load_config(opts.config))
    name = s.get("name", opts.name, default=DEFAULT_NAME)
    user = s.get("user", opts.user, default=DEFAULT_USER)
    runtime = s.get(
        "runtime", opts.runtime, default=DEFAULT_RUNTIME, cast=parse_runtime
    )
    require_runtime(runtime)
    container = RUNTIMES[runtime]

    if opts.init:
        if is_running(runtime, name):
            LOG.warning("Sandbox %s is already running", name)
        else:
            if exists(runtime, name):
                run([*container, "rm", name], capture=True)
            workspace = (
                Path(s.get("workspace", opts.workspace, default=str(Path.cwd())))
                .expanduser()
                .resolve()
            )
            if not workspace.is_dir():
                raise ToolError(f"workspace directory does not exist: {workspace}")
            image = s.get("image", opts.image, default=DEFAULT_IMAGE)
            LOG.info("Creating sandbox from %s", image)
            run(
                run_command(
                    name,
                    image,
                    workspace,
                    s.get(
                        "container_workspace",
                        opts.container_workspace,
                        default=DEFAULT_CONTAINER_WORKSPACE,
                    ),
                    s.get("init_command", default=DEFAULT_INIT),
                    runtime,
                )
            )
            time.sleep(s.get("wait_seconds", default=DEFAULT_WAIT_S, cast=float))
            if not is_running(runtime, name):
                raise ToolError("failed to create the sandbox")
            LOG.info("Sandbox created")

    if opts.shell or opts.command:
        if not is_running(runtime, name):
            raise ToolError("sandbox is not running; use --init first")
    if opts.shell:
        run(
            [
                *container,
                "exec",
                "--user",
                user,
                "--interactive",
                "--tty",
                name,
                s.get("shell", opts.login_shell, default=DEFAULT_SHELL),
                "-l",
            ]
        )
    if opts.command:
        run(
            [
                *container,
                "exec",
                "--user",
                user,
                name,
                "/bin/bash",
                "-c",
                opts.command,
            ]
        )

    if opts.cleanup:
        if not exists(runtime, name):
            LOG.warning("No sandbox container to clean up")
        else:
            if is_running(runtime, name):
                # Started with --rm, so the runtime removes it once it has stopped; removing it
                # here as well would race with that.
                run([*container, "stop", name], capture=True)
            else:
                # A stopped leftover (for example from a crashed runtime).
                run([*container, "rm", name], capture=True)
            LOG.info("Sandbox cleaned up")
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
