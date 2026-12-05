#!/usr/bin/env python3
"""Offline replay of the original 580.178.04 GET_VIRTUALIZATION_MODE (0x800289).

`_nv022213rm` answers the device control 0x800289 with an eight-byte reply: a
mode word at offset 0 and the GRID-support byte at offset 4. The three bytes
after it are not written by the handler.

This tool issues the control against the posted Tesla M10 (GM107) fixture and
records the status and both reply words, then repeats it with each of the
handler's mode inputs injected one at a time, so the mapping from the GPU
object's flags to the mode word is observed and not assumed.

Two things this tool does not establish. The GRID-support byte comes from the
OS layer (`os_is_grid_supported`), which the emulator binds to a stub: a zero
there is a fixture binding, not a measurement of the M10. The mode word is a
function of the RM object's own state, which on a real board is set by the
driver's virtualization paths; the fixture's values for those bytes are the
fixture's, not the T620's.

The stock driver's own bare-metal answer is taken from the archived V100
capture as a comparison.

Everything here is emulated from the original binary. No device is touched.
"""
import json
import struct
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import check_rmapi_binary as rm  # noqa: E402
from check_gm107_fb_info import m10_fixture  # noqa: E402

E = rm.E

CMD = 0x800289                 # NV0080_CTRL_CMD_GPU_GET_VIRTUALIZATION_MODE
HANDLER = 0x105d1380           # `_nv022213rm`
MODE2_OFFSET = 0xe00           # GPU byte: mode 2 when non-zero (checked first)
PASSTHRU_OFFSET = 0x4de6       # GPU byte: mode 1 when non-zero
GRID_EXTERNAL = "os_is_grid_supported"
REPLY_SIZE = 8

# The bytes the handler does not write, seeded with distinct non-zero values so
# that a write past byte 4 would be visible.
SENTINELS = bytes([0xA5, 0x5A, 0xC3])
SENTINEL_OFFSET = 5

STOCK_CAPTURE = ROOT / "reports/native-hello-original-580/rea-ioctl-nested-single-gpu.json"


def request_block():
    """The client's eight-byte request: a distinct sentinel in every byte the
    handler must not touch."""
    block = bytearray([0x5A] * REPLY_SIZE)
    block[SENTINEL_OFFSET:SENTINEL_OFFSET + len(SENTINELS)] = SENTINELS
    return bytes(block)


def run_control(case, device, label):
    """Issue 0x800289 on the device and record everything the reply carries."""
    request = request_block()
    status, reply = case.control(case.client, device, CMD,
                                  params=request, size=REPLY_SIZE)
    if reply is None:
        return {"label": label, "status": None, "fault": "the control did not return"}
    word0, word1 = struct.unpack_from("<II", reply, 0)
    return {
        "label": label,
        "status": f"0x{status:x}",
        "reply": reply.hex(),
        "word0": f"0x{word0:x}",
        "word1": f"0x{word1:x}",
        "mode_word": word0,
        "grid_byte": reply[4],
        "tail_bytes_5_7": reply[5:8].hex(),
        "tail_preserved": reply[5:8] == SENTINELS,
        "changed_bytes": [f"{index}:0x{request[index]:x}->0x{reply[index]:x}"
                          for index in range(REPLY_SIZE) if request[index] != reply[index]],
    }


def with_gpu_bytes(case, offsets):
    """Set GPU-object bytes, run the control, restore the bytes."""
    gpu = case.gpu
    saved = {offset: E.b(gpu + offset) for offset in offsets}
    for offset, value in offsets.items():
        E.wb(gpu + offset, value)
    try:
        return run_control(case, case.device, f"injected: {offsets}")
    finally:
        for offset, value in saved.items():
            E.wb(gpu + offset, value)


def grid_override(value):
    """Replace the OS-layer GRID answer for the duration of one control."""
    previous = rm.HOOKS[GRID_EXTERNAL]
    E.cpu.hook_del(previous)
    rm.HOOKS[GRID_EXTERNAL] = E.install(GRID_EXTERNAL, lambda a: value)
    return previous


def grid_restore(previous):
    E.cpu.hook_del(rm.HOOKS[GRID_EXTERNAL])
    rm.HOOKS[GRID_EXTERNAL] = E.install(GRID_EXTERNAL, rm.FIXTURES[GRID_EXTERNAL])


