# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Build, lint, package and optionally push Helm charts.

Groups come from the JSON config or, without one, from the current directory
(``<group>/<chart>/Chart.yaml``); a group's push path is appended to the registry.
A group without ``charts`` is auto-discovered (every subdirectory containing
``Chart.yaml``). ``groups`` and ``exclude`` are read from the config file only.
"""

import argparse
import logging
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from tools.common import (
    Settings,
    ToolError,
    add_common_arguments,
    configure_logging,
    entrypoint,
    load_config,
    require_commands,
    run,
    to_bool,
)

LOG = logging.getLogger("toolchain.chart")
_PACKAGED = re.compile(r"saved it to:\s*(?P<path>\S+)")
_PUSHED = re.compile(r"Pushed:\s*(?P<ref>\S+)")
_DIGEST = re.compile(r"Digest:\s*(?P<digest>sha256:[0-9a-f]+)")


@dataclass(frozen=True)
class ChartRef:
    """One chart to build: where it is and where it is pushed."""

    group: str
    name: str
    path: Path
    push_path: str

    @property
    def key(self) -> str:
        return f"{self.group}/{self.name}"


def discover(directory: Path) -> list[str]:
    """Names of subdirectories of ``directory`` that contain a ``Chart.yaml``."""
    if not directory.is_dir():
        raise ToolError(f"chart directory not found: {directory}")
    return sorted(
        child.name for child in directory.iterdir() if (child / "Chart.yaml").is_file()
    )


def discover_groups(root: Path = Path()) -> dict[str, dict]:
    """Groups for a repository with no config: each non-hidden directory holding charts."""
    groups: dict[str, dict] = {}
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith(".") and discover(child):
            groups[child.name] = {"path": child.name}
    return groups


def push_and_reference(package: Path, target: str) -> str:
    """Push ``package``; return the immutable ``<registry path>/<chart>@<digest>`` helm reports."""
    result = run(["helm", "push", package, target], capture=True, check=False)
    if result.returncode != 0:
        raise ToolError(
            f"helm push of {package} to {target} failed: "
            f"{(result.stderr or result.stdout or '').strip() or 'no output'}"
        )
    pushed, digest = _PUSHED.search(result.stdout), _DIGEST.search(result.stdout)
    if pushed is None or digest is None:
        raise ToolError(
            f"could not read the pushed reference and digest from helm for {package}; "
            f"helm printed: {result.stdout.strip() or '(nothing)'}"
        )
    # Drop the ``:<version>`` tag but keep a registry ``host:port``.
    reference = re.sub(r":[^/:]+$", "", pushed.group("ref")).removeprefix("oci://")
    return f"{reference}@{digest.group('digest')}"


def validate_groups(groups: object, exclude: object) -> None:
    """Reject a malformed ``groups`` or ``exclude`` before planning, naming the config key."""
    if not isinstance(groups, dict) or not all(
        isinstance(spec, dict) for spec in groups.values()
    ):
        raise ToolError("config key 'groups' must map each group name to an object")
    for group, spec in groups.items():
        # The group names a package directory below the output directory.
        if group in ("", ".", "..") or Path(group).name != group:
            raise ToolError(f"group name {group!r} must be a plain directory name")
        for key in ("path", "push_path"):
            if key in spec and not isinstance(spec[key], str):
                raise ToolError(
                    f"config key {key!r} of group {group!r} must be a string"
                )
        # Only an absent key means discovery; null is malformed.
        names = spec.get("charts", [])
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ToolError(
                f"config key 'charts' of group {group!r} must be a list of strings"
            )
        # Each name is a directory below the group's path.
        for name in names:
            if name in ("", ".", "..") or Path(name).name != name:
                raise ToolError(
                    f"chart {name!r} of group {group!r} must be a plain directory name"
                )
    if not isinstance(exclude, list) or not all(
        isinstance(item, str) for item in exclude
    ):
        raise ToolError("config key 'exclude' must be a list of strings")


def plan(
    groups: dict[str, dict],
    exclude: Sequence[str] = (),
    only_groups: Sequence[str] = (),
    only_charts: Sequence[str] = (),
    root: Path = Path(),
) -> list[ChartRef]:
    """Resolve the config into the ordered list of charts to build."""
    unknown = [name for name in only_groups if name not in groups]
    if unknown:
        raise ToolError(
            f"unknown group(s): {', '.join(unknown)}; configured: {', '.join(groups) or 'none'}"
        )
    refs: list[ChartRef] = []
    for group, spec in groups.items():
        if only_groups and group not in only_groups:
            continue
        directory = root / spec.get("path", group)
        names = spec["charts"] if "charts" in spec else discover(directory)
        push_path = str(spec.get("push_path", group)).strip("/")
        for name in dict.fromkeys(names):  # a chart listed twice is built once
            ref = ChartRef(group, name, directory / name, push_path)
            if ref.key in exclude or name in exclude:
                LOG.info("Excluding %s", ref.key)
                continue
            if only_charts and ref.key not in only_charts:
                continue
            refs.append(ref)
    missing = [key for key in only_charts if key not in {ref.key for ref in refs}]
    if missing:
        raise ToolError(f"chart(s) not found in config: {', '.join(missing)}")
    if not refs:
        raise ToolError("no charts selected")
    return refs


def push_target(registry: str, push_path: str) -> str:
    """Registry URL for a group; an empty push path targets the registry root."""
    return f"{registry.rstrip('/')}/{push_path}" if push_path else registry.rstrip("/")


def build(ref: ChartRef, output_dir: Path, template: bool) -> Path:
    """Update dependencies, lint, optionally template, and package one chart."""
    LOG.info("Building %s", ref.key)
    run(["helm", "dependency", "update", ref.path])
    run(["helm", "lint", ref.path])
    if template:
        run(["helm", "template", ref.name, ref.path, "--include-crds"], quiet=True)
    # One directory per group: two groups may hold charts with the same name and version.
    destination = output_dir / ref.group
    destination.mkdir(parents=True, exist_ok=True)
    result = run(
        ["helm", "package", ref.path, "--destination", destination], capture=True
    )
    match = _PACKAGED.search(result.stdout)
    if match is None:
        raise ToolError(f"could not find the package path in helm output for {ref.key}")
    return Path(match.group("path"))


def check_unique_packages(packages: Sequence[tuple[ChartRef, Path]]) -> None:
    """Reject charts whose packages share one file.

    helm names a package <name>-<version>.tgz from Chart.yaml, not from the directory, so two
    directories of a group that declare the same name and version (typically a copied chart whose
    Chart.yaml was not updated) write the same file: the second build replaces the first and the
    same package would be pushed twice.
    """
    owners: dict[Path, ChartRef] = {}
    for ref, package in packages:
        first = owners.setdefault(package, ref)
        if first is not ref:
            raise ToolError(
                f"{first.key} and {ref.key} both package to {package.name}; give each "
                "Chart.yaml its own name and version"
            )


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tools chart", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    add_common_arguments(parser)
    parser.add_argument("--registry", help="OCI registry, e.g. oci://host/path")
    parser.add_argument(
        "--group",
        action="append",
        default=[],
        help="build only this group (repeatable)",
    )
    parser.add_argument(
        "--chart",
        action="append",
        default=[],
        metavar="GROUP/NAME",
        help="build only this chart (repeatable)",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        default=None,
        help="push packaged charts to the registry",
    )
    parser.add_argument(
        "--template",
        dest="template",
        action="store_true",
        default=None,
        help="run `helm template` (default)",
    )
    parser.add_argument(
        "--no-template",
        dest="template",
        action="store_false",
        help="skip `helm template`",
    )
    parser.add_argument(
        "--no-sign",
        dest="sign",
        action="store_false",
        default=None,
        help="do not cosign pushed charts",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="keep packages here instead of a temporary directory",
    )
    return parser.parse_args(argv)


def cli(argv: Sequence[str] | None) -> int:
    args = parse_args(argv)
    configure_logging(args.verbose)
    config = load_config(args.config)
    settings = Settings("chart", config)
    # Absent: discover; an explicit {} selects nothing and null is malformed.
    discovered = "groups" not in config
    groups = discover_groups() if discovered else config["groups"]
    exclude = config.get("exclude", [])
    validate_groups(groups, exclude)
    if discovered and not groups:
        raise ToolError(
            "no charts found: run from a directory of <group>/<chart>/Chart.yaml, or add `groups` to --config"
        )
    template = settings.get("template", args.template, default=True, cast=to_bool)
    upload = settings.get("upload", args.upload, default=False, cast=to_bool)
    sign = settings.get("sign", args.sign, default=True, cast=to_bool)
    registry = (
        settings.get("registry", args.registry)
        if upload
        else settings.get("registry", args.registry, default="")
    )
    if upload and not registry.strip():
        raise ToolError(
            "registry is required to push: pass --registry, set "
            "TOOLCHAIN_CHART_REGISTRY, or add it to --config"
        )
    refs = plan(groups, exclude, args.group, args.chart)
    require_commands("helm", *(["cosign"] if upload and sign else []))

    with tempfile.TemporaryDirectory() as scratch:
        output_dir = Path(settings.get("output_dir", args.output_dir, default=scratch))
        output_dir.mkdir(parents=True, exist_ok=True)
        packages = [(ref, build(ref, output_dir, template)) for ref in refs]
        check_unique_packages(packages)
        unsigned: list[str] = []
        if upload:
            for ref, package in packages:
                pushed = push_and_reference(
                    package, push_target(registry, ref.push_path)
                )
                if sign:
                    try:
                        # Sign the digest, not a mutable tag, so the signature covers what was pushed.
                        LOG.info("Signing %s", pushed)
                        run(["cosign", "sign", "--yes", pushed])
                    except ToolError as error:
                        LOG.error("%s", error)
                        unsigned.append(pushed)
        if unsigned:
            raise ToolError(f"pushed but NOT signed: {', '.join(unsigned)}")
    LOG.info(
        "Processed %d chart(s)%s", len(packages), " and pushed them" if upload else ""
    )
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
