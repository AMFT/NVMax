#!/usr/bin/env python3
"""Recover a chip's original PF GPU-object metadata by executing the closed driver.

`tools/gpu_generate_pf_constructor_metadata.py` recovers the same facts for the
GV100 only, because that is the only chip whose constructor was ported. This
tool does the same recovery for an arbitrary chip identity, so a Maxwell or
Pascal card can be given the constructor its own chip HAL produces instead of
GV100's.

Two original functions are executed in isolated private RAM; no hardware and no
kernel are involved:

* `_nv006506rm` builds the selected GpuArch root object. Its image carries the
  chip HAL index the original selected at offset 0x48 and the four selected
  factors (architecture/implementation, hidrev/tegra type) at 0x88 and 0x90.
* `_nv005722rm` binds the GPU object's four HAL binders and `_nv005825rm`
  initializes the selected GPU metadata fields. The ordered stores they perform
  are the constructor metadata.

Usage:

    gpu_recover_chip_pf_metadata.py --binary <nv-kernel object> \
        --arch 0x11 --impl 0x7 [--runtime 3] [--out-dir DIR] [--control]

`--control` recovers GV100 (0x14/0x0) instead of the requested chip and compares
the result against the committed GV100 table, which is how a second build of the
closed driver is shown to be address-identical to the one the committed table
was recovered from.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=UserWarning, module="unicorn")
from elftools.elf.elffile import ELFFile  # noqa: E402
from unicorn import (UC_ARCH_X86, UC_HOOK_CODE, UC_HOOK_MEM_INVALID,  # noqa: E402
                      UC_HOOK_MEM_WRITE, UC_MODE_64, Uc)
from unicorn.x86_const import *  # noqa: E402,F403

TEXT, RO, DATA, BSS = 0x10000000, 0x18000000, 0x21000000, 0x22000000
GPU, STACK, STUB, STOP = 0x24000000, 0x40000000, 0x50000000, 0x60000000
# The original object's own virtual image: section bases used to normalize an
# emulated address back to the closed driver's address space.
IMAGE_BASES = {TEXT: 0x0616F810, RO: 0x0111D660, DATA: 0x00F7E890, BSS: 0x05FD2180}
BSS_SIZE = 0x19D688


def build_emulator(path: Path):
    """Load the closed-driver object, relocate it and return the Unicorn state."""
    with path.open("rb") as stream:
        elf = ELFFile(stream)
        sections = list(elf.iter_sections())
        index = {section.name: number for number, section in enumerate(sections)}
        # The four canonical sections keep the fixed bases the recovered tables
        # are normalized against. Every other allocated section (a kernel module
        # carries `.init.text`, `.exit.data`, `.gnu.linkonce.this_module` and
        # friends) is mapped into its own region so relocations that name a
        # symbol in one of them still resolve to real, distinct storage.
        canonical = {".text": TEXT, ".rodata": RO, ".data": DATA, ".bss": BSS}
        allocated = [
            section for section in sections
            if section["sh_flags"] & 0x2 and section["sh_size"]
            and section["sh_type"] in ("SHT_PROGBITS", "SHT_NOBITS")
        ]
        extra_base = 0x70000000
        bases: dict[int, int] = {}
        buffers: dict[str, bytearray] = {}
        for section in allocated:
            name = section.name
            if name in canonical:
                base = canonical[name]
            else:
                base = extra_base
                extra_base += (section["sh_size"] + 0xFFF) & ~0xFFF
                extra_base += 0x10000
            bases[index[name]] = base
            buffers[name] = bytearray(
                section["sh_size"] if section["sh_type"] == "SHT_NOBITS" else section.data()
            )
        symbols = list(elf.get_section_by_name(".symtab").iter_symbols())
        nobits = {name for name, buffer in buffers.items()
                  if elf.get_section_by_name(name)["sh_type"] == "SHT_NOBITS"}
        undefined: dict[str, int] = {}
        hooks: dict[int, str] = {}
        targets: dict[int, int] = {}
        defined = {symbol.name: symbol for symbol in symbols}
        for name, buffer in buffers.items():
            if name == ".bss" or buffers[name] is None:
                continue
            rela = elf.get_section_by_name(".rela" + name)
            if rela is None:
                continue
            base = bases[index[name]]
            for rel in rela.iter_relocations():
                offset = rel["r_offset"]
                symbol_index = rel["r_info_sym"]
                kind = rel["r_info_type"]
                if symbol_index not in targets:
                    symbol = symbols[symbol_index]
                    target = bases.get(symbol["st_shndx"])
                    if target is not None:
                        target += symbol["st_value"]
                    elif symbol["st_shndx"] == "SHN_UNDEF":
                        target = undefined.setdefault(symbol.name, STUB + 0x100 + len(undefined) * 16)
                        hooks[target] = symbol.name
                    elif symbol["st_shndx"] == "SHN_ABS":
                        target = symbol["st_value"]
                    else:
                        raise AssertionError((symbol.name, symbol["st_shndx"]))
                    targets[symbol_index] = target
                target = targets[symbol_index]
                # 1 = R_X86_64_64, 24 = R_X86_64_PC64 (absolute / PC-relative 64-bit),
                # 2/4 = R_X86_64_PC32/PLT32, 10/11 = R_X86_64_32/32S.
                if kind in (2, 4, 24):
                    value = target + rel["r_addend"] - (base + offset)
                else:
                    value = target + rel["r_addend"]
                if kind in (1, 24):
                    struct.pack_into("<Q", buffer, offset, value & 0xFFFFFFFFFFFFFFFF)
                elif kind in (2, 4, 10, 11):
                    struct.pack_into("<I", buffer, offset, value & 0xFFFFFFFF)
                else:
                    raise AssertionError(kind)

    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    sizes = {}
    for name, buffer in buffers.items():
        base = bases[index[name]]
        uc.mem_map(base, (len(buffer) + 4095) & ~4095)
        if name not in nobits:
            uc.mem_write(base, bytes(buffer))
        sizes[name] = len(buffer)
    uc.mem_map(STACK, 0x20000)
    uc.mem_map(STUB, 0x400000)
    uc.mem_map(STOP, 4096)
    uc.mem_map(GPU, 0x10000)
    uc.mem_map(GPU + 0x10000, 0x20000)
    return {
        "uc": uc,
        "defined": defined,
        "hooks": hooks,
        "sizes": sizes,
        "bases": bases,
        "index": index,
        "visited": set(),
        "stores": [],
        "allocations": 0,
        "alloc_next": GPU + 0x10000,
        "external": [],
    }


def install_hooks(state) -> None:
    uc = state["uc"]
    hooks = state["hooks"]
    defined = state["defined"]
    # Scripted leaves: the original allocator and the two diagnostic leaves are
    # replaced by fixtures so instruction execution stays inside private RAM.
    for name in ("_nv052687rm",):
        hooks[TEXT + defined[name]["st_value"]] = "allocate_leaf"
    for name in ("_nv047869rm", "_nv046745rm"):
        hooks[TEXT + defined[name]["st_value"]] = "diagnostic_leaf"

    def ret(value=0):
        sp = uc.reg_read(UC_X86_REG_RSP)
        target = int.from_bytes(uc.mem_read(sp, 8), "little")
        uc.reg_write(UC_X86_REG_RAX, value)
        uc.reg_write(UC_X86_REG_RSP, sp + 8)
        uc.reg_write(UC_X86_REG_RIP, target)

    def code_hook(emu, address, size, user):
        if address == STOP:
            emu.emu_stop()
            return
        name = hooks.get(address)
        if name is None:
            return
        if name.startswith("__x86_indirect_thunk_"):
            emu.reg_write(UC_X86_REG_RIP, emu.reg_read(globals()["UC_X86_REG_" + name.split("_")[-1].upper()]))
            return
        if name == "diagnostic_leaf":
            ret()
            return
        if name == "allocate_leaf":
            index = state["allocations"]
            state["allocations"] += 1
            if index == 99:
                ret()
                return
            result = state["alloc_next"]
            state["alloc_next"] += (emu.reg_read(UC_X86_REG_RDI) + 15) & ~15
            ret(result)
            return
        if name == "__x86_return_thunk":
            # The kernel's return thunk: the callee already popped its frame and
            # left the result in %rax, so this returns to the original caller.
            ret()
            return
        if name in ("os_mem_set", "memset"):
            address = emu.reg_read(UC_X86_REG_RDI)
            emu.mem_write(address, bytes([emu.reg_read(UC_X86_REG_RSI) & 255]) * emu.reg_read(UC_X86_REG_RDX))
            ret(address)
            return
        if name in ("os_mem_copy", "memcpy", "memmove"):
            address = emu.reg_read(UC_X86_REG_RDI)
            emu.mem_write(address, bytes(emu.mem_read(emu.reg_read(UC_X86_REG_RSI), emu.reg_read(UC_X86_REG_RDX))))
            ret(address)
            return
        if name in ("os_log", "os_dbg_breakpoint", "os_debug_breakpoint"):
            ret()
            return
        if name in ("__fentry__", "__fentry___(void)"):
            # ftrace instrumentation entry: a production no-op that returns.
            ret()
            return
        state["external"].append(name)
        raise AssertionError(("unexpected external service", name, hex(address)))

    def write_hook(emu, access, address, size, value, user):
        if GPU <= address < GPU + 0x6E70:
            state["stores"].append((address - GPU, size, value & ((1 << (size * 8)) - 1)))

    uc.hook_add(UC_HOOK_CODE, code_hook)
    uc.hook_add(UC_HOOK_MEM_WRITE, write_hook)

    def invalid(emu, access, address, size, value, user):
        pc = emu.reg_read(UC_X86_REG_RIP)
        emu.emu_stop()
        raise AssertionError(("invalid memory access", hex(address), "PC", hex(pc)))

    uc.hook_add(UC_HOOK_MEM_INVALID, invalid)


def call(state, name: str, args: list[int]) -> None:
    """Call an original function with the SysV ABI and stop at its return."""
    uc = state["uc"]
    for reg in (UC_X86_REG_RAX, UC_X86_REG_RBX, UC_X86_REG_RCX, UC_X86_REG_RDX,
                UC_X86_REG_R8, UC_X86_REG_R9, UC_X86_REG_R10, UC_X86_REG_R11,
                UC_X86_REG_R12, UC_X86_REG_R13, UC_X86_REG_R14, UC_X86_REG_R15):
        uc.reg_write(reg, 0)
    for reg, value in zip((UC_X86_REG_RDI, UC_X86_REG_RSI, UC_X86_REG_RDX,
                           UC_X86_REG_RCX, UC_X86_REG_R8, UC_X86_REG_R9), args):
        uc.reg_write(reg, value)
    uc.mem_write(STACK, bytes(0x10000))
    uc.reg_write(UC_X86_REG_RBP, STACK + 0x8000)
    uc.reg_write(UC_X86_REG_RSP, STACK + 0xFFF8)
    uc.mem_write(STACK + 0xFFF8, struct.pack("<Q", STOP))
    for index, value in enumerate(args[6:]):
        uc.mem_write(STACK + 0x10000 + index * 8, struct.pack("<Q", value))
    entry = TEXT + state["defined"][name]["st_value"]
    try:
        uc.emu_start(entry, STOP, count=4000000)
    except Exception as exc:
        rip = uc.reg_read(UC_X86_REG_RIP)
        nearest = max((address for address in state["defined"]
                       if state["defined"][address].name and
                       TEXT + state["defined"][address]["st_value"] <= rip),
                      default=0)
        offset = rip - nearest if isinstance(nearest, int) else 0
        raise AssertionError((name, "emulation stopped", hex(rip), hex(offset),
                              exc)) from exc
    assert uc.reg_read(UC_X86_REG_RIP) == STOP, f"{name} did not return"


def normalize(state, value: int) -> tuple[str, int, str]:
    """Map an emulated address back into the closed driver's own address space."""
    sizes = state["sizes"]
    for name, base, size in ((".text", TEXT, sizes[".text"]), (".rodata", RO, sizes[".rodata"]),
                             (".data", DATA, sizes[".data"]), (".bss", BSS, BSS_SIZE)):
        if base <= value < base + size:
            return "Constant", value - base + IMAGE_BASES[base], name
    return "Constant", value, "other"


