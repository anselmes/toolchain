# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import json
import tempfile
import unittest
from pathlib import Path

from tools.common import Settings, ToolError, load_config, to_bool, to_list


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
            good.write_text(json.dumps({"a": 1}))
            self.assertEqual(load_config(good), {"a": 1})
            bad = Path(tmp, "c.yaml")
            bad.write_text("a: 1\n")
            with self.assertRaises(ToolError):
                load_config(bad)
            with self.assertRaises(ToolError):
                load_config(Path(tmp, "missing.json"))


if __name__ == "__main__":
    unittest.main()
