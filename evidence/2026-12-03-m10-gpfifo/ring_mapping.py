"""Correlate channel rings and directory pointers with observed system-memory mapping readbacks."""
import argparse
import json
import re
from pathlib import Path

from ring_readback import compare


def mapping_report(client, console):
    rings = compare(client, console)
    notes = re.findall(r"bringup note (4d55001[12]) ([0-9a-f]{8})", console)
    dirs = [(int(high, 16) << 32) | (int(low, 16) & ~4095)
            for (ltag, low), (htag, high) in zip(notes, notes[1:])
            if (ltag, htag) == ("4d550011", "4d550012")]
    roots = set(dirs)
    if len(roots) != 1 or len(dirs) != len(rings):
        raise ValueError("expected one verified directory shared by the channels in this trial")
    root = roots.pop()
    mappings = set()
    for fields in re.findall(r"Maxwell sysmem table readback root=(\w+) va=(\w+) bytes=(\w+) verified=(\w+)", console):
        observed_root, va, size, verified = (int(item, 0) for item in fields)
        if observed_root == root and size and verified == size:
            mappings.add((va, va + size))
    for ring in rings:
        start = int(ring["ring_va"], 16)
        end = start + ring["entries"] * 8
        covered = start
        for first, last in sorted(mappings):
            if first <= covered < last:
                covered = min(end, last)
            if covered == end:
                break
        ring["ring_bytes"] = end - start
        ring["contiguous_verified_bytes"] = covered - start
    return {"directory": hex(root), "verified_ranges": [[hex(a), hex(b)] for a,b in sorted(mappings)],
            "rings": rings}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("console", type=Path)
    args = parser.parse_args()
    print(json.dumps(mapping_report(args.client.read_text(), args.console.read_text(errors="replace")), indent=2))
