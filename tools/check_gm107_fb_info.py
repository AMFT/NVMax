#!/usr/bin/env python3
"""Offline replay of the original 580.178.04 FB_GET_INFO_V2 handler on a GM107 fixture.

The client asks for `count` indices in one block; the original's handler
`_nv057667rm` answers each index from a different producer. This tool executes
the original's own code on a fixture and records, per index, which producer ran,
what value it produced, and whether the reply buffer was written at all.

Three producers are observed:
  * the KernelMemorySystem method the handler calls first, which fills slots
    itself and returns the mask of the slots still outstanding;
  * the handler's own per-index switch;
  * the re-dispatch of 0x20801303 to the GPU's FB-info service, whose reply is
    copied back into the parameter block.

Everything here is emulated from the original binary. No device is touched.
"""
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import check_rmapi_binary as rm  # noqa: E402
from unicorn import UC_HOOK_MEM_WRITE  # noqa: E402
from rmapi_binary_emulator import (  # noqa: E402
    UC_HOOK_CODE, UC_X86_REG_R12, UC_X86_REG_R8, UC_X86_REG_R9, UC_X86_REG_RBP,
    UC_X86_REG_R13, UC_X86_REG_RCX, UC_X86_REG_RDI, UC_X86_REG_R14, UC_X86_REG_RIP,
    UC_X86_REG_RSI, UC_X86_REG_RAX,
)

E = rm.E

# The original's FB_GET_INFO_V2 handler and the sites this tool observes.
FB_HANDLER = 0x104bf190
FB_ENTRY = 0x104bf190
FB_EXIT = 0x104bf203           # `mov eax, r12d`: the status the handler returns
PHASE1_CALL = 0x104bf342        # KernelMemorySystem method: fills slots, returns the mask
PHASE1_AFTER = 0x104bf347
PHASE3_CALL = 0x104bfe57        # re-dispatch of 0x20801303 to the GPU's FB-info service
PHASE3_AFTER = 0x104bfe5c

# The three producers the handler's own switch offers for index 0x08.
PATH_U = 0x104c07f1             # min(read_u64(A+0x828), read_u64(A+0x840))*1024 - read_u32(B+0x450)
FLAG_TEST = 0x104bff10          # `cmp byte ptr [r13 + 0x92b], 0`: the guard before the pointer test
ZERO_BRANCH = 0x104bf45f        # the zero-result branch the flag test selects
PATH_A = 0x104c0600             # _nv035547rm: the byte count at obj+0x70, then >> 10
PATH_B = 0x104bff37             # _nv051455rm: a 64-bit quantity, then >> 10
CACHED_BRANCH = 0x104bff1e      # `cmp qword ptr [rbp+0x58], 0`: the cached-pointer test
PREPASS_GUARD = 0x104bf5e0      # the index 7/8 prepass: the two skip guards live here
PREPASS_CALL = 0x104bf606       # the `call _nv041776rm` the guards protect
FB_INFO_SERVICE = 0x104bfe57    # the re-dispatch of 0x20801303 to the GPU's service
AFTER_BUILDER = 0x104bfe0b      # right after the call at 0x104bfe06: its return value
STATUS_1A = 0x104c097c          # `mov r12d, 0x1a`: the builder-NULL path
SERVICE_POINTER = 0x4298        # GPU+0x4298: the FB-info service's function pointer
FB_GATE = 0xe00                 # GPU+0xe00: the flag that gates the service re-dispatch

# The request block the client sends: {count u32, (index u32, value u32) * count}.
# The nested capture declares 1028 bytes (4 + 128 * 8).
BLOCK_SIZE = 1028

# The injected-conversion experiment runs alone; see conversion_experiment_in_its_own_process.
CONVERSION_ONLY = "--conversion-only"


def sentinel(index, position):
    """A distinct per-slot sentinel, so a partially written slot is identifiable."""
    return 0x5A000000 | ((index & 0xFF) << 8) | (position & 0xFF)


