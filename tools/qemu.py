# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Launch a QEMU virtual machine (x86_64, arm64 or riscv64) with optional swtpm TPM.

Arguments for QEMU itself go after ``--`` (for example ``qemu disk.img -- -vnc :1``).
"""

import argparse
import logging
import platform
import shutil
import subprocess  # nosec B404 - argument lists only, never a shell
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from pathlib import Path

from tools.common import (
    Settings,
    ToolError,
    configure_logging,
    entrypoint,
    load_config,
    require_commands,
    run,
    to_bool,
)

LOG = logging.getLogger("toolchain.qemu")

DEFAULT_MEMORY_MB = 8192
DEFAULT_UBOOT_DIR = "build/image/uboot"
TPM_SOCKET_TIMEOUT_S = 10

# arch -> (qemu binary, machine type, u-boot directory name, default BIOS file)
ARCHITECTURES = {
    "x86_64": ("qemu-system-x86_64", "q35", "amd64", "u-boot.rom"),
    "arm64": ("qemu-system-aarch64", "virt", "arm64", "u-boot.bin"),
    "riscv64": ("qemu-system-riscv64", "virt", "riscv64", "u-boot-spl.bin"),
}
RISCV_ITB = "u-boot.itb"
RISCV_ITB_ADDRESS = "0x80200000"
NETDEVS = {
    "user": "user",
    "shared": "vmnet-shared",
    "bridge": "vmnet-bridged",
    "host": "vmnet-host",
}


def host_arch() -> str:
    """Host architecture in this tool's vocabulary (``other`` if unsupported)."""
    return {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "riscv64": "riscv64",
    }.get(platform.machine().lower(), "other")


def host_os() -> str:
    return {"Darwin": "macos", "Linux": "linux"}.get(platform.system(), "other")


def accel_supported(binary: str, accel: str) -> bool:
    """Whether ``binary -accel help`` lists ``accel``."""
    if shutil.which(binary) is None:
        return False
    result = run([binary, "-accel", "help"], capture=True, check=False)
    return accel in result.stdout.split()


def default_accel(target: str, os_name: str, host: str, supported: bool = True) -> str:
    """hvf on macOS and kvm on Linux when the target matches the host; otherwise tcg."""
    if target != host:
        return "tcg"
    wanted = {"macos": "hvf", "linux": "kvm"}.get(os_name, "tcg")
    if wanted != "tcg" and not supported:
        LOG.warning("%s acceleration is not available; falling back to tcg", wanted)
        return "tcg"
    return wanted


def network_args(types: Sequence[str]) -> list[str]:
    """``-device``/``-netdev`` pairs, one per requested network (default: user)."""
    args: list[str] = []
    for index, kind in enumerate(types or ["user"]):
        backend = NETDEVS.get(kind)
        if backend is None:
            LOG.warning("Unknown network type %s, using user mode", kind)
            backend = NETDEVS["user"]
        args += [
            "-device",
            f"virtio-net-pci,netdev=net{index}",
            "-netdev",
            f"{backend},id=net{index}",
        ]
    return args


def common_args(
    arch: str,
    memory: int,
    disk: Path | None,
    nets: Sequence[str],
    tpm_dir: Path | None,
    vm_uuid: str,
    tpm_ppi: bool = True,
    nographic: bool = False,
) -> list[str]:
    """Arguments shared by every architecture.

    ``tpm_ppi=False`` drops the TPM's PPI region, which Apple's Hypervisor.framework rejects.
    ``nographic=True`` opens no window: the guest console and the QEMU monitor share the terminal.
    """
    args = ["-m", str(memory)]
    args += ["-nographic"] if nographic else ["-serial", "mon:stdio"]
    if tpm_dir is not None:
        device = "tpm-tis" if arch == "x86_64" else "tpm-tis-device"
        args += [
            "-chardev",
            f"socket,id=chrtpm,path={tpm_dir / 'swtpm.sock'}",
            "-tpmdev",
            "emulator,id=tpm0,chardev=chrtpm",
        ]
        ppi = "" if tpm_ppi or arch == "x86_64" else ",ppi=false"
        args += ["-device", f"{device},tpmdev=tpm0{ppi}"]
    if not nographic:
        args += ["-device", "virtio-gpu-pci"]
    if disk is not None:
        args += [
            "-device",
            "virtio-blk-pci,drive=hd0",
            "-drive",
            f"id=hd0,if=none,format=raw,file={disk}",
        ]
    return args + ["-uuid", vm_uuid] + network_args(nets)


