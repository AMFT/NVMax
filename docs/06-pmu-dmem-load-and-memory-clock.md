# PMU DMEM load and the memory clock on the Tesla M10 (GM107)

## Summary

In the stock 580.178.04 guest capture taken on the T620 test platform, the **memory clock is never
reprogrammed at all** — not during the PMU DMEM load, not during the DMEM window, and not anywhere
after 7.426409 s. The two memory PLLs are never written anywhere in the capture, so the PMU DMEM
load is **not associated with a memory-clock transition**. What changes inside the DMEM window is a
**GPC/core clock path switch**, host-driven and fully reversed before the window closes. A
host-driven memory-clock transition is excluded for the whole capture; a GPU-internal one is
neither supported nor excluded, because an MMIO trace records host-initiated accesses only.

## Evidence legend

| Marker | Meaning |
|---|---|
| `[T]` | Observed on real hardware or from the original driver |
| `[O]` | Observed in a log or run artifact |
| `[A]` | Static analysis (binary / instruction-level read) |
| `[D]` | Decompiler pseudocode |
| `[E]` | Executed original instructions (emulation / oracle) |
| `[S]` | Source reading |
| `[I]` | Inference — not established by the cited evidence |

**No `[D]` (decompiler pseudocode) and no `[E]` (executed original instructions) were produced** in
the underlying analysis: it used no decompiler and ran no target code.

---

## 1. Scope of the capture

| Item | Value |
|---|---|
| Capture | the stock 580.178.04 guest MMIO trace, 34,067,959 B |
| Records scanned | 846,539 R/W events (plus 12 header lines and `UNKNOWN` records) |
| Time span | 4.008797 s → 16.568593 s |
| BAR0 base | `0xfd000000` (BAR1 `0x0e0000000000`, BAR3 `0x0e0010000000`) |
| Board | T620 guest, stock 580.178.04 `nvidia.ko` |
| PMU DMEM window | 8.700423 s → 11.922780 s (`0x10a1c4` first/last) |
| Clock region `0x130000–0x13ffff` | 728 accesses |
| PLL region `0xe000–0xffff` | 1,855 accesses (includes the InfoROM bypass toggle, see §5.4) |

**Value policy — capture privacy.** The project's rule in
`reports/t620-m10-preupload-phase-map.md:424` is a *closed* allowlist: a value is emitted only for
reads at `0x502620`/`0x409620` and writes at `0x41a100`/`0x409100`/`0x41a10c`/`0x40910c`/`0x409840`;
"every other access is reported as direction and offset only". On 2026-12-04 that allowlist was
extended to the clock registers, which is what makes §5.6 decidable. Still excluded,
unchanged: the PMU DMEM data port `0x10a1c4` (the rule does not name it, so it stays out), the
FECS/GPCCS memory-control/tag/data ports `0x41a180`/`0x41a188`/`0x41a1c0`/`0x41a1c4`/`0x409180`/
`0x409188`/`0x4091c0`/`0x4091c4`, and `0xe208` (InfoROM bypass, not clock state). **No firmware
payload value is read or reported anywhere in this document.**

**What this capture can and cannot show.** An MMIO trace records **host-initiated** BAR accesses. A
register write performed by PMU firmware running on the GPU is internal to the device and does not
appear. The capture can therefore prove what the host wrote and when; it cannot, by itself, exclude
a GPU-internal clock change. §8 is a statement about host-driven clock activity only.

---

## 2. Answer

**The memory clock is never reprogrammed at all. The PMU DMEM load is not associated with a
memory-clock transition.**

The project's own GM107 clock decoder, `kernel-open/nvidia/gm107_clock_snapshot.h`, separates the
two domains and settles the question at register level:

| Domain | Registers (`[S]`) | Writes at/after 8.700416 s |
|---|---|---|
| **Memory** | mux `0x1373f4`, source `0x137320`, divider `0x137330`, PLLs `0x132020` / `0x132000`, coefficients `0x132024`–`0x132040` | **0** — last memory-path write is 7.426409 s |
| **GPC** | selector `0x137100` bit 0, PLL `0x137000` / `0x137004`, source `0x137120` / `0x137140`, non-PLL source `0x137160` / `0x1371d0`, divider `0x137250` | **19 changes** — a real transition, see §5.6 |

