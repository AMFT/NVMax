#!/usr/bin/env python3
"""Re-check the GM107 FECS mode predicate against the pinned driver module.

Four facts are checked here, each from the module itself:

1. `_nv006485rm` (the FECS engine creator) loads the key object
   `_nv002957rm`, casts it with `_nv005245rm` and passes the result to
   `_nv005875rm` in `rsi`. The data flow is followed instruction by
   instruction, not assumed from the call order.
2. `_nv005875rm` has no external control flow, so its effect can be executed
   directly. It is run with a descriptor word pair and the function pointer
   it stores at `engine+0x1a8` is read back. That pointer is one of two
   constant functions: `_nv027615rm` (always true) or `_nv027614rm` (always
   false).
3. The two predicate functions are classified by their decoded return
   sequence, not by collecting immediates: `mov eax, 1; ret` and
   `xor eax, eax; ret`.
4. Every instruction in the module that stores a dword at displacement
   `0x650` is enumerated, decoding each function from its symbol entry so
   that no instruction is decoded from an arbitrary byte offset. The list is
   the candidate writer set of the Falcon mode field; it is not a claim that
   any particular member of it is the one that runs on GM107.

Nothing here touches hardware.

Usage:
  python3 tools/check_maxwell_fecs_predicate.py --module <nvidia.ko>
"""
import argparse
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

# The chip indices the driver's own per-chip tables use. GM107 is the subject;
# the others are controls that show the routine is not constant.
CHIPS = {
    "GM107": 0x18,
    "GM108": 0x19,
    "GM200": 0x1A,
    "GP100": 0x1D,
    "GV100": 0x23,
}
PREDICATE_SLOT = 0x1A8
MODE_FIELD = 0x650


def module_sha256(module: Path) -> str:
    import hashlib

    return hashlib.sha256(module.read_bytes()).hexdigest()


def load(module: Path):
    """Load the module into the repository's emulator."""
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


def run_predicate(emulator, chip_word: int, second_word: int) -> int:
    """Execute `_nv005875rm` and read the pointer it stores at engine+0x1a8."""
    emulator.reset()
    engine = emulator.allocate(0x400)
    descriptor = emulator.allocate(0x40)
    emulator.cpu.mem_write(
        descriptor + 0x10, struct.pack("<HH", chip_word & 0xFFFF, second_word & 0xFFFF)
    )
    emulator.call(emulator.by_name["_nv005875rm"], engine, descriptor)
    return struct.unpack("<Q", emulator.read(engine + PREDICATE_SLOT, 8))[0]


def creator_data_flow(emulator, md) -> dict:
    """Follow the chip owner from the key object to the predicate routine."""
    address, size = function_bytes(emulator, "_nv006485rm")
    instructions = list(md.disasm(emulator.read(address, size), address))
    cast_calls = []
    predicate_call = None
    for index, instruction in enumerate(instructions):
        if instruction.mnemonic != "call" or not instruction.op_str.startswith("0x"):
            continue
        name = emulator.entry_names.get(int(instruction.op_str, 16))
        if name == "_nv005245rm":
            cast_calls.append(index)
        elif name == "_nv005875rm":
            predicate_call = index
    if not cast_calls or predicate_call is None:
        raise SystemExit("the FECS engine creator does not call both routines")

    def last_move(index, register):
        for instruction in reversed(instructions[:index]):
            if instruction.mnemonic != "mov":
                continue
            destination = instruction.operands[0]
            if destination.type == X86_OP_REG and instruction.reg_name(destination.reg) == register:
                return instruction
        return None

    # The creator casts the chip owner and the RM owner on different paths.
    # The binder's rsi names the register that carries the chip owner, so
    # the cast site that feeds it is the one on the binder's path.
    owner_move = last_move(predicate_call, "rsi")
    if owner_move is None or owner_move.operands[1].type != X86_OP_REG:
        raise SystemExit("the predicate argument is not a register")
    owner_register = owner_move.reg_name(owner_move.operands[1].reg)

    paths = []
    for cast_call in cast_calls:
        key_move = last_move(cast_call, "rsi")
        key_address = None
        if key_move is not None and key_move.operands[1].type == X86_OP_IMM:
            key_address = key_move.operands[1].imm
        result_register = None
        for instruction in instructions[cast_call + 1:cast_call + 4]:
            if instruction.mnemonic != "mov":
                continue
            destination, source = instruction.operands[0], instruction.operands[1]
            if (destination.type == X86_OP_REG and source.type == X86_OP_REG
                    and instruction.reg_name(source.reg) == "rax"):
                result_register = instruction.reg_name(destination.reg)
                break
        paths.append({
            "cast_call": f"{instructions[cast_call].address:#x}",
            "key_address": hex(key_address) if key_address is not None else None,
            "result_register": result_register,
            "feeds_the_binder": result_register == owner_register,
        })
    feeders = [path for path in paths if path["feeds_the_binder"]]
    if not feeders:
        raise SystemExit(f"the binder's chip owner does not come from a cast: {paths}")
    # The normal path and the fallback path both cast the same key object and
    # converge; they must agree on it.
    keys = {path["key_address"] for path in feeders}
    registers = {path["result_register"] for path in feeders}
    if len(keys) != 1 or len(registers) != 1:
        raise SystemExit(f"the binder's chip owner comes from disagreeing casts: {feeders}")
    feeder = feeders[0]
    key_address = int(feeder["key_address"], 16)
    result_register = feeder["result_register"]

    key_object = emulator.by_name.get("_nv002957rm")
    return {
        "key_object": "_nv002957rm",
        "key_object_address": hex(key_address),
        "key_object_matches_symbol": key_object is not None and key_address == key_object,
        "cast_result_register": result_register,
        "predicate_argument_register": owner_register,
        "data_flow_holds": owner_register == result_register,
        "cast_paths": paths,
        "cast_call": feeder["cast_call"],
        "predicate_call": f"{instructions[predicate_call].address:#x}",
    }


