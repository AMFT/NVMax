#!/usr/bin/env python3
"""Check the GM107 native prelude against the original driver and the capture.

The prelude is the 23 BAR0 accesses the stock driver makes between the
acknowledged reset and the board's first script. Sixteen of them are
accounted for by the original's own routines; the remaining seven are the
ones this checker resolves:

* capture lines 78819-78820 -- read `0x1100` (status), write `0x1140` (mask);
* capture lines 78831-78832 -- write `0x9410`, write `0x9400`;
* capture lines 78833-78835 -- read `0x2240c`, read `0x2240c`, write `0x2240c`.

Two kinds of claim are checked, and they are kept apart:

* **[A]** the disassembly of the original 580.178.04 object -- which routine
  reaches which register through which accessor, with which value;
* **[T]** the stock capture -- what was actually accessed, and the values.

The disassembly claims are not matched against a written-down expectation.
The checker's own **interpreter** runs the original's instructions, so a
change in the original changes the number the checker compares against. The
checker's self-test mutates the original's instructions and requires the
comparison to fail, so the check cannot pass by agreeing with itself.

Nothing is printed that is not a count, an offset, a digest or a match flag.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

DEFAULT_OBJECT = Path("/Users/<user>/.minimax/workspace/artifacts/nv-kernel.o_binary")
DEFAULT_DIGEST = "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b"

# The two internal helpers the original reaches its MMIO registers through.
READ_ACCESSOR = 0x105DEE90
WRITE_ACCESSOR = 0x105DE7B0

# The routine the original refuses a request through.
REFUSAL_ROUTINE = 0x100195B0

# The external the original asks for the host time.
SYSTEM_TIME = "os_get_system_time"

# The chip object's address inside the interpreter. Any address works; the
# chip object's own layout is what the routines index into.
CHIP = 0x1000

# The capture lines the seven accesses sit on.
PRELUDE_LINES = (78819, 78820, 78831, 78832, 78833, 78834, 78835)
# The capture lines of the corroborating accesses.
ACKNOWLEDGE_LINES = (80692, 80693, 80694, 80695, 80696)
PARTITION_LATER_LINES = (80604, 80605)
# Every write the capture makes to the bus interrupt mask register.
MASK_WRITE_LINES = (78820, 80607, 271034, 271046, 304921, 830116)
# The mask value the capture writes, and the value it writes last.
CAPTURED_MASK = 0x8C00_01FE
CAPTURED_MASK_FINAL = 0x0

# The host time the capture wrote, decoded.
CAPTURED_SECONDS = 1_796_246_197
CAPTURED_MICROSECONDS = 471_871

# The registers of the original's partition-bit selector.
PARTITION_REGISTER_ZERO = 0x0002_2408
PARTITION_REGISTER = 0x0002_240C

R8 = {"al", "ah", "bl", "bh", "cl", "ch", "dl", "dh", "sil", "dil", "bpl", "spl"}
R16 = {"ax", "bx", "cx", "dx", "si", "di", "bp", "sp"}
R32 = {"eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp"}
ALIASES = {
    "eax": "rax", "ax": "rax", "al": "rax", "ah": "rax",
    "ebx": "rbx", "bx": "rbx", "bl": "rbx", "bh": "rbx",
    "ecx": "rcx", "cx": "rcx", "cl": "rcx", "ch": "rcx",
    "edx": "rdx", "dx": "rdx", "dl": "rdx", "dh": "rdx",
    "esi": "rsi", "si": "rsi", "sil": "rsi",
    "edi": "rdi", "di": "rdi", "dil": "rdi",
    "ebp": "rbp", "bp": "rbp", "bpl": "rbp",
    "esp": "rsp", "sp": "rsp", "spl": "rsp",
}

MASK64 = 0xFFFF_FFFF_FFFF_FFFF

# The values this checker publishes. A value outside the allowlist is
# reported as such, so that a mismatch never echoes a value the reports do
# not already carry.
ALLOWED_VALUES = frozenset({
    0x0, 0x2, 0x4, 0x8, 0xC, 0x2A, 0x1FE,
    0x8C00_01FE, 0x18ED8C66, 0x51750018,
})


def safe_value(value: int) -> str:
    """A value, if it is on the allowlist, and a marker if it is not."""
    if value in ALLOWED_VALUES:
        return f"{value:#010x}"
    return "a value outside the allowlist"


class ModelError(Exception):
    """The interpreter met something it does not model."""


def reg_slot(name: str) -> str:
    """The 64-bit register a name belongs to."""
    if name in ALIASES:
        return ALIASES[name]
    if len(name) > 2 and name[0] == "r" and name[-1] in "dwb" and name[1:-1].isdigit():
        return name[:-1]
    return name


def reg_width(name: str) -> int:
    """The width of a register name, in bits."""
    if name in R8:
        return 8
    if name in R16:
        return 16
    if name in R32:
        return 32
    if len(name) > 2 and name[0] == "r" and name[-1] == "d" and name[1:-1].isdigit():
        return 32
    return 64


class Emulator:
    """The repository's relocation-resolved view of the original object."""

    def __init__(self, module: Path, digest: str):
        os.environ["NVDRIVER_ORIGINAL_BINARY"] = str(module)
        os.environ["NVDRIVER_ORIGINAL_DIGEST"] = digest
        from rmapi_binary_emulator import Emulator as Base  # noqa: PLC0415

        self.base = Base()
        self.entries = {name: address for address, _size, name in self.base.functions}
        self.sizes = {name: size for _address, size, name in self.base.functions}
        self.external_names = {address: name for name, address in self.base.externals.items()}

    def routine(self, name, instructions=None):
        """The decoded instructions of a function."""
        from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: PLC0415

        entry = self.entries[name]
        code = self.base.read(entry, self.sizes[name])
        decoder = Cs(CS_ARCH_X86, CS_MODE_64)
        decoder.detail = True
        decoded = list(decoder.disasm(code, entry))
        if instructions is None:
            return decoded
        # a mutation of the original: the same instructions, with one field
        # replaced, so that the checker can be asked whether it would notice
        replacements = dict(instructions)
        return [
            _replaced(instruction, replacements.get(instruction.address, {}))
            for instruction in decoded
        ]

    def external_name(self, address: int) -> str:
        """The external a resolved address names, if any."""
        return self.external_names.get(address, "")

    def resolve_thunk(self, target: int) -> int:
        """Follow a thunk that only jumps, to what it jumps to."""
        names = {address: name for address, _size, name in self.base.functions}
        name = names.get(target)
        if name is None:
            return target
        body = [instruction for instruction in self.routine(name)
                if instruction.mnemonic not in ("endbr64", "nop")]
        if len(body) == 1 and body[0].mnemonic == "jmp":
            for operand in body[0].operands:
                if operand.type == 2:
                    return operand.imm
        return target

    def resolved_calls(self, name):
        """The call targets of a routine, with thunks followed."""
        resolved = []
        for instruction in self.routine(name):
            if instruction.mnemonic != "call":
                continue
            for operand in instruction.operands:
                if operand.type == 2:
                    resolved.append(self.resolve_thunk(operand.imm))
        return resolved

    def reaches_external(self, name, wanted: str) -> bool:
        """Whether a routine reaches an external, through a thunk or not."""
        for target in self.resolved_calls(name):
            if self.external_name(target) == wanted:
                return True
        return False


def _replaced(instruction, changes):
    """A copy of an instruction with one immediate changed.

    The immediate is patched in the instruction's **bytes** and the result is
    decoded again, because the decoder's operands are read-only. The patch
    width is the narrowest one that carries the immediate, and the decoded
    result is checked, so that a patch that did not land on the immediate
    leaves the instruction alone instead of quietly changing something else.
    """
    if not changes:
        return instruction
    from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: PLC0415

    raw = bytearray(instruction.bytes)
    old = changes["old"] & 0xFFFF_FFFF
    new = changes["new"] & 0xFFFF_FFFF
    for width in (4, 2, 1):
        pattern = (old & ((1 << (8 * width)) - 1)).to_bytes(width, "little")
        index = raw.rfind(pattern)
        if index < 0:
            continue
        patched = bytearray(raw)
        patched[index:index + width] = (new & ((1 << (8 * width)) - 1)).to_bytes(width, "little")
        decoder = Cs(CS_ARCH_X86, CS_MODE_64)
        decoder.detail = True
        for decoded in decoder.disasm(bytes(patched), instruction.address):
            operand = decoded.operands[changes["op"]]
            if operand.type == 2 and (operand.imm & 0xFFFF_FFFF) == new:
                return decoded
    return instruction


