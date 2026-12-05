"""Correlate the captured CUDA ring with an instance image in the original M10 MMIO trace."""
import argparse
import hashlib
import json
import struct
from pathlib import Path


def correlate(trace, request):
    receipt = json.loads(request.read_text())
    raw = bytes.fromhex(receipt["channel"][0].split("bytes=")[1])
    assert len(raw) == 368 and int.from_bytes(raw[32:36], "little") == 0
    ring, entries = struct.unpack_from("<QI", raw, 8)
    assert entries and entries & (entries - 1) == 0
    expected = (ring & 0xffffffff, (ring >> 32) | ((entries.bit_length() - 1) << 16))
    digest = hashlib.sha256()
    mappings = {}
    images = {}
    slots = {}
    hits = []
    snoop = []
    map_events = []
    bar1_events = []
    # In this guest snapshot BAR3 offsets 0 and 0xa2000 expose the BAR1
    # instance and its root. The addresses below select trace observations only.
    tracked = {0xe0010000200, 0xe0010000204, 0xe0010000208, 0xe00100a2008,
               0xfd001704, 0xfd100cb8, 0xfd100cbc}
    for n, raw_line in enumerate(trace.open("rb"), 1):
        digest.update(raw_line)
        row = raw_line.split()
        if not row:
            continue
        if row[0] == b"MAP":
            mappings[int(row[2])] = (int(row[3], 16), int(row[5], 16))
            start, length = mappings[int(row[2])]
            if length == 0x100000:
                map_events.append((n, start))
            continue
        if row[0] != b"W":
            continue
        width, mapping, address, value = int(row[1]), int(row[3]), int(row[4], 16), int(row[5], 16)
        if mapping not in mappings:
            continue
        start, length = mappings[mapping]
        if address < start or address + width > start + length:
            continue
        if address in tracked:
            bar1_events.append((n, address, value))
        if start == 0xfd000000 and address - start == 0x2254:
            snoop.append({"line": n, "value": hex(value)})
        if start != 0xe0010000000 or width not in (1, 2, 4, 8):
            continue
        page, offset = address & ~4095, address & 4095
        image = images.setdefault(page, {})
        for i in range(width):
            image[offset + i] = value >> (8 * i) & 255
        if width != 4 or offset not in (8, 12, 0x48, 0x4c):
            continue
        last = slots.setdefault(page, {})
        last[offset] = value
        if offset == 12 and (last.get(0x48), last.get(0x4c)) == expected and 8 in last:
            assert all(i in image for i in range(0x210))
            words = {hex(i): hex(int.from_bytes(bytes(image[i+j] for j in range(4)), "little"))
                     for i in range(0, 0x210, 4)}
            hits.append(dict(line=n, bar3_offset=hex(page-start), words=words))
    assert len(hits) == 1, f"expected a unique matching image; found {len(hits)}"
    assert len(snoop) == 2 and int(snoop[0]["value"], 16) & 0x10000000 and int(snoop[1]["value"], 16) == 0
    # The archived guest's BAR1 starts here. The register stores a 4 KiB page index.
    userd_va = (int(snoop[0]["value"], 16) & 0xfffffff) << 12
    matched_maps = [n for n, start in map_events if start == 0xe0000000000 + userd_va]
    assert len(matched_maps) == 1, "expected one matching 1 MiB BAR1 mapping"
    words = hits[0]["words"]
    channel_id = int(words["0xe8"], 16)
    userd_pointer = int(words["0x8"], 16) | (int(words["0xc"], 16) << 32)
    slab = userd_pointer - channel_id * 512
    assert slab >= 0 and slab % 4096 == 0
    # Match the actual page-table writes for the entire slab before the BAR1 mapping.
    # A GM107 linear video PTE encodes the 4 KiB physical page at bit 4 and valid at bit 0.
    first_pte = ((slab >> 12) << 4) | 1
    spans = []
    candidates = {}
    with trace.open("rb") as stream:
        for n, line in enumerate(stream, 1):
            if n >= matched_maps[0]:
                break
            row = line.split()
            if row[:2] != [b"W", b"8"]:
                continue
            address, value = int(row[4], 16), int(row[5], 16)
            if not 0xe0010000000 <= address < 0xe0011000000:
                continue
            delta = value - first_pte
            if not 0 <= delta < 256 * 16 or delta % 16:
                continue
            index = delta // 16
            base = address - 8 * index
            if index == 0 and base not in candidates:
                candidates[base] = (n, set())
            if base in candidates:
                first, seen = candidates[base]
                seen.add(index)
                if len(seen) == 256:
                    spans.append((first, n, hex(base - 0xe0010000000)))
                    del candidates[base]
    assert len(spans) == 1, "expected one complete set of USERD page-table entries"
    first, last, table = spans[0]
    page_table = dict(first_line=first, last_distinct_entry_line=last,
                      first_entry_bar3_offset=table, entries=256, page_bytes=4096,
                      first_pte=hex(first_pte), last_pte=hex(first_pte + 255 * 16),
                      slab_vram=hex(slab), channel_id=channel_id,
                      channel_userd_vram=hex(userd_pointer))
    def last_write(address, before):
        return next((n, value) for n, reg, value in reversed(bar1_events)
                    if reg == address and n < before)

    bind_line, bind_value = last_write(0xfd001704, first)
    _, pdb_lo = last_write(0xe0010000200, bind_line)
    _, pdb_hi = last_write(0xe0010000204, bind_line)
    _, limit = last_write(0xe0010000208, bind_line)
    pdb = (pdb_hi << 32) | pdb_lo
    _, small_pde = last_write(0xe00100a2008, first)
    # Index 1 under the 128 KiB big-page format. Each small PTE is 8 bytes.
    assert userd_va >> 27 == 1 and small_pde & 0xffffffff == 0
    small_word = small_pde >> 32
    assert small_word & 15 == 1 and (small_word >> 4) << 12 != 0
    assert bind_value >> 28 == 8 and userd_va + 0x100000 - 1 <= limit
    select_line, select = last_write(0xfd100cb8, matched_maps[0])
    trigger_line, trigger = last_write(0xfd100cbc, matched_maps[0])
    assert last < select_line < trigger_line < matched_maps[0] < snoop[0]["line"]
    assert select == (pdb >> 12) << 4 and trigger == 0x80000005
    bar1 = dict(instance_vram=hex((bind_value & 0xfffffff) << 12), bind_line=bind_line,
                pdb_vram=hex(pdb), va_limit=hex(limit), pde_index=1, pde=hex(small_pde),
                small_table_vram=hex((small_word >> 4) << 12),
                first_small_index=(userd_va >> 12) & 0x7fff,
                invalidate_select_line=select_line, invalidate_trigger_line=trigger_line,
                invalidate_select=hex(select), invalidate_trigger=hex(trigger))
    return dict(userd_mapping=dict(line=matched_maps[0], bar1_offset=hex(userd_va), size=0x100000),
                bar1=bar1, userd_page_table=page_table, trace_sha256=digest.hexdigest(), ring_va=hex(ring), ring_entries=entries,
                userd_base_register_writes=snoop, captured_range="0x000..0x20f", instance=hits[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("request", type=Path)
    args = parser.parse_args()
    print(json.dumps(correlate(args.trace, args.request), indent=2))
