#!/usr/bin/env python3
"""Offline replay of the original 580.178.04 GPU_GET_INFO_V2 (0x20800102) on a GM107.

The client asks for a list of index/value pairs in one 564-byte block. The
original's handler `_nv029324rm` walks the list, produces one value per index
and writes it into the block.

This tool replays the request the CUDA client makes on the M10 (eleven indices),
records the values, and then varies the inputs of the two indices it varies:

* index `0x37` (the debugging capability) follows the GPU's mode-2 state
  (`GPU+0xe00`): the assigned, non-vGPU path writes a literal 1, and the mode-2
  path goes through the per-instance lookup instead;
* index `0x3d` (the dma-buf capability) needs `os_dma_buf_enabled`, a byte the
  OS layer owns, **and** a clear GPU-side predicate.

Those two are the inputs this tool varies. They are not the only indices whose
producers are not chip constants: `0x11` reads `GPU+0x5420`, and the replay
records that byte as zero, so its value is a property of the replayed state
rather than of the chip.

It also records the error ordering: an index above 0x45 answers 0x1f, and the
block the handler had already written is not copied out to the caller.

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
from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE  # noqa: E402
from rmapi_binary_emulator import UC_X86_REG_RIP, UC_X86_REG_RSI  # noqa: E402

E = rm.E

CMD = 0x20800102            # NV2080_CTRL_CMD_GPU_GET_INFO_V2
HANDLER = 0x105c94d0        # `_nv057817rm`, which tail-calls `_nv029324rm`
HANDLER_EXIT = 0x105c7e1b   # the handler's return
VALUE_STORE = 0x105c7b07    # `mov dword ptr [r15 + r12*8 + 8], eax`
BLOCK_SIZE = 564            # the control's reply size

MODE2_OFFSET = 0xe00        # GPU byte: the mode-2 state
GPU_DMA_OBJECT = 0x23c0     # GPU pointer: the object with the dma-buf predicate
GPU_DMA_BYTE = 0x232        # the predicate byte inside that object
DMA_OS_SYMBOL = "os_dma_buf_enabled"

# The indices the CUDA client asks for on the M10, in the client's order.
CLIENT_INDICES = [0x11, 0x22, 0x27, 0x2a, 0x37, 0x3b, 0x3c, 0x3d, 0x2d, 0x3a, 0x44]
INVALID_INDEX = 0x46        # one above the last valid index (0x45)

SENTINEL = 0x5A


class Recorder:
    """Observes the handler's writes into the caller's block."""

    def __init__(self):
        self.entries = 0
        self.params = None
        self.kernel = None
        self.writes = []
        self.write_hook = None
        self.hooks = []

    def attach(self):
        def on_entry(emu, pc, size, unused):
            self.entries += 1
            self.params = emu.reg_read(UC_X86_REG_RSI)
            self.writes = []

            def on_write(emu, access, address, size, value, unused2):
                self.writes.append({"offset": address - self.params, "size": size,
                                     "value": f"0x{value & 0xFFFFFFFF:x}",
                                     "pc": f"0x{emu.reg_read(UC_X86_REG_RIP) & 0xFFFFFFFF:x}"})

            self.write_hook = E.cpu.hook_add(UC_HOOK_MEM_WRITE, on_write,
                                             begin=self.params, end=self.params + BLOCK_SIZE)

        def on_exit(emu, pc, size, unused):
            if self.params is not None:
                self.kernel = E.read(self.params, BLOCK_SIZE)
            if self.write_hook is not None:
                E.cpu.hook_del(self.write_hook)
                self.write_hook = None

        self.hooks.append(E.cpu.hook_add(UC_HOOK_CODE, on_entry,
                                         begin=HANDLER, end=HANDLER + 1))
        self.hooks.append(E.cpu.hook_add(UC_HOOK_CODE, on_exit,
                                         begin=HANDLER_EXIT, end=HANDLER_EXIT + 1))

    def detach(self):
        for hook in self.hooks:
            E.cpu.hook_del(hook)
        self.hooks = []
        if self.write_hook is not None:
            E.cpu.hook_del(self.write_hook)
            self.write_hook = None


def build_request(indices):
    """The client's block: the count, then the (index, value) pairs."""
    block = bytearray([SENTINEL] * BLOCK_SIZE)
    struct.pack_into("<I", block, 0, len(indices))
    for position, index in enumerate(indices):
        struct.pack_into("<I", block, 4 + 8 * position, index)
    return bytes(block)