class Machine:
    """A small concrete interpreter for the original's register routines.

    It models the instructions these routines actually use and **raises** on
    anything else, so a change in the original shows up as a failure rather
    than as a silent pass.
    """

    def __init__(self, emulator: Emulator, name: str, instructions=None):
        self.emulator = emulator
        self.name = name
        self.instructions = emulator.routine(name, instructions)
        self.by_address = {instruction.address: instruction for instruction in self.instructions}
        self.size = emulator.sizes[name]

    # --- register file -------------------------------------------------
    def read_reg(self, name: str) -> int:
        slot = reg_slot(name)
        value = self.registers.get(slot, 0)
        width = reg_width(name)
        if width == 8:
            return value & 0xFF
        if width == 16:
            return value & 0xFFFF
        if width == 32:
            return value & 0xFFFF_FFFF
        return value & MASK64

    def set_reg(self, name: str, value: int) -> None:
        slot = reg_slot(name)
        width = reg_width(name)
        if width == 8:
            old = self.registers.get(slot, 0)
            self.registers[slot] = (old & ~0xFF) | (value & 0xFF)
        elif width == 16:
            old = self.registers.get(slot, 0)
            self.registers[slot] = (old & ~0xFFFF) | (value & 0xFFFF)
        elif width == 32:
            self.registers[slot] = value & 0xFFFF_FFFF
        else:
            self.registers[slot] = value & MASK64

    # --- memory --------------------------------------------------------
    def mem_address(self, instruction, operand) -> int:
        memory = operand.mem
        base = self.read_reg(instruction.reg_name(memory.base)) if memory.base else 0
        index = self.read_reg(instruction.reg_name(memory.index)) if memory.index else 0
        return base + index * memory.scale + memory.disp

    def read_operand(self, instruction, operand) -> int:
        if operand.type == 2:
            return operand.imm
        if operand.type == 1:
            return self.read_reg(instruction.reg_name(operand.reg))
        address = self.mem_address(instruction, operand)
        value = self.memory.get(address, 0)
        if operand.size == 1:
            return value & 0xFF
        if operand.size == 8:
            return value & MASK64
        return value & 0xFFFF_FFFF

    # --- the accessors -------------------------------------------------
    def record_read(self) -> None:
        offset = self.read_reg("ecx") & 0xFFFF_FFFF
        supply = self.reads.get(offset, 0)
        if isinstance(supply, list):
            value = supply.pop(0) if supply else 0
        else:
            value = supply
        value &= 0xFFFF_FFFF
        self.accesses.append(("read", offset, value))
        self.set_reg("rax", value)

    def record_write(self) -> None:
        offset = self.read_reg("ecx") & 0xFFFF_FFFF
        value = self.read_reg("r8d") & 0xFFFF_FFFF
        self.accesses.append(("write", offset, value))

    # --- the run -------------------------------------------------------
    def run(self, registers=None, reads=None, memory=None, externals=None, steps=4096):
        """Run the routine and report what it did.

        ``registers`` seeds the register file, ``reads`` supplies the values
        the read accessor returns (a list is consumed in order), ``memory``
        seeds memory by address, and ``externals`` maps an external's name
        to the handler that stands in for it.
        """
        self.registers = {}
        for name, value in (registers or {}).items():
            self.registers[reg_slot(name)] = value & MASK64
        self.reads = dict(reads or {})
        self.memory = dict(memory or {})
        self.externals = dict(externals or {})
        self.accesses = []
        self.refusals = []
        self.external_calls = []
        self.unresolved_calls = []
        self.memory_writes = []
        self.step_index = 0
        self.stack = []
        self.flags = {"zf": False, "cf": False}
        self.current = None
        self.result = None

        entry = self.emulator.entries[self.name]
        pc = entry
        count = 0
        while pc is not None and count < steps:
            count += 1
            self.step_index = count
            instruction = self.by_address.get(pc)
            if instruction is None:
                raise ModelError(f"{self.name}: no instruction at {pc:#x}")
            self.current = instruction
            pc = self.step(instruction, pc)
        if count >= steps:
            raise ModelError(f"{self.name}: did not finish in {steps} steps")
        return {
            "accesses": self.accesses,
            "reads": [offset for kind, offset, _value in self.accesses if kind == "read"],
            "writes": [(offset, value) for kind, offset, value in self.accesses if kind == "write"],
            "refusals": self.refusals,
            "external_calls": self.external_calls,
            "unresolved_calls": self.unresolved_calls,
            "result": self.result,
            "memory": self.memory,
            "memory_writes": self.memory_writes,
        }

    def step(self, instruction, pc):
        """Execute one instruction; return the next address, or None."""
        mnemonic = instruction.mnemonic
        operands = instruction.operands

        if mnemonic in ("nop", "endbr64"):
            return pc + instruction.size

        if mnemonic == "push":
            self.stack.append(self.read_operand(instruction, operands[0]))
            self.set_reg("rsp", self.read_reg("rsp") - 8)
            return pc + instruction.size

        if mnemonic == "pop":
            value = self.stack.pop() if self.stack else 0
            self.set_reg(instruction.reg_name(operands[0].reg), value)
            self.set_reg("rsp", self.read_reg("rsp") + 8)
            return pc + instruction.size

        if mnemonic in ("add", "sub") and operands[0].type == 1:
            base = self.read_reg(instruction.reg_name(operands[0].reg))
            delta = self.read_operand(instruction, operands[1])
            if mnemonic == "sub":
                delta = -delta
            self.set_reg(instruction.reg_name(operands[0].reg), base + delta)
            return pc + instruction.size

        if mnemonic == "imul" and operands[0].type == 1:
            if len(operands) == 3:
                value = self.read_operand(instruction, operands[1]) * self.read_operand(instruction, operands[2])
            else:
                value = self.read_operand(instruction, operands[0]) * self.read_operand(instruction, operands[1])
            self.set_reg(instruction.reg_name(operands[0].reg), value)
            return pc + instruction.size

        if mnemonic in ("and", "or", "xor") and operands[0].type == 1:
            left = self.read_operand(instruction, operands[0])
            right = self.read_operand(instruction, operands[1])
            value = {"and": left & right, "or": left | right, "xor": left ^ right}[mnemonic]
            self.set_reg(instruction.reg_name(operands[0].reg), value)
            self.flags["zf"] = (value & 0xFFFF_FFFF) == 0
            return pc + instruction.size

        if mnemonic == "mov":
            destination = operands[0]
            value = self.read_operand(instruction, operands[1])
            if destination.type == 3:
                address = self.mem_address(instruction, destination)
                self.memory[address] = value
                self.memory_writes.append((address, value, self.step_index))
            else:
                self.set_reg(instruction.reg_name(destination.reg), value)
            return pc + instruction.size

        if mnemonic == "lea" and operands[0].type == 1:
            self.set_reg(instruction.reg_name(operands[0].reg), self.mem_address(instruction, operands[1]))
            return pc + instruction.size

        if mnemonic == "cmp":
            left = self.read_operand(instruction, operands[0])
            right = self.read_operand(instruction, operands[1])
            self.flags["zf"] = left == right
            self.flags["cf"] = left < right
            return pc + instruction.size

        if mnemonic == "test":
            left = self.read_operand(instruction, operands[0])
            right = self.read_operand(instruction, operands[1])
            self.flags["zf"] = (left & right) == 0
            self.flags["cf"] = False
            return pc + instruction.size

        if mnemonic in ("shr", "shl", "sal"):
            destination = operands[0]
            amount = operands[1].imm
            value = self.read_operand(instruction, destination)
            value = value >> amount if mnemonic == "shr" else value << amount
            self.set_reg(instruction.reg_name(destination.reg), value)
            return pc + instruction.size

        if mnemonic == "call":
            target = operands[0].imm
            if target == READ_ACCESSOR:
                self.record_read()
                return pc + instruction.size
            if target == WRITE_ACCESSOR:
                self.record_write()
                return pc + instruction.size
            if target == REFUSAL_ROUTINE:
                self.refusals.append(target)
                self.set_reg("rax", 0)
                return pc + instruction.size
            name = self.emulator.external_name(self.emulator.resolve_thunk(target))
            handler = self.externals.get(name)
            if handler is not None:
                handler(self)
            else:
                # a dispatch the interpreter does not follow: the original's
                # own method pointers and the externals it calls. The
                # interpreter continues with a zero result, but the call is
                # recorded, so that a conclusion is never drawn from a body
                # the checker did not read.
                self.external_calls.append(name or f"{target:#x}")
                self.unresolved_calls.append({"target": name or f"{target:#x}",
                                              "step": self.step_index})
                self.set_reg("rax", 0)
            return pc + instruction.size

        if mnemonic == "jmp":
            target = operands[0].imm
            if target == WRITE_ACCESSOR:
                self.record_write()
                return None
            if target == REFUSAL_ROUTINE:
                self.refusals.append(target)
                return None
            if target in self.by_address:
                return target
            # a jump out of the routine: the original's indirect call
            # through a method pointer, which the interpreter does not follow
            self.external_calls.append(f"{target:#x}")
            self.unresolved_calls.append({"target": f"{target:#x}", "step": self.step_index})
            return None

        if mnemonic in ("je", "jz", "jne", "jnz", "ja", "jnbe", "jb", "jnae", "jc",
                        "jbe", "jna", "jae", "jnb", "jnc"):
            taken = self.taken(mnemonic)
            if taken:
                return operands[0].imm
            return pc + instruction.size

        if mnemonic == "ret":
            self.result = self.read_reg("rax")
            return None

        raise ModelError(f"{self.name}: the interpreter does not model {mnemonic}")

    def taken(self, mnemonic: str) -> bool:
        """Whether a conditional jump is taken."""
        zero = self.flags["zf"]
        carry = self.flags["cf"]
        if mnemonic in ("je", "jz"):
            return zero
        if mnemonic in ("jne", "jnz"):
            return not zero
        if mnemonic in ("ja", "jnbe"):
            return not zero and not carry
        if mnemonic in ("jb", "jnae", "jc"):
            return carry
        if mnemonic in ("jbe", "jna"):
            return carry or zero
        if mnemonic in ("jae", "jnb", "jnc"):
            return not carry
        raise ModelError(f"{self.name}: the interpreter does not model {mnemonic}")


