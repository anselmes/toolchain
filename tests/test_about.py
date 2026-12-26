# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Tests for runtime version resolution."""

import subprocess  # nosec B404
import tempfile
import unittest
from importlib import metadata
from pathlib import Path
from unittest import mock

from tools import __about__ as about


class VersionTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.patch("tools.__about__._ROOT", self.root)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        about.os.environ.pop("VERSION", None)
        self.run = self.patch("tools.__about__.subprocess.run")
        self.run.return_value = mock.Mock(stdout="v1.2.3-4-gabc\n")
        self.installed = self.patch("tools.__about__.metadata.version")
        self.installed.return_value = "1.2.0"

    def patch(self, target: str, *args: object) -> mock.MagicMock:
        patcher = mock.patch(target, *args)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_environment_wins(self) -> None:
        about.os.environ["VERSION"] = "7.0.0"
        (self.root / ".git").mkdir()
        self.assertEqual(about.get_version(), "7.0.0")

    def test_checkout_uses_git(self) -> None:
        (self.root / ".git").mkdir()
        self.assertEqual(about.get_version(), "v1.2.3-4-gabc")

    def test_installed_copy_never_asks_git(self) -> None:
        self.assertEqual(about.get_version(), "1.2.0")
        self.run.assert_not_called()

    def test_git_failure_falls_back_to_metadata(self) -> None:
        (self.root / ".git").mkdir()
        self.run.side_effect = subprocess.CalledProcessError(128, "git")
        self.assertEqual(about.get_version(), "1.2.0")

    def test_dev_when_nothing_is_known(self) -> None:
        self.installed.side_effect = metadata.PackageNotFoundError
        self.assertEqual(about.get_version(), "dev")


if __name__ == "__main__":
    unittest.main()