def map_region(state, address: int, size: int) -> None:
    """Map a scratch region, ignoring a region that is already mapped."""
    try:
        state["uc"].mem_map(address, size)
    except Exception:
        pass


def recover_architecture(state, arch: int, impl: int) -> dict:
    """Execute `_nv006506rm` and decode the selected GpuArch factors."""
    uc = state["uc"]
    arch_base, output = GPU + 0x30000, GPU + 0x40000
    map_region(state, arch_base, 0x2000)
    map_region(state, output, 0x1000)
    images = []
    for pattern in (0, 0xA5):
        uc.mem_write(arch_base, bytes([pattern]) * 0x98)
        uc.mem_write(output, bytes(8))
        state["alloc_next"] = arch_base
        state["allocations"] = 0
        call(state, "_nv006506rm", [output, 0, 0, arch, impl, 0, 0, arch, impl, 0, 0, 0])
        assert uc.reg_read(UC_X86_REG_RAX) == 0, "006506 returned non-zero"
        assert int.from_bytes(uc.mem_read(output, 8), "little") == arch_base
        assert state["allocations"] == 1
        images.append(bytes(uc.mem_read(arch_base, 0x98)))
    assert images[0] == images[1], "GpuArch image depends on prior bytes"
    image = images[0]

    def word(offset: int) -> int:
        return struct.unpack_from("<Q", image, offset)[0]

    return {
        "chip_hal_index": word(0x48),
        "architecture": word(0x88) & 0xFFFFFFFF,
        "implementation": (word(0x88) >> 32) & 0xFFFFFFFF,
        "hidrev": word(0x90) & 0xFFFFFFFF,
        "tegra_type": (word(0x90) >> 32) & 0xFFFFFFFF,
        "method_0x68": word(0x68),
        "method_0x70": word(0x70),
        "method_0x78": word(0x78),
        "method_0x80": word(0x80),
        "image": list(image),
    }


