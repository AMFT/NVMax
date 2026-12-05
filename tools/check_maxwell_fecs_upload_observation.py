#!/usr/bin/env python3
"""Check the observed GM107 Falcon upload against the catalog and the model.

The T620's own stock 580.178.04 module was traced with Linux mmiotrace inside
a disposable one-chip guest while a CUDA client created and destroyed a
context.  This tool re-checks, from that capture:

  * the **ordered** register sequence of each engine: the data region to the
    DMEM, the code region to the IMEM with its 64-word tag cadence, the
    zero-fill, the pre-start and the CPU start -- compared write by write,
    not by counts;
  * that the bytes written to the DMEM and the IMEM are the catalog's own
    region bytes, and that the rest of the IMEM is zero;
  * the boundary between the two engines: the GPCCS is started before the
    FECS's capacity register is read.

A tag written one word late, a pre-start before the last IMEM word, or an
engine started in the wrong order is a failure, even when every count, every
prefix and every tag *value* still matches.

Nothing here touches hardware.  The module is proprietary NVIDIA firmware and
stays outside this repository; the trace holds the firmware bytes and is
passed in privately.  Neither is copied into the repository, and nothing but
lengths, digests, match flags and allowlisted control values is printed or
written.  A failing payload word is reported by its position only.

Usage:
  python3 tools/check_maxwell_fecs_upload_observation.py \
      --module <path-to>/nvidia.ko --trace <path-to>/stock-guest-mmio.trace

The tool exits non-zero when a check fails, and `--self-test` proves that the
sequence comparison rejects a displaced tag.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

# The Falcon windows of a GM107, as the capture shows them.
FECS_BASE = 0x409000
GPCCS_BASE = 0x41A000
# The capacity registers are BAR0 offsets, and they are not both inside their
# own engine's window: the GPCCS's is in a different window altogether.
FECS_CAPACITY_REGISTER = 0x409620
GPCCS_CAPACITY_REGISTER = 0x502620
# The values this capture recorded at those registers.  They check the
# capture against the disassembly; they are **not** a production readiness
# test, and a different chip may report different capacities.
FECS_CAPACITY_VALUE = 0x1060
GPCCS_CAPACITY_VALUE = 0xC38
REG_CPUCTL = 0x100
REG_PRESTART_ZERO = 0x10C
REG_PRESTART_MASK = 0x840
REG_IMEMC = 0x180
REG_IMEMD = 0x184
REG_IMEMT = 0x188
REG_DMEMC = 0x1C0
REG_DMEMD = 0x1C4
# The registers whose values are control events, not payload.
CONTROL_REGISTERS = (
    REG_CPUCTL,
    REG_PRESTART_ZERO,
    REG_PRESTART_MASK,
    REG_IMEMC,
    REG_IMEMT,
    REG_DMEMC,
)
# The registers the upload itself writes.  The engine's window holds other
# registers too — clock, status and host-interface registers that the boot
# path touches at other times — so the upload is bounded by its own first and
# last register, not by the window.
#
# The stream registers carry the image; they must not be written outside the
# handoff interval.  The start registers may be written again later: this
# capture shows the FECS's mask register written a second and a third time
# with other values.  What those later writes are for is not established
# here, so they are context and not a failure.
STREAM_REGISTERS = (
    REG_DMEMC,
    REG_DMEMD,
    REG_IMEMC,
    REG_IMEMD,
    REG_IMEMT,
)
START_REGISTERS = (
    REG_PRESTART_ZERO,
    REG_PRESTART_MASK,
    REG_CPUCTL,
)
UPLOAD_REGISTERS = STREAM_REGISTERS + START_REGISTERS
# The size of an engine's register window.
WINDOW = 0x1000

# The catalog region id of each Falcon region.
FALCON = {1: "fecs_inst", 0: "fecs_data", 3: "gpccs_inst", 2: "gpccs_data"}

TAG_WORDS = 64
ZERO_FILL_MARGIN = 512
MEMC_AINCW = 0x01000000
PRESTART_MASK_VALUE = 0xFFFFFFFF
CPUCTL_START = 2


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_catalog(module: Path) -> dict:
    """The GR netlist catalog's four regions, decoded from the pinned module."""
    os.environ["NVDRIVER_ORIGINAL_BINARY"] = str(module)
    os.environ["NVDRIVER_ORIGINAL_DIGEST"] = hashlib.sha256(module.read_bytes()).hexdigest()
    from rmapi_binary_emulator import Emulator  # noqa: E402

    emulator = Emulator()
    emulator.reset()
    obj = emulator.allocate(0x10000)
    runtime = emulator.allocate(0x1000)
    chip_object = emulator.allocate(0x1000)
    emulator.cpu.mem_write(runtime + 0x10, struct.pack("<H", 3))
    emulator.cpu.mem_write(chip_object + 0x10, struct.pack("<H", 0x18))
    emulator.call("_nv005883rm", obj, runtime, chip_object)
    accessor = emulator.entry_names.get(emulator.q(obj + 0x12A0))
    descriptor = emulator.call(accessor, obj)

    size, stored = struct.unpack("<II", emulator.read(descriptor, 8))
    storage = struct.unpack("<Q", emulator.read(descriptor + 8, 8))[0]
    import zlib

    decoded = zlib.decompressobj(-15).decompress(emulator.read(storage, stored), size + 1)
    assert len(decoded) == size
    _word0, count = struct.unpack_from("<II", decoded, 0)
    regions = {}
    for index in range(count):
        kind, length, start = struct.unpack_from("<III", decoded, 8 + index * 12)
        if kind in FALCON:
            regions[FALCON[kind]] = decoded[start:start + length]
    return regions


