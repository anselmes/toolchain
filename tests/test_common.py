# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.common import (
    Settings,
    ToolError,
    check_interface_name,
    entrypoint,
    load_config,
    require_commands,
    run,
    to_bool,
    to_list,
)


class SettingsTests(unittest.TestCase):
    def test_precedence_flag_env_config_default(self) -> None:
        s = Settings("demo", {"key": "config"}, {"TOOLCHAIN_DEMO_KEY": "env"})
        self.assertEqual(s.get("key", "flag", default="d"), "flag")
        self.assertEqual(s.get("key", default="d"), "env")
        self.assertEqual(
            Settings("demo", {"key": "config"}, {}).get("key", default="d"), "config"
        )
        self.assertEqual(Settings("demo", {}, {}).get("key", default="d"), "d")

    def test_required_value_missing(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            Settings("demo", {}, {}).get("registry")
        self.assertIn("TOOLCHAIN_DEMO_REGISTRY", str(ctx.exception))

    def test_cast(self) -> None:
        self.assertEqual(
            Settings("d", {}, {"TOOLCHAIN_D_N": "3"}).get("n", cast=int), 3
        )
        self.assertEqual(to_list("a, b,,c"), ["a", "b", "c"])
        self.assertTrue(to_bool("Yes"))
        with self.assertRaises(ToolError):
            to_bool("maybe")

    def test_load_config(self) -> None:
        self.assertEqual(load_config(None), {})
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp, "c.json")
            good.write_text(json.dumps({"a": 1}), encoding="utf-8")
            self.assertEqual(load_config(good), {"a": 1})
            bad = Path(tmp, "c.yaml")
            bad.write_text("a: 1\n", encoding="utf-8")
            with self.assertRaises(ToolError):
                load_config(bad)
            with self.assertRaises(ToolError):
                load_config(Path(tmp, "missing.json"))


class LoadConfigErrorTests(unittest.TestCase):
    def test_invalid_utf8_is_a_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "c.json")
            path.write_bytes(b"\xff\xfe\x00{")
            with self.assertRaises(ToolError):
                load_config(path)


class SettingsEdgeTests(unittest.TestCase):
    def test_false_flag_beats_env(self) -> None:
        s = Settings("d", {}, {"TOOLCHAIN_D_ON": "true"})
        self.assertIs(s.get("on", False, default=True, cast=to_bool), False)

    def test_hyphenated_tool_name_in_env_var(self) -> None:
        self.assertEqual(
            Settings("flash-esp", {}, {}).env_name("port"), "TOOLCHAIN_FLASH_ESP_PORT"
        )

    def test_empty_env_and_null_config_fall_through(self) -> None:
        s = Settings("d", {"k": None}, {"TOOLCHAIN_D_K": ""})
        self.assertEqual(s.get("k", default="fallback"), "fallback")

    def test_bad_cast_names_the_source(self) -> None:
        with self.assertRaises(ToolError) as env:
            Settings("d", {}, {"TOOLCHAIN_D_N": "abc"}).get("n", cast=int)
        self.assertIn("TOOLCHAIN_D_N", str(env.exception))
        with self.assertRaises(ToolError) as cfg:
            Settings("d", {"n": [1]}, {}).get("n", cast=int)
        self.assertIn("config key 'n'", str(cfg.exception))


class CastErrorTests(unittest.TestCase):
    def test_a_rejected_environment_value_names_the_variable(self) -> None:
        settings = Settings("d", {}, {"TOOLCHAIN_D_ON": "maybe"})
        with self.assertRaises(ToolError) as ctx:
            settings.get("on", cast=to_bool)
        self.assertIn("TOOLCHAIN_D_ON", str(ctx.exception))
        self.assertIn("not a boolean", str(ctx.exception))

    def test_a_rejected_config_value_names_the_key(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            Settings("d", {"on": "maybe"}, {}).get("on", cast=to_bool)
        self.assertIn("'on'", str(ctx.exception))

    def test_a_json_object_is_not_a_list(self) -> None:
        with self.assertRaises(ToolError):
            to_list({"primary": "x"})
        self.assertEqual(to_list(["a", 1]), ["a", "1"])


class RunTests(unittest.TestCase):
    def py(self, code: str) -> list[str]:
        return [sys.executable, "-c", code]

    def test_failure_raises_with_the_exit_code(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            run(self.py("raise SystemExit(3)"))
        self.assertIn("(3)", str(ctx.exception))

    def test_unchecked_failure_returns_the_result(self) -> None:
        self.assertEqual(run(self.py("raise SystemExit(2)"), check=False).returncode, 2)

    def test_missing_command(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            run(["definitely-not-a-command-xyz"])
        self.assertIn("command not found", str(ctx.exception))

    def test_missing_working_directory_is_not_a_missing_command(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            run(self.py("pass"), cwd=Path("/nonexistent/dir"))
        self.assertIn("working directory not found", str(ctx.exception))

    def test_an_empty_command_is_a_tool_error(self) -> None:
        with self.assertRaises(ToolError):
            run([])

    def test_file_as_working_directory_is_a_tool_error(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            run(self.py("pass"), cwd=Path(__file__))
        self.assertIn("cannot run", str(ctx.exception))

    def test_non_executable_command_is_a_tool_error(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            run([__file__])
        self.assertIn("cannot run", str(ctx.exception))

    def test_capture_and_input(self) -> None:
        result = run(
            self.py("import sys; sys.stdout.write(sys.stdin.read().upper())"),
            capture=True,
            input_text="abc",
        )
        self.assertEqual(result.stdout, "ABC")

    def test_probe_stderr_is_logged_at_debug_not_lost(self) -> None:
        with self.assertLogs("toolchain", logging.DEBUG) as logs:
            run(
                self.py(
                    "import sys; sys.stderr.write('why it failed'); raise SystemExit(1)"
                ),
                capture=True,
                check=False,
            )
        self.assertTrue(any("why it failed" in line for line in logs.output))

    def test_paths_are_stringified(self) -> None:
        self.assertEqual(
            run([Path(sys.executable), "-c", "print(1)"], capture=True).stdout, "1\n"
        )


class InterfaceNameTests(unittest.TestCase):
    def test_a_single_name_passes(self) -> None:
        for good in ("en0", "br-lan", "eth0.100", "vmbr_1"):
            self.assertEqual(check_interface_name(good), good)

    def test_separators_and_options_are_refused(self) -> None:
        for bad in ("", "en0,id=x", "en0 -device y", "-x", "en 0", "a=b"):
            with self.subTest(name=bad), self.assertRaises(ToolError):
                check_interface_name(bad)


class EntrypointTests(unittest.TestCase):
    def test_exit_codes(self) -> None:
        def raising(error: BaseException):
            def main(argv: object) -> int:
                raise error

            return main

        self.assertEqual(entrypoint(lambda argv: 7)(), 7)
        with self.assertLogs("toolchain", logging.ERROR) as logs:
            self.assertEqual(entrypoint(raising(ToolError("boom")))(), 1)
            self.assertEqual(entrypoint(raising(PermissionError("denied")))(), 1)
        self.assertEqual(len(logs.output), 2)
        self.assertEqual(entrypoint(raising(KeyboardInterrupt()))(), 130)


class RequireCommandsTests(unittest.TestCase):
    def test_one_message_lists_every_missing_command(self) -> None:
        with mock.patch("tools.common.shutil.which", return_value=None):
            with self.assertRaises(ToolError) as ctx:
                require_commands("aaa", "bbb")
        self.assertIn("aaa, bbb", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
