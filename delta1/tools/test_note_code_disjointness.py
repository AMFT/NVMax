#!/usr/bin/env python3
"""Note-code disjointness check.

Every diagnostic record leaves the module through
`nv_rs_bringup_note(pci, code, value)`. If two emitters can produce the same
32-bit `code`, a record becomes unattributable: a parser cannot tell which
subsystem wrote it, and pairing a stock half against a standalone half on
`code` alone becomes ambiguous.

This asserts the property that keeps records attributable:

  1. Every note code the module can emit falls inside exactly one declared
     family span.
  2. The declared spans are pairwise disjoint.
  3. No declared span is stale - each still contains at least one code.
  4. No literal shares a note-code prefix without belonging to a family, so a
     new emitter in an occupied or undeclared prefix fails the gate.

Discovery is a scan of `src/nvidia/kernel/**/*.rs` for hex literals whose
top 16 bits are a known note-code prefix. That is deliberately broader than
resolving call sites: note codes reach `nv_rs_bringup_note` both directly and
through per-subsystem helpers, and some are computed from a base in a `let`
binding rather than written at the call. A prefix scan sees all of them.

Two known literals share a note prefix but are not note codes; they are
listed in NON_NOTE with the reason, and each was verified by reading the
call site.

Declared spans for computed families record the reach of the expression.
Where the reach depends on a runtime value that cannot be bounded from the
source, the span states the assumption in its `why`. If that assumption is
ever broken, the fix is to widen the span here, not to loosen the check.

Exit status is nonzero on any violation.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KERNEL = ROOT / "src" / "nvidia" / "kernel"

# (low, high, owner, why) - inclusive bounds.
FAMILIES = [
    (0x4143_0001, 0x4143_00FF, "ACR bringup", "NOTE_ACR_* / NOTE_ALARM constants."),
    (0x4231_0001, 0x4231_0011, "BAR1 bringup", "NOTE_APERTURE / NOTE_BLOCK / NOTE_BIND_STATUS family."),
    (0x4232_0001, 0x4232_002F, "BAR2 bringup", "NOTE_BAR2_* family."),
    (0x4449_0001, 0x4449_0004, "FIFO", "four fixed codes."),
    (0x4649_0001, 0x4649_0400, "FIFO", "NOTE_CHANNELS / NOTE_AFTER_UNLOAD family."),
    (0x474F_0001, 0x474F_0012, "unassigned", "purpose not established; span is the observed extent."),
    (0x4752_0001, 0x4752_0300, "GR bringup", "NOTE_BUFFER / NOTE_BUS / NOTE_DIAGNOSTIC family."),
    (0x4753_0001, 0x4753_0005, "unassigned", "purpose not established; span is the observed extent."),
    (0x4952_0001, 0x4952_0002, "unassigned", "purpose not established; span is the observed extent."),
    (0x4C47_0001, 0x4C47_0008, "unassigned", "purpose not established; span is the observed extent."),
    (
        0x4D42_0000,
        0x4D42_00FF,
        "M10 bus-stage sampler",
        "adapter_start.rs:1729 `tag = 0x4d42_0000 + stage * 4`, plus `tag + 1` "
        "for the address latch. ASSUMES stage < 64; if a startup stage is added "
        "past 63 the code spills into 0x4d43 and collides with the RM adapter "
        "family, so widen this span and re-check.",
    ),
    (0x4D43_0001, 0x4D43_00FE, "RM adapter / teardown", "NOTE_MC_* / NOTE_RESET_DIAGNOSTIC / 0x4d43_0013 teardown note."),
    (
        0x4D45_0000,
        0x4D45_0FFF,
        "CCSR enable readback",
        "rmapi_engine.rs:3944 `0x4d45_0000 + channel`. ASSUMES channel < 4096; "
        "a larger chid would spill into 0x4d46, which is unassigned.",
    ),
    (0x4D47_0001, 0x4D47_00FF, "golden / diagnostic", "NOTE_GOLDEN* and the 0x4d47_001x / 0x4d47_002x group."),
    (0x4D49_0010, 0x4D49_0023, "unassigned", "purpose not established; span is the observed extent."),
    (
        0x4D4A_0000,
        0x4D4A_0005,
        "breadcrumbs",
        "0x4d4a_0000..0x4d4a_0002 service breadcrumbs; 0x4d4a_0003..0x4d4a_0005 "
        "note 0x400500 at FIFO-access bracket entry, after the clear and after the "
        "re-enable (Claude.md section 23.4).",
    ),
    (
        0x4D50_0010,
        0x4D50_0036,
        "GM107 queue sampler",
        "rmapi_engine.rs:1090 `tag = 0x4d50_0010 + 4 * unit + i` with unit in "
        "0..2 and i in 0..3, so tag spans 0x4d50_0010..0x4d50_0016; the error "
        "path uses `tag + 0x20`, spanning 0x4d50_0030..0x4d50_0036. Fully "
        "determined by the loop bounds.",
    ),
    (
        0x4D51_0001,
        0x4D51_0007,
        "GM107 USERD sampler",
        "fixed 0x4d51_0001..0x4d51_0004 and 0x4d51_0007, plus "
        "`0x4d51_0005 + i` with i in 0..2. Fully determined.",
    ),
    (
        0x4D52_0000,
        0x4D52_004C,
        "USERD binding readback",
        "rmapi_engine.rs:3836 `0x4d52_0000 + offset`, where offset is matched "
        "against 0x08 | 0x0c | 0x48 | 0x4c, so the maximum is 0x4d52_004c.",
    ),
    (0x4D53_0000, 0x4D53_00FF, "queue sample counter", "0x4d53_0000 and `tag + 0x20`."),
    (
        0x4D54_1000,
        0x4D54_1004,
        "TLB poll outcome",
        "rmapi_engine.rs:2695 `0x4d54_1000 + u32::from(outcome)` where outcome "
        "is 1, 2 or 4.",
    ),
    (0x4D55_0001, 0x4D55_00FF, "GR bringup detail", "0x4d55_0001..0x4d55_0020 group."),
    (
        0x4D56_0001,
        0x4D56_0005,
        "floorsweep geometry",
        "rmapi_engine.rs:2559-2563, five fixed codes emitted once per "
        "apply_with. Added by the floorsweep note build.",
    ),
    (
        0x4D57_0000,
        0x4D57_08FF,
        "identity capture",
        "IDENT_BASE | (kind << 8) | field, with IDENT_KIND_* in 0..=8 and the "
        "widest field being ident_hit's `0x01 + (path & 31)`. Added by the "
        "section 4I.0k instrumentation.",
    ),
    (
        0x4D59_0000,
        0x4D59_FFFF,
        "GM107 residency",
        "NOTE_GM107_RESIDENCY | (kind << 12) | (chid & 0xfff), kind 1..=10 from "
        "gm107_note_held and 0xf for a refused directory release. Added by "
        "Claude.md section 19 (channel eviction before unbind and release).",
    ),
    (0x4E44_0001, 0x4E44_0200, "NVDEC bringup", "NOTE_BUNDLE / NOTE_CLEANUP / NOTE_DMACTL_LAST family."),
    (0x504D_0001, 0x504D_0300, "PMU bringup", "NOTE_ARGUMENT_* / NOTE_BUDGET / NOTE_DUMP family."),
    (0x544D_0001, 0x544D_00D0, "unassigned", "purpose not established; span is the observed extent."),
    (
        0x6E00_0000,
        0x6EFF_FFFF,
        "MMIO error trace",
        "rmapi_engine.rs:1078 `0x6e00_0000 | address`. address is a BAR0 offset "
        "below 0x1000_0000, so the OR cannot reach bits 28-31 and the result "
        "stays inside this prefix.",
    ),
    (
        0x6F00_0000,
        0x6FFF_FFFF,
        "MMIO read trace",
        "rmapi_engine.rs:1077 `0x6f00_0000 | address`, bounded as above.",
    ),
]

# Literals that share a note-code prefix but are not note codes.
NON_NOTE = {
    0x4D47_10A5: "rmapi_engine.rs:4309 pramin_write32 sentinel (first), not a note code",
    0x4D47_5A01: "rmapi_engine.rs:4310 pramin_write32 sentinel (last), not a note code",
}

LIT_RE = re.compile(r"0x([0-9a-fA-F][0-9a-fA-F_]*)")

# The module's own diagnostic band. Every recent note family lives here
# (0x4d42..0x4d57), and new instrumentation is expected to land here too, so
# the band is required to be fully accounted for: a literal in the band that
# belongs to no declared family fails the gate rather than passing unnoticed.
# Without this, a new family in a fresh prefix - for example the 0x4d59 prefix
# reserved for a future teardown/eviction lane - would be skipped silently,
# because it shares no prefix with any declared family.
RESERVED_BAND = (0x4D40, 0x4D5F)

# Populated by scan() for source files that cannot be read as text.
scan_errors: list[str] = []


def scan():
    """Yield (value, path, line) for every 8-hex-digit literal in the kernel.

    AppleDouble sidecars (`._*`) are skipped: they are macOS filesystem
    metadata, not source, and they appear in build trees that were populated
    from a macOS side. Any other file that is not valid UTF-8 is a real
    anomaly and is reported by `scan_errors` rather than silently skipped.
    """
    for path in sorted(KERNEL.rglob("*.rs")):
        if path.name.startswith("._"):
            continue
        rel = str(path.relative_to(ROOT))
        try:
            text = path.read_text()
        except UnicodeDecodeError as exc:
            scan_errors.append(
                f"{rel} is not valid UTF-8 at byte {exc.start}; it is not an "
                f"AppleDouble sidecar, so it cannot be scanned - resolve it "
                f"rather than skipping it"
            )
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in LIT_RE.finditer(line):
                raw = m.group(1).replace("_", "")
                if len(raw) != 8:
                    continue
                try:
                    yield int(raw, 16), rel, lineno
                except ValueError:
                    continue


def main() -> int:
    if not KERNEL.is_dir():
        print(f"FAIL: no kernel source directory at {KERNEL}")
        return 2

    failures: list[str] = list(scan_errors)
    prefixes = {lo >> 16 for lo, _, _, _ in FAMILIES} | {hi >> 16 for _, hi, _, _ in FAMILIES}

    # 2. Declared spans must be pairwise disjoint.
    for i, (lo_a, hi_a, owner_a, _) in enumerate(FAMILIES):
        for lo_b, hi_b, owner_b, _ in FAMILIES[i + 1 :]:
            if lo_a <= hi_b and lo_b <= hi_a:
                failures.append(
                    f"declared spans overlap: {owner_a} [0x{lo_a:08x}, 0x{hi_a:08x}] "
                    f"and {owner_b} [0x{lo_b:08x}, 0x{hi_b:08x}]"
                )

    # 1 + 4. Every literal in a note prefix must land in exactly one span.
    # Keyed by span, not by owner: several spans legitimately share an owner
    # label, and collapsing them would hide a stale span behind a live one.
    occupied = {(lo, hi): 0 for lo, hi, _, _ in FAMILIES}
    band_lo, band_hi = RESERVED_BAND
    for value, rel, line in scan():
        prefix = value >> 16
        in_band = band_lo <= prefix <= band_hi
        if prefix not in prefixes and not in_band:
            continue
        if value in NON_NOTE:
            continue
        hits = [(lo, hi, owner) for lo, hi, owner, _ in FAMILIES if lo <= value <= hi]
        if not hits:
            where = (
                "is in the reserved diagnostic band 0x4d40..0x4d5f but "
                if in_band
                else "shares a note-code prefix but "
            )
            failures.append(
                f"0x{value:08x} @ {rel}:{line} {where}falls in no declared "
                f"span - declare it or move the code"
            )
        elif len(hits) > 1:
            failures.append(
                f"0x{value:08x} @ {rel}:{line} falls in {len(hits)} declared "
                f"spans: {', '.join(o for _, _, o in hits)}"
            )
        else:
            occupied[(hits[0][0], hits[0][1])] += 1

    # 3. No declared span may be stale.
    for lo, hi, owner, _ in FAMILIES:
        if occupied[(lo, hi)] == 0:
            failures.append(
                f"declared span for {owner} [0x{lo:08x}, 0x{hi:08x}] contains no "
                f"code - it is stale; remove it or restore the emitter"
            )

    # Report.
    print(f"declared families: {len(FAMILIES)}")
    print(f"distinct 16-bit prefixes: {len(prefixes)}")
    print(f"non-note literals allowlisted: {len(NON_NOTE)}")
    print()
    print(f"{'span':27} {'codes':>5}  owner")
    for lo, hi, owner, _ in FAMILIES:
        print(f"[0x{lo:08x}, 0x{hi:08x}] {occupied[(lo, hi)]:5}  {owner}")

    if failures:
        print(f"\nFAIL: {len(failures)} violation(s)")
        for f in failures:
            print(f"  - {f}")
        return 1

    print("\nPASS: every note code falls in exactly one disjoint declared span")
    return 0


if __name__ == "__main__":
    sys.exit(main())
