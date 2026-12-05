#!/usr/bin/env python3
"""The producer of GPU_GET_INFO_V2 index 0x11 on the GM107, and what answers it.

The client asks for index `0x11` among the eleven it sends. The original's
producer is `_nv029324rm`'s case block for `0x11`, and it does not read one
chip constant. It reads three GPU-object fields and applies a fixed decision
rule:

    value = byte [GPU+0x5420]              the fallback
    if byte [GPU+0x5471] != 0      -> 1   the capability-present byte
    else if dword [GPU+0x5474] == 4 -> 1   the state code
    else if dword [GPU+0x5474] == 2 -> 0
    else if dword [GPU+0x5474] == 3 -> 0
    else                           -> byte [GPU+0x5420]

The two getter reads go through `_nv030607rm` and `_nv030593rm`, which are
thin wrappers over `_nv033863rm(gpu, 0)`. That routine **computes an address**,
`gpu + 0x5470`, with `lea`; it does not load a pointer. The getters therefore
read `byte [gpu+0x5470+1]` and `dword [gpu+0x5470+4]`.

This tool establishes three things, and keeps them apart:

1. **The decision rule**, by replaying the original's handler with the
   emulator's `_nv030607rm` fixture removed and its inputs varied. The
   getter's return overrides the stored value; the emulator's fixture forced
   that return, and it never wrote `GPU+0x5420`.
2. **Who initializes the three inputs on the GM107 path**, by tracing every
   write that overlaps them from the posted fixture's construction through the
   query, with the writing PC and the receiver.
3. **What the replay can and cannot establish.** The construction trace is an
   observation of the replay, not of a physical M10.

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
from rmapi_binary_emulator import (  # noqa: E402
    HEAP,
    HEAP_SIZE,
    UC_X86_REG_RAX,
    UC_X86_REG_RIP,
)

E = rm.E

# The three inputs of index 0x11, as (offset, length, label).
INPUTS = ((0x5420, 1, "byte[GPU+0x5420]"),
          (0x5471, 1, "byte[GPU+0x5471]"),
          (0x5474, 4, "dword[GPU+0x5474]"))

# The original's case block for 0x11 and the store it ends in.
CASE = 0x105c7c48
VALUE_STORE = 0x105c7b07
GETTER_CALL = 0x105c7c87          # call _nv030607rm
AFTER_GETTER = 0x105c7c8c         # the instruction after it
STATE_CALLS = (0x105c8b17, 0x105c8b2e, 0x105c8b45)   # the three _nv030593rm calls
AFTER_STATE = (0x105c8b1c, 0x105c8b33, 0x105c8b4a)

# _nv031126rm, the producer of the fallback byte, and the test it makes.
FALLBACK_BIT_TEST = 0x105eff57    # test byte ptr [rax + 0x534], 2
FALLBACK_SUCCESSORS = (0x105eff60, 0x105eff68)   # the two arms of that test
FALLBACK_AFTER_CALL = 0x105eff6d  # right after the predicate call
FALLBACK_RETURN = 0x105eff86      # mov eax, r8d, the return

TEXT_LOW = 0x10000000
TEXT_HIGH = 0x10000000 + 0xE7E864


def _name(pc):
    return E.entry_names.get(pc) or E.function_at(pc) or f"pc {pc:#x}"


class ConstructionTrace:
    """Records every heap write, so the three inputs can be filtered afterwards.

    The GPU object is allocated on the fixture heap, so its address is only
    known once the construction has run. Every write is therefore recorded and
    filtered by interval overlap afterwards.
    """

    def __init__(self):
        self.writes = []
        self.handles = []
        self.bit_tests = []

    def install(self):
        self.handles.append(E.cpu.hook_add(UC_HOOK_MEM_WRITE, self._write,
                                            begin=HEAP, end=HEAP + HEAP_SIZE))
        self.handles.append(E.cpu.hook_add(UC_HOOK_CODE, self._bit_test,
                                            begin=FALLBACK_BIT_TEST,
                                            end=FALLBACK_BIT_TEST + 1))
        for successor in FALLBACK_SUCCESSORS:
            self.handles.append(
                E.cpu.hook_add(UC_HOOK_CODE,
                               lambda emu, pc, size, unused, s=successor: self._branch(s),
                               begin=successor, end=successor + 1))

    def remove(self):
        for handle in self.handles:
            E.cpu.hook_del(handle)
        self.handles = []

    def _write(self, emu, access, address, size, value, unused):
        pc = emu.reg_read(UC_X86_REG_RIP) & 0xFFFFFFFF
        self.writes.append((address, size, value & 0xFFFFFFFF, pc))

    def _branch(self, successor):
        if self.bit_tests:
            self.bit_tests[-1]["successor"] = f"0x{successor:x}"

    def _bit_test(self, emu, pc, size, unused):
        """Record the byte the fallback producer tests, and the branch it takes.

        At this instruction the object pointer is in rax and the tested byte is
        at rax+0x534. The branch at 0x105eff5e decides whether the producer
        continues or answers 0.
        """
        obj = emu.reg_read(UC_X86_REG_RAX)
        self.bit_tests.append({
            "pc": f"0x{pc:x}",
            "object": f"0x{obj:x}",
            "tested_byte": f"0x{E.b(obj + 0x534):x}",
            "bit_0x02_set": bool(E.b(obj + 0x534) & 2),
            "successor": None,
        })

    def for_inputs(self, gpu):
        """The writes that overlap one of the three inputs, in write order."""
        found = []
        for address, size, value, pc in self.writes:
            for offset, length, label in INPUTS:
                base = gpu + offset
                # interval overlap: a write may start before the field and reach it
                if address < base + length and base < address + size:
                    found.append({
                        "field": label,
                        "offset": f"0x{address - base:x}",
                        "address": f"0x{address:x}",
                        "size": size,
                        "value": f"0x{value & 0xFFFFFFFF:x}",
                        "pc": f"0x{pc:x}",
                        "function": _name(pc),
                        "writer": "original" if TEXT_LOW <= pc < TEXT_HIGH else "fixture",
                    })
                    break
        return found


def trace_construction():
    """Build the posted fixture and record what writes the three inputs.

    This must run with the emulator's fixtures installed: the paired replay
    removes two of them and does not restore them.
    """
    trace = ConstructionTrace()
    trace.install()
    case, _registers, _bars = m10_fixture(sweep=True)
    gpu = case.gpu
    writes = trace.for_inputs(gpu)
    values = {label: f"0x{E.b(gpu + offset) if length == 1 else E.d(gpu + offset):x}"
              for offset, length, label in INPUTS}
    trace.remove()
    return {"gpu_object": f"0x{gpu:x}", "writes": writes, "values_after": values,
            "fallback_bit_tests": trace.bit_tests,
            "fixtures_installed": sorted(name for name in rm.HOOKS
                                         if name in ("_nv030607rm", "_nv030593rm"))}



def paired_replay():
    """The decision rule, and what the emulator's fixture did to it."""
    case, _registers, _bars = m10_fixture(sweep=True)
    gpu = case.gpu

    state = {"pcs": [], "getter_return": None, "state_returns": []}

    def on_code(emu, pc, size, unused):
        state["pcs"].append(pc)
        if pc == AFTER_GETTER:
            state["getter_return"] = emu.reg_read(UC_X86_REG_RAX) & 0xFF
        elif pc in AFTER_STATE:
            state["state_returns"].append(
                (f"0x{pc:x}", emu.reg_read(UC_X86_REG_RAX) & 0xFFFFFFFF))

    E.cpu.hook_add(UC_HOOK_CODE, on_code, begin=0x105c79e0, end=0x105c9400)

    def unhook(name):
        handle = rm.HOOKS.pop(name)
        E.cpu.hook_del(handle)
        E.handlers.pop(name)

    def query(label, indices=(0x11,)):
        state["pcs"] = []
        state["getter_return"] = None
        state["state_returns"] = []
        before = {"byte[GPU+0x5420]": E.b(gpu + 0x5420),
                  "byte[GPU+0x5471]": E.b(gpu + 0x5471),
                  "dword[GPU+0x5474]": E.d(gpu + 0x5474)}
        block = bytearray([0x5A] * 564)
        struct.pack_into("<I", block, 0, len(indices))
        for position, index in enumerate(indices):
            struct.pack_into("<I", block, 4 + 8 * position, index)
        status, reply = case.control(case.client, case.subdevice, 0x20800102,
                                      params=bytes(block), size=564)
        after = {"byte[GPU+0x5420]": E.b(gpu + 0x5420),
                 "byte[GPU+0x5471]": E.b(gpu + 0x5471),
                 "dword[GPU+0x5474]": E.d(gpu + 0x5474)}
        path = [f"0x{pc:x}" for pc in state["pcs"]
                if 0x105c7c40 <= pc <= 0x105c8b60 or pc == VALUE_STORE]
        return {
            "label": label,
            "status": f"0x{status:x}",
            "value": f"0x{struct.unpack_from('<I', reply, 8)[0]:x}",
            "inputs_before": {k: f"0x{v:x}" for k, v in before.items()},
            "inputs_after": {k: f"0x{v:x}" for k, v in after.items()},
            "getter_return": (None if state["getter_return"] is None
                              else f"0x{state['getter_return']:x}"),
            "state_returns": [[pc, f"0x{value:x}"] for pc, value in state["state_returns"]],
            "path": path,
        }

    cases = []
    cases.append(query("A: the emulator's fixtures are installed"))

    unhook("_nv030607rm")
    cases.append(query("B: only the _nv030607rm fixture is removed; the original's getter runs"))

    unhook("_nv030593rm")
    cases.append(query("C: both fixtures are removed; the original's getters run"))

    # The decision rule, with the inputs varied one at a time.
    def restore():
        E.wb(gpu + 0x5420, 0)
        E.wb(gpu + 0x5471, 0)
        E.wd(gpu + 0x5474, 0)

    restore()
    E.wb(gpu + 0x5471, 1)
    cases.append(query("C with byte[GPU+0x5471] = 1"))
    restore()
    E.wd(gpu + 0x5474, 4)
    cases.append(query("C with dword[GPU+0x5474] = 4"))
    restore()
    E.wd(gpu + 0x5474, 2)
    cases.append(query("C with dword[GPU+0x5474] = 2"))
    restore()
    E.wd(gpu + 0x5474, 3)
    cases.append(query("C with dword[GPU+0x5474] = 3"))
    restore()
    E.wd(gpu + 0x5474, 1)
    cases.append(query("C with dword[GPU+0x5474] = 1"))
    restore()
    E.wb(gpu + 0x5420, 1)
    cases.append(query("C with byte[GPU+0x5420] = 1"))
    restore()
    return cases


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write the evidence as JSON to this path")
    parser.add_argument("--self-test", action="store_true",
                        help="check the established facts and exit")
    args = parser.parse_args()

    # The construction trace runs first: the paired replay removes two of the
    # emulator's fixtures and does not restore them.
    construction = trace_construction()
    cases = paired_replay()
    by_label = {case["label"]: case for case in cases}

    if args.self_test:
        failures = []
        a = by_label["A: the emulator's fixtures are installed"]
        b = by_label["B: only the _nv030607rm fixture is removed; the original's getter runs"]
        c = by_label["C: both fixtures are removed; the original's getters run"]
        if a["value"] != "0x1":
            failures.append(f"A answered {a['value']}, not 0x1")
        if b["value"] != "0x0" or c["value"] != "0x0":
            failures.append(f"B answered {b['value']} and C {c['value']}, not 0x0")
        for case in (a, b, c):
            if case["inputs_before"] != case["inputs_after"]:
                failures.append(f"{case['label']}: the inputs changed during the query")
        if a["getter_return"] != "0x1":
            failures.append("the _nv030607rm fixture did not return 1")
        if b["getter_return"] != "0x0":
            failures.append("the original's getter did not return 0")
        expected = {
            "C with byte[GPU+0x5471] = 1": "0x1",
            "C with dword[GPU+0x5474] = 4": "0x1",
            "C with dword[GPU+0x5474] = 2": "0x0",
            "C with dword[GPU+0x5474] = 3": "0x0",
            "C with dword[GPU+0x5474] = 1": "0x0",
            "C with byte[GPU+0x5420] = 1": "0x1",
        }
        for label, value in expected.items():
            if by_label[label]["value"] != value:
                failures.append(f"{label} answered {by_label[label]['value']}, not {value}")
        if sorted(construction["fixtures_installed"]) != ["_nv030593rm", "_nv030607rm"]:
            failures.append("the construction did not run with the fixtures installed")
        if len(construction["writes"]) != 1:
            failures.append(f"the construction wrote the inputs "
                            f"{len(construction['writes'])} times, not once")
        else:
            write = construction["writes"][0]
            if write["field"] != "byte[GPU+0x5420]" or write["value"] != "0x0":
                failures.append(f"the construction wrote {write['field']} = "
                                f"{write['value']}, not byte[GPU+0x5420] = 0x0")
            if write["pc"] != "0x10601610":
                failures.append(f"the write came from {write['pc']}, not 0x10601610")
        for failure in failures:
            print(f"FAIL {failure}")
        print("self-test:", "ok" if not failures else "failed")
        return 1 if failures else 0

    report = {
        "subject": "GPU_GET_INFO_V2 index 0x11 on the GM107: the decision rule, the "
                   "producer of its inputs, and the boundary of the replay",
        "original_driver": {"sha256": rm.DIGEST},
        "evidence_classes": {
            "decision_rule": "E - the replay of the original's instructions",
            "constructor_writes": "E - the replay of the original's instructions",
            "physical_m10_value": "not established - the replay is not the board",
        },
        "decision_rule": {
            "case_block": f"0x{CASE:x}",
            "value_store": f"0x{VALUE_STORE:x}",
            "steps": [
                "value = byte [GPU+0x5420]",
                "if byte [GPU+0x5471] != 0 -> value = 1",
                "else if dword [GPU+0x5474] == 4 -> value = 1",
                "else if dword [GPU+0x5474] == 2 -> value = 0",
                "else if dword [GPU+0x5474] == 3 -> value = 0",
                "else -> value = byte [GPU+0x5420]",
            ],
            "getters": {
                "_nv030607rm": "0x100ee0f0 - returns byte [gpu+0x5470+1]",
                "_nv030593rm": "0x100ee0c0 - returns dword [gpu+0x5470+4]",
                "_nv033863rm": "0x10abd280 - computes gpu+0x5470 with lea; it does "
                               "not load a pointer from that address",
            },
            "note": "the getter's return overrides the stored value; the emulator's "
                    "_nv030607rm fixture forced that return and never wrote "
                    "GPU+0x5420",
        },
        "paired_replay": cases,
        "construction_trace": {
            "gpu_object": construction["gpu_object"],
            "values_after_construction": construction["values_after"],
            "writes": construction["writes"],
            "fallback_bit_tests": construction["fallback_bit_tests"],
            "fixtures_installed": construction["fixtures_installed"],
            "note": "these are the writes the original's own code made to the three "
                    "inputs while the posted fixture was built. The observed store at "
                    "0x10601610 identifies the fallback writer in this replay; it does "
                    "not establish the initialized value on a physical M10",
        },
        "not_established": [
            "the initialized value of index 0x11 on a physical M10: the construction "
            "trace is an observation of the posted fixture, not of the board",
            "which of the three inputs produces the stock's answer on a physical "
            "board: the stock answered 1 for index 0x11 on a real V100, and the "
            "vector does not say which input produced it",
        ],
    }
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(f"wrote {args.output}")
    else:
        print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