def read_trace(trace: Path, bar0: int):
    """The accesses of the capture, in order.

    The file order is the capture's own order.  The timestamps are sorted
    with a **stable** sort, so events that share a timestamp keep their file
    order: a firmware word written between two others in the stream must not
    be reordered by the sort.
    """
    events = []
    monotonic = True
    previous = None
    with trace.open() as stream:
        for line in stream:
            if not line or line[0] not in "RW":
                continue
            parts = line.split()
            if len(parts) < 6:
                continue
            timestamp = float(parts[2])
            if previous is not None and timestamp < previous:
                monotonic = False
            previous = timestamp
            offset = int(parts[4], 16) - bar0
            events.append((timestamp, parts[0], offset, int(parts[5], 16)))
    events.sort(key=lambda event: event[0])
    return events, monotonic


def truncating_words(region: bytes):
    """The region's words, as the original transfers them: whole words only.

    The truncation is **disassembly-derived**: the original computes its word
    count with a right shift, so a region whose length is not a multiple of
    four loses its last bytes.  The capture cannot confirm or refute it for
    the GM107, because the catalog's final byte is zero.
    """
    count = len(region) // 4
    for index in range(count):
        start = index * 4
        yield int.from_bytes(region[start:start + 4], "little")


def expected_sequence(code: bytes, data: bytes, prestart_mask: bool):
    """The original's own write sequence for one engine.

    Returned as ``(offset, value)`` pairs, relative to the engine's base.
    The tag cadence is the original's: the tag ``k`` is written before the
    word whose index is ``64 * k``, and the tag advances at every 256-byte
    boundary of the instruction memory -- in the code image and in the
    zero-fill alike.
    """
    sequence = [(REG_DMEMC, MEMC_AINCW)]
    for word in truncating_words(data):
        sequence.append((REG_DMEMD, word))
    sequence.append((REG_IMEMC, MEMC_AINCW))

    tag = 0
    sequence.append((REG_IMEMT, tag))
    index = 0
    written = 0
    for word in truncating_words(code):
        if index != 0 and index % TAG_WORDS == 0:
            tag += 1
            sequence.append((REG_IMEMT, tag))
        sequence.append((REG_IMEMD, word))
        index += 1
        written += 4
    limit = (written & ~0xFF) + ZERO_FILL_MARGIN
    while written < limit:
        if written != 0 and written % 256 == 0:
            tag += 1
            sequence.append((REG_IMEMT, tag))
        sequence.append((REG_IMEMD, 0))
        written += 4
    if prestart_mask:
        sequence.append((REG_PRESTART_MASK, PRESTART_MASK_VALUE))
    sequence.append((REG_PRESTART_ZERO, 0))
    sequence.append((REG_CPUCTL, CPUCTL_START))
    return sequence, limit


def engine_writes(events, base):
    """The writes into one engine's window, in order, as (index, offset, value)."""
    return [
        (index, offset - base, value)
        for index, (_ts, kind, offset, value) in enumerate(events)
        if kind == "W" and base <= offset < base + WINDOW
    ]