def system_time_handler(seconds: int, microseconds: int):
    """The external that answers with the (seconds, microseconds) pair."""

    def handler(machine: Machine) -> None:
        machine.memory[machine.read_reg("rdi")] = seconds & 0xFFFF_FFFF
        machine.memory[machine.read_reg("rsi")] = microseconds & 0xFFFF_FFFF

    return handler


# ----------------------------------------------------------------------
# the capture
# ----------------------------------------------------------------------

def capture_events(path: Path, bar0_base: int, bar0_end: int):
    """The capture's BAR0 accesses, keyed by their line number."""
    events = {}
    with open(path, errors="replace") as stream:
        for number, line in enumerate(stream, start=1):
            fields = line.split()
            if not fields or fields[0] not in ("R", "W") or len(fields) < 6:
                continue
            address = int(fields[4], 16)
            if not bar0_base <= address <= bar0_end:
                continue
            events[number] = (fields[0], address - bar0_base, int(fields[5], 16), int(fields[1]))
    return events


def bar0_range(resources: Path):
    """BAR0's range, from the guest's PCI resource list."""
    fields = resources.read_text().split()
    return int(fields[0], 16), int(fields[1], 16)


# ----------------------------------------------------------------------
# the checks
# ----------------------------------------------------------------------

def register_slots():
    """The 64-bit register each register name belongs to."""
    slots = {name: name for name in
             ("rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "rsp",
              "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15")}
    for name, wide in (("eax", "rax"), ("ax", "rax"), ("al", "rax"), ("ah", "rax"),
                       ("ebx", "rbx"), ("bx", "rbx"), ("bl", "rbx"), ("bh", "rbx"),
                       ("ecx", "rcx"), ("cx", "rcx"), ("cl", "rcx"), ("ch", "rcx"),
                       ("edx", "rdx"), ("dx", "rdx"), ("dl", "rdx"), ("dh", "rdx"),
                       ("esi", "rsi"), ("si", "rsi"), ("sil", "rsi"),
                       ("edi", "rdi"), ("di", "rdi"), ("dil", "rdi"),
                       ("ebp", "rbp"), ("bp", "rbp"), ("bpl", "rbp"),
                       ("esp", "rsp"), ("sp", "rsp"), ("spl", "rsp")):
        slots[name] = wide
    for index in range(8, 16):
        for suffix in ("d", "w", "b"):
            slots[f"r{index}{suffix}"] = f"r{index}"
    return slots


SLOTS = register_slots()


def reaching_source(instructions, upto, slot):
    """How a register's value was last set before an instruction.

    Returns ``(kind, value)`` where the kind is ``"imm"`` for a move of an
    immediate, ``"reg"`` for a move of another register, and ``"unknown"``
    when the last write was something else, or when a call stands between
    that write and the instruction, because a call may have changed it.
    """
    for instruction in reversed(instructions[:upto]):
        _read, written = instruction.regs_access()
        touched = set()
        for register in written:
            name = instruction.reg_name(register)
            touched.add(SLOTS.get(name, name))
        if slot in touched:
            operands = instruction.operands
            if (instruction.mnemonic == "mov" and len(operands) == 2
                    and operands[0].type == 1
                    and SLOTS.get(instruction.reg_name(operands[0].reg)) == slot):
                if operands[1].type == 2:
                    return "imm", operands[1].imm
                if operands[1].type == 1:
                    return "reg", instruction.reg_name(operands[1].reg)
            if (instruction.mnemonic == "xor" and len(operands) == 2
                    and operands[0].type == 1 and operands[1].type == 1
                    and instruction.reg_name(operands[0].reg)
                    == instruction.reg_name(operands[1].reg)):
                return "imm", 0
            return "unknown", None
        if instruction.mnemonic == "call":
            return "unknown", None
    return "unknown", None


def reaching_value(instructions, upto, slot, width):
    """The value a register holds at an instruction, or None if unknown."""
    kind, value = reaching_source(instructions, upto, slot)
    if kind != "imm":
        return None
    return value & ((1 << width) - 1)


# The two dispatches that match the capture's shape. Each is checked in the
# original's own instructions.
CANDIDATE_SITES = (
    # routine, the address of the slot load, the slot, the transfer
    ("_nv000283rm", 0x1026A312, 0x610, 0x1026A321),
    ("_nv030328rm", 0x105E4615, 0x610, 0x105E4627),
)


