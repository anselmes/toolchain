# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import logging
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
            (root / "Dockerfile.a").write_text("", encoding="utf-8")
            (root / "Dockerfile.b").write_text("", encoding="utf-8")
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

    def test_discovery_ignores_directories_named_like_a_dockerfile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Dockerfile.a").write_text("")
            (root / "Dockerfile.stray").mkdir()
            self.assertEqual(
                [i.name for i in container.select_images(root, [], [])], ["a"]
            )
            (root / "Dockerfile.a").unlink()
            with self.assertRaises(ToolError):
                container.select_images(root, [], [])

    def test_build_command(self) -> None:
        image = container.Image("web", Path("build/image/Dockerfile.web"))
        args = (
            "r/o",
            "1.0",
            ["linux/amd64", "linux/arm64"],
            "https://s",
            "GPL-3.0",
            "abc",
            Path(),
        )
        cmd = container.build_command(image, *args, latest=True, push=True)
        self.assertIn("r/o/web:1.0", cmd)
        self.assertIn("r/o/web:latest", cmd)
        self.assertIn("--push", cmd)
        self.assertEqual(cmd[cmd.index("--platform") + 1], "linux/amd64,linux/arm64")
        self.assertIn("index,manifest:org.opencontainers.image.source=https://s", cmd)
        cmd = container.build_command(image, *args, latest=False, push=False)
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

    def test_pushed_digest_reads_the_build_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            good = Path(scratch, "web.json")
            good.write_text('{"containerimage.digest": "sha256:abc"}', encoding="utf-8")
            self.assertEqual(container.pushed_digest(good), "sha256:abc")
            empty = Path(scratch, "empty.json")
            empty.write_text("{}", encoding="utf-8")
            for bad in (empty, Path(scratch, "missing.json")):
                with self.subTest(bad=bad.name), self.assertRaises(ToolError):
                    container.pushed_digest(bad)

    def test_push_asks_buildx_for_the_digest(self) -> None:
        image = container.Image("web", Path("Dockerfile.web"))
        args = ("r/o", "1", ["linux/arm64"], "", "GPL-3.0", "", Path(), True)
        cmd = container.build_command(image, *args, True, Path("m.json"))
        self.assertEqual(cmd[cmd.index("--metadata-file") + 1], "m.json")
        self.assertNotIn(
            "--metadata-file",
            container.build_command(image, *args, False, Path("m.json")),
        )

    def test_remote_credentials_are_not_published(self) -> None:
        with mock.patch(
            "tools.container.run",
            return_value=mock.Mock(
                stdout="https://user:token@git.example.com:8443/o/r.git\n", returncode=0
            ),
        ):
            self.assertEqual(
                container.default_source(), "https://git.example.com:8443/o/r"
            )

    def test_any_source_is_made_credential_free_and_https(self) -> None:
        for given, expected in [
            ("https://u:tok@h.example/o/r.git", "https://h.example/o/r"),
            ("ssh://git@h.example:2222/o/r.git", "https://h.example/o/r"),
            ("git@h.example:o/r.git", "https://h.example/o/r"),
            ("http://h.example:8080/o/r", "https://h.example:8080/o/r"),
            ("ssh://git@[::1]/o/r", "https://[::1]/o/r"),
            ("https://h.example/o/r?token=x#f", "https://h.example/o/r"),
            ("git@h.example:o/r", "https://h.example/o/r"),
            ("git@h.example:o/r?token=x#frag", "https://h.example/o/r"),
        ]:
            with self.subTest(given=given):
                self.assertEqual(container.sanitize_source(given), expected)

    def test_an_unusable_origin_only_drops_the_default_label(self) -> None:
        with mock.patch(
            "tools.container.run",
            return_value=mock.Mock(stdout="/srv/git/r.git\n", returncode=0),
        ):
            with self.assertLogs("toolchain.container", logging.WARNING):
                self.assertEqual(container.default_source(), "")

    def test_a_value_that_is_not_a_remote_is_rejected_not_published(self) -> None:
        for bad in (
            "https://tok@/o/r.git",
            "https://h:abc/x",
            "/srv/git/r.git",
            "",
            "h:8080/o/r",
        ):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                container.sanitize_source(bad)

    def test_git_failure_blocks_a_push_but_only_warns_locally(self) -> None:
        failed = mock.Mock(
            stdout="", stderr="fatal: not a git repository", returncode=128
        )
        with mock.patch("tools.container.run", return_value=failed):
            with self.assertRaises(ToolError) as ctx:
                container.default_tag(required=True)
            self.assertIn("not a git repository", str(ctx.exception))
            with self.assertLogs("toolchain.container", "WARNING"):
                self.assertEqual(container.default_tag(), "main")
            self.assertEqual(container.revision(), "")
            with self.assertRaises(ToolError):
                container.revision(required=True)


