# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>
"""Define and start a libvirt VM with virt-install, or print its XML; NICs via --interface and --vmnet."""

import argparse
import html
import ipaddress
import logging
import platform
import random
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree  # nosec B405

from tools.common import (
    Settings,
    ToolError,
    add_common_arguments,
    check_interface_name,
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
DEFAULT_OS_VARIANT = "ubuntu24.04"
DEFAULT_TCP_ADDRESS = "127.0.0.1"
MAC_PREFIX = "52:54:00"  # the QEMU/libvirt prefix; locally administered, unicast
# The guest firmware does not list block devices, from disk or CD, with more root ports than this.
MAX_PCIE_ROOT_PORTS = 8
# The watchdog is a conventional PCI device: for it libvirt adds a PCIe-to-PCI bridge, and one more
# root port for that bridge even when others are free. So virt-install is asked for one fewer.
REQUESTED_PCIE_ROOT_PORTS = MAX_PCIE_ROOT_PORTS - 1
VMNET_MODES = ("shared", "host", "bridged", "none")
VMNET_BACKENDS = {
    "shared": "vmnet-shared",
    "host": "vmnet-host",
    "bridged": "vmnet-bridged",
}


def generate_mac(rng: random.Random | None = None) -> str:
    """Random MAC address under the locally administered prefix."""
    rng = rng or random.Random()  # nosec B311
    return f"{MAC_PREFIX}:{rng.randrange(256):02x}:{rng.randrange(256):02x}:{rng.randrange(256):02x}"


def is_macos() -> bool:
    """vmnet is Apple's framework, so only macOS can use it."""
    return sys.platform == "darwin"


def default_virt_type() -> str:
    """``hvf`` on macOS, ``kvm`` elsewhere."""
    return "hvf" if sys.platform == "darwin" else "kvm"


def require_arm_host() -> None:
    """Refuse hosts that cannot run the aarch64 ``virt`` machine this tool describes.

    The domain uses a GICv3 interrupt controller, ``highmem`` and virtio-mmio NICs, all of which
    only exist on the ARM ``virt`` machine, so an x86_64 host would produce an unusable domain.
    """
    machine = platform.machine().lower()
    if machine not in ("arm64", "aarch64"):
        raise ToolError(
            f"this tool builds aarch64 'virt' guests and needs an ARM host, not {machine}"
        )


def default_vmnet() -> str:
    """On by default on macOS; elsewhere off, which gives a user-mode NIC."""
    return "shared" if is_macos() else "none"


def qemu_networks(
    vmnet: str,
    local: bool,
    public: bool,
    macs: dict[str, str],
    bridge_if: str = "",
) -> str:
    """The ``-netdev``/``-device`` string for the management NIC and the optional vmnet extras.

    ``vmnet="none"`` uses QEMU user-mode networking, which needs no privileges. Bridged
    networking (``--vmnet bridged`` and ``--public``) needs the host interface in ``bridge_if``.
    """
    if vmnet not in VMNET_MODES:
        raise ToolError(f"unknown vmnet mode {vmnet!r} (use {', '.join(VMNET_MODES)})")
    if vmnet == "none":
        if local or public:
            raise ToolError(
                "--local and --public need vmnet, but vmnet is off here "
                f"(--vmnet none{'' if is_macos() else '; vmnet exists only on macOS'})"
            )
        parts = [("user", "mgmt", macs["shared"])]
    else:
        if not is_macos():
            raise ToolError(
                f"--vmnet {vmnet} is only available on macOS; use --vmnet none"
            )
        parts = [(VMNET_BACKENDS[vmnet], "mgmt", macs["shared"])]
    if local:
        parts.append(("vmnet-host", "local", macs["local"]))
    if public:
        parts.append(("vmnet-bridged", "public", macs["public"]))
    if any(backend == "vmnet-bridged" for backend, _, _ in parts):
        if not bridge_if:
            raise ToolError(
                "bridged networking needs a host interface: pass --bridge-if (for example en0)"
            )
        # The value lands in a single --qemu-commandline string: no spaces or option separators.
        check_interface_name(bridge_if)
    return " ".join(
        f"-netdev {backend},id={ident}"
        f"{f',ifname={bridge_if}' if backend == 'vmnet-bridged' else ''} "
        f"-device virtio-net-device,netdev={ident},mac={mac}"
        for backend, ident, mac in parts
    )


INTERFACE_KINDS = ("udp", "network", "bridge", "user")
_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z0-9_.:-]+")


