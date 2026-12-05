"""Exercise a candidate writer offline, with synthetic inputs and captured stock MMIO."""
import argparse
import json
from collections import Counter
from pathlib import Path

from rmapi_binary_emulator import DIGEST, Emulator


def replay():
    emu = Emulator()
    gpu = emu.allocate(0x5000)
    registers = {}
    events = []

    def read(args):
        address = args[3]
        value = registers[address]
        events.append(('read', hex(address), hex(value)))
        return value

    def write(args):
        address, value = args[3:5]
        assert address in registers
        events.append(('write', hex(address), hex(value)))
        registers[address] = value
        return 0

    emu.install('_nv053907rm', read)
    emu.install('_nv053912rm', write)
    rows = []
    for selector, value in [(10, 0x99), (10, 0x9c), (9, 0x99)]:
        registers.update({0x10eb10: 0x190001f4, 0x10eb14: 0})
        events.clear()
        rc = emu.call('_nv051333rm', gpu, 0, selector, 0x1f4, value)
        expected = [('write', '0x10eb10', '0x190001f4'),
                    ('write', '0x10eb14', hex(0x80000000 | value))]
        if selector == 10:
            assert rc == 0 and [e for e in events if e[0] == 'write'] == expected
        else:
            assert rc == 0x2c and not events
        rows.append(dict(selector=selector, supplied_low_bits=hex(value),
                         status=hex(rc), operations=events.copy()))
    return rows


def capture(trace, bar):
    direct = Counter()
    payload_writes = Counter()
    first_status = None
    latch = []
    with trace.open() as f:
        for number, line in enumerate(f, 1):
            fields = line.split()
            if len(fields) < 6 or fields[0] not in ('R', 'W'):
                continue
            op = fields[0]
            address = int(fields[4], 16)
            value = int(fields[5], 16)
            if address <= bar + 0x10eb17 and address + int(fields[1]) > bar + 0x10eb14:
                direct[op] += 1
            if op == 'W' and value in (0x80000099, 0x8000009c):
                payload_writes[hex(value)] += 1
            if op == 'R' and address == bar + 0x1100 and first_status is None:
                first_status = dict(line=number, value=hex(value))
            if op == 'R' and address == bar + 0x9084:
                latch.append(dict(line=number, value=hex(value)))
    return dict(direct_reads=direct['R'], direct_writes=direct['W'],
                full_payload_writes_any_address=dict(payload_writes),
                first_bus_status=first_status, observed_address_latch=latch)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('mmio', type=Path)
    ap.add_argument('resources', type=Path)
    args = ap.parse_args()
    bar = int(args.resources.read_text().split()[0], 16)
    print(json.dumps(dict(original_sha256=DIGEST, candidate='_nv051333rm',
                          synthetic_cases=replay(), stock_capture=capture(args.mmio, bar)),
                     indent=2))
