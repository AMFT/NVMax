"""Decode class 0x40 input and reply pairs from mm-video-allocation-observer.c."""

import argparse
import json
import re
import struct
from pathlib import Path

# The 128-byte allocation class layout in rmapi/memory.rs, Params::read.
FIELDS = {
    "owner": (0, "I"), "kind": (4, "I"), "flags": (8, "I"),
    "attr": (24, "I"), "attr2": (28, "I"), "format": (32, "I"),
    "compression": (36, "I"), "zcull": (40, "I"),
    "range_lo": (48, "Q"), "range_hi": (56, "Q"), "size": (64, "Q"),
    "alignment": (72, "Q"), "offset": (80, "Q"), "limit": (88, "Q"),
    "address": (96, "Q"), "space": (108, "I"), "internal": (112, "I"),
}
RECORD = re.compile(
    r"video-(in|out|error) handle=(\S+) size=(\d+) status=(\S+) bytes=([0-9a-f]{256})"
)


def decode(lines):
    pending = {}
    pairs = []
    for line in lines:
        if not line.startswith("video-"):
            continue
        match = RECORD.fullmatch(line.rstrip())
        if not match:
            raise ValueError("missing or incomplete 128-byte allocation record")
        phase, handle, size, status, raw = match.groups()
        if int(size) not in (0, 128):
            raise ValueError("unexpected allocation size")
        data = bytes.fromhex(raw)
        fields = {name: struct.unpack_from("<" + fmt, data, offset)[0]
                  for name, (offset, fmt) in FIELDS.items()}
        if phase == "in":
            if handle in pending:
                raise ValueError(f"ambiguous overlapping allocations for {handle}")
            pending[handle] = (data, fields)
        else:
            if handle not in pending:
                raise ValueError(f"missing input for {handle}")
            before, request = pending.pop(handle)
            pairs.append(dict(handle=handle, phase=phase, rm_status=int(status, 0),
                              request=request, reply=fields,
                              changed_bytes=[i for i in range(128) if before[i] != data[i]]))
    if pending or not pairs:
        raise ValueError("capture has no complete set of allocation pairs")
    return pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(decode(args.log.read_text().splitlines()), indent=2))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
