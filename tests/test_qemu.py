# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import contextlib
import io
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import qemu
from tools.common import ToolError


class QemuTests(unittest.TestCase):
    def test_default_accel(self) -> None:
        self.assertEqual(
            qemu.default_accel("arm64", "macos", "arm64", supported=True), "hvf"
        )
        self.assertEqual(
            qemu.default_accel("arm64", "macos", "arm64", supported=False), "tcg"
        )
        self.assertEqual(qemu.default_accel("x86_64", "linux", "x86_64"), "kvm")
        self.assertEqual(qemu.default_accel("x86_64", "linux", "arm64"), "tcg")

    def test_network_args(self) -> None:
        self.assertIn("user,id=net0", qemu.network_args([]))
        self.assertIn("vmnet-shared,id=net0", qemu.network_args(["shared"]))

    def test_unknown_network_is_an_error_not_a_silent_user_nic(self) -> None:
        with self.assertRaises(ToolError):
            qemu.network_args(["shared", "bogus"])

    def test_a_bridge_interface_cannot_inject_netdev_options(self) -> None:
        for bad in ("en0,helper=x", "en0 -device y", "-x"):
            with self.subTest(bridge_if=bad), self.assertRaises(ToolError):
                qemu.network_args(["bridge"], bad)

    def test_a_comma_in_a_path_is_escaped_for_qemu(self) -> None:
        self.assertEqual(qemu.qemu_escape("/tmp/a,b.img"), "/tmp/a,,b.img")
        args = qemu.common_args(
            "aarch64", 512, Path("/tmp/a,b.img"), [], None, "vm-uuid"
        )
        self.assertIn("id=hd0,if=none,format=raw,file=/tmp/a,,b.img", args)

    def test_bridge_needs_a_host_interface(self) -> None:
        with self.assertRaises(ToolError):
            qemu.network_args(["bridge"])
        self.assertIn(
            "vmnet-bridged,ifname=en0,id=net0", qemu.network_args(["bridge"], "en0")
        )

    def test_build_command(self) -> None:
        shared = qemu.common_args("x86_64", 1024, Path("d.img"), [], Path("/tpm"), "u")
        self.assertIn("tpm-tis,tpmdev=tpm0", shared)
        cmd = qemu.build_command(
            "x86_64", Path("b.rom"), "max", "tcg", shared, ["-vnc", ":1"]
        )
        self.assertEqual(cmd[:3], ["qemu-system-x86_64", "-M", "q35,accel=tcg"])
        self.assertEqual(cmd[-2:], ["-vnc", ":1"])
        arm = qemu.common_args("arm64", 512, None, [], None, "u")
        self.assertNotIn("-tpmdev", arm)
        rv = qemu.build_command(
            "riscv64", Path("spl"), "max", "tcg", [], [], Path("u.itb")
        )
        self.assertIn("loader,addr=0x80200000,file=u.itb", rv)

    def test_failing_accel_probe_means_unsupported(self) -> None:
        failed = mock.Mock(returncode=1, stdout="hvf\n", stderr="boom")
        with (
            mock.patch.object(qemu.shutil, "which", return_value="/bin/q"),
            mock.patch.object(qemu, "run", return_value=failed),
            self.assertLogs("toolchain.qemu", logging.WARNING),
        ):
            self.assertFalse(qemu.accel_supported("q", "hvf"))


