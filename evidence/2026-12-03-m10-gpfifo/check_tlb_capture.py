"""Summarize GM107 invalidate triggers, directory selectors and the next MMIO access."""

import argparse
import collections
import json
from pathlib import Path


def summarize(lines, base):
    previous = None
    pending = None
    rows = collections.Counter()
    for line in lines:
        fields = line.split()
        if not fields or fields[0] not in ("R", "W"):
            continue
        op = (fields[0], int(fields[1]), int(fields[4], 16) - base, int(fields[5], 16))
        if pending is not None:
            trigger, selected = pending
            ack = hex(op[3]) if op[:3] == ("R", 4, 0x100c80) else "other access"
            rows[trigger, selected, ack] += 1
            pending = None
        if op[:3] == ("W", 4, 0x100cbc):
            selected = (hex(previous[3] & 0xf) if previous is not None
                        and previous[:3] == ("W", 4, 0x100cb8) else "absent")
            pending = (hex(op[3]), selected)
        previous = op
    if pending is not None:
        raise ValueError("capture ended immediately after a trigger")
    return [{"trigger": t, "preceding_directory_low_nibble": d, "following_status": a, "count": n}
            for (t, d, a), n in sorted(rows.items())]


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("trace", type=Path)
    p.add_argument("pci_resources", type=Path)
    args = p.parse_args()
    base, limit, *_ = map(lambda word: int(word, 16),
                          args.pci_resources.read_text().splitlines()[0].split())
    if limit - base + 1 != 0x1000000:
        p.error("expected the captured 16 MiB BAR0")
    with args.trace.open() as stream:
        print(json.dumps(summarize(stream, base), indent=2))
