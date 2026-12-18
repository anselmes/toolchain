# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Create (or print the XML of) a libvirt VM with virt-install and macOS vmnet networking."""

import argparse
import logging
import random
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree  # nosec B405 - parses virt-install output only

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

LOG = logging.getLogger("toolchain.libvirt")

DEFAULT_NAME = "vm0"
DEFAULT_CPUS = 2
DEFAULT_MEMORY_MB = 8192
DEFAULT_DISK_GB = 64
DEFAULT_GRAPHICS = "none"
DEFAULT_VIRT_TYPE = "hvf"
DEFAULT_OS_VARIANT = "ubuntu24.04"
DEFAULT_TCP_ADDRESS = "127.0.0.1"
MAC_PREFIX = "54:54:00"  # locally administered
VMNET_MODES = ("shared", "host", "bridged", "none")
VMNET_BACKENDS = {
    "shared": "vmnet-shared",
    "host": "vmnet-host",
    "bridged": "vmnet-bridge",
}


def generate_mac(rng: random.Random | None = None) -> str:
    """Random MAC address under the locally administered prefix."""
    rng = rng or random.Random()  # nosec B311 - locally administered MAC, not a secret
    return f"{MAC_PREFIX}:{rng.randrange(256):02x}:{rng.randrange(256):02x}:{rng.randrange(256):02x}"


def default_vmnet() -> str:
    """vmnet is Apple's framework: on by default on macOS, off (user-mode NIC) elsewhere."""
    return "shared" if sys.platform == "darwin" else "none"


def qemu_networks(vmnet: str, local: bool, public: bool, macs: dict[str, str]) -> str:
    """The ``-netdev``/``-device`` string for the management NIC and the optional vmnet extras.

    ``vmnet="none"`` uses QEMU user-mode networking, which needs no privileges.
    """
    if vmnet not in VMNET_MODES:
        raise ToolError(f"unknown vmnet mode {vmnet!r} (use {', '.join(VMNET_MODES)})")
    if vmnet == "none":
        if local or public:
            raise ToolError(
                "--local and --public need vmnet; do not combine with --vmnet none"
            )
        parts = [("user", "mgmt", macs["shared"])]
    else:
        if sys.platform != "darwin":
            raise ToolError(
                f"--vmnet {vmnet} is only available on macOS; use --vmnet none"
            )
        parts = [(VMNET_BACKENDS[vmnet], "mgmt", macs["shared"])]
    if local:
        parts.append(("vmnet-host", "local", macs["local"]))
    if public:
        parts.append(("vmnet-bridge", "public", macs["public"]))
    return " ".join(
        f"-netdev {backend},id={ident} -device virtio-net-device,netdev={ident},mac={mac}"
        for backend, ident, mac in parts
    )


@dataclass(frozen=True)
class Interface:
    """One libvirt ``<interface>`` added to the domain."""

    kind: str
    mac: str
    model: str = "virtio"
    boot: int | None = None
    source: str = ""  # network/bridge name
    address: str = DEFAULT_TCP_ADDRESS
    port: int = 0
    local_port: int = 0


INTERFACE_KINDS = ("udp", "network", "bridge", "user")


def parse_interface(spec: str, rng: random.Random | None = None) -> Interface:
    """Parse ``TYPE[,POSITIONAL...][,key=value...]``.

    ``udp,PORT,LOCAL``, ``network,NAME``, ``bridge,NAME`` and ``user``; the keys ``mac``,
    ``model``, ``boot`` and (udp) ``address`` are optional.
    """
    kind, *tokens = [token.strip() for token in spec.split(",")]
    if kind not in INTERFACE_KINDS:
        raise ToolError(
            f"unknown interface type {kind!r} in {spec!r} (use {', '.join(INTERFACE_KINDS)})"
        )
    positional = [token for token in tokens if "=" not in token]
    keys = dict(token.split("=", 1) for token in tokens if "=" in token)
    unknown = set(keys) - {"mac", "model", "boot", "address"}
    if unknown:
        raise ToolError(f"unknown interface key(s) {sorted(unknown)} in {spec!r}")
    wanted = {"udp": 2, "network": 1, "bridge": 1, "user": 0}[kind]
    if len(positional) != wanted:
        raise ToolError(
            f"interface {spec!r} needs {wanted} positional value(s), got {len(positional)}"
        )
    try:
        boot = int(keys["boot"]) if "boot" in keys else None
        ports = [int(value) for value in positional] if kind == "udp" else []
    except ValueError as error:
        raise ToolError(f"invalid number in interface {spec!r}") from error
    return Interface(
        kind=kind,
        mac=keys.get("mac") or generate_mac(rng),
        model=keys.get("model", "virtio"),
        boot=boot,
        source=positional[0] if kind in ("network", "bridge") else "",
        address=keys.get("address", DEFAULT_TCP_ADDRESS),
        port=ports[0] if ports else 0,
        local_port=ports[1] if ports else 0,
    )


