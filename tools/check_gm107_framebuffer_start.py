"""Compare the measured M10 ROM's controller-enable prefix with a saved BAR0 trace."""
import argparse
import hashlib
import json
import struct
from pathlib import Path

ROM_SHA = "bbc4793cfe7bd9db59cb75ab79de21ab58a765fa577d22d5985fb892ca623aff"


def check(rom, trace, bar0):
    if hashlib.sha256(rom).hexdigest() != ROM_SHA or rom[0x9A34] != 0x6E:
        raise ValueError("unexpected board ROM or masked-write opcode")
    register, keep_mask, set_bits = struct.unpack_from("<III", rom, 0x9A35)
    expected = []
    pos = 0x9A41
    for _ in range(3):
        if rom[pos] != 0x7A:
            raise ValueError("unexpected clock write opcode")
        address, value = struct.unpack_from("<II", rom, pos + 1)
        expected.append(("W", address, value))
        pos += 9

    def events():
        for number, line in enumerate(trace, 1):
            fields = line.split()
            if fields[:2] in (["R", "4"], ["W", "4"]):
                yield number, (fields[0], int(fields[4], 16) - bar0, int(fields[5], 16))

    stream = events()
    for number, event in stream:
        if event == ("R", register, 0x12125):
            break
    else:
        raise ValueError("stock controller-enable entry state absent")
    writes = [("W", register, (event[2] & keep_mask) | set_bits), *expected]
    for operation in writes:
        actual = next(stream, None)
        if actual is None or actual[1] != operation:
            raise ValueError(f"stock write sequence diverges after trace line {number}")
    amounts = {}
    for n, (kind, address, value) in stream:
        if kind == "R" and address in (0x11020C, 0x11120C):
            if value != 4096:
                raise ValueError("unexpected stock memory partition size")
            amounts[hex(address)] = {"line": n, "MiB": value}
            if len(amounts) == 2:
                break
    if len(amounts) != 2:
        raise ValueError("missing post-setup partition size reads")
    return {"rom_sha256": ROM_SHA, "rom_offset": "0x9a34", "trace_entry": number,
            "prestate": hex(event[2]), "keep_mask": hex(keep_mask),
            "set_bits": hex(set_bits), "stock_result": hex(writes[0][2]),
            "following_clock_writes_confirmed": len(expected), "stock_partitions": amounts,
            "scope": "Offline prefix and downstream observations. Training and intervening setup are outside this check."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("rom", "trace", "resources"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    base = int(args.resources.read_text().split()[0], 16)
    with args.trace.open() as stream:
        print(json.dumps(check(args.rom.read_bytes(), stream, base), indent=2))
