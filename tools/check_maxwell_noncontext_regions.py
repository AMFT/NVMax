#!/usr/bin/env python3
"""Show that the GM107 GR netlist's non-context load list is the register
table the stock driver writes before the two Falcon uploads.

Evidence class: **[T]** for everything read out of the stock capture and
**[A]** for everything read out of the emulated original. Nothing here is
inferred about the hardware.

What is established:

* The GM107 GR netlist catalog holds a region whose bytes are a list of
  8-byte (BAR0 address, data) pairs -- the *non-context load list*. The
  repository already models the same list for the GV100 as
  `gr_load_sequence::non_ctx_load` ("netlist region 6: 8-byte (address,
  data) pairs", applied by `_nv033396rm`).
* The stock capture shows that list being applied **verbatim**: the same
  addresses, in the same order, with the same data, as consecutive 32-bit
  BAR0 writes on consecutive capture lines, before the GPCCS capacity read
  and therefore before either Falcon upload.

What is **not** established, and is not claimed:

* which routine of the original applies the list on the GM107. `_nv033396rm`
  is identified in the GV100 model; the GM107 dispatch to it is not resolved.
* that the list is a *prerequisite* of anything. The stock capture reads the
  memory partition sizes **before** it writes the list, so in that capture the
  list cannot be what made those reads succeed.

Nothing is printed that is not a length, a digest, a count, an address or a
match flag. The list's data values are compared but never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

GM107_HAL_INDEX = 0x18
# The GM107-bound accessor is `_nv032796rm`, the GraphicsManager HAL slot
# +0x12a0. The descriptor it returns points at the compressed catalog.
NETLIST_SLOT = 0x12A0
# The GM107's GR netlist container decodes to this many bytes.
GM107_CATALOG_BYTES = 71_624
# The region that carries the non-context load list.
NON_CTX_REGION = 6
# The Falcon image regions, which are not register lists.
FALCON_REGIONS = {0, 1, 2, 3}
# The GPCCS's capacity register: the last access before the uploads begin.
GPCCS_CAPACITY = 0x0050_2620
# The record layout of the non-context load list.
RECORD_BYTES = 8
# The address shifts that are tested, so that a shifted copy is not silently
# reported as the list itself.
TESTED_DELTAS = (0, 4, -4)
# What the board's own capture shows, so that a partial match is visible
# instead of being accepted as the list.
EXPECTED_RECORDS = 169
EXPECTED_CAPTURE_LINES = (304077, 304245)
EXPECTED_EVENT_INDICES = (304042, 304210)
EXPECTED_WINDOW_CAPTURE_LINE = 312003
EXPECTED_WINDOW_BAR0_ACCESSES = 217_898
EXPECTED_WINDOW_32BIT_WRITES = 98_289


def load_emulator(module: Path):
    """Point the emulator at a copy of the original object and return it."""
    import os

    os.environ["NVDRIVER_ORIGINAL_BINARY"] = str(module)
    os.environ["NVDRIVER_ORIGINAL_DIGEST"] = hashlib.sha256(module.read_bytes()).hexdigest()
    from rmapi_binary_emulator import Emulator  # noqa: PLC0415

    return Emulator()


def decode_catalog(emulator):
    """Decode the GM107 GR netlist catalog in memory.

    Returns ``(descriptor, regions)`` where each region is
    ``(id, size, digest, bytes)``. The bytes never leave this process.
    """
    names = {address: name for address, _size, name in emulator.functions}
    emulator.reset()
    obj = emulator.allocate(0x10000)
    runtime = emulator.allocate(0x1000)
    chip = emulator.allocate(0x1000)
    emulator.cpu.mem_write(runtime + 0x10, struct.pack("<H", 3))
    emulator.cpu.mem_write(chip + 0x10, struct.pack("<H", GM107_HAL_INDEX))
    emulator.call("_nv005883rm", obj, runtime, chip)
    accessor = names.get(emulator.q(obj + NETLIST_SLOT))
    if accessor is None:
        raise SystemExit("the GM107 netlist accessor is not a named function")
    descriptor = emulator.call(accessor, obj)
    size, stored = struct.unpack("<II", emulator.read(descriptor, 8))
    storage = struct.unpack("<Q", emulator.read(descriptor + 8, 8))[0]
    decoder = zlib.decompressobj(-15)
    decoded = decoder.decompress(emulator.read(storage, stored), size + 1)
    if not decoder.eof or len(decoded) != size:
        raise SystemExit("the catalog did not inflate to its stated size")
    _word0, count = struct.unpack_from("<II", decoded, 0)
    regions = []
    for index in range(count):
        region_id, length, offset = struct.unpack_from("<III", decoded, 8 + index * 12)
        if offset + length > len(decoded):
            raise SystemExit("a catalog region runs past the end of the catalog")
        blob = decoded[offset:offset + length]
        regions.append((region_id, length, hashlib.sha256(blob).hexdigest(), blob))
    return {
        "accessor": accessor,
        "decoded_size": size,
        "stored_bytes": stored,
        "region_count": count,
    }, regions


class Event:
    """One access in the capture.

    ``index`` is the position in the capture's whole R/W stream, so it agrees
    with the phase map's event index; ``bar0_index`` is the position in the
    BAR0 subsequence, which is a different number.
    """

    __slots__ = ("line", "index", "bar0_index", "kind", "offset", "width", "value")

    def __init__(self, line, index, bar0_index, kind, offset, width, value):
        self.line = line
        self.index = index
        self.bar0_index = bar0_index
        self.kind = kind
        self.offset = offset
        self.width = width
        self.value = value


def parse_trace(path: Path, bar0_base: int, bar0_end: int):
    """Stream the capture and keep every access that lands in BAR0.

    The event index counts every R/W record of the capture, including the ones
    that land in another aperture, so that it matches the phase map.
    """
    events = []
    access_index = 0
    with open(path, errors="replace") as stream:
        for line_number, line in enumerate(stream, start=1):
            fields = line.split()
            if not fields or fields[0] not in ("R", "W") or len(fields) < 6:
                continue
            address = int(fields[4], 16)
            if bar0_base <= address <= bar0_end:
                events.append(Event(line_number, access_index, len(events), fields[0],
                                    address - bar0_base, int(fields[1]),
                                    int(fields[5], 16)))
            access_index += 1
    return events


def writes_of(events):
    """The 32-bit BAR0 writes of an event list, with their place in it kept."""
    return [event for event in events if event.kind == "W" and event.width == 4]


def index_by_offset(writes):
    """Map each written offset to the positions that wrote it."""
    index = {}
    for position, write in enumerate(writes):
        index.setdefault(write.offset, []).append(position)
    return index


def window_before_the_uploads(events):
    """The BAR0 accesses up to and including the GPCCS capacity read.

    The capacity read is the last access before the stock driver begins the
    two Falcon uploads, so nothing after it belongs in the window.
    """
    capacity = next((event for event in events if event.offset == GPCCS_CAPACITY
                     and event.kind == "R"), None)
    if capacity is None:
        raise SystemExit("the GPCCS capacity read is not in the capture")
    # `events` holds the BAR0 accesses only, so the window is cut with the
    # BAR0 position of the capacity read, not with the capture-wide one.
    return capacity, events[:capacity.bar0_index + 1]


def pairs_of(blob: bytes):
    """The 8-byte (address, data) records of a region, or None if it is not one."""
    if len(blob) == 0 or len(blob) % RECORD_BYTES != 0:
        return None
    return [struct.unpack_from("<II", blob, index * RECORD_BYTES)
            for index in range(len(blob) // RECORD_BYTES)]


def applications(writes, records, delta: int, index):
    """Every place the record list is applied verbatim.

    An application is a run of ``len(records)`` consecutive 32-bit BAR0
    writes that lie on consecutive capture lines, whose offsets are the
    records' addresses shifted by ``delta`` and whose data are the records'
    data. A read substituted for a write, an access to another aperture
    between two writes, a different data value or a different address all
    break it.
    """
    count = len(records)
    if count == 0:
        return []
    found = []
    for start in index.get(records[0][0] + delta, ()):
        if start + count > len(writes):
            continue
        window = writes[start:start + count]
        if any(window[position].line != window[position - 1].line + 1
               for position in range(1, count)):
            continue
        if any(write.offset != records[position][0] + delta
               for position, write in enumerate(window)):
            continue
        if any(write.value != records[position][1]
               for position, write in enumerate(window)):
            continue
        found.append(window)
    return found


def check(module: Path, trace: Path, resources: Path):
    """Build the report."""
    fields = resources.read_text().split()
    bar0_base = int(fields[0], 16)
    bar0_end = int(fields[1], 16)

    emulator = load_emulator(module)
    descriptor, regions = decode_catalog(emulator)

    events = parse_trace(trace, bar0_base, bar0_end)
    capacity, window_events = window_before_the_uploads(events)
    writes = writes_of(window_events)
    index = index_by_offset(writes)

    region_rows = []
    for region_id, size, digest, blob in regions:
        records = pairs_of(blob)
        row = {
            "id": region_id,
            "size": size,
            "sha256": digest,
            "role": "falcon_image" if region_id in FALCON_REGIONS else "non_context_candidate",
            "is_8byte_record_list": records is not None,
            "records": len(records) if records is not None else 0,
            "applications": [],
        }
        if records is not None:
            for delta in TESTED_DELTAS:
                for window in applications(writes, records, delta, index):
                    row["applications"].append({
                        "delta": delta,
                        "capture_lines": [window[0].line, window[-1].line],
                        "event_indices": [window[0].index, window[-1].index],
                        "bar0_indices": [window[0].bar0_index, window[-1].bar0_index],
                        "records": len(window),
                        "data_matches": sum(1 for write, record in zip(window, records)
                                            if write.value == record[1]),
                        "intervening_events": 0,
                        "first_offset": f"0x{window[0].offset:06x}",
                        "last_offset": f"0x{window[-1].offset:06x}",
                    })
        region_rows.append(row)

    non_ctx = next((row for row in region_rows if row["id"] == NON_CTX_REGION), None)
    others = [row for row in region_rows
              if row["id"] not in FALCON_REGIONS and row["id"] != NON_CTX_REGION]
    # Only a complete, nonempty, 8-byte-aligned region can be a record list
    # at all; the rest were not searched and are reported as such.
    searchable = [row for row in others if row["is_8byte_record_list"] and row["records"]]
    skipped = [row["id"] for row in others
               if not (row["is_8byte_record_list"] and row["records"])]
    other_matches = [row["id"] for row in searchable if row["applications"]]

    blob = next(blob for region_id, _size, _digest, blob in regions
                if region_id == NON_CTX_REGION)
    records = pairs_of(blob) or []
    offsets = [record[0] for record in records]
    offset_set = set(offsets)
    plus_four = sum(1 for offset in offsets if offset + 4 in offset_set)

    verbatim = [item for item in (non_ctx or {}).get("applications", [])
                if item["delta"] == 0 and item["data_matches"] == item["records"]]

    report = {
        "schema": "maxwell-noncontext-regions/1",
        "evidence": {
            "catalog": "[A] decoded in memory from the emulated original object",
            "capture": "[T] the stock 580.178.04 capture, read-only",
            "not_established": [
                "which routine of the original applies the list on the GM107",
                "that the list is a prerequisite of any register state",
            ],
        },
        "catalog": {
            "accessor": descriptor["accessor"],
            "decoded_size": descriptor["decoded_size"],
            "stored_bytes": descriptor["stored_bytes"],
            "region_count": descriptor["region_count"],
            "matches_the_gm107_container_size":
                descriptor["decoded_size"] == GM107_CATALOG_BYTES,
            "regions": region_rows,
        },
        "capture": {
            "path": str(trace),
            "bar0_access_events": len(events),
            "bar0_32bit_writes": len(writes_of(events)),
            "gpccs_capacity_read": {
                "capture_line": capacity.line,
                "event_index": capacity.index,
                "bar0_index": capacity.bar0_index,
                "offset": f"0x{capacity.offset:06x}",
            },
            "window": {
                "definition": "the BAR0 accesses up to and including the GPCCS "
                              "capacity read at 0x00502620, which precedes both "
                              "Falcon uploads",
                "capture_line": window_events[-1].line,
                "bar0_accesses": len(window_events),
                "bar0_32bit_writes": len(writes),
            },
        },
        "non_context_load_list": {
            "region": NON_CTX_REGION,
            "record_layout": "8-byte (address, data)",
            "records": len(records),
            "size_bytes": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
            "address_min": f"0x{min(offsets):06x}" if offsets else None,
            "address_max": f"0x{max(offsets):06x}" if offsets else None,
            "distinct_addresses": len(offset_set),
            "addresses_four_bytes_apart": plus_four,
            "applications": (non_ctx or {}).get("applications", []),
            "address_list_note": "the 169 addresses are not published: they are "
                                 "the address half of the original's own "
                                 "records, and the region is in the catalog",
        },
        "other_non_falcon_regions": {
            "searched": "every complete, nonempty, 8-byte-aligned non-Falcon "
                        "region, at the address shifts 0, +4 and -4",
            "searchable": len(searchable),
            "skipped_not_a_record_list": skipped,
            "with_an_application": other_matches,
        },
        "verdict": {
            "region_6_applied_verbatim_before_the_uploads": len(verbatim) == 1,
            "verbatim_applications": len(verbatim),
            "no_other_complete_record_list_is_applied": not other_matches,
            "records_match_the_board": len(records) == EXPECTED_RECORDS,
            "capture_lines_match_the_board":
                bool(verbatim)
                and (verbatim[0]["capture_lines"][0], verbatim[0]["capture_lines"][1])
                == EXPECTED_CAPTURE_LINES,
            "event_indices_match_the_board":
                bool(verbatim)
                and (verbatim[0]["event_indices"][0], verbatim[0]["event_indices"][1])
                == EXPECTED_EVENT_INDICES,
            "window_ends_at_the_capacity_read":
                window_events[-1].line == EXPECTED_WINDOW_CAPTURE_LINE,
            "window_bar0_accesses_match_the_board":
                len(window_events) == EXPECTED_WINDOW_BAR0_ACCESSES,
            "window_32bit_writes_match_the_board":
                len(writes) == EXPECTED_WINDOW_32BIT_WRITES,
        },
    }
    return report


def synthetic_trace(records, *, substitute_read=None, interleave=False,
                    width=4, data_delta=0, address_delta=0):
    """A capture that holds the record list applied, or not applied."""
    lines = ["# synthetic"]
    for index, (address, data) in enumerate(records):
        if interleave and index == 1:
            lines.append("W 4 1.0 9 0xdead0000 0x0 0x0 0")
        kind = "R" if substitute_read == index else "W"
        lines.append(f"{kind} {width} 1.0 1 0x{(address + address_delta):08x} "
                     f"0x{(data + data_delta):08x} 0x0 0")
    return "\n".join(lines) + "\n"


def self_test(directory: str) -> None:
    """The checker must reject every near miss."""
    records = [(0x400080 + 4 * index, 0x1000 + index) for index in range(6)]
    blob = b"".join(struct.pack("<II", address, data) for address, data in records)
    path = Path(directory) / "synthetic.trace"

    def run(text, delta=0):
        path.write_text(text)
        events = parse_trace(path, 0, 0xFFFFFF)
        writes = writes_of(events)
        return applications(writes, records, delta, index_by_offset(writes))

    # an access to another aperture counts towards the capture's own event
    # index but not towards the BAR0 subsequence
    path.write_text(synthetic_trace(records, interleave=True))
    events = parse_trace(path, 0, 0xFFFFFF)
    assert [event.index for event in events] == [0, 2, 3, 4, 5, 6], "the event index " \
        "must count every R/W record of the capture, so the access to another " \
        "aperture takes one"
    assert [event.bar0_index for event in events] == [0, 1, 2, 3, 4, 5], "the BAR0 index " \
        "must count only the BAR0 accesses"

    assert pairs_of(blob) is not None
    assert pairs_of(blob[:-1]) is None, "a truncated region must not parse as records"
    assert pairs_of(blob[:-4]) is None, "a region with a partial record must not parse"

    # the list applied verbatim is found, once
    assert len(run(synthetic_trace(records))) == 1
    # a read substituted for a write breaks it
    assert run(synthetic_trace(records, substitute_read=2)) == []
    # an access to another aperture between two writes breaks it
    assert run(synthetic_trace(records, interleave=True)) == []
    # a wrong access width breaks it
    assert run(synthetic_trace(records, width=8)) == []
    # a changed data value breaks it
    assert run(synthetic_trace(records, data_delta=1)) == []
    # a shifted address is not an application at delta 0
    assert run(synthetic_trace(records, address_delta=4)) == []
    # ... but it is one at the shifted delta
    assert len(run(synthetic_trace(records, address_delta=4), delta=4)) == 1
    # a list that is one record short is not an application of the longer list
    assert run(synthetic_trace(records[:-1])) == []
    # a list whose first record is absent is not an application either
    assert run(synthetic_trace(records[1:])) == []

    # a matching sequence placed after the capacity read is outside the
    # window and must not be reported. The accesses to another aperture
    # before the capacity read make the capture-wide event index and the
    # BAR0 ordinal of the anchor differ, so that slicing by the wrong one
    # would admit the sequence after it.
    elsewhere = "".join("W 4 1.0 9 0xdead0000 0x0 0x0 0\n" for _ in range(10))
    after = (synthetic_trace(records) + elsewhere
             + f"R 4 1.0 1 0x{GPCCS_CAPACITY:08x} 0x0 0x0 0\n"
             + synthetic_trace(records))
    path.write_text(after)
    events = parse_trace(path, 0, 0xFFFFFF)
    capacity, window = window_before_the_uploads(events)
    assert capacity.index != capacity.bar0_index, "the fixture must make the two " \
        "indexes differ"
    window_writes = writes_of(window)
    found = applications(window_writes, records, 0, index_by_offset(window_writes))
    assert len(found) == 1, "the window must hold the one application before the " \
        "capacity read"
    assert found[0][0].line < capacity.line
    # the wrong slice -- the capture-wide index -- would have found both
    wrong = events[:capacity.index + 1]
    wrong_writes = writes_of(wrong)
    assert len(applications(wrong_writes, records, 0, index_by_offset(wrong_writes))) == 2, \
        "the fixture must make the wrong slice find the sequence after the anchor"
    print("self-test: ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path,
                        help="the original 580.178.04 kernel object")
    parser.add_argument("--trace", type=Path, help="the stock BAR0 capture")
    parser.add_argument("--resources", type=Path,
                        help="the guest's PCI resource list (line index = BAR number)")
    parser.add_argument("--out", type=Path,
                        default=Path("reports/maxwell-noncontext-regions.json"),
                        help="where the report is written")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        with tempfile.TemporaryDirectory() as directory:
            self_test(directory)
        return 0

    if args.module is None or args.trace is None or args.resources is None:
        raise SystemExit("--module, --trace and --resources are required")
    report = check(args.module, args.trace, args.resources)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["verdict"], indent=2))
    print(json.dumps(report["non_context_load_list"]["applications"], indent=2))
    # Every board anchor must hold, not just the match itself: a match that
    # lands in the wrong window, or with the wrong number of records, is a
    # different thing and must not pass.
    required = (
        "region_6_applied_verbatim_before_the_uploads",
        "verbatim_applications",
        "no_other_complete_record_list_is_applied",
        "records_match_the_board",
        "capture_lines_match_the_board",
        "event_indices_match_the_board",
        "window_ends_at_the_capacity_read",
        "window_bar0_accesses_match_the_board",
        "window_32bit_writes_match_the_board",
    )
    return 0 if all(report["verdict"][key] for key in required) else 1


if __name__ == "__main__":
    raise SystemExit(main())