The two memory PLLs `0x132000` and `0x132020` have **zero writes in the entire capture**; they are
only read. This is the sharpest form of the answer: the memory clock is static for the whole trace.
What does happen inside the DMEM window is a **GPC/core clock path switch, not a memory-clock
change** (§5.6): host-driven, beginning ~113 ms after the PMU start and fully reversed before the
window closes.

---

## 3. Eight evidence items

Every item below is direct. Nothing in this section is inference.

**E1 — The complete PMU Load window touches no clock register.** `[T]`
61 events, 20 distinct offsets, trace lines 291581–291641, 8.700333 → 8.700710 s. The window
touches **exactly two non-PMU registers** — `0x70000` (one read) and `0x21c04` (one fuse read) —
and **no register in `0x13xxxx` or `0xe8xx` is accessed at all**. The window is enumerated in §4.

**E2 — The domain-0x13 clock registers are written once, early.** `[T]`
Every write to the clock-domain-0x13 multiplexer `0x137190`, divider `0x137280` and PLL `0xe800`
in the whole capture happens at **7.424 s** — 1.276 s **before** the first DMEM write at
8.700416 s. After that point those registers are only ever read. Per-register counts are in §5.2.

**E3 — The memory-clock path receives no write at or after the DMEM window.** `[T]` `[S]`
Measured against the register set that `kernel-open/nvidia/gm107_clock_snapshot.h:84-92`
(`nv_rs_clock_mem`) defines: the last memory-path write is 7.426409 s, 1.274 s before the DMEM
window opens and 1.274 s before the PMU is started at 8.700696. Per-register detail in §5.3.

**E4 — The two memory PLLs are never written at all.** `[T]`
`0x132020` (mux 1) and `0x132000` (mux 2) have zero writes in the entire capture, as do their
coefficients `0x132024`/`0x132028`/`0x13202c`/`0x132030`/`0x132034`, `0x132004` and the fraction
word `0x132040`. They are read only.

**E5 — Memory-controller startup is a VBIOS ROM program, early.** `[T]` `[S]`
`reports/maxwell-memory-controller-startup.json` reproduces a ROM segment (image offset
`0x9a34`–`0x9afb`) against this exact capture: 30 expected MMIO events, **30 matched, 0
mismatched**, capture lines 79212–79241 — `7.424646 R 0x000200`, `7.424652 W 0x000200`,
`7.424658 W 0x137330`, `7.424664 W 0x137310`, `7.424670 W 0x137300`, … `7.424853 W 0x12009c`.
`src/nvidia/src/gpu/gm107_board.rs:74-84` implements the sibling board program
(`0x1373f0`=1, `0x137380`=0, `0x137360`=3, read `0x137310`, RMW `0x137310`, `0xe9f8`=3), which
appears at 7.421567–7.421602 `[T]`. Both are **VBIOS programs, 1.28 s before the DMEM window**, not
driver clock transitions.

**E6 — No direct call edge between the PMU Load routine and the clock domain.** `[A]`
The 580.178.04 module contains **no direct call edge in either direction** between the PMU Load
`_nv051860rm` and the clock-domain-0x13 query `_nv021004rm`, and the DMEM boundary register
`0x10a268` appears **nowhere in the entire module**.

**E7 — The DMEM ports are `.rodata` data, not immediates, and the dispatch objects are separate.**
`[A]`
A 32-bit little-endian scan of every executable section of `nvidia.ko` finds **zero** occurrences
of `0x10a1c0`, `0x10a1c4` and `0x10a268`; the same scan of `nv-kernel.o_binary` `.text` agrees. A
whole-file scan locates them only in **`.rodata`**: `0x10a1c0` × 2, first at `.rodata+0x14130`
(`.ko`); `0x10a1c4` × 8, first at `.rodata+0x1413c`; in the object, `.rodata+0x12a90` and
`.rodata+0x12ce4…0x12d2c`; and `0x10a268` has **0 occurrences in the entire module** — no `.text`,
`.rodata` or `.data` hit. The PMU and clock HAL dispatch objects are separate tables (§6.4).

**E8 — What does change inside the DMEM window is the GPC/core clock path.** `[T]`
18 registers change value inside the DMEM window, and every one of them is in the GPC path. The
memory-clock path is not among them. Detail in §5.6.