@dataclass(frozen=True)
class Interface:
    """One libvirt ``<interface>``; construction rejects values libvirt would refuse."""

    kind: str
    mac: str
    model: str = "virtio"
    boot: int | None = None
    source: str = ""  # network/bridge name
    address: str = DEFAULT_TCP_ADDRESS
    port: int = 0
    local_port: int = 0

    def __post_init__(self) -> None:
        if self.kind not in INTERFACE_KINDS:
            raise ToolError(
                f"unknown interface type {self.kind!r} (use {', '.join(INTERFACE_KINDS)})"
            )
        if not _MAC.fullmatch(self.mac):
            raise ToolError(f"invalid MAC address {self.mac!r}")
        if not _NAME.fullmatch(self.model):
            raise ToolError(f"invalid interface model {self.model!r}")
        # 1 is the disk's: booting anything ahead of it could reinstall the VM.
        if self.boot is not None and self.boot < 2:
            raise ToolError(
                f"boot order must be 2 or more, got {self.boot}: the disk always boots "
                "first, and the VM falls through to this NIC while it is empty"
            )
        if self.kind == "udp":
            for port in (self.port, self.local_port):
                if not 1 <= port <= 65535:
                    raise ToolError(f"udp port {port} is outside 1-65535")
            try:
                ipaddress.ip_address(self.address)
            except ValueError as error:
                raise ToolError(f"invalid udp address {self.address!r}") from error
        elif self.kind in ("network", "bridge"):
            if not _NAME.fullmatch(self.source):
                raise ToolError(f"invalid {self.kind} name {self.source!r}")


def parse_interface(spec: str, rng: random.Random | None = None) -> Interface:
    """Parse ``TYPE[,POSITIONAL...][,key=value...]``.

    ``udp,PORT,LOCAL``, ``network,NAME``, ``bridge,NAME`` and ``user``; the keys ``mac``,
    ``model`` and ``boot`` (and ``address`` for udp) are optional.
    """
    kind, *tokens = [token.strip() for token in spec.split(",")]
    positional = [token for token in tokens if "=" not in token]
    pairs = [
        (key, value)
        for key, _, value in (token.partition("=") for token in tokens if "=" in token)
    ]
    keys: dict[str, str] = dict(pairs)
    if len(keys) != len(pairs):
        raise ToolError(f"duplicate key in interface {spec!r}")
    unknown = set(keys) - {"mac", "model", "boot", "address"}
    if unknown:
        raise ToolError(f"unknown interface key(s) {sorted(unknown)} in {spec!r}")
    if kind not in INTERFACE_KINDS:
        raise ToolError(
            f"unknown interface type {kind!r} in {spec!r} (use {', '.join(INTERFACE_KINDS)})"
        )
    if "address" in keys and kind != "udp":
        raise ToolError(f"address= only applies to udp interfaces, in {spec!r}")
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

    def attr(value: object) -> str:
        return html.escape(str(value), quote=True)

    lines = [
        f'    <interface type="{attr(iface.kind)}">',
        f'      <mac address="{attr(iface.mac)}"/>',
    ]
    if iface.kind == "udp":
        lines += [
            f'      <source address="{attr(iface.address)}" port="{iface.port}">',
            f'        <local address="{attr(iface.address)}" port="{iface.local_port}"/>',
            "      </source>",
        ]
    elif iface.kind in ("network", "bridge"):
        lines.append(f'      <source {iface.kind}="{attr(iface.source)}"/>')
    lines.append(f'      <model type="{attr(iface.model)}"/>')
    if iface.boot is not None:
        lines.append(f'      <boot order="{iface.boot}"/>')
    lines.append("    </interface>")
    return "\n".join(lines) + "\n"


