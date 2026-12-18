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
    (directory / "Chart.yaml").write_text("name: x\n", encoding="utf-8")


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

    def test_an_explicit_empty_chart_list_selects_nothing(self) -> None:
        groups = {"service": {"path": "service", "charts": []}}
        with self.assertRaises(ToolError):
            chart.plan(groups, root=self.root)

    def test_null_and_non_string_values_are_tool_errors(self) -> None:
        for spec in ({"charts": None}, {"path": None}, {"path": 1}, {"push_path": 2}):
            with self.subTest(spec=spec), self.assertRaises(ToolError):
                chart.validate_groups({"g": spec}, [])

    def test_chart_names_cannot_leave_the_group_directory(self) -> None:
        for bad in ("../other", "/abs/chart", "a/b", ".."):
            with self.subTest(chart=bad), self.assertRaises(ToolError):
                chart.validate_groups({"g": {"charts": [bad]}}, [])

    def test_a_charts_string_is_not_split_into_letters(self) -> None:
        with self.assertRaises(ToolError):
            chart.validate_groups({"g": {"charts": "web"}}, [])
        with self.assertRaises(ToolError):
            chart.validate_groups({"g": {"charts": [1]}}, [])
        chart.validate_groups({"g": {"charts": []}}, [])

    def test_group_names_cannot_leave_the_output_directory(self) -> None:
        for bad in ("../x", "a/b", "/abs", ".."):
            with self.subTest(group=bad), self.assertRaises(ToolError):
                chart.validate_groups({bad: {}}, [])

    def test_a_chart_listed_twice_is_planned_once(self) -> None:
        groups = {"service": {"path": "service", "charts": ["a", "a"]}}
        refs = chart.plan(groups, root=self.root)
        self.assertEqual([ref.key for ref in refs], ["service/a"])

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
        with mock.patch(
            "tools.chart.run", return_value=mock.Mock(stdout=out, returncode=0)
        ):
            self.assertEqual(
                chart.push_and_reference(Path("web-1.2.3.tgz"), "oci://r/charts"),
                "r/charts/web@sha256:" + "a" * 64,
            )
        with mock.patch(
            "tools.chart.run", return_value=mock.Mock(stdout="", returncode=0)
        ):
            with self.assertRaises(ToolError):
                chart.push_and_reference(Path("x.tgz"), "oci://r")

    def test_the_oci_scheme_is_dropped_before_signing(self) -> None:
        out = (
            "Pushed: oci://localhost:5000/charts/web:1.0.0\nDigest: sha256:" + "c" * 64
        )
        with mock.patch(
            "tools.chart.run", return_value=mock.Mock(stdout=out, returncode=0)
        ):
            self.assertEqual(
                chart.push_and_reference(Path("w.tgz"), "oci://localhost:5000/charts"),
                "localhost:5000/charts/web@sha256:" + "c" * 64,
            )

    def test_registry_port_is_kept_and_helm_output_is_reported(self) -> None:
        out = (
            "Pushed: localhost:5000/charts/web:1.0.0\nDigest: sha256:" + "b" * 64 + "\n"
        )
        with mock.patch(
            "tools.chart.run", return_value=mock.Mock(stdout=out, returncode=0)
        ):
            self.assertEqual(
                chart.push_and_reference(Path("w.tgz"), "oci://localhost:5000/charts"),
                "localhost:5000/charts/web@sha256:" + "b" * 64,
            )
        with mock.patch(
            "tools.chart.run", return_value=mock.Mock(stdout="odd output", returncode=0)
        ):
            with self.assertRaises(ToolError) as ctx:
                chart.push_and_reference(Path("x.tgz"), "oci://r")
        self.assertIn("odd output", str(ctx.exception))

    def test_a_failed_push_reports_helms_own_error(self) -> None:
        failed = mock.Mock(
            stdout="", stderr="Error: denied: requested access", returncode=1
        )
        with mock.patch("tools.chart.run", return_value=failed):
            with self.assertRaises(ToolError) as ctx:
                chart.push_and_reference(Path("x.tgz"), "oci://r")
        self.assertIn("denied: requested access", str(ctx.exception))


