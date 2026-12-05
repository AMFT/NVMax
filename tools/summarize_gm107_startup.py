#!/usr/bin/env python3
"""Compare one GM107 stock startup MMIO trace with the extracted GR catalog."""

import argparse
import hashlib
import json
from pathlib import Path

PORTS = {
    0x409184: "fecs_inst",
    0x4091C4: "fecs_data",
    0x41A184: "gpccs_inst",
    0x41A1C4: "gpccs_data",
}
CONTROL = {("W", 0x41A100), ("W", 0x409100), ("W", 0x409504), ("R", 0x409800)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("pci_resources", type=Path, help="resource file saved in the same guest")
    parser.add_argument("catalog", type=Path, help="GM107 JSON with role, size and SHA-256 for each region")
    args = parser.parse_args()
    base, end, _ = map(lambda n: int(n, 16), args.pci_resources.read_text().splitlines()[0].split())
    catalog = json.loads(args.catalog.read_text())
    if catalog["chip"] != "GM107" or end - base < max(PORTS):
        parser.error("Expected a GM107 catalog and its guest BAR0 range")

    images = {role: bytearray() for role in PORTS.values()}
    events = []
    markers = []
    with args.trace.open() as stream:
        for line in stream:
            fields = line.split()
            if fields[:1] == ["MARK"] and fields[2:] in (["CUDA_START"], ["CUDA_END"]):
                markers.append(fields[2])
                continue
            if markers != ["CUDA_START"] or fields[:2] not in (["R", "4"], ["W", "4"]):
                continue
            offset = int(fields[4], 16) - base
            value = int(fields[5], 16)
            if fields[0] == "W" and offset in PORTS:
                images[PORTS[offset]].extend(value.to_bytes(4, "little"))
            if (fields[0], offset) in CONTROL:
                events.append([fields[2], fields[0], hex(offset), hex(value)])
    if markers != ["CUDA_START", "CUDA_END"]:
        parser.error("Expected one complete marked CUDA startup")

    results = {}
    for role, data in images.items():
        region, = [r for r in catalog["regions"] if r["role"] == role]
        size = region["size"]
        digest = hashlib.sha256(data[:size]).hexdigest()
        results[role] = {
            "catalog_bytes": size,
            "observed_bytes": len(data),
            "sha256_prefix": digest,
            "catalog_match": len(data) >= size and digest == region["sha256"],
            "nonzero_trailing_bytes": sum(value != 0 for value in data[size:]),
        }
    print(json.dumps({"firmware_transfers": results, "control_events": events}, indent=2))
    return 0 if all(result["catalog_match"] for result in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
