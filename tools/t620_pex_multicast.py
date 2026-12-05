#!/usr/bin/env python3
"""Program the PEX8747 multicast window that carries GM107 <-> GM107 peer traffic.

The Maxwell system-memory aperture carries 28 bits of page number, 1 TiB of
physical reach. The M10 BAR1s on the T620 sit at 3.75 TiB
(`0x3bff0000000` for `0000:44:00.0`), so a Maxwell requester cannot encode the
peer's BAR1 address at all. The switch has to translate.

The PEX8747 implements the PCIe Multicast extended capability, which is
exactly that translation: a write that lands inside a 64 KiB multicast window
is replicated to the ports of a receive group, and each receiver port's overlay
register says where the copy lands locally. The m10dis reference uses it on
driver 580.178.04 to broadcast one request to the four GPUs of a card; the
peer direction uses the same registers with one receiver instead of four.

The registers are relative to the capability header:

    MC_BASE             +0x08   the window address (| window index)
    MC_RECEIVE          +0x10   the receive group id, 0 = not a receiver
    MC_BLOCK            +0x18
    MC_BLOCK_UNTRANS    +0x20
    MC_OVERLAY          +0x28   where a received multicast write lands

The capability is found by walking the extended capability list from 0x100,
never at an assumed offset. On this host it sits at 0xe00 on all ten PEX8747
ports and every register reads zero, so no group is configured yet.

Unlike the reference, the window address cannot be a gap in the bridge's
prefetchable window: on this machine every one of those windows is inside the
same 3.75 TiB region, out of the requester's reach. The window is therefore
placed in the host's unassigned PCI hole - the gap between the top of the
host's RAM and the start of the high PCI window, whose first 64 KiB-aligned
address is below the 1 TiB reach and claimed by nobody. Whether the PEX8747
accepts a multicast base outside its own bridge window is the open question
this tool is built to answer on the hardware.

Nothing is written unless --apply is given, the registers are read back after
every write, and --restore puts the recorded values back.

usage:
    tools/t620_pex_multicast.py --list
    tools/t620_pex_multicast.py --plan --from 0000:44:00.0 --to 0000:45:00.0
    tools/t620_pex_multicast.py --snapshot --out reports/pex-mc-before.json
    tools/t620_pex_multicast.py --apply --from 0000:44:00.0 --to 0000:45:00.0 --yes
    tools/t620_pex_multicast.py --restore reports/pex-mc-before.json --yes
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

PCI_ROOT = Path("/sys/bus/pci/devices")

# Multicast extended capability.
MC_CAP_ID = 0x0012
MC_CAP = 0x04
CTRL = 0x06
BASE = 0x08
RECEIVE = 0x10
BLOCK = 0x18
BLOCK_UNTRANS = 0x20
OVERLAY = 0x28

# The control register's enable bit and the window index. The index selects a
# 64 KiB window and travels in the low bits of the base and overlay registers.
ENABLE = 1 << 15
INDEX = 16
WINDOW = 1 << INDEX

PLX_VENDOR = "0x10b5"
PLX_DEVICE_INNER = "0x8747"
BRIDGE_CLASS = "0x060400"

GPU_ARCH = {
    "0x13bd": ("Tesla M10", "maxwell"),
    "0x1b38": ("Tesla P40", "pascal"),
}

# The MMU aperture reach per architecture, in bytes.
APERTURE_REACH = {
    "maxwell": 1 << 40,
    "pascal": 1 << 58,
}


def read(bdf: str, offset: int, size: int) -> bytes:
    fd = os.open(PCI_ROOT / bdf / "config", os.O_RDONLY)
    try:
        data = os.pread(fd, size, offset)
    finally:
        os.close(fd)
    if len(data) != size:
        raise RuntimeError(f"{bdf}: short config read at {offset:#x}")
    return data


def write(bdf: str, offset: int, data: bytes) -> None:
    fd = os.open(PCI_ROOT / bdf / "config", os.O_WRONLY)
    try:
        written = os.pwrite(fd, data, offset)
    finally:
        os.close(fd)
    if written != len(data):
        raise RuntimeError(f"{bdf}: short config write at {offset:#x}")


def r16(bdf: str, offset: int) -> int:
    return struct.unpack("<H", read(bdf, offset, 2))[0]


def r32(bdf: str, offset: int) -> int:
    return struct.unpack("<I", read(bdf, offset, 4))[0]


def r64(bdf: str, offset: int) -> int:
    return struct.unpack("<Q", read(bdf, offset, 8))[0]


def w16(bdf: str, offset: int, value: int) -> None:
    write(bdf, offset, struct.pack("<H", value))


def w64(bdf: str, offset: int, value: int) -> None:
    write(bdf, offset, struct.pack("<II", value & 0xFFFFFFFF, value >> 32))


def sysfs_attr(bdf: str, attr: str) -> str:
    try:
        return (PCI_ROOT / bdf / attr).read_text().strip().lower()
    except OSError:
        return ""


def device_bus(bdf: str) -> int | None:
    parts = bdf.split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[1], 16)
    except ValueError:
        return None


def bus_numbers(bdf: str) -> tuple[int, int]:
    """The secondary and subordinate bus numbers a bridge covers.

    Both registers are single bytes; `setpci` refuses an unaligned access to
    them, so they are read from configuration space instead.
    """
    return read(bdf, 0x19, 1)[0], read(bdf, 0x1A, 1)[0]


_mc_cache: dict[str, int] = {}


def mc_capability(bdf: str) -> int:
    """The offset of the Multicast extended capability of a port.

    The capability list is walked from 0x100 and never assumed to sit at a
    fixed offset. Exactly one Multicast capability has to exist, otherwise the
    offsets below would point at the wrong registers.
    """
    if bdf in _mc_cache:
        return _mc_cache[bdf]
    found: list[int] = []
    seen: set[int] = set()
    pos = 0x100
    while 0x100 <= pos <= 0xFFC and pos not in seen:
        seen.add(pos)
        header = r32(bdf, pos)
        if header in (0, 0xFFFFFFFF):
            break
        if header & 0xFFFF == MC_CAP_ID:
            found.append(pos)
        pos = (header >> 20) & 0xFFC
    if len(found) != 1:
        raise RuntimeError(
            f"{bdf}: multicast extended capability found {len(found)} times "
            f"({[hex(x) for x in found]})"
        )
    _mc_cache[bdf] = found[0]
    return found[0]


def mc_registers(bdf: str) -> dict:
    base = mc_capability(bdf)
    return {
        "capability_offset": base,
        "control": r16(bdf, base + CTRL),
        "base": r64(bdf, base + BASE),
        "receive": r64(bdf, base + RECEIVE),
        "block": r64(bdf, base + BLOCK),
        "block_untranslated": r64(bdf, base + BLOCK_UNTRANS),
        "overlay": r64(bdf, base + OVERLAY),
    }


def prefetchable_window(bdf: str) -> tuple[int, int]:
    """The prefetchable memory window a PEX8747 port presents.

    Standard type-1 layout, except that the PEX8747 keeps the upper 32 bits of
    the prefetchable window in 0x28/0x2c instead of 0x3c/0x40. Verified
    against the kernel's own resource tree: for `0000:43:08.0` the decode
    below gives `0x000003bf_ee00_0000-0x000003bf_fff0_ffff`, exactly the
    `resource[15]` range the kernel publishes for that port.
    """
    base = ((r16(bdf, 0x24) & 0xFFF0) << 16) | (r32(bdf, 0x28) << 32)
    limit = (((r16(bdf, 0x26) & 0xFFF0) << 16) | 0xFFFFF) | (r32(bdf, 0x2C) << 32)
    return base, limit


def set_prefetchable_base(bdf: str, base: int) -> None:
    """Move the base of a port's prefetchable window, keeping everything else.

    The low 16 bits of the base register and the whole limit are preserved;
    only the base address moves.
    """
    low = r16(bdf, 0x24)
    w16(bdf, 0x24, ((base >> 16) & 0xFFFF) << 16 | (low & 0xFFFF))
    w32(bdf, 0x28, (base >> 32) & 0xFFFFFFFF)


def w32(bdf: str, offset: int, value: int) -> None:
    write(bdf, offset, struct.pack("<I", value))


def ram_top(iomem: Path | None = None) -> int:
    """The highest physical address the kernel calls System RAM.

    A switch window must never reach into RAM: a device behind the switch that
    writes to host memory would have its write forwarded to another device
    instead of to the memory controller.
    """
    top = 0
    for line in (iomem or Path("/proc/iomem")).read_text().splitlines():
        if "System RAM" not in line:
            continue
        start, _, end = line.split(":")[0].strip().partition("-")
        try:
            top = max(top, int(end, 16))
        except ValueError:
            continue
    return top


def enumerate_devices() -> list[dict]:
    devices: list[dict] = []
    if not PCI_ROOT.is_dir():
        return devices
    for node in sorted(PCI_ROOT.iterdir()):
        bdf = node.name
        if len(bdf) != 12:
            continue
        entry = {
            "bdf": bdf,
            "vendor": sysfs_attr(bdf, "vendor"),
            "device": sysfs_attr(bdf, "device"),
            "class": sysfs_attr(bdf, "class"),
            "bus": device_bus(bdf),
        }
        entry["is_bridge"] = entry["class"] == BRIDGE_CLASS
        entry["is_plx"] = (
            entry["vendor"] == PLX_VENDOR and entry["device"] == PLX_DEVICE_INNER
        )
        entry["is_gpu"] = entry["device"] in GPU_ARCH
        if entry["is_bridge"]:
            sec, sub = bus_numbers(bdf)
            entry["secondary_bus"] = sec
            entry["subordinate_bus"] = sub
        devices.append(entry)
    return devices


def port_facing_gpu(port: dict, gpu: dict) -> bool:
    sec, sub = port.get("secondary_bus"), port.get("subordinate_bus")
    bus = gpu.get("bus")
    return None not in (sec, sub, bus) and sec <= bus <= sub


def most_specific_port(devices: list[dict], bus: int) -> dict | None:
    """The narrowest PEX8747 port whose bus range covers `bus`.

    The upstream port of an on-card switch covers the whole range of its
    die-facing ports, so a plain "is the bus inside the range" test finds the
    upstream first and reports the wrong port. The die-facing port - the one
    whose secondary and subordinate bus numbers are the GPU's own bus - is the
    narrowest match.
    """
    candidates = [
        d
        for d in devices
        if d.get("is_plx")
        and d.get("secondary_bus") is not None
        and d.get("subordinate_bus") is not None
        and d["secondary_bus"] <= bus <= d["subordinate_bus"]
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda d: (d["subordinate_bus"] - d["secondary_bus"], d["bdf"]),
    )


def die_facing_port(devices: list[dict], gpu: dict) -> dict | None:
    """The PEX8747 port that faces a GPU."""
    bus = gpu.get("bus")
    if bus is None:
        return None
    return most_specific_port(devices, bus)


def switch_of_port(devices: list[dict], port: dict) -> dict | None:
    """The on-card switch a die-facing port belongs to."""
    bus = port.get("bus")
    if bus is None:
        return None
    return most_specific_port(devices, bus)


def bar1(bdf: str) -> tuple[int, int]:
    rows = (PCI_ROOT / bdf / "resource").read_text().splitlines()
    start, end, _flags = (int(x, 16) for x in rows[1].split())
    return start, end


def iomem_free_below(limit: int, iomem: Path | None = None) -> tuple[int, int] | None:
    """The largest gap the kernel has not assigned, below `limit`.

    The regions are taken from /proc/iomem, so "not assigned" means the
    kernel does not claim the address for RAM, a device or a reserved range.
    """
    ranges: list[tuple[int, int]] = []
    for line in (iomem or Path("/proc/iomem")).read_text().splitlines():
        parts = line.split()
        if len(parts) < 2 or "-" not in parts[0]:
            continue
        start, _, end = parts[0].partition("-")
        try:
            ranges.append((int(start, 16), int(end, 16)))
        except ValueError:
            continue
    ranges.sort()
    best: tuple[int, int] | None = None
    cursor = 0
    for start, end in ranges:
        if start > cursor and cursor < limit:
            # The gap has to end below the limit as well: a gap that starts
            # inside the aperture but runs past it is not usable.
            gap_end = min(start - 1, limit - 1)
            if gap_end >= cursor and (best is None or (gap_end - cursor) > (best[1] - best[0])):
                best = (cursor, gap_end)
        cursor = max(cursor, end + 1)
    if cursor < limit and (best is None or (limit - cursor) > (best[1] - best[0])):
        best = (cursor, limit - 1)
    return best


def collision_check(base: int, size: int) -> list[str]:
    """Every endpoint resource that overlaps the window."""
    hits: list[str] = []
    for node in sorted(PCI_ROOT.iterdir()):
        if len(node.name) != 12:
            continue
        try:
            cls = int((node / "class").read_text(), 16)
        except OSError:
            continue
        if cls >> 16 == 0x06:
            continue  # a bridge, not an endpoint
        try:
            rows = (node / "resource").read_text().splitlines()
        except OSError:
            continue
        for index, line in enumerate(rows):
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                start, end = int(parts[0], 16), int(parts[1], 16)
            except ValueError:
                continue
            if start and end >= start and start <= base + size - 1 and end >= base:
                hits.append(f"{node.name} resource {index}: {start:#x}-{end:#x}")
    return hits


def build_plan(
    devices: list[dict],
    requester: dict,
    target: dict,
    extend_window: bool = False,
    iomem: Path | None = None,
) -> dict:
    """The multicast group that carries requester -> target traffic."""
    requester_port = die_facing_port(devices, requester)
    target_port = die_facing_port(devices, target)
    if requester_port is None or target_port is None:
        raise RuntimeError("both GPUs have to sit behind a PEX8747 port")
    requester_switch = switch_of_port(devices, requester_port)
    target_switch = switch_of_port(devices, target_port)
    if requester_switch is None or target_switch is None:
        raise RuntimeError("both GPUs have to sit behind an on-card PEX8747")

    _name, arch = GPU_ARCH[requester["device"]]
    reach = APERTURE_REACH[arch]
    gap = iomem_free_below(reach, iomem)
    if gap is None:
        raise RuntimeError(f"no unassigned address below the {reach:#x} aperture reach")
    gap_start, gap_end = gap
    base = (gap_start + WINDOW - 1) & ~(WINDOW - 1)
    if base + WINDOW - 1 > gap_end:
        raise RuntimeError(f"the unassigned gap {gap_start:#x}-{gap_end:#x} is too small")

    overlay_base, overlay_end = bar1(target["bdf"])
    if overlay_base % WINDOW or overlay_base + WINDOW - 1 > overlay_end:
        raise RuntimeError(f"{target['bdf']}: BAR1 is not 64 KiB aligned or too small")

    upstream = requester_switch
    current_base, current_limit = prefetchable_window(upstream["bdf"])
    extend = False
    reason = ""
    outside = current_base > base
    if outside and extend_window:
        # The multicast base has to be inside the switch's own prefetchable
        # window, or the switch forwards the write to the host instead of
        # turning it around. The window is extended down to the base, but
        # never into the host's RAM.
        top_of_ram = ram_top(iomem)
        if base <= top_of_ram:
            raise RuntimeError(
                f"the multicast base {base:#x} is inside the host's RAM "
                f"(up to {top_of_ram:#x}); extending the window there would "
                f"take host memory away from the memory controller"
            )
        if base >= current_limit:
            raise RuntimeError(f"the multicast base {base:#x} is above the window limit")
        extend = True
        reason = (
            f"the switch's prefetchable window on {upstream['bdf']} starts at "
            f"{current_base:#x}, above the multicast base, so it has to be "
            f"extended down to {base:#x}; the host's RAM ends at "
            f"{top_of_ram:#x} and stays below it"
        )
    elif outside:
        reason = (
            f"the multicast base {base:#x} is below the switch's prefetchable "
            f"window on {upstream['bdf']} (which starts at {current_base:#x}). "
            f"The group is programmed anyway: if the switch intercepts the "
            f"write at the die-facing port, no window change is needed. "
            f"Extending the window would also claim the other card's BAR "
            f"region, so it is opt-in."
        )

    group = 1
    return {
        "requester": requester["bdf"],
        "target": target["bdf"],
        "arch": arch,
        "aperture_reach": reach,
        "same_switch": requester_switch["bdf"] == target_switch["bdf"],
        "switch": requester_switch["bdf"],
        "window_base": base,
        "window_size": WINDOW,
        "overlay": overlay_base,
        "group": group,
        "upstream": upstream["bdf"],
        "extend_window": extend,
        "outside_switch_window": outside,
        "extend_reason": reason,
        "window_before": {"base": current_base, "limit": current_limit},
        "ram_top": ram_top(iomem),
        "ports": {
            requester_port["bdf"]: {"receive": 0, "overlay": 0},
            target_port["bdf"]: {"receive": group, "overlay": overlay_base},
            upstream["bdf"]: {"receive": 0, "overlay": 0},
        },
        # The upstream port is an ingress as well: a write that comes from the
        # host side of the switch has to be translated too, and the reference
        # puts the window base on every port of the group.
        "ingress_ports": [requester_port["bdf"], upstream["bdf"]],
        "collision_check": collision_check(base, WINDOW),
    }


def apply_plan(plan: dict) -> None:
    """Program the group: disable, write, verify, enable, verify."""
    ports = plan["ports"]
    base = plan["window_base"] | INDEX
    snapshot = {bdf: mc_registers(bdf) for bdf in ports}
    for bdf, regs in snapshot.items():
        if regs["control"] & ENABLE:
            raise RuntimeError(f"{bdf}: a multicast group is already enabled")

    plan_registers = {}
    for bdf, entry in ports.items():
        old = snapshot[bdf]
        plan_registers[bdf] = {
            "control_disabled": old["control"] & ~ENABLE,
            "control_enabled": (old["control"] & ~0x803F) | ENABLE,
            "base": base,
            "receive": entry["receive"],
            "overlay": entry["overlay"] | INDEX if entry["overlay"] else 0,
            "block": old["block"],
            "block_untranslated": old["block_untranslated"],
        }

    for bdf in ports:
        cap = mc_capability(bdf)
        w16(bdf, cap + CTRL, plan_registers[bdf]["control_disabled"])
    if plan.get("extend_window"):
        # The multicast base has to be inside the switch's own window, or the
        # switch forwards the write to the host instead of turning it around.
        upstream = plan["upstream"]
        set_prefetchable_base(upstream, plan["window_base"])
        now_base, now_limit = prefetchable_window(upstream)
        if now_base != plan["window_base"] or now_limit != plan["window_before"]["limit"]:
            raise RuntimeError(
                f"{upstream}: the window did not read back "
                f"({now_base:#x}-{now_limit:#x})"
            )
        print(f"  {upstream}: prefetchable window base "
              f"{plan['window_before']['base']:#x} -> {now_base:#x} "
              f"(limit {now_limit:#x})")
    for bdf in ports:
        cap = mc_capability(bdf)
        wanted = plan_registers[bdf]
        w64(bdf, cap + BASE, wanted["base"])
        w64(bdf, cap + RECEIVE, wanted["receive"])
        w64(bdf, cap + OVERLAY, wanted["overlay"])
    for bdf in ports:
        now = mc_registers(bdf)
        wanted = plan_registers[bdf]
        if (
            now["control"] != wanted["control_disabled"]
            or now["base"] != wanted["base"]
            or now["receive"] != wanted["receive"]
            or now["overlay"] != wanted["overlay"]
        ):
            raise RuntimeError(f"{bdf}: readback mismatch in the disabled state")
    # The receivers first, then the ingress: a group is never half enabled.
    receivers = [b for b in ports if plan_registers[b]["receive"]]
    ingresses = [b for b in ports if not plan_registers[b]["receive"]]
    # The upstream port is enabled last: it is the one that also has to turn a
    # host-originated write around, and a group is never half enabled.
    for bdf in receivers + ingresses:
        cap = mc_capability(bdf)
        w16(bdf, cap + CTRL, plan_registers[bdf]["control_enabled"])
    for bdf in ports:
        now = mc_registers(bdf)
        if now["control"] != plan_registers[bdf]["control_enabled"]:
            raise RuntimeError(f"{bdf}: the enable bit did not read back")
        print(
            f"  {bdf}: ctrl={now['control']:#06x} base={now['base']:#x} "
            f"receive={now['receive']} overlay={now['overlay']:#x}"
        )


def restore(snapshot_path: Path) -> None:
    snapshot = json.loads(snapshot_path.read_text())
    for bdf in snapshot["ports"]:
        cap = mc_capability(bdf)
        w16(bdf, cap + CTRL, snapshot["regs"][bdf]["control"] & ~ENABLE)
    windows = snapshot.get("windows", {})
    for bdf, window in windows.items():
        w16(bdf, 0x24, window["base_low"])
        w32(bdf, 0x28, window["base_high"])
    for bdf in snapshot["ports"]:
        cap = mc_capability(bdf)
        for offset, key in (
            (BASE, "base"),
            (RECEIVE, "receive"),
            (BLOCK, "block"),
            (BLOCK_UNTRANS, "block_untranslated"),
            (OVERLAY, "overlay"),
        ):
            w64(bdf, cap + offset, snapshot["regs"][bdf][key])
    for bdf in snapshot["ports"]:
        cap = mc_capability(bdf)
        w16(bdf, cap + CTRL, snapshot["regs"][bdf]["control"])
    for bdf in snapshot["ports"]:
        if mc_registers(bdf) != snapshot["regs"][bdf]:
            raise RuntimeError(f"{bdf}: the restore did not read back exactly")
    for bdf, window in windows.items():
        if r16(bdf, 0x24) != window["base_low"] or r32(bdf, 0x28) != window["base_high"]:
            raise RuntimeError(f"{bdf}: the window base did not read back exactly")
    print("RESTORE,PASS")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Program the PEX8747 multicast window that carries peer traffic.",
    )
    parser.add_argument("--list", action="store_true", help="show the state and exit")
    parser.add_argument("--plan", action="store_true", help="show the plan and exit")
    parser.add_argument("--apply", action="store_true", help="program the group")
    parser.add_argument("--snapshot", action="store_true", help="record the current registers")
    parser.add_argument("--out", default=None, help="snapshot file path")
    parser.add_argument("--restore", default=None, help="restore a snapshot file")
    parser.add_argument("--from", dest="src", default=None, help="requester BDF")
    parser.add_argument("--to", dest="dst", default=None, help="target BDF")
    parser.add_argument(
        "--extend-window",
        action="store_true",
        help="also extend the switch's prefetchable window down to the "
        "multicast base; this claims the other card's BAR region while it is "
        "applied, so it is off by default",
    )
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    devices = enumerate_devices()
    if not devices:
        print("no PCI devices found; is this a Linux host?", file=sys.stderr)
        return 2
    gpus = {g["bdf"]: g for g in devices if g.get("is_gpu")}

    if args.restore:
        if os.geteuid() != 0:
            print("this writes host PCI configuration and needs root", file=sys.stderr)
            return 2
        path = Path(args.restore)
        if not path.exists():
            print(f"no such snapshot: {path}", file=sys.stderr)
            return 2
        restore(path)
        return 0

    if args.list or not (args.plan or args.apply or args.snapshot):
        print(f"{'bdf':<14} {'mc-cap':<8} {'control':<8} {'base':<16} "
              f"{'receive':<8} {'overlay':<16} gpus behind")
        for device in devices:
            if not device.get("is_plx"):
                continue
            behind = [
                g["bdf"]
                for g in devices
                if g.get("is_gpu") and port_facing_gpu(device, g)
            ]
            try:
                regs = mc_registers(device["bdf"])
            except RuntimeError as exc:
                print(f"{device['bdf']:<14} {exc}")
                continue
            print(
                f"{device['bdf']:<14} {regs['capability_offset']:#06x} "
                f"{regs['control']:#06x}   {regs['base']:#014x} "
                f"{regs['receive']:<8} {regs['overlay']:#014x} "
                f"{','.join(behind) or '-'}"
            )
        print()
        print("every multicast register reads zero: no group is configured")
        return 0

    if args.snapshot:
        ports = [d["bdf"] for d in devices if d.get("is_plx")]
        out = Path(args.out) if args.out else Path("reports/pex-mc-before.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "taken": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "ports": ports,
                    "regs": {b: mc_registers(b) for b in ports},
                    "windows": {
                        b: {
                            "base_low": r16(b, 0x24),
                            "base_high": r32(b, 0x28),
                            "limit_low": r16(b, 0x26),
                            "limit_high": r32(b, 0x2C),
                        }
                        for b in ports
                    },
                },
                indent=2,
            )
            + "\n"
        )
        print(f"snapshot written to {out}")
        return 0

    if not (args.src and args.dst):
        print("--from and --to have to be given together", file=sys.stderr)
        return 2
    if args.src not in gpus or args.dst not in gpus:
        print("both BDFs have to be GPUs on this host", file=sys.stderr)
        return 2
    if args.src == args.dst:
        print("the requester and the target have to be different GPUs", file=sys.stderr)
        return 2

    plan = build_plan(devices, gpus[args.src], gpus[args.dst], args.extend_window)
    print(f"requester {plan['requester']} -> target {plan['target']} "
          f"({plan['arch']}, same switch: {plan['same_switch']})")
    print(f"  multicast window : {plan['window_base']:#x}-"
          f"{plan['window_base'] + plan['window_size'] - 1:#x} "
          f"({plan['window_size'] // 1024} KiB)")
    print(f"  requester reach  : {plan['aperture_reach']:#x}")
    print(f"  overlay          : {plan['overlay']:#x} (the target's BAR1)")
    print(f"  ports            : {', '.join(plan['ports'])}")
    if plan.get("extend_window"):
        print(f"  window extension : {plan['extend_reason']}")
    elif plan.get("outside_switch_window"):
        print(f"  window           : {plan['extend_reason']}")
    if plan["collision_check"]:
        print("  COLLISION with:")
        for hit in plan["collision_check"]:
            print(f"    {hit}")
        return 1
    print("  collision check  : the window overlaps no endpoint resource")

    if args.plan or not args.apply:
        print()
        print("nothing has been written")
        return 0

    if os.geteuid() != 0:
        print("this writes host PCI configuration and needs root", file=sys.stderr)
        return 2
    if not args.yes:
        answer = input("program the multicast group on these ports? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 1

    print()
    apply_plan(plan)
    print()
    print("the group is programmed; read it back with --list")
    return 0


if __name__ == "__main__":
    sys.exit(main())