def use_device_boot_order(xml: str, interfaces: Sequence[Interface]) -> str:
    """Give disks their own boot order when a NIC has one.

    libvirt rejects ``<os><boot>`` next to per-device ``<boot order>``, so the former are
    replaced; each takes the lowest number the NICs leave free, so the disk is always 1.
    """
    taken = {iface.boot for iface in interfaces if iface.boot is not None}
    if not taken:
        return xml
    entry = r"""<boot dev=['"](\w+)['"]\s*/>"""
    devices = re.findall(entry, xml)
    xml = re.sub(rf"[ \t]*{entry}\n?", "", xml)
    order = 0
    for dev in devices:
        kind = {"hd": "disk", "cdrom": "cdrom"}.get(dev)
        if kind is None:
            continue
        order += 1
        while order in taken:
            order += 1
        xml = re.sub(
            rf"""(<disk\b[^>]*\bdevice=['"]{kind}['"].*?)(</disk>)""",
            rf'\1<boot order="{order}"/>\2',
            xml,
            count=1,
            flags=re.DOTALL,
        )
    return xml


def add_interfaces(xml: str, interfaces: Sequence[Interface]) -> str:
    """Insert the interfaces, in order, at the end of ``<devices>``."""
    if not interfaces:
        return xml
    macs = [iface.mac.lower() for iface in interfaces]
    if len(set(macs)) != len(macs):
        raise ToolError("two --interface entries share a MAC address")
    orders = [iface.boot for iface in interfaces if iface.boot is not None]
    if len(set(orders)) != len(orders):
        raise ToolError("two --interface entries share a boot order")
    if "</devices>" not in xml:
        raise ToolError("the domain XML has no <devices> section to add interfaces to")
    block = "".join(interface_xml(iface) for iface in interfaces)
    return xml.replace("</devices>", block + "  </devices>", 1)


QEMU_NAMESPACE = "http://libvirt.org/schemas/domain/qemu/1.0"
# Recent QEMU on Apple's Hypervisor.framework rejects the TPM's PPI region (HV_BAD_ARGUMENT).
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
    if "</domain>" not in xml:
        raise ToolError("the domain XML has no </domain> to add the TPM override to")
    # virt-install declares the namespace on <qemu:commandline>, which does not cover a sibling
    # <qemu:override>, so it must be declared on <domain> itself.
    if not re.search(r"<domain\b[^>]*\sxmlns:qemu=", xml):
        xml = xml.replace("<domain", f'<domain xmlns:qemu="{QEMU_NAMESPACE}"', 1)
    return xml.replace("</domain>", TPM_OVERRIDE + "</domain>", 1)


def root_ports(xml: str) -> int:
    """How many PCIe root ports the domain has."""
    try:
        root = ElementTree.fromstring(xml)  # nosec B314
    except ElementTree.ParseError as error:
        raise ToolError(f"cannot read the domain XML: {error}") from error
    return len(root.findall("./devices/controller[@model='pcie-root-port']"))


def define_domain(name: str, definition: Path) -> None:
    """Define the domain, and undefine it again if libvirt gave it too many root ports.

    libvirt assigns the ports, adding more than were asked for when the devices need them, so
    the count is only known once it has defined the domain.
    """
    run(["virsh", "define", "--file", definition])
    try:
        ports = root_ports(run(["virsh", "dumpxml", name], capture=True).stdout)
        if ports > MAX_PCIE_ROOT_PORTS:
            raise ToolError(
                f"the VM needs {ports} PCIe root ports but cannot boot with more than "
                f"{MAX_PCIE_ROOT_PORTS}; use fewer of --add-disk, --interface, --tcp, "
                "--graphics, --seed-iso and --cdrom"
            )
    except (ToolError, OSError) as error:
        try:
            run(["virsh", "undefine", "--nvram", name])
        except ToolError as rollback:
            raise ToolError(
                f"{error}; it is still defined ({rollback}): "
                f"remove it with `--destroy --name {name}`"
            ) from error
        raise


def _disk_elements(xml: str) -> list[ElementTree.Element]:
    root = ElementTree.fromstring(xml)  # nosec B314
    return root.findall("./devices/disk[@device='disk']")


def disk_images(xml: str) -> list[Path]:
    """File paths of the domain's hard disks, in order (block devices are not listed)."""
    return [
        Path(source.attrib["file"])
        for disk in _disk_elements(xml)
        if (source := disk.find("source")) is not None and "file" in source.attrib
    ]


def remove_images(images: Sequence[Path]) -> None:
    """Delete rollback leftovers; a file that cannot be removed is reported, not raised."""
    for image in images:
        try:
            image.unlink(missing_ok=True)
        except OSError as error:
            LOG.error("could not remove %s: %s", image, error)


