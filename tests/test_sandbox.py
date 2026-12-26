# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import contextlib
import io
import logging
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import sandbox
from tools.common import ToolError


class RunCommandTests(unittest.TestCase):
    def test_the_container_is_privileged_and_mounts_the_workspace(self) -> None:
        cmd = sandbox.run_command("s", "img", Path("/w"), "/c", "/init")
        self.assertIn("--privileged", cmd)
        self.assertEqual(cmd[cmd.index("--name") + 1], "s")
        self.assertIn("/w:/c", cmd)
        self.assertEqual(cmd[cmd.index("--workdir") + 1], "/c")
        self.assertEqual(cmd[-2:], ["img", "/init"])


class CliTestCase(unittest.TestCase):
    """Runs the CLI against faked runtime calls."""

    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def run_cli(
        self,
        argv: list[str],
        *,
        docker_ok: bool = True,
        states: tuple[str, ...] = ("absent", "running"),
        fail_on: str = "",
    ) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run(command: list, **_: object) -> mock.Mock:
            command = [str(part) for part in command]
            calls.append(command)
            if command[:2] == ["docker", "info"] or command[-1] == "--quiet":
                return mock.Mock(
                    returncode=0 if docker_ok else 1,
                    stderr="permission denied while trying to connect\n",
                )
            if fail_on and fail_on in command[1:3]:
                raise ToolError(f"command failed: {command}")
            return mock.Mock(returncode=0, stdout="")

        with (
            mock.patch.object(sandbox, "require_commands"),
            mock.patch.object(sandbox, "run", fake_run),
            mock.patch.object(sandbox, "state", side_effect=list(states)),
            mock.patch.object(sandbox.time, "sleep"),
        ):
            sandbox.cli(argv)
        return calls

    def verbs(self, calls: list[list[str]]) -> list[str]:
        return [" ".join(call[:3]) for call in calls]


