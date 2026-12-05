"""Decode queue positions observed in the archived stock or standalone guest log."""
import argparse
import collections
import json
import re
from pathlib import Path


def stock(path, receipt):
    proof = json.loads(receipt.read_text())
    mapping = proof["userd_mapping"]
    start = 0xe0000000000 + int(mapping["bar1_offset"], 16)
    rows = {}
    previous = None
    with path.open() as stream:
        for line, text in enumerate(stream, 1):
            fields = text.split()
            if line == mapping["line"]:
                assert fields[0] == "MAP" and int(fields[3], 16) == start
                mapping_id = fields[2]
            if line <= mapping["line"] or not fields:
                continue
            if fields[0] == "UNMAP" and fields[2] == mapping_id:
                break
            if fields[0] != "R" or fields[1] != "4" or fields[3] != mapping_id:
                continue
            offset = int(fields[4], 16) - start
            if not 0 <= offset <= mapping["size"] - 4:
                continue
            channel, register = divmod(offset, 512)
            value = int(fields[5], 16)
            if register == 0x88 and previous and previous[:2] == (line - 1, channel):
                rows.setdefault(channel, []).append(dict(line=line, get=value, put=previous[2]))
            previous = (line, channel, value) if register == 0x8c else None
    return rows


def standalone(path):
    notes = re.compile(r'\[\s*([\d.]+)\].*bringup note 4d51000([1-7]) ([0-9a-f]+)')
    samples = collections.defaultdict(dict)
    current = None
    for text in path.read_text(errors="replace").splitlines():
        match = notes.search(text)
        if not match:
            continue
        timestamp, kind, word = match.groups()
        value = int(word, 16)
        if kind == "1":
            sample, channel, runlist = value >> 16, value & 4095, (value >> 12) & 15
            current = samples[sample].setdefault(channel, dict(runlist=runlist, time=timestamp))
        elif current is not None:
            key = {"2": "get", "3": "put", "4": "error_at_word",
                   "5": "bar1_get", "6": "bar1_put", "7": "bar1_status"}[kind]
            if key in current and current[key] != value:
                raise ValueError("conflicting repeated sample")
            current[key] = value
    return samples


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--stock-instance", type=Path)
    args = parser.parse_args()
    result = stock(args.log, args.stock_instance) if args.stock_instance else standalone(args.log)
    if not result:
        parser.error("no queue observations found")
    print(json.dumps(result, indent=2))
