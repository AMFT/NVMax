#!/usr/bin/env python3
"""Tests for the peer-path tools: the audit and the multicast programming.

These are hermetic: they never touch a GPU, never write to a switch and
never read the real /sys tree. They build a synthetic PCI tree - the same
layout the T620 actually has, with the numbers the live host reports - and
check the parts of the logic that are easy to get subtly wrong and expensive
to debug on the machine:

* which PEX8747 port faces a GPU (the upstream port's bus range contains the
  die-facing ports' buses, so a plain range match finds the wrong port);
* the prefetchable window decode, including where the PEX8747 keeps the
  upper 32 bits;
* the aperture reach per architecture, which is the difference between a
  requester that can address the peer and one that cannot;
* the multicast capability walk, and the alignment rules the plan enforces.
"""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import t620_peer_window as audit  # noqa: E402
import t620_pex_multicast as mc  # noqa: E402

# The layout the live T620 reports.
UPSTREAM = "0000:42:00.0"
PORT_A = "0000:43:08.0"
PORT_B = "0000:43:09.0"
GPU_A = "0000:44:00.0"
GPU_B = "0000:45:00.0"

BAR1_A = (0x3BFF0000000, 0x3BFFFFFFFFF)
BAR1_B = (0x3BFD0000000, 0x3BFDFFFFFFF)
BAR0_A = (0xC8000000, 0xC8FFFFFF)
BAR0_B = (0xC9000000, 0xC9FFFFFF)

# The prefetchable windows the live host reports.
PREF_UPSTREAM = (0x3BF8E000000, 0x3BFFFFFFFFF)
PREF_PORT_A = (0x3BFEE000000, 0x3BFFFFFFFFF)
PREF_PORT_B = (0x3BFCE000000, 0x3BFEDFFFFFF)

MC_CAPABILITY_OFFSET = 0xE00


def extended_config(
    *,
    vendor: int,
    device: int,
    header_type: int,
    secondary: int,
    subordinate: int,
    prefetchable: tuple[int, int],
    memory: tuple[int, int] | None = None,
    multicast: bool = True,
) -> bytes:
    """A configuration space image with the fields the tools read."""
    config = bytearray(0x1000)
    struct.pack_into("<HH", config, 0x00, vendor, device)
    config[0x0E] = header_type
    config[0x18] = 0x42  # primary bus
    config[0x19] = secondary
    config[0x1A] = subordinate
    if memory is not None:
        base, limit = memory
        struct.pack_into("<HH", config, 0x20, (base >> 16) & 0xFFF0, ((limit >> 16) & 0xFFF0) | 0xF)
    pref_base, pref_limit = prefetchable
    struct.pack_into("<HH", config, 0x24, ((pref_base >> 16) & 0xFFF0) | 0x1, ((pref_limit >> 16) & 0xFFF0) | 0x1)
    # The PEX8747 keeps the upper 32 bits of the prefetchable window here.
    struct.pack_into("<II", config, 0x28, (pref_base >> 32) & 0xFFFFFFFF, (pref_limit >> 32) & 0xFFFFFFFF)
    if multicast:
        # An extended capability header: bits 31:20 are the next pointer,
        # bits 19:16 the version and bits 15:0 the capability id.
        struct.pack_into("<I", config, 0x100, (MC_CAPABILITY_OFFSET << 20) | (1 << 16))
        struct.pack_into("<I", config, MC_CAPABILITY_OFFSET, (1 << 16) | mc.MC_CAP_ID)
    return bytes(config)


def resource_table(bars: dict[int, tuple[int, int]]) -> str:
    lines = []
    for index in range(13):
        entry = bars.get(index)
        if entry is None:
            lines.append("0x0000000000000000 0x0000000000000000 0x0000000000000000")
        else:
            lines.append(f"0x{entry[0]:016x} 0x{entry[1]:016x} 0x0000000000000000")
    for index in range(13, 17):
        lines.append("0x0000000000000000 0x0000000000000000 0x0000000000000000")
    return "\n".join(lines) + "\n"


class FakePciTree:
    """A synthetic /sys/bus/pci/devices tree."""

    def __init__(self, root: Path):
        self.root = root

    def add_bridge(self, bdf: str, secondary: int, subordinate: int, prefetchable, memory=None):
        node = self.root / bdf
        node.mkdir(parents=True)
        (node / "config").write_bytes(
            extended_config(
                vendor=0x10B5,
                device=0x8747,
                header_type=1,
                secondary=secondary,
                subordinate=subordinate,
                prefetchable=prefetchable,
                memory=memory,
            )
        )
        (node / "vendor").write_text("0x10b5\n")
        (node / "device").write_text("0x8747\n")
        (node / "class").write_text("0x060400\n")
        (node / "resource").write_text(resource_table({}))
        return node

    def add_gpu(self, bdf: str, device: int, bars: dict[int, tuple[int, int]], group: str):
        node = self.root / bdf
        node.mkdir(parents=True)
        (node / "config").write_bytes(
            extended_config(
                vendor=0x10DE,
                device=device,
                header_type=0,
                secondary=0,
                subordinate=0,
                prefetchable=(0, 0xFFFF),
            )
        )
        (node / "vendor").write_text("0x10de\n")
        (node / "device").write_text(f"{device:#06x}\n")
        (node / "class").write_text("0x030000\n")
        (node / "resource").write_text(resource_table(bars))
        link = node / "iommu_group"
        group_dir = self.root.parent / f"iommu_groups" / group
        group_dir.mkdir(parents=True, exist_ok=True)
        link.symlink_to(group_dir)
        return node


class ToolTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pci_root = Path(self._tmp.name) / "pci"
        self.pci_root.mkdir()
        self.tree = FakePciTree(self.pci_root)
        self.tree.add_bridge(UPSTREAM, 0x43, 0x47, PREF_UPSTREAM, (0xC8000000, 0xCBFFFFFF))
        self.tree.add_bridge(PORT_A, 0x44, 0x44, PREF_PORT_A, BAR0_A)
        self.tree.add_bridge(PORT_B, 0x45, 0x45, PREF_PORT_B, BAR0_B)
        self.tree.add_gpu(GPU_A, 0x13BD, {0: BAR0_A, 1: BAR1_A}, "10")
        self.tree.add_gpu(GPU_B, 0x13BD, {0: BAR0_B, 1: BAR1_B}, "11")
        self._audit_root = audit.PCI_ROOT
        self._mc_root = mc.PCI_ROOT
        audit.PCI_ROOT = self.pci_root
        mc.PCI_ROOT = self.pci_root
        mc._mc_cache.clear()
        # The address map the live T620 reports. The plan reads it to find the
        # unassigned gap the multicast window goes in, so the tests must not
        # read the host's /proc/iomem: that would make them depend on the
        # machine they run on.
        self.iomem = Path(self._tmp.name) / "iomem"
        self.iomem.write_text(
            "00000000-0009ffff : System RAM\n"
            "000a0000-00bfffff : PCI Bus 0000:00\n"
            "c8000000-c8ffffff : PCI Bus 0000:44\n"
            "c9000000-c9ffffff : PCI Bus 0000:45\n"
            "100000000-287fffffff : System RAM\n"
            "38000000000-3bfffffffff : PCI Bus 0000:40\n"
        )
        self.addCleanup(self._restore_roots)

    def _restore_roots(self):
        audit.PCI_ROOT = self._audit_root
        mc.PCI_ROOT = self._mc_root
        mc._mc_cache.clear()


class TestTopologyDiscovery(ToolTestCase):
    def test_the_die_facing_port_is_found_and_not_the_upstream(self):
        """The upstream's bus range contains the die ports' buses."""
        devices = audit.enumerate_devices()
        gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}
        port = audit.die_facing_port(devices, gpus[GPU_A])
        self.assertIsNotNone(port)
        self.assertEqual(port["bdf"], PORT_A)
        port_b = audit.die_facing_port(devices, gpus[GPU_B])
        self.assertEqual(port_b["bdf"], PORT_B)

    def test_the_switch_of_a_die_port_is_the_upstream(self):
        devices = mc.enumerate_devices()
        gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}
        port = mc.die_facing_port(devices, gpus[GPU_A])
        self.assertEqual(mc.switch_of_port(devices, port)["bdf"], UPSTREAM)


class TestWindowDecode(ToolTestCase):
    def test_the_prefetchable_window_decodes_with_the_upper_bits_at_0x28(self):
        base, limit = mc.prefetchable_window(PORT_B)
        self.assertEqual(base, PREF_PORT_B[0])
        self.assertEqual(limit, PREF_PORT_B[1])

    def test_the_limit_includes_its_low_twelve_bits(self):
        base, limit = mc.prefetchable_window(PORT_A)
        self.assertEqual(limit & 0xFFF, 0xFFF)


class TestApertureReach(ToolTestCase):
    def test_the_maxwell_reach_is_one_tebibyte(self):
        """28 bits of page number, four KiB pages."""
        self.assertEqual(audit.APERTURE_REACH["maxwell"], 1 << 40)

    def test_the_peer_aperture_is_narrower_than_the_system_one(self):
        self.assertLess(1 << 37, audit.APERTURE_REACH["maxwell"])

    def test_a_bar_at_375_tib_is_out_of_the_maxwell_reach(self):
        page_number = BAR1_B[0] >> 12
        self.assertGreater(page_number, audit.APERTURE_REACH["maxwell"] >> 12)

    def test_the_same_bar_is_inside_the_pascal_reach(self):
        page_number = BAR1_B[0] >> 12
        self.assertLess(page_number, audit.APERTURE_REACH["pascal"] >> 12)


