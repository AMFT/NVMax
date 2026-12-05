# The graphics completion-semaphore stall

**Summary.** With the fetch path fixed, the remaining failure is a completion stall: the graphics
channel executes its pushbuffers but the completion releases it issues never reach the client
semaphore page. Direct measurement shows the releases are **absent**, not misplaced — the graphics
completion word is `0` at every phase, while the copy channel sits waiting for release 7. This
document traces the semaphore-write path, analyses the `gr400124` / `gr503018` divergence against the
stock GM107 buffer, and states plainly what remains unexplained.

---

## Evidence-class legend

| marker | meaning |
|---|---|
| **[T]** | a value or behaviour observed directly on real hardware, or observed in the proprietary 580.178.04 driver's own execution |
| **[O]** | a value read out of a captured log, run artifact, or machine-generated report — not a live register read performed by the analysis |
| **[A]** | static analysis of the NVDriver/NVMax Rust and C source tree |
| **[D]** | decompiled proprietary driver code (NVIDIA 580.178.04) |
| **[E]** | external or emulated knowledge applied by inference (e.g. Nouveau source, method-class headers) |
| **[S]** | reading of the capture and analysis tooling itself (samplers, summarizers, extraction scripts) |
| **[I]** | analyst inference — not established by any of the above |

---

## 1. Where the investigation stands

The fault has been narrowed to a single boundary. The sequence of single-variable trials, each
isolating one change, is the backbone of the analysis:

| trial | change | outcome |
|---|---|---|
| `20261204-150414-3716382` | flush page programmed, bus mastering enabled | PBDMA `GP_GET` moves from `0` to `1` / `2` for the first time; still 0/64 |
| graphics FIFO correction | `0x400500` corrected to stock | graphics channel `GP_GET` moves `1 → 9`; the first seven graphics pushbuffers match stock byte for byte; still 0/64 |
| `20261204-155605-3773638` | three graphics framebuffer partition registers corrected to stock | no movement; still 0/64 |
| `20261204-160955-3793070` | graphics MMU control `0x418880` corrected to stock | no movement; still 0/64 |

The 64-word readback assertion fails 0/64 in every one of them, and stock on the same host with the
same client, cubin and seed passes 64/64 **[T]**.

## 2. What is observed

### 2.1 The semaphore words, measured directly

The report-mode sampler maps the client semaphore region at `sem = 0x202580000` and prints two words:
`ff70` (`0x20258ff70`) and `fff0` (`0x20258fff0`) **[S]**. All three runs produced six `SEM` lines,
so the region **is** mapped in the standalone client and these are real readings, not a skipped probe
**[T]**.

| phase | stock `ff70` | stock `fff0` | standalone `ff70` | standalone `fff0` |
|---|---|---|---|---|
| after_context | `00000058` | `00000033` | `00000001` | `00000000` |
| before_launch | `00000059` | `00000037` | `00000001` | `00000000` |
| after_launch | `00000059` | `00000038` | `00000001` | `00000000` |
| before_sync | `00000059` | `00000038` | `00000001` | `00000000` |
| after_sync | `00000059` | `00000038` | `00000001` | `00000000` |
| after_download | `0000005a` | `00000038` | `00000001` | `00000000` |

**[T]** throughout. The standalone column is identical before and after the graphics MMU correction —
the correction moved neither word.

Two regularities fall straight out of the stock column:

- **`0x20258fff0` tracks the *graphics* channel** in stock: `0x33 → 0x38`, exactly its
  put/get/fetch progression.
- **`0x20258ff70` tracks the *copy* channel**: `0x58 → 0x5a`.

In the standalone, **`fff0` is `0` at every phase**. The graphics completion releases 1 through 7 were
never written to that address at all **[T]**.

### 2.2 The waiter

The copy channel's PBDMA registers read `r3c = 0x0258fff0`, `r40 = 0x00000007` **[T]** — it is
polling for a release at the graphics completion address with a threshold of 7. That release is not
merely invisible to the CPU; it is absent.

### 2.3 The pushbuffers *were* consumed