def verify_partition_callers(emulator, failures):
    """The dispatches that match the capture's shape, checked instruction by
    instruction.

    A match establishes that the site **would** produce the capture's final
    read-modify-write, if the slot it calls through holds the partition-bit
    writer. It does **not** identify the first read of the capture's
    sequence, and it does **not** identify the caller that ran at capture
    line 78835.
    """
    from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: PLC0415

    decoder = Cs(CS_ARCH_X86, CS_MODE_64)
    decoder.detail = True
    results = []
    for routine, load_address, slot, transfer_address in CANDIDATE_SITES:
        entry = emulator.entries[routine]
        instructions = list(decoder.disasm(
            emulator.base.read(entry, emulator.sizes[routine]), entry))
        by_address = {instruction.address: instruction for instruction in instructions}
        load = by_address.get(load_address)
        transfer = by_address.get(transfer_address)
        if load is None or transfer is None:
            failures.append(f"{routine}: the candidate site is not in the object")
            continue
        operands = load.operands
        if not (load.mnemonic == "mov" and len(operands) == 2
                and operands[0].type == 1 and operands[1].type == 3
                and operands[1].mem.disp == slot):
            failures.append(f"{routine}: the candidate site does not load the slot")
            continue
        loaded = SLOTS.get(load.reg_name(operands[0].reg))
        base = SLOTS.get(load.reg_name(operands[1].mem.base))
        # the transfer must call through the register the slot was loaded
        # into: a thunk for that register, or the register itself
        target = transfer.operands[0].imm if (transfer.operands
                                               and transfer.operands[0].type == 2) else None
        thunk = emulator.external_name(emulator.resolve_thunk(target)) if target else ""
        calls_through_the_loaded_register = (
            (transfer.mnemonic in ("call", "jmp") and target is not None
             and thunk == f"__x86_indirect_thunk_{loaded}")
            or (transfer.mnemonic in ("call", "jmp") and transfer.operands
                and transfer.operands[0].type == 1
                and SLOTS.get(transfer.reg_name(transfer.operands[0].reg)) == loaded))
        if not calls_through_the_loaded_register:
            failures.append(f"{routine}: the candidate site does not call through the slot")
            continue
        selector = reaching_value(instructions, instructions.index(transfer), "rsi", 32)
        argument = reaching_value(instructions, instructions.index(transfer), "rdx", 32)
        receiver_kind, receiver = reaching_source(
            instructions, instructions.index(transfer), "rdi")
        self_dispatch = receiver_kind == "reg" and SLOTS.get(receiver) == base
        # the loaded pointer must still be in the register at the call
        kept = True
        for between in instructions[instructions.index(load) + 1:instructions.index(transfer)]:
            _read, written = between.regs_access()
            for register in written:
                if SLOTS.get(between.reg_name(register), between.reg_name(register)) == loaded:
                    kept = False
        if selector != 2:
            failures.append(f"{routine}: the candidate site does not reach the call "
                            "with the selector of 2")
        if argument != 0:
            failures.append(f"{routine}: the candidate site does not reach the call "
                            "with an argument of zero")
        if not self_dispatch:
            failures.append(f"{routine}: the candidate site does not pass the "
                            "slot's own object as the receiver")
        if not kept:
            failures.append(f"{routine}: the loaded pointer is overwritten before "
                            "the call")
        results.append({
            "routine": routine,
            "slot_load": f"{load_address:#x}",
            "slot": f"{slot:#x}",
            "transfer": f"{transfer_address:#x}",
            "selector": selector,
            "argument": argument,
            "the_receiver_is_the_slot_object": self_dispatch,
            "the_loaded_pointer_survives_to_the_call": kept,
        })
    return results


def partition_census(emulator):
    """Every routine that names the partition-bit registers.

    The census is a **literal-offset scan** of the relocated ``.text``: it
    finds the routines whose instructions carry the register offsets as
    immediates. It does not exclude a routine that reaches the register
    through a computed offset or a table, so it is a lower bound.
    """
    return census_from_image(emulator, 0x10000000)


def census_from_image(emulator, text_base):
    """The census, over the emulator's own relocated image.

    Every byte hit is confirmed against the **decoded** instruction that
    covers it, so a coincidental byte pattern is not counted.
    """
    import struct  # noqa: PLC0415

    from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: PLC0415
    from elftools.elf.elffile import ELFFile  # noqa: PLC0415

    path = Path(os.environ["NVDRIVER_ORIGINAL_BINARY"])
    with open(path, "rb") as stream:
        text_size = ELFFile(stream).get_section_by_name(".text")["sh_size"]
    image = emulator.base.read(text_base, text_size)
    decoder = Cs(CS_ARCH_X86, CS_MODE_64)
    decoder.detail = True

    def scan(value):
        pattern = struct.pack("<I", value)
        found = []
        start = 0
        while True:
            index = image.find(pattern, start)
            if index < 0:
                break
            found.append(text_base + index)
            start = index + 1
        return found

    def covering(name, address):
        entry = emulator.entries[name]
        instructions = list(decoder.disasm(
            emulator.base.read(entry, emulator.sizes[name]), entry))
        for instruction in instructions:
            if instruction.address <= address < instruction.address + instruction.size:
                return instruction
        return None

    routines = {}
    for offset in (0x2240C, 0x22408):
        for address in scan(offset):
            name = emulator.base.function_at(address)
            if not name:
                continue
            instruction = covering(name, address)
            if instruction is None:
                continue
            for operand in instruction.operands:
                if operand.type == 2 and (operand.imm & 0xFFFF_FFFF) == offset:
                    routines.setdefault(name, set()).add(f"{offset:#07x}")
    return {
        "the_routines_that_name_the_registers": sorted(routines),
        "the_registers_each_names": {name: sorted(offsets)
                                     for name, offsets in routines.items()},
        "the_limit_of_the_scan": "a literal-offset scan, confirmed against the "
                                 "decoded instructions; a routine that reaches the "
                                 "register through a computed offset or a table is "
                                 "not in this list",
    }


def writer_install_sites(emulator):
    """Where the original stores the partition-bit writer's address.

    Each hit is confirmed against the decoded instruction: the address must
    be the **source** of a store, so that a coincidence in the bytes is not
    counted.
    """
    import struct  # noqa: PLC0415

    from capstone import CS_ARCH_X86, CS_MODE_64, Cs  # noqa: PLC0415
    from elftools.elf.elffile import ELFFile  # noqa: PLC0415

    path = Path(os.environ["NVDRIVER_ORIGINAL_BINARY"])
    with open(path, "rb") as stream:
        text_size = ELFFile(stream).get_section_by_name(".text")["sh_size"]
    text_base = 0x10000000
    image = emulator.base.read(text_base, text_size)
    decoder = Cs(CS_ARCH_X86, CS_MODE_64)
    decoder.detail = True
    pattern = struct.pack("<I", emulator.entries["_nv031273rm"] & 0xFFFF_FFFF)
    sites = []
    start = 0
    while True:
        index = image.find(pattern, start)
        if index < 0:
            break
        address = text_base + index
        name = emulator.base.function_at(address)
        if name:
            entry = emulator.entries[name]
            instructions = list(decoder.disasm(
                emulator.base.read(entry, emulator.sizes[name]), entry))
            for position, instruction in enumerate(instructions):
                if not (instruction.address <= address < instruction.address + instruction.size):
                    continue
                operands = instruction.operands
                if not (instruction.mnemonic == "mov" and len(operands) == 2
                        and operands[1].type == 2
                        and (operands[1].imm & 0xFFFF_FFFF)
                        == (emulator.entries["_nv031273rm"] & 0xFFFF_FFFF)):
                    break
                if operands[0].type == 3:
                    # the address is stored straight into the table
                    sites.append({"site": f"{instruction.address:#x}",
                                  "routine": name,
                                  "stores_into": f"[{instruction.reg_name(operands[0].mem.base)}"
                                                 f" + {operands[0].mem.disp:#x}]"})
                    break
                if operands[0].type == 1:
                    # the address is held in a register and stored shortly
                    # afterwards: the store is the installation
                    held = instruction.reg_name(operands[0].reg)
                    for follow in instructions[position + 1:position + 5]:
                        later = follow.operands
                        if (follow.mnemonic == "mov" and len(later) == 2
                                and later[0].type == 3 and later[1].type == 1
                                and follow.reg_name(later[1].reg) == held):
                            sites.append({"site": f"{follow.address:#x}",
                                          "routine": name,
                                          "stores_into": f"[{follow.reg_name(later[0].mem.base)}"
                                                         f" + {later[0].mem.disp:#x}]"})
                            break
                    break
                break
        start = index + 1
    return sites


def verify_prelude(events, failures):
    """The seven accesses the checker resolves are what the capture holds.

    Each access is compared as a complete tuple -- direction, register,
    value and width in bytes -- so that a changed direction, a changed
    register, a changed value or a changed width is all caught.
    """
    expected = {
        78819: ("R", 0x1100, 0x4, 4),
        78820: ("W", 0x1140, CAPTURED_MASK, 4),
        78831: ("W", 0x9410, 0x18ED8C66, 4),
        78832: ("W", 0x9400, 0x51750018, 4),
        78833: ("R", 0x2240C, 0x0, 4),
        78834: ("R", 0x2240C, 0x0, 4),
        78835: ("W", 0x2240C, 0x0, 4),
    }
    observed = {}
    for line, want in expected.items():
        event = events.get(line)
        if event is None:
            failures.append(f"capture line {line} is not a BAR0 access")
            continue
        if event != want:
            failures.append(f"capture line {line}: the access does not match")
        observed[line] = {"direction": want[0], "offset": f"{want[1]:#07x}",
                           "value": safe_value(want[2]), "width_bytes": want[3]}
    return observed


