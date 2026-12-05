"""Independently compare a phase-traced native-hello readback with the requested seed."""

import argparse
import json
import re
from pathlib import Path


def compare(log, seed):
    rows = re.findall(r"^cuda readback seed=(\d+) words=\[([^\]\n]+)\]$", log, re.M)
    if len(rows) != 1 or int(rows[0][0]) != seed or not 0 <= seed <= 0xffffffff:
        raise ValueError("expected one readback with the requested 32-bit seed")
    words = rows[0][1].split(", ")
    if len(words) != 64 or any(not re.fullmatch(r"[0-9a-f]{8}", word) for word in words):
        raise ValueError("expected exactly 64 complete hexadecimal words")
    mismatches = [
        i for i, word in enumerate(words)
        if int(word, 16) != (seed ^ ((i * 0x9e3779b9) & 0xffffffff))
    ]
    return {"seed": seed, "words": words, "matched": 64 - len(mismatches),
            "mismatch_indices": mismatches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("seed", type=int)
    args = parser.parse_args()
    result = compare(args.log.read_text(), args.seed)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["matched"] == 64 else 1)