class QemuFirmwareTests(unittest.TestCase):
    def test_explicit_none_and_path(self) -> None:
        self.assertEqual(
            qemu.resolve_bios("arm64", "q", "none", Path("u")), (None, None)
        )
        self.assertEqual(
            qemu.resolve_bios("arm64", "q", "b.fd", Path("u")), (Path("b.fd"), None)
        )

    def test_uboot_wins_then_firmware_then_builtin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            uboot = Path(tmp)
            (uboot / "u-boot.bin").write_text("", encoding="utf-8")
            self.assertEqual(
                qemu.resolve_bios("arm64", "q", None, uboot)[0], uboot / "u-boot.bin"
            )
            (uboot / "u-boot.bin").unlink()
            with mock.patch("tools.qemu.find_firmware", return_value=Path("edk2.fd")):
                self.assertEqual(
                    qemu.resolve_bios("arm64", "q", None, uboot),
                    (Path("edk2.fd"), None),
                )
            with mock.patch("tools.qemu.find_firmware", return_value=None):
                self.assertEqual(
                    qemu.resolve_bios("x86_64", "q", None, uboot), (None, None)
                )

    def test_arm64_without_any_firmware_warns_loudly(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("tools.qemu.find_firmware", return_value=None),
            self.assertLogs("toolchain.qemu", logging.WARNING) as logs,
        ):
            self.assertEqual(
                qemu.resolve_bios("arm64", "q", None, Path(tmp)), (None, None)
            )
        self.assertIn("will not boot", logs.output[0])

    def test_incomplete_riscv_uboot_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "u-boot-spl.bin").write_text("", encoding="utf-8")
            with (
                mock.patch("tools.qemu.find_firmware", return_value=None),
                self.assertLogs("toolchain.qemu", logging.WARNING) as logs,
            ):
                qemu.resolve_bios("riscv64", "q", None, Path(tmp))
        self.assertIn("incomplete", logs.output[0])

    def test_no_bios_flag_when_none(self) -> None:
        cmd = qemu.build_command("x86_64", None, "max", "tcg", [], [])
        self.assertNotIn("-bios", cmd)

    def test_ppi_dropped_for_hvf(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], Path("/t"), "u", tpm_ppi=False)
        self.assertIn("tpm-tis-device,tpmdev=tpm0,ppi=false", args)
        args = qemu.common_args("arm64", 512, None, [], Path("/t"), "u")
        self.assertIn("tpm-tis-device,tpmdev=tpm0", args)


class QemuNographicTests(unittest.TestCase):
    def test_graphics_by_default(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], None, "u")
        self.assertIn("virtio-gpu-pci", args)
        self.assertEqual(args[2:4], ["-serial", "mon:stdio"])
        self.assertNotIn("-nographic", args)

    def test_nographic_drops_the_gpu_and_the_explicit_serial(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], None, "u", nographic=True)
        self.assertIn("-nographic", args)
        self.assertNotIn("virtio-gpu-pci", args)
        self.assertNotIn("-serial", args)

    def test_flag_is_parsed(self) -> None:
        self.assertTrue(qemu.parse_args(["--nographic"])[0].nographic)
        # None, not False, so the settings layers can tell "unset" from "off".
        self.assertIsNone(qemu.parse_args([])[0].nographic)


class QemuArgsTests(unittest.TestCase):
    def test_passthrough_after_double_dash(self) -> None:
        args, extra = qemu.parse_args(["d.img", "--arm64", "--", "-vnc", ":1"])
        self.assertEqual(
            (str(args.disk), args.arch, extra), ("d.img", "arm64", ["-vnc", ":1"])
        )
        self.assertFalse(args.verbose)

    def test_single_dash_flags_are_not_ours(self) -> None:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            qemu.parse_args(["-vnc", ":1"])