def verify_host_time(emulator, events, failures, trace=None):
    """The host time the original writes, and the one the capture holds."""
    machine = Machine(emulator, "_nv059660rm")
    result = machine.run(
        registers={"rdi": CHIP, "rsi": 0x9000, "rbp": 0x7000, "rsp": 0x8000},
        externals={SYSTEM_TIME: system_time_handler(CAPTURED_SECONDS, CAPTURED_MICROSECONDS)},
    )
    expected = [(0x9410, 0x18ED8C66), (0x9400, 0x51750018)]
    if result["writes"] != expected:
        failures.append(f"_nv059660rm does not write the expected pair: {result['writes']}")
    if not emulator.reaches_external("_nv059660rm", SYSTEM_TIME):
        failures.append(f"_nv059660rm does not reach {SYSTEM_TIME}")

    # the conditional variant: it reads the status register first
    conditional = Machine(emulator, "_nv059661rm")
    conditional_result = conditional.run(
        registers={"rdi": CHIP, "rsi": 0x9000, "rbp": 0x7000, "rsp": 0x8000},
        reads={0x9430: 0x10},
        externals={SYSTEM_TIME: system_time_handler(CAPTURED_SECONDS, CAPTURED_MICROSECONDS)},
    )
    if conditional_result["writes"] != expected:
        failures.append(
            f"_nv059661rm does not write the expected pair when the status bit is set: "
            f"{conditional_result['writes']}")
    if 0x9430 not in conditional_result["reads"]:
        failures.append("_nv059661rm does not read the host-time status register")

    # the capture holds no access to the status register at all
    status_accesses = [line for line, event in events.items() if event[1] == 0x9430]
    if status_accesses:
        failures.append("the capture contains an access to the host-time status register")

    # the captured pair decodes to a whole number of microseconds
    high = events.get(78831)
    low = events.get(78832)
    observed = {}
    if high and low:
        nanoseconds = (high[2] << 32) | low[2]
        seconds, remainder = divmod(nanoseconds, 1_000_000_000)
        microseconds = remainder // 1000
        observed = {
            "nanoseconds": nanoseconds,
            "high_word": safe_value(high[2]),
            "low_word": safe_value(low[2]),
            "seconds_since_epoch": seconds,
            "microseconds_within_second": microseconds,
        }
        if remainder % 1000 != 0:
            failures.append("the captured host time is not a whole number of microseconds")
        if microseconds >= 1_000_000:
            failures.append("the captured host time does not decode to a valid second")
        if not 1_000_000_000 < seconds < 4_000_000_000:
            failures.append("the captured host time does not decode to a wall-clock second")
        if (seconds, microseconds) != (CAPTURED_SECONDS, CAPTURED_MICROSECONDS):
            failures.append("the captured host time does not decode to the checked pair")
        # the capture file's own moment must be the moment the driver wrote.
        # Both are absolute epochs, so the comparison does not depend on the
        # time zone the reading machine is in.
        if trace is not None:
            stored = trace.stat().st_mtime
            delta = stored - seconds
            observed["seconds_from_the_capture_files_moment"] = int(delta)
            if abs(delta) > 120:
                failures.append(
                    "the captured host time is not the moment the capture file was written")
    return observed


def derive_partition_mapping(emulator, instructions=None):
    """The register and the bit each partition selector names.

    The mapping is **derived** from the original, not assumed: the mask is
    read out of the original's own behaviour, by writing into a register that
    reads all ones with a cleared argument. What is left are exactly the bits
    the selector does not own, and the difference is its mask. The register
    it reads and the register it writes are the ones the original's
    instructions name.
    """
    machine = Machine(emulator, "_nv031273rm", instructions)
    mapping = {}
    failures = []
    for selector in (0, 1, 2):
        cleared = machine.run(
            registers={"rdi": CHIP, "esi": selector, "edx": 0},
            reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
        )
        if len(cleared["writes"]) != 1 or len(cleared["reads"]) != 1:
            failures.append(
                f"_nv031273rm selector {selector} does not read and write one register")
            continue
        register, after_zero = cleared["writes"][0]
        mask = (~after_zero) & 0xFFFF_FFFF
        set_result = machine.run(
            registers={"rdi": CHIP, "esi": selector, "edx": 1},
            reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
        )
        if set_result["writes"] != [(register, after_zero | mask)]:
            failures.append(
                f"_nv031273rm selector {selector} does not set the bit it clears")
        # the rule, over a spread of old values and arguments
        for old in (0x0000_0000, 0x0000_00F0, 0xFFFF_FFFF, 0x0000_00F1):
            for argument in (0, 1, 2, 3, 0xFFFF_FFFE):
                run = machine.run(
                    registers={"rdi": CHIP, "esi": selector, "edx": argument},
                    reads={PARTITION_REGISTER_ZERO: old, PARTITION_REGISTER: old},
                )
                expected = (old & ~mask) | ((argument & 1) * mask)
                if run["writes"] != [(register, expected)]:
                    failures.append(
                        f"_nv031273rm selector {selector} does not follow the write rule "
                        f"for old {old:#x} and argument {argument:#x}")
                    break
        mapping[selector] = {"read": cleared["reads"][0], "write": register, "mask": mask}
    # every selector the write path refuses
    for selector in (3, 9, 10, 0xFFFF_FFFF):
        run = machine.run(
            registers={"rdi": CHIP, "esi": selector, "edx": 1},
            reads={PARTITION_REGISTER_ZERO: 0, PARTITION_REGISTER: 0},
        )
        if run["accesses"]:
            failures.append(f"_nv031273rm selector {selector} touches a register")
        if not run["refusals"]:
            failures.append(f"_nv031273rm selector {selector} does not refuse")
    return mapping, failures


def verify_partition_writer(emulator, failures):
    """Which register and which bit each partition selector writes."""
    mapping, derived_failures = derive_partition_mapping(emulator)
    failures.extend(derived_failures)
    expected = {
        0: {"read": PARTITION_REGISTER_ZERO, "write": PARTITION_REGISTER_ZERO, "mask": 1},
        1: {"read": PARTITION_REGISTER, "write": PARTITION_REGISTER, "mask": 1},
        2: {"read": PARTITION_REGISTER, "write": PARTITION_REGISTER, "mask": 2},
    }
    for selector, entry in mapping.items():
        if entry != expected[selector]:
            failures.append(
                f"_nv031273rm selector {selector} names {entry}, expected {expected[selector]}")
    return mapping


def verify_partition_reader(emulator, failures):
    """Which register each partition selector reads, and what it answers."""
    machine = Machine(emulator, "_nv031119rm")
    answers = {}
    for selector in (0, 1, 2):
        run = machine.run(
            registers={"rdi": CHIP, "esi": selector},
            reads={PARTITION_REGISTER_ZERO: 0b1010_1010, PARTITION_REGISTER: 0b1010_1010},
        )
        if len(run["reads"]) != 1:
            failures.append(f"_nv031119rm selector {selector} does not read one register")
            continue
        register = run["reads"][0]
        expected = {0: (PARTITION_REGISTER_ZERO, 0),
                    1: (PARTITION_REGISTER, 0),
                    2: (PARTITION_REGISTER, 1)}[selector]
        if register != expected[0]:
            failures.append(
                f"_nv031119rm selector {selector} reads {register:#x}, expected {expected[0]:#x}")
        if run["result"] != expected[1]:
            failures.append(
                f"_nv031119rm selector {selector} answers {run['result']}, "
                f"expected {expected[1]}")
        answers[selector] = {"register": f"{register:#07x}", "bit": expected[1]}
    # the selectors the original knows but that name no bit
    for selector in range(3, 10):
        run = machine.run(
            registers={"rdi": CHIP, "esi": selector},
            reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
        )
        if run["accesses"]:
            failures.append(f"_nv031119rm selector {selector} touches a register")
        if run["result"] != 0:
            failures.append(f"_nv031119rm selector {selector} does not answer zero")
    # and the ones it refuses
    for selector in (10, 11, 0xFFFF_FFFF):
        run = machine.run(
            registers={"rdi": CHIP, "esi": selector},
            reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
        )
        if run["accesses"]:
            failures.append(f"_nv031119rm selector {selector} touches a register")
        if not run["refusals"]:
            failures.append(f"_nv031119rm selector {selector} does not refuse")
    return answers