def recover_constructor(state, arch: int, impl: int, runtime: int) -> dict:
    """Execute `_nv005722rm` + `_nv005825rm` and capture the ordered stores."""
    uc = state["uc"]
    outputs = []
    for pattern in (0, 0xA5):
        uc.mem_write(GPU, bytes([pattern]) * 0x6E70)
        state["stores"] = []
        call(state, "_nv005722rm", [GPU, arch, impl, 0, 0, runtime, 0])
        binding_len = len(state["stores"])
        call(state, "_nv005825rm", [GPU])
        outputs.append((binding_len, list(state["stores"])))
    assert outputs[0][1] == outputs[1][1], "constructor metadata depends on prior bytes"
    binding_len, stores = outputs[0]
    rows = []
    for offset, size, value in stores:
        if GPU <= value < GPU + 0x6E70:
            kind, value, section = "Gpu", value - GPU, "gpu"
        else:
            kind, value, section = normalize(state, value)
        rows.append({"offset": offset, "width": size * 8, "kind": kind,
                     "value": value, "section": section})
    return {"binding_stores": binding_len, "rows": rows}


def rust_table(rows: list[dict], label: str, const: str = "CHIP_PF_METADATA") -> str:
    body = "".join(
        f"Store{{offset:{row['offset']},width:{row['width']},value:Value::{row['kind']}({row['value']})}},\n"
        for row in rows
    )
    return (f"// Actual original005722 +005825 instruction-store trace; {label}.\n"
            "#[rustfmt::skip]\n"
            f"const {const}:&[Store]=&[\n{body}];\n")


