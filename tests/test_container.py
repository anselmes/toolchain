# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import container
from tools.common import ToolError


class ContainerTests(unittest.TestCase):
    def test_image_name(self) -> None:
        self.assertEqual(container.image_name(Path("x/Dockerfile.web")), "web")
        with self.assertRaises(ToolError):
            container.image_name(Path("Dockerfile"))

    def test_select_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Dockerfile.a").write_text("")
            (root / "Dockerfile.b").write_text("")
            self.assertEqual(
                [i.name for i in container.select_images(root, [], [])], ["a", "b"]
            )
            self.assertEqual(
                [i.name for i in container.select_images(root, [], ["b"])], ["b"]
            )
            self.assertEqual(
                [
                    i.name
                    for i in container.select_images(root, [root / "Dockerfile.a"], [])
                ],
                ["a"],
            )
            with self.assertRaises(ToolError):
                container.select_images(root, [], ["missing"])
            with self.assertRaises(ToolError):
                container.select_images(root / "nope", [], [])

    def test_build_command(self) -> None:
        image = container.Image("web", Path("build/image/Dockerfile.web"))
        args = dict(
            repository="r/o",
            tag="1.0",
            platforms=["linux/amd64", "linux/arm64"],
            source="https://s",
            licenses="GPL-3.0",
            rev="abc",
            context=Path(),
        )
        cmd = container.build_command(image, latest=True, push=True, **args)
        self.assertIn("r/o/web:1.0", cmd)
        self.assertIn("r/o/web:latest", cmd)
        self.assertIn("--push", cmd)
        self.assertEqual(cmd[cmd.index("--platform") + 1], "linux/amd64,linux/arm64")
        self.assertIn("index,manifest:org.opencontainers.image.source=https://s", cmd)
        cmd = container.build_command(image, latest=False, push=False, **args)
        self.assertNotIn("--push", cmd)
        self.assertNotIn("r/o/web:latest", cmd)

    def test_default_source_normalizes_remotes(self) -> None:
        for remote, expected in [
            ("git@github.com:o/r.git\n", "https://github.com/o/r"),
            ("https://github.com/o/r.git\n", "https://github.com/o/r"),
        ]:
            with mock.patch(
                "tools.container.run",
                return_value=mock.Mock(stdout=remote, returncode=0),
            ):
                self.assertEqual(container.default_source(), expected)
        with mock.patch(
            "tools.container.run", return_value=mock.Mock(stdout="", returncode=1)
        ):
            self.assertEqual(container.default_source(), "")

    def test_local_build_needs_no_repository(self) -> None:
        image = container.Image("web", Path("Dockerfile.web"))
        cmd = container.build_command(
            image, "", "dev", ["linux/arm64"], "", "GPL-3.0", "", Path(), True, False
        )
        self.assertIn("web:dev", cmd)
        self.assertFalse(any("image.source" in part for part in cmd))

    def test_image_digest(self) -> None:
        with mock.patch(
            "tools.container.run", return_value=mock.Mock(stdout="sha256:abc\n")
        ):
            self.assertEqual(container.image_digest("r/o/web:1"), "sha256:abc")
        with mock.patch("tools.container.run", return_value=mock.Mock(stdout="")):
            with self.assertRaises(ToolError):
                container.image_digest("r/o/web:1")


if __name__ == "__main__":
    unittest.main()
