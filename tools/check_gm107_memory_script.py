"""Read-only comparison of the GM107 board memory script with captured MMIO."""

import argparse
import collections
import gzip
import hashlib
import json
import re
import struct
from pathlib import Path

BOARD = "bbc4793cfe7bd9db59cb75ab79de21ab58a765fa577d22d5985fb892ca623aff"


class Capture:
    def __init__(self, lines, base):
        self.lines = enumerate(lines, 1)
        self.base = base
        self.count = 0
        self.writes = []
        self.pc = 0
        self.pending = None

    def peek(self):
        if self.pending is None:
            self.pending = self.next()
        return self.pending

    def next(self):
        if self.pending is not None:
            event, self.pending = self.pending, None
            return event
        for line, text in self.lines:
            f = text.split()
            if f and f[0] in ("R", "W"):
                return line, f[0], int(f[1]), int(f[4], 16) - self.base, int(f[5], 16)
        raise ValueError("capture ended")

    def take(self, op, address, value=None):
        line, direction, width, offset, data = self.next()
        if (direction, width, offset) != (op, 4, address) or (
            value is not None and data != value
        ):
            raise ValueError(
                f"ROM {self.pc:#x}, capture line {line}: {direction}{width} {offset:#x} differs from expected {op}4 {address:#x} or its data"
            )
        if self.count == 0:
            self.first = line
        self.count += 1
        if op == "W":
            self.writes.append((address, data))
        self.last = line
        return data


def reference_match(reference, expected):
    # Compare consecutive writes to this function's BAR0. Other regions are separate.
    event = re.compile(
        r"vfio_region_write\s+\(0000:44:00\.0:region0\+(0x[0-9a-f]+), (0x[0-9a-f]+), (\d+)\)"
    )
    actual = []
    for line in reference:
        match = event.fullmatch(line.strip())
        if match:
            addr, value, width = match.groups()
            actual.append((int(addr, 16), int(value, 16), int(width)))
        elif "region0+" in line:
            raise ValueError("unexpected BAR0 event format or device")
    anchor = [(addr, data, 4) for addr, data in expected[:10]]
    starts = [
        i
        for i, write in enumerate(actual)
        if write == anchor[0] and actual[i : i + 10] == anchor
    ]
    if len(starts) != 1:
        raise ValueError("ambiguous reference sequence")
    start = starts[0]
    block = actual[start : start + len(expected)]
    if len(block) != len(expected):
        raise ValueError("incomplete reference block")
    changed = []
    for (ref_addr, ref_value, width), (addr, value) in zip(block, expected):
        if ref_addr != addr or width != 4:
            raise ValueError("reference address or access width differs")
        if ref_value != value:
            changed.append(hex(addr))
    return {
        "ordered_writes": len(block),
        "identical_values": len(block) - len(changed),
        "different_value_registers": changed,
    }


