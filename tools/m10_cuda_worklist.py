#!/usr/bin/env python3
"""Group candidate RM controls for offline testing using an archived stock CUDA run.

The reference is a Volta run with the same libcuda version. Its API phases and
ordering help prioritize tests, but neither its values nor its required controls
are authoritative for Maxwell. This command opens no devices.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import struct

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "reports/native-hello-original-580/rea-ioctl-phases-v2.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client_log", type=Path, help="standalone observer log with paired in/out records")
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    args = parser.parse_args()
    seen = [int(m[1], 16) for m in re.finditer(
        r"^out seq=\d+ cmd=(0x[0-9a-fA-F]+) ", args.client_log.read_text(), re.MULTILINE)]
    if not seen:
        parser.error("no completed RM controls found in the standalone client log")
    reference = json.loads(args.reference.read_text())["normalized_result"]
    if reference["messages_truncated"]:
        parser.error("incomplete reference capture")
    phases = {}
    for message in reference["messages"]:
        event = message.get("payload") or {}
        if event.get("request") != 0xc020462a or event.get("result") != 0:
            continue
        command, = struct.unpack_from("<I", bytes.fromhex(event["before"]), 8)
        phase = event.get("synchronous_api") or "(unattributed)"
        phases.setdefault(phase, Counter())[command] += 1
    print(f"Standalone: {len(seen)} completed calls, {len(set(seen))} distinct commands.")
    print("Reference commands absent from this standalone trace (candidates, not missing implementations):")
    for phase, commands in phases.items():
        candidates = [hex(cmd) for cmd in commands if cmd not in seen]
        print(f"{phase}: {len(candidates)} of {len(commands)} distinct; " + ", ".join(candidates))


if __name__ == "__main__":
    main()
