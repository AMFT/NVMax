#!/usr/bin/env python3
"""Check the M10 board-ROM controller-enable script segment against the stock capture.

Both inputs are private: the board ROM image and the BAR0 capture stay outside
the repository. The ROM is decoded in memory and only counts, register
offsets, match flags and the first mismatching trace line are emitted. No ROM
operand value is printed or written.

Evidence classes:

  [T] the stock capture's MMIO events (private input).
  [D] the board ROM's decoded script segment (private input, decoded here).

The script segment is the byte-code region of the board ROM that begins at
`SEGMENT_OFFSET`. It is decoded as a segment, not as a routine: the terminator
byte ends the decoded region and does not establish an entry point, an
executor, or what follows it in the capture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
from dataclasses import dataclass
from pathlib import Path

# The measured M10 board ROM. The digest pins the image the segment was
# decoded from; a different image is refused rather than silently analysed.
ROM_SHA256 = "bbc4793cfe7bd9db59cb75ab79de21ab58a765fa577d22d5985fb892ca623aff"

# Offset of the first byte of the decoded segment inside the board ROM.
SEGMENT_OFFSET = 0x9A34

# Board-ROM script opcodes.
OP_MASKED_WRITE = 0x6E  # masked write: register, keep mask, set bits
OP_WRITE = 0x7A  # plain write: register, value
OP_COPY = 0x90  # read one register, write that value to another
OP_WRITE_SEQUENCE = 0x91  # write a counted list of values to one register
OP_END = 0x71  # end of the decoded segment

# Every event of the segment is a 32-bit access.
EXPECTED_WIDTH = 4

# The framebuffer partition size registers the stock driver reads once each
# after the setup, and the capacity this board reported for them.
PARTITION_SIZE_REGISTERS = (0x11020C, 0x11120C)
RECORDED_PARTITION_MIB = 0x1000

# The controller-enable register the segment's first command reads, and the
# power value the stock capture holds in it before the segment runs.
CONTROLLER_ENABLE_REGISTER = 0x200
STOCK_PRESTATE = 0x12125

# The read-then-write pairs the stock capture shows inside the segment: a
# read of the source register immediately followed by a write of that read
# value to the destination register. They are recorded here as they were
# observed, so that the self-test does not derive them from the decoder it
# is testing.
OBSERVED_COPIES = ((0x120074, 0x17E27C), (0x120074, 0x100800))


@dataclass(frozen=True)
class Command:
    """One decoded board-ROM command.

    `operand` is private: it is compared in memory and never emitted.
    """

    kind: str
    offset: int
    register: int
    operand: tuple


@dataclass(frozen=True)
class Event:
    """One expected MMIO event of the decoded segment."""

    direction: str
    offset: int
    value: object


@dataclass(frozen=True)
class Actual:
    """One MMIO event of the capture."""

    line: int
    direction: str
    width: int
    offset: int
    value: int


def _u32(image: bytes, offset: int) -> int:
    return struct.unpack_from("<I", image, offset)[0]


def decode_segment(image: bytes, start: int = SEGMENT_OFFSET) -> list[Command]:
    """Decode the script segment that begins at `start`.

    Returns the executable commands and the terminating command. Raises
    `ValueError` on an opcode the segment format does not define.
    """
    commands: list[Command] = []
    cursor = start
    while True:
        start_of_command = cursor
        opcode = image[cursor]
        if opcode == OP_END:
            commands.append(Command("end", start_of_command, 0, ()))
            return commands
        if opcode == OP_MASKED_WRITE:
            register = _u32(image, cursor + 1)
            operand = (_u32(image, cursor + 5), _u32(image, cursor + 9))
            cursor += 13
        elif opcode == OP_WRITE:
            register = _u32(image, cursor + 1)
            operand = (_u32(image, cursor + 5),)
            cursor += 9
        elif opcode == OP_COPY:
            register = _u32(image, cursor + 1)
            operand = (_u32(image, cursor + 5),)
            cursor += 9
        elif opcode == OP_WRITE_SEQUENCE:
            register = _u32(image, cursor + 1)
            count = image[cursor + 5]
            operand = tuple(_u32(image, cursor + 6 + 4 * i) for i in range(count))
            cursor += 6 + 4 * count
        else:
            raise ValueError(f"unknown script opcode {opcode:#x} at {cursor:#x}")
        kind = {
            OP_MASKED_WRITE: "masked-write",
            OP_WRITE: "write",
            OP_COPY: "copy",
            OP_WRITE_SEQUENCE: "write-sequence",
        }[opcode]
        commands.append(Command(kind, start_of_command, register, operand))


def expand(commands: list[Command]) -> list[Event]:
    """Expand the commands into the MMIO events they produce.

    A masked write reads the register and writes the masked value. A copy
    reads the register named first and writes that value to the register named
    second. The values a command reads are the ones the capture supplies, so
    the expansion keeps them symbolic and the comparison resolves them
    against the capture.
    """
    events: list[Event] = []
    for command in commands:
        if command.kind == "end":
            continue
        if command.kind == "masked-write":
            keep, set_bits = command.operand
            events.append(Event("R", command.register, None))
            events.append(Event("W", command.register, ("masked", keep, set_bits)))
        elif command.kind == "write":
            events.append(Event("W", command.register, command.operand[0]))
        elif command.kind == "copy":
            source = command.register
            destination = command.operand[0]
            events.append(Event("R", source, None))
            events.append(Event("W", destination, ("copied", source)))
        elif command.kind == "write-sequence":
            for value in command.operand:
                events.append(Event("W", command.register, value))
        else:  # pragma: no cover - the decoder rejects other kinds
            raise ValueError(f"unknown command kind {command.kind}")
    return events


def expected_value(event: Event, registers: dict[int, int]) -> int | None:
    """Resolve an expected value against the register state the capture gives.

    `None` means the event is a read: its value is whatever the capture
    returns, and it becomes the current state of that register.
    """
    value = event.value
    if value is None:
        return None
    if isinstance(value, tuple):
        if value[0] == "masked":
            _, keep, set_bits = value
            return (registers.get(event.offset, 0) & keep) | set_bits
        if value[0] == "copied":
            _, source = value
            return registers.get(source, 0)
    return int(value)


def read_capture(path: Path, bar0_base: int, bar0_end: int) -> list[Actual]:
    """Read every MMIO event of the capture, in file order.

    Events outside BAR0 are kept and marked by their offset so that an event
    interleaved into the segment's window is visible instead of filtered
    away.
    """
    events: list[Actual] = []
    with path.open(errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            fields = line.split()
            if len(fields) < 7 or fields[0] not in ("R", "W"):
                continue
            address = int(fields[4], 16)
            if bar0_base <= address <= bar0_end:
                offset = address - bar0_base
            else:
                # Outside BAR0: keep the event, with an offset that no BAR0
                # register can have.
                offset = -1
            events.append(
                Actual(
                    line=number,
                    direction=fields[0],
                    width=int(fields[1]),
                    offset=offset,
                    value=int(fields[5], 16),
                )
            )
    return events


def compare(expected: list[Event], actual: list[Actual]) -> dict:
    """Compare the expanded segment against consecutive capture events.

    Every event is compared; nothing is filtered out. The events must sit on
    consecutive capture lines, each must be a 32-bit access, and each must
    hit the expected BAR0 register. The result carries the counts and the
    first mismatch, never a register value.
    """
    registers: dict[int, int] = {}
    mismatches: list[dict] = []
    compared = 0
    first_line = actual[0].line if actual else None
    for index, event in enumerate(expected):
        if index >= len(actual):
            mismatches.append(
                {"index": index, "reason": "capture ended", "offset": event.offset}
            )
            break
        seen = actual[index]
        compared += 1
        if seen.line != first_line + index:
            mismatches.append(
                {
                    "index": index,
                    "line": seen.line,
                    "reason": "the segment's events are not on consecutive lines",
                    "expected_line": first_line + index,
                }
            )
            break
        if seen.width != EXPECTED_WIDTH:
            mismatches.append(
                {
                    "index": index,
                    "line": seen.line,
                    "reason": "access width",
                    "offset": seen.offset,
                }
            )
            break
        if seen.direction != event.direction or seen.offset != event.offset:
            mismatches.append(
                {
                    "index": index,
                    "line": seen.line,
                    "reason": "direction or offset",
                    "expected_direction": event.direction,
                    "expected_offset": event.offset,
                    "actual_direction": seen.direction,
                    "actual_offset": seen.offset,
                }
            )
            break
        if event.direction == "R":
            registers[event.offset] = seen.value
            continue
        want = expected_value(event, registers)
        if want is not None and seen.value != want:
            mismatches.append(
                {
                    "index": index,
                    "line": seen.line,
                    "reason": "value",
                    "offset": event.offset,
                }
            )
            break
        registers[event.offset] = seen.value
    return {
        "events_compared": compared,
        "events_expected": len(expected),
        "matched": compared - len(mismatches),
        "mismatched": len(mismatches),
        "first_mismatch": mismatches[0] if mismatches else None,
    }


def find_segment_start(events: list[Event], actual: list[Actual]) -> int:
    """Find where the capture runs the segment.

    The segment's first command reads the controller-enable register, and the
    stock capture holds the recorded power value there. The search is for
    that read; the comparison that follows is on consecutive events.
    """
    first = events[0]
    for index, seen in enumerate(actual):
        if (
            seen.direction == first.direction
            and seen.offset == first.offset
            and seen.width == EXPECTED_WIDTH
            and seen.value == STOCK_PRESTATE
        ):
            return index
    raise ValueError("the capture does not read the recorded controller-enable prestate")


def partition_observations(actual: list[Actual], after_line: int) -> dict:
    """Observe the partition size reads that follow the setup.

    Only the register offset, the trace line and whether the read matched the
    recorded board capacity are reported.
    """
    observations = {}
    for seen in actual:
        if seen.line <= after_line:
            continue
        if seen.direction != "R" or seen.width != EXPECTED_WIDTH:
            continue
        if seen.offset not in PARTITION_SIZE_REGISTERS:
            continue
        observations[f"0x{seen.offset:06x}"] = {
            "line": seen.line,
            "matches_recorded_capacity": seen.value == RECORDED_PARTITION_MIB,
        }
        if len(observations) == len(PARTITION_SIZE_REGISTERS):
            break
    return observations


def check(rom: bytes, trace: Path, bar0_base: int, bar0_end: int) -> dict:
    """Run the whole comparison and return the report."""
    digest = hashlib.sha256(rom).hexdigest()
    if digest != ROM_SHA256:
        raise ValueError("the board ROM digest differs from the measured M10")
    commands = decode_segment(rom)
    executable = [command for command in commands if command.kind != "end"]
    terminators = [command for command in commands if command.kind == "end"]
    events = expand(commands)
    actual = read_capture(trace, bar0_base, bar0_end)
    start = find_segment_start(events, actual)
    window = actual[start : start + len(events)]
    outcome = compare(events, window)
    segment_end_line = window[-1].line if window else None
    observations = partition_observations(actual, segment_end_line or 0)
    capacity_complete = len(observations) == len(PARTITION_SIZE_REGISTERS) and all(
        entry["matches_recorded_capacity"] for entry in observations.values()
    )
    return {
        "rom_sha256": digest,
        "segment": {
            "offset": f"0x{SEGMENT_OFFSET:04x}",
            "end": f"0x{terminators[0].offset:04x}" if terminators else None,
            "executable_commands": len(executable),
            "terminators": len(terminators),
            "mmio_events": len(events),
        },
        "capture": {
            "path": str(trace),
            "mmio_events": len(actual),
            "segment_first_line": window[0].line if window else None,
            "segment_last_line": segment_end_line,
        },
        "comparison": outcome,
        "commands": [
            {
                "kind": command.kind,
                "register": f"0x{command.register:06x}",
                "offset": f"0x{command.offset:04x}",
            }
            for command in executable
        ],
        "partition_capacity": {
            "registers": [f"0x{reg:06x}" for reg in PARTITION_SIZE_REGISTERS],
            "recorded_capacity_mib": RECORDED_PARTITION_MIB,
            "observations": observations,
            "complete_and_matching": capacity_complete,
        },
        "scope": (
            "The decoded segment is compared against the capture's consecutive "
            "events, with the access width and the line numbers checked. "
            "Register values are compared in memory and are not emitted. The "
            "segment is a decoded script region: the terminator does not "
            "establish an entry point, an executor, or what follows it in the "
            "capture. A matching partition capacity is an observation about "
            "the capture, not a statement that the memory is trained for "
            "allocation."
        ),
    }


def _synthetic(rom: bytes) -> tuple[list[Event], list[Actual]]:
    """Build a synthetic segment execution for the self-test."""
    commands = decode_segment(rom)
    events = expand(commands)
    registers: dict[int, int] = {}
    actual: list[Actual] = []
    for index, event in enumerate(events):
        if event.direction == "R":
            value = STOCK_PRESTATE if event.offset == CONTROLLER_ENABLE_REGISTER else 0x2
            registers[event.offset] = value
        else:
            want = expected_value(event, registers)
            value = want if want is not None else 0
            registers[event.offset] = value
        actual.append(Actual(index + 1, event.direction, EXPECTED_WIDTH, event.offset, value))
    return events, actual


def self_test(rom: bytes) -> None:
    """Prove the comparison rejects a segment that does not match."""
    events, actual = _synthetic(rom)
    if compare(events, actual)["mismatched"] != 0:
        raise AssertionError("the synthetic segment does not match itself")
    if compare(events, actual)["events_compared"] != len(events):
        raise AssertionError("the synthetic comparison did not compare every event")

    def replaced(index, **changes) -> list[Actual]:
        broken = list(actual)
        fields = {
            "line": broken[index].line,
            "direction": broken[index].direction,
            "width": broken[index].width,
            "offset": broken[index].offset,
            "value": broken[index].value,
        }
        fields.update(changes)
        broken[index] = Actual(**fields)
        return broken

    # A register offset that is wrong by one word.
    if compare(events, replaced(3, offset=actual[3].offset + 4))["mismatched"] == 0:
        raise AssertionError("a wrong register offset was accepted")

    # An access that is not 32 bits wide.
    if compare(events, replaced(2, width=8))["mismatched"] == 0:
        raise AssertionError("a wrong access width was accepted")

    # A write that carries the wrong value.
    writes = [index for index, event in enumerate(events) if event.direction == "W"]
    target = writes[0]
    if compare(events, replaced(target, value=actual[target].value ^ 1))["mismatched"] == 0:
        raise AssertionError("a wrong write value was accepted")

    # A dropped event must not shift the rest of the comparison.
    broken = list(actual)
    del broken[2]
    if compare(events, broken)["mismatched"] == 0:
        raise AssertionError("a dropped event was accepted")

    # An event interleaved from another BAR must not be filtered away.
    broken = list(actual)
    broken.insert(3, Actual(broken[3].line, "W", EXPECTED_WIDTH, -1, 0))
    if compare(events, broken)["mismatched"] == 0:
        raise AssertionError("an interleaved event was accepted")

    # A read that answers a different value changes the masked write.
    if compare(events, replaced(0, value=STOCK_PRESTATE ^ 0x10))["mismatched"] == 0:
        raise AssertionError("a changed prestate was accepted")

    # The copy command reads the first register and writes the second.
    #
    # The pairs below are written from the stock capture, not from `expand()`:
    # the capture shows a read of the source register immediately followed by a
    # write of that read value to the destination. Asserting them here means a
    # decoder that reversed both operands would fail rather than agree with
    # itself.
    for source, destination in OBSERVED_COPIES:
        pairs = [
            (index, event)
            for index, event in enumerate(events)
            if event.direction == "R" and event.offset == source
        ]
        matching = [
            (index, event)
            for index, event in pairs
            if index + 1 < len(events)
            and events[index + 1].direction == "W"
            and events[index + 1].offset == destination
        ]
        if not matching:
            raise AssertionError("the segment does not read and write the observed pair")
        index, _ = matching[0]
        value = events[index + 1].value
        if value != ("copied", source):
            raise AssertionError("the copy command does not write the value it read")
        # A copy whose write does not carry the value it read is refused.
        if compare(events, replaced(index + 1, value=actual[index + 1].value ^ 1))[
            "mismatched"
        ] == 0:
            raise AssertionError("a copy that did not write the value it read was accepted")

    print("self-test passed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rom", type=Path, help="the measured M10 board ROM")
    parser.add_argument("--trace", type=Path, help="the stock BAR0 capture")
    parser.add_argument(
        "--resources",
        type=Path,
        help="the guest PCI resource list, whose first line is BAR0",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("reports/maxwell-memory-controller-startup.json"),
        help="where the report is written",
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        if args.rom is None:
            raise SystemExit("--self-test needs --rom")
        self_test(args.rom.read_bytes())
        return 0

    if args.rom is None or args.trace is None or args.resources is None:
        raise SystemExit("--rom, --trace and --resources are required")
    fields = args.resources.read_text().split()
    base = int(fields[0], 16)
    end = int(fields[1], 16)
    report = check(args.rom.read_bytes(), args.trace, base, end)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["comparison"], indent=2))
    passed = (
        report["comparison"]["mismatched"] == 0
        and report["partition_capacity"]["complete_and_matching"]
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