Standalone graphics `put/get/fetch = a/9/a` **[T]**. The PBDMA consumed the pushbuffers — `GET 9`, and
the first seven match stock byte for byte — yet the release writes those pushbuffers issue never
land.

**So the fault is between "pushbuffer executed" and "host semaphore write reaches the client VA"** —
not in pushbuffer submission, and not in the graphics MMU control register **[T]**.

## 3. The semaphore-write path

### 3.1 Who issues the release, and to what address

Releases 1–7 to `0x2_0258_fff0` are issued by the **graphics channel's compute-class method
`SET_REPORT_SEMAPHORE_A..D` (`0x1b00..0x1b0c`) on subchannel 1 of the graphics channel (ring 0)**
**[T]**:

- `A = 0x2`, `B = 0x0258fff0`, `C = payload`, `D = 0`.
- One release ends each of segments 0–6, with payloads 1–7.
- `D = 0` decodes as RELEASE, four-word (payload + timestamp), flush not disabled **[E]**.
- The doorbell (USERD `GP_PUT`) only **submits** the segments. The write itself is performed by the
  graphics engine after it executes the method **[T]**.

**This is not a host semaphore and not a doorbell** **[T]**.

Segments 0–6 of ring 0 are **byte-identical between stock and standalone**, including every `A`/`B`/`C`/`D`
word **[T]**. The method data is therefore not the problem.

### 3.2 The copy channel's releases

Ring 8 uses the copy-class `SET_SEMAPHORE_A/B` (`0x240` / `0x244`) targeting `0x2_0258_ff70`, with
payload `0x248` = 1…88, and `LAUNCH_DMA` (`0x300`) = `0x14` on 88 launches. `0x14` decodes as no data
transfer, flush, four-word semaphore release **[E]**. The run's 84 actual copies use `0x586` **[T]**.

## 4. The releases are absent, not misplaced

This is the central finding, and it rests on four separate observations.

### 4.1 The `ff70 = 1` anomaly is resolved

The standalone's `ff70` reads `1` — a nonzero constant, against stock's `0x58`. It is **copy-engine
release #1** **[T]**:

- Ring 8's first segment issues copy-engine release payload **1** to `0x2_0258_ff70`. Its next
  segment (ring 8 index 1) is a **host acquire** of `0x2_0258_ff70 ≥ 7`, decoded
  `0x10=2`, `0x14=0x258fff0`, `0x18=7`, `0x1c=0x1004` = ACQ_GEQ + acquire-switch **[E]**.
- So the copy channel wrote `1` and then blocked waiting on graphics release 7 **[T]**.
- Stock reaches `ff70 = 0x58` = 88 — all 88 releases — by `after_context` **[T]**.

The constant `1` is therefore *proof that the target page works*, not evidence of a separate fault.

### 4.2 Both words share one page

`ff70` and `fff0` are in **the same 4 KiB page** (`0x2_0258_f000`) **[T]**. One page is proven
writable; the other word on it is never written.

### 4.3 The page tables are shared and the hub path works

All 12 channel instances carry the **same page directory** (`0x200`/`0x204` readback
`0x048c0006`/`0`, notes `4d550011`/`12`, ×12 in the reference run) **[T]**.

**Conclusion [I]:** the client VA → PTE → aperture → sysmem page → bus master → flush path **works
for a hub-side writer, in the shared VA space, to this exact page**. That excludes "wrong VA"
(identical method data) and excludes "wrong aperture or mapping of the target page in the channel's
page tables" for any writer that translates through the instance page directory **[I]**.

### 4.4 The GPU's own view also lacks the release

The copy channel's pending acquire (`r3c = 0x0258fff0`, `r40 = 7`, `r44 = 0x00081004` on unit 1) reads
`fff0` from the **GPU side, through L2** **[T]**.

If graphics' release were only stuck dirty in L2 and never written back to sysmem, that acquire would
see ≥ 7 and proceed. It does not. So the release is **missing from the GPU's own view too**, not only
from the CPU's **[I]**. That argues against "written but not flushed".

### 4.5 The cross-channel shape