def committed_rows(path: Path) -> list[tuple[int, int, str, int]]:
    """Parse the committed GV100 metadata table back into comparable rows."""
    rows = []
    text = path.read_text()
    for line in text.splitlines():
        if not line.startswith("Store{offset:"):
            continue
        body = line[len("Store{offset:"):].rstrip("},")
        parts = body.split(",")
        kind, value = parts[2].strip().removeprefix("value:Value::").split("(")
        rows.append((
            int(parts[0].strip().removeprefix("offset:")),
            int(parts[1].strip().removeprefix("width:")),
            kind,
            int(value.rstrip(")")),
        ))
    return rows


def normalize_word(state, word: int, deltas: dict[str, int]) -> int:
    """Map one emulated absolute address into the closed driver's address space.

    The emulator maps every section at a fixed base, and the recovered artifact
    lays its sections out slightly differently from the prebuilt RM object the
    committed tables came from.  Both differences have to be undone: the
    section base moves the address, the per-section shift moves the symbol
    inside it.
    """
    if TEXT <= word < TEXT + state["sizes"][".text"]:
        return word - TEXT + IMAGE_BASES[TEXT] - deltas.get(".text", 0)
    if RO <= word < RO + state["sizes"][".rodata"]:
        return word - RO + IMAGE_BASES[RO] - deltas.get(".rodata", 0)
    if DATA <= word < DATA + state["sizes"][".data"]:
        return word - DATA + IMAGE_BASES[DATA] - deltas.get(".data", 0)
    return word