def build_request(indices, count=None):
    """The client's request block: count, then interleaved (index, value) pairs."""
    block = bytearray([0x5A] * BLOCK_SIZE)
    struct.pack_into("<I", block, 0, len(indices) if count is None else count)
    for position, index in enumerate(indices):
        struct.pack_into("<I", block, 4 + 8 * position, index)
        struct.pack_into("<I", block, 8 + 8 * position, sentinel(index, position))
    return bytes(block)


def changed_words(before, after):
    """The 4-byte words that differ between two buffers."""
    out = []
    for offset in range(0, min(len(before), len(after)), 4):
        old = struct.unpack_from("<I", before, offset)[0]
        new = struct.unpack_from("<I", after, offset)[0]
        if old != new:
            out.append({"offset": offset, "before": f"0x{old:x}", "after": f"0x{new:x}"})
    return out


class Recorder:
    """Observes the handler's producers and every write into its parameter block."""

    def __init__(self):
        self.events = []
        self.hooks = []
        self.write_hook = None
        self.params = None
        self.count = None
        self.entered = False
        self.exited = False
        self.phase1_target = None
        self.phase3_target = None
        self.phase1_mask_before = None
        self.phase1_mask_after = None
        self.phase1_status = None
        self.phase3_status = None
        self.writes = []
        self.kernel_snapshot = None
        self.status = None
        self.path = None
        self.path_inputs = {}
        self.prepass_guard = None
        self.builder_return = None
        self.status_1a_path = False
        self.gpu_0x92b = None
        self.flag_base = None
        self.gpu = None

    @staticmethod
    def name_of(address):
        if address is None:
            return None
        return E.entry_names.get(address) or E.function_at(address)

    def _hook(self, address, callback):
        def run(emu, pc, size, unused):
            callback(emu)
        self.hooks.append(E.cpu.hook_add(UC_HOOK_CODE, run, begin=address, end=address))

    def attach(self, gpu=None):
        self.gpu = gpu

        def on_entry(emu):
            self.params = emu.reg_read(UC_X86_REG_RSI)
            self.count = E.d(self.params)
            self.entered = True
            self.events.append({"event": "handler-entry", "params": self.params,
                                "count": self.count})

            def on_write(emu, access, address, size, value, unused):
                if self.exited:
                    return
                self.writes.append({"address": address - self.params, "size": size,
                                    "value": value,
                                    "pc": emu.reg_read(UC_X86_REG_RIP) & 0xFFFFFFFF})
            self.write_hook = E.cpu.hook_add(UC_HOOK_MEM_WRITE, on_write,
                                             begin=self.params,
                                             end=self.params + BLOCK_SIZE)

        def on_phase1(emu):
            self.phase1_target = emu.reg_read(UC_X86_REG_RAX)
            rbp = emu.reg_read(UC_X86_REG_RBP)
            self.phase1_mask_before = E.q(rbp + 0x88)
            self.events.append({"event": "phase1-call", "target": self.phase1_target,
                                "name": self.name_of(self.phase1_target),
                                "params": emu.reg_read(UC_X86_REG_R9),
                                "mask_before": self.phase1_mask_before})

        def on_phase1_after(emu):
            rbp = emu.reg_read(UC_X86_REG_RBP)
            self.phase1_status = emu.reg_read(UC_X86_REG_RAX) & 0xFFFFFFFF
            self.phase1_mask_after = E.q(rbp + 0x88)
            self.events.append({"event": "phase1-return", "status": self.phase1_status,
                                "mask_after": self.phase1_mask_after})

        def on_phase3(emu):
            self.phase3_target = emu.reg_read(UC_X86_REG_RAX)
            self.events.append({"event": "phase3-call", "target": self.phase3_target,
                                "name": self.name_of(self.phase3_target),
                                "object": emu.reg_read(UC_X86_REG_RDI),
                                "command": emu.reg_read(UC_X86_REG_RCX),
                                "request": emu.reg_read(UC_X86_REG_R8),
                                "size": emu.reg_read(UC_X86_REG_R9)})

        def on_phase3_after(emu):
            self.phase3_status = emu.reg_read(UC_X86_REG_RAX) & 0xFFFFFFFF
            self.events.append({"event": "phase3-return", "status": self.phase3_status})

        def on_exit(emu):
            # The hook fires before `mov eax, r12d`, so the status is still in R12D.
            self.status = emu.reg_read(UC_X86_REG_R12) & 0xFFFFFFFF
            self.exited = True
            if self.params is not None:
                self.kernel_snapshot = E.read(self.params, BLOCK_SIZE)
            self.events.append({"event": "handler-exit", "status": self.status})

        def on_path_u(emu):
            rbp = emu.reg_read(UC_X86_REG_RBP)
            obj_a = E.q(rbp + 0x18)
            obj_b = E.q(rbp + 0x28)
            self.path = "U"
            self.path_inputs = {
                "gpu_0x1ed0_0x828": E.q(obj_a + 0x828),
                "gpu_0x1ed0_0x840": E.q(obj_a + 0x840),
                "gpu_0x1ec8_0x450": E.d(obj_b + 0x450),
                "formula": "min(MS+0x828, MS+0x840) * 1024 - KMS+0x450",
            }
            self.events.append({"event": "path", "path": "U", "inputs": self.path_inputs})

        def on_path_a(emu):
            rbp = emu.reg_read(UC_X86_REG_RBP)
            obj = E.q(rbp + 8)
            self.path = "A"
            self.path_inputs = {"object": hex(obj), "object_0x70": E.q(obj + 0x70),
                                "formula": "(obj+0x70) >> 10"}
            self.events.append({"event": "path", "path": "A", "inputs": self.path_inputs})

        def on_path_b(emu):
            rbp = emu.reg_read(UC_X86_REG_RBP)
            obj = E.q(rbp + 8)
            self.path = "B"
            self.path_inputs = {"object": hex(obj),
                                "object_0x128": E.q(obj + 0x128),
                                "formula": "_nv051455rm(read_u64(obj+0x128), &out); "
                                           "value = out >> 10"}
            self.events.append({"event": "path", "path": "B", "inputs": self.path_inputs})

        def on_flag_test(emu):
            # `cmp byte ptr [r13 + 0x92b], 0`: the base is R13, which holds the GPU
            # object; R14 holds the per-slot pointer here.
            r13 = emu.reg_read(UC_X86_REG_R13)
            self.flag_base = r13
            self.gpu_0x92b = E.b(r13 + 0x92b)
            self.events.append({"event": "flag-test", "r13": r13,
                                "base_is_gpu": r13 == self.gpu,
                                "gpu_0x92b": self.gpu_0x92b})

        def on_zero_branch(emu):
            self.path = "0"
            self.path_inputs = {"formula": "the zero-result branch, no producer ran"}
            self.events.append({"event": "path", "path": "0", "inputs": self.path_inputs})

        def on_after_builder(emu):
            # The helper at 0x104bfe06 receives the buffer built by the original and
            # returns a pointer; this is its return value.
            self.builder_return = emu.reg_read(UC_X86_REG_RAX)
            self.events.append({"event": "builder-return",
                                "value": self.builder_return})

        def on_status_1a(emu):
            self.status_1a_path = True
            self.events.append({"event": "status-1a-path"})

        def on_prepass_guard(emu):
            rbp = emu.reg_read(UC_X86_REG_RBP)
            r14 = emu.reg_read(UC_X86_REG_R14)
            self.prepass_guard = {"r14b": r14 & 0xFF, "rbp_0x14": E.d(rbp + 0x14),
                                  "reached_call": False}
            self.events.append({"event": "prepass-guard", **self.prepass_guard})

        def on_prepass_call(emu):
            self.prepass_guard["reached_call"] = True
            self.events.append({"event": "prepass-reached-call"})

        def on_memory_probe(name):
            """Record whether the prepass reached a memory-system producer.

            These two are the only way the cached pointer at [rbp+0x58] can become
            non-NULL, so their absence explains the NULL branch without inference.
            """
            def callback(emu):
                self.events.append({"event": "prepass-call", "function": name})
            return callback

        self._hook(FB_ENTRY, on_entry)
        self._hook(PHASE1_CALL, on_phase1)
        self._hook(PHASE1_AFTER, on_phase1_after)
        self._hook(PHASE3_CALL, on_phase3)
        self._hook(PHASE3_AFTER, on_phase3_after)
        self._hook(FB_EXIT, on_exit)
        self._hook(PATH_U, on_path_u)
        self._hook(PATH_A, on_path_a)
        self._hook(PATH_B, on_path_b)
        self._hook(FLAG_TEST, on_flag_test)
        self._hook(ZERO_BRANCH, on_zero_branch)
        self._hook(AFTER_BUILDER, on_after_builder)
        self._hook(STATUS_1A, on_status_1a)
        self._hook(PREPASS_GUARD, on_prepass_guard)
        self._hook(PREPASS_CALL, on_prepass_call)
        self._hook(E.by_name["_nv041776rm"], on_memory_probe("_nv041776rm"))
        self._hook(E.by_name["_nv041783rm"], on_memory_probe("_nv041783rm"))

    def detach(self):
        for hook in self.hooks:
            E.cpu.hook_del(hook)
        self.hooks = []
        if self.write_hook is not None:
            E.cpu.hook_del(self.write_hook)
            self.write_hook = None


