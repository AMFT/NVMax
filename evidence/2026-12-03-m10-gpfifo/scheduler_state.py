"""Decode GM107 polling diagnostics, or summarize the same registers in a stock trace."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

REGISTERS = (0x200, 0x2100, 0x2630, 0x2284, 0x22a4, 0x2390, 0x2394, 0x3080, 0x3084, 0x2640)
CHANNEL_STATUS = (0x800004, 0x800044)
ALL_REGISTERS = REGISTERS + CHANNEL_STATUS


def stock(path):
    counts = {reg: Counter() for reg in ALL_REGISTERS}
    with path.open() as stream:
        for line in stream:
            row = line.split()
            if len(row) < 6 or row[:2] != ["R", "4"]:
                continue
            offset = int(row[4], 16) - 0xfd000000  # BAR0 in this guest capture
            if offset in counts:
                counts[offset][row[5]] += 1
    return {hex(reg): dict(values) for reg, values in counts.items()}


def standalone(path):
    # Guest console lines can recur in the runner's final transcript.
    notes = re.compile(r"bringup note 4d53([0-9a-f]{4}) ([0-9a-f]{8})")
    polls = {}
    sample = None
    for text in path.read_text(errors="replace").splitlines():
        match = notes.search(text)
        if not match:
            continue
        tag, value = (int(part, 16) for part in match.groups())
        if tag == 0:
            sample = polls.setdefault(value, {})
            continue
        if sample is None:
            raise ValueError("register observation before sample identifier")
        failed = tag >= 0x20
        index = tag - (0x20 if failed else 0x10)
        if not 0 <= index < len(ALL_REGISTERS):
            raise ValueError(f"unknown note {tag:#x}")
        address = hex(ALL_REGISTERS[index])
        result = {"error": hex(value)} if failed else hex(value)
        if sample.setdefault(address, result) != result:
            raise ValueError(f"inconsistent observations at {address}")
    expected = ALL_REGISTERS if any(hex(CHANNEL_STATUS[0]) in row or hex(CHANNEL_STATUS[1]) in row for row in polls.values()) else REGISTERS
    if not polls or any(set(row) != {hex(r) for r in expected} for row in polls.values()):
        raise ValueError("missing scheduler observations")
    return polls


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--stock", action="store_true")
    args = parser.parse_args()
    print(json.dumps((stock if args.stock else standalone)(args.trace), indent=2))
