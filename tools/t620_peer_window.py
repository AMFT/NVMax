#!/usr/bin/env python3
"""Audit whether one GPU on this host can DMA into another GPU's BAR1.

The replacement driver expresses peer traffic as an ordinary system-memory
page-table entry whose physical address is the *peer's own* BAR1 bus address
(`MapTarget::PeerBar1`). That only works when three independent conditions
hold on the live machine, and this script checks all three from the host:

1. **The address has to be encodable by the requester.** The Maxwell (GM107)
   system-memory aperture carries 28 bits of page number - 1 TiB of physical
   reach - and the Pascal (GP102) one carries 46 bits. If the peer's BAR1 sits
   above the requester's reach, the requester cannot form the transaction at
   all and no switch configuration can help.

2. **The switch has to route the transaction to the peer's port.** Each
   die-facing PEX8747 port has a prefetchable memory window covering its own
   GPU's BAR1 and BAR3; the transaction is only delivered when the peer's BAR1
   falls inside that window.

3. **The switch must not redirect the transaction to the root complex.** That
   is the ACS control register on the same bridge: the P2P request and P2P
   completion redirect bits (`0x000c`) have to be clear for the request to turn
   around inside the switch. `tools/t620_acs_relax.py` clears them.

The script also reports the IOMMU group of each GPU, because two GPUs in
different groups need an explicit peer-BAR mapping in the requester's domain
before any of the above can produce a delivered transaction.

Everything is read from sysfs and from PCI configuration space. Nothing is
written, and no device is opened.

usage:
    tools/t620_peer_window.py                    # audit every GPU pair
    tools/t620_peer_window.py --from 0000:44:00.0 --to 0000:45:00.0
    tools/t620_peer_window.py --json reports/t620-peer-window.json
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

PCI_ROOT = Path("/sys/bus/pci/devices")

# PCI device ids of the accelerators this fleet carries.
GPU_ARCH = {
    "0x13bd": ("Tesla M10", "maxwell"),
    "0x1b38": ("Tesla P40", "pascal"),
}

# The MMU aperture reach per architecture, in bytes.
#
# Maxwell (GM10X): the system-memory address field is bits 31:4 of the PTE, so
# 28 bits of page number - 2^28 pages of 4 KiB = 1 TiB. Recovered from the
# original's `make_pte_maxwell` and matched by our own encoder
# (`legacy_hal::mmu_v1::encode_pte`, `(phys >> 12) & 0x0fff_ffff`).
#
# Pascal (GP10X): `ADDR_SYS` is bits 53:8 of the PTE, so 46 bits of page
# number - 2^46 pages of 4 KiB = 256 TiB
# (`legacy_hal::mmu_v2_pascal::encode_pte`).
APERTURE_REACH = {
    "maxwell": 1 << 40,
    "pascal": 1 << 58,
}

PLX_VENDOR = "0x10b5"
PLX_DEVICE_INNER = "0x8747"
BRIDGE_CLASS = "0x060400"

# The PCIe Multicast extended capability. The m10dis reference uses it for its
# *broadcast* direction; the peer direction does not need it. Reported so that
# its presence on this switch is on the record.
MC_CAP_ID = 0x0012


def run(cmd: str, timeout: int = 30) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"timeout: {cmd}"
    except OSError as exc:
        return None, str(exc)


def config_read(bdf: str, offset: int, size: int) -> bytes:
    """Read PCI configuration space through sysfs.

    `lspci -vv` prints nothing on this host, so the configuration space is
    read directly. This is also what the m10dis reference does.
    """
    path = PCI_ROOT / bdf / "config"
    fd = os.open(path, os.O_RDONLY)
    try:
        data = os.pread(fd, size, offset)
    finally:
        os.close(fd)
    if len(data) != size:
        raise RuntimeError(f"{bdf}: short config read at {offset:#x}")
    return data


def u16(bdf: str, offset: int) -> int:
    return struct.unpack("<H", config_read(bdf, offset, 2))[0]


def u32(bdf: str, offset: int) -> int:
    return struct.unpack("<I", config_read(bdf, offset, 4))[0]


def u64(bdf: str, offset: int) -> int:
    return struct.unpack("<Q", config_read(bdf, offset, 8))[0]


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


def bus_numbers(bdf: str) -> tuple[int | None, int | None]:
    """The secondary and subordinate bus numbers a bridge covers.

    Both registers are single bytes; `setpci` refuses an unaligned access to
    them, so they are read from configuration space instead.
    """
    sec = config_read(bdf, 0x19, 1)[0]
    sub = config_read(bdf, 0x1a, 1)[0]
    return sec, sub


def bridge_windows(bdf: str) -> dict:
    """The memory windows a PEX8747 port presents to its downstream side.

    Standard type-1 header layout, except that the PEX8747 keeps the upper 32
    bits of the prefetchable window in 0x28/0x2c instead of 0x3c/0x40. That
    layout is verified against the kernel's own resource tree: for
    `0000:43:08.0` the decode below gives
    `0x000003bf_ee00_0000-0x000003bf_fff0_ffff`, which is exactly the
    `resource[15]` range the kernel publishes for that port.

    A limit register holds the inclusive limit address with its low 12 bits
    read as one, so the limit is completed with `0xffffff` and not `0xffff`.
    """
    mem_base = (u16(bdf, 0x20) & 0xFFF0) << 16
    mem_limit = ((u16(bdf, 0x22) & 0xFFF0) << 16) | 0xFFFFF
    pref_base = ((u16(bdf, 0x24) & 0xFFF0) << 16) | (u32(bdf, 0x28) << 32)
    pref_limit = (((u16(bdf, 0x26) & 0xFFF0) << 16) | 0xFFFFF) | (u32(bdf, 0x2C) << 32)
    return {
        "mem": None if mem_base > mem_limit else (mem_base, mem_limit),
        "pref": None if pref_base > pref_limit else (pref_base, pref_limit),
    }


def find_multicast_capability(bdf: str) -> int | None:
    """The offset of the Multicast extended capability, if the port has one.

    The capability list is walked from 0x100 and never assumed to sit at a
    fixed offset.
    """
    pos = 0x100
    seen: set[int] = set()
    while 0x100 <= pos <= 0xFFC and pos not in seen:
        seen.add(pos)
        header = u32(bdf, pos)
        if header in (0, 0xFFFFFFFF):
            break
        if header & 0xFFFF == MC_CAP_ID:
            return pos
        pos = (header >> 20) & 0xFFC
    return None


def bar1(bdf: str) -> tuple[int, int] | None:
    """The BAR1 range of a device, from the kernel's resource table."""
    try:
        rows = (PCI_ROOT / bdf / "resource").read_text().splitlines()
    except OSError:
        return None
    if len(rows) < 2:
        return None
    start, end, _flags = (int(x, 16) for x in rows[1].split())
    if not start or not end:
        return None
    return start, end


