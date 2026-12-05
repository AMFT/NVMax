#!/usr/bin/env python3
"""Check the Maxwell FECS/GPCCS netlist image-assembly facts against the pinned
580.178.04 module.

This is a static check of the closed driver only.  It verifies the specific
instructions that `reports/maxwell-fecs-gpccs-image-assembly-2026-12-02.md`
derives, so that a later driver can be re-checked against the same claims:

  * the netlist region id set is selected by the Falcon mode field at +0x650
    (`mode == 1` -> ids 1, 0, 3, 2; any other value -> ids 62, 61, 64, 63);
  * the four regions are stored in the FECS and GPCCS engine objects as
    (pointer, size) pairs with the two layouts differing by +8;
  * the +0x1c8 / +0x1f8 field is the manager660[] slot index, incremented at
    the catalog loop backedge;
  * `_nv028412rm` raises the mode from 0 to 1;
  * the per-engine assembly routines read those pairs and stage
    [prefix][region 1][region 2] into a buffer at engine+0x208 (FECS) and
    engine+0x210 (GPCCS);
  * the FECS assembly routine is bound through the engine method table, and
    the GPCCS one is installed as a method pointer by a .text relocation.

Instructions are matched on operand *semantics* (register, immediate value,
memory base and displacement) rather than on rendered text, so the check does
not depend on how a disassembler chooses to print an immediate.

The module itself is proprietary NVIDIA firmware and stays outside this
repository; it is passed in as an argument.  Nothing here touches hardware.
"""
import hashlib
import json
import struct
import sys
from pathlib import Path

from capstone import Cs, CS_ARCH_X86, CS_MODE_64
from capstone.x86_const import X86_OP_REG, X86_OP_IMM, X86_OP_MEM
from elftools.elf.elffile import ELFFile

R_X86_64_64 = 1
R_X86_64_32S = 11


def reg(name):
    return ("reg", name)


def imm(value):
    return ("imm", value)


def mem(base, disp):
    return ("mem", base, disp)


