# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import logging
import shutil
import subprocess  # nosec B404
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import genca
from tools.common import ToolError


class CheckPairTests(unittest.TestCase):
    def test_matching_and_mismatching_keys(self) -> None:
        with mock.patch.object(genca, "public_key", side_effect=["PUB", "PUB"]):
            with self.assertLogs("toolchain.genca", logging.INFO):
                genca.check_pair(Path("c.pem"), Path("k.pem"))
        with mock.patch.object(genca, "public_key", side_effect=["PUB", "OTHER"]):
            with self.assertRaises(ToolError) as caught:
                genca.check_pair(Path("c.pem"), Path("k.pem"))
        self.assertIn("does not match", str(caught.exception))

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_rsa_and_ecdsa_keys_are_both_comparable(self) -> None:
        def openssl(*args: str) -> None:
            argv = ["openssl", *args]
            subprocess.run(argv, check=True, capture_output=True)  # nosec B603 B607

        with tempfile.TemporaryDirectory() as tmp:
            for name, key_args in (
                (
                    "rsa",
                    [
                        "genpkey",
                        "-algorithm",
                        "RSA",
                        "-pkeyopt",
                        "rsa_keygen_bits:2048",
                    ],
                ),
                (
                    "ec",
                    [
                        "genpkey",
                        "-algorithm",
                        "EC",
                        "-pkeyopt",
                        "ec_paramgen_curve:P-256",
                    ],
                ),
            ):
                key, cert = Path(tmp, f"{name}.key"), Path(tmp, f"{name}.pem")
                openssl(*key_args, "-out", str(key))
                openssl(
                    "req",
                    "-new",
                    "-x509",
                    "-key",
                    str(key),
                    "-subj",
                    "/CN=t",
                    "-days",
                    "1",
                    "-out",
                    str(cert),
                )
                with (
                    self.subTest(kind=name),
                    self.assertLogs("toolchain.genca", logging.INFO),
                ):
                    genca.check_pair(cert, key)
            other = Path(tmp, "other.key")
            openssl(
                "genpkey",
                "-algorithm",
                "EC",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-out",
                str(other),
            )
            with self.assertRaises(ToolError):
                genca.check_pair(Path(tmp, "ec.pem"), other)


class GenerateTests(unittest.TestCase):
    def test_inputs_come_from_the_config_dir_and_outputs_go_to_the_output_dir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config, output = Path(tmp, "config"), Path(tmp, "pki")
            config.mkdir()
            output.mkdir()
            calls: list[tuple[list[str], object]] = []

            def fake_run(command: list, **kwargs: object) -> mock.Mock:
                calls.append(([str(part) for part in command], kwargs.get("cwd")))
                return mock.Mock(stdout="{}")

            with (
                mock.patch.object(genca, "run", fake_run),
                mock.patch.object(genca, "check_pair") as check,
                self.assertLogs("toolchain.genca", logging.INFO),
            ):
                genca.generate(config, output, "ca", "inter", "cfssl.json", "profile")
        self.assertTrue(all(cwd == output.resolve() for _, cwd in calls))
        root = calls[0][0]
        self.assertEqual(root[:3], ["cfssl", "gencert", "-initca"])
        self.assertEqual(root[3], str(config.resolve() / "ca.json"))
        sign = next(command for command, _ in calls if command[1] == "sign")
        self.assertEqual(
            sign[sign.index("-config") + 1], str(config.resolve() / "cfssl.json")
        )
        self.assertLess(sign.index("-ca"), sign.index("-profile"))
        self.assertEqual(check.call_count, 2)


class PlainNameTests(unittest.TestCase):
    def test_names_that_leave_their_directory_are_rejected(self) -> None:
        for bad in ("../../outside", "a/b", "/abs", "..", ".", "", "a\\b"):
            with self.subTest(name=bad), self.assertRaises(ToolError):
                genca.plain_name(bad, "the CA name")
        self.assertEqual(genca.plain_name("intermediate-ca", "x"), "intermediate-ca")

    def test_the_root_and_intermediate_need_different_names(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(genca, "run") as run,
        ):
            with self.assertRaises(ToolError):
                genca.generate(Path(tmp), Path(tmp), "ca", "ca", "c.json", "profile")
            run.assert_not_called()

    def test_generate_checks_every_name_before_running_anything(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(genca, "run") as run,
        ):
            for args in (
                ("../ca", "i", "c.json"),
                ("ca", "../i", "c.json"),
                ("ca", "i", "../c.json"),
            ):
                with self.subTest(args=args), self.assertRaises(ToolError):
                    genca.generate(Path(tmp), Path(tmp), *args, "profile")
            run.assert_not_called()


class CliTests(unittest.TestCase):
    def test_missing_config_directory(self) -> None:
        with mock.patch.object(genca, "require_commands"):
            with self.assertRaises(ToolError):
                genca.cli(["--config-dir", "/nonexistent/dir"])

    def test_output_directory_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "a", "b")
            with (
                mock.patch.object(genca, "require_commands"),
                mock.patch.object(genca, "generate") as generate,
            ):
                genca.cli(["--config-dir", tmp, "--output-dir", str(out)])
            self.assertTrue(out.is_dir())
            self.assertEqual(generate.call_args.args[1], out)


if __name__ == "__main__":
    unittest.main()