def verify_bus_mask(emulator, events, failures):
    """The mask register, the accumulated field, and the captured value."""
    helpers = {}
    for name, bits in (("_nv018466rm", 0xC), ("_nv018468rm", 0xE)):
        machine = Machine(emulator, name)
        prior = 0x8C00_01F0
        result = machine.run(
            registers={"rdi": CHIP, "rsi": CHIP},
            memory={CHIP + 0x668: prior},
        )
        expected = prior | bits
        if result["writes"] != [(0x1140, expected)]:
            failures.append(f"{name} does not write the mask register with the accumulated value")
        if result["memory"].get(CHIP + 0x668) != expected:
            failures.append(f"{name} does not keep the accumulated field")
        helpers[name] = {"bits": bits, "prior": prior, "written": expected}

    # the value the capture holds is consistent with a helper having run --
    # but with **both** helpers, so it does not identify one
    consistent = []
    for name, bits in (("_nv018466rm", 0xC), ("_nv018468rm", 0xE)):
        if bits & ~CAPTURED_MASK == 0:
            consistent.append(name)
    if not consistent:
        failures.append("the captured mask value is not reachable from the original's helpers")

    # The status reader ands the status with the mask. The status carries a
    # bit the mask does not enable, so that answering the status unchanged
    # would fail the check. The store happens before the original's first
    # method-pointer call, so the check reads the **first** store to the
    # caller's out pointer and does not depend on how those calls are
    # modelled.
    machine = Machine(emulator, "_nv018492rm")
    status = 0x4000_0004
    result = machine.run(
        registers={"rdi": CHIP, "rsi": CHIP, "rdx": 0x5000},
        reads={0x1100: status, 0x1140: CAPTURED_MASK},
        memory={CHIP + 0x915: 1, CHIP + 0x918: 0},
    )
    stores = [value for address, value, _step in result["memory_writes"] if address == 0x5000]
    if not stores or stores[0] != (status & CAPTURED_MASK):
        failures.append("_nv018492rm does not answer the status anded with the mask")

    # the routine that clears the mask
    machine = Machine(emulator, "_nv018677rm")
    result = machine.run(registers={"rdi": CHIP})
    if result["writes"] != [(0x1140, 0)]:
        failures.append("_nv018677rm does not write zero to the mask register")

    # The original's own acknowledge path: it reads the status a second time
    # and writes that read with one bit added, but only when an earlier status
    # read carries bit 3. The two reads are given different values, so that
    # writing the first read unchanged would fail the check. The routine
    # dispatches to callees the interpreter does **not** follow, so this
    # excludes the direct write path only -- a callee is not excluded, and the
    # branch is conditional on the callee returning.
    machine = Machine(emulator, "_nv018640rm")
    taken = machine.run(registers={"rdi": CHIP, "rsi": CHIP}, reads={0x1100: [8, 4]})
    if (0x1100, 0xC) not in taken["writes"]:
        failures.append(
            "_nv018640rm does not write the second status read with bit 3 added")
    machine = Machine(emulator, "_nv018640rm")
    not_taken = machine.run(registers={"rdi": CHIP, "rsi": CHIP}, reads={0x1100: [4, 4]})
    if any(offset == 0x1100 for offset, _value in not_taken["writes"]):
        failures.append("_nv018640rm writes the status even when bit 3 is clear")
    if not taken["unresolved_calls"]:
        failures.append("_nv018640rm dispatches no callee, so its run is not complete")

    # every write the capture makes to the mask register, as complete tuples
    expected_mask_writes = {
        78820: ("W", 0x1140, CAPTURED_MASK, 4),
        80607: ("W", 0x1140, CAPTURED_MASK, 4),
        271034: ("W", 0x1140, CAPTURED_MASK, 4),
        271046: ("W", 0x1140, CAPTURED_MASK, 4),
        304921: ("W", 0x1140, CAPTURED_MASK, 4),
        830116: ("W", 0x1140, CAPTURED_MASK_FINAL, 4),
    }
    for line, want in expected_mask_writes.items():
        event = events.get(line)
        if event is None:
            failures.append(f"capture line {line} is not a BAR0 access")
            continue
        if event != want:
            failures.append(f"capture line {line}: the mask write does not match")
    all_writes = sorted(line for line, event in events.items()
                        if event[1] == 0x1140 and event[0] == "W")
    if all_writes != sorted(expected_mask_writes):
        failures.append("the capture does not make exactly the six expected mask writes")
    mask_writes = [(line, events[line][2]) for line in sorted(expected_mask_writes)
                   if line in events]
    return helpers, mask_writes, consistent


def verify_acknowledge(events, failures):
    """The capture's acknowledge, as an observation.

    The five accesses are compared as complete tuples -- direction, register,
    value and width -- so that a changed direction, a changed register, a
    changed value or a changed width is all caught.
    """
    expected = {
        80692: ("R", 0x1100, 0x4, 4),
        80693: ("R", 0x1100, 0x4, 4),
        80694: ("W", 0x1100, 0xC, 4),
        80695: ("R", 0x1100, 0x0, 4),
        80696: ("R", 0x1100, 0x0, 4),
    }
    observed = []
    for line in ACKNOWLEDGE_LINES:
        event = events.get(line)
        if event is None:
            failures.append(f"capture line {line} is not a BAR0 access")
            continue
        if event != expected[line]:
            failures.append(f"capture line {line}: the access does not match")
        observed.append({"line": line, "direction": event[0],
                         "offset": f"{event[1]:#07x}", "value": safe_value(event[2]),
                         "width_bytes": event[3]})
    return observed


def verify_partition_later(events, failures):
    """The later partition write, which separates selector 2 from selector 1."""
    expected = {
        80604: ("R", 0x2240C, 0x0, 4),
        80605: ("W", 0x2240C, 0x2, 4),
    }
    observed = {}
    for line, want in expected.items():
        event = events.get(line)
        if event is None:
            failures.append(f"capture line {line} is not a BAR0 access")
            continue
        if event != want:
            failures.append(f"capture line {line}: the partition access does not match")
        observed[line] = {"direction": want[0], "offset": f"{want[1]:#07x}",
                           "value": safe_value(want[2]), "width_bytes": want[3]}
    if len(observed) == len(PARTITION_LATER_LINES):
        old = events[PARTITION_LATER_LINES[0]][2]
        new = events[PARTITION_LATER_LINES[1]][2]
        if new != (old & ~2) | 2:
            failures.append("the later partition write is not selector 2 with an odd argument")
    return observed


# ----------------------------------------------------------------------
# the report
# ----------------------------------------------------------------------

def redact(report):
    """Withhold the observed values when a check has failed.

    The values are reconstructed from the capture's own words, so a report
    that failed must not carry them either.
    """
    observed = report.get("host_time", {}).get("observed")
    if observed:
        for key in list(observed):
            observed[key] = "withheld"
    for section in ("prelude", "acknowledge", "partition_later"):
        accesses = report.get(section, {}).get("accesses")
        if isinstance(accesses, dict):
            for entry in accesses.values():
                for key in ("value", "offset"):
                    if key in entry:
                        entry[key] = "withheld"
        elif isinstance(accesses, list):
            for entry in accesses:
                for key in ("value", "offset"):
                    if key in entry:
                        entry[key] = "withheld"
    for entry in report.get("bus_interrupt", {}).get("mask_writes_in_the_capture", []):
        entry["value"] = "withheld"
    report["the_observed_values_are_withheld_because_a_check_failed"] = True
    return report