---

## 4. The PMU Load window in full

61 events, 20 distinct offsets, trace lines 291581–291641, 8.700333 → 8.700710 s `[T]`. Every
distinct offset is listed below, in emission order; repeated offsets carry their count.

| ts (s) | Dir | Offset | Note |
|---|---|---|---|
| 8.700333 | R | `0x70000` | single non-PMU read |
| 8.700342 / 8.700348 | R / W | `0x10a048` | bind |
| 8.700355 / 8.700361 | R / W | `0x10a090` | bind |
| 8.700367 | W | `0x10a480` | bind |
| 8.700373 | W | `0x10a200` | not in the V100 row |
| 8.700380 | R | `0x10a20c` | not in the V100 row |
| 8.700386 | W | `0x10a004` | bind completion |
| 8.700395 | R | `0x21c04` | OBJFUSE+150 fuse read — the only other non-PMU access |
| 8.700402 | R | `0x10a108` | |
| 8.700416 / 8.700493 | W | `0x10a1c0` | DMEM control, twice |
| 8.700423 | W ×12 | `0x10a1c4` | 12-word block |
| 8.700499 | W ×21 | `0x10a1c4` | 21-word block |
| 8.700624–8.700679 | mixed, 10 events | `0x10a110`/`0x10a114`/`0x10a118`/`0x10a11c` | not in the V100 row |
| 8.700685 | W | `0x10a104` | BOOTVEC |
| 8.700691 | W | `0x10a100` | CPUCTL |
| 8.700696 | W | `0x10a080` | PMU start — **the only start in the capture** |
| 8.700704 / 8.700710 | W / W | `0x10aa74` / `0x10aa70` | gating |

The project's own T620 phase map already groups this window:
`reports/t620-m10-preupload-phase-map.json` `/phases/records/110` — phase 2457, 51 events, 12 distinct
offsets, 8.700402 → 8.700710 s, and its `0x10a1c0` W = 2 / `0x10a1c4` W = 33 matches the 12 + 21
blocks exactly. That record carries only `block_label: "PFB"`, a GV100-derived 64 KiB label, so it
corroborates the counts but adds no identity.

---

## 5. Register-level evidence

### 5.1 The two clock domains

| Domain | Path registers | `[S]` decoder |
|---|---|---|
| **Memory** | `0x1373f4` mux, `0x137320` source mux, `0x137330` divider, `0x132020` / `0x132000` PLLs | `nv_rs_clock_mem`, `kernel-open/nvidia/gm107_clock_snapshot.h:84-92` |
| **GPC** | `0x137100` selector, `0x137000` / `0x137004` PLL, `0x137120` / `0x137140` source mux / divider, `0x137160` / `0x1371d0` non-PLL source / divider, `0x137250` final divider | `nv_rs_clock_gpc`, `gm107_clock_snapshot.h:70-83` |
| **Domain 0x13** (a separate, third path) | `0x137190` multiplexer, `0x137280` divider, `0xe800` / `0xe804` PLL and coefficient | — |

Domain 0x13 is **not** the memory clock on GM107: the memory clock sits behind mux `0x1373f4` on
`0x132000` / `0x132020`, a different path from domain 0x13's `0x137190` / `0x137280` / `0xe800`
(see §7 and §9 item 4).

### 5.2 Domain-0x13 and PLL writes are a single early episode

Whole-capture writes in the clock/PLL ranges: 573. The domain-0x13 registers specifically `[T]`:

| Register | Role (`[S]`) | Writes | Reads | Write timestamps |
|---|---|---|---|---|
| `0x137190` | domain-0x13 multiplexer | 1 | 5 | 7.424465 |
| `0x137280` | domain-0x13 divider | 1 | 4 | 7.424221 |
| `0xe800` | PLL config | 2 | 182 | 7.424270, 7.424344 |
| `0xe804` | PLL coefficient | 0 | 89 | — |
| `0xe820` | second PLL config | 2 | 52 | 7.424287, 7.424361 |
| `0xe824` | second PLL coefficient | 0 | 24 | — |

**No write to any of these occurs at or after 8.700416 s.** The DMEM window opens 1.276 s later.