def read_index_of(events, offset, kind="R"):
    """The position of the first access of a kind to an offset."""
    for index, (_ts, event_kind, event_offset, _value) in enumerate(events):
        if event_kind == kind and event_offset == offset:
            return index
    return None


def describe(offset):
    """A register's name, so a failure says which register it is about."""
    names = {
        REG_CPUCTL: "cpuctl",
        REG_PRESTART_ZERO: "prestart_zero",
        REG_PRESTART_MASK: "prestart_mask",
        REG_IMEMC: "imem_control",
        REG_IMEMD: "imem_data",
        REG_IMEMT: "imem_tag",
        REG_DMEMC: "dmem_control",
        REG_DMEMD: "dmem_data",
    }
    return names.get(offset, hex(offset))


def compare_writes(expected, observed):
    """Compare an expected sequence with the observed writes.

    Returns the failures; an empty list means the observed sequence is the
    expected one, write by write.  A payload word that differs is reported
    by its position only: the firmware bytes stay out of the output.
    """
    if len(observed) != len(expected):
        return [f"write count {len(observed)}, expected {len(expected)}"]
    failures = []
    for index, (expected_offset, expected_value) in enumerate(expected):
        observed_offset, observed_value = observed[index]
        if observed_offset != expected_offset:
            failures.append(
                f"write {index}: {describe(observed_offset)}, "
                f"expected {describe(expected_offset)}"
            )
        elif observed_value != expected_value:
            if expected_offset in CONTROL_REGISTERS:
                failures.append(
                    f"write {index}: {describe(expected_offset)} = "
                    f"{hex(observed_value)}, expected {hex(expected_value)}"
                )
            else:
                failures.append(
                    f"write {index}: {describe(expected_offset)} payload differs"
                )
        if len(failures) >= 8:
            break
    return failures