def slot_writes(recorder, indices):
    """Group the recorded writes by the parameter slot they landed in."""
    out = []
    for position, index in enumerate(indices):
        target = 8 + 8 * position
        hits = [write for write in recorder.writes
                if write["address"] < target + 4 and target < write["address"] + write["size"]]
        out.append({
            "index": f"0x{index:x}",
            "slot": target,
            "sentinel": f"0x{sentinel(index, position):x}",
            "writes": [{"value": f"0x{write['value']:x}", "pc": f"0x{write['pc']:x}",
                        "writer": recorder.name_of(write["pc"])} for write in hits],
        })
    return out


def run_case(case, indices, label, count=None):
    """Issue one FB_GET_INFO_V2 control and return everything observed."""
    recorder = Recorder()
    recorder.attach(case.gpu)
    block = build_request(indices, count)
    fault = None
    try:
        status, reply = case.control(case.client, case.subdevice, 0x20801303,
                                      params=block, size=BLOCK_SIZE)
    except RuntimeError as error:
        # The original's own code faulted in the emulator (an unmapped read): that is
        # a producer's precondition failing, and it is a result, not a tool failure.
        fault = str(error)
        status, reply = None, None
    recorder.detach()
    kernel = recorder.kernel_snapshot
    kernel_values = None
    if kernel is not None:
        kernel_values = {f"0x{index:x}":
                         f"0x{struct.unpack_from('<I', kernel, 8 + 8 * position)[0]:x}"
                         for position, index in enumerate(indices)}
    user_values = None
    if reply is not None:
        user_values = {f"0x{index:x}":
                       f"0x{struct.unpack_from('<I', reply, 8 + 8 * position)[0]:x}"
                       for position, index in enumerate(indices)}
    return {
        "label": label,
        "declared_count": len(indices) if count is None else count,
        "indices": [f"0x{index:x}" for index in indices],
        "status": None if status is None else f"0x{status:x}",
        "handler_status": (f"0x{recorder.status:x}" if recorder.status is not None
                           else None),
        "handler_entered": recorder.entered,
        "fault": fault,
        "kernel_values": kernel_values,
        "user_values": user_values,
        "kernel_buffer_unchanged": None if kernel is None else kernel == block,
        "user_buffer_unchanged": None if reply is None else reply == block,
        "parameter_writes": len(recorder.writes),
        "kernel_vs_user": (changed_words(kernel, reply)
                           if kernel is not None and reply is not None else None),
        "user_vs_request": (changed_words(block, reply) if reply is not None else None),
        "slots": slot_writes(recorder, indices),
        "producer_path": recorder.path,
        "producer_inputs": recorder.path_inputs,
        "prepass_calls": [event["function"] for event in recorder.events
                          if event["event"] == "prepass-call"],
        "prepass_guard": recorder.prepass_guard,
        "gpu_0x92b": recorder.gpu_0x92b,
        "flag_base_is_gpu": (recorder.flag_base == case.gpu
                             if recorder.flag_base is not None else None),
        "builder_return": recorder.builder_return,
        "status_1a_path": recorder.status_1a_path,
        "phase1": {"target": recorder.phase1_target,
                   "name": recorder.name_of(recorder.phase1_target),
                   "status": recorder.phase1_status,
                   "mask_before": recorder.phase1_mask_before,
                   "mask_after": recorder.phase1_mask_after},
        "phase3": {"target": recorder.phase3_target,
                   "name": recorder.name_of(recorder.phase3_target),
                   "status": recorder.phase3_status},
        "events": recorder.events,
    }


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------

