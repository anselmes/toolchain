# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import flash_esp, libvirt, qemu, sandbox
from tools.common import ToolError


class QemuTests(unittest.TestCase):
    def test_default_accel(self) -> None:
        self.assertEqual(
            qemu.default_accel("arm64", "macos", "arm64", supported=True), "hvf"
        )
        self.assertEqual(
            qemu.default_accel("arm64", "macos", "arm64", supported=False), "tcg"
        )
        self.assertEqual(qemu.default_accel("x86_64", "linux", "x86_64"), "kvm")
        self.assertEqual(qemu.default_accel("x86_64", "linux", "arm64"), "tcg")

    def test_network_args(self) -> None:
        self.assertIn("user,id=net0", qemu.network_args([]))
        args = qemu.network_args(["shared", "bogus"])
        self.assertIn("vmnet-shared,id=net0", args)
        self.assertIn("user,id=net1", args)

    def test_build_command(self) -> None:
        shared = qemu.common_args("x86_64", 1024, Path("d.img"), [], Path("/tpm"), "u")
        self.assertIn("tpm-tis,tpmdev=tpm0", shared)
        cmd = qemu.build_command(
            "x86_64", Path("b.rom"), "max", "tcg", shared, ["-vnc", ":1"]
        )
        self.assertEqual(cmd[:3], ["qemu-system-x86_64", "-M", "q35,accel=tcg"])
        self.assertEqual(cmd[-2:], ["-vnc", ":1"])
        arm = qemu.common_args("arm64", 512, None, [], None, "u")
        self.assertNotIn("-tpmdev", arm)
        rv = qemu.build_command(
            "riscv64", Path("spl"), "max", "tcg", [], [], Path("u.itb")
        )
        self.assertIn("loader,addr=0x80200000,file=u.itb", rv)


class QemuFirmwareTests(unittest.TestCase):
    def test_explicit_none_and_path(self) -> None:
        self.assertEqual(
            qemu.resolve_bios("arm64", "q", "none", Path("u")), (None, None)
        )
        self.assertEqual(
            qemu.resolve_bios("arm64", "q", "b.fd", Path("u")), (Path("b.fd"), None)
        )

    def test_uboot_wins_then_firmware_then_builtin(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            uboot = Path(tmp)
            (uboot / "u-boot.bin").write_text("")
            self.assertEqual(
                qemu.resolve_bios("arm64", "q", None, uboot)[0], uboot / "u-boot.bin"
            )
            (uboot / "u-boot.bin").unlink()
            with mock.patch("tools.qemu.find_firmware", return_value=Path("edk2.fd")):
                self.assertEqual(
                    qemu.resolve_bios("arm64", "q", None, uboot),
                    (Path("edk2.fd"), None),
                )
            with mock.patch("tools.qemu.find_firmware", return_value=None):
                self.assertEqual(
                    qemu.resolve_bios("x86_64", "q", None, uboot), (None, None)
                )

    def test_no_bios_flag_when_none(self) -> None:
        cmd = qemu.build_command("x86_64", None, "max", "tcg", [], [])
        self.assertNotIn("-bios", cmd)

    def test_ppi_dropped_for_hvf(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], Path("/t"), "u", tpm_ppi=False)
        self.assertIn("tpm-tis-device,tpmdev=tpm0,ppi=false", args)
        args = qemu.common_args("arm64", 512, None, [], Path("/t"), "u")
        self.assertIn("tpm-tis-device,tpmdev=tpm0", args)


class QemuNographicTests(unittest.TestCase):
    def test_graphics_by_default(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], None, "u")
        self.assertIn("virtio-gpu-pci", args)
        self.assertEqual(args[2:4], ["-serial", "mon:stdio"])
        self.assertNotIn("-nographic", args)

    def test_nographic_drops_the_gpu_and_the_explicit_serial(self) -> None:
        args = qemu.common_args("arm64", 512, None, [], None, "u", nographic=True)
        self.assertIn("-nographic", args)
        self.assertNotIn("virtio-gpu-pci", args)
        self.assertNotIn("-serial", args)

    def test_flag_is_parsed(self) -> None:
        self.assertTrue(qemu.parse_args(["--nographic"])[0].nographic)
        self.assertIsNone(qemu.parse_args([])[0].nographic)