def create_disks(xml: str, sizes_gb: Sequence[int]) -> list[Path]:
    """Create the qcow2 disks the XML references; return the ones this call created.

    An image that already exists is reused as is, whatever its size.
    """
    elements, images = _disk_elements(xml), disk_images(xml)
    if len(images) != len(elements):
        raise ToolError(
            "the domain has disks that are not image files, which this tool cannot create"
        )
    if len(images) != len(sizes_gb):
        raise ToolError(
            f"the domain has {len(images)} disk(s) but {len(sizes_gb)} size(s) were given"
        )
    created: list[Path] = []
    try:
        for path, size in zip(images, sizes_gb, strict=True):
            if path.is_symlink() and not path.exists():
                # exists() is False for a dangling link, and qemu-img would follow it and
                # create the image wherever it points.
                raise ToolError(
                    f"{path} is a symlink to {path.readlink()}, which does not exist; "
                    "remove the link or create its target"
                )
            if path.exists():
                LOG.info("Reusing disk %s", path)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            # Track it first: a failed qemu-img can leave a partial file behind.
            created.append(path)
            run(["qemu-img", "create", "-f", "qcow2", path, f"{size}G"])
    except (ToolError, OSError):
        # Do not leave half a set of images behind to block the next attempt.
        remove_images(created)
        raise
    return created


def _attribute(path: Path) -> str:
    """``path`` as virt-install writes it inside a double-quoted XML attribute."""
    text = str(path)
    for char, entity in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;")):
        text = text.replace(char, entity)
    return text


def reuse_kept_main_disk(xml: str, name: str) -> str:
    """Point the main disk back at ``<name>.qcow2`` when an earlier ``--destroy`` kept it.

    virt-install picks ``<name>-1.qcow2`` when ``<name>.qcow2`` exists, which would leave a second
    image next to the kept one. The kept disk is reused as is, like any existing image. A dangling
    symlink at that name has nothing to reuse and would stay occupied, so it is an error.
    """
    images = disk_images(xml)
    if not images:
        return xml
    chosen = images[0]
    kept = chosen.parent / f"{name}.qcow2"
    if chosen == kept:
        return xml
    if kept.is_symlink() and not kept.exists():
        raise ToolError(
            f"{kept} is a symlink to {kept.readlink()}, which does not exist; remove the link "
            "or pick another --name"
        )
    if not kept.exists():
        return xml
    old, new = (f'file="{_attribute(path)}"' for path in (chosen, kept))
    if xml.count(old) != 1:
        raise ToolError(f"cannot point the main disk of the domain at {kept}")
    LOG.info(
        "Reusing %s, kept by an earlier --destroy, instead of %s", kept, chosen.name
    )
    return xml.replace(old, new, 1)


def cdrom_disk(path: object) -> str:
    """The ``--disk`` value that attaches ``path`` as a read-only cdrom."""
    # virt-install splits the value like a shell word list with commas for spaces.
    quoted = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'path="{quoted}",device=cdrom,bus=scsi,readonly=on'


