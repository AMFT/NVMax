"""Compare the M10's archived bind-to-golden-save interval with its own firmware tables."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from check_maxwell_noncontext_regions import decode_catalog, load_emulator, parse_trace


def latched_commands(writes, address_register, data_register, address_mask):
    data = None
    commands = []
    for event in writes:
        if event.offset == data_register:
            data = event.value
        elif event.offset == address_register:
            commands.append((event.value & address_mask, data))
    return commands


def compare(expected, observed):
    # Record full sequence equality as well as whether every firmware entry
    # appears in order among additional hardware writes.
    matched = 0
    extra = []
    positions = []
    for index, item in enumerate(observed):
        if matched < len(expected) and item == expected[matched]:
            matched += 1
            positions.append(index)
        else:
            extra.append((index, *item))
    contiguous = bool(positions) and matched == len(expected) and positions[-1] - positions[0] + 1 == matched
    observed_hash = None
    if contiguous:
        payload = b"".join(struct.pack("<II", *pair) for pair in observed[positions[0]:positions[-1] + 1])
        observed_hash = hashlib.sha256(payload).hexdigest()
    return dict(contiguous_sha256=observed_hash, expected=len(expected), observed=len(observed),
                equal=expected == observed, ordered_prefix=matched,
                extra_if_at_most_four=extra if len(extra) <= 4 else None)


def global_buffers(writes):
    """Decode final GR buffer settings inside this captured bind/save interval."""
    last = {e.offset: e.value for e in writes}
    enabled = 1 << 31
    if (last[0x408004], last[0x408008]) != (last[0x418e24], last[0x418e28]):
        raise ValueError('Bundle address and size disagree between GR units')
    if last[0x408008] & enabled == 0 or last[0x408010] & enabled == 0:
        raise ValueError('Bundle or page pool was disabled')
    attrib_page = last[0x418810] & 0x0fffffff
    if (last[0x418810] != enabled | attrib_page or
            any(last[r] != 0x10000000 | attrib_page for r in (0x419848, 0x419c2c))):
        raise ValueError('Attribute buffer encodings disagree between GR units')
    return dict(bundle_va=hex(last[0x408004] << 8),
                bundle_bytes=(last[0x408008] & ~enabled) << 8,
                page_pool_va=hex(last[0x40800c] << 8), attribute_va=hex(attrib_page << 12))


def final_context_pointer(trace, resources, bind_line, save_line):
    """Last BAR3 writes between methods, independently of BAR0 register reads."""
    fields = resources.read_text().splitlines()[3].split()
    start, end = (int(value, 16) for value in fields[:2])
    tail = []
    with trace.open() as stream:
        for line, raw in enumerate(stream, 1):
            if line <= bind_line:
                continue
            if line >= save_line:
                break
            row = raw.split()
            if len(row) < 6 or row[0] != "W":
                continue
            address = int(row[4], 16)
            if start <= address <= end:
                tail.append((line, address - start, int(row[1]), int(row[5], 16)))
                tail = tail[-4:]
    if len(tail) != 4:
        raise ValueError("Missing final instance pointer writes")
    low, high = tail[:2]
    if ([entry[1:] for entry in tail[:2]] != [entry[1:] for entry in tail[2:]]
            or low[1] % 4096 != 0x210 or high[1] != low[1] + 4
            or (low[2], high[2]) != (4, 4) or low[3] & 0xfff != 4):
        raise ValueError("Final writes do not match a repeated virtual context pointer")
    return dict(first_line=low[0], last_line=tail[-1][0],
                aperture_offset=hex(low[1]), virtual_address=hex(high[3] << 32 | (low[3] & ~0xfff)))


def context_save_remap(trace, resources, bind_line, save_line):
    """Check the archived M10's alias and save-slot transitions. No device access."""
    bar3 = int(resources.read_text().splitlines()[3].split()[0], 16)
    # Offsets identify these windows in this capture only.
    first_slot = 0x1a3008
    slots = list(range(first_slot, first_slot + 27 * 8, 8))
    alias_slots = (0xff0738, 0xff0810)
    state = {}
    header_offsets = []
    before = during = None
    checked_restore = False
    with trace.open() as stream:
        for lineno, line in enumerate(stream, 1):
            if lineno == bind_line:
                before = [state.get(slot) for slot in slots]
            if lineno == save_line:
                during = [state.get(slot) for slot in slots]
            parts = line.split()
            if len(parts) < 6 or parts[0] != 'W':
                continue
            offset = int(parts[4], 16) - bar3
            value = int(parts[5], 16)
            if parts[1] == '8' and (offset in alias_slots or
                    first_slot <= offset <= slots[-1] and (offset - first_slot) % 8 == 0):
                state[offset] = value
                if lineno > save_line and offset == slots[-1] and before == [state.get(s) for s in slots]:
                    checked_restore = True
                    break
            if bind_line < lineno < save_line and parts[1] == '4' and offset >> 12 in (0x2e7, 0x302):
                if state.get(alias_slots[0]) != state.get(alias_slots[1]) or not state.get(alias_slots[0]):
                    raise ValueError('Header aliases disagree')
                header_offsets.append(offset & 0xfff)
    if not before or not during or not checked_restore or not header_offsets:
        raise ValueError('Incomplete context-save transition')
    if any(x is None or y is None or not x & 1 or not y & 1 or x >> 4 == y >> 4
           for x, y in zip(before, during)):
        raise ValueError('Expected each valid context slot to change before save')
    if (before[0] >> 4) != (state[alias_slots[0]] >> 4):
        raise ValueError('Original image page and header alias disagree')
    return dict(changed_slots=len(slots), restored=checked_restore,
                header_word_offsets=sorted(set(header_offsets)), header_alias_matches_pre_save_page=True)