M10_EVIDENCE = Path("/Users/<user>/Documents/minimax-access/t620-m10-bounds-evidence/mmio")
M10_PCI_HEADER = Path("/Users/<user>/Documents/minimax-access/m10-gr-bringup/"
                       "m10-pci-header.bin")


def m10_fixture(sweep=True):
    """The M10 (GM107) fixture from the archived guest's own BAR0 trace and PCI header."""
    from check_gm107_class_db import load_registers

    registers, bars = load_registers(M10_EVIDENCE / "stock-guest-mmio.trace",
                                     M10_EVIDENCE / "guest-pci-resources",
                                     M10_PCI_HEADER)
    pci = dict(domain=0, bus=1, slot=0, function=0, vendor=0x10DE, device=0x13BD,
               subsystem_vendor=0x10DE, subsystem=0x1160, irq=0, bars=bars)
    case = rm.GpuSequence("gm107-fb-info", registers, pci=pci)
    if sweep:
        # The base PreInit reads only the offsets the M10's own trace carries.
        case.sweep(captured=registers)
    case.initialized(1)
    result, client = case.alloc(0, 0, 0, 0)
    assert result == 0, hex(result)
    result, device = case.alloc(client, client, 0, 0x80,
                                 params=rm.device_params(share=client, mode=2))
    assert result == 0, hex(result)
    # Subdevice number 0: NV2080_ALLOC_PARAMETERS { subDeviceId }.
    result, subdevice = case.alloc(client, device, 0, 0x2080, params=bytes(4))
    assert result == 0, hex(result)
    case.device = device
    case.client = client
    case.subdevice = subdevice
    return case, registers, bars


