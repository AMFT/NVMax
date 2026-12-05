# The `0x418880` GPC MMU mirror — implemented, executed, closed negative

**Summary.** `0x418880` is a mirror, not a constant: the newer-chip sequence writes
`0xf300187f & read(0x100c80)`, and stock GM107's literal `0` is that mirror of stock's own
`0x208000`. The 2026-12-04 correction had pinned the register to stock's literal, which left the
graphics side claiming 128 KiB big pages while this die's hub and page tables use 64 KiB. That mixed
state was removed on 2026-12-05 by writing the computed mirror instead. The die now reads
`gr418880 = 1`, six floorsweep registers agree with stock for the first time — **and every stall
observable is unchanged. The mirror is not the cause either.**

---

## Evidence-class legend

**[T]** observed on real hardware or in the proprietary 580.178.04 driver's own execution ·
**[O]** read out of a captured log, run artifact or machine-generated report ·
**[A]** static analysis of source · **[D]** decompiled proprietary code ·
**[E]** external or emulated knowledge · **[S]** reading of the capture and analysis tooling ·
**[I]** inference, not established by any of the above.

---

## 1. What changed

One file: `src/nvidia/src/fifo/gm107.rs`. The register is written as the computed mirror
`0xf300187f & read(0x100c80)` instead of a literal `0`, with two new constants **[A]**:

| constant | value | role |
|---|---|---|
| `GPC_MMU_CTRL_MIRROR` | `0xf300_187f` | the mirror mask |
| `GPC_MMU_CTRL_MIRROR_SRC` | `0x100c80` | the register the mirror is computed from — named for its role here, because its hardware name is not established |

The read sits immediately before the index-0 write with no intervening write, which is where the
stock trace puts it (L304071–304072) **[T]**.

A new test, `gpc_mmu_ctrl_is_the_computed_mirror`, runs the mirror against both `0x208000` (stock's
hub → `0`) and `0x208001` (this die → `1`). A pinned constant would satisfy one and fail the other,
so the pair proves the written value follows the read rather than being pinned **[A]**.

## 2. Offline validation

6/6 `fifo::gm107` tests; `cargo fmt --all -- --check` clean; `cargo clippy --workspace --all-targets
-- -D warnings` clean; `make modules` rc 0 with `check_kernel_module.py` passing all ten checks,
zero GOT relocations, `largest_stack 1000`; module
`118838c05b6f88eb3ad2d4a2607eebb6d4b8a206fcc3a6b054345fd86af71d24`; offline gate **37 PASS / 0 FAIL**,
`tests passed 1073 failed 0` (1072 plus the new test), step set identical to the initial gate **[O]**.

## 3. On the die

Tag `20261205-111704-714114`. The GR readback in `pci-check-cuda-20261205-111704-714114.log` reports
`gr418880=00000001` **[T]**.

This `1` is deliberate, and it is not the earlier accidental one: the value the 2026-12-04
correction removed came from the newer-chip literal, whereas this one is the mirror of this die's own
`0x100c80 = 0x208001` under 64 KiB page tables. See *02-semaphore-stall-anatomy.md* §6 and §6.1.

The same run is the first in which the floorsweep registers agree with stock:

| register | stock | ours before | ours now |
|---|---|---|---|
| `gr503018` | `1` | `0` | **`1`** |
| `gr500910` | `40040005` | `40010001` | **`40040005`** |
| `gr500914` | `00000105` | `00000301` | **`00000105`** |
| `gr500918` | `0019999a` | `00800000` | **`0019999a`** |
| `gr418980` | `00043210` | `77777770` | **`00043210`** |
| `gr41bfd4` | `0019999a` | `00800000` | **`0019999a`** |
| `gr418880` | `0` | `0` | **`1`** — deliberate: the mirror of this die's 64 KiB hub |

Still divergent and untouched by either change: `gr40013c` (stock `003901f3`, ours `0`), `gr400124`
(stock `2`, ours `0`), `gr409b00` (stock `801ff04f`, ours `801fb341`), `gr2640` (stock `10053005`,
ours `10003000`) **[T]**.

## 4. Verdict — a second closed negative

Every stall observable is identical to the baseline and to the floorsweep runs: unit0
`put` / `get` / `fetch` = `0xa` / `0x9` / `0xa` at all six phases; semaphore `ff70 = 1` / `fff0 = 0`
at all six; `command_ok = 1`, `command = 0107`, `flush = 00048800` at all six; readback 0/64 with
every word `00000000`; teardown `4d430013 fffffff0`; `NV_RS_VFIO_RMMOD_FAIL`; 39 × `0x56`. The
floorsweep notes `4d560001`–`4d560005` are unchanged at `1` / `5` / `1` / `0x19999a` / `9`. Runner
verdict: `the trial did not pass: runner=1 validation=1 comparison=0 restoration=0 identity=0`
**[T]**.

Six GR register divergences were eliminated and the floorsweep state now agrees with stock exactly —
and the stall did not move. That sharpens the narrowing in *12-gm107-floorsweep-block.md* §7 rather
than changing it: the stall is downstream of GR partitioning **and** of the graphics MMU control
mirror.

No host anomaly in the run: no AER increase, no Xid, no oops, taint unchanged, and the die's
`TOTAL_ERR_COR` / `TOTAL_ERR_NONFATAL` / `TOTAL_ERR_FATAL` all `0` **[O]**.

The fix was still worth making on its own terms: the GPC MMU no longer contradicts the hub and the
page tables.

## 5. Where the code lives

| commit | subject |
|---|---|
| `30799aa16d8942aee866e104c28ec17042888f32` | Write the computed 0x418880 mirror instead of a literal 0 |

One file, `src/nvidia/src/fifo/gm107.rs`. `rmapi_engine.rs` and `gr_init.rs` were hashed and are
byte-identical to the previous build, and the committed blob was verified equal to the build-tree
source that produced the gated module **[O]**.

---

## Provenance

Derived from the crew's mirror-fix implementation and trial report of **2026-12-05**, and from the
register-divergence history it corrects (*02-semaphore-stall-anatomy.md* §6 and §6.1). Hardware
observation referenced: `20261205-111704-714114`. The register sequence and the placement of the
read derive from the identified stock GM107 MMIO buffer, trace lines 304071–304072.
