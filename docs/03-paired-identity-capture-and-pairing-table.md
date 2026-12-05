# The paired identity capture and the pairing table

**Summary.** A paired stock-vs-standalone capture was designed and executed to record per-channel
identity — CHID, USERD, instance page, RAMFC and raw runlist words — for the channels whose graphics
completion releases are missing. The capture **did not achieve its intended purpose**: two defects in
the crew's own instrumentation left the standalone half without the identity records and without the
client-mapping enumeration. The instrumentation was subsequently corrected offline, and a later
authorized re-run on **2026-12-05 did exercise it — the instrumentation worked** (§10). The partial
pairing table the 2026-12-04 capture did produce is recorded here in full, together with the defects
and their root causes.

---

## Evidence-class legend

**[T]** observed on real hardware, or in the proprietary 580.178.04 driver's own execution ·
**[O]** observed in a log, run artifact or machine-generated report (not a live register read made by
the analysis) · **[A]** static analysis of the NVDriver/NVMax Rust and C source tree ·
**[D]** decompiled proprietary driver code (NVIDIA 580.178.04) · **[E]** external or emulated
knowledge applied by inference (e.g. Nouveau source, method-class headers) · **[S]** reading of the
capture and analysis tooling itself (samplers, summarizers, extraction scripts) · **[I]** analyst
inference, not established by any of the above.

---

## 1. Why the capture was needed

The semaphore stall analysis narrowed the fault to a boundary between "pushbuffer executed" and "host
semaphore write reaches the client VA". The missing link was the **identity** of the channel instance
the graphics pushbuffers' releases were issued against.

That link was **untestable from the existing captures**, because no sampler in any prior run had
recorded the fields it needs **[T]**:

| capture | sampler | fields recorded |
|---|---|---|
| stock/standalone queue pair | `queue-sample.c` | `command`, `flush`, per-unit `channel`/`put`/`get`/`fetch`/`channel_end` |
| method capture | `method.c` | the above + 15 fixed PBDMA offsets (`r18`…`r44`) |
| report-mode pair (the MMU trials) | the report-mode sampler | the above + 24 `gr*` registers + `SEM` + `PB` dump |

**None captures USERD, instance page, RAMFC, or runlist words.** An archived reference repository
entry offered as a cross-check holds only a README, the queue sampler source, a standalone words file
and the two client logs (283 lines in total); it does not close the gap **[T]**. The open "runlist
identity" explanation was therefore **untested and currently untestable** without a new capture **[A]**.
## 2. Design: the read-path constraint that shaped everything

The four new field groups **do not share one read path**, and three are not safely readable from the
client-side sampler at all **[A]**:

| field group | client sampler | driver-side | stock precedent |
|---|---|---|---|
| CHID / PBDMA / PUT / GET / FETCH | yes — BAR0 registers | — | yes, all prior trials |
| `gr*` set, `SEM`, `PB` dump | yes — existing in the report-mode sampler | — | yes |
| USERD **address** | only via instance words | yes — `fifo.rs:222 userd_words()` | yes — `correlate.py`, `stock-instance.json` |
| USERD **contents** (GP_PUT / GP_GET) | yes — client 1 MiB BAR1 mapping | yes | yes — trace `MAP` event, `length == 0x100000`, start `0xe0000000000 + userd_va` |
| instance page contents | **no** — not client-mapped | yes — the driver constructs it | stock only via the mmiotrace BAR3→BAR1 window |
| RAMFC image | **no** — not client-mapped | yes — `RamfcServices`, `initialize_gm107_ramfc` | stock only via mmiotrace |
| raw runlist words | **no** — not client-mapped | yes — `fifo.rs:245 single_channel_runlist()` → 8 words | stock only via `check_runlist_submits.py` on the trace |

**The blocker is concrete.** The instance block, the RAMFC and the runlist buffer live in VRAM at
addresses such as `0x1fb393000` — far outside the client's 1 MiB BAR1 USERD window. Reaching them from
the sampler would require either **[A]**: a host BAR3/BAR1 aperture access, the exact class of
CPU-to-aperture access that is restricted on this host after a December 2026 incident; or programming
a new BAR1 instance remap (the `0xfd001704` bind / PDB / small-PDE sequence that `correlate.py`
reconstructs), which is a hardware register operation. Neither is acceptable to improvise for a
one-shot authorized capture, and the capture's own instructions were explicit: *keep the read set
bounded, note any read lacking stock precedent, and stop rather than improvise around a gate* **[A]**.
## 3. The asymmetric design

The safe path is asymmetric, and **the asymmetry is a property of the problem, not a shortcut**
**[A]**:

| side | mechanism | property |
|---|---|---|
| standalone | **driver-side emission** through `nv_rs_bringup_note` (`src/nvidia/kernel/rmapi_engine.rs:3450`) — per channel: CHID, the runlist words, the USERD words, the instance address, a RAMFC image digest | the runlist encoder is pure software, so the records are **exact by construction**; the emission is a `dev_info` print only (`kernel-open/nvidia/gpu_owner.c:477-480`) and **adds no MMIO and no aperture access** **[A]** |
| stock | **trace reconstruction** — `correlate.py` → `stock-instance.json` (instance words, USERD pointer, slab base); `check_runlist_submits.py` → `stock-runlist-submits.json` (runlist id, channels, groups) | exact for its own run, but derived by a **different mechanism** |
| sampler | extended **only for USERD contents**, read through the client's already-mapped 1 MiB BAR1 window; the existing `gr*` / `SEM` / `PB` fields are unchanged | the bounded read set is preserved and no new aperture is opened |

