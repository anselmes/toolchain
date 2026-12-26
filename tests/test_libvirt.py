# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import argparse
import contextlib
import io
import json
import logging
import random
import shlex
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from tools import libvirt
from tools.common import ToolError

MACS = {"shared": "m1", "local": "m2", "public": "m3", "tcp": "m4"}
SETTINGS = {
    "name": "vm0",
    "cpu_count": 2,
    "mem_size": 8192,
    "disk_size": 64,
    "graphics": "none",
    "virt_type": "hvf",
    "os_variant": "u",
    "tcp_address": "127.0.0.1",
    "vmnet": "none",
}


def seeded(seed: int) -> random.Random:
    return random.Random(seed)  # nosec B311 # a reproducible test MAC, not a secret


def options(**overrides: object) -> argparse.Namespace:
    """The parsed defaults, so tests cannot drift from ``parse_args``."""
    namespace = libvirt.parse_args([])
    vars(namespace).update(overrides)
    return namespace


def domain_xml(disk: Path) -> str:
    return (
        '<domain type="hvf"><devices>'
        f'<disk device="disk"><source file="{disk}"/></disk>'
        '<tpm model="tpm-tis"/>'
        '</devices><qemu:commandline xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0">'
        '<qemu:arg value="-M"/></qemu:commandline></domain>'
    )


def ports_xml(count: int) -> str:
    port = '<controller type="pci" model="pcie-root-port"/>'
    return f"<domain><devices>{port * count}</devices></domain>"


