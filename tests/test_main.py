# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Tests for the unified `tools` command."""

import contextlib
import io
import unittest
from unittest import mock

from tools import __main__ as cli


def invoke(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as error:  # argparse exits after --help
            code = int(error.code or 0)
    return code, out.getvalue(), err.getvalue()


class DispatchTests(unittest.TestCase):
    def test_every_command_prints_its_own_help(self) -> None:
        for name in cli.COMMANDS:
            with self.subTest(command=name):
                code, out, _ = invoke(name, "--help")
                self.assertEqual(code, 0)
                self.assertIn(f"usage: tools {name}", out)

    def test_remaining_arguments_pass_through_untouched(self) -> None:
        with mock.patch("tools.qemu.main", return_value=7) as main:
            code, _, _ = invoke("qemu", "disk.img", "--", "--version", "-h")
        self.assertEqual(code, 7)
        main.assert_called_once_with(["disk.img", "--", "--version", "-h"])


class UsageTests(unittest.TestCase):
    def test_help_lists_every_command(self) -> None:
        code, out, _ = invoke("--help")
        self.assertEqual(code, 0)
        for name in cli.COMMANDS:
            self.assertIn(name, out)

    def test_no_command_exits_2(self) -> None:
        code, out, err = invoke()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("usage: tools", err)

    def test_unknown_commands_are_named(self) -> None:
        for name in ("nope", "flash-esp", "chatgpt-export-parser", "git-resign-stack"):
            with self.subTest(command=name):
                code, _, err = invoke(name)
                self.assertEqual(code, 2)
                self.assertIn(f"unknown command: {name}", err)

    def test_version(self) -> None:
        with mock.patch.dict("os.environ", {"VERSION": "9.9.9"}):
            self.assertEqual(invoke("--version")[:2], (0, "9.9.9\n"))


if __name__ == "__main__":
    unittest.main()