class QemuCliTests(unittest.TestCase):
    """Run ``cli`` with the host, the TPM and QEMU itself replaced."""

    def launch(
        self,
        argv: list[str],
        accel_ok: bool = True,
        returncode: int = 0,
        env: dict[str, str] | None = None,
    ) -> tuple[int, list[str], mock.Mock]:
        tpm = mock.Mock()
        tpm.start.return_value = Path("/tpm")
        with (
            mock.patch.dict(os.environ, env or {}),
            mock.patch.object(qemu, "host_arch", return_value="arm64"),
            mock.patch.object(qemu, "host_os", return_value="macos"),
            mock.patch.object(qemu, "accel_supported", return_value=accel_ok),
            mock.patch.object(qemu, "require_commands"),
            mock.patch.object(qemu, "find_firmware", return_value=None),
            mock.patch.object(qemu, "Tpm", return_value=tpm),
            mock.patch.object(
                qemu.subprocess, "run", return_value=mock.Mock(returncode=returncode)
            ) as launched,
            self.assertLogs("toolchain.qemu", logging.DEBUG),
        ):
            code = qemu.cli(argv)
        return code, launched.call_args.args[0], tpm

    def test_hvf_uses_the_host_cpu_and_drops_the_tpm_ppi(self) -> None:
        _, command, _ = self.launch([])
        self.assertEqual(command[command.index("-cpu") + 1], "host")
        self.assertIn("tpm-tis-device,tpmdev=tpm0,ppi=false", command)

    def test_tcg_fallback_must_not_ask_for_the_host_cpu(self) -> None:
        _, command, _ = self.launch([], accel_ok=False)
        self.assertEqual(command[command.index("-cpu") + 1], "max")

    def test_nographic_from_flag_env_and_config(self) -> None:
        self.assertIn("-nographic", self.launch(["--nographic"])[1])
        self.assertIn(
            "-nographic", self.launch([], env={"TOOLCHAIN_QEMU_NOGRAPHIC": "1"})[1]
        )
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "q.json")
            config.write_text('{"nographic": true}', encoding="utf-8")
            self.assertIn("-nographic", self.launch(["--config", str(config)])[1])
        self.assertNotIn("-nographic", self.launch([])[1])

    def test_no_tpm_never_starts_swtpm(self) -> None:
        _, command, tpm = self.launch(["--no-tpm"])
        tpm.start.assert_not_called()
        self.assertNotIn("-tpmdev", command)

    def test_tpm_is_stopped_even_when_qemu_fails(self) -> None:
        tpm = mock.Mock()
        tpm.start.return_value = Path("/tpm")
        with (
            mock.patch.object(qemu, "host_arch", return_value="arm64"),
            mock.patch.object(qemu, "host_os", return_value="macos"),
            mock.patch.object(qemu, "accel_supported", return_value=True),
            mock.patch.object(qemu, "require_commands"),
            mock.patch.object(qemu, "find_firmware", return_value=None),
            mock.patch.object(qemu, "Tpm", return_value=tpm),
            mock.patch.object(qemu.subprocess, "run", side_effect=OSError("boom")),
            self.assertLogs("toolchain.qemu", logging.DEBUG),
            self.assertRaises(OSError),
        ):
            qemu.cli([])
        tpm.stop.assert_called_once()

    def test_a_signal_death_is_reported_as_a_shell_would(self) -> None:
        code, _, _ = self.launch([], returncode=-9)
        self.assertEqual(code, 137)

    def test_a_bad_network_from_the_environment_stops_before_launch(self) -> None:
        with self.assertRaises(ToolError):
            self.launch([], env={"TOOLCHAIN_QEMU_NET": "bogus"})


class TpmTests(unittest.TestCase):
    def test_stop_before_start_and_twice_is_harmless(self) -> None:
        tpm = qemu.Tpm()
        tpm.stop()
        tpm.stop()

    def test_stop_removes_the_state_and_ignores_a_gone_process(self) -> None:
        tpm = qemu.Tpm()
        tpm.directory = Path(tempfile.mkdtemp())
        tpm.pid_file = tpm.directory / "swtpm.pid"
        tpm.pid_file.write_text("999999999", encoding="utf-8")
        directory = tpm.directory
        with (
            mock.patch.object(qemu, "is_swtpm", return_value=True),
            mock.patch.object(qemu.os, "kill", side_effect=ProcessLookupError),
        ):
            tpm.stop()
        self.assertFalse(directory.exists())

    def test_a_recycled_pid_is_not_signalled(self) -> None:
        tpm = qemu.Tpm()
        tpm.directory = Path(tempfile.mkdtemp())
        tpm.pid_file = tpm.directory / "swtpm.pid"
        tpm.pid_file.write_text("4242", encoding="utf-8")
        with (
            mock.patch.object(qemu, "is_swtpm", return_value=False),
            mock.patch.object(qemu.os, "kill") as kill,
        ):
            tpm.stop()
        kill.assert_not_called()

    def test_the_process_name_decides_whether_a_pid_is_swtpm(self) -> None:
        for name, expected in (
            ("swtpm\n", True),
            ("/opt/homebrew/bin/swtpm\n", True),
            ("swtpm-helper\n", False),
            ("/usr/bin/not-swtpm\n", False),
            ("zsh\n", False),
            ("", False),
        ):
            with self.subTest(name=name):
                with mock.patch.object(
                    qemu, "run", return_value=mock.Mock(stdout=name)
                ):
                    self.assertEqual(qemu.is_swtpm(1), expected)

    def test_a_garbage_pid_is_logged_not_executed(self) -> None:
        tpm = qemu.Tpm()
        tpm.directory = Path(tempfile.mkdtemp())
        tpm.pid_file = tpm.directory / "swtpm.pid"
        tpm.pid_file.write_text("not-a-pid", encoding="utf-8")
        with self.assertLogs("toolchain.qemu", logging.WARNING):
            tpm.stop()


if __name__ == "__main__":
    unittest.main()