def inspect(module, trace, resources):
    _, catalog = decode_catalog(load_emulator(module))
    regions = {region: blob for region, _, _, blob in catalog}
    base, end = (int(field, 16) for field in resources.read_text().splitlines()[0].split()[:2])
    events = parse_trace(trace, base, end)
    pushes = [(i, event) for i, event in enumerate(events)
              if event.kind == 'W' and event.width == 4 and event.offset == 0x409504]
    pairs = [(left, right) for left, right in zip(pushes, pushes[1:])
             if left[1].value == 3 and right[1].value == 9]
    if len(pairs) != 1:
        raise ValueError(f'Expected one bind/save pair, found {len(pairs)}')
    (start, bind), (stop, save) = pairs[0]
    writes = [e for e in events[start + 1:stop] if e.kind == 'W' and e.width == 4]
    bundle = list(struct.iter_unpack('<II', regions[4]))
    context = [(addr, value) for addr, _, value in struct.iter_unpack('<III', regions[5])]
    methods = list(struct.iter_unpack('<II', regions[7]))
    mailboxes = []
    for index, marker in pushes:
        if marker.value not in (0x10, 3, 9):
            continue
        data = events[index - 1]
        if (data.kind, data.width, data.offset) != ('W', 4, 0x409500):
            raise ValueError(f'Missing method data at capture line {marker.line}')
        values = []
        for event in events[index + 1:]:
            if event.offset != 0x409800 or event.kind != 'R' or event.width != 4:
                break
            values.append(event.value)
        mailboxes.append(dict(method=marker.value, line=marker.line, data=hex(data.value), reads=values))
    return dict(trace_sha256=hashlib.sha256(trace.read_bytes()).hexdigest(), mailboxes=mailboxes,
                global_buffers=global_buffers(writes),
                final_context_pointer=final_context_pointer(trace, resources, bind.line, save.line),
                save_remap=context_save_remap(trace, resources, bind.line, save.line),
                context=compare(context, [(e.offset, e.value) for e in writes]),
                bundle=compare(bundle, latched_commands(writes, 0x400200, 0x400204, 0xffffffff)),
                methods=compare(methods, latched_commands(writes, 0x404488, 0x40448c, 0x7fffffff)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('module', 'trace', 'resources'):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    print(json.dumps(inspect(args.module, args.trace, args.resources), indent=2))
