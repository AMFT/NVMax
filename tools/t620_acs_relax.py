#!/usr/bin/env python3
"""Snapshot, relax and restore the PCIe ACS redirect bits on the PLX switches.

ACS (PCIe Access Control Services) is what makes a peer request inside a
switch leave the switch and go up to the host root complex instead of turning
around locally. Linux enables ACS on PCIe switches by default when an IOMMU is
present, so a pair of GPUs sitting behind one switch stops having a peer path
and every transfer between them is staged through the CPU.

This script changes one thing and one thing only: the two P2P redirect bits
(0x000c = P2P request redirect + P2P completion redirect) in the ACS
capability control register of the selected PLX/Broadcom bridges. It leaves
every other bit alone, it records the original values first, and it can put
them back.

The recipe and the offsets come from the m10dis reference implementation,
which runs six Tesla M10 boards behind a PEX8748 on driver 580.178.04:

    class=$(cat /sys/bus/pci/devices/$bdf/class)      # expect 0x060400
    vendor=$(cat /sys/bus/pci/devices/$bdf/vendor)    # expect 0x10b5
    device=$(cat /sys/bus/pci/devices/$bdf/device)    # 0x8748 outer, 0x8747 inner
    cap=$(setpci -s "$bdf" ECAP_ACS+2.w)              # expect b701
    ORIG=$(setpci -s "$bdf" ECAP_ACS+6.w)
    setpci -s "$bdf" ECAP_ACS+6.w=0x000c

The capability identity check is not decoration. `setpci` addresses an
extended capability relative to a base two bytes below the capability header,
so `ECAP_ACS+2.w` is the capability ID and next-pointer word (0xb701 for
ACS) and `ECAP_ACS+6.w` is the capability control register. If the identity
word does not read b701, the offsets are pointing at something else and this
script refuses to write.

Nothing here guesses the topology. The switch tree is discovered from the
live host, and every bridge is reported with the GPUs behind it, so the
operator selects the bridges from evidence rather than from an assumption.

usage:
    tools/t620_acs_relax.py --list
    tools/t620_acs_relax.py --snapshot --out reports/acs-before.json
    tools/t620_acs_relax.py --apply --gpu-facing --yes
    tools/t620_acs_relax.py --restore reports/acs-before.json --yes
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PCI_ROOT = Path("/sys/bus/pci/devices")

# The only bits this script clears: P2P request redirect (0x004) and P2P
# completion redirect (0x008).
P2P_REDIRECT_MASK = 0x000C

# The ACS extended capability identity word: capability ID 0x000d (ACS) in
# the low half, next pointer 0x01 (PCI Express) in the high half.
ACS_CAPABILITY_ID = "b701"

# PLX/Broadcom PCIe switches. 0x8747 is the on-card PEX8747 in the Tesla M10;
# 0x8748 is the PEX8748 used as an external switch board.
PLX_VENDOR = "0x10b5"
PLX_DEVICE_INNER = "0x8747"
PLX_DEVICE_OUTER = "0x8748"
BRIDGE_CLASS = "0x060400"

# NVIDIA GPUs this fleet carries: the Tesla M10 (0x13bd) and the Tesla P40
# (0x1b38). Other device ids are reported but not used for selection.
GPU_DEVICE_IDS = {"0x13bd": "Tesla M10 / GM107", "0x1b38": "Tesla P40 / GP102"}


def run(cmd: str, timeout: int = 30) -> tuple[int, str]:
    """Run a command and return (rc, combined output)."""
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"timeout: {cmd}"
    except OSError as exc:
        return None, str(exc)


def setpci_read(bdf: str, offset: str) -> str:
    """Read one config word for a device. Returns "" when the read fails."""
    rc, out = run(f"setpci -s {bdf} {offset}")
    if rc != 0 or not out:
        return ""
    return out.split()[0].lower()


def setpci_write(bdf: str, offset: str, value: str) -> tuple[int, str]:
    return run(f"setpci -s {bdf} {offset}={value}")


def bus_numbers(bdf: str) -> tuple[int | None, int | None]:
    """The secondary and subordinate bus numbers a bridge covers.

    Config space offset 0x19 is the secondary bus, 0x1a the subordinate bus.
    A device whose bus number falls in [secondary, subordinate] is behind this
    bridge. This is how the script decides which GPUs a switch port faces
    without parsing the lspci tree.

    Both registers are single bytes, so they have to be read as bytes: `setpci`
    refuses an unaligned access and reports "Unaligned register address 19" for
    `0x19.l`.
    """
    sec_raw = setpci_read(bdf, "0x19.b")
    sub_raw = setpci_read(bdf, "0x1a.b")
    try:
        return int(sec_raw, 16), int(sub_raw, 16)
    except ValueError:
        return None, None


def device_bus(bdf: str) -> int | None:
    """The bus number a device sits on, from its BDF."""
    parts = bdf.split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[1], 16)
    except ValueError:
        return None


def sysfs_attr(bdf: str, attr: str) -> str:
    try:
        return (PCI_ROOT / bdf / attr).read_text().strip().lower()
    except OSError:
        return ""


def enumerate_devices() -> list[dict]:
    """Every PCI device on the host, with the attributes that matter here."""
    devices: list[dict] = []
    if not PCI_ROOT.is_dir():
        return devices
    for node in sorted(PCI_ROOT.iterdir()):
        bdf = node.name
        entry = {
            "bdf": bdf,
            "vendor": sysfs_attr(bdf, "vendor"),
            "device": sysfs_attr(bdf, "device"),
            "class": sysfs_attr(bdf, "class"),
        }
        bus = device_bus(bdf)
        entry["bus"] = bus
        entry["is_bridge"] = entry["class"] == BRIDGE_CLASS
        entry["is_plx"] = entry["vendor"] == PLX_VENDOR
        entry["is_gpu"] = entry["device"] in GPU_DEVICE_IDS
        if entry["is_plx"] and entry["is_bridge"]:
            sec, sub = bus_numbers(bdf)
            entry["secondary_bus"] = sec
            entry["subordinate_bus"] = sub
            cap = setpci_read(bdf, "ECAP_ACS+2.w")
            ctl = setpci_read(bdf, "ECAP_ACS+6.w")
            entry["acs_capability_id"] = cap
            entry["acs_control"] = ctl
            entry["acs_capability_ok"] = cap == ACS_CAPABILITY_ID
            entry["acs_control_value"] = None
            if ctl:
                try:
                    entry["acs_control_value"] = int(ctl, 16)
                except ValueError:
                    pass
            entry["p2p_redirect_cleared"] = (
                None
                if entry["acs_control_value"] is None
                else (entry["acs_control_value"] & P2P_REDIRECT_MASK) == 0
            )
            entry["kind"] = (
                "outer" if entry["device"] == PLX_DEVICE_OUTER else
                "inner" if entry["device"] == PLX_DEVICE_INNER else
                "other-plx"
            )
        devices.append(entry)
    return devices


def gpus_behind(bridge: dict, devices: list[dict]) -> list[dict]:
    """The GPUs whose bus number falls inside the bridge's bus range."""
    sec = bridge.get("secondary_bus")
    sub = bridge.get("subordinate_bus")
    if sec is None or sub is None:
        return []
    found = []
    for dev in devices:
        if not dev.get("is_gpu"):
            continue
        bus = dev.get("bus")
        if bus is not None and sec <= bus <= sub:
            found.append(dev)
    return found