Extra host acquires appear in the standalone that stock's pushbuffers do not have **[T]**. Inserted
acquires depend on completion state at submit time **[I]**:

- **Ring 0**: index 7 (`ff70 ≥ 0x41`) and index 10 (`≥ 0x52`).
- **Ring 8**: seven of them — `fff0 ≥` `7`, `0xa`, `0xe`, `0x10`, `0x17`, `0x22`, `0x30`.

So "pushbuffers byte-identical to stock" holds for ring 0 segments 0–6 (and 8, 9) only **[T]**.

**Unit 0 (graphics) at the stall, at every phase:** PBDMA semaphore registers
`r38/r3c/r40/r44 = 2 / 0x0258ff70 / 0x41 / 0x00081004` **[T]**. It sits on the index-7 acquire of copy
release 65, while the copy channel waits for graphics release 7.

Release 7 is in segment 6, *before* that acquire. **So this is not an inherent deadlock: one working
graphics release would unblock both channels** **[T]**.

### 4.6 What graphics actually received

**[T]**, from the latched graphics registers:

- `0x400704 = 0x80011b0c` — subchannel 1, method `0x1b0c` = `REPORT_SEMAPHORE_D` — and `0x400708 = 0`,
  the `D` value. **Identical to stock's latched values.**
- `0x409b00 = 0x801fb341` equals **channel 0's** CCSR instance.
- `0x2640 = 0x10003000` — context valid, TSG 0, not busy.
- `0x400700 = 0` (idle) and `0x400100 = 0` (no graphics interrupt).

**Graphics was bound to the right channel, received release 7's trigger, and went idle without
reporting anything** **[T]**. Yet no release value is visible to the CPU or to the GPU-side acquire.

## 5. `gr400124` / `gr503018` against the stock GM107 buffer

Two registers stood out from the `after_context` samples as strong candidates, both zero in the
standalone where stock has a nonzero value. They were checked against the **stock GM107 buffer**, not
against a documented sequence for a different chip.

### 5.1 What stock GM107 actually does **[T]**

Stock GM107 trace line ranges (846,576 entries):

| lines | context |
|---|---|
| 304071-2 | R `0x100c80` = `0x208000`, W `0x418880` = 0 |
| 304081-98 | W `0x400080..0x400148`, including `0x40013c = 0x3901f3`, `0x400138/130/134 = 0`, **`0x400124 = 2`** (L304092). Same block sets `0x418980 = 0x77777770` (L304130), `0x41bfd4 = 0x800000` (L304215), `0x408850 = 4`, `0x408958 = 0x34` |
| 304276-80 | R `0x400700`, `0x3080`, `0x2640`, `0x409b00`, `0x200` — an idle check |
| **304281-2** | **R `0x503018` = 0, W `0x503018` = 1** — GPC0 unicast only; no other GPC, no broadcast `0x41b018`. Never written again, not cleared at unload |
| 304283-90 | `0x418980 = 0x43210`, `0x418984/988/98c = 0`, `0x500914 = 0x105`, `0x500910 = 0x40005`, `0x500918 = 0x19999a`, `0x41bfd4 = 0x19999a` — floorsweep / tile map |
| 304291-5 | `0x4188ac = 2`, `0x408850` 4→2, `0x408958` 0x34→0x32 |
| 304296-9 | `0x400500 = 0x10001`, `0x400100 = ~0`, `0x40013c = ~0`, **`0x400124 = 2`** — GR FIFO open + interrupt enables |
| 824046-52 | `0x40013c/138/118/130/11c/134 = 0`, **`0x400124 = 0`** — unload clears the interrupt group |

Both writes are **unconditional in the GM107 trace**. `0x400124 = 2` is written twice and has no
`gpu_911` condition visible here **[T]**.

The documented sequence for a different chip (idle check → floorsweep including `0x503018 |= 1` →
partition geometry → `0x400500` → `0x400100/0x40013c/0x400124`) **matches the GM107 trace line for
line** **[T]**.

### 5.2 What the standalone M10 path does **[A]**