# Each entry is (mnemonic, [operand specs]) in source order.
EXPECTED = {
    "_nv033231rm": {
        # the two engine objects, read out of the Graphics object
        "fecs_engine_slot": ("mov", [reg("r13"), mem("r14", 0x15E8)]),
        "gpccs_engine_slot": ("mov", [reg("rcx"), mem("r14", 0x15F0)]),
        # the mode field that selects the id set
        "mode_read": ("mov", [reg("ecx"), mem("rax", 0x650)]),
        "mode_test": ("cmp", [reg("ecx"), imm(1)]),
        # the id set for mode != 1
        "ids_nonsw_a": ("mov", [mem("rbp", 0x48), imm(0x3F)]),
        "ids_nonsw_b": ("mov", [reg("r10d"), imm(0x3D)]),
        "ids_nonsw_c": ("mov", [reg("ecx"), imm(0x3E)]),
        "ids_nonsw_d": ("mov", [mem("rbp", 0x40), imm(0x40)]),
        # the id set for mode == 1
        "ids_sw_a": ("mov", [mem("rbp", 0x48), imm(2)]),
        "ids_sw_b": ("mov", [mem("rbp", 0x40), imm(3)]),
        # the FECS region pairs
        "fecs_ptr1": ("mov", [mem("r13", 0x1D0), reg("rax")]),
        "fecs_size1": ("mov", [mem("r13", 0x1DC), reg("eax")]),
        "fecs_ptr2": ("mov", [mem("r13", 0x1E0), reg("rax")]),
        "fecs_size2": ("mov", [mem("r13", 0x1EC), reg("eax")]),
        # the GPCCS region pairs, shifted by +8
        "gpccs_ptr1": ("mov", [mem("r13", 0x1D8), reg("rax")]),
        "gpccs_size1": ("mov", [mem("r13", 0x1E4), reg("eax")]),
        "gpccs_ptr2": ("mov", [mem("r13", 0x1E8), reg("rax")]),
        "gpccs_size2": ("mov", [mem("r13", 0x1F4), reg("eax")]),
        # the catalog slot index increments per iteration
        "slot_index_increment": ("add", [reg("r12d"), imm(1)]),
    },
    "_nv028412rm": {
        "mode_read": ("mov", [reg("edx"), mem("r12", 0x650)]),
        "mode_test": ("test", [reg("edx"), reg("edx")]),
        "mode_set_one": ("mov", [mem("r12", 0x650), imm(1)]),
    },
    "_nv027605rm": {
        "aligned_region1": ("mov", [reg("eax"), mem("r12", 0x1D8)]),
        "aligned_region2": ("mov", [reg("eax"), mem("r12", 0x1E8)]),
        "mode_read": ("mov", [reg("eax"), mem("rax", 0x650)]),
        "mode_test": ("cmp", [reg("eax"), imm(1)]),
        "region1_ptr": ("mov", [reg("rdx"), mem("r12", 0x1D0)]),
        "region1_size": ("mov", [reg("esi"), mem("r12", 0x1DC)]),
        "staging_buffer": ("mov", [mem("r12", 0x208), reg("rax")]),
    },
    "_nv029864rm": {
        "aligned_region1": ("mov", [reg("eax"), mem("r12", 0x1E0)]),
        "aligned_region2": ("mov", [reg("eax"), mem("r12", 0x1F0)]),
        "mode_read": ("mov", [reg("eax"), mem("rax", 0x650)]),
        "mode_test": ("cmp", [reg("eax"), imm(1)]),
        "region1_ptr": ("mov", [reg("rdx"), mem("r12", 0x1D8)]),
        "region1_size": ("mov", [reg("esi"), mem("r12", 0x1E4)]),
        "region2_ptr": ("mov", [reg("rdx"), mem("r12", 0x1E8)]),
        "region2_size": ("mov", [reg("esi"), mem("r12", 0x1F4)]),
        # the GPCCS staging buffer sits one slot above the FECS one
        "staging_buffer": ("mov", [mem("r12", 0x210), reg("rax")]),
    },
    # The two candidate FECS predicates are compile-time constants: one
    # always returns true, the other always returns false.
    "_nv027615rm": {
        "returns_true": ("mov", [reg("eax"), imm(1)]),
    },
    "_nv027614rm": {
        "returns_false": ("xor", [reg("eax"), reg("eax")]),
    },
}


def canonical(mnemonic, operands):
    """Render one instruction as a comparable signature."""
    parts = [mnemonic]
    for op in operands:
        if op[0] == "reg":
            parts.append(f"reg:{op[1]}")
        elif op[0] == "imm":
            parts.append(f"imm:{op[1]}")
        else:
            parts.append(f"mem:{op[1]},{op[2]}")
    return "|".join(parts)


def signature(insn):
    parts = [insn.mnemonic]
    for op in insn.operands:
        if op.type == X86_OP_REG:
            parts.append(f"reg:{insn.reg_name(op.reg)}")
        elif op.type == X86_OP_IMM:
            parts.append(f"imm:{op.imm}")
        elif op.type == X86_OP_MEM:
            base = insn.reg_name(op.mem.base) if op.mem.base else ""
            if op.mem.index:
                index = insn.reg_name(op.mem.index)
                parts.append(f"mem:{base},{index},{op.mem.scale},{op.mem.disp}")
            else:
                parts.append(f"mem:{base},{op.mem.disp}")
        else:
            parts.append("other")
    return "|".join(parts)