def architecture_words(state, image: bytes, deltas: dict[str, int]) -> list[int]:
    """Decode the 0x98-byte GpuArch image into words, correcting address shifts."""
    words = [struct.unpack_from("<Q", image, offset)[0] for offset in range(0, 0x98, 8)]
    return [normalize_word(state, word, deltas) for word in words]


def committed_architecture_bytes(repo: Path) -> bytes:
    """The committed original GpuArch image, byte for byte."""
    text = (repo / "src/nvidia/src/gpu/gpu_arch_original.rs").read_text()
    body = text[text.index("=[", text.index("ORIGINAL_ARCHITECTURE")) + 2:text.index("];")]
    return bytes(int(value) for value in re.findall(r"\d+", body))


def control_deltas(state, binary: Path, repo: Path) -> tuple[dict[str, int], bool]:
    """Measure the per-section address shift against the committed GV100 table.

    The committed tables were recovered from the driver's prebuilt RM object. A
    locally built module of the same source lays its sections out differently,
    so every recovered address in a section is shifted by one constant. The
    shift is only accepted when correcting it reproduces the committed GV100
    table byte for byte, which proves the same correction applies to another
    chip.
    """
    committed = committed_rows(repo / "src/nvidia/src/gpu/pf_constructor_metadata.rs")
    if not committed:
        return {}, False
    control_state = build_emulator(binary)
    install_hooks(control_state)
    control = recover_constructor(control_state, 0x14, 0, 3)
    measured: dict[str, set[int]] = {}
    for row, want in zip(control["rows"], committed):
        if row["kind"] != "Constant":
            continue
        if (row["offset"], row["width"], row["kind"]) != want[:3]:
            raise AssertionError("control row order differs from the committed table")
        measured.setdefault(row["section"], set()).add(row["value"] - want[3])
    shifts = {section: sorted(values) for section, values in measured.items()}
    print(f"control rows: {len(control['rows'])} recovered / {len(committed)} committed")
    for section, values in shifts.items():
        print(f"  address shift for {section}: {values}")
    if not all(len(values) == 1 for values in shifts.values()):
        print("address shift is not constant per section; no correction applied")
        return {}, False
    deltas = {section: values[0] for section, values in shifts.items()}
    corrected = [
        (row["offset"], row["width"], row["kind"],
         row["value"] - deltas.get(row["section"], 0) if row["kind"] == "Constant" else row["value"])
        for row in control["rows"]
    ]
    verified = corrected == committed
    print(f"control corrected to the committed address space: {verified}")
    if not verified:
        for index, (got, want) in enumerate(zip(corrected, committed)):
            if got != want:
                print(f"  first difference at row {index}: corrected {got} committed {want}")
                break
        return {}, False
    return deltas, True


def control_architecture_image(state, binary: Path, repo: Path, deltas: dict[str, int]) -> bool:
    """The corrected GV100 GpuArch image must equal the committed original image.

    This is the strongest control the recovery has: the driver reproduces the
    original's GpuArch image byte for byte, so the recovered words for the
    GV100 have to land on exactly the committed bytes.
    """
    control_state = build_emulator(binary)
    install_hooks(control_state)
    control = recover_architecture(control_state, 0x14, 0)
    words = architecture_words(control_state, bytes(control["image"]), deltas)
    recovered = b"".join(struct.pack("<Q", word) for word in words)
    committed = committed_architecture_bytes(repo)
    if recovered != committed:
        print("control GpuArch image does not reproduce the committed original image")
        for offset in range(0, min(len(recovered), len(committed)), 8):
            got = struct.unpack_from("<Q", recovered, offset)[0]
            want = struct.unpack_from("<Q", committed, offset)[0]
            if got != want:
                print(f"  first difference at image offset {offset:#x}: "
                      f"recovered {got:#018x} committed {want:#018x}")
                break
        return False
    print("control GpuArch image reproduces the committed original image: True")
    return True


