#!/usr/bin/env python3
"""Read the first-open inventory registers of one GPU through sysfs.

A read-only BAR0 mapping of the same offsets that nvidia_rs logs with
hardware_inventory=1. It works under any bound driver and writes nothing, so it
gives the original-driver view to compare with the replacement's log. Run with
sudo.
"""
import argparse
import json
import mmap
import os
from pathlib import Path
import re
import struct

# Keep in step with INVENTORY in src/nvidia/kernel/adapter_start.rs.
INVENTORY = ((0x000000, 2), (0x000a00, 1), (0x000100, 2), (0x000140, 2), (0x000200, 1),
             (0x001100, 1), (0x001140, 1), (0x009080, 1),
             (0x009400, 1), (0x009410, 1), (0x088000, 4), (0x002004, 1), (0x002390, 16),
             (0x022700, 64), (0x100ce0, 1), (0x10a100, 1), (0x10a240, 1), (0x087100, 1),
             (0x087240, 1), (0x409100, 1), (0x409240, 1), (0x41a100, 1), (0x41a240, 1))
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--pci", required=True)
parser.add_argument("--out", type=Path)
arguments = parser.parse_args()
if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", arguments.pci):
    parser.error("a lowercase domain:bus:device.function is required")
device = Path("/sys/bus/pci/devices") / arguments.pci
driver = (device / "driver").resolve().name if (device / "driver").exists() else None
values = {}
descriptor = os.open(device / "resource0", os.O_RDONLY | os.O_SYNC)
try:
    with mmap.mmap(descriptor, 0x1000000, mmap.MAP_SHARED, mmap.PROT_READ) as bar:
        for first, count in INVENTORY:
            for index in range(count):
                offset = first + 4 * index
                values[f"{offset:06x}"] = f"{struct.unpack_from('<I', bar, offset)[0]:08x}"
finally:
    os.close(descriptor)
report = {"pci": arguments.pci, "driver": driver, "kernel": os.uname().release,
          "power_state": (device / "power_state").read_text().strip(),
          "scope": "Read-only BAR0 snapshot through sysfs under the recorded driver.",
          "inventory": values}
text = json.dumps(report, indent=1) + "\n"
if arguments.out:
    arguments.out.write_text(text)
print(text, end="")
