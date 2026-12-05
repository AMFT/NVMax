"""Recover the freshly written entries immediately preceding each archived GM107 submit."""
import json
import sys
from pathlib import Path


def decode(path):
    writes = {}
    last_page = None
    result = []
    for line, raw in enumerate(path.open(), 1):
        row = raw.split()
        if len(row) < 6 or row[0] != "W":
            continue
        address, value = (int(word, 16) for word in row[4:6])
        # Guest BAR3 writes used to construct the alternate list before the flush.
        if 0xe0010000000 <= address < 0xe0011000000 and row[1] == "4":
            page = address & ~4095
            offset = address - page
            if page != last_page or offset == 0:
                writes.clear()
            writes[offset] = value
            last_page = page
        if address != 0xfd002274:
            continue
        count = value & 0xfffff
        channels, groups = [], []
        for index in range(count):
            first = writes[8 * index]
            if first & (1 << 13):
                groups.append([first & 4095, first >> 26])
            else:
                assert first < 4096 and writes[8 * index + 4] != 0
                channels.append(first)
        if groups:
            assert sum(n for _, n in groups) == len(channels)
        result.append(dict(line=line, runlist=value >> 20, channels=channels, groups=groups))
        writes.clear()
        last_page = None
    return result


if __name__ == "__main__":
    submits = decode(Path(sys.argv[1]))
    assert len(submits) == 27
    for row in submits:
        assert row["runlist"] in (0, 4)
        assert bool(row["groups"]) == (row["runlist"] == 0 and bool(row["channels"]))
    print(json.dumps(submits, separators=(",", ":")))