def run_control(case, recorder, indices, label):
    """Issue 0x20800102 and record the status, the values and the writes."""
    recorder.entries = 0
    recorder.kernel = None
    recorder.writes = []
    request = build_request(indices)
    status, reply = case.control(case.client, case.subdevice, CMD,
                                  params=request, size=BLOCK_SIZE)
    kernel = recorder.kernel
    user_values = [struct.unpack_from("<I", reply, 8 + 8 * position)[0]
                   for position in range(len(indices))]
    kernel_values = ([struct.unpack_from("<I", kernel, 8 + 8 * position)[0]
                      for position in range(len(indices))] if kernel else None)
    return {
        "label": label,
        "status": f"0x{status:x}",
        "handler_entries": recorder.entries,
        "indices": [f"0x{index:x}" for index in indices],
        "user_values": [f"0x{value:x}" for value in user_values],
        "kernel_values": ([f"0x{value:x}" for value in kernel_values]
                          if kernel_values is not None else None),
        "user_buffer_unchanged": reply == request,
        "kernel_buffer_unchanged": (kernel == request) if kernel is not None else None,
        "handler_writes": recorder.writes,
    }


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write the evidence as JSON to this path")
    parser.add_argument("--self-test", action="store_true",
                        help="check this tool's own case expectations")
    args = parser.parse_args()

    case, registers, bars = m10_fixture(sweep=True)
    gpu = case.gpu
    recorder = Recorder()
    recorder.attach()

    dma_slot = E.externals[DMA_OS_SYMBOL]
    cases = [run_control(case, recorder, CLIENT_INDICES,
                         "the client's eleven indices, unmodified")]

    saved_dma = E.b(dma_slot)
    E.wb(dma_slot, 1)
    cases.append(run_control(case, recorder, CLIENT_INDICES,
                             f"injected: {DMA_OS_SYMBOL} = 1"))
    dma_object = E.allocate(0x400)
    saved_pointer = E.q(gpu + GPU_DMA_OBJECT)
    E.wb(dma_object + GPU_DMA_BYTE, 1)
    E.wq(gpu + GPU_DMA_OBJECT, dma_object)
    cases.append(run_control(case, recorder, CLIENT_INDICES,
                             f"injected: {DMA_OS_SYMBOL} = 1 and the GPU-side "
                             "dma-buf predicate set"))
    E.wb(dma_slot, saved_dma)
    E.wq(gpu + GPU_DMA_OBJECT, saved_pointer)
    cases.append(run_control(case, recorder, CLIENT_INDICES,
                             f"injected: {DMA_OS_SYMBOL} back to {saved_dma}"))

    saved_mode2 = E.b(gpu + MODE2_OFFSET)
    E.wb(gpu + MODE2_OFFSET, 1)
    cases.append(run_control(case, recorder, CLIENT_INDICES,
                             "injected: GPU+0xe00 = 1 (the mode-2 state)"))
    E.wb(gpu + MODE2_OFFSET, saved_mode2)

    cases.append(run_control(case, recorder, [0x11, INVALID_INDEX],
                             "a valid index, then an invalid one"))
    cases.append(run_control(case, recorder, [INVALID_INDEX, 0x11],
                             "an invalid index, then a valid one"))
    recorder.detach()

    report = {
        "subject": "Original 580.178.04 GPU_GET_INFO_V2 (0x20800102) on a GM107 fixture: "
                   "the producers of the CUDA client's eleven indices and the error "
                   "ordering",
        "original_driver": {"sha256": rm.DIGEST},
        "handler": {"function": "_nv057817rm -> _nv029324rm", "address": hex(HANDLER),
                    "value_store": hex(VALUE_STORE)},
        "fixture": {
            "board": "Tesla M10 (GM107), PCI 10de:13bd",
            "bars": [f"{address:x}:{size:x}" for address, size in bars],
        },
        "rules": {
            "request": "count at offset 0, then (index, value) pairs; the index word's "
                       "low 24 bits are the index and its bits 24..30 are a 7-bit field "
                       "checked against GPU+0x4dd8",
            "count_check": "count - 1 must not exceed 0x45, else 0x1f",
            "index_check": "an index above 0x45 answers 0x1f",
            "value": "each value is written into the block at 8 + 8 * position by the "
                     "store at 0x105c7b07, as the list is walked",
            "0x37": "1 on the assigned, non-vGPU path (the literal at 0x105c891e); the "
                    "mode-2 path (GPU+0xe00 non-zero) goes through the per-instance "
                    "lookup _nv030741rm instead",
            "0x3d": "1 when os_dma_buf_enabled is non-zero and _nv030868rm(GPU) is zero; "
                    "os_dma_buf_enabled is OS-owned data the RM object only references",
        },
        "cases": cases,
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
        base = cases[0]
        expected = ["0x1", "0x0", "0x0", "0x0", "0x1", "0x0", "0x0", "0x0",
                    "0x0", "0x0", "0x0"]
        if base["status"] != "0x0":
            failures.append(f"the baseline status {base['status']}")
        if base["user_values"] != expected:
            failures.append(f"the baseline values {base['user_values']}")
        if base["handler_entries"] != 1:
            failures.append(f"the baseline ran the handler {base['handler_entries']} times")
        if len(base["handler_writes"]) != len(CLIENT_INDICES):
            failures.append(f"{len(base['handler_writes'])} writes for "
                            f"{len(CLIENT_INDICES)} indices")
        dma_on = by_label[f"injected: {DMA_OS_SYMBOL} = 1"]
        if dma_on["user_values"][CLIENT_INDICES.index(0x3d)] != "0x1":
            failures.append("the dma-buf capability did not follow the OS byte")
        dma_blocked = by_label[f"injected: {DMA_OS_SYMBOL} = 1 and the GPU-side "
                              "dma-buf predicate set"]
        if dma_blocked["user_values"][CLIENT_INDICES.index(0x3d)] != "0x0":
            failures.append("the GPU-side dma-buf predicate did not clear the capability")
        dma_off = by_label[f"injected: {DMA_OS_SYMBOL} back to {saved_dma}"]
        if dma_off["user_values"][CLIENT_INDICES.index(0x3d)] != "0x0":
            failures.append("the dma-buf capability did not follow the OS byte back")
        mode2 = by_label["injected: GPU+0xe00 = 1 (the mode-2 state)"]
        if mode2["user_values"][CLIENT_INDICES.index(0x37)] != "0x0":
            failures.append("index 0x37 did not follow the mode-2 state")
        if base["user_values"][CLIENT_INDICES.index(0x37)] != "0x1":
            failures.append("index 0x37 is not 1 on the assigned, non-vGPU path")
        for label in ("a valid index, then an invalid one",
                      "an invalid index, then a valid one"):
            record = by_label[label]
            if record["status"] != "0x1f":
                failures.append(f"{label}: status {record['status']}")
            if record["user_buffer_unchanged"] is not True:
                failures.append(f"{label}: the caller saw the handler's block")
        partial = by_label["a valid index, then an invalid one"]
        if partial["kernel_buffer_unchanged"] is not False:
            failures.append("the handler's block did not keep the partial write")
        if partial["kernel_values"] != ["0x1", "0x5a5a5a5a"]:
            failures.append(f"the handler's block holds {partial['kernel_values']}")
        for failure in failures:
            print(f"FAIL {failure}")
        print("self-test:", "ok" if not failures else "failed")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