def build_report(emulator, events, trace=None):
    """Build the report."""
    failures = []
    prelude = verify_prelude(events, failures)
    host_time = verify_host_time(emulator, events, failures, trace)
    selector_map = verify_partition_writer(emulator, failures)
    reader_answers = verify_partition_reader(emulator, failures)
    helpers, mask_writes, consistent = verify_bus_mask(emulator, events, failures)
    acknowledge = verify_acknowledge(events, failures)
    partition_later = verify_partition_later(events, failures)
    census = partition_census(emulator)
    install_sites = writer_install_sites(emulator)
    callers = verify_partition_callers(emulator, failures)

    ambiguous = sorted(selector for selector, entry in selector_map.items()
                       if entry["write"] == PARTITION_REGISTER)

    report = {
        "schema": "maxwell-mc-native-prelude/2",
        "evidence": {
            "object": "[A] the original 580.178.04 object, decoded in memory",
            "capture": "[T] the stock capture, read-only",
            "method": "[A] the original's own instructions are executed by the "
                      "checker's interpreter, so the disassembly claims are "
                      "derived rather than assumed",
            "not_established": [
                "the routine that performed the capture's acknowledge (line 80694)",
                "whether the bus interrupt status register is write-one-to-clear",
                "which partition selector the early capture used (1 or 2)",
                "the routine that invokes the partition-bit selector",
                "the sequence that builds the bus mask value 0x8c0001fe",
                "which of the two timer writers ran (the dispatch is a method slot)",
                "whether the capture's status read and its mask write belong to "
                "the same routine",
            ],
        },
        "prelude": {
            "lines": list(PRELUDE_LINES),
            "accesses": prelude,
            "note": "the write at 78820 is to the **mask** register 0x1140; the "
                    "original's mask helpers write the accumulated chip-object "
                    "field there, and their value does not depend on the status "
                    "read at 78819",
        },
        "host_time": {
            "source": SYSTEM_TIME,
            "writers": {"_nv059660rm": "unconditional",
                        "_nv059661rm": "only when bit 4 of 0x9430 is set"},
            "writes": ["0x9410 (high word)", "0x9400 (low word)"],
            "conversion": "(seconds * 1000000 + microseconds) * 1000",
            "observed": host_time,
            "the_capture_has_no_access_to_the_status_register": True,
        },
        "partition_bit": {
            "writer": "_nv031273rm",
            "reader": "_nv031119rm",
            "selector_map": {str(selector): {"read": f"{entry['read']:#07x}",
                                             "write": f"{entry['write']:#07x}",
                                             "mask": entry["mask"]}
                             for selector, entry in selector_map.items()},
            "reader_answers": reader_answers,
            "write_rule": "(old & ~mask) | ((argument & 1) * mask)",
            "refused_by_the_writer": [3, 9, 10],
            "the_early_capture_cannot_separate": ambiguous,
            "census": census,
            "the_writer_is_installed_at": install_sites,
            "the_caller": "unresolved",
            "the_candidate_dispatches": callers,
            "what_a_candidate_establishes": "that the site would produce the "
                                            "capture's final read-modify-write, "
                                            "if the slot holds the partition-bit "
                                            "writer; it does not identify the "
                                            "first read, nor the caller that ran "
                                            "at capture line 78835",
        },
        "bus_interrupt": {
            "status_register": "0x1100",
            "mask_register": "0x1140",
            "mask_field_in_the_chip_object": "0x668",
            "mask_helpers": helpers,
            "status_reader": "_nv018492rm (status AND mask)",
            "clearing_writer": "_nv018677rm (writes zero)",
            "the_captured_mask_value_is_consistent_with": consistent,
            "the_captured_mask_value_identifies_a_helper": False,
            "mask_writes_in_the_capture": [{"line": line, "value": safe_value(value)}
                                           for line, value in mask_writes],
        },
        "acknowledge": {
            "lines": list(ACKNOWLEDGE_LINES),
            "accesses": acknowledge,
            "observed": "the capture read 0x4 twice, wrote 0xc, and read 0x0 twice",
            "the_originals_own_routine": "_nv018640rm writes the status with bit 3 "
                                         "added, but only when an earlier status "
                                         "read carries bit 3, which 0x4 does not",
            "the_direct_write_path_is_excluded": True,
            "the_dispatched_callees_were_not_followed": True,
            "the_writer": "unresolved",
            "write_one_to_clear": "not established",
        },
        "partition_later": partition_later,
        "verdict": {
            "all_checks_passed": len(failures) == 0,
            "coverage": [
                "the seven prelude accesses, as complete tuples",
                "the host time, decoded and reproduced by the original's own code",
                "the host time's status register, which the capture never touches",
                "the partition selector's register, mask and write rule",
                "the partition reader's register and answer, and its refused window",
                "the bus mask helpers, the accumulated field and the captured value",
                "the bus status reader's and of the status with the mask",
                "the capture's acknowledge, as five complete tuples",
                "the later partition write that separates selector 2 from selector 1",
                "the partition routines that name the registers, and where the "
                "writer is installed",
                "the two dispatches that match the capture's shape",
            ],
            "failures": failures,
            "note": "this verdict describes the checker's own comparisons; it "
                    "does not mean that the seven accesses have identified "
                    "their callers in the original",
        },
    }
    if failures:
        redact(report)
    return report


# ----------------------------------------------------------------------
# the self-test
# ----------------------------------------------------------------------

def synthetic_events():
    """A baseline event set the self-test mutates.

    It mirrors the capture's own values for the lines the checks name, so
    that a mutation of it has to be caught by the check that owns the line.
    """
    events = {}

    def put(line, direction, offset, value, width=4):
        events[line] = (direction, offset, value, width)

    # the seven accesses
    put(78819, "R", 0x1100, 0x4)
    put(78820, "W", 0x1140, CAPTURED_MASK)
    put(78831, "W", 0x9410, 0x18ED8C66)
    put(78832, "W", 0x9400, 0x51750018)
    put(78833, "R", 0x2240C, 0x0)
    put(78834, "R", 0x2240C, 0x0)
    put(78835, "W", 0x2240C, 0x0)
    # the partition write that separates selector 2 from selector 1
    put(80604, "R", 0x2240C, 0x0)
    put(80605, "W", 0x2240C, 0x2)
    # the acknowledge
    put(80692, "R", 0x1100, 0x4)
    put(80693, "R", 0x1100, 0x4)
    put(80694, "W", 0x1100, 0xC)
    put(80695, "R", 0x1100, 0x0)
    put(80696, "R", 0x1100, 0x0)
    # the mask writes
    put(80607, "W", 0x1140, CAPTURED_MASK)
    put(271034, "W", 0x1140, CAPTURED_MASK)
    put(271046, "W", 0x1140, CAPTURED_MASK)
    put(304921, "W", 0x1140, CAPTURED_MASK)
    put(830116, "W", 0x1140, CAPTURED_MASK_FINAL)
    return events


def find_instruction(emulator, name, mnemonic, immediate, occurrence=0):
    """The address and operand index of an instruction.

    The immediate is looked at in the **last** operand, so that the
    three-operand form of ``imul`` is found as well. The occurrence picks
    between several instructions that share the same immediate. The operand
    index comes back with it, so that a mutation always changes the operand
    that holds the immediate.
    """
    found = 0
    for instruction in emulator.routine(name):
        if instruction.mnemonic != mnemonic or not instruction.operands:
            continue
        operand = instruction.operands[-1]
        if operand.type != 2 or operand.imm != immediate:
            continue
        if found == occurrence:
            return instruction.address, len(instruction.operands) - 1, operand.imm
        found += 1
    raise AssertionError(f"{name}: no {mnemonic} {immediate:#x} (occurrence {occurrence})")