def check_engine(
    events,
    base,
    name,
    capacity_register,
    code_region,
    data_region,
    prestart_mask,
    expected_capacity,
):
    """The register sequence and the byte counts of one Falcon.

    The handoff interval of one engine runs from its capacity read to its
    CPU start.  Every access to the engine's window inside that interval is
    inspected, in order: the upload's own writes must match the original's
    sequence write by write, and any other access inside the interval is
    unexplained.  Accesses outside the interval are listed as context: they
    are the engine's other registers, touched at other times.
    """
    dmem = [value for _ts, kind, off, value in events if kind == "W" and off == base + REG_DMEMD]
    imem = [value for _ts, kind, off, value in events if kind == "W" and off == base + REG_IMEMD]
    tags = [value for _ts, kind, off, value in events if kind == "W" and off == base + REG_IMEMT]
    capacity = None
    for _ts, kind, off, value in events:
        if kind == "R" and off == capacity_register:
            capacity = value
            break

    code = code_region
    data = data_region
    expected, limit = expected_sequence(code, data, prestart_mask)

    capacity_position = read_index_of(events, capacity_register)
    # The start is the *write* of 2 to the CPU control register, not the first
    # access of any kind to that register.
    start_position = None
    for index, (_ts, kind, off, value) in enumerate(events):
        if kind == "W" and off == base + REG_CPUCTL and value == CPUCTL_START:
            start_position = index
            break

    failures = []
    if capacity_position is None:
        failures.append(f"{name}: no capacity read at {hex(capacity_register)}")
    if start_position is None:
        failures.append(f"{name}: no CPU start write")
    if capacity is None:
        failures.append(f"{name}: the capacity register did not read")
    elif capacity != expected_capacity:
        failures.append(
            f"{name}: the capacity register read {hex(capacity)}, "
            f"expected {hex(expected_capacity)}"
        )
    if capacity_position is not None and start_position is not None:
        if capacity_position > start_position:
            failures.append(f"{name}: the CPU start precedes the capacity read")

    interval_accesses = []
    outside_accesses = []
    if capacity_position is not None and start_position is not None:
        for index, (_ts, kind, off, value) in enumerate(events):
            # The engine's window, and the capacity register: the GPCCS's
            # capacity register is outside its own window, and a repeated
            # read of it has to be seen.
            if not (base <= off < base + WINDOW or off == capacity_register):
                continue
            if capacity_position <= index <= start_position:
                interval_accesses.append((index, kind, off - base, value))
            else:
                outside_accesses.append((index, kind, off - base, value))

    interval_writes = [(off, value) for _index, kind, off, value in interval_accesses if kind == "W"]
    failures.extend(
        f"{name}: {failure}" for failure in compare_writes(expected, interval_writes)
    )
    # A read inside the interval that is not the opening capacity read.
    inner_reads = [
        describe(off)
        for index, kind, off, _value in interval_accesses
        if kind == "R" and index != capacity_position
    ]
    if inner_reads:
        failures.append(f"{name}: unexpected reads inside the handoff interval: {inner_reads}")
    # The image's own registers must not be written outside the interval.
    stream_outside = [
        describe(off)
        for _index, kind, off, _value in outside_accesses
        if off in STREAM_REGISTERS
    ]
    if stream_outside:
        failures.append(f"{name}: image registers written outside the handoff interval: {stream_outside}")
    # A second CPU start is never expected.
    second_start = [
        hex(value)
        for _index, kind, off, value in outside_accesses
        if kind == "W" and off == REG_CPUCTL and value == CPUCTL_START
    ]
    if second_start:
        failures.append(f"{name}: a second CPU start write outside the handoff interval")
    # The pre-start registers may be written again later: this capture shows
    # the FECS's mask register written twice more, with other values, after
    # the handoff interval. What those later writes are for is not
    # established here, so they are context and not a failure.
    start_outside = [
        describe(off)
        for _index, kind, off, _value in outside_accesses
        if off in START_REGISTERS
    ]

    result = {
        "base": hex(base),
        "capacity_register": hex(capacity_register),
        "dmem_words": len(dmem),
        "dmem_bytes": len(dmem) * 4,
        "imem_words": len(imem),
        "imem_bytes": len(imem) * 4,
        "imem_tags": len(tags),
        "tags_are_0_to_n": tags == list(range(len(tags))),
        "capacity_read": None if capacity is None else hex(capacity),
        "capacity_bytes": None if capacity is None else (capacity & 0xFF) << 8,
        "control": {
            "dmem_control_value": None
            if first_value(events, base, REG_DMEMC, "W") is None
            else hex(first_value(events, base, REG_DMEMC, "W")),
            "imem_control_value": None
            if first_value(events, base, REG_IMEMC, "W") is None
            else hex(first_value(events, base, REG_IMEMC, "W")),
            "imem_tag_first": None if not tags else hex(tags[0]),
            "prestart_mask": None
            if first_value(events, base, REG_PRESTART_MASK, "W") is None
            else hex(first_value(events, base, REG_PRESTART_MASK, "W")),
            "prestart_zero": None
            if first_value(events, base, REG_PRESTART_ZERO, "W") is None
            else hex(first_value(events, base, REG_PRESTART_ZERO, "W")),
            "cpuctl": None
            if first_value(events, base, REG_CPUCTL, "W") is None
            else hex(first_value(events, base, REG_CPUCTL, "W")),
        },
        "order": {
            "capacity_read": capacity_position,
            "cpuctl_start": start_position,
            "dmem_control": order_of(events, base, REG_DMEMC, "W"),
            "dmem_data": order_of(events, base, REG_DMEMD, "W"),
            "imem_control": order_of(events, base, REG_IMEMC, "W"),
            "imem_tag": order_of(events, base, REG_IMEMT, "W"),
            "imem_data": order_of(events, base, REG_IMEMD, "W"),
            "prestart_mask": order_of(events, base, REG_PRESTART_MASK, "W"),
            "prestart_zero": order_of(events, base, REG_PRESTART_ZERO, "W"),
        },
        "handoff_interval": {
            "from_capacity_read": capacity_position,
            "to_cpu_start": start_position,
            "accesses_in_window": len(interval_accesses),
            "expected_writes": len(expected),
            "accesses_outside_interval": len(outside_accesses),
            "outside_registers": sorted(
                {describe(off) for _index, _kind, off, _value in outside_accesses}
            ),
            "start_registers_written_later": sorted(set(start_outside)),
        },
        "model_zero_fill_limit": limit,
        "stream_matches_model_limit": len(imem) * 4 == limit,
    }
    if not result["stream_matches_model_limit"]:
        failures.append(f"{name}: the IMEM stream is {len(imem) * 4} bytes, expected {limit}")
    if not result["tags_are_0_to_n"]:
        failures.append(f"{name}: the tag values are not 0, 1, 2, ...")

    # The catalog prefix of each stream, and whether the rest is zero.
    dmem_bytes = b"".join(struct.pack("<I", value) for value in dmem)
    imem_bytes = b"".join(struct.pack("<I", value) for value in imem)
    result["dmem_prefix_bytes"] = min(len(dmem_bytes), len(data))
    result["dmem_prefix_sha256"] = sha256(dmem_bytes[: len(data)])
    result["dmem_prefix_matches_catalog"] = dmem_bytes[: len(data)] == data
    result["dmem_trailing_all_zero"] = not any(dmem_bytes[len(data):])

    result["imem_prefix_bytes"] = min(len(imem_bytes), len(code))
    result["imem_prefix_sha256"] = sha256(imem_bytes[: len(code)])
    result["imem_prefix_matches_catalog"] = imem_bytes[: len(code)] == code
    result["imem_trailing_all_zero"] = not any(imem_bytes[len(code):])
    if not result["dmem_prefix_matches_catalog"]:
        failures.append(f"{name}: the DMEM stream does not carry the catalog's data region")
    if not result["imem_prefix_matches_catalog"]:
        failures.append(f"{name}: the IMEM stream does not carry the catalog's code region")
    if not result["dmem_trailing_all_zero"]:
        failures.append(f"{name}: the DMEM stream does not end in zeros")
    if not result["imem_trailing_all_zero"]:
        failures.append(f"{name}: the IMEM stream does not end in zeros")

    # The odd byte: what the catalog holds at the end of the region, and
    # whether the capture can tell a carried byte from a dropped one.
    result["catalog_size"] = len(code)
    result["catalog_size_is_whole_words"] = len(code) % 4 == 0
    if len(code) % 4:
        result["catalog_final_byte_is_zero"] = code[-1] == 0
        padded = code + b"\0" * (4 - len(code) % 4)
        result["stream_carries_padded_region"] = imem_bytes[: len(padded)] == padded
        result["stream_carries_truncated_region"] = (
            imem_bytes[: (len(code) // 4) * 4] == code[: (len(code) // 4) * 4]
        )
        result["capture_distinguishes_carried_from_dropped"] = not result[
            "catalog_final_byte_is_zero"
        ]
    result["catalog_sha256"] = sha256(code)
    result["data_sha256"] = sha256(data)
    result["failures"] = failures
    return result


def first_value(events, base, offset, op):
    for _ts, kind, off, value in events:
        if kind == op and off == base + offset:
            return value
    return None


def order_of(events, base, offset, kind="W"):
    """The position of the first access of a kind to a register.

    The kind matters: the CPU control register is read as well as written,
    and the start of the engine is the *write* of 2 to it.
    """
    for index, (_ts, event_kind, event_offset, _value) in enumerate(events):
        if event_kind == kind and event_offset == base + offset:
            return index
    return None


def self_test() -> int:
    """Prove that the comparison rejects a displaced tag.

    A tag written one word late keeps every count, every prefix and every
    tag *value* intact, so only a positional comparison can catch it.
    """
    code = bytes((index * 7 + 3) & 0xFF for index in range(300))
    data = bytes((index * 5 + 1) & 0xFF for index in range(16))
    expected, _limit = expected_sequence(code, data, prestart_mask=False)

    correct = compare_writes(expected, expected)
    if correct:
        print("self-test failed: the expected sequence was rejected")
        for failure in correct:
            print(f"  {failure}")
        return 1

    # The tag before word 64 moves one word later: it lands after the word it
    # should precede.  Every count, every prefix and every tag *value* stays
    # the same, so only a positional comparison can catch it.
    displaced = list(expected)
    tag_position = next(
        index
        for index, (offset, value) in enumerate(displaced)
        if offset == REG_IMEMT and value == 1
    )
    tag = displaced.pop(tag_position)
    displaced.insert(tag_position + 1, tag)
    failures = compare_writes(expected, displaced)
    if not failures:
        print("self-test failed: a tag written one word late was accepted")
        return 1
    print(f"self-test ok: a tag written one word late is rejected ({failures[0]})")

    # The pre-start moves before the last IMEM word: the engine would be
    # started while its image is still incomplete.
    early = list(expected)
    prestart = [item for item in early if item[0] in (REG_PRESTART_MASK, REG_PRESTART_ZERO)]
    early = [item for item in early if item[0] not in (REG_PRESTART_MASK, REG_PRESTART_ZERO)]
    last_imem = max(index for index, (offset, _value) in enumerate(early) if offset == REG_IMEMD)
    for offset, item in enumerate(prestart):
        early.insert(last_imem + offset, item)
    failures = compare_writes(expected, early)
    if not failures:
        print("self-test failed: a pre-start before the last IMEM word was accepted")
        return 1
    print(f"self-test ok: a pre-start before the last IMEM word is rejected ({failures[0]})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument(
        "--bar0",
        type=lambda value: int(value, 0),
        default=0xFD000000,
        help="the guest physical address of BAR0",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "reports/maxwell-fecs-upload-observation.json",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="prove that the sequence comparison rejects a displaced tag",
    )
    arguments = parser.parse_args()

    if arguments.self_test:
        return self_test()

    if not arguments.module.is_file() or not arguments.trace.is_file():
        raise SystemExit("module or trace not found")

    regions = load_catalog(arguments.module)
    events, monotonic = read_trace(arguments.trace, arguments.bar0)

    fecs = check_engine(
        events,
        FECS_BASE,
        "fecs",
        FECS_CAPACITY_REGISTER,
        regions["fecs_inst"],
        regions["fecs_data"],
        prestart_mask=True,
        expected_capacity=FECS_CAPACITY_VALUE,
    )
    gpccs = check_engine(
        events,
        GPCCS_BASE,
        "gpccs",
        GPCCS_CAPACITY_REGISTER,
        regions["gpccs_inst"],
        regions["gpccs_data"],
        prestart_mask=False,
        expected_capacity=GPCCS_CAPACITY_VALUE,
    )

    # Which engine starts first, and where the FECS's capacity read sits.
    # The start is the write of 2 to the CPU control register, and the
    # capacity read is the read of the capacity register.
    gpccs_start = gpccs["order"]["cpuctl_start"]
    fecs_start = fecs["order"]["cpuctl_start"]
    fecs_capacity = fecs["order"]["capacity_read"]
    gpccs_capacity = gpccs["order"]["capacity_read"]
    order = {
        "gpccs_cpuctl_index": gpccs_start,
        "fecs_cpuctl_index": fecs_start,
        "gpccs_capacity_read_index": gpccs_capacity,
        "fecs_capacity_read_index": fecs_capacity,
        "gpccs_starts_first": (
            None if (gpccs_start is None or fecs_start is None) else gpccs_start < fecs_start
        ),
        "fecs_capacity_read_after_gpccs_start": (
            None
            if (fecs_capacity is None or gpccs_start is None)
            else fecs_capacity > gpccs_start
        ),
        "timestamps_monotonic_in_file_order": monotonic,
    }

    failures = list(fecs["failures"]) + list(gpccs["failures"])
    if order["gpccs_starts_first"] is not True:
        failures.append("the GPCCS does not start before the FECS")
    if order["fecs_capacity_read_after_gpccs_start"] is not True:
        failures.append("the FECS capacity read does not follow the GPCCS start")
    if not monotonic:
        failures.append("the capture's timestamps are not monotonic in file order")

    report = {
        "scope": "An observed stock 580.178.04 GM107 firmware handoff, read from a "
        "Linux mmiotrace capture taken inside a disposable one-chip guest while a "
        "CUDA client created and destroyed a context. The capture holds the "
        "firmware bytes and stays private; only lengths, digests and match flags "
        "are recorded here. The capture shows what the original driver did on "
        "this chip; it does not show that the same order holds on any other chip.",
        "bar0_guest_address": hex(arguments.bar0),
        "capture": {
            "events": len(events),
            "timestamps_monotonic_in_file_order": monotonic,
            "order_preserved": "stable sort on the timestamp; file order kept for ties",
        },
        "engines": {"fecs": fecs, "gpccs": gpccs},
        "start_order": order,
        "failures": failures,
        "passed": not failures,
    }
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["engines"], indent=2))
    print(json.dumps(order, indent=2))
    print(f"wrote {arguments.report}")
    if failures:
        print("FAILED:")
        for failure in failures:
            print(f"  {failure}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