def object_owners(case):
    """The GPU objects the index-8 producers read, by pointer value."""
    gpu = case.gpu
    return {
        "gpu": hex(gpu),
        "gpu_0x1ed0": hex(E.q(gpu + 0x1ed0)),
        "gpu_0x1ec8": hex(E.q(gpu + 0x1ec8)),
        "gpu_0x1fc8": hex(E.q(gpu + 0x1fc8)),
    }


def class_rows(case):
    """The original's own class-descriptor rows, as the class-database checker takes them."""
    base, count = E.q(case.gpu + 0xD90), E.d(case.gpu + 0xD98)
    return [struct.unpack("<II", E.read(base + 8 * index, 8)) for index in range(count)]


def conversion_experiment():
    """Injected conversion evidence: force the cached-pointer branch and see the producer.

    This is NOT a measurement of the M10's answer. The branch at `0x104bff1e` tests
    whether the cached pointer at `[rbp+0x58]` is NULL; a hook writes a pointer into
    that slot (and into the slot the producers read) just before the test, so the
    handler takes the branch it takes when the cached pointer is present. The seeded
    byte count is 32 GiB, so the reply shows the conversion and the branch only.
    """
    case, _registers, _bars = m10_fixture(sweep=True)
    obj = E.allocate(0x1000)
    E.wq(obj + 0x70, 32 << 30)               # 32 GiB in bytes
    fired = []

    def force(emu, pc, size, unused):
        fired.append(pc)
        rbp = emu.reg_read(UC_X86_REG_RBP)
        E.wq(rbp + 0x58, obj)                # the cached pointer the branch tests
        E.wq(rbp + 8, obj)                   # the object the producers read

    hook = E.cpu.hook_add(UC_HOOK_CODE, force, begin=CACHED_BRANCH, end=CACHED_BRANCH)
    try:
        result = run_case(case, [0x08], "injected conversion: cached pointer supplied")
    finally:
        E.cpu.hook_del(hook)
    result["hook_fired"] = len(fired)
    result["seeded_bytes"] = 32 << 30
    result["slots_written"] = ["[rbp+0x58] (the pointer the branch tests)",
                               "[rbp+8] (the object paths A and B read)"]
    result["note"] = ("both slots are written by the hook, so this run does not "
                       "establish their natural provenance or their equality")
    return result