class CliTests(unittest.TestCase):
    refs = [
        chart.ChartRef("g", "a", Path("g/a"), "g"),
        chart.ChartRef("g", "b", Path("g/b"), "g"),
    ]

    def run_cli(self, argv: list[str], run: mock.Mock, pushed: list[str]) -> int:
        with (
            mock.patch.object(chart, "discover_groups", return_value={"g": {}}),
            mock.patch.object(chart, "plan", return_value=self.refs),
            mock.patch.object(
                chart,
                "build",
                side_effect=lambda ref, out, tpl: Path(f"{ref.name}.tgz"),
            ),
            mock.patch.object(chart, "push_and_reference", side_effect=pushed),
            mock.patch.object(chart, "require_commands"),
            mock.patch.object(chart, "run", run),
        ):
            return chart.cli(argv)

    def test_a_null_groups_value_is_not_discovered(self) -> None:
        config = Path(tempfile.mkdtemp(), "c.json")
        config.write_text('{"groups": null}', encoding="utf-8")
        with (
            mock.patch.object(chart, "discover_groups", return_value={"g": {}}),
            mock.patch.object(chart, "require_commands"),
        ):
            with self.assertRaises(ToolError):
                chart.cli(["--config", str(config)])

    def test_an_explicit_empty_groups_mapping_is_not_discovered(self) -> None:
        config = Path(tempfile.mkdtemp(), "c.json")
        config.write_text('{"groups": {}}', encoding="utf-8")
        with (
            mock.patch.object(chart, "discover_groups", return_value={"g": {}}),
            mock.patch.object(chart, "require_commands"),
        ):
            with self.assertRaises(ToolError) as ctx:
                chart.cli(["--config", str(config)])
        # It selects nothing; it is not reported as a failed discovery.
        self.assertIn("no charts selected", str(ctx.exception))
        self.assertNotIn("no charts found", str(ctx.exception))

    def test_finding_no_charts_to_discover_is_reported_as_such(self) -> None:
        with (
            mock.patch.object(chart, "discover_groups", return_value={}),
            self.assertRaises(ToolError) as ctx,
        ):
            chart.cli([])
        self.assertIn("no charts found", str(ctx.exception))

    def write_config(self, text: str) -> Path:
        config = Path(tempfile.mkdtemp(), "c.json")
        config.write_text(text, encoding="utf-8")
        return config

    def test_malformed_groups_and_exclude_are_tool_errors(self) -> None:
        for text in (
            '{"groups": ["service"]}',
            '{"groups": {"g": "x"}}',
            '{"exclude": "a"}',
        ):
            with self.subTest(text=text), mock.patch.object(chart, "require_commands"):
                with self.assertRaises(ToolError):
                    chart.cli(["--config", str(self.write_config(text))])

    def test_an_empty_registry_cannot_push(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            self.run_cli(["--upload", "--registry", ""], mock.Mock(), [])
        self.assertIn("registry is required", str(ctx.exception))

    def test_output_dir_comes_from_the_config(self) -> None:
        out = Path(tempfile.mkdtemp(), "pkgs")
        config = self.write_config(f'{{"output_dir": "{out}"}}')
        self.run_cli(["--config", str(config)], mock.Mock(), [])
        self.assertTrue(out.is_dir())

    def test_without_upload_nothing_is_pushed_or_signed(self) -> None:
        run = mock.Mock()
        push = mock.Mock()
        with mock.patch.object(chart, "push_and_reference", push):
            self.run_cli([], run, [])
        run.assert_not_called()
        push.assert_not_called()

    def test_upload_signs_the_digest_after_each_push(self) -> None:
        run = mock.Mock()
        self.assertEqual(
            self.run_cli(
                ["--upload", "--registry", "oci://r"],
                run,
                ["r/g/a@sha256:1", "r/g/b@sha256:2"],
            ),
            0,
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["cosign", "sign", "--yes", "r/g/a@sha256:1"],
                ["cosign", "sign", "--yes", "r/g/b@sha256:2"],
            ],
        )

    def test_no_sign_skips_cosign(self) -> None:
        run = mock.Mock()
        self.run_cli(
            ["--upload", "--registry", "oci://r", "--no-sign"],
            run,
            ["r/g/a@sha256:1", "r/g/b@sha256:2"],
        )
        run.assert_not_called()

    def test_upload_needs_a_registry(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--upload"], mock.Mock(), [])

    def test_a_signing_failure_is_summarised_after_the_rest_are_signed(self) -> None:
        def run(command: list[str]) -> None:
            if "sha256:1" in command[-1]:
                raise ToolError("cosign failed")

        with self.assertRaises(ToolError) as ctx:
            self.run_cli(
                ["--upload", "--registry", "oci://r"],
                mock.Mock(side_effect=run),
                ["r/g/a@sha256:1", "r/g/b@sha256:2"],
            )
        self.assertIn("pushed but NOT signed: r/g/a@sha256:1", str(ctx.exception))
        self.assertNotIn("sha256:2", str(ctx.exception))


class BuildTests(unittest.TestCase):
    def test_build_runs_helm_steps_into_a_directory_per_group(self) -> None:
        ref = chart.ChartRef("g", "n", Path("g/n"), "g")
        calls: list[list] = []

        def fake_run(command, **_kwargs):  # noqa: ANN001
            calls.append([str(c) for c in command])
            out = (
                "Successfully packaged chart and saved it to: /out/n-1.tgz\n"
                if command[1] == "package"
                else ""
            )
            return mock.Mock(stdout=out, returncode=0)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("tools.chart.run", fake_run),
        ):
            package = chart.build(ref, Path(tmp), template=True)
            self.assertEqual(package, Path("/out/n-1.tgz"))
            self.assertEqual(
                [c[1] for c in calls], ["dependency", "lint", "template", "package"]
            )
            self.assertEqual(calls[-1][-1], str(Path(tmp, "g")))
            self.assertTrue(Path(tmp, "g").is_dir())
            calls.clear()
            chart.build(ref, Path(tmp), template=False)
            self.assertNotIn("template", [c[1] for c in calls])


class UniquePackageTests(unittest.TestCase):
    def test_charts_with_distinct_packages_pass(self) -> None:
        a = chart.ChartRef("g", "a", Path("g/a"), "g")
        b = chart.ChartRef("g", "b", Path("g/b"), "g")
        chart.check_unique_packages(
            [(a, Path("out/g/a-1.tgz")), (b, Path("out/g/b-1.tgz"))]
        )

    def test_two_directories_with_one_name_and_version_are_rejected(self) -> None:
        a = chart.ChartRef("g", "a", Path("g/a"), "g")
        copy = chart.ChartRef("g", "a-copy", Path("g/a-copy"), "g")
        with self.assertRaises(ToolError) as ctx:
            chart.check_unique_packages(
                [(a, Path("out/g/a-1.tgz")), (copy, Path("out/g/a-1.tgz"))]
            )
        self.assertIn("g/a", str(ctx.exception))
        self.assertIn("g/a-copy", str(ctx.exception))
        self.assertIn("a-1.tgz", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