def stock_v100_observations():
    """The stock driver's own 0x800289 replies, from the archived V100 capture.

    This is a comparison from another board and another capture, not the M10's
    answer.
    """
    if not STOCK_CAPTURE.exists():
        return {"available": False, "path": str(STOCK_CAPTURE)}
    document = json.loads(STOCK_CAPTURE.read_text())
    messages = document["normalized_result"]["messages"]
    observations = []
    for message in messages:
        payload = message.get("payload") or {}
        if payload.get("number") != 42:
            continue
        before = payload.get("before")
        after = payload.get("nested_after")
        if not before or not after:
            continue
        request = bytes.fromhex(before)
        reply = bytes.fromhex(after)
        if len(request) < 12 or len(reply) < REPLY_SIZE:
            continue
        if struct.unpack_from("<I", request, 8)[0] != CMD:
            continue
        mode, grid_word = struct.unpack_from("<II", reply, 0)
        observations.append({
            "status": payload.get("result"),
            "mode_word": mode,
            "grid_byte": reply[4],
            "word1": f"0x{grid_word:x}",
            "reply": reply.hex(),
        })
    distinct = sorted({(item["mode_word"], item["grid_byte"]) for item in observations})
    return {
        "available": True,
        "path": str(STOCK_CAPTURE),
        "observations": len(observations),
        "distinct_mode_grid_pairs": [f"mode={mode} grid={grid}" for mode, grid in distinct],
        "sample": observations[:2],
    }


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write the evidence as JSON to this path")
    parser.add_argument("--self-test", action="store_true",
                        help="check this tool's own case expectations")
    args = parser.parse_args()

    case, registers, bars = m10_fixture(sweep=True)
    result, device = case.alloc(case.client, case.client, 0, 0x80,
                                 params=rm.device_params(share=case.client, mode=2))
    assert result == 0, hex(result)
    case.device = device

    gpu = case.gpu
    fixture_bytes = {
        "GPU+0xe00": f"0x{E.b(gpu + MODE2_OFFSET):x}",
        "GPU+0x4de6": f"0x{E.b(gpu + PASSTHRU_OFFSET):x}",
    }

    unmodified = run_control(case, device, "the posted M10 fixture, unmodified")

    previous = grid_override(1)
    try:
        grid_case = run_control(case, device,
                                "injected: the OS layer answers os_is_grid_supported = 1")
    finally:
        grid_restore(previous)

    cases = [
        unmodified,
        with_gpu_bytes(case, {PASSTHRU_OFFSET: 1}),
        with_gpu_bytes(case, {MODE2_OFFSET: 1}),
        with_gpu_bytes(case, {MODE2_OFFSET: 1, PASSTHRU_OFFSET: 1}),
        grid_case,
    ]

    report = {
        "subject": "Original 580.178.04 GET_VIRTUALIZATION_MODE (0x800289) on a GM107 "
                   "fixture: the mode word and the GRID-support byte",
        "original_driver": {"sha256": rm.DIGEST},
        "handler": {"function": "_nv022213rm", "address": hex(HANDLER)},
        "fixture": {
            "board": "Tesla M10 (GM107), PCI 10de:13bd",
            "bars": [f"{address:x}:{size:x}" for address, size in bars],
            "mode_input_bytes": fixture_bytes,
            "note": "the mode input bytes are the fixture's own state; they are not "
                    "read from the board",
        },
        "rules": {
            "grid_byte": "reply offset 4, from the OS layer's os_is_grid_supported()",
            "mode_word": "reply offset 0: 2 if GPU+0xe00 is non-zero, else 1 if "
                         "GPU+0x4de6 is non-zero, else the vGPU-hypervisor paths 3 and 4, "
                         "else 0",
            "precedence": "GPU+0xe00 is tested first, so it wins over GPU+0x4de6",
            "tail": "reply offsets 5..7 are not written by the handler",
            "status": "0x1f (INVALID_ARGUMENT) when the device has no GPU object",
            "names": "the original's code carries no names for the mode values; the "
                     "repo's UVM notes call the mode word 'virtMode' and mark 2 as "
                     "'heavy', which is the UVM structure's classification and not a "
                     "name this control defines",
        },
        "cases": cases,
        "stock_v100_capture": stock_v100_observations(),
    }

    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
        print(f"wrote {args.output}")
    else:
        print(text)

    if args.self_test:
        failures = []
        by_label = {case["label"]: case for case in cases}
        live = cases[0]
        if live["status"] != "0x0":
            failures.append(f"the unmodified fixture status {live['status']}")
        if live["mode_word"] != 0:
            failures.append(f"the unmodified fixture mode word {live['mode_word']}")
        if live["grid_byte"] != 0:
            failures.append(f"the unmodified fixture GRID byte {live['grid_byte']}")
        if live["tail_preserved"] is not True:
            failures.append("the unmodified fixture did not preserve bytes 5..7")
        if live["changed_bytes"] != ["0:0x5a->0x0", "1:0x5a->0x0",
                                     "2:0x5a->0x0", "3:0x5a->0x0",
                                     "4:0x5a->0x0"]:
            failures.append(f"the unmodified fixture changed {live['changed_bytes']}")
        passthru = by_label[f"injected: {{{PASSTHRU_OFFSET}: 1}}"]
        if passthru["mode_word"] != 1:
            failures.append(f"GPU+0x4de6 alone gave mode {passthru['mode_word']}")
        virtual = by_label[f"injected: {{{MODE2_OFFSET}: 1}}"]
        if virtual["mode_word"] != 2:
            failures.append(f"GPU+0xe00 alone gave mode {virtual['mode_word']}")
        both = by_label[f"injected: {{{MODE2_OFFSET}: 1, {PASSTHRU_OFFSET}: 1}}"]
        if both["mode_word"] != 2:
            failures.append(f"both flags gave mode {both['mode_word']}")
        if grid_case["grid_byte"] != 1:
            failures.append(f"the injected GRID answer gave byte {grid_case['grid_byte']}")
        if grid_case["mode_word"] != 0:
            failures.append(f"the injected GRID answer changed the mode to "
                            f"{grid_case['mode_word']}")
        for case in cases:
            if case["tail_preserved"] is not True:
                failures.append(f"{case['label']}: bytes 5..7 were written")
        for failure in failures:
            print(f"FAIL {failure}")
        print("self-test:", "ok" if not failures else "failed")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
