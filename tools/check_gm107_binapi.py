#!/usr/bin/env python3
"""Offline replay of the original 580.178.04 BinaryApi license query (0x20810108).

The client allocates an object of class `0x2081` (`NV2081_BINAPI`) under the
subdevice and sends the 992-byte control `0x0108` on it. The original's handler
`_nv017850rm` resolves the GPU from that object and tail-calls `_nv029325rm`,
which writes a flag byte, an entry count and a trailing byte into the caller's
block.

This tool issues the control against the posted Tesla M10 (GM107) fixture with a
sentinel in every byte of the 992-byte request, so that the offsets the handler
writes are visible and the bytes it does not write are provably untouched. It
repeats the control with the passthrough property (`GPU+0x4de6`) set and the
mode-2 state (`GPU+0xe00`) clear.

The fixture's GPU object is fabricated, so the entry count it produces is the
fixture's, not the M10's.

Everything here is emulated from the original binary. No device is touched.
"""
import json
import struct
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import check_rmapi_binary as rm  # noqa: E402
from check_gm107_fb_info import m10_fixture  # noqa: E402

E = rm.E

CMD = 0x20810108              # NV2081_BINAPI, command 0x0108
CLASS_BINARY_API = 0x2081
HANDLER = 0x100c0940          # `_nv017850rm`
BODY = 0x100ee120             # `_nv029325rm`
ENTRIES = 0x100ed500          # the producer `_nv029325rm` calls
BLOCK_SIZE = 992              # the control's reply size
PASSTHRU_OFFSET = 0x4de6      # GPU byte: the passthrough property
MODE2_OFFSET = 0xe00          # GPU byte: the mode-2 state

FLAG_OFFSET = 0x00            # the flag byte
COUNT_OFFSET = 0x84           # the entry count (u32)
TRAILING_OFFSET = 0x3d8       # the trailing byte

# A distinct non-zero value in every byte, so any write is visible.
SENTINELS = bytes((index * 7 + 3) & 0xFF for index in range(BLOCK_SIZE))


def request_block():
    return bytes(SENTINELS)


def run_control(case, binapi, label):
    """Issue 0x20810108 and record every byte whose value differs from the request.

    A byte that differs was written. A byte that matches the request may have been
    written with the same value, so this reports the changed offsets, not the
    written ones.
    """
    request = request_block()
    status, reply = case.control(case.client, binapi, CMD,
                                  params=request, size=BLOCK_SIZE)
    if reply is None:
        return {"label": label, "status": None, "fault": "the control did not return"}
    modified = [(offset, request[offset], reply[offset])
                for offset in range(BLOCK_SIZE) if request[offset] != reply[offset]]
    return {
        "label": label,
        "status": f"0x{status:x}",
        "block_size": BLOCK_SIZE,
        "modified_bytes": len(modified),
        "modified_offsets": [f"0x{offset:x}" for offset, _old, _new in modified],
        "modified_values": [f"0x{new:x}" for _offset, _old, new in modified],
        "flag_byte": f"0x{reply[FLAG_OFFSET]:x}",
        "entry_count": struct.unpack_from("<I", reply, COUNT_OFFSET)[0],
        "trailing_byte": f"0x{reply[TRAILING_OFFSET]:x}",
        "untouched_bytes": BLOCK_SIZE - len(modified),
        "reply_head": reply[:8].hex(),
        "reply_count_field": reply[COUNT_OFFSET:COUNT_OFFSET + 4].hex(),
    }


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write the evidence as JSON to this path")
    parser.add_argument("--self-test", action="store_true",
                        help="check this tool's own case expectations")
    args = parser.parse_args()

    case, registers, bars = m10_fixture(sweep=True)
    result, binapi = case.alloc(case.client, case.subdevice, 0, CLASS_BINARY_API,
                                 params=bytes(4))
    assert result == 0, hex(result)

    gpu = case.gpu
    unmodified = run_control(case, binapi, "the posted M10 fixture, unmodified")

    saved = {offset: E.b(gpu + offset) for offset in (PASSTHRU_OFFSET, MODE2_OFFSET)}
    E.wb(gpu + PASSTHRU_OFFSET, 1)
    E.wb(gpu + MODE2_OFFSET, 0)
    try:
        passthru = run_control(case, binapi,
                               "injected: GPU+0x4de6 = 1 (passthrough), GPU+0xe00 = 0")
    finally:
        for offset, value in saved.items():
            E.wb(gpu + offset, value)

    report = {
        "subject": "Original 580.178.04 BinaryApi license query (0x20810108) on a GM107 "
                   "fixture: the bytes the reply carries",
        "original_driver": {"sha256": rm.DIGEST},
        "handler": {"function": "_nv017850rm", "address": hex(HANDLER),
                    "body": {"function": "_nv029325rm", "address": hex(BODY)},
                    "entries_producer": {"function": "_nv029325rm's callee",
                                         "address": hex(ENTRIES)}},
        "fixture": {
            "board": "Tesla M10 (GM107), PCI 10de:13bd",
            "bars": [f"{address:x}:{size:x}" for address, size in bars],
            "note": "the fixture's GPU object is fabricated; its entry count is the "
                    "fixture's, not the M10's",
        },
        "rules": {
            "handler": "_nv017850rm resolves the GPU from the BinaryApi object "
                       "([rdi+0x128] -> +0xf0 -> +0x158 -> +0xe0) and tail-calls "
                       "_nv029325rm(GPU, params)",
            "reply": "params[0] = the flag byte, params[0x84] = the entry count (u32), "
                     "params[0x3d8] = the trailing byte; the entries start at 0x8e, the "
                     "local stride is 0x110 and the caller's is 0x118, and each entry "
                     "carries a 0x7f-byte payload copied by memcpy; the rest of the "
                     "992-byte block is not written",
            "entries": "the producer tests the resolved object's +0x60: when it is "
                       "zero the producer returns the no-entries shape; the count the "
                       "handler copies out is the local buffer's +0x84",
        },
        "cases": [unmodified, passthru],
    }

    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
        print(f"wrote {args.output}")
    else:
        print(text)

    if args.self_test:
        failures = []
        for case_record in report["cases"]:
            if case_record["status"] != "0x0":
                failures.append(f"{case_record['label']}: status {case_record['status']}")
            if case_record["modified_bytes"] != 6:
                failures.append(f"{case_record['label']}: "
                                f"{case_record['modified_bytes']} modified bytes")
            if case_record["modified_offsets"] != ["0x0", "0x84", "0x85", "0x86",
                                                    "0x87", "0x3d8"]:
                failures.append(f"{case_record['label']}: modified at "
                                f"{case_record['modified_offsets']}")
            if case_record["flag_byte"] != "0x0":
                failures.append(f"{case_record['label']}: flag byte "
                                f"{case_record['flag_byte']}")
            if case_record["entry_count"] != 0:
                failures.append(f"{case_record['label']}: entry count "
                                f"{case_record['entry_count']}")
            if case_record["trailing_byte"] != "0x0":
                failures.append(f"{case_record['label']}: trailing byte "
                                f"{case_record['trailing_byte']}")
            if case_record["untouched_bytes"] != BLOCK_SIZE - 6:
                failures.append(f"{case_record['label']}: "
                                f"{case_record['untouched_bytes']} untouched bytes")
        if passthru["modified_offsets"] != unmodified["modified_offsets"]:
            failures.append("the passthrough property changed the reply")
        for failure in failures:
            print(f"FAIL {failure}")
        print("self-test:", "ok" if not failures else "failed")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