### 5.3 The memory-clock path, register by register

`[T]`, against `nv_rs_clock_mem` (`kernel-open/nvidia/gm107_clock_snapshot.h:84-92`):

| Register | Role | Writes | Last write | Writes ≥ 8.700416 s |
|---|---|---|---|---|
| `0x1373f4` | memory mux (`& 15`, must be 1 or 2) | 3 | 7.426409 | **0** |
| `0x137320` | memory source mux | 1 | 7.426276 | **0** |
| `0x137330` | memory divider | 2 | 7.426263 | **0** |
| `0x132020` | memory PLL (mux 1) | **0** | never | **0** |
| `0x132024`/`0x132028`/`0x13202c`/`0x132030`/`0x132034` | its coefficients | **0** | never | **0** |
| `0x132000` | memory PLL (mux 2) | **0** | never | **0** |
| `0x132004` | its coefficient | **0** | never | **0** |
| `0x132040` | fraction word for `0x132020` | **0** | never | **0** |

**The memory clock is static for the entire capture.**

### 5.4 Clock-domain-0x13 reads recur — four times, none inside the load

The mux → divider read pair `0x137190` → `0x137280` occurs **four times** in the capture `[T]`:

| mux read | divider read | Inside the DMEM window? |
|---|---|---|
| 7.465752 | 7.465759 | no — 1.23 s before |
| 8.786656 | 8.786664 | yes |
| 8.827499 | 8.827506 | yes |
| 11.895535 | 11.895542 | yes |

**Three of the four fall inside the DMEM window, but none is inside the PMU Load window**
(8.700333–8.700710), whose nearest preceding pair is 1.23 s earlier. The pattern is a recurring
clock-cache refresh, not a load-time step. The 8.8275 instance sits at the **end** of a 0.59 ms
clock-cache read block (8.826931–8.827520) that repeatedly reads `0xe800`/`0xe804`/`0xe820`/`0xe824`
and touches clock-cache entries `0x13713c`, `0x13715c`, `0x13717c`, `0x13726c`, `0x137270`,
`0x1370e0`, `0x1370e4`, `0x137180`, and it is bracketed by **two identical DMEM burst groups**
(8.826513 and 8.827558: each `6 W + 3 W` then `1 R + 5 R + 6 R`, then `W 0x10a004`, `R 0x10a01c`)
`[T]`. `0xe208` is **not** a PLL register: it is the InfoROM serial-bypass toggle, `_nv051775rm`
(Pmgr+218), per `tools/map_trace_segments.py:156-161`. Its 362 writes are excluded from all clock
claims.

### 5.5 Registers the V100 row uses that GM107 never touches

Whole-capture counts `[T]`: `0x10a268` (DMEM boundary) **0**; `0x10a130` (boot `|= 2`) **0**;
`0x10a134` (reset gating) **0**; `0x10a3c0` / `0x10a3c4` (reset(0) / reset(1)) **0 / 0**;
`0x10a800` / `0x10a804` (HPQ / LPQ head) **0 / 0**; `0x1221fc` (reset(1) read) 6 reads, 0 writes. The
GM107 reset/idle sequence that *is* present runs at 8.5884–8.5919 s (`0x10a014`, `0x10a01c`,
`0x10a010`, `0x10a04c`, `0x10a10c`, `0x10a0a4`, `0x10a058`, `0x10a048`), ~109 ms **before** the DMEM
write, with two bind sequences (`0x10a048`/`0x10a090`/`0x10a480` at ~8.5919 and ~8.7003).

### 5.6 What actually changes inside the DMEM window: a GPC clock path switch

With clock-register values in scope (the allowlist extension described in §1), the 8.827 s /
11.896 s read-then-write pairs are no longer ambiguous — they **do** change state. 18 registers
change value inside the DMEM window, and every one of them is in the GPC path. The memory-clock path
is not among them.

**GPC path — a real transition** `[T]`, against `nv_rs_clock_gpc`
(`kernel-open/nvidia/gm107_clock_snapshot.h:70-83`):