def iommu_group(bdf: str) -> str:
    try:
        return Path(
            os.path.realpath(PCI_ROOT / bdf / "iommu_group")
        ).name
    except OSError:
        return ""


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


def build_topology(devices: list[dict]) -> list[dict]:
    """The on-card PEX8747 switches, their ports and the GPU behind each port.

    Nothing is assumed: a GPU belongs to a port when its bus number falls
    inside that port's secondary/subordinate range, and a port belongs to an
    upstream switch when the port's own bus falls inside the upstream's range.
    """
    ports = [d for d in devices if d.get("is_plx")]
    gpus = [d for d in devices if d.get("is_gpu")]
    switches = []
    for upstream in ports:
        sec = upstream.get("secondary_bus")
        sub = upstream.get("subordinate_bus")
        if sec is None or sub is None:
            continue
        members = []
        for port in ports:
            if port is upstream:
                continue
            if port.get("bus") is not None and sec <= port["bus"] <= sub:
                behind = [
                    g
                    for g in gpus
                    if g.get("bus") is not None
                    and port["secondary_bus"] is not None
                    and port["secondary_bus"] <= g["bus"] <= port["subordinate_bus"]
                ]
                members.append({"port": port, "gpus": behind})
        if not members:
            continue
        switches.append({"upstream": upstream, "members": members})
    return switches


def port_faces_gpu(port: dict, gpu: dict) -> bool:
    sec = port.get("secondary_bus")
    sub = port.get("subordinate_bus")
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


def switch_faces_gpu(switch: dict, gpu: dict) -> dict | None:
    for member in switch["members"]:
        if port_faces_gpu(member["port"], gpu):
            return member["port"]
    return None


