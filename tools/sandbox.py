# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Manage a privileged Docker sandbox container for development and testing.

Actions run in this order when combined: --init, --shell, --exec, --cleanup.
"""

import argparse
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


def run_command(
    name: str, image: str, workspace: Path, container_workspace: str, init: str
) -> list[str]:
    """``docker container run`` argv for the sandbox."""
    return [
        "docker",
        "container",
        "run",
        "--rm",
        "--privileged",
        "--detach",
        "--interactive",
        "--tty",
        "--name",
        name,
        "--user",
        "root",
        "--cgroupns",
        "host",
        "--volume",
        "/dev:/dev",
        "--volume",
        "/sys/fs/cgroup:/sys/fs/cgroup:rw",
        "--volume",
        f"{workspace}:{container_workspace}",
        "--workdir",
        container_workspace,
        image,
        init,
    ]


def is_running(name: str) -> bool:
    result = run(
        ["docker", "container", "inspect", "-f", "{{.State.Running}}", name],
        capture=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def exists(name: str) -> bool:
    return (
        run(
            ["docker", "container", "inspect", name], capture=True, check=False
        ).returncode
        == 0
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    add_common_arguments(parser)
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
    require_commands("docker")
    info = run(["docker", "info"], capture=True, check=False)
    if info.returncode != 0:
        detail = (info.stderr or "").strip().splitlines()
        raise ToolError(
            f"cannot use Docker: {detail[-1] if detail else 'the daemon is not running'}"
        )

    if opts.init:
        if is_running(name):
            LOG.warning("Sandbox %s is already running", name)
        else:
            if exists(name):
                run(["docker", "container", "rm", name], capture=True)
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
                )
            )
            time.sleep(s.get("wait_seconds", default=DEFAULT_WAIT_S, cast=float))
            if not is_running(name):
                raise ToolError("failed to create the sandbox")
            LOG.info("Sandbox created")

    if opts.shell or opts.command:
        if not is_running(name):
            raise ToolError("sandbox is not running; use --init first")
    if opts.shell:
        run(
            [
                "docker",
                "container",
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
                "docker",
                "container",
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
        if not exists(name):
            LOG.warning("No sandbox container to clean up")
        else:
            if is_running(name):
                # Started with --rm, so docker removes it once it has stopped; removing it
                # here as well would race with that.
                run(["docker", "container", "stop", name], capture=True)
            else:
                # A stopped leftover (for example from a crashed daemon).
                run(["docker", "container", "rm", name], capture=True)
            LOG.info("Sandbox cleaned up")
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