def verify(rom, trace, base, reference=None, stage="memory", program=None):
    if hashlib.sha256(rom).hexdigest() != BOARD:
        raise ValueError("unexpected board ROM")

    def word(p):
        return struct.unpack_from("<H", rom, p)[0]

    def dword(p):
        return struct.unpack_from("<I", rom, p)[0]

    condition_table = word(0x292 + 6)
    groups = rom[0x2B0]
    io = Capture(trace, base)
    # Each entry uses the last write before the corresponding firmware routine.
    stages = {
        "clock": (0x9360, 0x9AFB, ("W", 4, 0xE9F8, 3), set()),
        "post-memory": (0xDF31, 0xE3C1, ("W", 4, 0x11E830, 0x271011), set()),
        "memory": (0x9B37, 0xD8B1, ("W", 4, 0x12009C, 0x8F), {(7, 7)}),
    }
    entry, expected_end, previous_write, expected_straps = stages[stage]
    while True:
        if io.next()[1:] != previous_write:
            continue
        # An earlier memory-training loop also issues this write. Only the
        # final iteration is followed by the next routine's strap condition.
        if stage != "post-memory" or io.peek()[1:4] == ("R", 4, 0x1590):
            break
    op_counts = collections.Counter()
    poll_reads = collections.Counter()
    selected = set()
    delays = []

    # Compile only parsed ROM operations. The trace selects a branch; each such
    # decision becomes a live assertion. No captured write is used as an operand.
    def emit(pc, op, *args):
        if program is not None:
            program.extend(struct.pack("<8I", pc, op, *args, *([0] * (6 - len(args)))))

    def run(pc, depth=0):
        if depth > 3:
            raise ValueError("unexpected recursion")
        active = True
        repeats = []
        for _ in range(2000):
            io.pc = pc
            op = rom[pc]
            op_counts[op] += 1
            p = pc + 1
            if op == 0x71:
                if repeats:
                    raise ValueError("unterminated loop")
                return pc
            if op in (0x8C, 0x8D):
                pass
            elif op == 0x72:
                active = True
            elif op == 0x38:
                active = not active
            elif op == 0x33:
                repeats.append((p + 1, rom[p]))
                p += 1
            elif op == 0x36:
                body, left = repeats.pop()
                if left > 1:
                    repeats.append((body, left - 1))
                    p = body
            elif op == 0x5B:
                if active:
                    run(word(p), depth + 1)
                p += 2
            elif op in (0x75, 0x56):
                index = rom[p]
                was_active = active
                if active or op == 0x56:
                    reg, mask, wanted = struct.unpack_from(
                        "<III", rom, condition_table + index * 12
                    )
                    for _ in range(1000 if op == 0x56 else 1):
                        active = io.take("R", reg) & mask == wanted
                        poll_reads[pc] += 1
                        if active:
                            break
                    emit(pc, 8 if op == 0x56 else (6 if active else 7), reg, mask, wanted)
                    if op == 0x56 and not active:
                        raise ValueError(f"poll unverified at {pc:#x}")
                active = was_active and active
                p += 2 if op == 0x56 else 1
            elif op == 0x74:
                if active:
                    emit(pc, 9, word(p))
                    samples = []
                    while io.peek()[1:4] == ("R", 4, 0x9410):
                        high = io.take("R", 0x9410)
                        low = io.take("R", 0x9400)
                        io.take("R", 0x9410, high)
                        stamp = (high << 32) | low
                        if samples and stamp < samples[-1]:
                            raise ValueError("timer went backwards")
                        samples.append(stamp)
                        if len(samples) > 2048:
                            raise ValueError("timer read limit")
                    if not samples:
                        while io.peek()[1:4] == ("R", 4, 0x9400):
                            samples.append(io.take("R", 0x9400))
                            if len(samples) > 2048:
                                raise ValueError("timer read limit")
                    if word(p) and len(samples) < 2:
                        raise ValueError(f"timer evidence missing at {pc:#x}")
                    delays.append((pc, word(p), len(samples)))
                p += 2
            elif op == 0x5F:
                src, shift, mask, xor, dst, keep = struct.unpack_from("<IBIIII", rom, p)
                if active:
                    emit(pc, 5, src, shift, mask, xor, dst, keep)
                    v = io.take("R", src)
                    v = v >> shift if shift < 128 else v << (256 - shift)
                    io.take("W", dst, io.take("R", dst) & keep | ((v & mask) ^ xor))
                p += 21
            elif op in (0x7A, 0x6E, 0x97):
                reg, value = struct.unpack_from("<II", rom, p)
                if op == 0x7A:
                    if active:
                        emit(pc, 1, reg, value)
                        io.take("W", reg, value)
                    p += 8
                else:
                    add = dword(p + 8)
                    if active:
                        emit(pc, 2 if op == 0x6E else 3, reg, value, add)
                        old = io.take("R", reg) if op != 0x6E or value else 0
                        put = add if op == 0x6E else ((old + add) & ~value & 0xFFFFFFFF)
                        preserve = io.take("R", reg) if op == 0x97 else old
                        io.take("W", reg, (preserve & value) | put)
                    p += 12
            elif op == 0x90:
                if active:
                    # These four clock writes have an extra source readback in
                    # the original trace. The second read supplies the copy value.
                    if stage == "post-memory" and pc in (0xe369, 0xe37f, 0xe395, 0xe3ab):
                        emit(pc, 10, dword(p))
                        io.take("R", dword(p))
                    emit(pc, 4, dword(p), dword(p + 4))
                    io.take("W", dword(p + 4), io.take("R", dword(p)))
                p += 8
            elif op == 0xA9:
                if active:
                    excluded = rom[p + 1 : p + 1 + rom[p]]
                    table = 0x4DDD
                    version, header, count, stride = rom[table : table + 4]
                    if (version, stride) != (0x41, 5):
                        raise ValueError("GPIO table format")
                    for i in range(count):
                        entry = table + header + i * stride
                        raw, func, _, _, logic = rom[entry : entry + 5]
                        if func == 255 or func in excluded:
                            continue
                        addr = 0xD610 + 4 * (raw & 63)
                        state = (logic >> (6 if raw & 0x80 else 4)) & 3
                        emit(pc, 2, addr, 0xFFFFCFFF, ((state ^ 2) & 3) << 12)
                        emit(pc, 1, 0xD604, 1)
                        emit(pc, 8, 0xD604, 0xFFFFFFFF, 0)
                        io.take(
                            "W",
                            addr,
                            (io.take("R", addr) & ~0x3000) | (((state ^ 2) & 3) << 12),
                        )
                        io.take("W", 0xD604, 1)
                        io.take("R", 0xD604, 0)
                p += 1 + rom[p]
            elif op == 0x8E:
                if active:
                    raise ValueError("unsupported complete GPIO reset")
            elif op == 0x91:
                reg, count = struct.unpack_from("<IB", rom, p)
                p += 5
                for _ in range(count):
                    if active:
                        emit(pc, 1, reg, dword(p))
                        io.take("W", reg, dword(p))
                    p += 4
            elif op == 0x58:
                reg, count = struct.unpack_from("<IB", rom, p)
                p += 5
                for i in range(count):
                    if active:
                        emit(pc, 1, reg + 4 * i, dword(p))
                        io.take("W", reg + 4 * i, dword(p))
                    p += 4
            elif op == 0x8F:
                reg, step, count = struct.unpack_from("<IBB", rom, p)
                p += 6
                if active:
                    if not selected:
                        emit(pc, 6, 0x2243C, 0xFFFFFFFF, 2)
                        emit(pc, 6, 0x21c14, 0xFFFFFFFF, 0)
                        io.take("R", 0x2243C, 2)
                        io.take("R", 0x21C14, 0)
                    # Stock reads the physical strap for each executed table instruction.
                    strap = (io.take("R", 0x101000) >> 2) & 15
                    emit(pc, 6, 0x101000, 0x3C, strap << 2)
                    slot = rom[word(0x2B1) + strap]
                    if slot >= groups:
                        raise ValueError("invalid table column")
                    selected.add((strap, slot))
                    for i in range(count):
                        emit(pc, 1, reg + step * i, dword(p + 4 * (i * groups + slot)))
                        io.take("W", reg + step * i, dword(p + 4 * (i * groups + slot)))
                p += groups * count * 4
            else:
                raise ValueError(f"unknown opcode {op:#x} at {pc:#x}")
            pc = p
        raise ValueError("instruction budget exceeded")

    end = run(entry)
    if end != expected_end or selected != expected_straps:
        raise ValueError("different ROM path or physical memory strap")
    result = {
        "start": hex(entry),
        "end": hex(end),
        "contiguous_events": io.count,
        "last_line": io.last,
        "instructions": sum(op_counts.values()),
        "strap_and_column": sorted(selected),
        "first_line": io.first,
        "polls": {hex(k): v for k, v in poll_reads.items()},
        "requested_delays": len(delays),
        "timer_samples": sum(d[2] for d in delays),
        "scope": "Archived stock MMIO only. Delay durations are not measured by this comparison.",
    }

    if reference is not None:
        result["nouveau_reference"] = reference_match(reference, io.writes)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("rom", "trace", "resources"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument(
        "--nouveau-trace", type=Path, help="compressed one-chip QEMU VFIO write trace"
    )
    parser.add_argument("--stage", choices=("clock", "memory", "post-memory"), default="memory")
    a = parser.parse_args()
    resources = a.resources.read_text().splitlines()[0].split()
    base, end = (int(n, 16) for n in resources[:2])
    if end + 1 - base != 0x1000000:
        raise ValueError("unexpected BAR0 size")
    with a.trace.open() as stream:
        if a.nouveau_trace:
            with gzip.open(a.nouveau_trace, "rt") as reference:
                result = verify(a.rom.read_bytes(), stream, base, reference, a.stage)
        else:
            result = verify(a.rom.read_bytes(), stream, base, stage=a.stage)
        print(json.dumps(result, indent=2))