def load(path):
    """Return (symbols, text_bytes, text_address, relocations).

    Each symbol maps to (address, size).  Each relocation maps to
    (offset, type, symbol name, section the relocation is applied to,
    addend, effective target address).  The effective target is resolved
    through the symbol's own section, because a local function is
    referenced as a section symbol plus an addend.
    """
    with open(path, "rb") as handle:
        elf = ELFFile(handle)
        symbols = {}
        symtab = elf.get_section_by_name(".symtab")
        if symtab is not None:
            for sym in symtab.iter_symbols():
                if sym.name and sym["st_value"]:
                    symbols.setdefault(sym.name, (sym["st_value"], sym["st_size"]))
        text = elf.get_section_by_name(".text")
        relocs = []
        for section in elf.iter_sections():
            if not (section.name.startswith(".rela") or section.name.startswith(".rel")):
                continue
            sec_symtab = elf.get_section(section["sh_link"])
            # sh_info names the section the relocations are applied to.
            target_section = elf.get_section(section["sh_info"]).name
            for reloc in section.iter_relocations():
                target = None
                effective = None
                if sec_symtab is not None:
                    symbol = sec_symtab.get_symbol(reloc["r_info_sym"])
                    target = symbol.name
                    addend = reloc["r_addend"] or 0
                    shndx = symbol["st_shndx"]
                    if isinstance(shndx, int) and 0 < shndx < elf.num_sections():
                        base = elf.get_section(shndx)["sh_addr"]
                    else:
                        base = symbol["st_value"]
                    effective = base + addend
                relocs.append((section["sh_addr"] + reloc["r_offset"],
                               reloc["r_info_type"], target, target_section,
                               reloc["r_addend"], effective))
        return symbols, text.data(), text["sh_addr"], relocs


def symbol_bytes(path, name, count):
    """Return `count` bytes of the named symbol's storage, or None."""
    with open(path, "rb") as handle:
        elf = ELFFile(handle)
        symtab = elf.get_section_by_name(".symtab")
        if symtab is None:
            return None
        symbol = None
        for sym in symtab.iter_symbols():
            if sym.name == name:
                symbol = sym
                break
        if symbol is None:
            return None
        for section in elf.iter_sections():
            start = section["sh_addr"]
            if start <= symbol["st_value"] < start + section["sh_size"]:
                data = section.data()
                offset = symbol["st_value"] - start
                return bytes(data[offset:offset + count])
        return None