def find_firmware(arch: str, binary: str) -> Path | None:
    """UEFI firmware shipped with the QEMU install (arm64 only); other targets boot QEMU's built-in one."""
    if arch != "arm64":
        return None
    roots = [Path("/usr/share/qemu"), Path("/usr/share/AAVMF")]
    found = shutil.which(binary)
    if found:
        roots.insert(0, Path(found).resolve().parent.parent / "share" / "qemu")
    for root in roots:
        for name in ("edk2-aarch64-code.fd", "AAVMF_CODE.fd"):
            if (root / name).is_file():
                return root / name
    return None


def resolve_bios(
    arch: str, binary: str, explicit: str | None, uboot: Path
) -> tuple[Path | None, Path | None]:
    """``(bios, itb)``: an explicit path, else a built U-Boot, else bundled firmware, else QEMU's default.

    ``--bios none`` forces QEMU's built-in firmware.
    """
    if explicit is not None:
        if explicit.lower() == "none":
            return None, None
        return Path(explicit), uboot / RISCV_ITB if arch == "riscv64" else None
    spl = uboot / ARCHITECTURES[arch][3]
    itb = uboot / RISCV_ITB if arch == "riscv64" else None
    if spl.is_file() and (itb is None or itb.is_file()):
        return spl, itb
    firmware = find_firmware(arch, binary)
    if firmware is None:
        LOG.info("No U-Boot or bundled firmware found; using QEMU's built-in firmware")
    return firmware, None


def build_command(
    arch: str,
    bios: Path | None,
    cpu: str,
    accel: str,
    shared: Sequence[str],
    extra: Sequence[str],
    itb: Path | None = None,
) -> list[str]:
    """Full QEMU argv for ``arch``."""
    binary, machine, _, _ = ARCHITECTURES[arch]
    command = [
        binary,
        "-M",
        f"{machine},accel={accel}" if accel else machine,
        "-cpu",
        cpu,
    ]
    if bios is not None:
        command += ["-bios", str(bios)]
    if arch == "riscv64" and itb is not None:
        command += ["-device", f"loader,addr={RISCV_ITB_ADDRESS},file={itb}"]
    return command + list(shared) + list(extra)


class Tpm:
    """A swtpm daemon in a temporary directory, stopped on exit."""

    def __init__(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="qemu-tpm-"))
        self.socket = self.directory / "swtpm.sock"
        self.pid_file = self.directory / "swtpm.pid"

    def start(self) -> None:
        LOG.info("Starting swtpm in %s", self.directory)
        run([
      "swtpm", "socket", "--daemon", "--tpm2", "--tpmstate", f"dir={self.directory}",
      "--ctrl", f"type=unixio,path={self.socket}", "--pid", f"file={self.pid_file}",
    ])  # fmt: skip
        for _ in range(TPM_SOCKET_TIMEOUT_S * 10):
            if self.socket.exists():
                return
            time.sleep(0.1)
        raise ToolError(f"TPM socket not ready after {TPM_SOCKET_TIMEOUT_S} seconds")

    def stop(self) -> None:
        if self.pid_file.exists():
            run(["kill", self.pid_file.read_text().strip()], check=False, quiet=True)
        shutil.rmtree(self.directory, ignore_errors=True)


