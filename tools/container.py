# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Build multi-architecture container images and optionally push and sign them.

Images come from ``Dockerfile.<name>`` files, named on the command line or found in
``<dockerfile_dir>``; the image is named ``<repository>/<name>``. Select images with
positional Dockerfile paths or ``--image``; with neither, every Dockerfile in the directory
is built. Pushing and signing need ``--upload``.
"""

import argparse
import json
import logging
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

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
    """``Dockerfile.<name>`` → ``<name>`` (``Dockerfile.web.prod`` is ``web``); raises with no name."""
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
    # Regular files only: a directory that happens to be called Dockerfile.<name> is not one.
    found = (
        sorted(path for path in directory.glob("Dockerfile.*") if path.is_file())
        if directory.is_dir()
        else []
    )
    if not found:
        raise ToolError(f"no Dockerfile.<name> files found in {directory}")
    return [Image(image_name(path), path) for path in found]


def _exists(path: Path) -> Path:
    if not path.is_file():
        raise ToolError(f"Dockerfile not found: {path}")
    return path


def _git(command: list[str], what: str, required: bool) -> str:
    """Output of a git command; when it fails, raise if ``required`` and otherwise warn."""
    try:
        result = run(command, capture=True, check=False)
    except ToolError as error:  # git itself is not installed
        output, returncode, reason = "", 1, str(error)
    else:
        output, returncode = result.stdout.strip(), result.returncode
        reason = (result.stderr or "").strip() or "no output"
    if returncode == 0 and output:
        return output
    if required:
        raise ToolError(
            f"cannot determine {what} ({reason}); pass it explicitly or run inside the repository"
        )
    LOG.warning("cannot determine %s (%s)", what, reason)
    return ""


def default_tag(required: bool = False) -> str:
    """``git describe`` with the commit-count suffix made SemVer-friendly.

    Outside git this is ``main``, or an error when ``required`` (a push must not guess its tag).
    """
    described = _git(
        ["git", "describe", "--tags", "--always"], "the image tag", required
    )
    return re.sub(r"-(\d+)-g", r"+\1.g", described) if described else "main"


def sanitize_source(url: str) -> str:
    """Turn a git remote into an HTTPS URL that carries no credentials.

    scp-style (``git@host:org/repo``) and ``ssh://`` remotes become ``https://host/...``. An SSH
    port is dropped, since it says nothing about the web port; an ``http(s)`` port is kept.
    Query strings and fragments are dropped. A value that is not a remote at all is an error,
    so nothing unparsed (and possibly secret) is ever published.
    """
    url = url.strip()
    scp = re.fullmatch(r"(?:[^@/\s]+@)?([^:/@\s]+):(?!\d+(?:/|$))([^\s]+)", url)
    if scp and "://" not in url:
        path = re.split(r"[?#]", scp.group(2), maxsplit=1)[0]
        return re.sub(r"\.git$", "", f"https://{scp.group(1)}/{path}")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError as error:
        raise ToolError(f"invalid source URL: {error}") from error
    if not host or parts.scheme not in ("http", "https", "ssh", "git", "git+ssh"):
        raise ToolError(
            "the source must be an http(s)://, ssh:// or git@host:path remote, "
            "without embedded credentials"
        )
    if ":" in host:  # IPv6 literal: urlsplit strips the brackets
        host = f"[{host}]"
    web = parts.scheme in ("http", "https")
    netloc = f"{host}:{port}" if web and port else host
    return re.sub(r"\.git$", "", urlunsplit(("https", netloc, parts.path, "", "")))


def default_source() -> str:
    """HTTPS URL of the ``origin`` remote without credentials, or ``""`` outside a repository."""
    try:
        result = run(["git", "remote", "get-url", "origin"], capture=True, check=False)
    except ToolError:  # git is not installed: a local build still works
        return ""
    url = result.stdout.strip()
    if result.returncode != 0 or not url:
        return ""
    try:
        return sanitize_source(url)
    except ToolError as error:
        # A local-path or otherwise unusual origin only costs the label, not the build.
        LOG.warning("no source label: %s", error)
        return ""


def image_reference(repository: str, name: str) -> str:
    """``<repository>/<name>``, or just ``<name>`` for a local-only build."""
    return f"{repository}/{name}" if repository else name


def revision(required: bool = False) -> str:
    """The commit being built; an error when ``required`` and git cannot say."""
    return _git(["git", "rev-parse", "HEAD"], "the revision", required)


def pushed_digest(metadata_file: Path) -> str:
    """Manifest digest buildx recorded for the image it pushed.

    Reading it from the build's own metadata, not from the registry by tag, means a concurrent
    push to the same tag cannot change what gets signed.
    """
    try:
        digest = json.loads(metadata_file.read_text(encoding="utf-8")).get(
            "containerimage.digest", ""
        )
    except (OSError, json.JSONDecodeError) as error:
        raise ToolError(
            f"could not read the build metadata {metadata_file}: {error}"
        ) from error
    if not str(digest).startswith("sha256:"):
        raise ToolError(f"the build metadata {metadata_file} has no image digest")
    return str(digest)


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
    metadata_file: Path | None = None,
) -> list[str]:
    """The ``docker buildx build`` argv for one image.

    ``metadata_file`` makes buildx record the pushed digest there.
    """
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
        if metadata_file is not None:
            command += ["--metadata-file", str(metadata_file)]
    command.append(str(context))
    return command


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tools container", description=__doc__.split("\n\n", maxsplit=1)[0]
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
        help="build context (default: current directory)",
    )
    parser.add_argument("--tag", help="image tag (default: git describe)")
    parser.add_argument(
        "--upload",
        action="store_true",
        default=None,
        help="push images (and cosign them unless --no-sign)",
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
            "repository is required to push: pass --repository, set "
            "TOOLCHAIN_CONTAINER_REPOSITORY, or add it to --config"
        )
    explicit = settings.get("source", args.source, default=None)
    # An explicit empty source is an error, not a request for the origin remote.
    source = default_source() if explicit is None else sanitize_source(explicit)
    context = Path(settings.get("context", args.context, default="."))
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
    tag = settings.get("tag", args.tag, default=None) or default_tag(required=upload)
    rev = revision(required=upload)

    LOG.info(
        "Repository: %s, tag: %s, platforms: %s", repository, tag, ",".join(platforms)
    )
    if not upload:
        LOG.warning("Upload disabled: images are built but not pushed")
    unsigned: list[str] = []
    with tempfile.TemporaryDirectory() as scratch:
        for image in images:
            LOG.info("Building %s", image.name)
            metadata_file = Path(scratch) / f"{image.name}.json"
            run(
                build_command(
                    image,
                    repository,
                    tag,
                    platforms,
                    source,
                    licenses,
                    rev,
                    context,
                    latest,
                    upload,
                    metadata_file,
                )
            )
            if upload and sign:
                reference = image_reference(repository, image.name)
                try:
                    # Sign the digest, not a mutable tag, so the signature covers what was pushed.
                    signed = f"{reference}@{pushed_digest(metadata_file)}"
                    LOG.info("Signing %s", signed)
                    run(["cosign", "sign", "--yes", signed])
                except ToolError as error:
                    LOG.error("%s", error)
                    unsigned.append(reference)
    if unsigned:
        raise ToolError(f"pushed but NOT signed: {', '.join(unsigned)}")
    LOG.info("Processed %d image(s)", len(images))
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