def conversion_experiment_in_its_own_process():
    """Run the conversion experiment in a separate process and return its record.

    The experiment replaces a fixture, and the emulator's hook set does not survive
    that in one process, so it runs alone.
    """
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), CONVERSION_ONLY],
        capture_output=True, text=True, env=os.environ)
    if completed.returncode != 0:
        return {"error": completed.stderr[-2000:]}
    return json.loads(completed.stdout)


def late_error_experiment():
    """A late error on the service path, after the switch has already written a slot.

    The handler's switch answers index 0x08 and leaves the unsupported index 0x99
    outstanding, so the FB-info service path still has work to do. That path is gated
    on GPU+0xe00, which is closed in the default M10 fixture; opening it in the
    fixture is the only change here. The error itself is the original's own: the
    service-buffer builder `_nv030693rm` returns NULL in this fixture and the handler
    takes the 0x1a path at 0x104c0972, after the switch had written slot 8. The record
    compares the handler's parameter buffer at exit with the user's buffer.
    """
    case, _registers, _bars = m10_fixture(sweep=True)
    gpu = case.gpu
    # The gate: the low word must be non-zero and bits 8..31 must be non-zero.
    E.wd(gpu + FB_GATE, 0x0000FF01)
    result = run_case(case, [0x08, 0x99],
                      "late error on the service path (the GPU+0xe00 gate opened)")
    result["gate_opened"] = f"0x{E.d(gpu + FB_GATE):x}"
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        help="write the evidence as JSON to this path")
    parser.add_argument("--no-sweep", action="store_true",
                        help="build the fixture without the base PreInit sweep")
    parser.add_argument("--self-test", action="store_true",
                        help="check this tool's own case expectations")
    parser.add_argument(CONVERSION_ONLY, action="store_true",
                        help="run only the injected-conversion experiment and print it")
    args = parser.parse_args()

    if args.conversion_only:
        print(json.dumps(conversion_experiment(), indent=2))
        return 0

    case, registers, bars = m10_fixture(sweep=not args.no_sweep)
    # Snapshot the fixture's metadata before any other experiment resets the emulator.
    owners = object_owners(case)
    rows = len(class_rows(case))

    cases = [
        run_case(case, [0x08], "the client's request: count=1, index 0x08"),
        run_case(case, [0x08, 0x99], "index 0x08 with an unsupported index after it"),
        run_case(case, [0x99, 0x08], "unsupported index before index 0x08"),
        run_case(case, [], "declared count 0", count=0),
        run_case(case, [], "declared count 129", count=129),
    ]
    selection = conversion_experiment_in_its_own_process()
    late = late_error_experiment()

    report = {
        "subject": "Original 580.178.04 FB_GET_INFO_V2 (0x20801303) on a GM107 fixture: "
                   "the producer of index 0x08 and the reply-buffer semantics",
        "original_driver": {"sha256": rm.DIGEST},
        "handler": {"function": "_nv057667rm", "address": hex(FB_HANDLER)},
        "fixture": {
            "board": "Tesla M10 (GM107), PCI 10de:13bd",
            "bars": [f"{address:x}:{size:x}" for address, size in bars],
            "base_preinit_sweep": not args.no_sweep,
            "class_descriptor_rows": rows,
            "objects": owners,
        },
        "paths": {
            "slots": "tested = read_u64(rbp+0x58) is the pointer the branch tests; "
                     "obj = read_u64(rbp+8) supplies the operand to paths A and B. "
                     "They are distinct slots; the injected experiment made them equal "
                     "and did not show that they are naturally equal.",
            "guard": "the branch is reached only if the GPU+0x92b test at 0x104bff10 "
                     "does not select the zero-result branch; a zero reply does not by "
                     "itself establish a zero from the cached-field formula",
            "U": "0x104c07f1: min(read_u64(A+0x828), read_u64(A+0x840)) * 1024 "
                 "- read_u32(B+0x450), in KiB, where A = read_u64(GPU+0x1ed0) and "
                 "B = read_u64(GPU+0x1ec8); selected when the cached pointer at "
                 "[rbp+0x58] is NULL. That branch is not an initialization test.",
            "A": "0x104c0600: the caller loads obj = read_u64(rbp+8) into RDI, "
                 "so _nv035547rm(obj, &out) reads the byte count itself at "
                 "[rdi+0x70]; the reply is out >> 10 (shr rax, 0xa at "
                 "0x104c0630, a byte count to KiB). The shr rdi, 0x2a at "
                 "0x104c061e shifts by 42 and is a threshold test, not the "
                 "conversion.",
            "B": "0x104bff37: _nv051455rm(read_u64(obj+0x128), &out); value = out >> 10. "
                 "A static alternative: not executed on this fixture.",
        },
        "cases": cases,
        "injected_conversion_experiment": selection,
        "late_error_experiment": late,
    }

    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
        print(f"wrote {args.output}")
    else:
        print(text)

    if args.self_test:
        failures = []
        live = cases[0]
        if live["handler_entered"] is not True:
            failures.append("the handler was not entered for the client's request")
        if live["status"] != "0x0":
            failures.append(f"client request status {live['status']}")
        if live["producer_path"] != "U":
            failures.append(f"producer path {live['producer_path']}")
        if live["user_values"]["0x8"] != "0x0":
            failures.append(f"index 0x08 value {live['user_values']['0x8']}")
        if live["parameter_writes"] != 1:
            failures.append(f"{live['parameter_writes']} parameter writes")
        for record in cases[3:]:
            if record["handler_entered"] is not True:
                failures.append(f"{record['label']}: handler not entered")
            if record["handler_status"] != "0x1f":
                failures.append(f"{record['label']}: status {record['handler_status']}")
            if record["parameter_writes"] != 0:
                failures.append(f"{record['label']}: "
                                f"{record['parameter_writes']} parameter writes")
            if record["kernel_buffer_unchanged"] is not True:
                failures.append(f"{record['label']}: the handler buffer changed")
            if record["user_buffer_unchanged"] is not True:
                failures.append(f"{record['label']}: the user buffer changed")
        if "error" in selection:
            failures.append(f"the conversion experiment failed: {selection['error']}")
        elif selection["hook_fired"] < 1:
            failures.append("the injected-conversion hook never fired")
        elif selection["producer_path"] != "A":
            failures.append(f"injected conversion path {selection['producer_path']}")
        elif selection["user_values"]["0x8"] != "0x2000000":
            failures.append(f"injected conversion value {selection['user_values']['0x8']}")
        if "error" in late:
            failures.append(f"the late-error experiment failed: {late['error']}")
        else:
            if late["handler_status"] != "0x1a":
                failures.append(f"late-error status {late['handler_status']}")
            if late["kernel_values"]["0x8"] != "0x0":
                failures.append(f"late-error first slot {late['kernel_values']['0x8']}")
            if late["parameter_writes"] != 2:
                failures.append(f"late-error parameter writes {late['parameter_writes']}")
            if late["user_buffer_unchanged"] is not True:
                failures.append("the late error still copied the buffer out")
            if late["builder_return"] != 0:
                failures.append(f"builder return {late['builder_return']:#x}")
            if late["status_1a_path"] is not True:
                failures.append("the 0x1a path was not taken")
        for failure in failures:
            print(f"FAIL {failure}")
        print("self-test:", "ok" if not failures else "failed")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