def interface_xml(iface: Interface) -> str:
    """The ``<interface>`` element, laid out like the working examples."""
    lines = [
        f'    <interface type="{iface.kind}">',
        f'      <mac address="{iface.mac}"/>',
    ]
    if iface.kind == "udp":
        lines += [
            f'      <source address="{iface.address}" port="{iface.port}">',
            f'        <local address="{iface.address}" port="{iface.local_port}"/>',
            "      </source>",
        ]
    elif iface.kind in ("network", "bridge"):
        lines.append(f'      <source {iface.kind}="{iface.source}"/>')
    lines.append(f'      <model type="{iface.model}"/>')
    if iface.boot is not None:
        lines.append(f'      <boot order="{iface.boot}"/>')
    lines.append("    </interface>")
    return "\n".join(lines) + "\n"


def add_interfaces(xml: str, interfaces: Sequence[Interface]) -> str:
    """Insert the interfaces, in order, at the end of ``<devices>``."""
    if not interfaces:
        return xml
    block = "".join(interface_xml(iface) for iface in interfaces)
    return xml.replace("</devices>", block + "  </devices>", 1)


QEMU_NAMESPACE = "http://libvirt.org/schemas/domain/qemu/1.0"
# QEMU >= 11 on Apple's Hypervisor.framework rejects the TPM's PPI region (HV_BAD_ARGUMENT).
TPM_OVERRIDE = """  <qemu:override>
    <qemu:device alias="tpm0">
      <qemu:frontend>
        <qemu:property name="ppi" type="bool" value="false"/>
      </qemu:frontend>
    </qemu:device>
  </qemu:override>
"""


def add_tpm_override(xml: str) -> str:
    """Disable the TPM's PPI so the VM starts under hvf; a no-op when already present."""
    if "<qemu:override>" in xml:
        return xml
    # virt-install declares the namespace on <qemu:commandline>, which does not cover a sibling
    # <qemu:override>, so it must be declared on <domain> itself.
    if not re.search(r"<domain\b[^>]*\sxmlns:qemu=", xml):
        xml = xml.replace("<domain", f'<domain xmlns:qemu="{QEMU_NAMESPACE}"', 1)
    return xml.replace("</domain>", TPM_OVERRIDE + "</domain>", 1)


def disk_images(xml: str) -> list[Path]:
    """File paths of the domain's hard disks, in order."""
    root = ElementTree.fromstring(
        xml
    )  # nosec B314 - virt-install output, not untrusted input
    return [
        Path(source.attrib["file"])
        for disk in root.findall("./devices/disk[@device='disk']")
        if (source := disk.find("source")) is not None and "file" in source.attrib
    ]


