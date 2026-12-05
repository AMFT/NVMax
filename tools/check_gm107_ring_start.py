#!/usr/bin/env python3
"""Check the selected M10 ROM's ring setup against a private stock trace offline."""
import argparse
import hashlib
import json
import struct
from pathlib import Path

ROM_SHA = "bbc4793cfe7bd9db59cb75ab79de21ab58a765fa577d22d5985fb892ca623aff"


def decode(rom):
    if hashlib.sha256(rom).hexdigest() != ROM_SHA:
        raise ValueError("ROM digest differs from the measured M10")
    if rom[0x9791:0x9798] != bytes.fromhex("7537385bfc9a72"):
        raise ValueError("conditional call to the ring subroutine changed")
    condition_table = struct.unpack_from("<H", rom, 0x298)[0]

    def condition(index):
        return struct.unpack_from("<III", rom, condition_table + index * 12)

    guard, guard_mask, expected = condition(0x37)
    operations = []
    address = 0x9AFC
    while rom[address] != 0x71:
        opcode = rom[address]
        if opcode == 0x7A:
            register, value = struct.unpack_from("<II", rom, address + 1)
            operations.append(("W", register, value))
            address += 9
        elif rom[address:address + 4] == bytes.fromhex("560dff72"):
            register, mask, done = condition(0x0D)
            operations.append(("poll", register, mask, done))
            address += 4
        else:
            raise ValueError(f"unknown script operation at {address:#x}")
    return (guard, guard_mask, expected), operations


def compare(trace, base, guard, operations):
    # The conditional caller inverts condition 0x37 before SUB_DIRECT.
    first = operations[0]
    selected = []
    with trace.open() as stream:
        previous = None
        for line in stream:
            fields = line.split()
            if fields[:2] not in (["R", "4"], ["W", "4"]):
                continue
            entry = (fields[0], int(fields[4], 16) - base, int(fields[5], 16))
            if entry == first and previous and previous[:2] == ("R", guard[0]):
                if previous[2] & guard[1] == guard[2]:
                    raise ValueError("stock caller would skip the subroutine")
                selected = [entry]
                for expected in operations[1:]:
                    while True:
                        row = next(stream).split()
                        if row[:2] not in (["R", "4"], ["W", "4"]):
                            raise ValueError("unexpected trace record inside initialization")
                        actual = (row[0], int(row[4], 16) - base, int(row[5], 16))
                        if expected[0] != "poll":
                            if actual != expected:
                                raise ValueError(f"expected {expected}, saw {actual}")
                            break
                        if actual[:2] != ("R", expected[1]):
                            raise ValueError("unexpected operation while awaiting completion")
                        if actual[2] & expected[2] == expected[3]:
                            break
                    selected.append(actual)
                break
            previous = entry
    if not selected:
        raise ValueError("conditional ROM sequence absent from trace")
    return selected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("rom", "trace", "resources"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    base = int(args.resources.read_text().split()[0], 16)
    guard, operations = decode(args.rom.read_bytes())
    measured = compare(args.trace, base, guard, operations)
    print(json.dumps({"rom_sha256": ROM_SHA, "subroutine": "0x9afc",
                      "inverted_condition": guard, "matched_operations": measured}, indent=2))
