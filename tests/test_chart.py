# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import chart
from tools.common import ToolError


def make_chart(root: Path, group: str, name: str) -> None:
    directory = root / group / name
    directory.mkdir(parents=True)
    (directory / "Chart.yaml").write_text("name: x\n")


class PlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name in ("a", "b"):
            make_chart(self.root, "service", name)
        make_chart(self.root, "cluster", "c")
        self.groups = {
            "cluster": {"path": "cluster"},
            "service": {"path": "service", "push_path": ""},
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_discovers_all_groups(self) -> None:
        refs = chart.plan(self.groups, root=self.root)
        self.assertEqual([r.key for r in refs], ["cluster/c", "service/a", "service/b"])

    def test_exclude_and_select(self) -> None:
        refs = chart.plan(
            self.groups, exclude=["service/a"], only_groups=["service"], root=self.root
        )
        self.assertEqual([r.key for r in refs], ["service/b"])
        refs = chart.plan(self.groups, only_charts=["cluster/c"], root=self.root)
        self.assertEqual([r.key for r in refs], ["cluster/c"])

    def test_errors(self) -> None:
        with self.assertRaises(ToolError):
            chart.plan(self.groups, only_groups=["nope"], root=self.root)
        with self.assertRaises(ToolError):
            chart.plan(self.groups, only_charts=["service/zzz"], root=self.root)

    def test_push_target(self) -> None:
        self.assertEqual(
            chart.push_target("oci://r/charts/", "cluster"), "oci://r/charts/cluster"
        )
        self.assertEqual(chart.push_target("oci://r/charts/", ""), "oci://r/charts")


class DiscoverGroupsTests(unittest.TestCase):
    def test_groups_come_from_directories_holding_charts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_chart(root, "service", "a")
            make_chart(root, "cluster", "b")
            (root / "docs").mkdir()
            make_chart(root, ".hidden", "c")
            self.assertEqual(list(chart.discover_groups(root)), ["cluster", "service"])


class PushTests(unittest.TestCase):
    def test_reference_is_pinned_to_the_digest(self) -> None:
        out = "Pushed: r/charts/web:1.2.3\nDigest: sha256:" + "a" * 64 + "\n"
        with mock.patch("tools.chart.run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(
                chart.push_and_reference(Path("web-1.2.3.tgz"), "oci://r/charts"),
                "r/charts/web@sha256:" + "a" * 64,
            )
        with mock.patch("tools.chart.run", return_value=mock.Mock(stdout="")):
            with self.assertRaises(ToolError):
                chart.push_and_reference(Path("x.tgz"), "oci://r")


class BuildTests(unittest.TestCase):
    def test_build_runs_helm_steps(self) -> None:
        ref = chart.ChartRef("g", "n", Path("g/n"), "g")
        calls: list[list] = []

        def fake_run(command, **kwargs):  # noqa: ANN001
            calls.append([str(c) for c in command])
            out = (
                "Successfully packaged chart and saved it to: /out/n-1.tgz\n"
                if command[1] == "package"
                else ""
            )
            return mock.Mock(stdout=out, returncode=0)

        with mock.patch("tools.chart.run", fake_run):
            package = chart.build(ref, Path("/out"), template=True)
            self.assertEqual(package, Path("/out/n-1.tgz"))
            self.assertEqual(
                [c[1] for c in calls], ["dependency", "lint", "template", "package"]
            )
            calls.clear()
            chart.build(ref, Path("/out"), template=False)
            self.assertNotIn("template", [c[1] for c in calls])


if __name__ == "__main__":
    unittest.main()