def build_command(
    opts: argparse.Namespace, settings: dict[str, object], macs: dict[str, str]
) -> list[str]:
    """The ``virt-install`` argv that prints the domain XML without creating anything."""
    if opts.tcp and not opts.tcp_port:
        raise ToolError("--tcp-port is required when --tcp is enabled")
    disks = ["--disk", f"size={settings['disk_size']}"]
    for size in opts.add_disk:
        disks += ["--disk", f"size={size}"]
    # Attached as a disk: virt-install's --cdrom prints two domain documents. It goes before
    # the seed ISO because the firmware boots the first cdrom.
    if opts.cdrom:
        installer = Path(opts.cdrom).resolve()
        if not installer.is_file():
            raise ToolError(f"installer ISO not found: {opts.cdrom}")
        disks += ["--disk", cdrom_disk(installer)]
    seed_iso = settings.get("seed_iso")
    if seed_iso:
        if not Path(str(seed_iso)).is_file():
            raise ToolError(
                f"seed ISO not found: {seed_iso} "
                "(pass a prebuilt NoCloud ISO with volume label cidata)"
            )
        # Kept attached on every boot (read-only) so cloud-init always sees the same seed.
        disks += ["--disk", cdrom_disk(seed_iso)]
    command = [
        "virt-install",
        f"--virt-type={settings['virt_type']}",
        f"--name={settings['name']}",
        f"--osinfo={settings['os_variant']}",
        "--feature",
        "gic.version=3",
        "--memballoon",
        "model=virtio",
        "--watchdog",
        "model=i6300esb,action=reset",
        "--channel",
        "target.name=org.libguestfs.channel.0",
        "--channel",
        "target.name=org.qemu.guest_agent.0",
        "--boot",
        # The empty disk is tried first, so the installer runs once and then the disk boots.
        "hd,cdrom,menu=on" if opts.cdrom else "hd,menu=on",
        "--cpu",
        "host-passthrough",
        f"--vcpus={settings['cpu_count']}",
        f"--memory={settings['mem_size']}",
        *disks,
        # virt-install adds 14 root ports on its own, which leaves the guest unbootable.
        "--controller",
        f"num_pcie_root_ports={REQUESTED_PCIE_ROOT_PORTS}",
        f"--graphics={settings['graphics']}",
        "--network",
        "none",
    ]
    # virt-install adds a TPM for the OS variant unless told otherwise, so --no-tpm must say so.
    command += ["--tpm", "none" if opts.no_tpm else "model=tpm-tis,backend.version=2.0"]
    if opts.tcp:
        command += [
            "--network",
            f"type={opts.tcp},mac={macs['tcp']}",
            "--xml",
            f"./devices/interface/source/@address={settings['tcp_address']}",
            "--xml",
            f"./devices/interface/source/@port={opts.tcp_port}",
        ]
    vmnet_args = qemu_networks(
        str(settings.get("vmnet", default_vmnet())),
        opts.local,
        opts.public,
        macs,
        str(settings.get("bridge_if") or ""),
    )
    command.append(f"--qemu-commandline=-M highmem=on {vmnet_args}")
    # --dry-run stops virt-install creating storage.
    command += ["--dry-run", "--print-xml"]
    return command


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tools libvirt", description=__doc__)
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
        "then optional mac=, model=, boot=N from 2 (and address= for udp)",
    )
    parser.add_argument(
        "--bridge-if",
        help="host interface for bridged networking (--vmnet bridged, --public), e.g. en0",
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
        "--virt-type",
        help="virt-install --virt-type (default: hvf on macOS, kvm elsewhere)",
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


_VM_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def domain_exists(name: str) -> bool:
    """Whether libvirt knows a domain called ``name``.

    Only virsh's "not found" answer means absent; any other failure (libvirtd down, wrong
    connection, permissions) raises instead of looking like a free name.
    """
    result = run(["virsh", "dominfo", name], capture=True, check=False)
    if result.returncode == 0:
        return True
    error = (result.stderr or "").strip().lower()
    if "failed to get domain" in error or "domain not found" in error:
        return False
    raise ToolError(f"cannot query libvirt about {name}: {error or 'virsh failed'}")


def disks_used_by_others(name: str, images: Sequence[Path]) -> set[Path]:
    """The ``images`` that a domain other than ``name`` also lists as a disk source."""
    others = run(["virsh", "list", "--all", "--name"], capture=True).stdout.split()
    # Several paths can name one disk (a symlink and its target), so keep every alias.
    wanted: dict[Path, list[Path]] = {}
    for image in images:
        wanted.setdefault(image.resolve(), []).append(image)
    shared: set[Path] = set()
    for other in (domain for domain in others if domain != name):
        # Fail closed: when another domain cannot be inspected, its disks might be shared.
        listing = run(["virsh", "domblklist", other, "--details"], capture=True).stdout
        for line in listing.splitlines()[2:]:
            fields = line.split(None, 3)
            if len(fields) == 4:
                shared.update(wanted.get(Path(fields[3].strip()).resolve(), []))
    return shared


def destroy(name: str, delete_disks: bool = False) -> None:
    """Stop and undefine the VM with its NVRAM; keep its disk images unless ``delete_disks``.

    The domain is stopped first and only undefined once that worked, so a VM that is still
    running never loses its disks. Disks another domain uses, and installer or seed ISOs, are
    never deleted.
    """
    if not domain_exists(name):
        raise ToolError(f"domain {name} does not exist")
    images: list[Path] = []
    if delete_disks:
        # Read the paths before undefining: the definition is the only record of them.
        images = disk_images(run(["virsh", "dumpxml", name], capture=True).stdout)
    # Decide what may be deleted before changing anything: when another domain cannot be
    # inspected this stops with the VM still defined, so the command can simply be retried.
    shared = disks_used_by_others(name, images) if delete_disks else set()
    if run(["virsh", "domstate", name], capture=True).stdout.strip() != "shut off":
        run(["virsh", "destroy", name])
    run(["virsh", "undefine", "--nvram", name])
    if domain_exists(name):
        raise ToolError(f"domain {name} is still defined after undefine")
    LOG.info("VM %s removed", name)
    if not delete_disks:
        LOG.info("its disk images were kept")
        return
    failed: list[str] = []
    for image in images:
        if image in shared:
            LOG.warning("kept %s: another domain uses it", image)
            continue
        try:
            image.unlink(missing_ok=True)
            LOG.info("deleted %s", image)
        except OSError as error:
            LOG.error("could not delete %s: %s", image, error)
            failed.append(str(image))
    if failed:
        raise ToolError(
            f"VM removed, but these disks could not be deleted: {', '.join(failed)}"
        )


def config_interfaces(config: dict[str, object]) -> list[str]:
    """The ``interfaces`` list from the config file, which must hold strings."""
    value = config.get("interfaces", [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ToolError("config key 'interfaces' must be a list of strings")
    return value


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
        "virt_type": s.get("virt_type", opts.virt_type, default=default_virt_type()),
        "os_variant": s.get("os_variant", opts.os_variant, default=DEFAULT_OS_VARIANT),
        "vmnet": s.get("vmnet", opts.vmnet, default=default_vmnet()),
        "bridge_if": s.get("bridge_if", opts.bridge_if, default=""),
        "seed_iso": s.get("seed_iso", opts.seed_iso, default=None),
        "tcp_address": s.get(
            "tcp_address", opts.tcp_address, default=DEFAULT_TCP_ADDRESS
        ),
    }
    name = str(resolved["name"])
    if not _VM_NAME.fullmatch(name):
        raise ToolError(
            f"invalid VM name {name!r}: use letters, digits, '.', '_' and '-'"
        )
    if opts.delete_disks and not opts.destroy:
        raise ToolError("--delete-disks only applies together with --destroy")
    if opts.destroy:
        require_commands("virsh")
        destroy(name, opts.delete_disks)
        return 0
    specs = [*opts.interface, *config_interfaces(s.config)]
    interfaces = [parse_interface(spec) for spec in specs]
    macs = {key: generate_mac() for key in ("shared", "local", "public", "tcp")}
    require_arm_host()
    command = build_command(opts, resolved, macs)
    require_commands(
        "virt-install", *([] if opts.print is not None else ["virsh", "qemu-img"])
    )
    if opts.print is None and domain_exists(name):
        raise ToolError(
            f"domain {name} already exists; remove it with `--destroy --name {name}` "
            "(add --delete-disks to drop its disks) or pick another --name"
        )
    LOG.info(
        "VM %s: %s CPUs, %s MB, %s GB disk",
        name,
        resolved["cpu_count"],
        resolved["mem_size"],
        resolved["disk_size"],
    )

    xml = run(command, capture=True).stdout
    xml = use_device_boot_order(add_interfaces(xml, interfaces), interfaces)
    if not opts.no_tpm and "<tpm" in xml:
        xml = add_tpm_override(xml)
    xml = reuse_kept_main_disk(xml, name)

    if opts.print is not None:
        LOG.warning(
            "the %d PCIe root port limit is only checked when this tool defines the VM",
            MAX_PCIE_ROOT_PORTS,
        )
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
        created = create_disks(xml, [resolved["disk_size"], *opts.add_disk])
        try:
            with tempfile.TemporaryDirectory() as scratch:
                definition = Path(scratch) / f"{name}.xml"
                definition.write_text(xml, encoding="utf-8")
                define_domain(name, definition)
        except (ToolError, OSError):
            # Do not leave images behind for a VM that is not defined; keep them if it still is.
            try:
                if not domain_exists(name):
                    remove_images(created)
            except ToolError as query:
                # The original error matters more; say what was left behind.
                LOG.warning("%s; keeping %s", query, ", ".join(map(str, created)))
            raise
        if opts.no_start:
            LOG.info("VM defined; start it with `virsh start %s`", name)
        else:
            try:
                run(["virsh", "start", name])
            except ToolError as error:
                raise ToolError(
                    f"{error}; the domain is defined but not running: fix the cause and "
                    f"`virsh start {name}`, or remove it with `--destroy --name {name}`"
                ) from error
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