def create_disks(xml: str, sizes_gb: Sequence[int]) -> None:
    """Create any qcow2 disk the XML references but that does not exist yet."""
    for path, size in zip(disk_images(xml), sizes_gb, strict=False):
        if path.exists():
            LOG.info("Reusing disk %s", path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        run(["qemu-img", "create", "-f", "qcow2", path, f"{size}G"])


def build_command(
    opts: argparse.Namespace, settings: dict[str, object], macs: dict[str, str]
) -> list[str]:
    """The ``virt-install`` argv that prints the domain XML without creating anything."""
    if opts.tcp and not opts.tcp_port:
        raise ToolError("--tcp-port is required when --tcp is enabled")
    disks = ["--disk", f"size={settings['disk_size']}"]
    for size in opts.add_disk:
        disks += ["--disk", f"size={size}"]
    seed_iso = settings.get("seed_iso")
    if seed_iso:
        if not Path(str(seed_iso)).is_file():
            raise ToolError(
                f"seed ISO not found: {seed_iso} (pass a prebuilt NoCloud ISO with volume label cidata)"
            )
        # Stays attached on every boot, so an unchanged seed keeps its instance-id.
        disks += ["--disk", f"path={seed_iso},device=cdrom,bus=scsi,readonly=on"]
    command = [
    "virt-install", f"--virt-type={settings['virt_type']}", f"--name={settings['name']}", f"--osinfo={settings['os_variant']}",
    "--feature", "gic.version=3", "--memballoon", "model=virtio",
    "--watchdog", "model=i6300esb,action=reset", "--channel", "target.name=org.libguestfs.channel.0",
    "--channel", "target.name=org.qemu.guest_agent.0", "--boot", "hd,menu=on", "--cpu", "host-passthrough",
    f"--vcpus={settings['cpu_count']}", f"--memory={settings['mem_size']}", *disks,
    f"--graphics={settings['graphics']}", "--network", "none",
  ]  # fmt: skip
    # virt-install adds a TPM for the OS variant unless told otherwise, so --no-tpm must say so.
    command += ["--tpm", "none" if opts.no_tpm else "model=tpm-tis,backend.version=2.0"]
    if opts.cdrom:
        command += ["--cdrom", str(opts.cdrom)]
    if opts.tcp:
        command += [
      "--network", f"type={opts.tcp},mac={macs['tcp']}",
      "--xml", f"./devices/interface/source/@address={settings['tcp_address']}",
      "--xml", f"./devices/interface/source/@port={opts.tcp_port}",
    ]  # fmt: skip
    command.append(
        f"--qemu-commandline=-M highmem=on {qemu_networks(str(settings.get('vmnet', default_vmnet())), opts.local, opts.public, macs)}"
    )
    # --dry-run stops virt-install creating storage.
    command += ["--dry-run", "--print-xml"]
    return command


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="libvirt", description=__doc__)
    add_common_arguments(parser)
    parser.add_argument("-n", "--name", help=f"VM name (default {DEFAULT_NAME})")
    parser.add_argument(
        "-c", "--cpu-count", type=int, help=f"CPUs (default {DEFAULT_CPUS})"
    )
    parser.add_argument(
        "-m", "--mem-size", type=int, help=f"memory in MB (default {DEFAULT_MEMORY_MB})"
    )
    parser.add_argument(
        "-d",
        "--disk-size",
        type=int,
        help=f"main disk in GB (default {DEFAULT_DISK_GB})",
    )
    parser.add_argument(
        "--add-disk",
        action="append",
        default=[],
        type=int,
        metavar="GB",
        help="additional disk (repeatable)",
    )
    parser.add_argument("--local", action="store_true", help="add a vmnet-host network")
    parser.add_argument(
        "--public", action="store_true", help="add a vmnet-bridge network"
    )
    parser.add_argument(
        "--vmnet",
        choices=VMNET_MODES,
        help="management NIC: a vmnet mode (root, macOS only) or none for user-mode "
        "networking (default shared on macOS, none elsewhere)",
    )
    parser.add_argument(
        "--interface",
        action="append",
        default=[],
        metavar="SPEC",
        help="add a NIC (repeatable): udp,PORT,LOCAL | network,NAME | bridge,NAME | user, "
        "then optional mac=, model=, boot=N, address=",
    )
    parser.add_argument(
        "--tcp",
        nargs="?",
        const="client",
        choices=["client", "server"],
        help="add a TCP network (default type: client)",
    )
    parser.add_argument("--tcp-port", type=int)
    parser.add_argument(
        "--tcp-address", help=f"TCP address (default {DEFAULT_TCP_ADDRESS})"
    )
    parser.add_argument(
        "--seed-iso",
        type=Path,
        help="prebuilt cloud-init (NoCloud, label cidata) ISO to attach; no default",
    )
    parser.add_argument(
        "-g", "--graphics", help=f"graphics type (default {DEFAULT_GRAPHICS})"
    )
    parser.add_argument(
        "--virt-type", help=f"virt-install --virt-type (default {DEFAULT_VIRT_TYPE})"
    )
    parser.add_argument("--os-variant", help=f"OS info (default {DEFAULT_OS_VARIANT})")
    parser.add_argument("--cdrom", type=Path, help="installer ISO to attach")
    parser.add_argument("--no-tpm", action="store_true", help="do not add a TPM")
    parser.add_argument(
        "--no-start", action="store_true", help="define the VM but do not start it"
    )
    parser.add_argument(
        "--destroy",
        action="store_true",
        help="stop and undefine the VM (with its NVRAM) and exit; disk images are kept",
    )
    parser.add_argument(
        "--delete-disks",
        action="store_true",
        help="with --destroy, also delete the VM's disk images (default: keep them)",
    )
    parser.add_argument(
        "--print",
        nargs="?",
        const="",
        metavar="FILE",
        help="print the XML instead of creating the VM; optionally save to FILE",
    )
    return parser.parse_args(argv)