Driver-side emission exists only for the standalone; stock has no equivalent. So for the instance
page, the RAMFC and the runlist, the pairing is **driver-constructed words (standalone) vs
trace-reconstructed words (stock)**. Both are exact for their own run, but they are **different
observation mechanisms**, and the pairing table must say so rather than hide it **[A]**. The stock
half also needs a different trace policy: the flush-stage stock command filters the mmiotrace buffer
down to the `0x100c10` / `0x2a04` writes plus the phase markers, discarding exactly what the identity
check needs — the BAR3→BAR1 instance window writes and the runlist register writes — so the identity
stock command retains the **full** buffer as `identity-stock-<tag>.trace` **[A]**.

Two runlist write paths exist, and both were instrumented, because instrumenting only one would have
silently missed the other's entries — and the aperture disagreement between the two paths is exactly
the kind of thing the identity check exists to surface **[A]**. `fifo_memory::configure()` uses a
`SystemCoherent` instance aperture; `rmapi_engine::runlist_begin()` uses **`Video`** and hardcodes
runqueue `0` and timeslice `3` / `0x80`. Two further implementation findings are worth recording
**[A]**: `fifo_memory.rs` does not retain a device handle (`FifoMemory::prepare(lease, pci, bits)`
uses `pci` only for `lease.matches_pci(pci)` and then drops it, so the emission site must retain it
as `usize` to keep the struct's auto-traits unchanged in kernel Rust), and instrumentation cannot be
moved to the caller, because `native_channel.rs:156-171` passes `userd_address: 0` with the comment
*"replaced with real owned mapping by configure"* — the caller genuinely does not know the final USERD
address, so recomputing the runlist words outside `configure()` would diverge from what is written.

**A build-hygiene note with lasting value:** the cargo workspace does not compile the kernel crate.
`cargo clippy --workspace` returned `Finished in 0.12s` against a freshly patched file — it never
touched it. The kernel crate builds through `make modules` → `make -C src/nvidia all` → `rustc
--target=x86_64-unknown-none --crate-name nv_rs_kernel kernel/lib.rs`. **A green clippy is not
evidence the kernel module compiles**; `make modules` is the authoritative check **[A]**. The offline
gate passed 37 steps with 0 failures, `GATE_RC=0`, and 1069 workspace tests passing **[O]**.

## 4. Execution

Exactly one stock run and one standalone run were performed under a single authorization, with no
retries **[O]**:

| half | tag | verdict | restoration |
|---|---|---|---|
| stock | `20261204-210114-4076924` | `the trial passed`, `STOCK_RUN_RC=0`, 60 consecutive clean quiet samples, 36 °C pre-flight temperature | verified |
| standalone | `20261204-210411-4079333` | `the trial did not pass: runner=1 validation=1 comparison=0 restoration=0` — the CUDA 64-word readback assertion, the same 0/64 as every prior standalone trial | verified |

Restoration was re-verified read-only after both runs: kernel taint `12289`, `0000:44:00.0` bound to
`nvidia`, device `0x13bd`, IOMMU group containing only that BDF, the dashboard unit and the
`p40-llama` service active, the health endpoint answering `{"status":"ok"}`, the board image back to
`ff510f8c…`, and the fatal AER `CmpltTO` counter still **2** **[O]**.

### 4.1 What each half actually captured

**Standalone [O]:** 12 channels — **CHID 0–7 on runlist 0, CHID 8–11 on runlist 4** (`0x4d51_0001`
tags; 384 records = 32 polls × 12 channels). Per-channel **USERD pointer `0x1fb393000 + CHID×0x200`**
(slab base `0x1fb393000`, 512-byte slots, `Aperture::Video`, `channel.rs:1695`); per-channel **ring
`0x200000000 + CHID×0x20000`**, 1024 entries (`0x4c` = `0x000a0002`) for all 12; **USERD contents**
`(GP_GET@0x88, GP_PUT@0x8c)` for all 12 channels × 32 polls via PRAMIN, plus a BAR1 cross-check for
CHIDs 0 and 8 in polls 1–6. **PBDMA units, identical at all six phases:** unit 0 `CHANNEL = 0x2000`
(CHID 0) `put/get/fetch = a/9/a`; unit 1 `CHANNEL = 0x2008` (CHID 8) `3/2/3`; unit 0 `r3c = 0x0258ff70`,
`r40 = 0x41`; unit 1 `r3c = 0x0258fff0`, `r40 = 0x7`. CCSR enable readbacks (`0x4d45`) for all 12
channels; 22 BAR1 reads on poll 1; 12 queue-sample registers × 32 polls (`0x4d53`). **Sampler: 6
`STOCK`, 6 `SEM` (`ff70 = 1`, `fff0 = 0` at every phase), 144 `PB`. No `MAP`/`MAPW`.**

**Stock [O]:** trace 847,747 lines — `W = 716,640`, `R = 131,054`, `MAP = 11`, `UNMAP = 11`, `MARK = 6`.
**16 channel instance pages** reconstructed from the BAR3 window `0xe0010000000`: CHIDs 0, 1, 3, 4,
8–19 — each with USERD pointer, ring base + log2(entries), CHID at `0xe8`, and a sha256 of the
`0x000..0x20f` image. **USERD slab: VRAM base `0x1ff1a0000`**, slot = base + CHID×512 (all 16
consistent). **BAR1 USERD window: device offset `0xfee0000`, 1 MiB** — proven by the snoop write
`0x1000fee0` (trace line 418352) and the single 1 MiB BAR1 `MAP` at `0xe000fee0000` (line 418351).
Five 512-byte sub-windows at slab offsets `0x000/0x200/0x400/0x600/0x800`; **18 client `GP_PUT`
writes** (offset `0x8c`, values 1→`0x12`) in the window at slab offset 0 — i.e. CHID 0's USERD.
**BAR1 bind `0xfd001704` = `0x801fffe0` / `0x001fffe0`**; PDB `0x1ff6a0000`; VA limit `0x0fffffff`;
128 invalidate select/trigger pairs. **PBDMA units, identical at all six phases:** unit 0
`CHANNEL = 0x2008` (CHID 8) advancing `0x33 → 0x38`; unit 1 `CHANNEL = 0x2010` (CHID 16) `0x58 → 0x5a`;
unit 0 `r3c = 0x0258ff70`, `r40 = 0x57`; unit 1 `r3c = 0`, `r40 = 0`. **Sampler: 6 `STOCK`, 6 `SEM`
(`ff70` `0x58 → 0x5a`, `fff0` `0x33 → 0x38`), 143 `PB`, 114 `MAP`, 24 `MAPW`.**

The stock client's mapping set at `after_context` — the part no previous capture recorded — spans
`200000000`–`200180000` (GP FIFO ring region), `200180000`–`202580000` (pushbuffer region), then six
1 MiB or smaller mappings, of which **four are exactly 1 MiB** at `202580000`, `202680000`,
`202780000` and `202ba0000`, plus many 4 KiB mappings **[O]**. The `MAPW` prefixes distinguish them:
`202580000` (the semaphore region, whose offsets `0xff70`/`0xfff0` are the measured words) and
`202ba0000` read zero, while the other two carry structured words **[O]**.

## 5. The pairing table, as recorded

| pairing key | stock 580.178.04 | standalone nvidia_rs | verdict |
|---|---|---|---|
| channels captured | 16 instance pages: CHID 0, 1, 3, 4, 8–19 | 12 channels: CHID 0–11 | different sets |
| PBDMA unit0 channel | **CHID 8** (`0x40120` = `0x2008`) | **CHID 0** (`0x2000`) | role-paired, CHID −8 |
| PBDMA unit1 channel | **CHID 16** (`0x2010`) | **CHID 8** (`0x2008`) | role-paired, CHID −8 |
| unit0 ring VA | `0x200000000` (CHID 8) | `0x200000000` (CHID 0) | **identical** |
| unit1 ring VA | `0x200100000` (CHID 16) | `0x200100000` (CHID 8) | **identical** |
| ring entries (unit channels) | 1024 (`0x4c` = `0x000a0002`) | 1024 (`0x4c` = `0x000a0002`) | **identical** |
| ring slot → CHID | slot *n* ↔ CHID 8+*n* | slot *n* ↔ CHID *n* | **differs by 8** |
| USERD slot rule | slab + CHID×512 | slab + CHID×512 | **identical** |
| USERD slab (VRAM) | `0x1ff1a0000` | `0x1fb393000` | different allocation |
| USERD aperture + encoding | Video; `fifo::userd_words` | Video; same function | **identical** |
| instance `0x08/0x0c` | USERD pointer | USERD pointer | **identical semantics** |
| instance `0x48/0x4c` | ring base + log2(entries) | same | **identical** |
| instance `0xe8` | CHID | not captured | asymmetric |
| instance `0x0` / `0x10` / `0x14` | `0x24` / `0x0000face` / `0x14` | not captured | asymmetric |
| RAMFC image | full `0x000..0x20f`, sha256 per channel | 4 readback words only | asymmetric |
| USERD contents | client `MAPW` 16-word prefixes (4 × 1 MiB) + 18 client `GP_PUT` writes | `(GP_GET, GP_PUT)` per channel × 32 polls | asymmetric |
| TSG id | not extracted | not captured | — |
| **raw runlist words** | not extracted | not captured | **not comparable** |
| SEM `ff70` / `fff0` | `0x58 → 0x5a` / `0x33 → 0x38` | `1` / `0` at every phase | releases absent |
| PCI command | `0507` | `0107` | differs |

**Read the "asymmetric" rows as what they are.** They are not gaps in the table; they are the
observation-mechanism asymmetry stated explicitly: for those rows the stock value came from trace
reconstruction and the standalone value from the driver's own encoder or notes. The two are exact for
their own run and are **not** derived by the same mechanism, so a difference in such a row is not
automatically a driver divergence.

**The table cannot contain two things at all.** Raw runlist words — the primary comparison goal — are
unavailable for *either* half (standalone: no emission and no MMIO trace; stock: not extracted, and the
archived extraction tooling does not extract them either). The RAMFC image is available in full only for
stock; the standalone has four readback words, and its TSG ids and instance-page addresses were never
emitted **[O]**.

## 6. The capture did not achieve its purpose — two defects in the crew's own instrumentation

**This is the headline result of the capture, and it is stated here plainly rather than buried.** The
standalone half contains **no identity records and no client-mapping enumeration**: the two things the
capture was built to deliver — per-channel USERD address plus RAMFC plus raw runlist words from the
driver's own encoder, and the client mapping / USERD-contents dump — **are absent**. **Both absences
are defects in the crew's own work, not hardware behaviour** **[T]**.

### 6.1 Defect A — the identity sampler was never loaded in the standalone half

**Evidence [O]:** the standalone client log contains 6 `STOCK`, 6 `SEM`, 144 `PB` — and **0 `MAP`,
0 `MAPW`**. The report log agrees. The stock half, using the same sampler source, has 114 `MAP` and
24 `MAPW`.

**Root cause [A]:** the trial runner still passed the *previous* trial's guest command:

```
--cmd "export GPU_BDF GPU_COUNT; /bin/sh /repo/launch-report/standalone.sh $tag"
```

Three substitutions had been applied to the runner — the `sampler=` assignment, the existence guard,
and the `command_sha=` assignment — but **the guest command on line 316 was never repointed**. The
guest therefore ran the previous script, which preloads the queue sampler with no `mappings_dump`
capability. The identity guest script differs from the previous one in exactly two functional lines
(the `test -f` guard and the `LD_PRELOAD` sampler path); the client invocation, timeout, strace
filter, observer, binary, cubin and seed are identical, so **workload comparability is unaffected**
**[O]**.

**Why it looked green [S]:** the runner uses the sampler variable only for an existence test, a
sha256 and the closing echo, so the run *reported* a sampler digest while the guest never preloaded
it. **A host-side sha check is not evidence of what the guest loaded** — the same class of error as a
module digest check performed on the host side.
### 6.2 Defect B — the driver-side identity emission never fired

**Evidence [O]:** an unrestricted structural scan of all **2282** `bringup note` lines finds **0**
records of the 18-note `fifo_memory` shape and **0** of the 20-note UVM shape, and **0** notes
anywhere satisfy the self-check "field `0x00` with value == CHID decoded from the code".
`nv_rs_bringup_note` prints unconditionally with no `printk` drop markers in the log, so **the absence
is real, not a logging artefact**.

**Three contributing causes, all in the crew's own instrumentation [A]:**

| # | cause | detail |
|---|---|---|
| 1 | **`FifoMemory::configure()` is not on this workload's path.** | It is the only caller of the emission helper, and it is called only from `native_channel.rs:157`. The 12 channels in this run are created through the RM/legacy engine path (`channel.rs` + `rmapi_engine.rs`). |
| 2 | **The UVM block instruments a newer-chip-only path.** | The instrumented block loops over `self.uvm_rl_entries[rl]`, and the **only** code that populates that list is `uvm_submit_ce_runlist()` (`rmapi_engine.rs:1447-1460`) — documented as *"Submits a GV100 CE runlist containing all active UVM channels"*. On this GM107 workload it never runs, so the list stays empty and the loop body never executes. The RM path `submit_runlist()` (`channel.rs:2218+`) builds its entries itself via `image::runlist_header(...)` / `image::runlist_entry(...)`, calling `runlist_group` / `runlist_channel` directly. |
| 3 | **The chosen note prefixes collide with pre-existing emitters.** | `rmapi_engine.rs:781` already emits `0x4d50_0010 + 4*unit + i`, and `:801-826` emits `0x4d51_0001…0007`. Every `0x4d50` / `0x4d51` note in the log belongs to those emitters: 6 bursts of 6 notes gated by `gm107_queue_samples <= 6`, and 384 channel records (32 polls × 12 channels) plus 22 `0x6f0x` BAR1 reads. The prefix census covered `0x4d52` but not `0x4d50` / `0x4d51`. |

### 6.3 Corrections to the record

Three claims carried during the capture were wrong and are withdrawn **[A]**:

| withdrawn claim | correction |
|---|---|
| "1866 identity notes" were emitted | the figure was the count of notes whose code begins `0x4d5x` (36 + 1176 + 48 + 416 + 1 + 189). **None of them are identity records.** |
| the 12 `0x4d52` readback records are instance block addresses | they are not: `channel.rs:1973-1974` writes the instance words `0x08`/`0x0c` from `physical.userd_words`, so `0x4d52_0008` / `0x4d52_000c` are the **USERD pointer**, and `0x4d52_0048` / `0x4d52_004c` are the **GPFIFO ring base + log2(entries)**. This matches `correlate.py`, which reads `0x08`/`0x0c` as `userd_pointer`, `0x48`/`0x4c` as the ring, and `0xe8` as the CHID. |
| the runlist encoder under test is the one that was instrumented and cross-checked | the evidence points to the RM path, whose entries are built by `image::runlist_header` / `image::runlist_entry` in `submit_runlist()`. `nv_rs_core::fifo::single_channel_runlist` — the function that was instrumented, and the one the Nouveau cross-check covered — documents itself as the **GV100 RAMRL layout** and is not on that path. The "do not change the runlist encoder" premise therefore refers to a different function than the one in the capture path. |

## 7. Findings from the partial table

| # | finding | evidence |
|---|---|---|
| 1 | **The channels pair by PBDMA unit and ring VA, and the standalone CHIDs are stock − 8.** Stock unit 0 = CHID 8, standalone unit 0 = CHID 0, both ring `0x200000000`; stock unit 1 = CHID 16, standalone unit 1 = CHID 8, both ring `0x200100000`. The ring VAs and the 1024-entry encoding match exactly for the paired channels. *Assumption:* the PBDMA channel register's low 12 bits are the CHID — cross-validated on the standalone side (unit 0 `GP_BASE` `0xe0000` / `0x160000` / `0x100000` match instance word `0x48` of CHIDs 7 / 11 / 8) but **not** on the stock side **[I]**. | **[T]** **[I]** |
| 2 | **The sampler's 12-slot ring scan compared different channels above slot 0.** Stock ring slot *n* belongs to CHID 8+*n*; the standalone's belongs to CHID *n*. Slot 0 — the unit 0 channel in both halves — aligned, so the earlier "first seven pushbuffers match stock" comparison was between the correct logical channels; **slots 1–11 were not**. | **[T]** |
| 3 | **USERD structure is identical in form.** Both use slab + CHID×512, 512-byte slots, Video aperture, and the same `userd_words` encoding. Only the VRAM slab base differs (stock `0x1ff1a0000`, standalone `0x1fb393000`). | **[T]** |
| 4 | **The standalone `GP_GET` never advances.** For all 12 channels `GP_GET` stays at `1` (CHIDs 7 and 11 read `0` once) while `GP_PUT` climbs to `0x39` (CHID 0) and `0x5a` (CHID 8). Stock's PBDMA put/get/fetch advance together and the semaphore words track them. | **[T]** |
| 5 | **New divergence: the standalone's own PRAMIN-vs-BAR1 cross-check disagrees on `GP_GET`.** For CHID 0, PRAMIN `get` = `1` at every poll while BAR1 `get` = `1, 2, 5, 8, 9, 9` — matching the PBDMA unit 0 `get` register (`9`). For CHID 8, PRAMIN `get` = `1` while BAR1 `get` = `1, 1, 1, 2, 2, 2`, matching unit 1 `get` (`2`). `GP_PUT` agrees in all 12 compared reads. Per the earlier trial's record that cross-check previously agreed (BAR1 `GP_GET` = `0` ×12), so this is a change — **though the earlier figure has not been re-derived from its own artifacts**. Candidate explanations, **not distinguishable from this capture**: the PRAMIN read path does not observe the GPU's `GP_GET` writes (ordering / flush), or `channel_slot()`'s PRAMIN slot and the BAR1 aperture do not resolve to the same VRAM page. | **[T]** **[I]** |
| 6 | **The semaphore anatomy is unchanged and now attached to channels.** Standalone unit 0 `r3c = 0x0258ff70` is the *same* target address as stock unit 0, with `r40 = 0x41` (stock `0x57`); standalone unit 1 waits on `r3c = 0x0258fff0`, `r40 = 0x7`, where stock unit 1 has `r3c = 0`, `r40 = 0`. Standalone `fff0` is 0 at every phase. | **[T]** |
| 7 | **Stock's client `GP_PUT` writes target CHID 0's USERD while stock's PBDMA units run CHIDs 8 and 16.** Recorded as an observation; **not explained by this capture**. | **[T]** |
| 8 | **The stock USERD slab question is resolved on the device side, inferred on the client side.** The BAR1 window is proven at device offset `0xfee0000`. Among the client's four 1-MiB mappings, idx 2 at VA `0x202580000` is the one whose offsets `0xff70`/`0xfff0` are the task's SEM addresses and which returned live advancing values; the trace contains only one 1 MiB BAR1 `MAP`, so the other three are **inferred** to be non-BAR mappings. That inference is not proven. | **[T]** **[I]** |
| 9 | **The graphics register divergences at `after_context` and `after_launch`** were re-measured and are unchanged: `gr40013c` `003901f3`/0, `gr400124` 2/0, `gr503018` 1/0, `gr409b00` `801ff04f`/`801fb341`, `gr2640` `10053005`/`10003000`, `gr500910` `40040005`/`40010001`, `gr500914` `00000105`/`00000301`, `gr500918` `0019999a`/`00800000`, `gr418980` `00043210`/`77777770`, `gr41bfd4` `0019999a`/`00800000`. `gr418880` is now 0 on both. The 2026-12-05 mirror build (`30799aa`) later brought six of these to stock's values and set `gr418880` to `1` deliberately — see *02-semaphore-stall-anatomy.md* §6.2. | **[T]** |

## 8. The instrumentation was corrected — and no re-run was performed

The decision taken after the capture was to **fix the instrumentation in code and not run hardware**.

### 8.1 What was reverted, and which path the RM actually drives

Both defective files were restored from their pre-identity backups. Before reverting, a diff against
those backups showed **only** the identity instrumentation — the `nv_rs_bringup_note` extern, the
`pci: usize` field and the emission helper in one file, and one 27-line block inside the other file's
`uvm_rl_entries` loop. After the revert the emission helpers appear **0** times in the tree **[A]**.

`LiveEnginePool` (`rmapi_engine.rs:5042`) is a pure delegator — every `Engine` method forwards to
`self.by_gpu_mut(gpu)?.<method>(gpu, …)`. Instrumenting `LiveEngine` therefore covers both
kernel-crate implementations, so **no path can route around the notes** **[A]**. `instance_begin` /
`instance_end` are called in three **sequential, non-nested** pairs (`channel.rs:1892`, `:1945`,
`:1965` — `Phase::Directory`, `Phase::Ramfc`, `Phase::Userd`), so one digest frame is the whole state;
a begin inside a begin is recorded as such rather than silently discarding the outer digest **[A]**.

**The corrected targets are known to have executed on GM107.** The previous run's log carries
`0x4d51_0001..0007` notes, and the CHID/runlist tag those notes use comes from
`gm107_sample_channels`, which is populated **only** in `runlist_channel`'s GM107 branch
(`rmapi_engine.rs:3662`). `runlist_channel` therefore ran. `runlist_group` is called by the same
`submit_runlist()` sequence and is **inferred**, not proven **[A]** **[I]**.

### 8.2 Note prefix and records emitted

Prefix `0x4d57`; `code = 0x4d57_0000 | kind << 8 | field`. Verified **absent** as a note code across
`src/**`, `kernel-open/**`, `*.py` and `*.sh`. The only `0x4d56`-family hit in the tree is the
resource-manager class id `0x4d560a`, which is never a note code; `0x4d57`, `0x4d58` and `0x4d59`
appear nowhere. The pre-existing emitters' arithmetic cannot reach it — `0x4d52_0000 + offset` tops
out at `0x4d52_0fff` and `0x4d45_0000 + channel` at `0x4d45_0fff` **[A]**.

| kind | code | fields |
|---|---|---|
| marker | `0x4d57_0000` | build marker `0x1d0e0001`; first-call census |
| instance | `0x4d57_0100` | seq; alloc/begin/end; instance address lo/hi; aperture; phase; FNV-1a digest of programmed (offset, value); word count; zeroed bytes; depth |
| runlist begin | `0x4d57_0200` | seq; runlist id; buffer base lo/hi; buffer index; `uvm_rl_entries` count |
| runlist group | `0x4d57_0300` | seq; runlist; TSG id; write position before; generic 4-word header; outcome; counts after |
| runlist channel | `0x4d57_0400` | seq; runlist; `entry[2] & 0xfff`; `entry[0] & 0x0fff`; write position before; generic 4-word entry; outcome; counts after |
| runlist submit | `0x4d57_0500` | seq; runlist; buffer base lo/hi; `RUNLIST_BASE_REG`; `RUNLIST_SUBMIT_REG`; entries; outcome |
| userd | `0x4d57_0600` | channel id (`0xffffffff` for `userd_clear`); VRAM address lo/hi; aperture lo/hi; source; bytes |
| raw runlist word | `0x4d57_0700` | offset in the runlist buffer; the word that reached PRAMIN; runlist; entries counter |
| bind | `0x4d57_0800` | seq; channel (CHID); CCSR word |

The raw-word record comes from a new `runlist_word()` helper, now the single writer for runlist-buffer
content on **every** architecture mode (GM107 2-word, Maxwell/Pascal 8-byte, generic 16-byte). The raw
words are therefore recorded **at the PRAMIN write** rather than re-derived from the encoder's inputs
— which is what the pairing table above could not contain for either half **[A]**. Budgets: 256 raw
words, 64 USERD records. `runlist_group` and `runlist_channel` became wrappers around `*_inner`
functions so the record is emitted on **every** path, including the two GM107 paths that write nothing
**[A]**.

### 8.3 Runner and assertions

- The trial runner now runs the identity guest script. It previously ran the previous trial's script,
  which was Defect A **[A]**.
- The identity sampler gained a constructor that prints its own loaded path from `/proc/self/maps`:
  `IDENTITY_SAMPLER path=… build=identity-2026-12-05`. **It touches no BAR, register, aperture or device
  node** **[A]**.
- **Guest side:** announces `IDENTITY_TRIAL_STANDALONE tag=…`; **exits 6** unless the client log
  contains `IDENTITY_SAMPLER path=/repo/identity-trial/identity-sample.so`; records whether the driver
  marker is present in the guest ring. The ring check is deliberately **not** fatal: the previous run's
  ~2282 notes are roughly 260 KB, close to the default 256 KiB ring, so a ring-based check could fail a
  good run — **the host check against the captured serial log is the authority**. Both checks use pure
  shell `case` matching, so they do not depend on any applet being present in the guest **[A]**.
- **Host side:** a new `identity_rc` block requires the guest-command marker, the sampler path, the
  driver build marker `bringup note 4d570000 1d0e0001`, and at least one note of each of the eight
  record kinds; it prints each condition as present or MISSING and participates in the final verdict,
  after restoration **[A]**.
### 8.4 Offline validation

No lease and no GPU run. The gate's `live` step loads the module with an empty `pci_target=`, so it
binds no GPU and does no DMA; the `guest` and `guest_iommu` steps run QEMU's virtual `edu` device, not
NVIDIA hardware. **Neither is a hardware run** **[A]**.

`make modules` (the authoritative check — `cargo clippy` and `fmt` do not cover the kernel crate)
returned rc 0; `tools/check_kernel_module.py` reported `passed: true` on all ten checks; the largest
conservative stack frame is 1000 B against the 1024 B limit and is owned by
`nv_rs_kernel::acr_bringup::compose` (pre-existing), while the largest identity frame is
`runlist_group` at 136 B, so the instrumentation did not consume the margin. The sampler rebuilt with
`gcc -O2 -shared -fPIC` (rc 0) and its banner was verified by an `RTLD_NOW` load. The full gate
`tools/validate_all.sh` → `identity-gate.log` returned `GATE_RC=0` with **37 PASS / 0 FAIL** and a
step set **identical** to the baseline gate log; 1069 workspace tests passed and 0 failed. The module
digest is `b84db9a6240e0044f3d9e53cdeb7b051492fe5793a680e7471a1a82fdae0b017` (was `3faad28e…`) and the
sampler digest `c572a27ad80c61400599bf05a7a45d297bf10eb0c969dc9635ccd93a0be0cf0e` (was `5eb17fb5…`).
Machine state re-verified read-only after the gate: taint `12289`, M10 on `nvidia`, board image
original `ff510f8c…`, AER `CmpltTO` 2, the standalone module not loaded **[O]**.

### 8.5 No re-run at the time of writing — and why

> **Superseded by §10.** The re-run described below as blocked **did subsequently run**, on
> 2026-12-05, and the corrected instrumentation worked. This subsection is kept as the record of
> the state at the time the corrections were made.

**No hardware run was performed or attempted after the instrumentation was corrected.** Whether the
records appear, and with what values, is **unverified** **[T]**.

A re-run was subsequently authorized with the same guardrails as before — offline gate first, single
die, lease discipline, no retries, restore-and-verify — and **it was blocked before any GPU work was
started**, for two reasons on the host **[T]**. First, the host's pre-flight safety check fails: the
project rule requires that no `nv_open_q` or `nvidia` thread be in uninterruptible sleep before any
action touching a GPU or the original driver, and this host reports three `nv_open_q` threads and one
`nvidia-smi`. The evidence that this is transient driver work rather than a wedge signature is that
there are 10 `nv_open_q` threads (one per GPU), a different subset in `D` at each of eight two-second
samples with two samples entirely clean, `nvidia-smi` PIDs churning with none older than 1–2 s, opens
completing normally, and taint `12289` with `12289 & 128 = 0` so no oops bit; the cause is the
dashboard's own continuous `nvidia-smi` telemetry across 10 GPUs, which the runner pauses before its
60-sample quiet interval — so the literal check fails whenever the dashboard is polling, even with a
healthy driver. Second, the project's host hardening is not applied on this machine: the required
`kernel.panic_on_oops = 1`, `kernel.panic = 30`, `ipmi_watchdog` (loaded and system-managed), a
10-minute `RuntimeWatchdogUSec` and a running BMC watchdog are all absent or disabled, so an oops
would not restart the machine and a hung PID 1 would not be reset by the BMC; that hardening belongs
to a different host in the fleet and is not in force here.

A second correction from the same review: the `http://127.0.0.1:8090/health` endpoint is the
`p40-llama` service's `llama-server` endpoint, **not** the dashboard's — the dashboard unit has no HTTP
endpoint. Both services are still checked separately, so no check is lost; the label was wrong **[A]**.

Left deliberately in place: the trial's `guest-release-started` marker, because **clearing it is a
deliberate act** for a future authorized run; the generated `qualified.sh`, which is a copy of the
**old** runner and still carries the defective guest command but is regenerated by the staging script
and so is not reachable through the documented entry point; and the PRAMIN-vs-BAR1 `GP_GET`
disagreement (finding 5 above), which this work does not touch **[A]**.

## 9. Standing status of the identity question

**Not answered.** The paired capture was designed to make the runlist-identity question testable, and
it did not deliver that. It did deliver a **partial** pairing table (channels pair by **PBDMA unit and
ring VA**, standalone CHIDs offset by −8, identical USERD slot rules and instance-page semantics), a
**confirmed** observation that the standalone's `GP_GET` never advances while `GP_PUT` climbs, a
**new, unexplained** divergence in the standalone's own PRAMIN and BAR1 views of `GP_GET`, and a
**repaired** instrumentation that has since been exercised successfully (§10). The raw
runlist words remain the missing comparison, and the channel identity the graphics pushbuffers'
releases were issued against remains unidentified.

---

## 10. The 2026-12-05 re-run — the instrumentation worked

The authorized re-run was performed on 2026-12-05 under the original guardrails — single die
`0000:44:00.0`, lease discipline, **no retries**, dashboard paused by the runner and restored by its
trap **[T]**.

| | stock half | standalone half |
|---|---|---|
| tag | `20261205-093139-590419` | `20261205-093426-592658` |
| driver | stock `nvidia` | `nvidia_rs`, module `b84db9a6…` |
| `guest_run_rc` | 0 | **1** |
| `rmmod_ok` | true (`clean_unload` true) | **false** (`NV_RS_VFIO_RMMOD_FAIL`) |
| CUDA readback | **64/64**, exact | **0/64**, every word `00000000` |
| teardown note `4d430013` | n/a (not our module) | `fffffff0` (= −16, `EBUSY`) |
| identity conditions | — | **all twelve present**, `identity_rc=0` |

**The corrected instrumentation did what it was built to do.** All twelve identity conditions were
present in the standalone half: the trial's guest command (`IDENTITY_TRIAL_STANDALONE`), the sampler
preload path (`/repo/identity-trial/identity-sample.so`), the driver build marker
(`bringup note 4d570000 1d0e0001`), and all eight record kinds — `4d570100` instance, `4d570200`
runlist begin, `4d570300` runlist group, `4d570400` runlist channel, `4d570500` runlist submit,
`4d570600` userd, `4d570700` raw runlist word, `4d570800` bind **[T]**. Defects A and B of §6 are
therefore closed as fixed.

The driver still fails, and the failure is now sharper. Every CUDA call returned success —
`cuInit`, `cuCtxCreate`, `cuModuleLoad`, `cuLaunchKernel`, `cuCtxSynchronize`, `cuMemcpyDtoH` all
`status=0` — and the kernel was genuinely submitted **[T]**:

```
STOCK phase=before_launch command_ok=1 command=0107 flush=00048800
unit0 channel=00002000 put=0000000a get=00000009 fetch=0000000a
```

That register triple is identical at all six phases: **GR fetched the command and never retired it**
(`put=0xa`, `get=0x9`, `fetch=0xa`), one command outstanding from before launch until after download.
The semaphore never signals either — `SEM … ff70=00000001 fff0=00000000` at all six phases **[T]**.

Two further observations from the same capture:

- **`cuCtxSynchronize` returned 0 while the command was still unretired and the semaphore still
  unsignalled.** The synchronisation path reports success without the work having completed **[T]**.
- **The teardown refusal is correct behaviour, not a fault.** The engine had an unretired command, so
  it was not idle; `deactivate()` returned `EBUSY`, `NV_RS_VFIO_RMMOD_FAIL` followed, and
  `guest_run_rc` became 1 **[T]**.

This run is therefore a usable capture of a failing driver, and it moves the 0/64 symptom's **stage**
from "no kernel launched" to "kernel launched, never retired". See
`docs/02-semaphore-stall-anatomy.md` §9 and `docs/12-gm107-floorsweep-block.md`.

**Artifacts are not in this repository.** The run records for both tags live in the build tree on the
test host; `evidence/README.md` lists the tags and their outcomes.

---

## Provenance

Derived from three internal analyses:

- **Paired identity capture** — design and feasibility, read-path analysis, execution, the pairing
  table, the two instrumentation defects and their root causes, and the corrections to the record:
  internal **§4I**, in particular **§4I.0j** (including its "Pairing table" and "What each half
  actually captured" subsections), **§4I.2**, **§4I.3**, **§4I.4**, and **§4I.0k**.
- **Graphics MMU control correction** — the finding that the identity check was untestable from
  existing captures, and the per-capture sampler/field inventory that motivated it: internal **§4H.7**,
  with **§4H.4b** for the semaphore context the capture was designed to close.
- **Driver-side identity-emission review** — the real M10 runlist writer, the note-code prefix census,
  and the record-reading guidance for a standalone run that already used the instrumented module:
  internal **§18**.

Supporting capture brief and decision records: the authorized paired-capture task definition, the
catch-up brief that framed the capture against the stall anatomy, and the decision to fix the
instrumentation in code with no hardware run. Hardware observations referenced: stock
`20261204-210114-4076924`; standalone `20261204-210411-4079333`; the MMU trial
`20261204-160955-3793070`; the stock reference run `20261204-140210-3651745`.

Underlying work dates: **2026-12-04** (design, execution and defect analysis); **2026-12-05**
(instrumentation correction, offline validation, and the blocked re-run attempt).

Evidence-class legend: **[T]** observed on real hardware or in the proprietary driver's execution ·
**[O]** observed in a log, run artifact or generated report · **[A]** static analysis of driver source ·
**[D]** decompiled proprietary code · **[E]** external or emulated knowledge · **[S]** reading of the
capture and analysis tooling · **[I]** analyst inference, not established by the above.
