# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import flash_esp
from tools.common import ToolError


class ProjectNameTests(unittest.TestCase):
    def name(self, text: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "CMakeLists.txt")
            path.write_text(text, encoding="utf-8")
            return flash_esp.project_name(path)

    def test_forms_of_project(self) -> None:
        self.assertEqual(self.name("project(foo)"), "foo")
        self.assertEqual(self.name("project( foo LANGUAGES C)"), "foo")
        self.assertEqual(
            self.name("cmake_minimum_required(VERSION 3.16)\nproject(Bar)\n"), "Bar"
        )

    def test_a_commented_example_is_not_the_project(self) -> None:
        text = "# project(fake)\n  PROJECT ( real LANGUAGES C )\n"
        self.assertEqual(self.name(text), "real")

    def test_a_bracket_comment_is_not_the_project(self) -> None:
        text = "#[[ project(fake) ]]\n#[==[\nproject(other)\n]==]\nproject(real)\n"
        self.assertEqual(self.name(text), "real")

    def test_a_quoted_name_loses_its_quotes(self) -> None:
        self.assertEqual(self.name('project("app" LANGUAGES C)'), "app")

    def test_a_name_with_a_path_is_not_a_project_name(self) -> None:
        with self.assertRaises(ToolError):
            self.name("project(../../other)")

    def test_no_project_call(self) -> None:
        with self.assertRaises(ToolError):
            self.name("add_executable(x x.c)")


class FlashCommandTests(unittest.TestCase):
    def test_every_offset_is_paired_with_its_image_in_order(self) -> None:
        cmd = flash_esp.flash_command(
            "esptool", "/dev/x", "app", {**flash_esp.DEFAULTS}
        )
        pairs = list(zip(cmd[-6::2], cmd[-5::2], strict=True))
        self.assertEqual(
            pairs,
            [
                ("0x0", "build/bootloader/bootloader.bin"),
                ("0x8000", "build/partition_table/partition-table.bin"),
                ("0x10000", "build/app.bin"),
            ],
        )
        self.assertIn("esp32c6", cmd)

    def test_the_command_uses_the_hyphenated_esptool_spelling(self) -> None:
        cmd = flash_esp.flash_command(
            "esptool", "/dev/x", "app", {**flash_esp.DEFAULTS}
        )
        for word in ("write-flash", "--flash-mode", "--flash-size", "--flash-freq"):
            self.assertIn(word, cmd)
        self.assertNotIn("write_flash", cmd)
        self.assertEqual(cmd[cmd.index("--after") + 1], "hard-reset")
        self.assertEqual(cmd[cmd.index("--before") + 1], "default-reset")


class CliTests(unittest.TestCase):
    def project(self, tmp: str, built: bool) -> Path:
        root = Path(tmp)
        (root / "CMakeLists.txt").write_text("project(app)", encoding="utf-8")
        if built:
            for image in (
                "build/bootloader/bootloader.bin",
                "build/partition_table/partition-table.bin",
                "build/app.bin",
            ):
                (root / image).parent.mkdir(parents=True, exist_ok=True)
                (root / image).touch()
        return root

    def test_flashes_from_the_project_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.project(tmp, built=True)
            with (
                mock.patch.object(
                    flash_esp.shutil, "which", return_value="/bin/esptool"
                ),
                mock.patch.object(flash_esp, "run") as run,
                self.assertLogs("toolchain.flash-esp"),
            ):
                flash_esp.cli([str(root), "/dev/x", "--chip", "esp32s3"])
        self.assertEqual(run.call_args.kwargs["cwd"], root)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--chip") + 1], "esp32s3")

    def test_a_missing_build_is_reported_before_esptool_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.project(tmp, built=False)
            with (
                mock.patch.object(
                    flash_esp.shutil, "which", return_value="/bin/esptool"
                ),
                mock.patch.object(flash_esp, "run") as run,
                self.assertRaises(ToolError) as caught,
            ):
                flash_esp.cli([str(root), "/dev/x"])
        self.assertIn("build/app.bin", str(caught.exception))
        run.assert_not_called()

    def test_missing_project_or_esptool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ToolError):
                flash_esp.cli([tmp, "/dev/x"])
            root = self.project(tmp, built=True)
            with (
                mock.patch.object(flash_esp.shutil, "which", return_value=None),
                self.assertRaises(ToolError),
            ):
                flash_esp.cli([str(root), "/dev/x"])


if __name__ == "__main__":
    unittest.main()