class TestPeerAudit(ToolTestCase):
    def _audit(self):
        devices = audit.enumerate_devices()
        switches = audit.build_topology(devices)
        gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}
        # The ACS control comes from setpci; the synthetic tree has no switch
        # behind it, so the redirect bits are reported as cleared.
        original = audit.acs_control
        audit.acs_control = lambda bdf: 0x0011
        self.addCleanup(lambda: setattr(audit, "acs_control", original))
        return audit.audit_pair(gpus[GPU_A], gpus[GPU_B], switches)

    def test_the_switch_window_covers_the_peer_bar1(self):
        result = self._audit()
        self.assertTrue(result["checks"]["switch_route"]["ok"])
        self.assertEqual(result["checks"]["switch_route"]["port"], PORT_B)

    def test_the_redirect_bits_are_reported_as_clear(self):
        result = self._audit()
        self.assertTrue(result["checks"]["acs"]["ok"])

    def test_the_requester_and_the_target_share_the_switch(self):
        result = self._audit()
        self.assertTrue(result["checks"]["same_switch"]["ok"])

    def test_the_two_m10s_are_in_different_iommu_domains(self):
        result = self._audit()
        self.assertFalse(result["iommu"]["same_domain"])
        self.assertIn("different IOMMU domains", result["iommu"]["why"])


class TestMulticastCapability(ToolTestCase):
    def test_the_capability_is_found_by_walking_the_list(self):
        self.assertEqual(mc.mc_capability(PORT_A), MC_CAPABILITY_OFFSET)

    def test_every_multicast_register_reads_zero_on_an_unconfigured_switch(self):
        regs = mc.mc_registers(PORT_A)
        self.assertEqual(regs["control"], 0)
        self.assertEqual(regs["base"], 0)
        self.assertEqual(regs["receive"], 0)
        self.assertEqual(regs["overlay"], 0)

    def test_a_port_without_the_capability_is_refused(self):
        node = self.pci_root / "0000:43:0a.0"
        node.mkdir()
        (node / "config").write_bytes(
            extended_config(
                vendor=0x10B5,
                device=0x8747,
                header_type=1,
                secondary=0x46,
                subordinate=0x46,
                prefetchable=PREF_PORT_A,
                multicast=False,
            )
        )
        mc._mc_cache.clear()
        with self.assertRaises(RuntimeError):
            mc.mc_capability("0000:43:0a.0")


class TestMulticastPlan(ToolTestCase):
    def _plan(self):
        devices = mc.enumerate_devices()
        gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}
        return mc.build_plan(devices, gpus[GPU_A], gpus[GPU_B], iomem=self.iomem)

    def test_the_overlay_is_the_target_bar1(self):
        plan = self._plan()
        self.assertEqual(plan["overlay"], BAR1_B[0])
        self.assertEqual(plan["ports"][PORT_B]["receive"], plan["group"])
        self.assertEqual(plan["ports"][PORT_A]["receive"], 0)

    def test_the_window_is_64_kib_aligned(self):
        plan = self._plan()
        self.assertEqual(plan["window_size"], 1 << 16)
        self.assertEqual(plan["window_base"] % plan["window_size"], 0)

    def test_a_misaligned_target_bar1_is_refused(self):
        node = self.pci_root / GPU_B
        rows = (node / "resource").read_text().splitlines()
        rows[1] = f"0x{BAR1_B[0] + 0x1000:016x} 0x{BAR1_B[1]:016x} 0x0000000000000000"
        (node / "resource").write_text("\n".join(rows) + "\n")
        devices = mc.enumerate_devices()
        gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}
        with self.assertRaises(RuntimeError):
            mc.build_plan(devices, gpus[GPU_A], gpus[GPU_B], iomem=self.iomem)


class TestIomemHelpers(unittest.TestCase):
    def test_the_free_gap_is_the_hole_between_ram_and_the_pci_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            iomem = Path(tmp) / "iomem"
            iomem.write_text(
                "00000000-0009ffff : System RAM\n"
                "000a0000-000bffff : PCI Bus 0000:00\n"
                "100000000-287fffffff : System RAM\n"
                "38000000000-3bfffffffff : PCI Bus 0000:40\n"
            )
            gap = mc.iomem_free_below(1 << 40, iomem)
            self.assertIsNotNone(gap)
            start, end = gap
            self.assertGreater(start, 0x287FFFFFFF)
            self.assertLess(end, 0x38000000000)
            self.assertLess(end, 1 << 40)

    def test_the_ram_top_is_the_highest_system_ram_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            iomem = Path(tmp) / "iomem"
            iomem.write_text(
                "00000000-0009ffff : System RAM\n"
                "100000000-287fffffff : System RAM\n"
                "38000000000-3bfffffffff : PCI Bus 0000:40\n"
            )
            self.assertEqual(mc.ram_top(iomem), 0x287FFFFFFF)


if __name__ == "__main__":
    unittest.main()