- The GM107 GR setup is an 11-register `FifoSettings` list in `src/nvidia/src/fifo/gm107.rs`
  (`0x418880`, `0x4188ac`, `0x408850`, `0x408958`, `0x400500`, `0x12d0`, `0x26a4`, `0x26ac`,
  `0x2a04`, `0x4012c`, `0x4212c`). The corresponding sequence for a newer chip is **not reachable** on
  the M10.
- No M10-reachable code writes `0x400124`, `0x40013c`, `0x400100`, `0x503018`, `0x418980..98c`,
  `0x500910/914/918` or `0x41bfd4` — there is no literal for them in `src/` or `kernel-open/` outside
  the newer-chip sequence and its unload path.
- An earlier port copied L304291–304295 but **not the ten lines immediately before it
  (L304281–304290)** **[A]**.

### 5.3 The standalone's values are defaults, and encode 1 TPC where stock programs 5

| register | stock | standalone | reading |
|---|---|---|---|
| `0x500914` | `0x105` | `0x301` | low byte = TPC count on GPC0: **5 vs 1** **[E]** |
| `0x500910` | `0x40005` (reads `0x40040005`) | `0x40010001` | `0x40000 \| tpc_total`: **5 vs 1** |
| `0x500918`, `0x41bfd4` | `0x19999a` | `0x800000` | `ceil(2^23 / tpc_total)`: `2^23/5 = 0x19999a` exactly; `2^23/1 = 0x800000` |
| `0x418980` | `0x43210` | `0x77777770` | tile→TPC map for 5 TPCs vs the default — stock's own default list writes exactly `0x77777770` (L304130) |
| `0x503018` | `1` | `0` | default (stock reads 0 before setting it) |
| `0x400124` | `2` | `0` | `0` is both the reset state and stock's unload value |

The arithmetic check on `0x19999a` makes the TPC reading solid, even though the field names come from
Nouveau rather than vendored headers **[T]** **[E]**.

### 5.4 Ranking

- **`0x400124` alone is not recommended as a cause candidate.** It belongs to the interrupt-enable
  group: written with `0x40013c`, cleared with it at unload. The release in question has `D = 0`, which
  requests no interrupt or awaken **[E]**. Its plausible value is **diagnostic**: enabling
  `0x40013c` + `0x400124` (and a reader for `0x400100`) would let a dropped or faulted release latch
  something. That change requires the Maxwell interrupt service to exist first.
- **`0x503018` alone is not recommended either.** Its function is unknown **[I]**. Changing only it
  would leave the floorsweep block in a mixed state.
- **The recommended single variable is the whole stock floorsweep block L304281–304290** — i.e.
  `0x503018 |= 1`, the tile map, `0x500914/910/918`, and `0x41bfd4` — placed exactly where stock has it
  (after an idle check, before the partition writes and `0x400500`), with the values **computed from
  the die's TPC count** (5 here) rather than hard-coded, and restored at teardown alongside
  `FifoSettings`.
- **Why it ranks above the other open rows:** it explains four of them at once
  (`gr418980`, `gr500910/914/918`, `gr41bfd4`, `gr503018`), it is the gap the earlier port left in a
  block it otherwise ported, and a GPC running with a 1-TPC configuration on a 5-TPC part is a
  plausible way for work that needs all units to drain to never complete **[I]**.
- **Against it [I]:** the graphics engine reports idle (`0x400700 = 0`) with the release method
  trapped, which does not look like a unit waiting on missing TPCs. The mechanism cannot be named from
  offline data. **This is a ranking, not a cause.**

## 6. Divergences that remain open

From the same `after_context` samples. Note that the sampler prints the literal label `STOCK phase=`
in **both** the stock and the standalone reports — the label identifies the phase, not the driver, and
must not be read as provenance **[S]**.

