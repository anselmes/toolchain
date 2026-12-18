# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Build multi-architecture container images and optionally push and sign them.

Images come from ``<dockerfile_dir>/Dockerfile.<name>``; the image is named
``<repository>/<name>``. Select images with positional Dockerfile paths or
``--image``; with neither, every Dockerfile in the directory is built.
"""

import argparse
import logging
import re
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
    to_list,
)

LOG = logging.getLogger("toolchain.container")
DEFAULT_PLATFORMS = ["linux/amd64", "linux/arm64", "linux/riscv64"]
DEFAULT_DOCKERFILE_DIR = "build/image"
DEFAULT_LICENSES = "GPL-3.0"


@dataclass(frozen=True)
class Image:
    """An image to build: its name and Dockerfile."""

    name: str
    dockerfile: Path


def image_name(dockerfile: Path) -> str:
    """``Dockerfile.<name>`` → ``<name>``; raises when there is no name part."""
    parts = dockerfile.name.split(".", 2)
    if len(parts) < 2 or not parts[1]:
        raise ToolError(
            f"cannot extract an image name from {dockerfile} (expected Dockerfile.<name>)"
        )
    return parts[1]


def select_images(
    directory: Path, files: Sequence[Path], names: Sequence[str]
) -> list[Image]:
    """Pick Dockerfiles by explicit path, by image name, or everything in ``directory``."""
    if files:
        return [Image(image_name(path), path) for path in files if _exists(path)]
    if names:
        return [
            Image(name, _exists(directory / f"Dockerfile.{name}")) for name in names
        ]
    found = sorted(directory.glob("Dockerfile.*")) if directory.is_dir() else []
    if not found:
        raise ToolError(f"no Dockerfile.<name> files found in {directory}")
    return [Image(image_name(path), path) for path in found]


def _exists(path: Path) -> Path:
    if not path.is_file():
        raise ToolError(f"Dockerfile not found: {path}")
    return path


def default_tag() -> str:
    """``git describe`` with the commit-count suffix made SemVer-friendly; ``main`` outside git."""
    result = run(["git", "describe", "--tags", "--always"], capture=True, check=False)
    described = result.stdout.strip()
    if result.returncode != 0 or not described:
        return "main"
    return re.sub(r"-(\d+)-g", r"+\1.g", described)


def default_source() -> str:
    """HTTPS URL of the ``origin`` remote, or an empty string outside a repository."""
    result = run(["git", "remote", "get-url", "origin"], capture=True, check=False)
    url = result.stdout.strip()
    if result.returncode != 0 or not url:
        return ""
    ssh = re.fullmatch(r"git@([^:]+):(.+?)(?:\.git)?", url)
    if ssh:
        return f"https://{ssh.group(1)}/{ssh.group(2)}"
    return re.sub(r"\.git$", "", url)


def image_reference(repository: str, name: str) -> str:
    """``<repository>/<name>``, or just ``<name>`` for a local-only build."""
    return f"{repository}/{name}" if repository else name


def revision() -> str:
    result = run(["git", "rev-parse", "HEAD"], capture=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def image_digest(reference: str) -> str:
    """Manifest digest of a pushed image, read from the registry."""
    result = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            reference,
            "--format",
            "{{.Manifest.Digest}}",
        ],
        capture=True,
    )
    digest = result.stdout.strip()
    if not digest.startswith("sha256:"):
        raise ToolError(f"could not resolve the digest of {reference}")
    return digest


def build_command(
    image: Image,
    repository: str,
    tag: str,
    platforms: Sequence[str],
    source: str,
    licenses: str,
    rev: str,
    context: Path,
    latest: bool,
    push: bool,
) -> list[str]:
    """The ``docker buildx build`` argv for one image."""
    reference = image_reference(repository, image.name)
    metadata = {
        "org.opencontainers.image.description": image.name,
        "org.opencontainers.image.licenses": licenses,
        "org.opencontainers.image.source": source,
        "org.opencontainers.image.revision": rev,
        "org.opencontainers.image.version": tag,
    }
    command = [
        "docker",
        "buildx",
        "build",
        "--file",
        str(image.dockerfile),
        "--tag",
        f"{reference}:{tag}",
    ]
    if latest:
        command += ["--tag", f"{reference}:latest"]
    for key, value in metadata.items():
        if not value:
            continue
        command += [
            "--label",
            f"{key}={value}",
            "--annotation",
            f"index,manifest:{key}={value}",
        ]
    command += [
        "--build-arg",
        f"VERSION={tag}",
        "--build-arg",
        f"REVISION={rev}",
        "--platform",
        ",".join(platforms),
    ]
    if push:
        command.append("--push")
    command.append(str(context))
    return command


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="container", description=__doc__.split("\n\n")[0]
    )
    add_common_arguments(parser)
    parser.add_argument(
        "dockerfiles", nargs="*", type=Path, help="Dockerfile paths to build"
    )
    parser.add_argument(
        "--image", action="append", default=[], help="image name to build (repeatable)"
    )
    parser.add_argument(
        "--repository", help="image repository prefix, e.g. ghcr.io/org"
    )
    parser.add_argument("--source", help="URL for the OCI source label")
    parser.add_argument(
        "--licenses", help=f"OCI licenses label (default {DEFAULT_LICENSES})"
    )
    parser.add_argument(
        "--platform", action="append", default=[], help="target platform (repeatable)"
    )
    parser.add_argument(
        "--dockerfile-dir",
        help=f"directory with Dockerfile.<name> (default {DEFAULT_DOCKERFILE_DIR})",
    )
    parser.add_argument(
        "--context",
        type=Path,
        default=Path(),
        help="build context (default: current directory)",
    )
    parser.add_argument("--tag", help="image tag (default: git describe)")
    parser.add_argument(
        "--upload", action="store_true", default=None, help="push images and sign them"
    )
    parser.add_argument(
        "--no-sign",
        dest="sign",
        action="store_false",
        default=None,
        help="do not cosign pushed images",
    )
    parser.add_argument(
        "--no-latest",
        dest="latest",
        action="store_false",
        default=None,
        help="do not also tag :latest",
    )
    return parser.parse_args(argv)


def cli(argv: Sequence[str] | None) -> int:
    args = parse_args(argv)
    configure_logging(args.verbose)
    settings = Settings("container", load_config(args.config))
    upload = settings.get("upload", args.upload, default=False, cast=to_bool)
    repository = settings.get("repository", args.repository, default="").rstrip("/")
    if upload and not repository:
        raise ToolError(
            "repository is required to push: pass --repository, set TOOLCHAIN_CONTAINER_REPOSITORY, or add it to --config"
        )
    source = settings.get("source", args.source, default=None) or default_source()
    licenses = settings.get("licenses", args.licenses, default=DEFAULT_LICENSES)
    platforms = args.platform or settings.get(
        "platforms", default=DEFAULT_PLATFORMS, cast=to_list
    )
    directory = Path(
        settings.get(
            "dockerfile_dir", args.dockerfile_dir, default=DEFAULT_DOCKERFILE_DIR
        )
    )
    sign = settings.get("sign", args.sign, default=True, cast=to_bool)
    latest = settings.get("latest", args.latest, default=True, cast=to_bool)
    images = select_images(directory, args.dockerfiles, args.image)
    require_commands("docker", *(["cosign"] if upload and sign else []))
    tag = settings.get("tag", args.tag, default=None) or default_tag()
    rev = revision()

    LOG.info(
        "Repository: %s, tag: %s, platforms: %s", repository, tag, ",".join(platforms)
    )
    if not upload:
        LOG.warning("Upload disabled: images are built but not pushed")
    for image in images:
        LOG.info("Building %s", image.name)
        run(
            build_command(
                image,
                repository,
                tag,
                platforms,
                source,
                licenses,
                rev,
                args.context,
                latest,
                upload,
            )
        )
        if upload and sign:
            reference = image_reference(repository, image.name)
            # Sign the digest, not a mutable tag, so the signature covers exactly what was pushed.
            signed = f"{reference}@{image_digest(f'{reference}:{tag}')}"
            LOG.info("Signing %s", signed)
            run(["cosign", "sign", "--yes", signed])
    LOG.info("Processed %d image(s)", len(images))
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