def main():
    if len(sys.argv) != 2:
        print("usage: check_maxwell_fecs_image_layout.py <path-to-pinned-module>",
              file=sys.stderr)
        return 2
    module = Path(sys.argv[1])
    if not module.is_file():
        print(f"no such module: {module}", file=sys.stderr)
        return 2

    symbols, text, text_addr, relocs = load(module)
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True

    checks = {}
    detail = {}
    for name, wanted in EXPECTED.items():
        if name not in symbols:
            checks[f"{name}.present"] = False
            detail[name] = "symbol not found"
            continue
        checks[f"{name}.present"] = True
        start, size = symbols[name]
        offset = start - text_addr
        # Disassemble exactly the symbol's own extent, so a short function
        # cannot borrow instructions from its neighbour.
        chunk = bytes(text[offset:offset + size])
        seen = {}
        for insn in md.disasm(chunk, start):
            sig = signature(insn)
            seen.setdefault(sig, insn.address)
        for label, (mnemonic, operands) in wanted.items():
            wanted_sig = canonical(mnemonic, operands)
            hit = seen.get(wanted_sig)
            checks[f"{name}.{label}"] = hit is not None
            if hit is not None:
                detail.setdefault(name, {})[label] = hex(hit)

    # The FECS assembly routine must be reachable through the engine method
    # table: a 64-bit relocation applied to .rodata pointing at it.
    fecs_relocs = [r for r in relocs if r[2] == "_nv027605rm"]
    checks["fecs_assembly_bound_by_rodata_reloc"] = any(
        r[1] == R_X86_64_64 and r[3] == ".rodata" for r in fecs_relocs)
    detail["fecs_assembly_relocs"] = [
        (hex(r[0]), r[1], r[3]) for r in fecs_relocs]

    # The GPCCS assembly routine is installed as a method pointer by a
    # 32-bit relocation applied to .text, not through a .rodata table.
    gpccs_relocs = [r for r in relocs if r[2] == "_nv029864rm"]
    checks["gpccs_assembly_installed_by_text_reloc"] = any(
        r[1] == R_X86_64_32S and r[3] == ".text" for r in gpccs_relocs)
    checks["gpccs_assembly_not_in_rodata_table"] = not any(
        r[3] == ".rodata" for r in gpccs_relocs)
    detail["gpccs_assembly_relocs"] = [
        (hex(r[0]), r[1], r[3]) for r in gpccs_relocs]

    # The FECS engine method installer must offer both constant predicates
    # into the predicate slot at +0x1a8, so that the chip path can pick.
    # The match is on the *immediate field* of the decoded store, not merely
    # on a relocation somewhere inside the function.
    if "_nv005875rm" in symbols:
        start, size = symbols["_nv005875rm"]
        offset = start - text_addr
        chunk = bytes(text[offset:offset + size])
        by_offset = {r[0]: r for r in relocs}
        stores = {}
        for insn in md.disasm(chunk, start):
            if insn.mnemonic != "mov" or len(insn.operands) != 2:
                continue
            dst, src = insn.operands
            if dst.type != X86_OP_MEM or src.type != X86_OP_IMM:
                continue
            if insn.reg_name(dst.mem.base) != "rdi" or dst.mem.disp != 0x1A8:
                continue
            # the 32-bit immediate is the last four bytes of the instruction
            stores[insn.address + insn.size - 4] = insn.address
        for predicate in ("_nv027615rm", "_nv027614rm"):
            if predicate not in symbols:
                checks[f"installer_offers_{predicate}_at_1a8"] = False
                continue
            address = symbols[predicate][0]
            hits = []
            for imm_offset, insn_address in stores.items():
                reloc = by_offset.get(imm_offset)
                if reloc and reloc[1] == R_X86_64_32S and reloc[5] == address:
                    hits.append(hex(insn_address))
            checks[f"installer_offers_{predicate}_at_1a8"] = bool(hits)
            detail[f"installer_{predicate}_stores"] = hits
    else:
        checks["installer_offers__nv027615rm_at_1a8"] = False
        checks["installer_offers__nv027614rm_at_1a8"] = False

    # The FECS engine's chip descriptor is looked up by an id carried by the
    # static key object _nv002957rm: the lookup helper reads its second
    # dword, the lookup id.
    key_bytes = symbol_bytes(module, "_nv002957rm", 8)
    checks["descriptor_key_object_present"] = key_bytes is not None
    if key_bytes is not None and len(key_bytes) >= 8:
        index, key = struct.unpack("<II", key_bytes)
        detail["descriptor_key_index"] = hex(index)
        detail["descriptor_key_value"] = hex(key)
        # The first dword is what the key object carries; it is not
        # established here to be GM107's chip HAL index. The lookup helper
        # reads the *second* dword, the lookup id.
        checks["descriptor_key_object_first_dword"] = index == 0x18
        checks["descriptor_key_value"] = key == 0x0074BC71
    else:
        checks["descriptor_key_object_first_dword"] = False
        checks["descriptor_key_value"] = False

    # The engine constructor must load that key object into %rsi and pass
    # it to the lookup helper, which takes the key from the object's +0x4.
    if "_nv006485rm" in symbols:
        start, size = symbols["_nv006485rm"]
        span = range(start, start + size)
        key_refs = [r for r in relocs
                    if r[2] == "_nv002957rm" and r[1] == R_X86_64_32S
                    and r[0] in span]
        checks["constructor_loads_descriptor_key_object"] = bool(key_refs)
        detail["constructor_key_relocs"] = [hex(r[0]) for r in key_refs]
    else:
        checks["constructor_loads_descriptor_key_object"] = False

    report = {
        "passed": all(checks.values()),
        "checks": checks,
        "detail": detail,
        "module_name": module.name,
        "module_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
        "scope": (
            "Static checks of the pinned 580.178.04 module only. This is an "
            "instruction-presence check: it confirms that the named "
            "instructions are still present inside the named functions. It "
            "does not follow branch destinations, does not prove which path "
            "GM107 takes, does not show that the GM107 mode is 1, and does "
            "not show that the GR image load works on hardware."
        ),
    }
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
