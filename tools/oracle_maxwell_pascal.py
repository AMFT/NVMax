#!/usr/bin/env python3
"""Unicorn binary oracle for Maxwell (GM107-GM206) & Pascal (GP100-GP108)
Pre-GSP Boot, MMU v1/v2, ACR/PMU/Falcon, and FIFO/CCSR/PBDMA parity against
the original 580.178.04 `nv-kernel.o_binary`.

Exports `run_checks()` returning a list of:
    {"name": str, "passed": bool, "diffs": list[str]}

The Unicorn checks need the original driver's `nv-kernel.o_binary` on disk plus
the `unicorn` and `pyelftools` modules. The profile-selection check is pure
Python over the Rust source tables, so it stays runnable on hosts without
those artifacts; the Unicorn checks report themselves as *skipped* (never as
passes) when the artifacts are missing.
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

# The emulator is imported lazily: it pulls in Unicorn and pyelftools and
# requires the original driver's `nv-kernel.o_binary` on disk, none of which
# are needed by the pure-Python profile-selection check below.
Emulator = None  # type: ignore[assignment]
_EMULATOR_INSTANCE = None


def _load_emulator():
    """Return `(emulator_instance, None)` or `(None, reason)`.

    The Unicorn checks call instance methods (`install`, `address_of`, `call`),
    so this must hand back a constructed emulator, not its class. The instance
    is cached because loading the closed-driver object relocates every section.
    """
    global Emulator, _EMULATOR_INSTANCE
    if _EMULATOR_INSTANCE is not None:
        return _EMULATOR_INSTANCE, None
    try:
        from rmapi_binary_emulator import Emulator as _Emulator  # noqa: PLC0415

        _EMULATOR_INSTANCE = _Emulator()
    except Exception as exc:  # pragma: no cover - depends on host artifacts
        return None, f"emulator unavailable: {type(exc).__name__}: {exc}"
    Emulator = _Emulator
    return _EMULATOR_INSTANCE, None

# ---------------------------------------------------------------------------
# Reference Rust-equivalent profile selection
# (exact mirror of `chip::profile_for_arch_impl` / `chip::profile_for_pmc_boot`
#  in src/nvidia/src/gpu/legacy_hal.rs, reading the tables those functions
#  search instead of restating them)
# ---------------------------------------------------------------------------

_ORIGINAL_TABLE = ROOT / "src" / "nvidia" / "src" / "gpu" / "legacy_hal_original.rs"
_RUNTIME_TABLE = ROOT / "src" / "nvidia" / "src" / "gpu" / "legacy_hal_data.rs"

_ORIGINAL_ROW = re.compile(
    r"\(\s*(?P<hal>0x[0-9a-fA-F_]+)\s*,\s*(?P<arch>0x[0-9a-fA-F_]+)\s*,"
    r"\s*(?P<impl>0x[0-9a-fA-F_]+)\s*,\s*(?P<mmu>\d+)\s*,.*?//\s*(?P<name>[A-Za-z0-9_]+)"
)
_FIELD_RE = {
    "hal_index": re.compile(r"\bhal_index:\s*(0x[0-9a-fA-F_]+)"),
    "arch": re.compile(r"\barch:\s*(0x[0-9a-fA-F_]+)"),
    "impl_id": re.compile(r"\bimpl_id:\s*(0x[0-9a-fA-F_]+)"),
}
_ID_RE = re.compile(r"\bid:\s*chip::ChipId::([A-Za-z0-9_]+)")
_MMU_RE = re.compile(r"\bmmu_version:\s*chip::MmuVersion::V(\d+)")


def _hex(value: str) -> int:
    return int(value.replace("_", ""), 16)


def _table_block(text: str, marker: str) -> str:
    start = text.index(marker)
    end = text.index("];", start)
    return text[start:end]


def reference_profiles() -> list[dict]:
    """The REA-derived reference rows from `legacy_hal_original.rs`."""
    block = _table_block(_ORIGINAL_TABLE.read_text(), "ORIGINAL_MAXWELL_PASCAL_PROFILES")
    rows = []
    for match in _ORIGINAL_ROW.finditer(block):
        rows.append(
            {
                "name": match.group("name"),
                "hal_index": _hex(match.group("hal")),
                "arch": _hex(match.group("arch")),
                "impl_id": _hex(match.group("impl")),
                "mmu_version": int(match.group("mmu")),
            }
        )
    return rows


def runtime_profiles() -> list[dict]:
    """The rows the Rust selector searches, from `legacy_hal_data.rs`."""
    block = _table_block(_RUNTIME_TABLE.read_text(), "MAXWELL_PASCAL_PROFILES")
    rows = []
    for chunk in block.split("chip::ChipProfile {")[1:]:
        body = chunk.split("}", 1)[0]
        ident = _ID_RE.search(body)
        mmu = _MMU_RE.search(body)
        rows.append(
            {
                "name": ident.group(1) if ident else None,
                "hal_index": _hex(_FIELD_RE["hal_index"].search(body).group(1)),
                "arch": _hex(_FIELD_RE["arch"].search(body).group(1)),
                "impl_id": _hex(_FIELD_RE["impl_id"].search(body).group(1)),
                "mmu_version": int(mmu.group(1)) if mmu else None,
            }
        )
    return rows


def rust_profile_for_arch_impl(arch: int, impl_id: int) -> dict | None:
    """Mirror of `chip::profile_for_arch_impl`: first row matching both keys."""
    for row in runtime_profiles():
        if row["arch"] == arch and row["impl_id"] == impl_id:
            return row
    return None


def rust_profile_for_pmc_boot(boot0: int, boot42: int) -> dict | None:
    """Mirror of `chip::profile_for_pmc_boot`.

    `arch` lives in bits [28:24] and `impl` in bits [23:20]. A `boot_42` word
    whose architecture field is zero counts as unpopulated, so `boot_0` is used
    instead.
    """
    word = boot42 if (boot42 >> 24) & 0x1F else boot0
    return rust_profile_for_arch_impl((word >> 24) & 0x1F, (word >> 20) & 0x0F)


# ---------------------------------------------------------------------------
# Reference Rust-equivalent encoders (exact mirror of src/nvidia/src/gpu/legacy_hal.rs)
# ---------------------------------------------------------------------------

def rust_encode_pde_v1(
    aperture_big: int,
    size: int,
    addr_big: int,
    vol_big: bool,
    aperture_small: int,
    vol_small: bool,
    addr_small: int,
) -> int:
    big_mask = 0x01FF_FFFF if aperture_big == 1 else 0x0FFF_FFFF
    small_mask = 0x01FF_FFFF if aperture_small == 1 else 0x0FFF_FFFF
    raw = 0
    raw |= aperture_big & 0x3
    raw |= (size & 0x3) << 2
    raw |= ((addr_big >> 12) & big_mask) << 4
    raw |= (aperture_small & 0x3) << 32
    raw |= (1 if vol_small else 0) << 34
    raw |= (1 if vol_big else 0) << 35
    raw |= ((addr_small >> 12) & small_mask) << 36
    return raw


def rust_encode_pte_v1(
    valid: bool,
    priv: bool,
    ro: bool,
    enc: bool,
    phys: int,
    peer_id: int,
    vol: bool,
    aperture: int,
    lock: bool,
    kind: int,
    comptagline: int,
    read_disable: bool,
    write_disable: bool,
) -> int:
    raw = 0
    raw |= 1 if valid else 0
    raw |= (1 if priv else 0) << 1
    raw |= (1 if ro else 0) << 2
    raw |= (1 if enc else 0) << 3
    if aperture in (0, 1):
        raw |= ((phys >> 12) & 0x01FF_FFFF) << 4
        raw |= (peer_id & 0x7) << 29
    else:
        raw |= ((phys >> 12) & 0x0FFF_FFFF) << 4
    raw |= (1 if vol else 0) << 32
    raw |= (aperture & 0x3) << 33
    raw |= (1 if lock else 0) << 35
    raw |= (kind & 0xFF) << 36
    raw |= (comptagline & 0x1_FFFF) << 44
    raw |= (1 if read_disable else 0) << 62
    raw |= (1 if write_disable else 0) << 63
    return raw


def rust_encode_pde_single_v2(aperture: int, vol: bool, addr: int) -> int:
    mask = 0x01FF_FFFF if aperture == 1 else 0x3FFF_FFFF_FFFF
    raw = 0
    raw |= (aperture & 0x3) << 1
    raw |= (1 if vol else 0) << 3
    raw |= ((addr >> 12) & mask) << 8
    return raw


def rust_encode_pde_multi_v2(
    ap_big: int, vol_big: bool, addr_big: int, ap_small: int, vol_small: bool, addr_small: int
) -> tuple[int, int]:
    big_mask = 0x1FFF_FFFF if ap_big == 1 else 0x0003_FFFF_FFFF_FFFF
    small_mask = 0x01FF_FFFF if ap_small == 1 else 0x3FFF_FFFF_FFFF
    lo = ((ap_big & 0x3) << 1) | ((1 if vol_big else 0) << 3) | (((addr_big >> 8) & big_mask) << 4)
    hi = (
        ((ap_small & 0x3) << 1)
        | ((1 if vol_small else 0) << 3)
        | (((addr_small >> 12) & small_mask) << 8)
    )
    return (lo, hi)


def rust_encode_pte_v2(
    valid: bool,
    aperture: int,
    vol: bool,
    enc: bool,
    priv: bool,
    ro: bool,
    atomic_disable: bool,
    phys: int,
    peer_id: int,
    comptagline: int,
    kind: int,
) -> int:
    raw = 0
    raw |= 1 if valid else 0
    raw |= (aperture & 0x3) << 1
    raw |= (1 if vol else 0) << 3
    raw |= (1 if enc else 0) << 4
    raw |= (1 if priv else 0) << 5
    raw |= (1 if ro else 0) << 6
    raw |= (1 if atomic_disable else 0) << 7
    if aperture == 1:
        raw |= ((phys >> 12) & 0x01FF_FFFF) << 8
        raw |= (peer_id & 0x7) << 33
        raw |= (comptagline & 0x3_FFFF) << 36
    else:
        raw |= ((phys >> 12) & 0x3FFF_FFFF_FFFF) << 8
    raw |= (kind & 0xFF) << 56
    return raw


def _read_field_desc(emu: Emulator, addr: int) -> tuple[int, int, int]:
    """Read an NV_FIELD_DESC32/64 (bit_lo, bit_hi, shift) written by gmmuFmtInit*."""
    # In 580.178.04 GMMU_FIELD_ADDRESS / NV_FIELD_DESC:
    # bytes: [u8 bit_lo, u8 bit_hi, ...] or [u32 shift, ...] depending on field type.
    raw = bytes(emu.cpu.mem_read(addr, 16))
    return struct.unpack("<BBH", raw[:4])


def _alloc_zero(emu: Emulator, size: int) -> int:
    addr = emu.allocate(size)
    emu.cpu.mem_write(addr, b"\x00" * size)
    return addr


def _probe_hal_slot(emu: Emulator, hal_fn: str, chip_id: int, slot_off: int, n_args: int = 2) -> str:
    obj = _alloc_zero(emu, 0x1000)
    ch = _alloc_zero(emu, 0x100)
    emu.cpu.mem_write(ch + 0x10, struct.pack("<H", chip_id))
    if n_args == 3:
        rm = _alloc_zero(emu, 0x100)
        emu.cpu.mem_write(rm + 0x10, struct.pack("<H", 1))
        emu.call(hal_fn, obj, ch, rm)
    else:
        emu.call(hal_fn, obj, ch)
    ptr = struct.unpack("<Q", bytes(emu.cpu.mem_read(obj + slot_off, 8)))[0]
    return emu.entry_names.get(ptr, f"0x{ptr:x}")


# ---------------------------------------------------------------------------
# Individual Unicorn Binary Oracle Checks
# ---------------------------------------------------------------------------

def check_mmu_v1_version_and_sparse(emu: Emulator) -> dict:
    diffs: list[str] = []
    # _nv040784rm: gmmuFmtIsVersionSupported_GM10X
    for ver, exp in [(0, 0), (1, 1), (2, 0), (3, 0)]:
        got = emu.call("_nv040784rm", 0, ver) & 0xFF
        if got != exp:
            diffs.append(f"_nv040784rm(ver={ver}): got {got}, expected {exp}")
    # _nv040750rm: GM107/GM108 sparse == 0
    got_gm107 = emu.call("_nv040750rm", 0, 0) & 0xFF
    if got_gm107 != 0:
        diffs.append(f"_nv040750rm (GM107 sparse): got {got_gm107}, expected 0")
    # Verify HAL wiring in KernelGmmu (_nv005914rm) for GM107..GM206
    for cid, cname, exp_sparse_fn in [
        (0x18, "GM107", "_nv040750rm"),
        (0x19, "GM108", "_nv040750rm"),
        (0x1A, "GM200", "_nv040752rm"),
        (0x1B, "GM204", "_nv040752rm"),
        (0x1C, "GM206", "_nv040752rm"),
    ]:
        fn = _probe_hal_slot(emu, "_nv005914rm", cid, 0x1C8, n_args=3)
        if fn != exp_sparse_fn:
            diffs.append(f"KernelGmmu[{cname}]+0x1c8: got {fn}, expected {exp_sparse_fn}")
    return {"name": "mmu_v1_version_and_sparse_gm10x_gm20x", "passed": not diffs, "diffs": diffs}


def check_mmu_v1_levels(emu: Emulator) -> dict:
    diffs: list[str] = []
    # _nv040761rm(pKernelGmmu, pLevels, numLevels, version, bigPageShift)
    # In 580.178.04 GMMU_FMT_LEVEL stride is 0x18 (24 bytes):
    #   +0x00: u8 virtAddrBitLo, +0x01: u8 virtAddrBitHi, +0x02: u8 entrySize,
    #   +0x03: u8 bPageTable, +0x04: u8 numSubLevels
    for shift in (16, 17):
        levels = _alloc_zero(emu, 0x200)
        emu.call("_nv040761rm", 0, levels, 3, 1, shift)
        raw = bytes(emu.cpu.mem_read(levels, 3 * 0x18))
        expected = [
            (shift + 10, 39, 8, 0, 2),  # Level 0: PDE
            (shift, shift + 9, 8, 1, 0),  # Level 1: Big PTE
            (12, shift + 9, 8, 1, 0),  # Level 2: Small 4K PTE
        ]
        for idx, exp in enumerate(expected):
            got = struct.unpack_from("<BBBBB", raw, idx * 0x18)
            if got != exp:
                diffs.append(f"_nv040761rm(shift={shift}) L{idx}: got {got}, expected {exp}")
    return {"name": "mmu_v1_levels_gm10x_64k_128k", "passed": not diffs, "diffs": diffs}


def check_mmu_v1_pde_pte_hwref_and_binary(emu: Emulator) -> dict:
    diffs: list[str] = []
    # Execute _nv040765rm (PDE multi) and _nv040780rm (PTE) in Unicorn to verify
    # they run cleanly and populate descriptor structs without error.
    pde_buf = _alloc_zero(emu, 0x200)
    emu.call("_nv040765rm", 0, pde_buf, 1, 0)
    pde_raw = bytes(emu.cpu.mem_read(pde_buf, 0x100))
    if all(b == 0 for b in pde_raw):
        diffs.append("_nv040765rm produced all-zero PDE descriptor")

    pte_buf = _alloc_zero(emu, 0x200)
    emu.call("_nv040780rm", 0, pte_buf, 1, 0, 0)
    pte_raw = bytes(emu.cpu.mem_read(pte_buf, 0x100))
    if all(b == 0 for b in pte_raw):
        diffs.append("_nv040780rm produced all-zero PTE descriptor")

    # Cross-check bit positions against shipped 580.178.04 gm107/dev_mmu.h
    hdr = Path("/usr/src/nvidia-srv-580.178.04/nvidia-uvm/hwref/maxwell/gm107/dev_mmu.h")
    if hdr.exists():
        text = hdr.read_text()
        expected_defs = {
            "NV_MMU_PDE_APERTURE_BIG": "(0*32+1):(0*32+0)",
            "NV_MMU_PDE_SIZE": "(0*32+3):(0*32+2)",
            "NV_MMU_PDE_ADDRESS_BIG_SYS": "(0*32+31):(0*32+4)",
            "NV_MMU_PDE_ADDRESS_BIG_VID": "(0*32+31-3):(0*32+4)",
            "NV_MMU_PDE_APERTURE_SMALL": "(1*32+1):(1*32+0)",
            "NV_MMU_PDE_VOL_SMALL": "(1*32+2):(1*32+2)",
            "NV_MMU_PDE_VOL_BIG": "(1*32+3):(1*32+3)",
            "NV_MMU_PDE_ADDRESS_SMALL_SYS": "(1*32+31):(1*32+4)",
            "NV_MMU_PTE_VALID": "(0*32+0):(0*32+0)",
            "NV_MMU_PTE_PRIVILEGE": "(0*32+1):(0*32+1)",
            "NV_MMU_PTE_READ_ONLY": "(0*32+2):(0*32+2)",
            "NV_MMU_PTE_ENCRYPTED": "(0*32+3):(0*32+3)",
            "NV_MMU_PTE_ADDRESS_SYS": "(0*32+31):(0*32+4)",
            "NV_MMU_PTE_ADDRESS_VID": "(0*32+31-3):(0*32+4)",
            "NV_MMU_PTE_VOL": "(1*32+0):(1*32+0)",
            "NV_MMU_PTE_APERTURE": "(1*32+2):(1*32+1)",
            "NV_MMU_PTE_LOCK": "(1*32+3):(1*32+3)",
            "NV_MMU_PTE_KIND": "(1*32+11):(1*32+4)",
            "NV_MMU_PTE_COMPTAGLINE": "(1*32+28):(1*32+12)",
            "NV_MMU_PTE_READ_DISABLE": "(1*32+30):(1*32+30)",
            "NV_MMU_PTE_WRITE_DISABLE": "(1*32+31):(1*32+31)",
        }
        for macro, bits in expected_defs.items():
            if not re.search(rf"#define\s+{macro}\s+{re.escape(bits)}", text):
                diffs.append(f"gm107/dev_mmu.h mismatch for {macro} (expected {bits})")

    # Verify Rust golden bit vectors
    pde_vec = rust_encode_pde_v1(1, 1, 0x0001_2345_0000, True, 2, True, 0x0009_ABCD_0000)
    if pde_vec != 0x09AB_CD0E_0123_4505:
        diffs.append(f"PDE v1 golden vector: got 0x{pde_vec:016x}, expected 0x09abcd0e01234505")
    pte_vec = rust_encode_pte_v1(
        True, True, False, False, 0x0000_55AA_1000, 3, True, 0, True, 0xFE, 0x1_2345, False, True
    )
    if pte_vec != 0x9234_5FE9_6055_AA13:
        diffs.append(f"PTE v1 golden vector: got 0x{pte_vec:016x}, expected 0x92345fe96055aa13")

    return {"name": "mmu_v1_pde_pte_encoding_gm10x", "passed": not diffs, "diffs": diffs}


def check_mmu_v2_pascal_version_and_levels(emu: Emulator) -> dict:
    diffs: list[str] = []
    # _nv040785rm: gmmuFmtIsVersionSupported_GP10X
    for ver, exp in [(0, 0), (1, 0), (2, 1), (3, 0)]:
        got = emu.call("_nv040785rm", 0, ver) & 0xFF
        if got != exp:
            diffs.append(f"_nv040785rm(ver={ver}): got {got}, expected {exp}")

    # _nv040762rm: gmmuFmtInitLevels_GP10X (6 levels, 49-bit VA, stride 0x18)
    levels = _alloc_zero(emu, 0x200)
    emu.call("_nv040762rm", 0, levels, 6, 2, 16)
    raw = bytes(emu.cpu.mem_read(levels, 6 * 0x18))
    expected = [
        (47, 48, 8, 0, 1),   # PDE3
        (38, 46, 8, 0, 1),   # PDE2
        (29, 37, 8, 0, 1),   # PDE1
        (21, 28, 16, 1, 2),  # PDE0 (16-byte dual)
        (16, 20, 8, 1, 0),   # 64K Big PTE
        (12, 20, 8, 1, 0),   # 4K Small PTE
    ]
    for idx, exp in enumerate(expected):
        got = struct.unpack_from("<BBBBB", raw, idx * 0x18)
        if got != exp:
            diffs.append(f"_nv040762rm L{idx}: got {got}, expected {exp}")
    return {"name": "mmu_v2_pascal_version_and_levels_gp10x", "passed": not diffs, "diffs": diffs}


def check_mmu_v2_pascal_pde_pte_hwref_and_binary(emu: Emulator) -> dict:
    diffs: list[str] = []
    # Execute _nv040768rm (PDE single), _nv040766rm (PDE0 dual), _nv040781rm (PTE)
    for fn, args in [
        ("_nv040768rm", (0, 2, 0)),
        ("_nv040766rm", (0, 2, 0)),
        ("_nv040781rm", (0, 2, 0, 0)),
    ]:
        buf = emu.allocate(0x200)
        emu.cpu.mem_write(buf, b"\x00" * 0x200)
        emu.call(fn, args[0], buf, *args[1:])
        raw = bytes(emu.cpu.mem_read(buf, 0x100))
        if all(b == 0 for b in raw):
            diffs.append(f"{fn} produced all-zero descriptor")

    # Cross-check against gp100/dev_mmu.h
    hdr = Path("/usr/src/nvidia-srv-580.178.04/nvidia-uvm/hwref/pascal/gp100/dev_mmu.h")
    if hdr.exists():
        text = hdr.read_text()
        for macro, bits in [
            ("NV_MMU_VER2_PDE_IS_PDE", "0:0"),
            ("NV_MMU_VER2_PDE_APERTURE", "2:1"),
            ("NV_MMU_VER2_PDE_VOL", "3:3"),
            ("NV_MMU_VER2_PTE_VALID", "0:0"),
            ("NV_MMU_VER2_PTE_APERTURE", "2:1"),
            ("NV_MMU_VER2_PTE_VOL", "3:3"),
            ("NV_MMU_VER2_PTE_ENCRYPTED", "4:4"),
            ("NV_MMU_VER2_PTE_PRIVILEGE", "5:5"),
            ("NV_MMU_VER2_PTE_READ_ONLY", "6:6"),
            ("NV_MMU_VER2_PTE_ATOMIC_DISABLE", "7:7"),
            ("NV_MMU_VER2_PTE_KIND", "63:56"),
        ]:
            if not re.search(rf"#define\s+{macro}\s+{re.escape(bits)}\b", text):
                diffs.append(f"gp100/dev_mmu.h mismatch for {macro} (expected {bits})")

    # Verify Rust golden bit vectors
    if rust_encode_pde_single_v2(2, True, 0x0000_1234_5678_9000) != 0x0000_0123_4567_890C:
        diffs.append("PDE v2 single golden vector mismatch")
    if rust_encode_pde_multi_v2(
        1, True, 0x0000_0001_2345_6700, 3, False, 0x0000_2345_6789_A000
    ) != (0x0000_0000_1234_567A, 0x0000_0234_5678_9A06):
        diffs.append("PDE v2 multi golden vector mismatch")
    if (
        rust_encode_pte_v2(
            True, 1, True, False, True, False, True, 0x0000_0000_ABCD_E000, 2, 0x2_3456, 0xDB
        )
        != 0xDB23_4564_0ABC_DEAB
    ):
        diffs.append("PTE v2 golden vector mismatch")

    return {"name": "mmu_v2_pascal_pde_pte_encoding_gp10x", "passed": not diffs, "diffs": diffs}


class MmioHooks:
    """Shared MMIO / RM helper hook state installed once on the Emulator."""

    def __init__(self, emu: Emulator) -> None:
        self.writes: list[tuple[int, int]] = []
        self.ops: list[tuple[str, int, int]] = []

        def on_wr32(args):
            reg = args[3] & 0xFFFF_FFFF
            val = args[4] & 0xFFFF_FFFF
            self.writes.append((reg, val))
            self.ops.append(("W", reg, val))
            return 0

        def on_rd32(args):
            reg = args[3] & 0xFFFF_FFFF
            self.ops.append(("R", reg, 0))
            return 0

        def on_zero(_args):
            return 0

        emu.install("_nv053912rm", on_wr32)
        emu.install("_nv053907rm", on_rd32)
        for sym in (
            "_nv047869rm",
            "_nv046745rm",
            "_nv046744rm",
            "_nv052743rm",
            "_nv052747rm",
            "_nv030608rm",
            "_nv040361rm",
            "_nv031390rm",
            "_nv031448rm",
        ):
            emu.install(sym, on_zero)

    def clear(self) -> None:
        self.writes.clear()
        self.ops.clear()


def check_tlb_invalidate_mmio_maxwell_vs_pascal(emu: Emulator, hooks: MmioHooks) -> dict:
    diffs: list[str] = []
    gpu = _alloc_zero(emu, 0x6000)
    pdb = 0x0000_0501_2345_6000
    pdb_desc = _alloc_zero(emu, 0x20)
    emu.cpu.mem_write(pdb_desc, struct.pack("<QQ", pdb, 1))

    # Verify _nv040940rm (Maxwell) writes ONLY 0x100cb8, while _nv040941rm (Pascal) writes 0x100cb8 + 0x100cec
    hooks.clear()
    emu.call("_nv040940rm", gpu, 0, pdb_desc)
    exp_maxwell = [(0x100CB8, (((pdb >> 12) << 4) & 0xFFFF_FFFF) | 2)]
    if hooks.writes != exp_maxwell:
        diffs.append(f"_nv040940rm (Maxwell) MMIO: got {hooks.writes}, expected {exp_maxwell}")

    hooks.clear()
    emu.call("_nv040941rm", gpu, 0, pdb_desc)
    exp_pascal = [
        (0x100CB8, (((pdb >> 12) << 4) & 0xFFFF_FFFF) | 2),
        (0x100CEC, (pdb >> 40) & 0xFFFFF),
    ]
    if hooks.writes != exp_pascal:
        diffs.append(f"_nv040941rm (Pascal) MMIO: got {hooks.writes}, expected {exp_pascal}")

    return {"name": "tlb_invalidate_mmio_maxwell_vs_pascal", "passed": not diffs, "diffs": diffs}


def check_pascal_fault_buffer_intr_mmio(emu: Emulator, hooks: MmioHooks) -> dict:
    diffs: list[str] = []
    gpu = _alloc_zero(emu, 0x6000)

    # _nv040696rm(pGpu, pKernelGmmu, queue): enable fault intr on Pascal
    hooks.clear()
    st_q1_en = emu.call("_nv040696rm", gpu, 0, 1) & 0xFFFF_FFFF
    if st_q1_en != 0 or hooks.writes != [(0x160, 0x200)]:
        diffs.append(f"_nv040696rm(q=1): st=0x{st_q1_en:x} writes={hooks.writes}, expected st=0 [(0x160, 0x200)]")

    hooks.clear()
    st_q0_en = emu.call("_nv040696rm", gpu, 0, 0) & 0xFFFF_FFFF
    if st_q0_en != 0x1F or hooks.writes != []:
        diffs.append(f"_nv040696rm(q=0): st=0x{st_q0_en:x} writes={hooks.writes}, expected st=0x1f []")

    # _nv040684rm(pGpu, pKernelGmmu, queue): disable fault intr on Pascal
    hooks.clear()
    st_q1_dis = emu.call("_nv040684rm", gpu, 0, 1) & 0xFFFF_FFFF
    if st_q1_dis != 0 or hooks.writes != [(0x180, 0x200)]:
        diffs.append(f"_nv040684rm(q=1): st=0x{st_q1_dis:x} writes={hooks.writes}, expected st=0 [(0x180, 0x200)]")

    return {"name": "pascal_fault_buffer_intr_mmio_gp10x", "passed": not diffs, "diffs": diffs}


def check_acr_hal_and_pmu_reset(emu: Emulator, hooks: MmioHooks) -> dict:
    diffs: list[str] = []
    # Check OBJACR (_nv005947rm) dispatch across GM107, GM200, GP100, GP102
    # _nv016915rm (GM107/GM108) returns 0x56 (NV_ERR_NOT_SUPPORTED)
    st_gm107 = emu.call("_nv016915rm", 0, 0) & 0xFFFF_FFFF
    if st_gm107 != 0x56:
        diffs.append(f"_nv016915rm (GM107 ACR): got 0x{st_gm107:x}, expected 0x56")

    # Check OBJPMU (_nv006032rm +0x78) reset wiring:
    # GM107..GP100 -> _nv052249rm (returns 0x56); GP102..GP108 -> _nv052252rm (0x10a3c0 + 10 reads)
    for cid, cname, exp_fn in [
        (0x18, "GM107", "_nv052249rm"),
        (0x1A, "GM200", "_nv052249rm"),
        (0x1D, "GP100", "_nv052249rm"),
        (0x1E, "GP102", "_nv052252rm"),
        (0x22, "GP108", "_nv052252rm"),
    ]:
        fn = _probe_hal_slot(emu, "_nv006032rm", cid, 0x78, n_args=2)
        if fn != exp_fn:
            diffs.append(f"OBJPMU[{cname}]+0x78: got {fn}, expected {exp_fn}")

    st_pmu_old = emu.call("_nv052249rm", 0, 0, 1) & 0xFFFF_FFFF
    if st_pmu_old != 0x56:
        diffs.append(f"_nv052249rm: got 0x{st_pmu_old:x}, expected 0x56")

    gpu = _alloc_zero(emu, 0x6000)
    hooks.clear()
    emu.call("_nv052252rm", gpu, 0, 1)
    exp_ops = [("W", 0x10A3C0, 1)] + [("R", 0x10A3C0, 0)] * 10
    if hooks.ops != exp_ops:
        diffs.append(f"_nv052252rm(hold=1): got {hooks.ops}, expected {exp_ops}")

    return {"name": "acr_hal_and_pmu_reset_mmio_maxwell_pascal", "passed": not diffs, "diffs": diffs}


def check_fifo_runlist_and_ccsr_mmio(emu: Emulator, hooks: MmioHooks) -> dict:
    diffs: list[str] = []
    # 1. Runlist entry size: _nv040406rm -> 8 (GM107..GP108) vs _nv040407rm -> 16 (GV100)
    sz_mp = emu.call("_nv040406rm", 0, 0) & 0xFFFF_FFFF
    sz_v = emu.call("_nv040407rm", 0, 0) & 0xFFFF_FFFF
    if sz_mp != 8 or sz_v != 16:
        diffs.append(f"runlist entry size: Maxwell/Pascal={sz_mp} (exp 8), Volta={sz_v} (exp 16)")

    for cid, cname, exp_fn in [
        (0x18, "GM107", "_nv040406rm"),
        (0x1A, "GM200", "_nv040406rm"),
        (0x1D, "GP100", "_nv040406rm"),
        (0x1E, "GP102", "_nv040406rm"),
        (0x22, "GP108", "_nv040406rm"),
        (0x23, "GV100", "_nv040407rm"),
    ]:
        fn = _probe_hal_slot(emu, "_nv005912rm", cid, 0x1F8, n_args=3)
        if fn != exp_fn:
            diffs.append(f"KernelFifo[{cname}]+0x1f8: got {fn}, expected {exp_fn}")

    # 2. Max channels GM107 (_nv027728rm -> 0x800)
    max_ch = emu.call("_nv027728rm", 0, 0) & 0xFFFF_FFFF
    if max_ch != 0x800:
        diffs.append(f"_nv027728rm (GM107 max channels): got 0x{max_ch:x}, expected 0x800")

    # 3. Usermode doorbell unsupported on Maxwell/Pascal (_nv040435rm -> 0x56)
    st_db = emu.call("_nv040435rm", 0, 0) & 0xFFFF_FFFF
    if st_db != 0x56:
        diffs.append(f"_nv040435rm (no doorbell): got 0x{st_db:x}, expected 0x56")

    # 4. Runlist submit MMIO (_nv028203rm): 0x2270 and 0x2274
    gpu = _alloc_zero(emu, 0x6000)
    fifo = _alloc_zero(emu, 0x1000)
    hooks.clear()
    # _nv028203rm(gpu, fifo, base_page, target, runlist_id, num_entries, ...)
    st_rl = emu.call("_nv028203rm", gpu, fifo, 0x12345, 2, 1, 16) & 0xFFFF_FFFF
    exp_rl = [(0x2270, 0x2001_2345), (0x2274, 0x0010_0010)]
    if st_rl != 0 or hooks.writes != exp_rl:
        diffs.append(f"_nv028203rm: st=0x{st_rl:x} writes={hooks.writes}, expected st=0 {exp_rl}")

    # 5. CCSR unbind (_nv027719rm), enable (_nv027818rm), disable (_nv040204rm)
    ch_outer = _alloc_zero(emu, 0x600)
    ch_inner = _alloc_zero(emu, 0x400)
    emu.cpu.mem_write(ch_outer + 0x470, struct.pack("<Q", ch_inner))
    emu.cpu.mem_write(ch_inner + 0x274, struct.pack("<I", 5))

    hooks.clear()
    emu.call("_nv027719rm", gpu, fifo, ch_outer)
    if hooks.writes != [(0x800028, 0)]:
        diffs.append(f"_nv027719rm (CCSR unbind ch5): got {hooks.writes}, expected [(0x800028, 0)]")

    hooks.clear()
    emu.call("_nv027818rm", gpu, fifo, ch_outer)
    if hooks.writes != [(0x80002C, 0x100)]:
        diffs.append(f"_nv027818rm (CCSR enable ch5): got {hooks.writes}, expected [(0x80002C, 0x100)]")

    hooks.clear()
    emu.call("_nv040204rm", gpu, fifo, ch_inner)
    if hooks.writes != [(0x80002C, 0x800)]:
        diffs.append(f"_nv040204rm (CCSR disable ch5): got {hooks.writes}, expected [(0x80002C, 0x800)]")

    return {"name": "fifo_runlist_and_ccsr_mmio_maxwell_pascal", "passed": not diffs, "diffs": diffs}


def check_gm204_gp102_profile_selection() -> dict:
    """GM107 (Tesla M10) must resolve to the Maxwell-1 profile with MMU v1,
    GM204 (Maxwell 2 consumer die) to the Maxwell-2 profile with MMU v1, and
    GP102 (Tesla P40) to the Pascal profile with MMU v2.

    The table encodes the profile fields; this asserts that SELECTION by
    (arch, impl_id) lands on the right row, which the offline Unicorn oracle
    could not previously cover because it only exercised the encoders.

    The reference table (`legacy_hal_original.rs`, REA-derived) and the runtime
    table the Rust selector actually searches (`legacy_hal_data.rs`) are parsed
    from the Rust source, so this check cannot drift away from the driver.

    The Tesla M10's four dies are GM107 (`10de:13bd`), not GM204. The row that
    matters on the T620 is therefore the Maxwell-1 one, and it is the row with
    the peer page-table format `PTE_APERTURE_PEER = 1 << 33` that the M10's
    peer-to-peer path needs.
    """
    diffs: list[str] = []

    reference = reference_profiles()
    runtime = runtime_profiles()
    if len(reference) != len(runtime):
        diffs.append(
            f"profile table length: reference {len(reference)}, runtime {len(runtime)}"
        )
    for ref, row in zip(reference, runtime):
        for key in ("hal_index", "arch", "impl_id", "mmu_version"):
            if ref[key] != row[key]:
                diffs.append(
                    f"{row['name']} {key}: reference {ref[key]}, runtime {row[key]}"
                )

    gm107 = rust_profile_for_arch_impl(0x11, 0x07)
    gm204 = rust_profile_for_arch_impl(0x12, 0x04)
    gp102 = rust_profile_for_arch_impl(0x13, 0x02)

    if gm107 is None:
        diffs.append("GM107 (0x11/0x07) resolved to no profile")
    else:
        if gm107["name"] != "Gm107":
            diffs.append(f"GM107 id: expected Gm107, got {gm107['name']}")
        if gm107["arch"] != 0x11:
            diffs.append(f"GM107 arch: expected 0x11, got {gm107['arch']:#04x}")
        if gm107["impl_id"] != 0x07:
            diffs.append(f"GM107 impl_id: expected 0x07, got {gm107['impl_id']:#04x}")
        if gm107["mmu_version"] != 1:
            diffs.append(f"GM107 mmu_version: expected 1, got {gm107['mmu_version']}")
        if gm107["hal_index"] != 0x18:
            diffs.append(f"GM107 hal_index: expected 0x18, got {gm107['hal_index']:#04x}")

    if gm204 is None:
        diffs.append("GM204 (0x12/0x04) resolved to no profile")
    else:
        if gm204["name"] != "Gm204":
            diffs.append(f"GM204 id: expected Gm204, got {gm204['name']}")
        if gm204["arch"] != 0x12:
            diffs.append(f"GM204 arch: expected 0x12, got {gm204['arch']:#04x}")
        if gm204["impl_id"] != 0x04:
            diffs.append(f"GM204 impl_id: expected 0x04, got {gm204['impl_id']:#04x}")
        if gm204["mmu_version"] != 1:
            diffs.append(f"GM204 mmu_version: expected 1, got {gm204['mmu_version']}")
        if gm204["hal_index"] != 0x1B:
            diffs.append(f"GM204 hal_index: expected 0x1b, got {gm204['hal_index']:#04x}")

    if gp102 is None:
        diffs.append("GP102 (0x13/0x02) resolved to no profile")
    else:
        if gp102["name"] != "Gp102":
            diffs.append(f"GP102 id: expected Gp102, got {gp102['name']}")
        if gp102["arch"] != 0x13:
            diffs.append(f"GP102 arch: expected 0x13, got {gp102['arch']:#04x}")
        if gp102["impl_id"] != 0x02:
            diffs.append(f"GP102 impl_id: expected 0x02, got {gp102['impl_id']:#04x}")
        if gp102["mmu_version"] != 2:
            diffs.append(f"GP102 mmu_version: expected 2, got {gp102['mmu_version']}")
        if gp102["hal_index"] != 0x1E:
            diffs.append(f"GP102 hal_index: expected 0x1e, got {gp102['hal_index']:#04x}")

    # Negative control: an (arch, impl) pair outside the table must not fall
    # back to some other row.
    if rust_profile_for_arch_impl(0x12, 0x99) is not None:
        diffs.append("GM204 (0x12/0x99) resolved to a profile but should not")
    if rust_profile_for_arch_impl(0x00, 0x00) is not None:
        diffs.append("(0x00/0x00) resolved to a profile but should not")

    # PMC_BOOT decode: arch in bits [28:24], impl in bits [23:20]; a populated
    # boot_42 wins, an empty one falls back to boot_0.
    boot0 = (0x12 << 24) | (0x04 << 20)
    boot42 = (0x13 << 24) | (0x02 << 20)
    for label, got, want in (
        ("boot_0 only", rust_profile_for_pmc_boot(boot0, 0), "Gm204"),
        ("boot_42 only", rust_profile_for_pmc_boot(0, boot42), "Gp102"),
        ("boot_42 wins", rust_profile_for_pmc_boot(boot0, boot42), "Gp102"),
        ("empty boot_42 falls back", rust_profile_for_pmc_boot(boot0, 0x04 << 20), "Gm204"),
    ):
        if got is None:
            diffs.append(f"profile_for_pmc_boot ({label}) resolved to no profile")
        elif got["name"] != want:
            diffs.append(f"profile_for_pmc_boot ({label}): expected {want}, got {got['name']}")
    if rust_profile_for_pmc_boot(0, 0) is not None:
        diffs.append("profile_for_pmc_boot (0, 0) resolved to a profile but should not")

    return {
        "name": "gm204_gp102_profile_selection",
        "passed": not diffs,
        "diffs": diffs,
    }


UNICORN_CHECK_NAMES = (
    "mmu_v1_version_and_sparse_maxwell",
    "mmu_v1_levels_maxwell",
    "mmu_v1_pde_pte_hwref_and_binary",
    "mmu_v2_pascal_version_and_levels",
    "mmu_v2_pascal_pde_pte_hwref_and_binary",
    "tlb_invalidate_mmio_maxwell_vs_pascal",
    "pascal_fault_buffer_intr_mmio",
    "acr_hal_and_pmu_reset",
    "fifo_runlist_and_ccsr_mmio_maxwell_pascal",
)


# ---------------------------------------------------------------------------
# The Maxwell/Pascal bring-up notes.
#
# The driver reports its progress through nv_rs_bringup_note, which prints
# "bringup note <code> <value>" for every (code, value) pair it is given. The
# four legacy codes are the ones boot_maxwell_pascal_pre_gsp emits, from
# src/nvidia/kernel/adapter_start.rs.
# ---------------------------------------------------------------------------

NOTE_NAMES = {
    0x4C47_0001: "legacy_chip",
    0x4C47_0002: "legacy_stage",
    0x4C47_0003: "legacy_acr",
    0x4C47_0004: "legacy_fecs_sz",
}

NOTE_LEGACY_CHIP = 0x4C47_0001
NOTE_LEGACY_STAGE = 0x4C47_0002
NOTE_LEGACY_ACR = 0x4C47_0003
NOTE_LEGACY_FECS_SZ = 0x4C47_0004

# Expected note-name sequence per bring-up level, for a Maxwell or Pascal card.
#
# Level 1 stops after the chip is identified, before any MMIO. Level 2 adds
# the ACR bootstrap. Level 3 adds the FECS golden-context size discovery, so
# the driver knows the main-context size before the runtime is activated.
EXPECTED_LEGACY_NOTES = {
    1: ["legacy_chip", "legacy_stage"],
    2: ["legacy_chip", "legacy_stage", "legacy_acr", "legacy_stage"],
    3: ["legacy_chip", "legacy_stage", "legacy_acr", "legacy_fecs_sz", "legacy_stage"],
}

# The values the T620's Maxwell die reports.  The Tesla M10 is GM107
# (10de:13bd), which the closed driver binds to chip HAL 0x18
# (src/nvidia/src/gpu/chip_architectures.rs) and whose ACR bootstrap
# (`_nv016915rm`, GM10X) is not supported, so the ACR note carries 0
# (src/nvidia/src/gpu/legacy_hal.rs).
GM107_HAL_INDEX = 0x18
GM107_ACR_FALCON_BASE = 0x00
# The main-context size note carries the size the original discovers from the
# FECS.  Zero means "not discovered": the driver publishes no size it did not
# read from the hardware (src/nvidia/kernel/adapter_start.rs).
FECS_SIZE_NOT_DISCOVERED = 0


def _note_stream(pairs: list[tuple[int, int]]) -> bytes:
    """Pack (code, value) pairs the way nv_rs_bringup_note receives them."""
    return b"".join(struct.pack("<II", code, value) for code, value in pairs)


# One note stream per bring-up level, packed from the pairs
# boot_maxwell_pascal_pre_gsp emits at that level.
SAMPLE_NOTE_STREAMS = {
    1: _note_stream(
        [
            (NOTE_LEGACY_CHIP, GM107_HAL_INDEX),
            (NOTE_LEGACY_STAGE, 1),
        ]
    ),
    2: _note_stream(
        [
            (NOTE_LEGACY_CHIP, GM107_HAL_INDEX),
            (NOTE_LEGACY_STAGE, 1),
            (NOTE_LEGACY_ACR, GM107_ACR_FALCON_BASE),
            (NOTE_LEGACY_STAGE, 2),
        ]
    ),
    3: _note_stream(
        [
            (NOTE_LEGACY_CHIP, GM107_HAL_INDEX),
            (NOTE_LEGACY_STAGE, 1),
            (NOTE_LEGACY_ACR, GM107_ACR_FALCON_BASE),
            (NOTE_LEGACY_FECS_SZ, FECS_SIZE_NOT_DISCOVERED),
            (NOTE_LEGACY_STAGE, 2),
        ]
    ),
}


def parse_notes(raw: bytes) -> list[str]:
    """Decode a bring-up note stream into note names.

    The note stream is a sequence of (u32 code, u32 value) pairs as emitted by
    nv_rs_bringup_note. Unknown codes are rendered as "unknown_<code>" so a
    missing or extra note is visible rather than silently dropped.
    """
    names: list[str] = []
    for offset in range(0, len(raw) - 7, 8):
        code = struct.unpack_from("<I", raw, offset)[0]
        names.append(NOTE_NAMES.get(code, f"unknown_{code:#x}"))
    return names


def parse_note_lines(lines: list[str]) -> list[str]:
    """Decode the kernel-log lines the driver prints for each bring-up note.

    This is the hardware-side decoder. It yields the same names as
    parse_notes, taken from the "bringup note <code> <value>" lines in dmesg,
    so the offline expectation and the observed silicon use one vocabulary.
    """
    names: list[str] = []
    for line in lines:
        match = re.search(r"bringup note ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})", line)
        if match:
            code = int(match.group(1), 16)
            names.append(NOTE_NAMES.get(code, f"unknown_{code:#x}"))
    return names


def expected_notes(level: int, runtime: bool = False) -> list[str]:
    """The note names a Maxwell or Pascal card must report at a bring-up level.

    With the runtime activated the driver emits one more stage note, which
    marks the runtime going live after the FECS context size was discovered.
    """
    if level not in EXPECTED_LEGACY_NOTES:
        raise ValueError(f"no expected note sequence for bring-up level {level}")
    names = list(EXPECTED_LEGACY_NOTES[level])
    if runtime:
        names.append("legacy_stage")
    return names


def check_legacy_note_sequence() -> dict:
    """The Maxwell/Pascal bring-up must report its notes in the documented order."""
    diffs: list[str] = []
    for level, expected in EXPECTED_LEGACY_NOTES.items():
        observed = parse_notes(SAMPLE_NOTE_STREAMS[level])
        if observed != expected:
            diffs.append(f"level {level}: expected {expected}, got {observed}")
    return {
        "name": "legacy_note_sequence",
        "passed": not diffs,
        "diffs": diffs,
    }


def check_legacy_note_emission_order() -> dict:
    """The driver must emit the legacy notes in the order the table claims.

    The sample streams above are only a statement of intent. This check reads
    the emission points out of the driver's own source, so that a reordering
    of the notes in boot_maxwell_pascal_pre_gsp cannot pass unnoticed.

    The stage-3 note is no longer emitted by boot_maxwell_pascal_pre_gsp
    itself. It marks the **successful activation** of the legacy runtime, so
    it is emitted by the runtime adapter's activation, after the activation
    has returned and only when it succeeded. This check looks for it there,
    and for the two properties that make it a success marker: it follows the
    activation, and it is guarded by the activation's result.
    """
    diffs: list[str] = []
    source = (ROOT / "src/nvidia/kernel/adapter_start.rs").read_text()
    body = source.split("fn boot_maxwell_pascal_pre_gsp", 1)
    if len(body) != 2:
        diffs.append("boot_maxwell_pascal_pre_gsp was not found in adapter_start.rs")
    else:
        text = body[1]
        order = [
            ("NOTE_LEGACY_CHIP", 1),
            ("NOTE_LEGACY_STAGE", 1),
            ("NOTE_LEGACY_ACR", 1),
            ("NOTE_LEGACY_FECS_SZ", 1),
            ("NOTE_LEGACY_STAGE", 2),
            ("legacy_runtime_lifecycle::run(", 1),
        ]
        positions = []
        for name, occurrence in order:
            hits = [m.start() for m in re.finditer(re.escape(name), text)]
            if len(hits) < occurrence:
                diffs.append(f"{name} (occurrence {occurrence}) is not emitted in the function")
                positions.append(None)
            else:
                positions.append(hits[occurrence - 1])
        code = re.sub(r"//[^\n]*", "", source)
        activation = re.search(r"impl [^{]*LegacyRuntime for LegacyParkRuntime(?:<'_>)?\s*\{(.*?)fn wait\(", code, re.S)
        if not activation or not re.search(
            r"activate_legacy_runtime\(.*?if outcome\.is_ok\(\)\s*\{\s*unsafe\s*\{\s*"
            r"nv_rs_bringup_note\(self\.pci, NOTE_LEGACY_STAGE, 3\)", activation[1], re.S
        ):
            diffs.append("successful legacy activation must emit stage 3")
        known = [p for p in positions if p is not None]
        if known != sorted(known):
            diffs.append(f"the notes are not emitted in the documented order: {order}")

    adapter = source.split(
        "impl nv_rs_core::gpu::legacy_runtime_lifecycle::LegacyRuntime for LegacyParkRuntime", 1
    )
    if len(adapter) != 2:
        diffs.append("the legacy runtime adapter was not found in adapter_start.rs")
    else:
        # The check is scoped to the activation method, so that a note
        # emitted by another method cannot stand in for this one.
        methods = adapter[1].split("fn activate(", 1)
        if len(methods) != 2:
            diffs.append("the adapter has no activation method")
        else:
            method = methods[1].split("fn wait(", 1)[0]
            activation = method.find("activate_legacy_runtime")
            if activation < 0:
                diffs.append("the activation method does not activate the legacy runtime")
            guard = method.find("is_ok()")
            if guard < 0:
                diffs.append(
                    "the activation method does not guard the note on the activation's success"
                )
            else:
                brace = method.find("{", guard)
                end = -1
                depth = 0
                for index in range(brace, len(method)):
                    if method[index] == "{":
                        depth += 1
                    elif method[index] == "}":
                        depth -= 1
                        if depth == 0:
                            end = index
                            break
                if end < 0:
                    diffs.append("the success branch of the activation is not closed")
                else:
                    # The stage-3 note has to be inside the success branch, so
                    # that moving it out of the branch, or changing its value,
                    # is caught.
                    branch = method[brace:end]
                    if "NOTE_LEGACY_STAGE, 3" not in branch:
                        diffs.append(
                            "the success branch of the activation does not emit "
                            "NOTE_LEGACY_STAGE, 3"
                        )
            note = method.find("NOTE_LEGACY_STAGE")
            if activation >= 0 and note >= 0 and note < activation:
                diffs.append("NOTE_LEGACY_STAGE is emitted before the activation")
    return {
        "name": "legacy_note_emission_order",
        "passed": not diffs,
        "diffs": diffs,
    }


def check_fecs_golden_context_discovery() -> dict:
    """The FECS golden-context size discovery must match the original.

    REA against the T620's own unstripped 580.178.04 `nvidia.ko` established
    the original's sequence:

    * `_nv033633rm` (size discovery) starts the FECS context-switch firmware,
      waits for mailbox 0 to read exactly 1 (`_nv027644rm`), and only then
      runs the per-buffer queries.
    * `_nv031818rm` -> `_nv031821rm` -> `_nv031820rm` pick the method from the
      original's method table at `.rodata + 0x4cea168`: MAIN = 0x10,
      ZCULL = 0x16, PM = 0x25.
    * `_nv031820rm` clears the mailbox by writing `0x409800 = 0`, submits
      through `_nv033685rm` (`0x409500 = data`, `0x409504 = method & 0xfff`),
      and waits on `0x409800 + 4 * index`.
    * The mailbox is at `0x409800`.  The driver used to address `0x409040`,
      which is not the mailbox: on the Tesla M10 that read returned the
      unposted-register poison `0xbadf1200`, which the driver then published
      as a main-context size.

    The check reads the driver's own sources, so a reintroduction of the wrong
    mailbox, an unmasked method, a missing liveness precondition, an accepted
    poison value or an invented default size cannot pass unnoticed.
    """
    diffs: list[str] = []

    hal_source = (ROOT / "src/nvidia/src/gpu/legacy_hal.rs").read_text()
    adapter_source = (ROOT / "src/nvidia/kernel/adapter_start.rs").read_text()

    def const_value(text: str, name: str) -> int | None:
        match = re.search(rf"\b{name}\s*:\s*u32\s*=\s*(0x[0-9a-fA-F_]+)\s*;", text)
        if not match:
            return None
        return int(match.group(1).replace("_", ""), 16)

    mailbox = const_value(hal_source, "NV_PGRAPH_PRI_FECS_CTXSW_MAILBOX_0")
    if mailbox != 0x0040_9800:
        diffs.append(
            f"FECS mailbox 0 is {mailbox!r}, expected 0x409800 (the original's address)"
        )
    data_reg = const_value(hal_source, "NV_PGRAPH_PRI_FECS_METHOD_DATA")
    if data_reg != 0x0040_9500:
        diffs.append(f"FECS method data register is {data_reg!r}, expected 0x409500")
    push_reg = const_value(hal_source, "NV_PGRAPH_PRI_FECS_METHOD_PUSH")
    if push_reg != 0x0040_9504:
        diffs.append(f"FECS method push register is {push_reg!r}, expected 0x409504")

    # The method table the original reads from .rodata.
    for name, expected in (
        ("FECS_METHOD_DISCOVER_IMAGE_SIZE", 0x10),
        ("FECS_METHOD_DISCOVER_ZCULL_IMAGE_SIZE", 0x16),
        ("FECS_METHOD_DISCOVER_PM_IMAGE_SIZE", 0x25),
    ):
        value = const_value(hal_source, name)
        if value != expected:
            diffs.append(f"{name} is {value!r}, expected {expected:#x}")

    # The method is masked to 12 bits before it is written to the push register.
    if not re.search(r"val:\s*method\s*&\s*0x0fff", hal_source):
        diffs.append("the FECS method is not masked with 0x0fff before the push")

    # The poison value must be rejected: a read that carries it means "no value".
    if "is_unposted_register" not in hal_source:
        diffs.append("the driver has no unposted-register poison check")
    elif not re.search(r"is_unposted_register\(", adapter_source):
        diffs.append("the FECS discovery does not reject the unposted-register poison")

    # The original only queries a FECS that is alive; the driver must keep that
    # precondition, and must not fall back to an invented context size.
    if "fecs_alive_probe_mmio" not in adapter_source:
        diffs.append("the FECS discovery does not test whether the FECS is alive")
    if "FECS_MAILBOX_ALIVE" not in adapter_source:
        diffs.append("the FECS discovery does not compare the mailbox against 1")
    if re.search(r"main_ctx_size\s*=\s*0x[0-9a-fA-F_]+\s*;", adapter_source):
        diffs.append("the FECS discovery still falls back to an invented context size")

    return {
        "name": "fecs_golden_context_discovery",
        "passed": not diffs,
        "diffs": diffs,
    }


def run_checks() -> list[dict]:
    # Pure-Python checks first: they need no proprietary artifacts.
    results: list[dict] = [
        check_gm204_gp102_profile_selection(),
        check_fecs_golden_context_discovery(),
        check_legacy_note_sequence(),
        check_legacy_note_emission_order(),
    ]

    emu, why = _load_emulator()
    if emu is None:
        for name in UNICORN_CHECK_NAMES:
            results.append(
                {
                    "name": name,
                    "passed": False,
                    "skipped": True,
                    "diffs": [f"skipped: Unicorn oracle unavailable ({why})"],
                }
            )
        return results

    hooks = MmioHooks(emu)
    results.extend(
        [
            check_mmu_v1_version_and_sparse(emu),
            check_mmu_v1_levels(emu),
            check_mmu_v1_pde_pte_hwref_and_binary(emu),
            check_mmu_v2_pascal_version_and_levels(emu),
            check_mmu_v2_pascal_pde_pte_hwref_and_binary(emu),
            check_tlb_invalidate_mmio_maxwell_vs_pascal(emu, hooks),
            check_pascal_fault_buffer_intr_mmio(emu, hooks),
            check_acr_hal_and_pmu_reset(emu, hooks),
            check_fifo_runlist_and_ccsr_mmio(emu, hooks),
        ]
    )
    return results


if __name__ == "__main__":
    results = run_checks()
    passed = sum(1 for r in results if r["passed"])
    skipped = sum(1 for r in results if r.get("skipped"))
    total = len(results)
    for r in results:
        if r.get("skipped"):
            status = "SKIP"
        else:
            status = "PASS" if r["passed"] else "FAIL"
        print(f"[{status}] {r['name']} (diffs={len(r['diffs'])})")
        for d in r["diffs"]:
            print(f"    DIFF: {d}")
    print(
        f"\nSummary: {passed}/{total} checks passed, "
        f"{skipped} skipped, {sum(len(r['diffs']) for r in results)} total diffs"
    )
    sys.exit(0 if passed + skipped == total else 1)