| Register | Role | Change inside window |
|---|---|---|
| `0x137100` | `bool pll = … & 1` — the PLL-path selector | `0x00000000` → `0x00000001` (8.818091) → `0x00000005` (8.818609); back `0x00000005` → `0x00000001` (11.912718) → `0x00000000` (11.913268) |
| `0x137000` | GPC PLL control | 6 changes: `0x00010000` → `0x00010001` → `0x00010021` → `0x00010025` (8.817988–8.818055); `0x00030025` → `0x00030021` → `0x00030020` → `0x00030000` (11.913281–11.913307) |
| `0x137004` | GPC PLL coefficient | 5 changes, enable 8.817848–8.818189, disable 11.913072–11.913213 |
| `0x13700c`, `0x137010`, `0x137014`, `0x13701c` | GPC PLL block neighbours | 4 / 2 / 8 / 9 changes |
| `0x137160` | non-PLL GPC source | `0x00000003` → `0x10000003` (8.818104); back (11.913239) |
| `0x1371d0` | non-PLL GPC divider | `0x81200202` → `0x8120020a` (8.813354); back (11.913226) |
| `0x137120`, `0x137140` | PLL source mux / divider | written at 8.817832 / 8.817824 with the **same** values as at 7.424 — write-back, no change |
| `0x137250` | GPC final divider | 1 write, 7.424115 — none in window |

Two further PLL blocks follow the **identical** enable/disable progression as `0x137000`, so three
PLL control blocks are cycled together: `0x137040` / `0x137044` (4 + 1 changes, 8.818554–8.818581
and 11.912732–11.912738) and `0x1370e0` / `0x1370e4` (4 + 1 changes, 8.827181–8.827215 and
11.896029–11.896035). Neither is a memory PLL — those are `0x132000` / `0x132020`, which are never
written. Four further clock-cache entries change once or twice each: `0x137168`, `0x13717c`,
`0x13726c`, `0x137270`.

**Reading.** At 8.813–8.827 s the driver switches the GPC clock onto its PLL path and locks it; at
11.895–11.913 s it switches back to the non-PLL source and disables the PLLs. This is a
**GPC/core clock transition**, host-driven (it appears as BAR0 MMIO writes in the guest trace),
starting ~113 ms after the PMU start and fully reversed before the DMEM window closes at 11.922780.
The PMU Load window itself (8.700333–8.700710) remains clean of any clock access.

`0x137310` changes exactly once in the window, at 8.796799 (`0x81200606` → `0x81201606`, bit 12).
It is a memory-controller startup register (`gm107_board.rs:78-84`,
`reports/maxwell-memory-controller-startup.json`) but it is **not** in the memory-clock path as the
project's own GM107 clock decoder defines it. `0x137300`, its neighbour, is written five times in
the window and every one is an exact write-back of the value just read — no change.

---

## 6. Symbol-level and binary evidence

Produced with read-only ELF64 parsers. No decompiler, no emulator, no writes.

### 6.1 Address spaces — validated

The pre-existing Ghidra exports were taken from the **linked `nvidia.ko`**, not from
`nv-kernel.o_binary`: in the linked module a symbol's `.text` offset is its `st_value` (`.text`
`sh_addr` = 0) — `_nv027605rm` = `0x64dfd0` = export `elf_entry` ✓ — and a Ghidra address is
`ko + 0x102A40` (`rebase_delta = 1059392`; `0x64dfd0 + 0x102A40 = 0x750a10` = export
`imported_entry` ✓). In the object the `.text` offset is `ko - 0x23D00`, constant across
`_nv027605rm`, `_nv029864rm` and `_nv033231rm` ✓.

### 6.2 Key symbols

| Symbol | Role `[S]` | `ko` | `obj` |
|---|---|---|---|
| `_nv051860rm` | Pmu Load | `0xa19a00` | `0x9f5d00` |
| `_nv021004rm` | ClockManager+198, domain 0x13 frequency | `0x1fa960` | `0x1d6c60` |
| `_nv021042rm` | domain object | `0x1fce80` | `0x1d9180` |
| `_nv021043rm` | wrapper | `0x1fd760` | `0x1d9a60` |
| `_nv021061rm` | divider (`0x137280`) | `0x1fdd90` | `0x1da090` |
| `_nv021062rm` | multiplexer (`0x137190`) | `0x1ffd10` | `0x1dc010` |
| `_nv021066rm` | PLL (`0xe800`/`0xe804`) | `0x204a70` | `0x1e0d70` |
| `_nv020155rm` | ClockManager+138 schematic builder | `0x1fa700` | `0x1d6a00` |
| `_nv021109rm` | mark register caches for reading | `0x1fc5e0` | `0x1d88e0` |
| `_nv028946rm` | OBJFUSE+150 | `0x5b1830` | `0x58db30` |
| `_nv051947rm` | receives the domain inner value | `0xa17390` | `0x9f3690` |
| `_nv051259rm` | references the DMEM-port `.rodata` table | `0x9594a0` | `0x9357a0` |