def parse_args(argv: Sequence[str] | None) -> tuple[argparse.Namespace, list[str]]:
    # No short options and no abbreviations: QEMU's single-dash flags (-vnc) must never be parsed here.
    parser = argparse.ArgumentParser(
        prog="qemu", description=__doc__.split("\n\n")[0], allow_abbrev=False
    )
    parser.add_argument(
        "--config", type=Path, metavar="FILE", help="JSON configuration file"
    )
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    parser.add_argument("disk", nargs="?", type=Path, help="raw disk image")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--amd64", "--x86_64", dest="arch", action="store_const", const="x86_64"
    )
    group.add_argument(
        "--arm64", "--aarch64", dest="arch", action="store_const", const="arm64"
    )
    group.add_argument(
        "--rv64", "--riscv64", dest="arch", action="store_const", const="riscv64"
    )
    parser.add_argument(
        "--bios",
        help="firmware to boot; 'none' uses QEMU's built-in (default: built U-Boot, else bundled UEFI)",
    )
    parser.add_argument(
        "--uboot-dir", help=f"U-Boot tree (default {DEFAULT_UBOOT_DIR})"
    )
    parser.add_argument(
        "--cpu", help="CPU type (default: host when same arch, else max)"
    )
    parser.add_argument(
        "--mem",
        "--memory",
        dest="memory",
        type=int,
        help=f"memory in MB (default {DEFAULT_MEMORY_MB})",
    )
    parser.add_argument(
        "--accel", help="accelerator (default: hvf/kvm on a matching host, else tcg)"
    )
    parser.add_argument(
        "--net",
        action="append",
        default=[],
        choices=sorted(NETDEVS),
        help="network type (repeatable)",
    )
    parser.add_argument(
        "--nographic",
        action="store_true",
        default=None,
        help="no window: serial console on this terminal (Ctrl-A X quits)",
    )
    parser.add_argument(
        "--no-tpm",
        dest="tpm",
        action="store_false",
        default=None,
        help="disable TPM emulation",
    )
    own = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in own:
        split = own.index("--")
        own, passthrough = own[:split], own[split + 1 :]
    return parser.parse_args(own), passthrough


def cli(argv: Sequence[str] | None) -> int:
    args, extra = parse_args(argv)
    configure_logging(args.verbose)
    settings = Settings("qemu", load_config(args.config))
    host = host_arch()
    arch = args.arch or settings.get("arch", default=host)
    if arch not in ARCHITECTURES:
        raise ToolError(
            f"unsupported architecture {arch!r}; use --amd64, --arm64 or --riscv64"
        )
    binary, _, uboot_name, _ = ARCHITECTURES[arch]
    uboot = (
        Path(settings.get("uboot_dir", args.uboot_dir, default=DEFAULT_UBOOT_DIR))
        / uboot_name
        / "qemu"
    )
    bios, itb = resolve_bios(
        arch, binary, settings.get("bios", args.bios, default=None), uboot
    )
    cpu = settings.get("cpu", args.cpu, default="host" if arch == host else "max")
    memory = settings.get("memory", args.memory, default=DEFAULT_MEMORY_MB, cast=int)
    use_tpm = settings.get("tpm", args.tpm, default=True, cast=to_bool)
    nographic = settings.get("nographic", args.nographic, default=False, cast=to_bool)
    nets = args.net or settings.get(
        "net",
        default=[],
        cast=lambda v: v if isinstance(v, list) else str(v).split(","),
    )
    accel = settings.get("accel", args.accel, default="") or default_accel(
        arch,
        host_os(),
        host,
        accel_supported(binary, {"macos": "hvf", "linux": "kvm"}.get(host_os(), "tcg")),
    )

    require_commands(binary, *(["swtpm"] if use_tpm else []))
    for path in filter(None, [args.disk, bios, itb]):
        if not path.is_file():
            raise ToolError(f"file not found: {path}")

    tpm = Tpm() if use_tpm else None
    try:
        if tpm:
            tpm.start()
        shared = common_args(
            arch,
            memory,
            args.disk,
            nets,
            tpm.directory if tpm else None,
            str(uuid.uuid4()),
            tpm_ppi=accel != "hvf",
            nographic=nographic,
        )
        command = build_command(arch, bios, cpu, accel, shared, extra, itb)
        LOG.info("Launching %s VM (accel=%s)", arch, accel)
        return subprocess.run(
            [str(part) for part in command], check=False
        ).returncode  # nosec B603
    finally:
        if tpm:
            tpm.stop()


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