def rust_chip_module(state, rows: list[dict], words: list[int], label: str) -> str:
    body = "".join(
        f"Store{{offset:{row['offset']},width:{row['width']},value:Value::{row['kind']}({row['value']})}},\n"
        for row in rows
    )
    image = "".join(f"{byte}," for byte in struct.pack("<19Q", *words))
    return (
        f"// Actual original005722 +005825 constructor stores and006506 GpuArch image; {label}.\n"
        "#[rustfmt::skip]\n"
        f"pub const CHIP_PF_METADATA:&[Store]=&[\n{body}];\n"
        "#[rustfmt::skip]\n"
        f"pub const CHIP_ARCHITECTURE:[u8;0x98]=[\n{image}];\n"
    )


def recover_all_chips(state, binary: Path, repo: Path, out_dir: Path) -> None:
    """Recover the selected factors and index routines for every chip identity
    the project's own chip table lists."""
    text = (repo / "src/nvidia/src/hardware/generated.rs").read_text()
    block = text[text.index("pub static CHIPS"):]
    block = block[:block.index("];")]
    tuples = re.findall(r"ChipTuple \{ architecture: (\d+), implementation: (\d+), soc: (\d+) \}", block)
    identities = []
    for architecture, implementation, soc in tuples:
        if int(architecture) == 0:
            continue
        pair = (int(architecture), int(implementation))
        if pair not in identities:
            identities.append(pair)

    rows = []
    # The four index routines are absolute addresses in the original's own
    # address space. The emulator maps every section at a fixed base and the
    # recovered artifact lays its sections out differently from the prebuilt RM
    # object the committed tables came from, so both differences have to be
    # undone before the values can be written into the driver's image.
    deltas, deltas_verified = control_deltas(state, binary, repo)
    if not deltas_verified:
        raise SystemExit("the address-space control did not verify; no table is written")
    image_verified = control_architecture_image(state, binary, repo, deltas)
    if not image_verified:
        raise SystemExit("the GpuArch image control did not verify; no table is written")
    for architecture, implementation in identities:
        recovered = recover_architecture(state, architecture, implementation)
        routines = [
            normalize_word(state, recovered[key], deltas)
            for key in ("method_0x68", "method_0x70", "method_0x78", "method_0x80")
        ]
        rows.append({
            "architecture": architecture,
            "implementation": implementation,
            "hidrev": recovered["hidrev"],
            "tegra_type": recovered["tegra_type"],
            "chip_hal_index": recovered["chip_hal_index"],
            "index_routines": routines,
            "index_routines_emulated": [
                recovered["method_0x68"], recovered["method_0x70"],
                recovered["method_0x78"], recovered["method_0x80"],
            ],
        })
        print(f"  arch=0x{architecture:x} impl=0x{implementation:x} -> "
              f"chip HAL {recovered['chip_hal_index']} "
              f"factors=({recovered['architecture']}, {recovered['implementation']}, "
              f"{recovered['hidrev']}, {recovered['tegra_type']})")

    body = "".join(
        f"    ChipArchitecture {{ architecture: 0x{row['architecture']:x}, "
        f"implementation: 0x{row['implementation']:x}, hidrev: 0x{row['hidrev']:x}, "
        f"tegra_type: 0x{row['tegra_type']:x}, chip_hal_index: 0x{row['chip_hal_index']:x}, "
        f"index_routines: [0x{row['index_routines'][0]:x}, 0x{row['index_routines'][1]:x}, "
        f"0x{row['index_routines'][2]:x}, 0x{row['index_routines'][3]:x}] }},\n"
        for row in rows)
    module = (
        "// Selected chip factors, chip HAL index and the four selected index\n"
        "// routines, recovered by executing the closed driver's GpuArch root\n"
        "// constructor. The chip HAL index is the chip's own index in the\n"
        "// project's chip table, which is the factory slot the original binds.\n"
        "#[rustfmt::skip]\n"
        "pub const CHIP_ARCHITECTURES:&[ChipArchitecture]=&[\n" + body + "];\n")
    (out_dir / "chip_architectures.rs").write_text(module)
    (out_dir / "chip_architectures.json").write_text(json.dumps({
        "artifact": str(binary),
        "artifact_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "address_space_shift": deltas,
        "address_space_correction_verified": deltas_verified,
        "gpubarch_image_control_verified": image_verified,
        "chips": rows,
        "physical_gpu_access": False,
    }, indent=2) + "\n")
    print(f"wrote {out_dir / 'chip_architectures.rs'} ({len(rows)} chips)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="closed-driver RM object (ELF relocatable)")
    parser.add_argument("--arch", default="0x11", help="chip architecture (default 0x11, Maxwell)")
    parser.add_argument("--impl", default="0x7", help="chip implementation (default 0x7, GM204)")
    parser.add_argument("--runtime", default="3",
                        help="RM runtime variant (1=VF, 2=PF kernel-only, 3=PF monolithic)")
    parser.add_argument("--out-dir", default=None,
                        help="directory for the generated Rust table and report")
    parser.add_argument("--control", action="store_true",
                        help="recover GV100 and compare against the committed table")
    parser.add_argument("--all-chips", action="store_true",
                        help="recover the selected factors and index routines for every chip")
    args = parser.parse_args()

    binary = Path(args.binary)
    arch = int(args.arch, 0)
    impl = int(args.impl, 0)
    runtime = int(args.runtime, 0)
    repo = Path(__file__).resolve().parents[1]
    out_dir = Path(args.out_dir) if args.out_dir else repo / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)

    state = build_emulator(binary)
    install_hooks(state)

    if args.all_chips:
        recover_all_chips(state, binary, repo, out_dir)
        return 0

    architecture = recover_architecture(state, arch, impl)
    constructor = recover_constructor(state, arch, impl, runtime)

    # The committed tables were recovered from the driver's prebuilt RM object.
    # A locally built module of the same 580.178.04 source lays its own sections
    # out differently, so every recovered address in a section is shifted by one
    # constant. The GV100 control measures that shift per section; the shift is
    # only accepted when correcting it reproduces the committed GV100 table
    # byte for byte, which proves the same correction applies to another chip.
    deltas: dict[str, int] = {}
    correction_verified = False
    committed = committed_rows(repo / "src/nvidia/src/gpu/pf_constructor_metadata.rs")
    if committed:
        deltas, correction_verified = control_deltas(state, binary, repo)
        control_state = build_emulator(binary)
        install_hooks(control_state)
        control_arch = recover_architecture(control_state, 0x14, 0)
        print(f"control GV100 chip HAL index: 0x{control_arch['chip_hal_index']:x} "
              f"(committed table is chipHAL23)")

    rows = constructor["rows"]
    if deltas:
        rows = [
            {**row, "value": row["value"] - deltas.get(row["section"], 0)
             if row["kind"] == "Constant" else row["value"]}
            for row in rows
        ]

    report = {
        "artifact": str(binary),
        "artifact_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "requested_architecture": arch,
        "requested_implementation": impl,
        "runtime": runtime,
        "selected_chip_hal_index": architecture["chip_hal_index"],
        "selected_factors": {
            "architecture": architecture["architecture"],
            "implementation": architecture["implementation"],
            "hidrev": architecture["hidrev"],
            "tegra_type": architecture["tegra_type"],
        },
        "selected_methods": {
            "0x68": architecture["method_0x68"],
            "0x70": architecture["method_0x70"],
            "0x78": architecture["method_0x78"],
            "0x80": architecture["method_0x80"],
        },
        "constructor_binding_stores": constructor["binding_stores"],
        "constructor_ordered_stores": len(rows),
        "address_space_shift": deltas,
        "address_space_correction_verified": correction_verified,
        "constructor_rows": rows,
        "external_services_reached": sorted(set(state["external"])),
        "physical_gpu_access": False,
    }
    label = (f"arch0x{arch:x}/impl0x{impl:x}/runtime{runtime}/"
             f"chipHAL0x{architecture['chip_hal_index']:x}")
    name = f"pf-constructor-chip-{arch:x}-{impl:x}.rs"
    words = architecture_words(state, bytes(architecture["image"]), deltas)
    (out_dir / name).write_text(rust_chip_module(state, rows, words, label))
    report_path = out_dir / f"pf-constructor-chip-{arch:x}-{impl:x}.json"
    report["architecture_words"] = words
    report_path.write_text(json.dumps(report, indent=2) + "\n")

    print(f"chip HAL index selected by the original: 0x{architecture['chip_hal_index']:x}")
    print(f"factors: arch=0x{architecture['architecture']:x} impl=0x{architecture['implementation']:x} "
          f"hidrev=0x{architecture['hidrev']:x} tegra=0x{architecture['tegra_type']:x}")
    print(f"constructor stores: {len(rows)} "
          f"({constructor['binding_stores']} binding stores)")
    print(f"wrote {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