class GitMissingTests(unittest.TestCase):
    def test_a_local_build_survives_a_missing_git(self) -> None:
        with mock.patch.object(
            container, "run", side_effect=container.ToolError("command not found: git")
        ):
            self.assertEqual(container.default_source(), "")
            self.assertEqual(container.default_tag(), "main")
            self.assertEqual(container.revision(), "")

    def test_a_push_still_requires_git(self) -> None:
        with mock.patch.object(
            container, "run", side_effect=container.ToolError("command not found: git")
        ):
            with self.assertRaises(container.ToolError):
                container.default_tag(required=True)


class CliTests(unittest.TestCase):
    def run_cli(self, argv: list[str], run: mock.Mock) -> int:
        with tempfile.TemporaryDirectory() as scratch:
            Path(scratch, "Dockerfile.web").touch()
            with (
                mock.patch.object(container, "require_commands"),
                mock.patch.object(container, "run", run),
                mock.patch.object(container, "default_source", return_value=""),
                mock.patch.object(container, "revision", return_value="abc"),
                mock.patch.object(container, "pushed_digest", return_value="sha256:dd"),
            ):
                return container.cli(
                    ["--dockerfile-dir", scratch, "--tag", "1.0.0", *argv]
                )

    def test_upload_without_repository_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--upload"], mock.Mock())

    def test_local_build_never_signs(self) -> None:
        run = mock.Mock()
        self.run_cli([], run)
        self.assertEqual(len(run.call_args_list), 1)
        self.assertNotIn("--push", run.call_args_list[0].args[0])

    def test_push_then_sign_the_recorded_digest(self) -> None:
        run = mock.Mock()
        self.run_cli(["--upload", "--repository", "r/o"], run)
        build, sign = (call.args[0] for call in run.call_args_list)
        self.assertIn("--push", build)
        self.assertIn("--metadata-file", build)
        self.assertEqual(sign, ["cosign", "sign", "--yes", "r/o/web@sha256:dd"])

    def test_an_explicit_source_never_publishes_credentials(self) -> None:
        run = mock.Mock()
        self.run_cli(["--source", "https://user:token@h.example/o/r.git"], run)
        label = "org.opencontainers.image.source=https://h.example/o/r"
        self.assertIn(label, run.call_args_list[0].args[0])
        self.assertNotIn("token", " ".join(run.call_args_list[0].args[0]))

    def test_an_explicit_empty_source_is_rejected(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--source", ""], mock.Mock())

    def test_the_context_comes_from_the_environment(self) -> None:
        run = mock.Mock()
        with mock.patch.dict("os.environ", {"TOOLCHAIN_CONTAINER_CONTEXT": "/ctx"}):
            self.run_cli([], run)
        self.assertEqual(run.call_args_list[0].args[0][-1], "/ctx")

    def test_no_sign_skips_cosign(self) -> None:
        run = mock.Mock()
        self.run_cli(["--upload", "--repository", "r/o", "--no-sign"], run)
        self.assertEqual(len(run.call_args_list), 1)


if __name__ == "__main__":
    unittest.main()