def acs_control(bdf: str) -> int | None:
    """The ACS control register, or None when the port has no ACS capability.

    The identity word at ECAP_ACS+2 has to read b701 before the control word
    at ECAP_ACS+6 means anything; a different identity means the offsets point
    somewhere else and the value is not reported as ACS.
    """
    rc, out = run(f"setpci -s {bdf} ECAP_ACS+2.w")
    if rc != 0 or not out:
        return None
    if out.split()[0].lower() != "b701":
        return None
    rc, out = run(f"setpci -s {bdf} ECAP_ACS+6.w")
    if rc != 0 or not out:
        return None
    try:
        return int(out.split()[0], 16)
    except ValueError:
        return None


def audit_pair(requester: dict, target: dict, switches: list[dict]) -> dict:
    """The three conditions for requester -> target peer DMA, plus context."""
    name, arch = GPU_ARCH[requester["device"]]
    reach = APERTURE_REACH[arch]
    target_bar = bar1(target["bdf"])
    result: dict = {
        "requester": requester["bdf"],
        "target": target["bdf"],
        "requester_arch": arch,
        "aperture_reach": reach,
        "aperture_reach_human": f"{reach >> 30} GiB",
        "checks": {},
    }
    if target_bar is None:
        result["checks"]["aperture"] = {
            "ok": False,
            "why": "the target has no BAR1 in the kernel's resource table",
        }
        return result

    bar_start, bar_end = target_bar
    page_number = bar_start >> 12
    fits = page_number < (reach >> 12)
    result["target_bar1"] = {"start": bar_start, "end": bar_end}
    result["checks"]["aperture"] = {
        "ok": fits,
        "bar1": f"{bar_start:#x}-{bar_end:#x}",
        "page_number": page_number,
        "why": (
            f"the target BAR1 is at {bar_start:#x} "
            f"({bar_start / (1 << 30):.1f} GiB), inside the {reach >> 30} GiB "
            f"{arch} aperture reach"
            if fits
            else f"the target BAR1 is at {bar_start:#x}, above the "
            f"{reach >> 30} GiB {arch} aperture reach"
        ),
    }

    # Which switch port faces the target, and does its window cover the BAR1?
    target_port = None
    target_switch = None
    for switch in switches:
        port = switch_faces_gpu(switch, target)
        if port is not None:
            target_port = port
            target_switch = switch
            break
    if target_port is None:
        result["checks"]["switch_route"] = {
            "ok": False,
            "why": "no PEX8747 port faces the target on this host",
        }
        result["checks"]["acs"] = {
            "ok": False,
            "why": "no PEX8747 port faces the target on this host",
        }
        result["checks"]["same_switch"] = {
            "ok": False,
            "why": "no PEX8747 port faces the target on this host",
        }
        return result

    windows = bridge_windows(target_port["bdf"])
    covering = [
        name
        for name, window in windows.items()
        if window and window[0] <= bar_start and bar_end <= window[1]
    ]
    result["checks"]["switch_route"] = {
        "ok": bool(covering),
        "port": target_port["bdf"],
        "windows": {
            name: (None if window is None else [f"{window[0]:#x}", f"{window[1]:#x}"])
            for name, window in windows.items()
        },
        "why": (
            f"the {target_port['bdf']} window(s) {','.join(covering)} cover the "
            f"target BAR1, so the switch forwards the transaction down"
            if covering
            else f"no window of {target_port['bdf']} covers the target BAR1"
        ),
    }

    control = acs_control(target_port["bdf"])
    redirect_cleared = control is not None and (control & 0x000C) == 0
    result["checks"]["acs"] = {
        "ok": redirect_cleared,
        "port": target_port["bdf"],
        "control": None if control is None else f"{control:#06x}",
        "why": (
            f"the P2P redirect bits of {target_port['bdf']} are clear, so the "
            f"request turns around inside the switch"
            if redirect_cleared
            else f"the P2P redirect bits of {target_port['bdf']} are still set "
            f"(control {control}), so the request would be redirected to the "
            f"root complex"
        ),
    }

    requester_port = switch_faces_gpu(target_switch, requester)
    result["checks"]["same_switch"] = {
        "ok": requester_port is not None,
        "port": None if requester_port is None else requester_port["bdf"],
        "why": (
            f"the requester and the target share the switch behind "
            f"{target_switch['upstream']['bdf']}"
            if requester_port is not None
            else "the requester and the target are on different on-card switches, "
            "so the transaction crosses the host root complex"
        ),
    }

    req_group = iommu_group(requester["bdf"])
    tgt_group = iommu_group(target["bdf"])
    result["iommu"] = {
        "requester_group": req_group,
        "target_group": tgt_group,
        "same_domain": bool(req_group) and req_group == tgt_group,
        "why": (
            "the requester and the target share one IOMMU domain"
            if req_group and req_group == tgt_group
            else "the requester and the target are in different IOMMU domains, "
            "so the peer's BAR1 needs an explicit mapping in the requester's "
            "domain before the write can be delivered"
        ),
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit the peer-DMA path between the GPUs on this host.",
    )
    parser.add_argument("--from", dest="src", default=None, help="requester BDF")
    parser.add_argument("--to", dest="dst", default=None, help="target BDF")
    parser.add_argument("--json", default=None, help="write the audit as JSON")
    args = parser.parse_args()

    devices = enumerate_devices()
    if not devices:
        print("no PCI devices found; is this a Linux host?", file=sys.stderr)
        return 2
    gpus = [d for d in devices if d.get("is_gpu")]
    if not gpus:
        print("no supported GPUs found on this host", file=sys.stderr)
        return 2
    switches = build_topology(devices)

    print("GPUs")
    print(f"{'bdf':<14} {'board':<12} {'arch':<8} {'BAR1':<26} {'iommu':<6} port")
    for gpu in gpus:
        name, arch = GPU_ARCH[gpu["device"]]
        port = None
        for switch in switches:
            port = switch_faces_gpu(switch, gpu)
            if port is not None:
                break
        window = bar1(gpu["bdf"])
        window_text = "-" if window is None else f"{window[0]:#x}-{window[1]:#x}"
        print(
            f"{gpu['bdf']:<14} {name:<12} {arch:<8} {window_text:<26} "
            f"{iommu_group(gpu['bdf']) or '-':<6} {port['bdf'] if port else '-'}"
        )

    print()
    print("switches")
    for switch in switches:
        upstream = switch["upstream"]
        mc = find_multicast_capability(upstream["bdf"])
        print(
            f"  {upstream['bdf']}  upstream  multicast-capability="
            f"{'yes' if mc is not None else 'no'}"
        )
        for member in switch["members"]:
            port = member["port"]
            behind = ",".join(g["bdf"] for g in member["gpus"]) or "-"
            control = acs_control(port["bdf"])
            state = (
                "no ACS capability"
                if control is None
                else f"acs={control:#06x}"
                + (" p2p-redirect-cleared" if (control & 0x000C) == 0 else " REDIRECT SET")
            )
            print(f"    {port['bdf']}  {state:<34} gpus={behind}")

    # Every ordered pair of distinct GPUs, or the one the operator named.
    pairs: list[tuple[dict, dict]] = []
    if args.src or args.dst:
        if not (args.src and args.dst):
            print("--from and --to have to be given together", file=sys.stderr)
            return 2
        by_bdf = {g["bdf"]: g for g in gpus}
        if args.src not in by_bdf or args.dst not in by_bdf:
            print("both BDFs have to be GPUs on this host", file=sys.stderr)
            return 2
        pairs.append((by_bdf[args.src], by_bdf[args.dst]))
    else:
        for requester in gpus:
            for target in gpus:
                if requester is not target:
                    pairs.append((requester, target))

    audits = [audit_pair(r, t, switches) for r, t in pairs]
    failed = 0
    for audit in audits:
        checks = audit["checks"]
        ok = all(check["ok"] for check in checks.values())
        if not ok:
            failed += 1
        print()
        print(f"{audit['requester']} -> {audit['target']}  {'PASS' if ok else 'FAIL'}")
        for name, check in checks.items():
            print(f"    [{'ok' if check['ok'] else 'XX'}] {name}: {check['why']}")
        if "iommu" in audit:
            print(f"    [--] iommu: {audit['iommu']['why']}")

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"audits": audits}, indent=2) + "\n")
        print(f"\naudit written to {out}")

    print()
    print(f"{len(audits) - failed}/{len(audits)} peer pairs pass every check")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
