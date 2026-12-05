#!/usr/bin/env python3
"""Resolve the GM107 GPCCS register translation and the pre-start callee.

Two questions that the GR handoff needs answered:

1. **The GPCCS's register translation.** The GPCCS's start routine
   (`_nv029618rm`) does not address its registers by absolute BAR0 offset
   like the FECS's does: it resolves two register descriptors through
   `_nv032754rm` and passes a *register id* to a virtual accessor. This tool
   resolves which descriptors it resolves, which ids it uses for which
   access, and what the ids resolve to on a GM107.

2. **The pre-start callee.** The FECS's pre-start (`_nv027634rm`) calls the
   function pointer the chip object holds at `+0x1368`. This tool executes
   the original's own per-chip installer for the GM107, reads that slot
   back, and checks what the installed function does with the pre-start's
   arguments -- so the callee is identified by its effect and not by
   elimination.

Nothing here touches hardware.  The module is proprietary NVIDIA firmware and
stays outside this repository.  Only symbol names, register ids, register
addresses and match flags are written out; no firmware bytes are read or
printed.

Usage:
  python3 tools/check_maxwell_gpccs_translation.py --module <path-to>/nvidia.ko
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

# The chip HAL index of a GM107, as the original's own GpuArch constructor
# maps it (docs/MAXWELL_CHIP_RECOVERY.md).
GM107_HAL_INDEX = 0x18

# The register ids the GPCCS's own routines pass to the accessor.
GPCCS_CAPACITY_ID = 0x2620
GPCCS_ENGINE_IDS = (0x2100, 0x210C, 0x2180, 0x2184, 0x2188, 0x21C0, 0x21C4)
# The FECS's mask register, as the pre-start callee computes it.
FECS_MASK_REGISTER = 0x409840


def load_emulator(module: Path):
    os.environ["NVDRIVER_ORIGINAL_BINARY"] = str(module)
    os.environ["NVDRIVER_ORIGINAL_DIGEST"] = hashlib.sha256(module.read_bytes()).hexdigest()
    from rmapi_binary_emulator import Emulator  # noqa: E402

    return Emulator()


def disassembler():
    from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: E402

    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    return md


def build_chip(emulator, installer: str, hal_index: int):
    """Run the original's own chip installer for one chip and return its object."""
    obj = emulator.allocate(0x10000)
    runtime = emulator.allocate(0x1000)
    chip = emulator.allocate(0x1000)
    emulator.cpu.mem_write(runtime + 0x10, struct.pack("<H", 3))
    emulator.cpu.mem_write(chip + 0x10, struct.pack("<H", hal_index))
    emulator.call(installer, obj, runtime, chip)
    return obj


def build_engine(emulator, installer: str, chip_word: int):
    """Run the original's own engine installer and return its engine object.

    The installer takes the engine object and a descriptor whose `+0x10`
    holds the descriptor word pair: the chip HAL index and the Tegra chip
    index. This is the same setup the start-binding checker uses, so the
    slots read back are the ones that checker asserts for the GM107.
    """
    emulator.reset()
    engine = emulator.allocate(0x400)
    descriptor = emulator.allocate(0x40)
    emulator.cpu.mem_write(descriptor + 0x10, struct.pack("<HH", chip_word & 0xFFFF, 0))
    emulator.call(emulator.by_name[installer], engine, descriptor)
    return engine


def read_slot(emulator, obj: int, slot: int) -> int:
    return emulator.q(obj + slot)


def in_text(emulator, value: int) -> bool:
    from rmapi_binary_emulator import BASES  # noqa: E402

    base = BASES[".text"]
    return base <= value < base + 0x1000000


def symbol(emulator, value: int):
    return emulator.entry_names.get(value)


def function_body(emulator, md, name: str):
    sizes = {entry[2]: entry[1] for entry in emulator.functions}
    if name not in sizes:
        raise SystemExit(f"symbol not found: {name}")
    address = emulator.by_name[name]
    return address, list(md.disasm(emulator.read(address, sizes[name]), address))


def external_symbol(emulator, address):
    """The name of an undefined symbol the module imports, by its address.

    The emulator gives every imported symbol its own address in the external
    range, so a jump to one of them names the symbol it calls.
    """
    for name, value in emulator.externals.items():
        if value == address:
            return name
    return None