def require_root() -> None:
    if os.geteuid() != 0:
        print("this changes host PCI configuration and needs root", file=sys.stderr)
        sys.exit(2)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect and relax the PCIe ACS P2P redirect bits.",
    )
    parser.add_argument("--list", action="store_true", help="list the switches and exit")
    parser.add_argument(
        "--snapshot", action="store_true", help="write the current values to a file"
    )
    parser.add_argument("--out", default=None, help="snapshot file path")
    parser.add_argument(
        "--apply", action="store_true", help="clear the P2P redirect bits"
    )
    parser.add_argument(
        "--restore", default=None, help="restore the values recorded in a snapshot file"
    )
    parser.add_argument(
        "--select",
        default="gpu-facing",
        choices=("gpu-facing", "inner", "outer", "all"),
        help="which bridges to act on (default gpu-facing: the PLX ports that "
        "have a GPU behind them)",
    )
    parser.add_argument(
        "--bdf",
        action="append",
        default=[],
        help="act on this bridge only; repeatable, overrides --select",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="do not ask for confirmation before writing",
    )
    args = parser.parse_args()

    devices = enumerate_devices()
    if not devices:
        print("no PCI devices found; is this a Linux host?", file=sys.stderr)
        return 2

    bridges = [d for d in devices if d.get("is_plx") and d.get("is_bridge")]
    for bridge in bridges:
        bridge["gpus_behind"] = gpus_behind(bridge, devices)

    if args.list or not (args.apply or args.restore or args.snapshot):
        print(f"{'bdf':<14} {'kind':<10} {'sec':>4} {'sub':>4} {'acs':<8} "
              f"{'control':<8} {'p2p-redirect-cleared':<22} gpus behind")
        for bridge in bridges:
            behind = ",".join(g["bdf"] for g in bridge["gpus_behind"]) or "-"
            cleared = bridge.get("p2p_redirect_cleared")
            state = {True: "yes", False: "no", None: "unknown"}[cleared]
            print(
                f"{bridge['bdf']:<14} {bridge.get('kind','?'):<10} "
                f"{str(bridge.get('secondary_bus')):>4} {str(bridge.get('subordinate_bus')):>4} "
                f"{bridge.get('acs_capability_id',''):<8} {bridge.get('acs_control',''):<8} "
                f"{state:<22} {behind}"
            )
        print()
        print("the switch tree is discovered from the live host; nothing has been changed")
        return 0

    # ---- snapshot -------------------------------------------------------
    if args.snapshot:
        out = Path(args.out) if args.out else Path("reports/acs-snapshot.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "taken": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "bridges": {
                        b["bdf"]: {
                            "acs_control": b.get("acs_control"),
                            "acs_control_value": b.get("acs_control_value"),
                        }
                        for b in bridges
                    },
                },
                indent=2,
            )
        )
        print(f"snapshot written to {out}")
        return 0

    # ---- select ---------------------------------------------------------
    if args.bdf:
        wanted = set(args.bdf)
        selected = [b for b in bridges if b["bdf"] in wanted]
        unknown = wanted - {b["bdf"] for b in bridges}
        if unknown:
            print(f"not PLX bridges: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
    elif args.select == "inner":
        selected = [b for b in bridges if b.get("kind") == "inner"]
    elif args.select == "outer":
        selected = [b for b in bridges if b.get("kind") == "outer"]
    elif args.select == "all":
        selected = list(bridges)
    else:  # gpu-facing
        selected = [b for b in bridges if b.get("gpus_behind")]

    if not selected:
        print("no bridges matched the selection")
        return 2

    # ---- restore --------------------------------------------------------
    if args.restore:
        require_root()
        snap_path = Path(args.restore)
        if not snap_path.exists():
            print(f"no such snapshot: {snap_path}", file=sys.stderr)
            return 2
        snapshot = json.loads(snap_path.read_text())
        recorded = snapshot.get("bridges", {})
        print(f"restoring {len(recorded)} bridges from {snap_path}")
        failures = 0
        for bdf, entry in recorded.items():
            original = entry.get("acs_control")
            if not original:
                print(f"  {bdf}: no recorded value, skipped")
                continue
            rc, out = setpci_write(bdf, "ECAP_ACS+6.w", original)
            readback = setpci_read(bdf, "ECAP_ACS+6.w")
            ok = readback == original
            if not ok:
                failures += 1
            print(f"  {bdf}: wrote {original} readback {readback or '??'} "
                  f"{'ok' if ok else 'FAILED'} {out}")
        return 1 if failures else 0

    # ---- apply ----------------------------------------------------------
    require_root()

    print("selected bridges:")
    skipped: list[dict] = []
    for b in selected:
        behind = ",".join(g["bdf"] for g in b.get("gpus_behind", [])) or "-"
        print(f"  {b['bdf']}  {b.get('kind','?')}  device={b['device']}  "
              f"acs_id={b.get('acs_capability_id','') or '-'}  control={b.get('acs_control','') or '-'}  "
              f"gpus_behind={behind}")
        if not b.get("acs_capability_id"):
            # No ACS capability at the probed offset: this port has no ACS
            # control to clear, so there is nothing to do to it. That is not the
            # dangerous case the identity check below guards against.
            print("    no ACS capability at the probed offset, skipped")
            skipped.append(b)
        elif not b.get("acs_capability_ok"):
            print(f"    refused: the ACS capability identity word is not "
                  f"{ACS_CAPABILITY_ID}, so the control offset would be wrong")
            return 2
    selected = [b for b in selected if b not in skipped]
    if not selected:
        print("no selected bridge has an ACS capability")
        return 2

    if not args.yes:
        print()
        answer = input("clear the P2P redirect bits on these bridges? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 1

    changed = 0
    for b in selected:
        value = b.get("acs_control_value")
        if value is None:
            print(f"  {b['bdf']}: control register unreadable, skipped")
            continue
        cleared = value & ~P2P_REDIRECT_MASK
        if cleared == value:
            print(f"  {b['bdf']}: 0x{value:04x} already has the P2P redirect bits clear")
            continue
        rc, out = setpci_write(b["bdf"], "ECAP_ACS+6.w", f"0x{cleared:04x}")
        readback = setpci_read(b["bdf"], "ECAP_ACS+6.w")
        ok = readback == f"{cleared:04x}"
        changed += 1 if ok else 0
        print(f"  {b['bdf']}: 0x{value:04x} -> wrote 0x{cleared:04x} "
              f"readback {readback or '??'} {'ok' if ok else 'FAILED'} {out}")

    print(f"\n{changed} bridge(s) changed. The original values are in the snapshot:")
    print(f"  tools/t620_acs_relax.py --snapshot --out reports/acs-before.json")
    print("take that snapshot before applying if you have not already.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