def self_test() -> None:
    """The checker's own comparisons must reject a near miss."""
    emulator = Emulator(DEFAULT_OBJECT, DEFAULT_DIGEST)

    # --- the capture side
    def capture_failures(events):
        failures = []
        verify_prelude(events, failures)
        verify_acknowledge(events, failures)
        verify_partition_later(events, failures)
        verify_bus_mask(emulator, events, failures)
        return failures

    baseline = synthetic_events()
    assert capture_failures(baseline) == [], "the baseline event set must pass"

    def mutated(line, field, value):
        """The baseline with one field of one access changed."""
        events = dict(baseline)
        event = list(baseline[line])
        event[field] = value
        events[line] = tuple(event)
        return events

    # the prelude: a changed value, direction, register or width
    assert capture_failures(mutated(78820, 2, 0x8C00_01FC)) != []
    assert capture_failures(mutated(78820, 0, "R")) != []
    assert capture_failures(mutated(78820, 1, 0x1100)) != []
    assert capture_failures(mutated(78820, 3, 8)) != []
    assert capture_failures(mutated(78819, 3, 8)) != []
    assert capture_failures(mutated(78831, 2, 0x18ED8C67)) != []
    assert capture_failures(mutated(78833, 0, "W")) != []
    missing = dict(baseline)
    del missing[78835]
    assert capture_failures(missing) != []

    # the acknowledge: every one of the five accesses is compared whole
    assert capture_failures(mutated(80692, 0, "W")) != []
    assert capture_failures(mutated(80693, 2, 0x8)) != []
    assert capture_failures(mutated(80694, 2, 0x4)) != []
    assert capture_failures(mutated(80694, 0, "R")) != []
    assert capture_failures(mutated(80695, 2, 0x8)) != []
    assert capture_failures(mutated(80696, 2, 0x4)) != []
    assert capture_failures(mutated(80695, 1, 0x1140)) != []

    # the partition write that separates selector 2 from selector 1
    assert capture_failures(mutated(80605, 2, 0x0)) != []
    assert capture_failures(mutated(80605, 2, 0x1)) != []

    # the mask writes: every one of the six, and no other
    assert capture_failures(mutated(80607, 2, 0x8C00_01FC)) != []
    assert capture_failures(mutated(304921, 1, 0x1100)) != []
    assert capture_failures(mutated(830116, 2, 0x8C00_01FE)) != []
    dropped_mask_write = dict(baseline)
    del dropped_mask_write[271046]
    assert capture_failures(dropped_mask_write) != []
    extra_mask_write = dict(baseline)
    extra_mask_write[271047] = ("W", 0x1140, CAPTURED_MASK, 4)
    assert capture_failures(extra_mask_write) != []

    # the host time: a single nanosecond must be caught
    failures = []
    verify_host_time(emulator, mutated(78832, 2, 0x51750019), failures, None)
    assert failures, "a one-nanosecond change must be caught"

    # a failing report must not carry the values it failed on: neither the
    # changed word, nor the timestamp it reconstructs, nor an unexpected
    # register
    broken = mutated(78832, 2, 0x51750019)
    broken[80694] = ("W", 0x1101, 0xC, 4)
    report = build_report(emulator, broken, None)
    assert not report["verdict"]["all_checks_passed"], "the broken set must fail"
    assert report["the_observed_values_are_withheld_because_a_check_failed"]
    serialized = json.dumps(report)
    for secret in ("0x51750019", "1796246197471871000", "0x1101", "0x01101",
                   "1796246197471871001"):
        assert secret not in serialized, f"the failing report carries {secret}"

    # --- the disassembly side
    expected_mapping = {
        0: {"read": PARTITION_REGISTER_ZERO, "write": PARTITION_REGISTER_ZERO, "mask": 1},
        1: {"read": PARTITION_REGISTER, "write": PARTITION_REGISTER, "mask": 1},
        2: {"read": PARTITION_REGISTER, "write": PARTITION_REGISTER, "mask": 2},
    }

    def writer_failures(instructions):
        mapping, failures = derive_partition_mapping(emulator, instructions)
        for selector, entry in mapping.items():
            if entry != expected_mapping[selector]:
                failures.append(f"selector {selector} changed")
        return failures

    assert writer_failures(None) == [], "the writer must pass unmutated"

    # the mask the selector owns
    address, operand, old = find_instruction(emulator, "_nv031273rm", "and", 0xFFFFFFFE)
    assert writer_failures({address: {"op": operand, "old": old, "new": 0xFFFFFFFD}}) != [], \
        "a changed mask must be caught"

    # the register the selector reads (the first 0x22408) and the one it
    # writes (the second)
    address, operand, old = find_instruction(emulator, "_nv031273rm", "mov", 0x22408, occurrence=0)
    assert writer_failures({address: {"op": operand, "old": old, "new": 0x2240C}}) != [], \
        "a changed read register must be caught"
    address, operand, old = find_instruction(emulator, "_nv031273rm", "mov", 0x22408, occurrence=1)
    assert writer_failures({address: {"op": operand, "old": old, "new": 0x2240C}}) != [], \
        "a changed write register must be caught"

    # the timer: the conversion and the write order
    def timer_failures(instructions):
        failures = []
        machine = Machine(emulator, "_nv059660rm", instructions)
        result = machine.run(
            registers={"rdi": CHIP, "rsi": 0x9000, "rbp": 0x7000, "rsp": 0x8000},
            externals={SYSTEM_TIME: system_time_handler(CAPTURED_SECONDS, CAPTURED_MICROSECONDS)},
        )
        if result["writes"] != [(0x9410, 0x18ED8C66), (0x9400, 0x51750018)]:
            failures.append("the pair changed")
        return failures

    assert timer_failures(None) == [], "the timer must pass unmutated"
    address, operand, old = find_instruction(emulator, "_nv059660rm", "imul", 0x3E8)
    assert timer_failures({address: {"op": operand, "old": old, "new": 0x3E9}}) != [], \
        "a changed conversion must be caught"
    address, operand, old = find_instruction(emulator, "_nv059660rm", "mov", 0x9410)
    assert timer_failures({address: {"op": operand, "old": old, "new": 0x9400}}) != [], \
        "a changed write order must be caught"

    # the mask helper: the constant group it ORs in
    def mask_failures(instructions):
        failures = []
        machine = Machine(emulator, "_nv018466rm", instructions)
        result = machine.run(registers={"rdi": CHIP, "rsi": CHIP},
                             memory={CHIP + 0x668: 0x8C00_01F0})
        if result["writes"] != [(0x1140, 0x8C00_01FC)]:
            failures.append("the mask helper changed")
        return failures

    assert mask_failures(None) == [], "the mask helper must pass unmutated"
    address, operand, old = find_instruction(emulator, "_nv018466rm", "or", 0xC)
    assert mask_failures({address: {"op": operand, "old": old, "new": 0xD}}) != [], \
        "a changed mask group must be caught"

    # the reader: the window of selectors that answer zero without a read
    def reader_failures(instructions):
        failures = []
        machine = Machine(emulator, "_nv031119rm", instructions)
        for selector in range(3, 10):
            run = machine.run(
                registers={"rdi": CHIP, "esi": selector},
                reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
            )
            if run["accesses"] or run["result"] != 0:
                failures.append(f"selector {selector} changed")
        # and the selector just above the window must still be refused
        run = machine.run(
            registers={"rdi": CHIP, "esi": 10},
            reads={PARTITION_REGISTER_ZERO: 0xFFFF_FFFF, PARTITION_REGISTER: 0xFFFF_FFFF},
        )
        if not run["refusals"]:
            failures.append("selector 10 is no longer refused")
        return failures

    assert reader_failures(None) == [], "the reader must pass unmutated"
    address, operand, old = find_instruction(emulator, "_nv031119rm", "cmp", 6)
    assert reader_failures({address: {"op": operand, "old": old, "new": 7}}) != [], \
        "a changed selector window must be caught"

    print("self-test: ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--object", type=Path, default=DEFAULT_OBJECT,
                        help="the original 580.178.04 kernel object")
    parser.add_argument("--digest", default=DEFAULT_DIGEST,
                        help="the sha256 of that object")
    parser.add_argument("--trace", type=Path, help="the stock BAR0 capture")
    parser.add_argument("--resources", type=Path,
                        help="the guest's PCI resource list (line index = BAR number)")
    parser.add_argument("--out", type=Path,
                        default=Path("reports/maxwell-mc-native-prelude.json"),
                        help="where the report is written")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    if args.trace is None or args.resources is None:
        raise SystemExit("--trace and --resources are required")
    emulator = Emulator(args.object, args.digest)
    base, end = bar0_range(args.resources)
    events = capture_events(args.trace, base, end)
    report = build_report(emulator, events, args.trace)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["verdict"], indent=2))
    print(json.dumps(report["host_time"], indent=2))
    return 0 if report["verdict"]["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