The matching Ghidra address for each is `ko + 0x102A40` (see §6.1); for example `_nv051860rm` is
`0xb1c440` and `_nv021004rm` is `0x2fd3a0`.

### 6.3 The DMEM ports are table-driven, and an earlier method was wrong

The surrounding words in `.rodata` form a table-driven register script: repeating
`{0x000100f2, register, 0x00000000}` triples with `0xdeadbed3`/`0xdeadbed4`/`0xdeadbed5`
sentinels, alongside `0x10a040`, `0x10a40c`, and in the same `.rodata` region `0x1371a0`,
`0x137294`, `0xe208` and PCI-config offsets.

**Correction.** An earlier plan in the source analysis was to byte-search `.text` for `c4 a1 10 00`
and `c0 a1 10 00` to find the DMEM port programmers. **That method was wrong**: those constants are
data, so an immediate scan of `.text` can never find them. The corrected method is a whole-file scan
with a `.rodata` cross-reference, which is what E7 reports. Only three `.text` functions carry
relocations into that `.rodata` region: `_nv051259rm` (three sites), `_nv051263rm` (one) and
`_nv015271rm` (one).
### 6.4 No direct call edge, and separate dispatch tables

Relocation coverage in the object is good: 390,201 `.text` relocations (315,272 `PC32`, 74,928
`R32S`), all inside sized `FUNC` bodies; 43,079 of 59,501 functions have at least one `[A]`.

- `_nv051860rm` (Pmu Load, 2,640 B): 18 direct call targets, **21 indirect call sites** via
  `__x86_indirect_thunk_rax`, 4 anonymous `.text` refs, **0 `.rodata` refs**, and **0 direct
  callers** — it is reached only through a dispatch table, at `.rodata+0x4dc8fa0`.
- `_nv021004rm` (domain 0x13): 6 direct call targets; callers are exactly **`_nv021005rm`** (×2)
  and **`_nv005865rm`** (×2).
- `_nv021005rm`: called only by `_nv005865rm` (×2). `_nv005865rm`: **0 direct callers**.

**None of `_nv051860rm`'s 18 direct callees is a `_nv0210xx` / `_nv0201xx` clock function, and
neither of `_nv021004rm`'s two callers appears among them.** The only remaining route from PMU Load
to the clock domain is one of the 21 indirect call sites, through an object pointer.

Dispatch-table offsets below are `nv-kernel.o_binary` `.rodata` offsets (the object carries the
`.rela.rodata` entries; the linked module does not): `_nv051860rm` has 1 slot at
`.rodata+0x4dc8fa0`; `_nv021042rm` has 5 at `.rodata+0x4c45e20`, `+0x4c45e40`, `+0x4c46300`,
`+0x4c47200`, `+0x4c47220`; `_nv021043rm` 1 at `+0x4c45ea0`; `_nv021061rm` 1 at `+0x4c45fa0`;
`_nv021062rm` 1 at `+0x4c460a0`; `_nv021066rm` 1 at `+0x4c462a0`. `_nv021004rm`, `_nv020155rm`,
`_nv021109rm`, `_nv051259rm`, `_nv051263rm`, `_nv015271rm`, `_nv028946rm` and `_nv051947rm` have
**0** dispatch slots. The clock slots form one table with a 0x20-byte stride spanning
`.rodata+0x4c45e20…0x4c47220`. The PMU Load slot is ~1.58 MB away in a different table. **The PMU
and clock HAL dispatch objects are separate.**

### 6.5 A false lead removed

`_nv047869rm` is called 17× from `_nv051860rm` and 7× from `_nv021004rm`, which looks like a shared
link. It is not: `_nv047869rm` has **58,455 referencing sites** across the object — a ubiquitous
helper. Its presence in both is not evidence of a semantic connection.

