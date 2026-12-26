# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Manage a privileged sandbox container for development and testing.

It runs on Docker (the default) or Apple's `container` (--runtime container).
Actions run in this order when combined: --init, --shell, --exec, --cleanup.
"""

import argparse
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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
DEFAULT_RUNTIME = "docker"


@dataclass(frozen=True)
class Runtime:
    """Everything that differs between the supported container runtimes."""

    prefix: tuple[str, ...]  # words before a container subcommand
    privilege_args: tuple[
        str, ...
    ]  # `run` options that give the sandbox its privileges
    probe: tuple[str, ...]  # command that fails when the runtime cannot be used
    unavailable: str  # explanation when the probe prints nothing
    hint: str  # appended to every probe failure
    is_running: Callable[[dict], bool]  # reads the `inspect` description


def _docker_is_running(info: dict) -> bool:
    return bool(info.get("State", {}).get("Running"))


def _container_is_running(info: dict) -> bool:
    status = info.get("status")
    # Older `container` releases give the state as a plain string.
    value = status.get("state") if isinstance(status, dict) else status
    return value == "running"


# Keyed by runtime name, which is also its executable.
RUNTIMES = {
    "docker": Runtime(
        prefix=("docker", "container"),
        privilege_args=(
            "--privileged",
            "--cgroupns",
            "host",
            "--volume",
            "/dev:/dev",
            "--volume",
            "/sys/fs/cgroup:/sys/fs/cgroup:rw",
        ),
        probe=("docker", "info"),
        unavailable="the daemon is not running",
        hint="",
        is_running=_docker_is_running,
    ),
    "container": Runtime(
        prefix=("container",),
        # Each container is its own VM: there is no host cgroup tree or /dev to share.
        privilege_args=("--cap-add", "ALL"),
        probe=("container", "system", "status"),
        unavailable="the service is not running",
        hint="; run `container system start`",
        is_running=_container_is_running,
    ),
}


def parse_runtime(value: object) -> str:
    """Return ``value`` if it names a supported container runtime."""
    if str(value) not in RUNTIMES:
        raise ToolError(f"runtime must be one of {', '.join(RUNTIMES)}, not {value!r}")
    return str(value)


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
        *RUNTIMES[runtime].prefix,
        "run",
        "--rm",
        "--detach",
        "--interactive",
        "--tty",
        "--name",
        name,
        "--user",
        "root",
        *RUNTIMES[runtime].privilege_args,
        "--volume",
        f"{workspace}:{container_workspace}",
        "--workdir",
        container_workspace,
        image,
        init,
    ]


def state(runtime: str, name: str) -> str:
    """``"absent"``, ``"stopped"`` or ``"running"``, from a single ``inspect``."""
    spec = RUNTIMES[runtime]
    result = run([*spec.prefix, "inspect", name], capture=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        # Only "not found" means absent; anything else could hide a running sandbox.
        if name in detail and re.search(r"no such|not ?found", detail, re.IGNORECASE):
            return "absent"
        raise ToolError(
            f"cannot inspect {name} with {runtime}: {detail or 'no error message'}"
        )
    try:
        found = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ToolError(f"unexpected output from {runtime} inspect: {error}") from error
    # Some `container` releases report a missing container as an empty list.
    if not found:
        return "absent"
    return "running" if spec.is_running(found[0]) else "stopped"


def require_runtime(runtime: str) -> None:
    """Fail with the runtime's own explanation when it cannot be used."""
    require_commands(runtime)
    spec = RUNTIMES[runtime]
    info = run(list(spec.probe), capture=True, check=False)
    if info.returncode != 0:
        lines = (info.stderr or info.stdout or "").strip().splitlines()
        detail = lines[-1] if lines else spec.unavailable
        raise ToolError(f"cannot use {runtime}: {detail}{spec.hint}")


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
    container = RUNTIMES[runtime].prefix

    if opts.init:
        current = state(runtime, name)
        if current == "running":
            LOG.warning("Sandbox %s is already running", name)
        else:
            if current == "stopped":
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
            if state(runtime, name) != "running":
                raise ToolError("failed to create the sandbox")
            LOG.info("Sandbox created")
    elif (opts.shell or opts.command) and state(runtime, name) != "running":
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
        current = state(runtime, name)
        if current == "absent":
            LOG.warning("No sandbox container to clean up")
        else:
            # A running one was started with --rm, so the runtime removes it once it has
            # stopped; removing it here as well would race with that. A stopped one is a
            # leftover (for example from a crashed runtime).
            run(
                [*container, "stop" if current == "running" else "rm", name],
                capture=True,
            )
            LOG.info("Sandbox cleaned up")
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
