# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Generate a root CA and a signed intermediate CA with cfssl, checking each key matches its certificate."""

import argparse
import logging
from collections.abc import Sequence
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
)

LOG = logging.getLogger("toolchain.genca")

DEFAULT_CONFIG_DIR = "config"
DEFAULT_OUTPUT_DIR = "config/pki"
DEFAULT_PROFILE = "intermediate_ca"


def public_key(kind: str, path: Path) -> str:
    """PEM public key of a certificate (``x509``) or private key (``pkey``); works for RSA and ECDSA."""
    command: list[str | Path] = (
        ["openssl", "x509", "-noout", "-pubkey", "-in", path]
        if kind == "x509"
        else ["openssl", "pkey", "-pubout", "-in", path]
    )
    return run(command, capture=True).stdout.strip()


def check_pair(cert: Path, key: Path) -> None:
    """Raise unless ``key`` is the private key of ``cert``."""
    if public_key("x509", cert) != public_key("pkey", key):
        raise ToolError(f"private key {key} does not match certificate {cert}")
    LOG.info("%s matches %s", cert, key)


def plain_name(value: str, what: str) -> str:
    """Return ``value`` if it is a bare file name, so it cannot point outside its directory."""
    if not value or value in (".", "..") or Path(value).name != value or "\\" in value:
        raise ToolError(f"{what} must be a plain file name, not {value!r}")
    return value


def generate(
    config_dir: Path,
    output_dir: Path,
    ca: str,
    intermediate: str,
    signing_config: str,
    profile: str,
) -> None:
    """Create the root CA, then the intermediate CA signed by it.

    The cfssl JSON inputs are read from ``config_dir``; every key, certificate and request is
    written to ``output_dir``.
    """
    config_dir, output_dir = config_dir.resolve(), output_dir.resolve()
    if ca == intermediate:
        raise ToolError(
            f"the root and intermediate CA need different names, both are {ca!r}"
        )
    ca = plain_name(ca, "the CA name")
    intermediate = plain_name(intermediate, "the intermediate CA name")
    signing_config = plain_name(signing_config, "the signing config")
    root = run(
        ["cfssl", "gencert", "-initca", config_dir / f"{ca}.json"],
        capture=True,
        cwd=output_dir,
    ).stdout
    run(["cfssljson", "-bare", ca, "-"], input_text=root, cwd=output_dir)
    check_pair(output_dir / f"{ca}.pem", output_dir / f"{ca}-key.pem")

    inter = run(
        ["cfssl", "gencert", "-initca", config_dir / f"{intermediate}.json"],
        capture=True,
        cwd=output_dir,
    ).stdout
    run(["cfssljson", "-bare", intermediate, "-"], input_text=inter, cwd=output_dir)
    signed = run(
        [
            "cfssl",
            "sign",
            "-ca",
            f"{ca}.pem",
            "-ca-key",
            f"{ca}-key.pem",
            "-config",
            config_dir / signing_config,
            "-profile",
            profile,
            f"{intermediate}.csr",
        ],
        capture=True,
        cwd=output_dir,
    ).stdout
    run(["cfssljson", "-bare", intermediate], input_text=signed, cwd=output_dir)
    check_pair(
        output_dir / f"{intermediate}.pem", output_dir / f"{intermediate}-key.pem"
    )
    LOG.info("Certificates and keys written to %s", output_dir)


def cli(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="tools genca", description=__doc__)
    add_common_arguments(parser)
    parser.add_argument(
        "--config-dir",
        help=f"directory holding the cfssl JSON inputs (default {DEFAULT_CONFIG_DIR})",
    )
    parser.add_argument(
        "--output-dir",
        help=f"where keys and certificates are written; created if missing (default {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument("--ca", help="root CA name; reads <name>.json (default ca)")
    parser.add_argument(
        "--intermediate", help="intermediate CA name (default intermediate-ca)"
    )
    parser.add_argument(
        "--signing-config", help="cfssl signing config (default cfssl.json)"
    )
    parser.add_argument(
        "--profile", help=f"signing profile (default {DEFAULT_PROFILE})"
    )
    opts = parser.parse_args(argv)
    configure_logging(opts.verbose)
    s = Settings("genca", load_config(opts.config))
    config_dir = Path(s.get("config_dir", opts.config_dir, default=DEFAULT_CONFIG_DIR))
    require_commands("cfssl", "cfssljson", "openssl")
    if not config_dir.is_dir():
        raise ToolError(f"config directory not found: {config_dir}")
    output_dir = Path(s.get("output_dir", opts.output_dir, default=DEFAULT_OUTPUT_DIR))
    output_dir.mkdir(parents=True, exist_ok=True)
    generate(
        config_dir,
        output_dir,
        s.get("ca", opts.ca, default="ca"),
        s.get("intermediate", opts.intermediate, default="intermediate-ca"),
        s.get("signing_config", opts.signing_config, default="cfssl.json"),
        s.get("profile", opts.profile, default=DEFAULT_PROFILE),
    )
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