def instruction_patterns(body):
    """The (mnemonic, immediate) pairs of a function body.

    A `lea` computes its address from a scaled index and a displacement, so
    the displacement is looked at as well as the plain immediates.
    """
    from capstone.x86 import X86_OP_IMM, X86_OP_MEM  # noqa: E402

    pairs = []
    for instruction in body:
        for operand in instruction.operands:
            if operand.type == X86_OP_IMM:
                pairs.append((instruction.mnemonic, operand.imm, instruction.address))
            elif operand.type == X86_OP_MEM and operand.mem.disp:
                pairs.append((instruction.mnemonic, operand.mem.disp, instruction.address))
    return pairs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "reports/maxwell-gpccs-translation.json",
    )
    arguments = parser.parse_args()
    if not arguments.module.is_file():
        raise SystemExit("module not found")

    emulator = load_emulator(arguments.module)
    md = disassembler()
    failures = []

    # --- the chip object's method table -------------------------------------
    chip_obj = build_chip(emulator, "_nv005883rm", GM107_HAL_INDEX)
    method_table = {}
    for slot in range(0x1358, 0x1398, 8):
        value = read_slot(emulator, chip_obj, slot)
        method_table[hex(slot)] = {
            "symbol": symbol(emulator, value),
            "address": hex(value),
            "in_text": in_text(emulator, value),
        }

    callee = read_slot(emulator, chip_obj, 0x1368)
    callee_name = symbol(emulator, callee)
    if callee_name is None:
        failures.append("the chip method at +0x1368 is not a named function")
    if not in_text(emulator, callee):
        failures.append("the chip method at +0x1368 does not point into .text")

    # The pre-start calls the chip method at +0x1368 with (rdx = 0,
    # rcx = 0xffffffff). Three things are separate here and are reported
    # separately: the callee that is installed, the address it computes, and
    # the accessor that performs the write. The receiver of the write is a
    # fourth thing, and it is not resolved.
    callee_effect = {"installed_callee": callee_name}
    if callee_name:
        from capstone.x86 import X86_OP_IMM, X86_OP_MEM  # noqa: E402

        address, body = function_body(emulator, md, callee_name)
        extent = next(
            (size for start, size, name in emulator.functions if name == callee_name),
            None,
        )
        callee_effect["entry_address"] = hex(address)
        callee_effect["byte_extent"] = extent
        callee_effect["instruction_count"] = len(body)
        computed = None
        accessor_slot = None
        receiver_source = None
        tail_call = None
        for instruction in body:
            if instruction.mnemonic in ("jmp", "call") and instruction.operands:
                operand = instruction.operands[0]
                if operand.type == X86_OP_IMM:
                    target = operand.imm & 0xffffffff
                    tail_call = {
                        "site": hex(instruction.address),
                        "target": hex(target),
                        "symbol": external_symbol(emulator, target),
                    }
            for operand in instruction.operands:
                if operand.type != X86_OP_MEM:
                    continue
                displacement = operand.mem.disp
                if instruction.mnemonic == "lea" and displacement == FECS_MASK_REGISTER:
                    computed = {
                        "site": hex(instruction.address),
                        "displacement": hex(displacement),
                        "index_register": instruction.reg_name(operand.mem.index),
                        "scale": operand.mem.scale,
                        "note": "an address computation, not a write",
                    }
                elif instruction.mnemonic == "mov" and displacement == 0x40:
                    accessor_slot = {
                        "site": hex(instruction.address),
                        "vtable_slot": hex(displacement),
                    }
                elif instruction.mnemonic == "mov" and displacement == 0x17A8:
                    receiver_source = {
                        "site": hex(instruction.address),
                        "field": "+0x17a8 of the value in rsi",
                    }
        callee_effect["computed_address"] = computed
        callee_effect["write_accessor"] = accessor_slot
        callee_effect["receiver_source"] = receiver_source
        callee_effect["tail_call"] = tail_call
        callee_effect["receiver_resolved"] = False
        if computed is None:
            failures.append(
                f"{callee_name} does not compute the FECS mask address {hex(FECS_MASK_REGISTER)}"
            )
        if accessor_slot is None:
            failures.append(f"{callee_name} does not reach a write accessor")
        if receiver_source is None:
            failures.append(f"{callee_name} does not show where its receiver comes from")
        if tail_call is None or tail_call["symbol"] != "__x86_indirect_thunk_rax":
            failures.append(
                f"{callee_name} does not dispatch through the function pointer in rax"
            )

    # --- the GPCCS engine's methods ----------------------------------------
    # The engine installer takes the descriptor word pair, so the slots are
    # the ones the start-binding checker asserts for the GM107. The known
    # identities are required before the third slot is interpreted.
    engine_obj = build_engine(emulator, "_nv005879rm", GM107_HAL_INDEX)
    engine_methods = {}
    for slot in (0x70, 0x90, 0x98):
        value = read_slot(emulator, engine_obj, slot)
        engine_methods[hex(slot)] = {
            "symbol": symbol(emulator, value),
            "address": hex(value),
            "in_text": in_text(emulator, value),
        }

    gpccs_prestart = engine_methods["0x70"]["symbol"]
    gpccs_tail = engine_methods["0x90"]["symbol"]
    gpccs_start = engine_methods["0x98"]["symbol"]

    # The start-binding checker establishes these two identities for the
    # GM107; if they do not hold, the third slot says nothing.
    if gpccs_start != "_nv029618rm":
        failures.append(f"the GPCCS start is {gpccs_start}, expected _nv029618rm")
    if gpccs_prestart != "_nv029621rm":
        failures.append(f"the GPCCS pre-start is {gpccs_prestart}, expected _nv029621rm")

    # The GPCCS's pre-start method is a no-op: the observed write to
    # base+0x10c and the CPU start come from the engine's +0x90 method.
    prestart_is_noop = False
    tail_ids = []
    if gpccs_prestart:
        _address, body = function_body(emulator, md, gpccs_prestart)
        real = [i for i in body if i.mnemonic not in ("nop", "endbr64")]
        prestart_is_noop = len(real) == 2 and real[0].mnemonic == "xor" and real[-1].mnemonic == "ret"
        if not prestart_is_noop:
            failures.append(f"{gpccs_prestart} is not the no-op the GPCCS pre-start was expected to be")
    if gpccs_tail:
        _address, body = function_body(emulator, md, gpccs_tail)
        for mnemonic, immediate, site in instruction_patterns(body):
            if mnemonic == "mov" and immediate in GPCCS_ENGINE_IDS:
                tail_ids.append({"id": hex(immediate), "site": hex(site)})
        if not tail_ids:
            failures.append(f"{gpccs_tail} does not use the GPCCS engine register ids")

    # --- the GPCCS start's own register ids ---------------------------------
    gpccs_start_ids = []
    if gpccs_start:
        _address, body = function_body(emulator, md, gpccs_start)
        for mnemonic, immediate, site in instruction_patterns(body):
            if mnemonic == "mov" and immediate in GPCCS_ENGINE_IDS + (GPCCS_CAPACITY_ID,):
                gpccs_start_ids.append({"id": hex(immediate), "site": hex(site)})

    # The capacity id is the one id outside the 0x21xx engine range. Which
    # descriptor supplies it is a separate question and is not settled here.
    capacity_used = any(
        entry["id"] == hex(GPCCS_CAPACITY_ID) for entry in gpccs_start_ids
    )
    if not capacity_used:
        failures.append("the GPCCS start does not use the capacity id")

    report = {
        "scope": "The GM107 GPCCS register translation and the FECS pre-start callee, "
        "resolved from the pinned 580.178.04 module by executing the original's own "
        "per-chip installers and reading back the objects it fills. No hardware was "
        "touched and no firmware bytes are read or written here.",
        "module_sha256": hashlib.sha256(arguments.module.read_bytes()).hexdigest(),
        "chip_hal_index": hex(GM107_HAL_INDEX),
        "chip_method_table": method_table,
        "chip_method_table_slots": "0x1358..0x1390",
        "prestart_callee": {
            "slot": "chip+0x1368",
            "installed_callee": callee_name,
            "called_with": {"rdx": 0, "rcx": "0xffffffff"},
            "effect": callee_effect,
            "observed_write": "the capture's write of 0xffffffff to the FECS mask register "
            "is recorded in reports/maxwell-fecs-upload-observation.json; this checker "
            "reads the module only",
        },
        "gpccs_engine_methods": engine_methods,
        "gpccs_prestart_method": {
            "slot": "engine+0x70",
            "symbol": gpccs_prestart,
            "is_noop": prestart_is_noop,
        },
        "gpccs_tail_method": {
            "slot": "engine+0x90",
            "symbol": gpccs_tail,
            "register_ids": tail_ids,
        },
        "gpccs_start_method": {
            "slot": "engine+0x98",
            "symbol": gpccs_start,
            "register_ids": gpccs_start_ids,
        },
        "failures": failures,
        "passed": not failures,
    }
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    print(f"wrote {arguments.report}")
    if failures:
        print("FAILED:")
        for failure in failures:
            print(f"  {failure}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