class PciePortTests(unittest.TestCase):
    def define(self, ports: int) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run(command: list, **_: object) -> mock.Mock:
            calls.append([str(part) for part in command])
            return mock.Mock(returncode=0, stdout=ports_xml(ports))

        with mock.patch.object(libvirt, "run", fake_run):
            try:
                libvirt.define_domain("vm0", Path("vm0.xml"))
            except ToolError as error:
                calls.append(["error", str(error)])
        return calls

    def test_a_failed_rollback_keeps_the_reason(self) -> None:
        def fake_run(command: list, **_: object) -> mock.Mock:
            if command[1] == "undefine":
                raise ToolError("undefine failed")
            return mock.Mock(returncode=0, stdout=ports_xml(9))

        with (
            mock.patch.object(libvirt, "run", fake_run),
            self.assertRaises(ToolError) as caught,
        ):
            libvirt.define_domain("vm0", Path("vm0.xml"))
        for part in ("9 PCIe root ports", "undefine failed", "still defined"):
            self.assertIn(part, str(caught.exception))

    def test_virt_install_leaves_a_root_port_for_the_watchdog_bridge(self) -> None:
        cmd = libvirt.build_command(options(), SETTINGS, MACS)
        self.assertEqual(cmd[cmd.index("--controller") + 1], "num_pcie_root_ports=7")

    def test_a_domain_with_eight_ports_stays_defined(self) -> None:
        self.assertEqual([call[1] for call in self.define(8)], ["define", "dumpxml"])

    def test_a_domain_with_nine_ports_is_undefined(self) -> None:
        calls = self.define(9)
        self.assertEqual(calls[2], ["virsh", "undefine", "--nvram", "vm0"])
        self.assertIn("needs 9 PCIe root ports", calls[-1][1])

    def test_unreadable_xml_is_a_tool_error(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.root_ports("<domain/><domain/>")


class BuildCommandTests(unittest.TestCase):
    def test_basic_and_disks(self) -> None:
        cmd = libvirt.build_command(options(add_disk=[128]), SETTINGS, MACS)
        self.assertEqual(cmd.count("--disk"), 2)

    def test_the_management_nic_follows_vmnet(self) -> None:
        with mock.patch.object(libvirt, "is_macos", return_value=True):
            shared = libvirt.build_command(
                options(), {**SETTINGS, "vmnet": "shared"}, MACS
            )
        self.assertTrue(any("vmnet-shared,id=mgmt" in part for part in shared))
        none = libvirt.build_command(options(), SETTINGS, MACS)
        self.assertTrue(any("-netdev user,id=mgmt" in part for part in none))

    def test_tcp_requires_port_and_renders_its_network(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.build_command(options(tcp="client"), SETTINGS, MACS)
        cmd = libvirt.build_command(
            options(tcp="server", tcp_port=9000), SETTINGS, MACS
        )
        self.assertIn("type=server,mac=m4", cmd)
        self.assertIn("./devices/interface/source/@address=127.0.0.1", cmd)
        self.assertIn("./devices/interface/source/@port=9000", cmd)

    def test_print_xml_is_always_a_dry_run(self) -> None:
        cmd = libvirt.build_command(options(print=""), SETTINGS, MACS)
        self.assertEqual(cmd[-2:], ["--dry-run", "--print-xml"])

    def test_seed_iso_is_a_readonly_scsi_cdrom_after_data_disks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp, "seed.iso")
            iso.write_text("", encoding="utf-8")
            settings = {**SETTINGS, "seed_iso": str(iso)}
            cmd = libvirt.build_command(options(add_disk=[128]), settings, MACS)
        disks = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--disk"]
        self.assertEqual(disks[:2], ["size=64", "size=128"])
        self.assertEqual(disks[2], f'path="{iso}",device=cdrom,bus=scsi,readonly=on')

    def test_a_comma_in_the_seed_iso_path_is_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp, "cloud,init.iso")
            iso.write_text("", encoding="utf-8")
            settings = {**SETTINGS, "seed_iso": str(iso)}
            cmd = libvirt.build_command(options(), settings, MACS)
        disk = next(part for part in cmd if "device=cdrom" in part)
        self.assertIn('cloud,init.iso",device=cdrom', disk)

    def test_cdrom_paths_survive_virt_installs_splitting(self) -> None:
        for path in (
            "/i/a,b.iso",
            "/i/Bob's.iso",
            '/i/q"uote.iso',
            "/i/back\\slash.iso",
        ):
            with self.subTest(path=path):
                splitter = shlex.shlex(libvirt.cdrom_disk(path), posix=True)
                splitter.commenters = ""
                splitter.whitespace = ","
                splitter.whitespace_split = True
                self.assertEqual(next(iter(splitter)), f"path={path}")

    def test_two_interfaces_cannot_share_a_boot_order(self) -> None:
        nics = [libvirt.parse_interface("user,boot=2") for _ in range(2)]
        with self.assertRaisesRegex(ToolError, "boot order"):
            libvirt.add_interfaces("<devices></devices>", nics)

    def test_a_network_boot_nic_moves_disk_boot_order_onto_the_devices(self) -> None:
        xml = (
            '<os>\n  <boot dev="hd"/>\n  <boot dev="cdrom"/>\n</os>\n'
            '<disk type="file" device="disk">\n</disk>\n'
            '<disk type="file" device="cdrom">\n</disk>\n'
        )
        nic = libvirt.parse_interface("user,boot=2")
        result = libvirt.use_device_boot_order(xml, [nic])
        self.assertNotIn("<boot dev", result)
        disk, cdrom = result.split('device="cdrom"')
        self.assertIn('<boot order="1"/>', disk)
        self.assertIn('<boot order="3"/>', cdrom)
        plain = libvirt.parse_interface("user")
        self.assertEqual(libvirt.use_device_boot_order(xml, [plain]), xml)

    def test_missing_seed_iso_fails_before_anything_runs(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.build_command(
                options(), {**SETTINGS, "seed_iso": "/nonexistent/seed.iso"}, MACS
            )

    def test_no_seed_means_no_cdrom(self) -> None:
        cmd = libvirt.build_command(options(), SETTINGS, MACS)
        self.assertFalse(any("device=cdrom" in part for part in cmd))

    def test_the_installer_is_a_cdrom_disk_booted_after_the_empty_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso, seed = Path(tmp, "u.iso"), Path(tmp, "seed.iso")
            iso.touch()
            seed.touch()
            cmd = libvirt.build_command(
                options(no_tpm=True, cdrom=iso),
                {**SETTINGS, "seed_iso": seed},
                MACS,
            )
        self.assertNotIn("--cdrom", cmd)
        cdroms = [part for part in cmd if "device=cdrom" in part]
        self.assertIn("u.iso", cdroms[0])
        self.assertIn("seed.iso", cdroms[1])
        self.assertEqual(cmd[cmd.index("--boot") + 1], "hd,cdrom,menu=on")
        self.assertEqual(cmd[cmd.index("--tpm") + 1], "none")

    def test_a_missing_installer_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.build_command(
                options(cdrom=Path("/nonexistent.iso")), SETTINGS, MACS
            )


class XmlTests(unittest.TestCase):
    def test_tpm_override_is_added_once(self) -> None:
        patched = libvirt.add_tpm_override('<domain type="hvf"><devices/></domain>')
        self.assertIn(
            'xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"', patched
        )
        self.assertIn('name="ppi" type="bool" value="false"', patched)
        self.assertEqual(libvirt.add_tpm_override(patched), patched)

    def test_override_declares_the_namespace_on_domain(self) -> None:
        # virt-install declares xmlns:qemu only on <qemu:commandline>.
        patched = libvirt.add_tpm_override(domain_xml(Path("/v/a")))
        self.assertIn(
            '<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0" type',
            patched,
        )
        self.assertEqual(libvirt.disk_images(patched), [Path("/v/a")])

    def test_a_missing_marker_is_an_error_not_a_silent_no_op(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.add_tpm_override("<domain>")
        with self.assertRaises(ToolError):
            libvirt.add_interfaces("<domain/>", [libvirt.parse_interface("user")])

    def test_disk_images_skip_cdroms(self) -> None:
        xml = (
            "<domain><devices>"
            '<disk type="file" device="disk"><source file="/v/a.qcow2"/></disk>'
            '<disk type="file" device="cdrom"><source file="/v/u.iso"/></disk>'
            "</devices></domain>"
        )
        self.assertEqual(libvirt.disk_images(xml), [Path("/v/a.qcow2")])

    def test_mac_uses_the_locally_administered_qemu_prefix(self) -> None:
        mac = libvirt.generate_mac(seeded(1))
        self.assertRegex(mac, r"^52:54:00(:[0-9a-f]{2}){3}$")
        self.assertEqual(mac, libvirt.generate_mac(seeded(1)))
        self.assertTrue(int(mac.split(":")[0], 16) & 0x02)


BMH_01_INTERFACE = """    <interface type="udp">
      <mac address="54:54:00:89:52:06"/>
      <source address="127.0.0.1" port="12001">
        <local address="127.0.0.1" port="11001"/>
      </source>
      <model type="virtio"/>
      <boot order="2"/>
    </interface>
"""


class InterfaceTests(unittest.TestCase):
    def test_udp_renders_like_the_working_example(self) -> None:
        iface = libvirt.parse_interface("udp,12001,11001,mac=54:54:00:89:52:06,boot=2")
        self.assertEqual(libvirt.interface_xml(iface), BMH_01_INTERFACE)

    def test_mac_is_generated_deterministically_and_defaults_apply(self) -> None:
        iface = libvirt.parse_interface("udp,1,2", seeded(7))
        self.assertEqual(iface.mac, libvirt.parse_interface("udp,1,2", seeded(7)).mac)
        self.assertIsNone(iface.boot)
        self.assertEqual(iface.model, "virtio")
        self.assertNotIn("<boot", libvirt.interface_xml(iface))

    def test_address_override_and_whitespace(self) -> None:
        iface = libvirt.parse_interface(" udp , 1 , 2 , address=10.0.0.5 ")
        self.assertIn('address="10.0.0.5" port="1"', libvirt.interface_xml(iface))

    def test_network_bridge_and_user(self) -> None:
        self.assertIn(
            '<source network="default"/>',
            libvirt.interface_xml(libvirt.parse_interface("network,default")),
        )
        self.assertIn(
            '<source bridge="br0"/>',
            libvirt.interface_xml(libvirt.parse_interface("bridge,br0,model=e1000")),
        )
        user = libvirt.interface_xml(libvirt.parse_interface("user"))
        self.assertIn('<interface type="user">', user)
        self.assertNotIn("<source", user)

    def test_bad_specs_are_rejected_for_the_right_reason(self) -> None:
        cases = {
            "tap,x": "unknown interface type",
            "udp,1": "positional",
            "udp,a,b": "invalid number",
            "udp,0,5": "outside 1-65535",
            "udp,1,70000": "outside 1-65535",
            "network": "positional",
            'network,my"net': "invalid network name",
            "user,x": "positional",
            "udp,1,2,color=red": "unknown interface key",
            "udp,1,2,boot=abc": "invalid number",
            "udp,1,2,boot=0": "boot order",
            "udp,1,2,boot=1": "boot order",
            "udp,1,2,mac=zz": "invalid MAC",
            "udp,1,2,address=nope": "invalid udp address",
            "udp,1,2,boot=1,boot=2": "duplicate key",
            "network,default,address=1.2.3.4": "only applies to udp",
        }
        for spec, reason in cases.items():
            with self.subTest(spec=spec), self.assertRaises(ToolError) as caught:
                libvirt.parse_interface(spec)
            self.assertIn(reason, str(caught.exception))

    def test_direct_construction_is_validated_too(self) -> None:
        for bad in (
            dict(kind="udp", mac="52:54:00:00:00:01", port=0, local_port=5),
            dict(kind="network", mac="52:54:00:00:00:01", source=""),
            dict(kind="tap", mac="52:54:00:00:00:01"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                libvirt.Interface(**bad)

    def test_interfaces_go_before_the_end_of_devices_in_order(self) -> None:
        xml = "<domain><devices><disk/></devices></domain>"
        first, second = (libvirt.parse_interface(f"udp,{n},{n + 1}") for n in (10, 20))
        patched = libvirt.add_interfaces(xml, [first, second])
        self.assertLess(patched.index('port="10"'), patched.index('port="20"'))
        self.assertLess(patched.index("</interface>"), patched.index("</devices>"))
        self.assertEqual(libvirt.add_interfaces(xml, []), xml)

    def test_duplicate_macs_are_rejected(self) -> None:
        pair = [libvirt.parse_interface("udp,1,2,mac=52:54:00:00:00:01")] * 2
        with self.assertRaises(ToolError):
            libvirt.add_interfaces("<domain><devices/></domain>", pair)


class VmnetTests(unittest.TestCase):
    def test_modes_on_macos(self) -> None:
        with mock.patch.object(libvirt, "is_macos", return_value=True):
            self.assertEqual(libvirt.default_vmnet(), "shared")
            shared = libvirt.qemu_networks("shared", True, False, MACS)
            self.assertIn("-netdev vmnet-shared,id=mgmt", shared)
            self.assertIn("vmnet-host,id=local", shared)
            self.assertIn(
                "-netdev vmnet-host,id=mgmt",
                libvirt.qemu_networks("host", False, False, MACS),
            )

    def test_bridged_uses_the_real_backend_and_needs_an_interface(self) -> None:
        with mock.patch.object(libvirt, "is_macos", return_value=True):
            with self.assertRaises(ToolError):
                libvirt.qemu_networks("bridged", False, False, MACS)
            with self.assertRaises(ToolError):
                libvirt.qemu_networks("shared", False, True, MACS)
            bridged = libvirt.qemu_networks("bridged", False, False, MACS, "en0")
            self.assertIn("-netdev vmnet-bridged,id=mgmt,ifname=en0", bridged)
            public = libvirt.qemu_networks("shared", False, True, MACS, "en0")
            self.assertIn("vmnet-bridged,id=public,ifname=en0", public)
            self.assertNotIn("vmnet-bridge,", public)

    def test_a_bridge_interface_cannot_inject_qemu_options(self) -> None:
        with mock.patch.object(libvirt, "is_macos", return_value=True):
            for bad in ("en0 -device x", "en0,id=y", "-x", "en 0"):
                with self.subTest(bridge_if=bad), self.assertRaises(ToolError):
                    libvirt.qemu_networks("bridged", False, False, MACS, bad)

    def test_none_uses_a_user_mode_nic_without_vmnet(self) -> None:
        self.assertEqual(
            libvirt.qemu_networks("none", False, False, MACS),
            "-netdev user,id=mgmt -device virtio-net-device,netdev=mgmt,mac=m1",
        )
        with self.assertRaises(ToolError) as caught:
            libvirt.qemu_networks("none", True, False, MACS)
        self.assertIn("--local and --public need vmnet", str(caught.exception))

    def test_linux_defaults_to_none_and_rejects_vmnet(self) -> None:
        with mock.patch.object(libvirt, "is_macos", return_value=False):
            self.assertEqual(libvirt.default_vmnet(), "none")
            with self.assertRaises(ToolError):
                libvirt.qemu_networks("shared", False, False, MACS)
            with self.assertRaises(ToolError) as caught:
                libvirt.qemu_networks("none", False, True, MACS)
            self.assertIn("only on macOS", str(caught.exception))

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.qemu_networks("tap", False, False, MACS)


class DiskTests(unittest.TestCase):
    def test_create_disks_creates_only_what_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            existing, fresh = Path(tmp, "a.qcow2"), Path(tmp, "sub", "b.qcow2")
            existing.touch()
            xml = (
                "<domain><devices>"
                f'<disk device="disk"><source file="{existing}"/></disk>'
                f'<disk device="disk"><source file="{fresh}"/></disk>'
                f'<disk device="cdrom"><source file="{tmp}/seed.iso"/></disk>'
                "</devices></domain>"
            )
            with mock.patch.object(libvirt, "run") as run:
                created = libvirt.create_disks(xml, [64, 128])
            self.assertEqual(created, [fresh])
            run.assert_called_once_with(
                ["qemu-img", "create", "-f", "qcow2", fresh, "128G"]
            )
            self.assertTrue(fresh.parent.is_dir())

    def test_a_size_mismatch_or_block_disk_is_an_error(self) -> None:
        one = domain_xml(Path("/v/a.qcow2"))
        with mock.patch.object(libvirt, "run"):
            with self.assertRaises(ToolError):
                libvirt.create_disks(one, [64, 128])
            block = (
                '<domain><devices><disk device="disk"><source dev="/dev/sdb"/></disk>'
                "</devices></domain>"
            )
            with self.assertRaises(ToolError):
                libvirt.create_disks(block, [64])

    def test_a_kept_main_disk_is_reused_instead_of_the_renamed_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kept = Path(tmp, "vm0.qcow2")
            kept.touch()
            renamed = domain_xml(Path(tmp, "vm0-1.qcow2"))
            fixed = libvirt.reuse_kept_main_disk(renamed, "vm0")
            self.assertEqual(libvirt.disk_images(fixed), [kept])
            self.assertNotIn("vm0-1", fixed)
            with mock.patch.object(libvirt, "run") as qemu_img:
                self.assertEqual(libvirt.create_disks(fixed, [1]), [])
            qemu_img.assert_not_called()  # nothing is created: the kept disk is used as is

    def test_other_main_disks_are_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            same = domain_xml(Path(tmp, "vm0.qcow2"))
            self.assertEqual(libvirt.reuse_kept_main_disk(same, "vm0"), same)
            other = domain_xml(Path(tmp, "other.qcow2"))
            self.assertEqual(libvirt.reuse_kept_main_disk(other, "other"), other)
            # renamed for another reason: nothing kept to reuse
            renamed = domain_xml(Path(tmp, "vm0-1.qcow2"))
            self.assertEqual(libvirt.reuse_kept_main_disk(renamed, "vm0"), renamed)
            self.assertEqual(
                libvirt.reuse_kept_main_disk("<domain/>", "vm0"), "<domain/>"
            )

    def test_a_dangling_symlink_in_the_way_is_an_error_not_a_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "vm0.qcow2").symlink_to(Path(tmp, "gone.qcow2"))
            renamed = domain_xml(Path(tmp, "vm0-1.qcow2"))
            with self.assertRaises(ToolError) as caught:
                libvirt.reuse_kept_main_disk(renamed, "vm0")
            self.assertIn("symlink", str(caught.exception))


class FakeVirsh:
    """Records every command and answers the virsh calls the tool makes."""

    def __init__(
        self, xml: str = "", state: str = "running", defined: bool = True
    ) -> None:
        self.calls: list[list[str]] = []
        self.xml, self.state, self.defined = xml, state, defined
        self.undefine_fails = False
        self.blklist_fails = False
        self.others = {"other": ""}

    def __call__(self, command: list, **_: object) -> mock.Mock:
        command = [str(part) for part in command]
        self.calls.append(command)
        verb = command[1] if command[0] == "virsh" else command[0]
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        if verb == "dominfo":
            if self.defined:
                return ok
            return mock.Mock(
                returncode=1, stdout="", stderr="error: failed to get domain 'vm0'"
            )
        if verb == "domstate":
            return mock.Mock(returncode=0, stdout=self.state + "\n", stderr="")
        if verb == "dumpxml":
            return mock.Mock(returncode=0, stdout=self.xml, stderr="")
        if verb == "undefine":
            self.defined = self.undefine_fails
            return ok
        if verb == "list":
            return mock.Mock(
                returncode=0, stdout="vm0\n" + "\n".join(self.others) + "\n", stderr=""
            )
        if verb == "domblklist" and self.blklist_fails:
            raise ToolError("virsh domblklist failed")
        if verb == "domblklist":
            listing = self.others.get(command[2], "")
            header = " Type   Device   Target   Source\n" + "-" * 40 + "\n"
            return mock.Mock(returncode=0, stdout=header + listing, stderr="")
        return ok

    def verbs(self) -> list[str]:
        return [call[1] for call in self.calls]


class SafetyTests(unittest.TestCase):
    def test_disk_creation_failure_removes_the_images_already_made(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp, "a.qcow2"), Path(tmp, "b.qcow2")
            xml = (
                "<domain><devices>"
                f'<disk device="disk"><source file="{first}"/></disk>'
                f'<disk device="disk"><source file="{second}"/></disk>'
                "</devices></domain>"
            )

            def fake_run(command: list, **_: object) -> mock.Mock:
                if Path(command[4]) == second:
                    raise ToolError("qemu-img failed")
                Path(command[4]).touch()
                return mock.Mock()

            with mock.patch.object(libvirt, "run", fake_run):
                with self.assertRaises(ToolError):
                    libvirt.create_disks(xml, [1, 1])
            self.assertFalse(first.exists())

    def test_a_failed_qemu_img_removes_its_partial_file_and_keeps_existing_disks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kept, made, broken = (
                Path(tmp, n) for n in ("k.qcow2", "m.qcow2", "b.qcow2")
            )
            kept.touch()
            xml = (
                "<domain><devices>"
                + "".join(
                    f'<disk device="disk"><source file="{p}"/></disk>'
                    for p in (kept, made, broken)
                )
                + "</devices></domain>"
            )

            def fake_run(command: list, **_: object) -> mock.Mock:
                Path(command[4]).touch()  # qemu-img leaves a file even when it fails
                if Path(command[4]) == broken:
                    raise ToolError("qemu-img failed")
                return mock.Mock()

            with mock.patch.object(libvirt, "run", fake_run):
                with self.assertRaises(ToolError):
                    libvirt.create_disks(xml, [1, 1, 1])
            self.assertTrue(kept.exists())
            self.assertFalse(made.exists())
            self.assertFalse(broken.exists())

    def test_a_dangling_symlink_is_not_treated_as_a_missing_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            made = Path(tmp, "a.qcow2")
            link = Path(tmp, "b.qcow2")
            link.symlink_to(Path(tmp, "elsewhere", "target.qcow2"))
            xml = (
                "<domain><devices>"
                + "".join(
                    f'<disk device="disk"><source file="{p}"/></disk>'
                    for p in (made, link)
                )
                + "</devices></domain>"
            )
            calls: list[Path] = []

            def fake_run(command: list, **_: object) -> mock.Mock:
                calls.append(Path(command[4]))
                Path(command[4]).touch()
                return mock.Mock()

            with mock.patch.object(libvirt, "run", fake_run):
                with self.assertRaises(ToolError) as ctx:
                    libvirt.create_disks(xml, [1, 1])
            self.assertIn("symlink", str(ctx.exception))
            self.assertEqual(calls, [made])  # qemu-img never ran on the link
            self.assertFalse(made.exists())  # rolled back
            self.assertFalse(Path(tmp, "elsewhere").exists())

    def test_a_disk_reached_through_a_symlink_still_counts_as_shared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp, "a.qcow2")
            real.touch()
            link = Path(tmp, "link.qcow2")
            link.symlink_to(real)

            def fake_run(command: list, **_: object) -> mock.Mock:
                if command[1] == "list":
                    return mock.Mock(stdout="vm0\nother\n")
                return mock.Mock(
                    stdout=f" Type Device Target Source\n---\n file disk vda {link}\n"
                )

            with mock.patch.object(libvirt, "run", fake_run):
                shared = libvirt.disks_used_by_others("vm0", [real])
        self.assertEqual(shared, {real})

    def test_every_alias_of_a_shared_disk_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp, "a.qcow2")
            real.touch()
            link = Path(tmp, "link.qcow2")
            link.symlink_to(real)

            def fake_run(command: list, **_: object) -> mock.Mock:
                if command[1] == "list":
                    return mock.Mock(stdout="vm0\nother\n")
                return mock.Mock(
                    stdout=f" Type Device Target Source\n---\n file disk vda {real}\n"
                )

            with mock.patch.object(libvirt, "run", fake_run):
                shared = libvirt.disks_used_by_others("vm0", [link, real])
        self.assertEqual(shared, {link, real})

    def test_an_uninspectable_domain_stops_the_disk_deletion(self) -> None:
        def fake_run(command: list, **_: object) -> mock.Mock:
            if command[1] == "list":
                return mock.Mock(stdout="vm0\nother\n")
            raise ToolError("virsh domblklist failed")

        with mock.patch.object(libvirt, "run", fake_run):
            with self.assertRaises(ToolError):
                libvirt.disks_used_by_others("vm0", [Path("/v/a.qcow2")])

    def test_the_default_virt_type_follows_the_host(self) -> None:
        with mock.patch.object(libvirt.sys, "platform", "darwin"):
            self.assertEqual(libvirt.default_virt_type(), "hvf")
        with mock.patch.object(libvirt.sys, "platform", "linux"):
            self.assertEqual(libvirt.default_virt_type(), "kvm")


class DestroyTests(unittest.TestCase):
    def two_disks(self, tmp: str) -> tuple[Path, Path, Path, str]:
        own, shared, iso = (
            Path(tmp, name) for name in ("a.qcow2", "s.qcow2", "seed.iso")
        )
        for path in (own, shared, iso):
            path.touch()
        xml = (
            "<domain><devices>"
            f"<disk device='disk'><source file='{own}'/></disk>"
            f"<disk device='disk'><source file='{shared}'/></disk>"
            f"<disk device='cdrom'><source file='{iso}'/></disk>"
            "</devices></domain>"
        )
        return own, shared, iso, xml

    def destroy(self, fake: FakeVirsh, delete_disks: bool) -> None:
        with mock.patch.object(libvirt, "run", fake):
            libvirt.destroy("vm0", delete_disks)

    def test_a_running_vm_is_stopped_then_undefined_with_nvram(self) -> None:
        fake = FakeVirsh(state="running")
        with self.assertLogs("toolchain.libvirt", logging.INFO):
            self.destroy(fake, False)
        self.assertEqual(
            fake.verbs(), ["dominfo", "domstate", "destroy", "undefine", "dominfo"]
        )
        self.assertIn(["virsh", "undefine", "--nvram", "vm0"], fake.calls)

    def test_a_stopped_vm_is_not_destroyed(self) -> None:
        fake = FakeVirsh(state="shut off")
        with self.assertLogs("toolchain.libvirt", logging.INFO):
            self.destroy(fake, False)
        self.assertNotIn("destroy", fake.verbs())

    def test_a_missing_domain_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            self.destroy(FakeVirsh(defined=False), False)

    def test_a_domain_that_survives_undefine_is_an_error(self) -> None:
        fake = FakeVirsh()
        fake.undefine_fails = True
        with self.assertRaises(ToolError):
            self.destroy(fake, False)

    def test_disks_are_kept_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            own, shared, iso, xml = self.two_disks(tmp)
            fake = FakeVirsh(xml)
            with self.assertLogs("toolchain.libvirt", logging.INFO):
                self.destroy(fake, False)
            self.assertNotIn("dumpxml", fake.verbs())
            self.assertTrue(own.exists() and shared.exists() and iso.exists())

    def test_delete_reads_the_paths_before_undefining_and_spares_shared_disks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            own, shared, iso, xml = self.two_disks(tmp)
            fake = FakeVirsh(xml)
            fake.others["other"] = f" file   disk   vda   {shared}\n"
            with self.assertLogs("toolchain.libvirt", logging.INFO):
                self.destroy(fake, True)
            verbs = fake.verbs()
            self.assertLess(verbs.index("dumpxml"), verbs.index("undefine"))
            self.assertFalse(own.exists())
            self.assertTrue(shared.exists(), "another domain uses it")
            self.assertTrue(iso.exists(), "ISOs are never deleted")

    def test_an_uninspectable_domain_aborts_before_anything_is_changed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            own, _, _, xml = self.two_disks(tmp)
            fake = FakeVirsh(xml=xml, state="running")
            fake.blklist_fails = True
            with self.assertRaises(ToolError):
                self.destroy(fake, True)
            self.assertNotIn("destroy", fake.verbs())
            self.assertNotIn("undefine", fake.verbs())
            self.assertTrue(own.exists())

    def test_a_failed_delete_is_reported_after_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            own, shared, _, xml = self.two_disks(tmp)
            real_unlink = Path.unlink

            def unlink(path: Path, missing_ok: bool = False) -> None:
                if path == own:
                    raise PermissionError("denied")
                real_unlink(path, missing_ok=missing_ok)

            with (
                mock.patch.object(Path, "unlink", unlink),
                self.assertLogs("toolchain.libvirt", logging.INFO),
                self.assertRaises(ToolError) as caught,
            ):
                self.destroy(FakeVirsh(xml), True)
            self.assertIn(str(own), str(caught.exception))
            self.assertFalse(shared.exists(), "the other disk was still deleted")


class DomainExistsTests(unittest.TestCase):
    def check(self, returncode: int, stderr: str) -> bool:
        result = mock.Mock(returncode=returncode, stderr=stderr)
        with mock.patch.object(libvirt, "run", return_value=result):
            return libvirt.domain_exists("vm0")

    def test_found_and_not_found(self) -> None:
        self.assertTrue(self.check(0, ""))
        self.assertFalse(self.check(1, "error: failed to get domain 'vm0'"))

    def test_any_other_failure_is_not_mistaken_for_a_free_name(self) -> None:
        with self.assertRaises(ToolError) as caught:
            self.check(1, "error: failed to connect to the hypervisor")
        self.assertIn("failed to connect", str(caught.exception))


class CliTests(unittest.TestCase):
    def run_cli(
        self,
        argv: list[str],
        *,
        exists: bool = False,
        fail: Callable[[list[str]], bool] | None = None,
        ports: int = 8,
    ) -> tuple[list[list[str]], dict[str, str]]:
        """Run ``cli`` with every external command faked; return the calls and defined XML."""
        calls: list[list[str]] = []
        defined: dict[str, str] = {}
        with tempfile.TemporaryDirectory() as tmp:
            disk = Path(tmp, "vm0.qcow2")

            def fake_run(command: list, **_: object) -> mock.Mock:
                command = [str(part) for part in command]
                calls.append(command)
                if fail and fail(command):
                    raise ToolError(f"command failed: {' '.join(command)}")
                if command[0] == "virt-install":
                    return mock.Mock(stdout=domain_xml(disk))
                if command[:2] == ["virsh", "define"]:
                    defined["xml"] = Path(command[3]).read_text(encoding="utf-8")
                if command[:2] == ["virsh", "dumpxml"]:
                    return mock.Mock(stdout=ports_xml(ports), returncode=0)
                if command[0] == "qemu-img":
                    Path(command[-2]).touch()
                return mock.Mock(stdout="", returncode=0)

            with (
                mock.patch.object(libvirt, "require_commands"),
                mock.patch.object(libvirt, "require_arm_host"),
                mock.patch.object(libvirt, "domain_exists", return_value=exists),
                mock.patch.object(libvirt, "run", fake_run),
                mock.patch.object(libvirt, "is_macos", return_value=False),
                self.assertLogs("toolchain.libvirt", logging.INFO),
            ):
                try:
                    libvirt.cli(argv)
                finally:
                    self.disk_left = disk.exists()
        return calls, defined

    def test_too_many_ports_leaves_no_domain_and_no_disk(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli([], ports=9)
        self.assertFalse(self.disk_left)

    def test_an_x86_host_is_refused(self) -> None:
        with mock.patch.object(libvirt.platform, "machine", return_value="x86_64"):
            with self.assertRaises(ToolError):
                libvirt.require_arm_host()
        with mock.patch.object(libvirt.platform, "machine", return_value="arm64"):
            libvirt.require_arm_host()

    def commands(self, calls: list[list[str]]) -> list[str]:
        return [call[1] if call[0] == "virsh" else call[0] for call in calls]

    def test_the_whole_flow_runs_in_order(self) -> None:
        calls, defined = self.run_cli(["--interface", "udp,1,2,mac=52:54:00:00:00:01"])
        self.assertEqual(
            self.commands(calls),
            ["virt-install", "qemu-img", "define", "dumpxml", "start"],
        )
        self.assertIn('<interface type="udp">', defined["xml"])
        self.assertIn("<qemu:override>", defined["xml"])

    def test_no_start_and_no_tpm(self) -> None:
        calls, defined = self.run_cli(["--no-start", "--no-tpm"])
        self.assertEqual(
            self.commands(calls), ["virt-install", "qemu-img", "define", "dumpxml"]
        )
        self.assertNotIn("<qemu:override>", defined["xml"])

    def test_config_interfaces_follow_the_flags_and_vmnet_comes_from_config(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "vm.json")
            config.write_text(
                json.dumps(
                    {"vmnet": "none", "interfaces": ["udp,30,40,mac=52:54:00:00:00:02"]}
                ),
                encoding="utf-8",
            )
            calls, defined = self.run_cli(
                [
                    "--config",
                    str(config),
                    "--no-start",
                    "--interface",
                    "udp,10,20,mac=52:54:00:00:00:01",
                ]
            )
        self.assertLess(
            defined["xml"].index('port="10"'), defined["xml"].index('port="30"')
        )
        self.assertTrue(any("-netdev user,id=mgmt" in part for part in calls[0]))

    def test_a_malformed_interfaces_config_is_a_clean_error(self) -> None:
        for bad in ("udp,1,2", [{"type": "udp"}], 5):
            with tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp, "vm.json")
                config.write_text(json.dumps({"interfaces": bad}), encoding="utf-8")
                with self.subTest(bad=bad), self.assertRaises(ToolError):
                    self.run_cli(["--config", str(config)])

    def test_a_bad_interface_fails_before_any_command(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--interface", "udp,0,1"])

    def test_vmnet_off_with_local_fails_before_any_command(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--vmnet", "none", "--local"])

    def test_an_existing_domain_fails_before_any_command(self) -> None:
        with self.assertRaises(ToolError) as caught:
            self.run_cli(["--name", "vm9"], exists=True)
        self.assertIn("vm9 already exists", str(caught.exception))

    def test_a_hostile_name_is_rejected(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli(["--name", "../evil"])

    def test_a_failed_define_removes_the_disks_it_created(self) -> None:
        with self.assertRaises(ToolError):
            self.run_cli([], fail=lambda c: c[:2] == ["virsh", "define"])
        self.assertFalse(self.disk_left)

    def test_a_failed_start_says_the_domain_is_defined(self) -> None:
        with self.assertRaises(ToolError) as caught:
            self.run_cli([], fail=lambda c: c[:2] == ["virsh", "start"])
        self.assertIn("defined but not running", str(caught.exception))
        self.assertIn("--destroy", str(caught.exception))
        self.assertTrue(self.disk_left)

    def test_print_writes_the_xml_and_defines_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "out.xml")
            calls, _ = self.run_cli(["--print", str(target), "--interface", "user"])
            self.assertIn('<interface type="user">', target.read_text(encoding="utf-8"))
        self.assertEqual(self.commands(calls), ["virt-install"])

    def test_print_to_stdout_skips_the_existence_check(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            calls, _ = self.run_cli(["--print"], exists=True)
        self.assertEqual(self.commands(calls), ["virt-install"])
        self.assertIn("<domain", stdout.getvalue())

    def test_delete_disks_requires_destroy(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.cli(["--delete-disks"])


if __name__ == "__main__":
    unittest.main()