class CliTests(CliTestCase):
    def test_no_action_prints_help(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(sandbox.cli([]), 0)
        self.assertIn("usage: tools sandbox", stdout.getvalue())

    def test_an_empty_exec_is_rejected(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            sandbox.cli(["--exec", ""])

    def test_init_creates_the_container_from_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = self.run_cli(["--init", "--workspace", tmp])
        self.assertEqual(self.verbs(calls), ["docker info", "docker container run"])

    def test_init_removes_a_stale_stopped_container_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = self.run_cli(
                ["--init", "--workspace", tmp], states=("stopped", "running")
            )
        self.assertEqual(
            self.verbs(calls),
            ["docker info", "docker container rm", "docker container run"],
        )

    def test_init_is_idempotent_when_already_running(self) -> None:
        calls = self.run_cli(["--init"], states=("running",))
        self.assertEqual(self.verbs(calls), ["docker info"])

    def test_a_missing_workspace_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--init", "--workspace", "/nonexistent/dir"])

    def test_a_sandbox_that_did_not_start_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ToolError):
                self.run_cli(
                    ["--init", "--workspace", tmp], states=("absent", "stopped")
                )

    def test_exec_and_shell_need_a_running_sandbox(self) -> None:
        for flag in (["--exec", "true"], ["--shell"]):
            with self.subTest(flag=flag), self.assertRaises(ToolError):
                self.run_cli(flag, states=("stopped",))

    def test_exec_runs_through_bash_as_the_user(self) -> None:
        calls = self.run_cli(
            ["--exec", "echo hi", "--user", "bob"], states=("running",)
        )
        command = calls[-1]
        self.assertEqual(command[command.index("--user") + 1], "bob")
        self.assertEqual(command[-3:], ["/bin/bash", "-c", "echo hi"])

    def test_cleanup_stops_a_running_container_and_reports_a_failure(self) -> None:
        calls = self.run_cli(["--cleanup"], states=("running",))
        self.assertIn("docker container stop", self.verbs(calls))
        self.assertNotIn("docker container rm", self.verbs(calls))
        with self.assertRaises(ToolError):
            self.run_cli(["--cleanup"], states=("running",), fail_on="stop")

    def test_cleanup_removes_a_stopped_container_without_stopping_it(self) -> None:
        calls = self.run_cli(["--cleanup"], states=("stopped",))
        self.assertNotIn("docker container stop", self.verbs(calls))
        self.assertEqual(self.verbs(calls)[-1], "docker container rm")

    def test_cleanup_of_a_missing_container_only_warns(self) -> None:
        calls = self.run_cli(["--cleanup"], states=("absent",))
        self.assertEqual(self.verbs(calls), ["docker info"])

    def test_docker_trouble_is_explained_not_called_a_stopped_daemon(self) -> None:
        with self.assertRaises(ToolError) as caught:
            self.run_cli(["--cleanup"], docker_ok=False)
        self.assertIn("permission denied", str(caught.exception))

    def test_the_runtime_comes_from_the_environment(self) -> None:
        with mock.patch.dict("os.environ", {"TOOLCHAIN_SANDBOX_RUNTIME": "container"}):
            calls = self.run_cli(["--exec", "true"], states=("running",))
        self.assertEqual(calls[-1][:3], ["container", "machine", "run"])

    def test_an_unknown_runtime_is_rejected(self) -> None:
        with mock.patch.dict("os.environ", {"TOOLCHAIN_SANDBOX_RUNTIME": "podman"}):
            with self.assertRaises(ToolError):
                self.run_cli(["--cleanup"])

    def test_a_stopped_apple_service_says_how_to_start_it(self) -> None:
        with self.assertRaises(ToolError) as caught:
            with (
                mock.patch.object(sandbox, "require_commands"),
                mock.patch.object(
                    sandbox,
                    "run",
                    return_value=mock.Mock(returncode=1, stderr="", stdout=""),
                ),
            ):
                sandbox.cli(["--runtime", "container", "--cleanup"])
        self.assertIn("container system start", str(caught.exception))


class MachineCliTests(CliTestCase):
    def machine_init(self, *states: str) -> list[list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with mock.patch.object(sandbox.Path, "home", return_value=home):
                return self.run_cli(
                    ["--runtime", "container", "--init", "--workspace", tmp],
                    states=states,
                )

    def test_the_apple_runtime_creates_a_machine(self) -> None:
        calls = self.machine_init("absent", "running")
        self.assertEqual(
            [call[:3] for call in calls],
            [["container", "machine", "list"], ["container", "machine", "create"]],
        )

    def test_a_stopped_machine_is_booted_and_keeps_its_disk(self) -> None:
        calls = self.machine_init("stopped", "running")
        self.assertEqual(calls[-1][:3], ["container", "machine", "run"])
        self.assertEqual(calls[-1][-2:], ["--", "true"])
        self.assertNotIn("rm", [call[2] for call in calls])

    def test_a_machine_workspace_must_be_under_the_home_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(sandbox.Path, "home", return_value=Path("/nobody")),
                self.assertRaises(ToolError),
            ):
                self.run_cli(
                    ["--runtime", "container", "--init", "--workspace", tmp],
                    states=("absent",),
                )

    def test_a_machine_takes_no_mount_point(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(
                ["--runtime", "container", "--init", "--container-workspace", "/w"],
                states=("absent",),
            )

    def test_a_mount_point_from_the_environment_is_rejected_too(self) -> None:
        with (
            mock.patch.dict(
                "os.environ", {"TOOLCHAIN_SANDBOX_CONTAINER_WORKSPACE": "/w"}
            ),
            self.assertRaises(ToolError),
        ):
            self.run_cli(["--runtime", "container", "--init"], states=("absent",))

    def test_a_running_machine_rejects_a_workspace_outside_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(sandbox.Path, "home", return_value=Path("/nobody")),
                self.assertRaises(ToolError),
            ):
                self.run_cli(
                    ["--runtime", "container", "--exec", "true", "--workspace", tmp],
                    states=("running",),
                )

    def test_machine_exec_is_quoted_for_the_guest_shell(self) -> None:
        calls = self.run_cli(
            ["--runtime", "container", "--exec", "echo 'a  b'; id"],
            states=("running",),
        )
        command = calls[-1]
        self.assertEqual(
            shlex.split(command[-1]), ["/bin/bash", "-c", "echo 'a  b'; id"]
        )
        self.assertNotIn("--user", command)

    def test_cleanup_removes_a_machine_in_one_call(self) -> None:
        calls = self.run_cli(
            ["--runtime", "container", "--cleanup"], states=("running",)
        )
        self.assertEqual(calls[-1], ["container", "machine", "rm", "sandbox"])


class InspectTests(unittest.TestCase):
    def state(self, runtime: str, stdout: str, code: int = 0, stderr: str = "") -> str:
        result = mock.Mock(returncode=code, stdout=stdout, stderr=stderr)
        with mock.patch.object(sandbox, "run", return_value=result) as run:
            found = sandbox.state(runtime, "s")
        run.assert_called_once()
        return found

    def test_each_runtime_reports_its_state_differently(self) -> None:
        for runtime, stdout, expected in (
            ("docker", '[{"State": {"Running": true}}]', "running"),
            ("docker", '[{"State": {"Running": false}}]', "stopped"),
            ("container", '[{"id": "s", "status": "running"}]', "running"),
            ("container", '[{"id": "s", "status": "stopped"}]', "stopped"),
            ("container", '[{"id": "other", "status": "running"}]', "absent"),
            ("container", "[]", "absent"),
        ):
            with self.subTest(runtime=runtime, stdout=stdout):
                self.assertEqual(self.state(runtime, stdout), expected)

    def test_a_container_that_is_not_found_is_absent(self) -> None:
        stderr = "Error response from daemon: No such container: s"
        self.assertEqual(self.state("docker", "", code=1, stderr=stderr), "absent")

    def test_any_other_inspect_failure_is_an_error(self) -> None:
        for stderr in ("", "permission denied while trying to connect"):
            with self.subTest(stderr=stderr), self.assertRaises(ToolError):
                self.state("docker", "", code=1, stderr=stderr)

    def test_unreadable_output_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            self.state("container", "not json")

    def test_a_failed_machine_listing_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            self.state("container", "", code=1, stderr="apiserver is not running")

    def test_the_apple_hint_follows_the_runtimes_own_message(self) -> None:
        result = mock.Mock(returncode=1, stderr="", stdout="apiserver not running\n")
        with (
            mock.patch.object(sandbox, "require_commands"),
            mock.patch.object(sandbox, "run", return_value=result),
            self.assertRaises(ToolError) as caught,
        ):
            sandbox.require_runtime("container")
        self.assertIn("apiserver not running; run", str(caught.exception))


class MachineCommandTests(unittest.TestCase):
    def test_the_machine_mounts_home_and_takes_no_volumes(self) -> None:
        cmd = sandbox.machine_create_command("s", "img")
        self.assertEqual(cmd[:3], ["container", "machine", "create"])
        self.assertEqual(cmd[cmd.index("--home-mount") + 1], "rw")
        self.assertNotIn("--volume", cmd)

    def test_run_options_come_before_the_command(self) -> None:
        cmd = sandbox.machine_run_command(
            "s", ["zsh", "-l"], user="bob", workdir=Path("/w"), interactive=True
        )
        self.assertEqual(cmd[-2:], ["--", "zsh -l"])
        self.assertEqual(cmd[cmd.index("--user") + 1], "bob")
        self.assertEqual(cmd[cmd.index("--cwd") + 1], "/w")
        self.assertIn("--tty", cmd)


if __name__ == "__main__":
    unittest.main()