---

## 7. What the project's own notes already establish

- `analysis/closed-driver-580/pmu-implementation-notes.md:46` — the V100 boot row, including
  `clock domain 0x13` between the bind and the DMEM write, and `R 0x10a268`. `:358` — *"Clock
  domain 0x13 | ClockManager+198 `_nv021004rm`: multiplexer 0x137190, divider 0x137280, PLL
  0xe800/0xe804, 27000 kHz source; traced words give 540000 kHz | E 266, T 147426-147429"*.
- `src/nvidia/src/gpu/pmu_level.rs:70-124` — `clock_domain_13_khz` is a **pure read**: read
  `0x137190`, pick an input from `CLOCK_MUX_TABLE`, and for input `0xc` read `0x137280`, `0xe800`,
  `0xe804` and compute kHz. It writes nothing. `reports/gpu-pmu-level-original.json:34-35` — V100
  traced values `0x137190=0x3`, `0x137280=0x87100004`.
- The V100 PMU Load argument block's `+0x00` frequency (540,000,000 Hz) equals domain 0x13's traced
  540,000 kHz, while this project's GV100 MCLK constant is 877,000/877,500 kHz
  (`src/nvidia/src/gpu/thermal_power.rs`, `src/nvidia/src/rmapi/gpu.rs:2663`). **On GV100, domain
  0x13 is not the memory clock** — so even on the reference platform the frequency handed to the PMU
  firmware is not a memory-clock value.
- `evidence/2026-11-30-m10-driver-clock-ab/clock-driver/firmware.md` — the M10 boards decode to a
  2,600 MHz memory clock (5,200 MT/s effective, 810 MHz low state), 8,192 MiB GDDR5; `0x137000` is
  the GPC PLL. `reports/t620-m10-80b-findings.md:55` notes Maxwell's GDDR5 controller differs from
  the V100 HBM2 path that the 26.2% upstream result concerns.

---

## 8. The inference boundary

Everything in §3–§7 is direct. The following is `[I]` and must not be read as established.

1. **The frequency in the PMU Load argument block is most plausibly the PMU's own operating clock,
   not a memory clock.** Basis: on GV100 it equals domain 0x13's 540 MHz, which is not MCLK there;
   `clock_domain_13_khz` is read-only; the PMU firmware needs its own clock to set up timers.
   *Not verified for GM107* — the capture's PMU Load window contains no clock read at all, so there
   is no GM107 trace evidence for the field's origin.
2. **A host-driven memory-clock transition is excluded for the whole capture; a GPU-internal one is
   neither supported nor excluded.** The memory clock path receives no host write at all after
   7.426409 s and the memory PLLs are never written (§5.3). But the capture is host-side only (§1),
   so a register write performed by PMU firmware on the GPU would be invisible. **No positive
   evidence for such a change exists in this material.**
3. **The two DMEM blocks (12 then 21 words) before a single BOOTVEC/CPUCTL/START are unidentified.**
   The 21-word count matches the ACR variant in `acr-load-implementation-notes.md:155`, but on the
   T620 it precedes the same start registers as the 12-word block. Identifying it needs either
   values (excluded by the allowlist) or decompilation.

---

## 9. What cannot be settled offline, and the cheapest way to settle it

| # | Open item | Cheapest resolution | Needs |
|---|---|---|---|
| 1 | ~~Whether the 8.827 s / 11.896 s clock-cache RMWs change anything~~ | **RESOLVED 2026-12-04.** The allowlist was extended to the clock registers; §5.6 gives the full classification. They change state, and they are GPC-path, not memory-path | done |
| 2 | Which of `_nv051860rm`'s 21 indirect call sites (if any) reaches the clock domain on GM107 | One decompiler pass over `_nv051860rm` in the **existing** durable Ghidra project | a tool binding that can select the existing project |
| 3 | Identity of the 21-word DMEM block | Same decompiler pass, or an allowlist extension for `0x10a1c4` on a named, non-firmware subset | as above |
| 4 | Whether domain 0x13 on GM107 is a memory clock | GM107 clock-domain enumeration. Now partly answered: `gm107_clock_snapshot.h` puts the memory clock on `0x132000`/`0x132020` behind mux `0x1373f4`, a *different* path from domain 0x13's `0x137190`/`0x137280`/`0xe800`. So domain 0x13 is not the memory clock on GM107 either | code/table work, no hardware |
| 5 | Whether a memory-clock transition happens at all in a normal session on this platform | A capture that includes a P-state change; the present capture contains none — the memory clock is static for its whole 12.6 s | hardware |

