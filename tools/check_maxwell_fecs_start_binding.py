#!/usr/bin/env python3
"""Re-check the GM107 FECS upload facts against the pinned driver module.

The facts that `reports/maxwell-fecs-upload-sequence-2026-12-02.md` derives are
checked here, so that a later driver can be re-checked against the same
claims:

  * the FECS and GPCCS engines install *different* start methods for a GM107
    than for a GV100, so the GV100 register map does not apply to a GM107.
    The method tables are read back by executing the original's own installers
    (`_nv005875rm` for the FECS engine, `_nv005879rm` for the GPCCS one) with
    the chip descriptor of each chip, so the slots are what the original
    installs for those chips and not an assumption;
  * the GM107 FECS start (`_nv027341rm`) reads the netlist regions out of the
    engine object, uploads the data region to the DMEM and the code region to
    the IMEM, and writes the CPU control register to start the CPU;
  * the IMEM tag is written after every 64-word block, and the zero-fill of
    the IMEM is bounded by the capacity register and by the code size;
  * the pre-start step between the upload and the CPU start is the engine's
    own method at `engine+0x70`, and for the FECS of both chips that method
    is `_nv027634rm`.

Instructions are matched on operand *semantics* — the register, the immediate
value, the memory base and the displacement — and the number of operands must
match exactly, so a check cannot be satisfied by an instruction that merely
carries the right constant somewhere else.

The module itself is proprietary NVIDIA firmware and stays outside this
repository; it is passed in as an argument.  Nothing here touches hardware.

Usage:
  python3 tools/check_maxwell_fecs_start_binding.py --module <nvidia.ko>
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

from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: E402
from capstone.x86 import X86_OP_IMM, X86_OP_MEM, X86_OP_REG  # noqa: E402

# SHA-256 of the 580.178.04 driver module this driver version replaces.
DKMS_DIGEST = "c29e41a4fdecd11f9b651ed1e22033fb4f09f707c99212c5e9387097ee371836"

# The descriptor words the engine installers are driven with.
#
# The word is the first half of the descriptor word pair at `descriptor+0x10`;
# the second half is the Tegra chip index and is zero here.  The word is the
# chip's HAL index, and the chip's identity for that index is established
# elsewhere in this repository: executing the original's GpuArch constructor
# (`_nv006506rm`) for each chip identity maps GM107 to 0x18 and GV100 to
# 0x23 (docs/MAXWELL_CHIP_RECOVERY.md).  This check establishes the second
# link of that chain -- the chip HAL index to the engine method slots -- by
# executing the original's own installers.  The two links are separate
# pieces of evidence and both are needed before a slot can be called a
# GM107's.
CHIPS = {
    "GM107": 0x18,
    "GV100": 0x23,
}

# The engine method slots.
FECS_START_SLOT = 0x80
FECS_PRESTART_SLOT = 0x70
GPCCS_START_SLOT = 0x98
GPCCS_PRESTART_SLOT = 0x70
# The slots the mode predicates live in.
FECS_PREDICATE_SLOT = 0x1A8
GPCCS_PREDICATE_SLOT = 0x1C0

# The FECS registers of the GM107, as the start routine uses them.
FECS_CAPACITY = 0x409620
FECS_IMEMC = 0x409180
FECS_IMEMD = 0x409184
FECS_IMEMT = 0x409188
FECS_DMEMC = 0x4091C0
FECS_DMEMD = 0x4091C4
FECS_CPUCTL = 0x409100
FECS_CPUCTL_START = 2
# The register the FECS pre-start zeroes.
FECS_PRESTART_ZERO = 0x40910C
MEMC_AINCW = 0x01000000
ZERO_FILL_MARGIN = 0x200
TAG_MASK = 0x3F
# The displacement of the per-chip function pointer the pre-start calls.
CHIP_METHOD_SLOT = 0x1368

# An operand specification is one of:
#   ("reg", name)  a named register
#   ("anyreg",)    any register
#   ("imm", value) an immediate
#   ("mem", base, displacement)  a memory operand with that base register,
#                                no index, and that displacement
#
# An expectation is (mnemonic, [spec, ...]): the instruction must have exactly
# that many operands and each operand must match its specification.
EXPECTED = {
    "_nv027341rm": {
        # the capacity register that bounds the zero-fill
        "capacity_read": ("mov", [("reg", "esi"), ("imm", FECS_CAPACITY)]),
        "capacity_byte": ("movzx", [("reg", "r13d"), ("reg", "al")]),
        "capacity_in_bytes": ("shl", [("reg", "r13d"), ("imm", 8)]),
        # the data region: its size and its pointer
        "data_size": ("mov", [("reg", "eax"), ("mem", "r12", 0x1E8)]),
        "data_words": ("shr", [("reg", "eax"), ("imm", 2)]),
        "data_pointer": ("mov", [("reg", "rdx"), ("mem", "r12", 0x1E0)]),
        # the DMEM control and data registers
        "dmem_control_address": ("mov", [("reg", "esi"), ("imm", FECS_DMEMC)]),
        "dmem_control_value": ("mov", [("reg", "edx"), ("imm", MEMC_AINCW)]),
        "dmem_data_address": ("mov", [("reg", "esi"), ("imm", FECS_DMEMD)]),
        # the IMEM control, tag and data registers
        "imem_control_address": ("mov", [("reg", "esi"), ("imm", FECS_IMEMC)]),
        "imem_control_value": ("mov", [("reg", "edx"), ("imm", MEMC_AINCW)]),
        "imem_tag_address": ("mov", [("reg", "esi"), ("imm", FECS_IMEMT)]),
        "imem_tag_zero": ("xor", [("reg", "edx"), ("reg", "edx")]),
        "imem_data_address": ("mov", [("reg", "esi"), ("imm", FECS_IMEMD)]),
        # the code region: its size and its pointer
        "code_size": ("mov", [("reg", "r14d"), ("mem", "r12", 0x1D8)]),
        "code_words": ("shr", [("reg", "r14d"), ("imm", 2)]),
        "code_pointer": ("mov", [("reg", "rdx"), ("mem", "r12", 0x1D0)]),
        # the tag cadence: 64 words, tested on the *next* word index
        "tag_mask": ("and", [("reg", "ecx"), ("imm", TAG_MASK)]),
        "next_word_index": ("lea", [("reg", "ecx"), ("mem", "r15", 1)]),
        # the zero-fill: the code size rounded down to 256 bytes, plus the
        # margin, bounded by the capacity
        "zero_fill_margin": ("add", [("reg", "eax"), ("imm", ZERO_FILL_MARGIN)]),
        "zero_fill_bound": ("cmova", [("reg", "r13d"), ("reg", "eax")]),
        # the pre-start step and the CPU start
        "prestart_method": ("mov", [("reg", "rax"), ("mem", "r12", FECS_PRESTART_SLOT)]),
        "cpuctl_address": ("mov", [("reg", "esi"), ("imm", FECS_CPUCTL)]),
        "cpuctl_value": ("mov", [("reg", "edx"), ("imm", FECS_CPUCTL_START)]),
    },
    "_nv027634rm": {
        # the per-chip function pointer the pre-start calls
        "chip_method": ("mov", [("reg", "rax"), ("mem", "rax", CHIP_METHOD_SLOT)]),
        # the arguments that call carries
        "chip_method_value": ("xor", [("reg", "edx"), ("reg", "edx")]),
        "chip_method_ecx": ("mov", [("reg", "ecx"), ("imm", 0xFFFFFFFF)]),
        # the register the pre-start zeroes
        "zero_register": ("mov", [("reg", "esi"), ("imm", FECS_PRESTART_ZERO)]),
        "zero_register_value": ("xor", [("reg", "edx"), ("reg", "edx")]),
    },
}


def module_sha256(module: Path) -> str:
    return hashlib.sha256(module.read_bytes()).hexdigest()


def load_emulator(module: Path):
    os.environ["NVDRIVER_ORIGINAL_BINARY"] = str(module)
    os.environ["NVDRIVER_ORIGINAL_DIGEST"] = module_sha256(module)
    from rmapi_binary_emulator import Emulator  # noqa: E402

    return Emulator()


def disassembler():
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    return md


def function_bytes(emulator, name):
    sizes = {entry[2]: entry[1] for entry in emulator.functions}
    if name not in sizes:
        raise SystemExit(f"symbol not found: {name}")
    return emulator.by_name[name], sizes[name]


def constant_function(emulator, md, name) -> str:
    """Classify a function by the value it returns."""
    address, size = function_bytes(emulator, name)
    body = emulator.read(address, size)
    instructions = [i for i in md.disasm(body, address) if i.mnemonic not in ("nop", "endbr64")]
    if not instructions:
        raise SystemExit(f"{name} has no instructions")
    # The whole body must be the return sequence, not just its last producer.
    if len(instructions) != 2 or instructions[-1].mnemonic != "ret":
        return f"other:{[i.mnemonic for i in instructions]}"
    producer = instructions[0]
    if producer.mnemonic == "xor" and producer.op_str == "eax, eax":
        return "always-false"
    if producer.mnemonic == "mov" and producer.op_str == "eax, 1":
        return "always-true"
    if producer.mnemonic == "mov" and producer.op_str == "eax, 0":
        return "always-false"
    return f"other:{producer.mnemonic} {producer.op_str}"


def operand_matches(instruction, index, spec) -> bool:
    """Match one operand against one specification."""
    if index >= len(instruction.operands):
        return False
    operand = instruction.operands[index]
    kind = spec[0]
    if kind == "reg":
        return (
            operand.type == X86_OP_REG
            and instruction.reg_name(operand.reg) == spec[1]
        )
    if kind == "anyreg":
        return operand.type == X86_OP_REG
    if kind == "imm":
        return operand.type == X86_OP_IMM and operand.imm == spec[1]
    if kind == "mem":
        if operand.type != X86_OP_MEM:
            return False
        if operand.mem.index:
            return False
        base = instruction.reg_name(operand.mem.base) if operand.mem.base else ""
        return base == spec[1] and operand.mem.disp == spec[2]
    raise SystemExit(f"unknown operand specification: {spec}")


def check_instructions(emulator, md) -> dict:
    """The instruction-presence check of the GM107 FECS start and pre-start.

    Every expectation must match an instruction that no other expectation has
    already claimed: the original assigns the same value in more than one
    place (`0x01000000` to both memory-control registers, zero to both the
    tag and the pre-start value), and a matcher that may reuse one instruction
    would report those as two independent facts when they are one.
    """
    found = {}
    for name, expectations in EXPECTED.items():
        address, size = function_bytes(emulator, name)
        body = emulator.read(address, size)
        instructions = list(md.disasm(body, address))
        claimed = set()
        for label, (mnemonic, specs) in expectations.items():
            hit = None
            for instruction in instructions:
                if instruction.address in claimed:
                    continue
                if instruction.mnemonic != mnemonic:
                    continue
                # The operand count must match exactly: an instruction that
                # carries the right constant in a different shape is not the
                # instruction that was looked for.
                if len(instruction.operands) != len(specs):
                    continue
                if all(
                    operand_matches(instruction, index, spec)
                    for index, spec in enumerate(specs)
                ):
                    hit = instruction
                    break
            if hit is None:
                found[f"{name}:{label}"] = None
                continue
            claimed.add(hit.address)
            found[f"{name}:{label}"] = f"{hit.address:#x}"
    missing = sorted(key for key, value in found.items() if value is None)
    if missing:
        raise SystemExit(f"instructions not found: {missing}")
    return found


def read_engine_slot(emulator, installer, chip_word: int, slot: int) -> int:
    """Execute an engine method installer and read one method pointer back."""
    emulator.reset()
    engine = emulator.allocate(0x400)
    descriptor = emulator.allocate(0x40)
    emulator.cpu.mem_write(
        descriptor + 0x10, struct.pack("<HH", chip_word & 0xFFFF, 0)
    )
    emulator.call(emulator.by_name[installer], engine, descriptor)
    return struct.unpack("<Q", emulator.read(engine + slot, 8))[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument(
        "--report", type=Path, default=ROOT / "reports/maxwell-fecs-start-binding.json"
    )
    parser.add_argument("--expect-sha256", default=DKMS_DIGEST)
    arguments = parser.parse_args()

    if not arguments.module.is_file():
        raise SystemExit(f"module not found: {arguments.module}")
    digest = module_sha256(arguments.module)
    if digest != arguments.expect_sha256:
        raise SystemExit(f"module digest {digest} is not the expected {arguments.expect_sha256}")

    emulator = load_emulator(arguments.module)
    md = disassembler()

    # address -> symbol name
    names = {entry[0]: entry[2] for entry in emulator.functions}
    by_name = emulator.by_name

    slots = {}
    for label, chip in CHIPS.items():
        slots[label] = {
            "chip_word": hex(chip),
            "fecs_start": names.get(
                read_engine_slot(emulator, "_nv005875rm", chip, FECS_START_SLOT), "?"
            ),
            "fecs_prestart": names.get(
                read_engine_slot(emulator, "_nv005875rm", chip, FECS_PRESTART_SLOT), "?"
            ),
            "gpccs_start": names.get(
                read_engine_slot(emulator, "_nv005879rm", chip, GPCCS_START_SLOT), "?"
            ),
            "gpccs_prestart": names.get(
                read_engine_slot(emulator, "_nv005879rm", chip, GPCCS_PRESTART_SLOT), "?"
            ),
            "fecs_predicate": names.get(
                read_engine_slot(emulator, "_nv005875rm", chip, FECS_PREDICATE_SLOT), "?"
            ),
            "gpccs_predicate": names.get(
                read_engine_slot(emulator, "_nv005879rm", chip, GPCCS_PREDICATE_SLOT), "?"
            ),
        }

    # The GM107 installs its own start routines, and they are not the ones a
    # GV100 installs.
    expected_slots = {
        ("GM107", "fecs_start"): "_nv027341rm",
        ("GM107", "gpccs_start"): "_nv029618rm",
        ("GM107", "fecs_prestart"): "_nv027634rm",
        ("GM107", "gpccs_prestart"): "_nv029621rm",
        ("GV100", "fecs_start"): "_nv027343rm",
        ("GV100", "gpccs_start"): "_nv029620rm",
        ("GV100", "fecs_prestart"): "_nv027634rm",
        ("GV100", "gpccs_prestart"): "_nv029623rm",
    }
    for (chip, field), expected in expected_slots.items():
        actual = slots[chip][field]
        if actual != expected:
            raise SystemExit(f"{chip} {field} is {actual}, expected {expected}")

    # The mode predicates are the specific functions the original installs,
    # and they are the always-false ones for the GM107.  The identities are
    # asserted as well as the return values: both predicate functions return
    # false, so a check on the return value alone would not notice the two
    # slots being swapped.
    expected_predicates = {
        ("GM107", "fecs_predicate"): "_nv027614rm",
        ("GM107", "gpccs_predicate"): "_nv029868rm",
        ("GV100", "fecs_predicate"): "_nv027614rm",
        ("GV100", "gpccs_predicate"): "_nv029868rm",
    }
    for (chip, field), expected in expected_predicates.items():
        actual = slots[chip][field]
        if actual != expected:
            raise SystemExit(f"{chip} {field} is {actual}, expected {expected}")

    predicate_functions = sorted(
            {slots[chip]["fecs_predicate"] for chip in slots}
        | {slots[chip]["gpccs_predicate"] for chip in slots}
    )
    constants = {
        name: constant_function(emulator, md, name)
        for name in predicate_functions
        if name in by_name
    }
    for chip in slots:
        for field in ("fecs_predicate", "gpccs_predicate"):
            name = slots[chip][field]
            if constants.get(name) != "always-false":
                raise SystemExit(
                    f"{chip} {field} ({name}) is not always-false: {constants}"
                )

    found = check_instructions(emulator, md)

    report = {
        "scope": "Static and emulated facts about the GM107-class GR image upload, "
        "taken from the pinned 580.178.04 module. No hardware was touched. The "
        "method tables were read back by executing the original's own installers "
        "with the descriptor word pairs (0x18, 0) and (0x23, 0), so the slots are "
        "what the emulated installers wrote for those descriptor pairs. The "
        "descriptor word is the chip HAL index; the chip identity of that index "
        "is established separately, by executing the original's GpuArch "
        "constructor (docs/MAXWELL_CHIP_RECOVERY.md). The instruction check is an "
        "instruction-pattern check: each label matched a distinct instruction of "
        "the named function, but it does not follow branch destinations and does "
        "not establish that a GM107 reaches this routine at run time.",
        "module_sha256": digest,
        "engine_slots": {
            "fecs_start": hex(FECS_START_SLOT),
            "fecs_prestart": hex(FECS_PRESTART_SLOT),
            "gpccs_start": hex(GPCCS_START_SLOT),
            "gpccs_prestart": hex(GPCCS_PRESTART_SLOT),
            "fecs_predicate": hex(FECS_PREDICATE_SLOT),
            "gpccs_predicate": hex(GPCCS_PREDICATE_SLOT),
        },
        "chips": slots,
        "predicate_constants": constants,
        "instruction_patterns": found,
        "registers": {
            "capacity": hex(FECS_CAPACITY),
            "imem_control": hex(FECS_IMEMC),
            "imem_data": hex(FECS_IMEMD),
            "imem_tag": hex(FECS_IMEMT),
            "dmem_control": hex(FECS_DMEMC),
            "dmem_data": hex(FECS_DMEMD),
            "cpuctl": hex(FECS_CPUCTL),
            "cpuctl_start": FECS_CPUCTL_START,
            "prestart_zero_register": hex(FECS_PRESTART_ZERO),
            "memory_control_aincw": hex(MEMC_AINCW),
        },
        "descriptor_word_note": "The two words are the first half of the "
            "descriptor word pair at descriptor+0x10; the second half is the "
            "Tegra chip index and is zero. The word is the chip HAL index. The "
            "chip identity of that index is established by executing the "
            "original's GpuArch constructor (_nv006506rm) for each chip "
            "identity: GM107 -> 0x18, GV100 -> 0x23 "
            "(docs/MAXWELL_CHIP_RECOVERY.md). This check establishes the second "
            "link, chip HAL index -> engine method slot.",
        "open_questions": [
            "The pre-start method _nv027634rm calls the function pointer at "
            "[chip object + 0x1368] and then writes 0 to 0x40910c. The "
            "callee that the +0x1368 field holds for the descriptor word 0x18 "
            "is not established here: a scan for stores at that displacement "
            "found candidate writers, but not a writer tied to the object "
            "_nv000333rm returns, and no installer that populates that "
            "object's field has been tied to a descriptor word. The pre-start "
            "is therefore not reproduced.",
            "It is not established that a GM107 reaches _nv027341rm at run time.",
        ],
    }
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(slots, indent=2))
    print(json.dumps(constants, indent=2))
    print(f"instruction patterns matched at distinct instructions: {len(found)}")
    print(f"wrote {arguments.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
