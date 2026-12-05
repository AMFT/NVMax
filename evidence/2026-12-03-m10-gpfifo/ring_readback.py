"""Compare private channel instance words with the same guest's CUDA allocations."""
import argparse
import json
import re
import struct
from pathlib import Path


def compare(client, console):
    requests = {}
    for handle, payload in re.findall(
        r"^alloc-in cls=0xa16f .*? handle=(0x[0-9a-f]+) .*?bytes=([0-9a-f]+)$",
        client, re.MULTILINE,
    ):
        va, entries = struct.unpack_from("<QI", bytes.fromhex(payload), 8)
        assert va not in requests and entries > 0
        requests[va] = (handle, entries)

    notes = re.findall(r"\[\s*([\d.]+)\].*?bringup note 4d52([\da-f]{4}) ([\da-f]{8})", console)
    seen = set()
    values = []
    for note in notes:
        if note not in seen:  # Guest console may be reproduced at the end of the log.
            seen.add(note)
            values.append((int(note[1], 16), int(note[2], 16)))

    if not requests or len(values) != 4 * len(requests):
        raise ValueError("incomplete channel requests or instance readbacks")
    result = []
    for index in range(0, len(values), 4):
        ring_lo, ring_hi, user_lo, user_hi = values[index:index + 4]
        assert [r[0] for r in (ring_lo, ring_hi, user_lo, user_hi)] == [0x48, 0x4c, 8, 12]
        va = ring_lo[1] | ((ring_hi[1] & 0xff) << 32)
        handle, entries = requests.pop(va)
        assert ring_hi[1] >> 16 == entries.bit_length() - 1 and entries & (entries - 1) == 0
        assert user_lo[1] & 511 == 0 and user_hi[1] <= 0xff
        userd = user_lo[1] | (user_hi[1] << 32)
        result.append(dict(handle=handle, ring_va=hex(va), entries=entries, userd_vram=hex(userd)))
    assert len({r["userd_vram"] for r in result}) == len(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("console", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.client.read_text(), args.console.read_text(errors="replace")), indent=2))