| register | stock | standalone | note |
|---|---|---|---|
| `gr40013c` | `003901f3` | `00000000` | — |
| `gr400124` | `00000002` | `00000000` | `0x400124 = 2` if `GPU+0x911` (step 15) |
| `gr503018` | `00000001` | `00000000` | `0x503018 \|= 1` (step 11) |
| `gr409b00` | `801ff04f` | `801fb341` | — |
| `gr2640` | `10053005` | `10003000` | — |
| `gr500910` | `40040005` | `40010001` | — |
| `gr500914` | `00000105` | `00000301` | — |
| `gr500918` | `0019999a` | `00800000` | — |
| `gr418980` | `00043210` | `77777770` | tile map `0x418980..0x418994` (step 11) |
| `gr41bfd4` | `0019999a` | `00800000` | `0x41bfd4 = 0x33334` on the newer chip (step 11) |
| `gr418880` | `00000000` | `00000000` | matched stock in this trial (was `00000001`); the 2026-12-05 mirror build deliberately writes `1` — see §6.2 |
| `PCI_COMMAND` | `0507` | `0107` | bus-master bit |

**Caveat carried with the GM107 buffer [T]:** the documented load sequence these notes come from is
written for a **different chip generation**. GM107 applicability is established only where the stock
GM107 trace confirms it, and `0x418880` is the standing proof that values from that sequence do not
transfer automatically — the newer-chip figure `0x418880 = 1` is wrong for GM107, where stock writes
`0` (verified at stock GM107 trace line 304072).

### 6.1 The `0x418880` mirror caveat

`0x418880` is **not a constant** — it is a mirror **[A]** **[T]**:

- The newer-chip sequence writes `0x418880 = 0xf300187f & read(0x100c80)`. Stock's literal `0` is that
  mirror of stock's own `0x208000`.
- Stock's GM107 trace reads `0x100c80 = 0x00208001` and **writes `0x00208000`**, clearing bit 0, in the
  same framebuffer-init block as, and 9 lines before, the flush-page write `0x100c10 = 0x48800`
  (L120526) **[T]**. In Nouveau's GF100-family `init_page`, bit 0 selects the 64 KiB big-page size
  (0 = 128 KiB) **[E]**. Every later stock read is `0x208000` (258×) **[T]**.
- The standalone reads `0x100c80 = 0x00208001` and no standalone code writes it — reads only **[A]**.
  The client page tables are built with **64 KiB big pages**
  (`UVM_MAXWELL_BIG_PAGE_SHIFT = 16`, `rmapi_engine.rs:1087`).
- **Consequence [I]:** the standalone's hub and its page tables agree with each other on 64 KiB —
  which is why hub-side writers work — while stock is 128 KiB throughout. The `0x418880` correction
  therefore made the graphics-side MMU say 128 KiB while the hub and page tables say 64 KiB: **a mixed
  state**.
- **This does not overturn the verdict.** Releases also failed in the earlier trial, when the graphics
  side and the hub agreed. The recommended remedy was to revert `0x418880` to the computed mirror
  (which would be `1` under the current 64 KiB tables), or to move **both** `0x100c80` bit 0 and the
  page-table big-page size to 128 KiB together. The mixed state should not be kept.
- **Update (2026-12-05):** the first remedy was implemented and executed — `0x418880` is now written
  as the computed mirror (`30799aa`), the mixed state is gone, and the stall did not move. See §6.2.

**Not a divergence:** `0x4188b4` / `0x4188b8` (graphics MMU write/read pages) read
`0x01ff6600` / `0x01ff6800` in the standalone, identical to stock's writes (L304075-6). The standalone
never writes them, so the values are inherited **[T]**.

### 6.2 The mirror fix, executed — a second closed negative