def mode_field_writers(emulator, md) -> list:
    """Every dword store at displacement 0x650, decoded from symbol entries."""
    rows = []
    for address, size, name in emulator.functions:
        if not size:
            continue
        try:
            body = emulator.read(address, size)
        except Exception:
            continue
        for instruction in md.disasm(body, address):
            if instruction.mnemonic != "mov" or len(instruction.operands) != 2:
                continue
            destination = instruction.operands[0]
            if destination.type != X86_OP_MEM or destination.mem.disp != MODE_FIELD:
                continue
            if destination.size != 4:
                continue
            source = instruction.operands[1]
            if source.type == X86_OP_IMM:
                value = source.imm
            elif source.type == X86_OP_REG:
                value = f"reg:{instruction.reg_name(source.reg)}"
            else:
                value = "?"
            rows.append({"instruction": f"{instruction.address:#x}", "function": name,
                         "value": value})
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--report", type=Path,
                        default=ROOT / "reports/maxwell-fecs-predicate-check.json")
    parser.add_argument("--expect-sha256", default=DKMS_DIGEST)
    arguments = parser.parse_args()

    if not arguments.module.is_file():
        raise SystemExit(f"module not found: {arguments.module}")
    digest = module_sha256(arguments.module)
    if digest != arguments.expect_sha256:
        raise SystemExit(f"module digest {digest} is not the expected {arguments.expect_sha256}")

    emulator = load(arguments.module)
    md = disassembler()

    true_function = emulator.by_name["_nv027615rm"]
    false_function = emulator.by_name["_nv027614rm"]
    constants = {
        "_nv027615rm": constant_function(emulator, md, "_nv027615rm"),
        "_nv027614rm": constant_function(emulator, md, "_nv027614rm"),
    }
    if constants["_nv027615rm"] != "always-true" or constants["_nv027614rm"] != "always-false":
        raise SystemExit(f"the two predicate functions are not constant: {constants}")

    chips = {}
    for label, word in CHIPS.items():
        pointer = run_predicate(emulator, word, 0)
        if pointer == true_function:
            selected = "_nv027615rm"
        elif pointer == false_function:
            selected = "_nv027614rm"
        else:
            raise SystemExit(f"{label}: unexpected predicate pointer {pointer:#x}")
        chips[label] = {"chip_word": hex(word), "second_word": "0x0",
                         "engine_plus_1a8": hex(pointer), "predicate": selected}
    if chips["GM107"]["predicate"] != "_nv027614rm":
        raise SystemExit("the GM107 predicate is not the always-false function")

    flow = creator_data_flow(emulator, md)
    if not flow["data_flow_holds"] or not flow["key_object_matches_symbol"]:
        raise SystemExit(f"the chip owner does not reach the predicate routine: {flow}")

    writers = mode_field_writers(emulator, md)
    report = {
        "scope": "Static and emulated facts about the Falcon mode field of the FECS engine, "
                 "taken from the pinned 580.178.04 module. No hardware was touched. The "
                 "predicate result is an execution of the original's own routine with the "
                 "inputs shown; it does not establish which routine runs on a GM107 at run "
                 "time, and it does not establish the mode the receiver holds when the "
                 "netlist selection reads it.",
        "module_sha256": digest,
        "predicate_slot": f"engine+{PREDICATE_SLOT:#x}",
        "predicate_constants": constants,
        "predicate_inputs_note": "the descriptor word pair is (descriptor+0x10, descriptor+0x12); "
                                 "the second word is the Tegra chip index and is zero here",
        "chips": chips,
        "creator_data_flow": flow,
        "mode_field": {
            "displacement": hex(MODE_FIELD),
            "note": "candidate writer set of the mode field; the same displacement on another "
                    "object is not the same field, so this list is a candidate set and not a "
                    "conclusion about which member runs on GM107",
            "writer_count": len(writers),
            "writers": writers,
        },
    }
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({label: chips[label]["predicate"] for label in chips}, indent=2))
    print(json.dumps(flow, indent=2))
    print(f"mode field candidate writers: {len(writers)}")
    print(f"wrote {arguments.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