**On the analysis tooling.** A durable, already-analysed Ghidra project exists and prior analysis
runs used it read-only: project `rm_all_580`, program `nv-kernel.o_binary`, sha256
`aed28290…49371d`, `import_mode = existing-project-private-copy-v1`,
`annotation_policy = read-only-existing-project-v1`. The subject digest matches the local object
(`5269a23f…6f4b`), so that project analyses exactly the artifact in question. **The real gap is a
tool binding, not an import:** the available `open_binary` interface exposes only `path`, `format`,
`provider_id` and `snapshot_path`, so the existing project cannot be selected and any provider
query on the open subject falls back to a fresh ephemeral import of a 112 MB / 59,501-function
object. **Recommendation: do not authorise a reimport** — either obtain a binding that can select
the existing project, or accept that open items 2 and 3 stay open.

---

## 10. Artifacts and reproduction

| What | Description |
|---|---|
| Stock guest MMIO capture (read-only) | the T620 stock 580.178.04 trace, 34,067,959 B |
| Local 580.178.04 module | `nvidia.ko` (SHA-256 `c29e41a4…1836`, 121,953,981 B) |
| Local 580.178.04 object | `nv-kernel.o_binary` (SHA-256 `5269a23f…6f4b`, 112,677,456 B) |
| Pre-existing Ghidra exports | the project's `ghidra-out/` export directory |
| Read-only analysers used | the analysis's own ELF/trace parsers (`koq.py`, `calls.py`, `scan.py`, `rodata_users.py`, `trace_region.py`, `timeline.py`, `mapcheck.py`, `elfq.py`, `dmem_bursts.py`, `clock_changes.py`), producing a 2,926-line value-free clock+PMU timeline and a 417-line clock-register value track |
| Project files cited read-only | `analysis/closed-driver-580/{pmu-implementation-notes.md,acr-load-implementation-notes.md}`, `reports/{t620-m10-preupload-phase-map.md,t620-m10-preupload-phase-map.json,maxwell-memory-controller-startup.json,gpu-pmu-level-original.json,t620-m10-80b-findings.md}`, `src/nvidia/src/gpu/{clock_cache_data.rs,pmu_level.rs,gm107_board.rs}`, `tools/map_trace_segments.py`, `evidence/2026-11-30-m10-driver-clock-ab/clock-driver/firmware.md` |

The analysers were read-only throughout: `mapcheck.py` (address-space validation), `koq.py` and
`scan.py` (immediate and whole-file scans), `rodata_users.py` (`.rodata` cross-references),
`calls.py` (call graph), `trace_region.py` / `timeline.py` / `clock_changes.py` (trace slicing and
register value tracking), `dmem_bursts.py`, `elfq.py`.

**Zero repository writes, zero commits, zero pushes, no hardware access, no credential used or
revealed.** The only files written by the underlying analysis were the analysis documents
themselves and the read-only analysers.

---

## Provenance

**Source analysis.** *Offline 580.178.04 PMU DMEM → memory-clock transition analysis* — written
**2026-12-04**, offline only: no hardware trial, no power change, no full-host reset, no
expanded multi-GPU run, no clock change, no repository edit, no commit, no push. All artifacts are
580.178.04; no 580.159.03 artifact enters any claim.

**Scope of the underlying work.** Static analysis of the stock 580.178.04 guest MMIO capture
together with the closed 580.178.04 module and object, using read-only ELF parsers. No decompiler
was used and no target code was executed, so no `[D]` or `[E]` evidence exists in this document.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver ·
`[O]` observed in a log or run artifact · `[A]` static analysis (binary / instruction-level read) ·
`[D]` decompiler pseudocode · `[E]` executed original instructions (emulation / oracle) ·
`[S]` source reading · `[I]` inference — not established by the cited evidence.