The first remedy from §6.1 was implemented on 2026-12-05 as its own commit (`30799aa`, "Write the
computed 0x418880 mirror instead of a literal 0"). Only `src/nvidia/src/fifo/gm107.rs` changed: the
register is written as `0xf300187f & read(0x100c80)` instead of a literal `0`, with new constants
`GPC_MMU_CTRL_MIRROR = 0xf300_187f` and `GPC_MMU_CTRL_MIRROR_SRC = 0x100c80` **[A]**. A new test,
`gpc_mmu_ctrl_is_the_computed_mirror`, runs the mirror against both `0x208000` (stock's hub → `0`)
and `0x208001` (this die → `1`), so a pinned constant would fail one of the two **[A]**.

Before hardware: 6/6 `fifo::gm107` tests, `cargo fmt --check` and `cargo clippy --all-targets
-D warnings` clean, `make modules` rc 0 with all ten `check_kernel_module.py` checks passing, zero
GOT relocations, `largest_stack 1000`; module
`118838c05b6f88eb3ad2d4a2607eebb6d4b8a206fcc3a6b054345fd86af71d24`; offline gate **37 PASS / 0 FAIL**,
`tests passed 1073 failed 0` **[O]**.

On the die (tag `20261205-111704-714114`), `gr418880` reads `00000001` — deliberately, as the mirror
of this die's own `0x100c80 = 0x208001` under 64 KiB page tables, and not the earlier accidental `1`
that the 2026-12-04 correction removed **[T]**. The same run is the first in which the floorsweep
registers agree with stock:

| register | stock | ours before | ours now |
|---|---|---|---|
| `gr503018` | `1` | `0` | **`1`** |
| `gr500910` | `40040005` | `40010001` | **`40040005`** |
| `gr500914` | `00000105` | `00000301` | **`00000105`** |
| `gr500918` | `0019999a` | `00800000` | **`0019999a`** |
| `gr418980` | `00043210` | `77777770` | **`00043210`** |
| `gr41bfd4` | `0019999a` | `00800000` | **`0019999a`** |
| `gr418880` | `0` | `0` | **`1`** — deliberate |

Still divergent and untouched by either change: `gr40013c` (stock `003901f3`, ours `0`), `gr400124`
(stock `2`, ours `0`), `gr409b00` (stock `801ff04f`, ours `801fb341`), `gr2640` (stock `10053005`,
ours `10003000`) **[T]**.

**The stall did not move.** Every stall observable is identical to the baseline and to the floorsweep
runs: unit0 `put` / `get` / `fetch` = `0xa` / `0x9` / `0xa` at all six phases; semaphore `ff70 = 1` /
`fff0 = 0`; `command_ok = 1`, `command = 0107`, `flush = 00048800`; readback 0/64 with every word
`00000000`; teardown `4d430013 fffffff0`; `NV_RS_VFIO_RMMOD_FAIL`; 39 × `0x56` **[T]**. Six register
divergences eliminated and the floorsweep state matching stock exactly did not move it. Full write-up:
*13-gm107-gpc-mmu-mirror.md*.

## 7. The three candidate mechanisms, and what would settle them

| candidate | for | against / unknown |
|---|---|---|
| **G1. Issued, but translated through a graphics-side MMU configuration that differs from the hub's** (graphics MMU, or graphics' own MMU binding) | the hub path is proven good (§4.3), so a correct graphics write must use a different translation context or configuration to miss. §6.1 records one real graphics/hub configuration divergence. | Whether a compute-class report-semaphore write leaves through a hub unit or a graphics-side unit is **unknown** — this decides whether G1 is even possible **[I]**. |
| **G2. Issued and dropped or faulted silently** | the standalone's graphics interrupt enable `0x40013c = 0` (stock `0x003901f3`). A fault might latch nowhere the sampler looks. | a GPU MMU fault normally latches PFIFO `0x2100` bit 28. **No `0x2100` sample exists after the `0x400500` correction** — the reference notes predate graphics accepting methods **[T]**. |
| **G3. Accepted but not executed** (the release held behind a state the front end never satisfies) | — | the graphics engine is idle (`0x400700 = 0`). A release waiting in the pipeline would normally show busy **[I]**. |

**The smallest step that would separate G1 from G2/G3** is to read the PFIFO interrupt status
register `0x2100` at and after the stall, together with `0x259c` (MMU fault engine mask), the GM107
PFIFO MMU-fault info block for graphics, `0x400108` (graphics exception) and `0x404000` (front-end
exception state) — all reads. The fault-info offsets must be checked against the stock GM107 trace
before use; that has not been done **[I]**.

## 8. What remains unexplained

Stated plainly, in descending order of how much it would matter if resolved:

1. **Why the graphics engine executes the release method and reports nothing.** The trigger is
   latched (`0x400704 = 0x80011b0c`, matching stock), the engine is bound to the right channel, it goes
   idle, and no release value appears in the CPU's view *or* the GPU's own L2 view. None of G1, G2 or
   G3 has been separated by an observation.
2. **Whether the release is ever issued at all.** Every exclusion so far proves where the release
   *is not* visible. It has not been shown that the graphics engine issues the write to system memory
   rather than dropping or misrouting it. The step-1 analysis of the semaphore-write path established
   *who* issues the release and *to what address*; it did not observe the issue.
3. **Whether the graphics MMU control mirror, the framebuffer-partition registers, or the floorsweep
   block is causal.** Each was a clean, isolated, single-variable trial that had been ranked but not
   executed. **All three have now been executed, and all three are clean negatives:** the `0x418880`
   correction (2026-12-04, §6); the **floorsweep block** (2026-12-05 — it wrote the same nine
   registers with the same values stock writes, and every stall observable stayed byte-identical; see
   *12-gm107-floorsweep-block.md*); and the **`0x418880` mirror fix** (2026-12-05, §6.2).
4. **The identity of the channel instance the graphics pushbuffers' releases were issued against.**
   The available captures did not record USERD addresses, instance-page contents, RAMFC images, or raw
   runlist words, so this question was untestable from the existing artifacts. A paired identity
   capture was designed and executed for exactly this purpose; it did not achieve its intended purpose
   because of defects in the crew's own instrumentation. A later authorized re-run on **2026-12-05**
   did exercise the corrected instrumentation successfully, so the question is now testable from a
   fresh capture. See *03-paired-identity-capture-and-pairing-table.md* §10.
5. **Whether the newer-chip load sequence applies to GM107 at all.** The `0x418880` result is a
   standing warning that a value from that sequence can be simply wrong for GM107, so any port of
   `0x400124` / `0x503018` must be validated against the stock GM107 buffer rather than assumed.

## 9. Withdrawn and corrected claims

Preserved so that they are not re-derived or reintroduced:

- **The "releases are written somewhere the client cannot see them" hypothesis is falsified for
  `0x418880`.** The register was a real divergence (1 → 0), it was corrected, the readback was
  confirmed, and the stall did not move. This is a clean negative result, not an inconclusive one: the
  variable was isolated, corrected and verified, and the outcome did not change **[T]**.
- **The `0x418880` correction is not clean on the mirror point.** The verdict stands because releases
  also failed when the two sides agreed, but the correction introduced a mixed 128 KiB / 64 KiB state
  that should not be kept (§6.1) **[A]** **[T]**. **Resolved 2026-12-05:** the mirror fix (`30799aa`)
  removed the mixed state — the register now follows `0x100c80`, reads `1` on this die, and the
  stall is unchanged (§6.2).
- **A page-directory difference between stock and the standalone was withdrawn.** A ranked
  difference that compared the BAR1 translation directory against the channel's own page directory was
  withdrawn because it compared two different objects; what remains is a single open single-field
  comparison, not a difference. A second ranked difference — an early readback of the snoop base — was
  demoted because the register was programmed. **The upstream-style instance-builder discrepancy does
  not explain the channels** **[A]**.
- **The graphics interrupt-enable register `0x40013c` is zero in the standalone** (stock
  `0x003901f3`), and that is a *candidate*, not a cause: the release in question requests no
  interrupt **[E]**.

## 10. Machine state

The host was healthy throughout: kernel taint `12289` (proprietary + out-of-tree + unsigned), **no
oops/DIE bit** **[O]**. `nv_open_q` threads do appear in `D` state, but this is transient lock
contention rather than the earlier pathology: the `D`-state PID set changes on every sample, dashboard
polls complete and return new PIDs, and there is no accumulation **[O]**. A literal health check that
flags any `D` state is therefore over-sensitive; it needs to distinguish transient `D` from
permanently-stuck `D` (growing elapsed time plus monotonic accumulation) to be useful **[A]**.

---

## 10. What the 2026-12-05 runs added

Two runs on 2026-12-05 sharpen this anatomy without changing its conclusion **[T]**. Both are on the
same die, same client, same cubin and seed as every earlier run.

**The command is fetched and never retired.** In the standalone half of the paired capture
(`20261205-093426-592658`) every CUDA call returned success — `cuInit`, `cuCtxCreate`,
`cuModuleLoad`, `cuLaunchKernel`, `cuCtxSynchronize`, `cuMemcpyDtoH` all `status=0` — and the kernel
was genuinely submitted:

```
STOCK phase=before_launch command_ok=1 command=0107 flush=00048800
unit0 channel=00002000 put=0000000a get=00000009 fetch=0000000a
```

That triple is **identical at all six phases** — `after_context`, `before_launch`, `after_launch`,
`before_sync`, `after_sync`, `after_download`. `put=0xa`, `get=0x9`, `fetch=0xa`: one command is
outstanding from before the launch until after the download, and `get` never advances. The semaphore
never signals either: `ff70=00000001`, `fff0=00000000` at all six phases. The download consequently
returns the untouched output buffer — all 64 words zero. Note that `command=0107` and
`flush=00048800` are present, so the flush page and bus mastering from
*01-phase1-flush-page-and-bus-mastering.md* are in effect.

**`cuCtxSynchronize` reports success without the work having completed.** It returned 0 while the
command was still unretired and the semaphore still unsignalled. That is a finding about the
standalone driver's synchronisation path, not about the harness.

**The teardown refusal is correct behaviour.** The idle teardown emits `4d430013` as
`fffffff0` (= −16, `EBUSY`) because the engine had an unretired command and so was not idle;
`NV_RS_VFIO_RMMOD_FAIL` followed and the guest run returned 1.

**The stage of the failure has moved.** Against the 2026-12-02 evidence — `cuInit` returning 100
(`NV_ERR_NOT_SUPPORTED`), nothing ever submitted, engine idle so teardown succeeded — the driver now
submits and fetches a real launch, and the 0/64 symptom occurs one stage later: *kernel launched,
never retired*. The teardown `EBUSY` is a consequence of that progress, not a regression.

**Floorsweep is excluded.** A stock-matching GM107 floorsweep block was implemented, executed on the
die and closed negative — see *12-gm107-floorsweep-block.md*. That negative narrows the stall's
location: the command is fetched by GR (`fetch = put`) and never retired (`get` stuck at `0x9`), with
the semaphore never signalled and `cuCtxSynchronize` returning 0 regardless, which points downstream
of floorsweep — toward the retirement/semaphore path rather than GR partitioning **[I]**.

Artifacts for these runs are **not in this repository**; `evidence/README.md` lists the tags and
outcomes.

---

## Provenance

Derived from four internal analyses:

- **Graphics MMU control correction and semaphore measurement** (the `0x418880` trial, the direct
  `ff70`/`fff0` measurement, and the open-divergence table), internal **§4H**, in particular
  **§4H.3**, **§4H.4**, **§4H.4b**, **§4H.5** and **§4H.7**.
- **Semaphore-write path analysis** (who issues the release, the copy-engine `ff70 = 1` resolution,
  the shared-page-directory argument, and the G1/G2/G3 candidates), internal **§16**.
- **`gr400124` / `gr503018` against the stock GM107 buffer** (the stock trace line map, the TPC-count
  arithmetic, and the single-variable ranking), internal **§17**.
- **Driver-side identity-emission review** (the real runlist writer on the M10 path and the note-code
  prefix census), internal **§18**.

Hardware observations referenced: `20261204-150414-3716382`, `20261204-155605-3773638`,
`20261204-160955-3793070`, the stock reference run `20261204-140210-3651745`, and the identified
stock GM107 MMIO buffer (846,576 entries).

Underlying work dates: **2026-12-04**.

Evidence-class legend: **[T]** observed on real hardware or in the proprietary driver's execution ·
**[O]** observed in a log, run artifact or generated report · **[A]** static analysis of driver source ·
**[D]** decompiled proprietary code · **[E]** external or emulated knowledge · **[S]** reading of the
capture and analysis tooling · **[I]** analyst inference, not established by the above.