def destroy_commands(name: str) -> list[list[str]]:
    """virsh commands that stop ``name`` and undefine it together with its UEFI NVRAM."""
    return [
        ["virsh", "destroy", name],
        ["virsh", "undefine", "--nvram", name],
    ]


def destroy(name: str, delete_disks: bool = False) -> None:
    """Remove the VM; a VM that is not running is not an error.

    Disk images are kept unless ``delete_disks`` is set; installer and seed ISOs are never deleted.
    """
    images: list[Path] = []
    if delete_disks:
        # Read the paths before undefining: the definition is the only record of them.
        images = disk_images(run(["virsh", "dumpxml", name], capture=True).stdout)
    stop, undefine = destroy_commands(name)
    run(stop, capture=True, check=False)
    run(undefine)
    for image in images:
        image.unlink(missing_ok=True)
        LOG.info("deleted %s", image)
    LOG.info(
        "VM %s removed%s", name, "" if delete_disks else "; its disk images were kept"
    )


def domain_exists(name: str) -> bool:
    """Whether libvirt already knows a domain called ``name``."""
    return run(["virsh", "dominfo", name], capture=True, check=False).returncode == 0


def cli(argv: Sequence[str] | None) -> int:
    opts = parse_args(argv)
    configure_logging(opts.verbose)
    s = Settings("libvirt", load_config(opts.config))
    resolved = {
        "name": s.get("name", opts.name, default=DEFAULT_NAME),
        "cpu_count": s.get("cpu_count", opts.cpu_count, default=DEFAULT_CPUS, cast=int),
        "mem_size": s.get(
            "mem_size", opts.mem_size, default=DEFAULT_MEMORY_MB, cast=int
        ),
        "disk_size": s.get(
            "disk_size", opts.disk_size, default=DEFAULT_DISK_GB, cast=int
        ),
        "graphics": s.get("graphics", opts.graphics, default=DEFAULT_GRAPHICS),
        "virt_type": s.get("virt_type", opts.virt_type, default=DEFAULT_VIRT_TYPE),
        "os_variant": s.get("os_variant", opts.os_variant, default=DEFAULT_OS_VARIANT),
        "vmnet": s.get("vmnet", opts.vmnet, default=default_vmnet()),
        "seed_iso": s.get("seed_iso", opts.seed_iso, default=None),
        "tcp_address": s.get(
            "tcp_address", opts.tcp_address, default=DEFAULT_TCP_ADDRESS
        ),
    }
    if opts.delete_disks and not opts.destroy:
        raise ToolError("--delete-disks only applies together with --destroy")
    if opts.destroy:
        require_commands("virsh")
        destroy(resolved["name"], opts.delete_disks)
        return 0
    specs = [*opts.interface, *s.config.get("interfaces", [])]
    interfaces = [parse_interface(spec) for spec in specs]
    macs = {key: generate_mac() for key in ("shared", "local", "public", "tcp")}
    command = build_command(opts, resolved, macs)
    require_commands(
        "virt-install", *([] if opts.print is not None else ["virsh", "qemu-img"])
    )
    if opts.print is None and domain_exists(resolved["name"]):
        raise ToolError(
            f"domain {resolved['name']} already exists; remove it with "
            f"`--destroy --name {resolved['name']}` (add --delete-disks to drop its disks) "
            "or pick another --name"
        )
    LOG.info(
        "VM %s: %s CPUs, %s MB, %s GB disk",
        resolved["name"],
        resolved["cpu_count"],
        resolved["mem_size"],
        resolved["disk_size"],
    )

    xml = run(command, capture=True).stdout
    xml = add_interfaces(xml, interfaces)
    if not opts.no_tpm:
        xml = add_tpm_override(xml)

    if opts.print:
        Path(opts.print).write_text(xml, encoding="utf-8")
        LOG.info(
            "XML saved to %s; define it with `virsh define --file %s`",
            opts.print,
            opts.print,
        )
    elif opts.print is not None:
        sys.stdout.write(xml)
    else:
        create_disks(xml, [resolved["disk_size"], *opts.add_disk])
        with tempfile.TemporaryDirectory() as scratch:
            definition = Path(scratch) / f"{resolved['name']}.xml"
            definition.write_text(xml, encoding="utf-8")
            run(["virsh", "define", "--file", definition])
        if opts.no_start:
            LOG.info("VM defined; start it with `virsh start %s`", resolved["name"])
        else:
            run(["virsh", "start", resolved["name"]])
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
