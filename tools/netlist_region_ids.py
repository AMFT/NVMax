#!/usr/bin/env python3
"""Region ids the original passes to the netlist lookup, where provable.

`_nv032983rm` looks a region up in a netlist container.  Its arguments, in
SysV x86-64 order, are: rdi and rsi (not used by the body), rdx = the netlist
container, rcx = the region id, r8 = out region pointer, r9 = out region size.
It returns 0 on success and 0xffff when the id is absent.  The container
holds a count at +4 and 12-byte records {id, size, offset} from +8.

The only direct caller identified queries many ids.  Those queries are the
*possible* image lookups of the original.  Which of them a given chip actually consumes, and
what the caller does with the returned pointer and size, is a separate
question this tool does not answer.

The region id arrives in %ecx, the fourth argument.  Reading it textually is
unsound: a branch can skip the definition and an intervening call clobbers
%ecx (it is caller-saved).  This tool therefore resolves an id only when one
full-width immediate assignment or zeroing of %ecx reaches the call *inside
the call's own basic block*, with no intervening call and no partial register
write.  That rule is sound but incomplete: a site whose id is defined in a
predecessor block, or carried in a stack slot, is reported as unresolved
rather than guessed.

Call targets come from the module's relocations, not from the displayed
displacement, which is zero in a relocatable object.

Static listing only: no hardware, no execution.
"""
import re
import subprocess
import sys

from capstone import CS_ARCH_X86, CS_MODE_64, Cs
from capstone.x86 import (
    X86_OP_IMM,
    X86_REG_CH,
    X86_REG_CL,
    X86_REG_CX,
    X86_REG_ECX,
    X86_REG_RCX,
)
from elftools.elf.elffile import ELFFile

TARGET = "_nv032983rm"

# %ecx is the fourth SysV integer argument and %rcx is its 64-bit form; %cl
# and %ch are its two partial forms.  All of them are caller-saved, and all of
# them change what a later read of %ecx means.
ECX_FORMS = {X86_REG_ECX, X86_REG_RCX, X86_REG_CL, X86_REG_CH, X86_REG_CX}
# A full-width write of %ecx: only these make %ecx a single constant.
ECX_FULL = {X86_REG_ECX, X86_REG_RCX}


def load_relocations(ko: str) -> dict[int, str]:
    """Map displacement-field offset -> symbol name, from the module relocations.

    `objdump -r` prints nothing for this module's section, so the relocations
    are read from the `-dr` pass, where each call site is followed by the
    relocation that names its target.  The relocation offset is the
    displacement field, one byte past the E8 opcode.
    """
    row = re.compile(r"^\s*([0-9a-f]+):\s+R_X86_64_\S+\s+(\S+)\s*$")
    out: dict[int, str] = {}
    proc = subprocess.run(
        ["objdump", "-dr", "--section=.text", ko],
        stdout=subprocess.PIPE, text=True, check=True,
    )
    for line in proc.stdout.splitlines():
        match = row.match(line)
        if match:
            out[int(match.group(1), 16)] = match.group(2).split("+")[0].split("-")[0]
    return out


def build(ko: str, start: int, stop: int):
    with open(ko, "rb") as handle:
        text = ELFFile(handle).get_section_by_name(".text").data()
    # Section addresses are 0-based in a relocatable object, so the section
    # offset equals the address objdump prints.
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    instructions = list(md.disasm(bytes(text[start:stop]), start))
    return instructions, load_relocations(ko)


def is_terminator(insn) -> bool:
    return insn.mnemonic.startswith("j") or insn.mnemonic.startswith("ret")


def block_starts(instructions):
    """Indices that begin a basic block."""
    leaders = {0}
    for index, insn in enumerate(instructions):
        if is_terminator(insn):
            for operand in insn.operands:
                if operand.type == X86_OP_IMM:
                    for other, other_insn in enumerate(instructions):
                        if other_insn.address == operand.imm:
                            leaders.add(other)
            if index + 1 < len(instructions):
                leaders.add(index + 1)
    return sorted(leaders)


def touches_ecx(insn) -> bool:
    """True when the instruction writes any part of %ecx."""
    try:
        _read, written = insn.regs_access()
    except Exception:  # noqa: BLE001
        # Capstone cannot describe it, so assume the worst.
        return True
    return bool(set(written) & ECX_FORMS)


def constant_ecx(insn):
    """The constant %ecx is given by this instruction, or None.

    Only a full-width assignment of an immediate and the zeroing idioms count.
    A partial write leaves the other bytes of %ecx undefined.
    """
    mnemonic = insn.mnemonic
    if mnemonic in ("xor", "sub") and len(insn.operands) == 2:
        first, second = insn.operands
        if first.type == second.type and getattr(first, "reg", None) == getattr(second, "reg", None):
            if first.reg in ECX_FULL:
                return 0
    if mnemonic == "mov" and len(insn.operands) == 2:
        destination, source = insn.operands
        if getattr(destination, "reg", None) in ECX_FULL and source.type == X86_OP_IMM:
            return source.imm & 0xFFFFFFFF
    return None


def resolve(instructions, leaders, index):
    """The region id reaching the call at `index`, or None when unresolved."""
    leader = 0
    for candidate in leaders:
        if candidate <= index:
            leader = candidate
        else:
            break
    for position in range(index - 1, leader - 1, -1):
        insn = instructions[position]
        if insn.mnemonic.startswith("call"):
            # A call in between may clobber %ecx.
            return None
        if touches_ecx(insn):
            return constant_ecx(insn)
    return None


def analyse(ko: str, start: int, stop: int):
    instructions, relocations = build(ko, start, stop)
    leaders = block_starts(instructions)
    results = []
    for index, insn in enumerate(instructions):
        if insn.mnemonic not in ("call", "callq"):
            continue
        # E8 rel32: the relocation sits on the displacement field.
        if relocations.get(insn.address + 1) != TARGET:
            continue
        results.append((insn.address, resolve(instructions, leaders, index)))
    return results


def main() -> None:
    ko = sys.argv[1]
    start, stop, function = int(sys.argv[2], 16), int(sys.argv[3], 16), sys.argv[4]
    results = analyse(ko, start, stop)
    print(f"{TARGET}: {len(results)} call sites in {function}")
    resolved = []
    unresolved = []
    for address, value in results:
        if value is None:
            unresolved.append(address)
            print(f"  {address:#x}: unresolved (defined outside the basic block)")
        else:
            resolved.append(value)
            print(f"  {address:#x}: possible region id = {value}")
    print(f"resolved ids: {sorted(set(resolved))}")
    print(f"resolved call sites: {len(resolved)}")
    print(f"distinct resolved ids: {len(set(resolved))}")
    print(f"unresolved call sites: {[hex(a) for a in unresolved]}")


if __name__ == "__main__":
    main()