class QemuArgsTests(unittest.TestCase):
    def test_passthrough_after_double_dash(self) -> None:
        args, extra = qemu.parse_args(["d.img", "--arm64", "--", "-vnc", ":1"])
        self.assertEqual(
            (str(args.disk), args.arch, extra), ("d.img", "arm64", ["-vnc", ":1"])
        )
        self.assertFalse(args.verbose)

    def test_single_dash_flags_are_not_ours(self) -> None:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            qemu.parse_args(["-vnc", ":1"])


class LibvirtTests(unittest.TestCase):
    macs = {"shared": "m1", "local": "m2", "public": "m3", "tcp": "m4"}
    settings = {
        "name": "vm0",
        "cpu_count": 2,
        "mem_size": 8192,
        "disk_size": 64,
        "graphics": "none",
        "virt_type": "hvf",
        "os_variant": "u",
        "tcp_address": "127.0.0.1",
        "vmnet": "shared",
    }

    def opts(self, **kw: object) -> argparse.Namespace:
        base = dict(
            add_disk=[],
            local=False,
            public=False,
            tcp=None,
            tcp_port=None,
            print=None,
            cdrom=None,
            no_tpm=False,
        )
        return argparse.Namespace(**{**base, **kw})

    def test_basic_and_disks(self) -> None:
        cmd = libvirt.build_command(self.opts(add_disk=[128]), self.settings, self.macs)
        self.assertEqual(cmd.count("--disk"), 2)
        self.assertTrue(any("vmnet-shared,id=mgmt" in part for part in cmd))

    def test_tcp_requires_port(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.build_command(self.opts(tcp="client"), self.settings, self.macs)

    def test_print_xml_is_always_a_dry_run(self) -> None:
        cmd = libvirt.build_command(self.opts(print=""), self.settings, self.macs)
        self.assertEqual(cmd[-2:], ["--dry-run", "--print-xml"])

    def test_destroy_stops_then_undefines_with_nvram(self) -> None:
        self.assertEqual(
            libvirt.destroy_commands("vm0"),
            [["virsh", "destroy", "vm0"], ["virsh", "undefine", "--nvram", "vm0"]],
        )
        self.assertTrue(libvirt.parse_args(["--destroy"]).destroy)

    def test_seed_iso_is_a_readonly_scsi_cdrom_after_data_disks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp, "seed.iso")
            iso.write_text("")
            settings = {**self.settings, "seed_iso": str(iso)}
            cmd = libvirt.build_command(self.opts(add_disk=[128]), settings, self.macs)
        disks = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--disk"]
        self.assertEqual(disks[:2], ["size=64", "size=128"])
        self.assertEqual(disks[2], f"path={iso},device=cdrom,bus=scsi,readonly=on")
        self.assertNotIn("--cloud-init", cmd)

    def test_missing_seed_iso_fails_before_anything_runs(self) -> None:
        settings = {**self.settings, "seed_iso": "/nonexistent/seed.iso"}
        with self.assertRaises(ToolError):
            libvirt.build_command(self.opts(), settings, self.macs)

    def test_no_seed_means_no_cdrom(self) -> None:
        cmd = libvirt.build_command(self.opts(), self.settings, self.macs)
        self.assertFalse(any("device=cdrom" in part for part in cmd))

    def test_tpm_override_is_added_once(self) -> None:
        xml = '<domain type="hvf"><devices/></domain>'
        patched = libvirt.add_tpm_override(xml)
        self.assertIn(
            'xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"', patched
        )
        self.assertIn('name="ppi" type="bool" value="false"', patched)
        self.assertEqual(libvirt.add_tpm_override(patched), patched)

    def test_override_declares_the_namespace_on_domain(self) -> None:
        # virt-install declares xmlns:qemu only on <qemu:commandline>.
        xml = (
            '<domain type="hvf"><devices><disk device="disk"><source file="/v/a"/></disk></devices>'
            '<qemu:commandline xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0">'
            '<qemu:arg value="-M"/></qemu:commandline></domain>'
        )
        patched = libvirt.add_tpm_override(xml)
        self.assertIn(
            '<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0" type',
            patched,
        )
        self.assertEqual(libvirt.disk_images(patched), [Path("/v/a")])

    def test_tpm_flag_and_cdrom(self) -> None:
        cmd = libvirt.build_command(
            self.opts(no_tpm=True, cdrom=Path("u.iso")), self.settings, self.macs
        )
        # virt-install adds a TPM by default, so --no-tpm has to ask for none.
        self.assertEqual(cmd[cmd.index("--tpm") + 1], "none")
        self.assertEqual(cmd[cmd.index("--cdrom") + 1], "u.iso")
        self.assertIn(
            "--tpm", libvirt.build_command(self.opts(), self.settings, self.macs)
        )

    def test_destroy_keeps_disks_by_default_and_deletes_on_request(self) -> None:
        xml = (
            "<domain><devices>"
            "<disk device='disk'><source file='{img}'/></disk>"
            "<disk device='cdrom'><source file='{iso}'/></disk>"
            "</devices></domain>"
        )
        for delete_disks in (False, True):
            with tempfile.TemporaryDirectory() as scratch:
                image, iso = Path(scratch) / "a.qcow2", Path(scratch) / "seed.iso"
                image.touch()
                iso.touch()
                dump = mock.Mock(stdout=xml.format(img=image, iso=iso))
                with mock.patch.object(libvirt, "run", return_value=dump) as run:
                    libvirt.destroy("vm0", delete_disks)
                dumped = ["virsh", "dumpxml", "vm0"] in [
                    c.args[0] for c in run.call_args_list
                ]
                self.assertEqual(dumped, delete_disks)
                self.assertEqual(image.exists(), not delete_disks)
                self.assertTrue(iso.exists())

    def test_existing_domain_fails_before_any_disk_is_created(self) -> None:
        with (
            mock.patch.object(libvirt, "require_commands"),
            mock.patch.object(libvirt, "domain_exists", return_value=True),
            mock.patch.object(libvirt, "run") as run,
            mock.patch.object(libvirt, "create_disks") as create_disks,
            self.assertRaises(ToolError) as caught,
        ):
            libvirt.cli(["--name", "vm9"])
        self.assertIn("vm9 already exists", str(caught.exception))
        create_disks.assert_not_called()
        run.assert_not_called()

    def test_print_skips_the_existence_check(self) -> None:
        with (
            mock.patch.object(libvirt, "require_commands"),
            mock.patch.object(libvirt, "domain_exists") as exists,
            mock.patch.object(
                libvirt, "run", return_value=mock.Mock(stdout="<domain/>")
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            libvirt.cli(["--print"])
        exists.assert_not_called()

    def test_delete_disks_requires_destroy(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.cli(["--delete-disks"])

    def test_disk_images_skip_cdroms(self) -> None:
        xml = (
            '<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"><devices>'
            '<disk type="file" device="disk"><source file="/v/a.qcow2"/></disk>'
            '<disk type="file" device="cdrom"><source file="/v/u.iso"/></disk>'
            "</devices></domain>"
        )
        self.assertEqual(libvirt.disk_images(xml), [Path("/v/a.qcow2")])

    def test_mac(self) -> None:
        self.assertRegex(libvirt.generate_mac(), r"^54:54:00(:[0-9a-f]{2}){3}$")


BMH_01_INTERFACE = """    <interface type="udp">
      <mac address="54:54:00:89:52:06"/>
      <source address="127.0.0.1" port="12001">
        <local address="127.0.0.1" port="11001"/>
      </source>
      <model type="virtio"/>
      <boot order="2"/>
    </interface>
"""


class LibvirtInterfaceTests(unittest.TestCase):
    macs = {"shared": "m1", "local": "m2", "public": "m3"}

    def test_udp_renders_like_the_working_example(self) -> None:
        iface = libvirt.parse_interface("udp,12001,11001,mac=54:54:00:89:52:06,boot=2")
        self.assertEqual(libvirt.interface_xml(iface), BMH_01_INTERFACE)

    def test_mac_is_generated_and_defaults_apply(self) -> None:
        iface = libvirt.parse_interface("udp,1,2")
        self.assertTrue(iface.mac.startswith("54:54:00:"))
        self.assertIsNone(iface.boot)
        self.assertEqual(iface.model, "virtio")
        self.assertNotIn("<boot", libvirt.interface_xml(iface))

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

    def test_bad_specs_are_rejected(self) -> None:
        for spec in (
            "tap,x",
            "udp,1",
            "udp,a,b",
            "network",
            "user,x",
            "udp,1,2,color=red",
        ):
            with self.subTest(spec=spec), self.assertRaises(ToolError):
                libvirt.parse_interface(spec)

    def test_interfaces_go_before_the_end_of_devices_in_order(self) -> None:
        xml = "<domain><devices><disk/></devices></domain>"
        first, second = (libvirt.parse_interface(f"udp,{n},{n + 1}") for n in (10, 20))
        patched = libvirt.add_interfaces(xml, [first, second])
        self.assertLess(patched.index('port="10"'), patched.index('port="20"'))
        self.assertLess(patched.index("</interface>"), patched.index("</devices>"))
        self.assertEqual(libvirt.add_interfaces(xml, []), xml)

    def test_vmnet_modes_on_macos(self) -> None:
        with mock.patch.object(libvirt.sys, "platform", "darwin"):
            self.assertEqual(libvirt.default_vmnet(), "shared")
            shared = libvirt.qemu_networks("shared", True, True, self.macs)
            self.assertIn("-netdev vmnet-shared,id=mgmt", shared)
            self.assertIn("vmnet-host,id=local", shared)
            self.assertIn("vmnet-bridge,id=public", shared)
            self.assertIn(
                "-netdev vmnet-host,id=mgmt",
                libvirt.qemu_networks("host", False, False, self.macs),
            )
            self.assertIn(
                "-netdev vmnet-bridge,id=mgmt",
                libvirt.qemu_networks("bridged", False, False, self.macs),
            )

    def test_none_uses_a_user_mode_nic_without_vmnet(self) -> None:
        networks = libvirt.qemu_networks("none", False, False, self.macs)
        self.assertEqual(
            networks,
            "-netdev user,id=mgmt -device virtio-net-device,netdev=mgmt,mac=m1",
        )
        with self.assertRaises(ToolError):
            libvirt.qemu_networks("none", True, False, self.macs)

    def test_linux_defaults_to_none_and_rejects_vmnet(self) -> None:
        with mock.patch.object(libvirt.sys, "platform", "linux"):
            self.assertEqual(libvirt.default_vmnet(), "none")
            with self.assertRaises(ToolError):
                libvirt.qemu_networks("shared", False, False, self.macs)

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(ToolError):
            libvirt.qemu_networks("tap", False, False, self.macs)


class SandboxFlashTests(unittest.TestCase):
    def test_run_command(self) -> None:
        cmd = sandbox.run_command("s", "img", Path("/w"), "/c", "/init")
        self.assertIn("/w:/c", cmd)
        self.assertEqual(cmd[-2:], ["img", "/init"])

    def test_flash(self) -> None:
        cmd = flash_esp.flash_command(
            "esptool", "/dev/x", "app", {**flash_esp.DEFAULTS}
        )
        self.assertEqual(cmd[-2:], ["0x10000", "build/app.bin"])
        self.assertIn("esp32c6", cmd)


if __name__ == "__main__":
    unittest.main()
