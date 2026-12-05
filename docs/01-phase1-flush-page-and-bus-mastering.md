# Phase 1: the flush page and bus mastering

**Summary.** The standalone driver never programmed the PCI flush page (`0x100c10`) and never enabled
PCI bus mastering, while the proprietary 580.178.04 driver did both. A paired stock-vs-standalone
observation confirmed the divergence on real hardware: the unpatched build held `0x100c10` at `0` and
`PCI_COMMAND` at `0x0103` (bus master clear) at all six sampler checkpoints, against stock's `0x48800`
and `0x0507`. A patch that programs the flush page and enables bus mastering moved the PBDMA `GP_GET`
counter for the first time. This document records what that observation establishes, and — just as
importantly — what it does not.

---

## Evidence-class legend

These markers are used throughout the NVMax findings documents and are carried through from the
underlying analyses:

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

## 1. The symptom this work addresses

The standalone driver boots the card, accepts a context, and submits work, but the compute workload's
64-word readback assertion fails **0/64** on every standalone trial, against **64/64** for stock
580.178.04 on the same hardware, same client binary, same SM50 cubin and same seed (8675309) **[T]**.

Underneath that, the PBDMA fetch counters never moved: on all 12 sampled channels the USERD `GP_GET`
stayed at `0` across every good sample of the early standalone trials **[T]**. The driver was
requesting work and the GPU was not consuming it.

## 2. The two candidate causes

Two register-level conditions govern whether a GPU can fetch from system memory over PCIe:

| condition | register | what it gates |
|---|---|---|
| PCI bus mastering | `PCI_COMMAND` bit 2 | every GPU→sysmem request |
| sysmem flush page | `0x100c10` (`NV_PFB_FBHUB_PCIE_FLUSH_SYSMEM_ADDR`) | sysmem flushes and memory barriers (`FB_FLUSH` / `MEMOP`) |

The two are not equally fatal **[I]**: bus mastering off blocks *every* GPU→sysmem request, including
the GMMU walk of the sysmem page-table root and the GPFIFO entry read itself; a missing flush page
blocks only flushes and membars, so a plain GPFIFO read would still complete and `GP_GET` would
advance. That asymmetry is why the two conditions were separated into distinct single-variable
decision rows before any trial was designed **[A]**.

## 3. The stock positive control

Stock run `20261204-140210-3651745` is the reference the standalone is measured against **[O]**:

- **`0x100c10` was written `0x48800` four times during init** — at guest timestamps 7.798724,
  8.645390, 8.654827 and 8.655006 s, before any client phase — and a fifth time at 12.025790 s
  during teardown **[T]**.
- The register read `0x00048800` at all six sampler checkpoints (`after_context`, `before_launch`,
  `after_launch`, `before_sync`, `after_sync`, `after_download`) **[O]**.
- The value is a page address shifted right by 8: `0x48800 << 8` = **`0x4880000`** **[A]**, matching
  the register encoding `FLUSH_ADDRESS_REGISTER = 0x10_0c10` / `FLUSH_ADDRESS_SHIFT = 8` in the
  upstream tree **[A]**.
- **`PCI_COMMAND` was `0x0507`** at all six phases — bus mastering set, memory decode on **[O]**.
- `0x2a04` (framebuffer timeout) was written `0xbfffffff` once, at 8.841300 s **[T]**.
- The mmiotrace buffer retained **846852 / 846852 entries** with no loss **[O]**.
- The workload completed: 64/64 verified words, `elapsed_ms` 18030.9, clean unload, no AER **[O]**.
- The PBDMA counters advanced across the phases: unit 0 `GP_GET` `0x33 → 0x37 → 0x38`, unit 1
  `0x58 → 0x59 → 0x5a` **[O]**. (The summariser labels each unit by the low 12 bits of its PBDMA
  status register, so these are the stock run's own channels 5 and 16 **[S]**.)

### 3.1 An address coincidence that means nothing

Stock's flush page `0x4880000` is numerically identical to the guest-physical page the standalone
build obtained from its *first* `dma_alloc_coherent` and used as its **sysmem page-table root**
(`root=0x4880000`) **[T]**.

This is the same guest allocator handing back the same page in two different runs. It is not a shared
object, and it is a standing warning that **address equality across the two drivers carries no
information** **[I]**. Any comparison that relies on the page address matching is invalid.

## 4. The unpatched standalone build

At base commit `148a29c`, four code paths write `0x100c10`, and **none of them runs on the M10 trial**
**[A]**:

| writer | lifetime | reachable on the M10 trial? |
|---|---|---|
| `bar1_bringup.rs:452-480,645` (own 32-bit DMA page) | saves, programs, then **restores** the found value and frees the page | **No** — `bringup_bar1 = N` on this trial |
| `acr_bringup.rs:1031-1055,1883` via `acr_inputs::flush_buffer` (`acr_inputs.rs:137-170`) | programs, then **restores** the found value at unload | **No** — the legacy GM107 path (`adapter_start.rs:2080-2260`) never calls `acr_bringup::run`; its ACR call sites are the GV100 `AdapterStart` levels |
| `pmu_bringup.rs:2711-2716` (`on_hshub_update`, only if the register reads 0) | runtime | **No** — GV100 PMU HSHUB path |
| VBIOS / board script (`gm107_board::run`) | — | cannot know a guest DMA address; stock writes the page itself from the resource manager |

Bus mastering was no better **[A]**:

- C side: `pci_set_master` appears only in the PM-resume paths (`pci_driver.c:493`, `:606`).
  `pci_clear_master` runs at the last lease release (`pci_adapter.c:77`). Probe and
  `pci_enable_device_mem` do not set it.
- Rust side, through `nv_rs_pci_bus_master` (`pci_adapter.c:360`): `devinit_bringup.rs:414` enables it
  without restoring, but runs only from `AdapterStart::run_pre_init`
  (`adapter_start.rs:1123-1131`) — the GV100 path. `bar1_bringup.rs:479/643` and
  `acr_bringup.rs:1892/1988/1998` enable it and then restore it off; neither runs.
- Nothing on the M10 path reads it either: the board-stage note (`note_m10_bus_stage`,
  `adapter_start.rs:1727`) records `0x1100`/`0x9084`, not `PCI_COMMAND`, and `uvm_node.c:325-331`
  reads `PCI_COMMAND` only to assert that mastering is **off** at stop.

**Result [A]:** across activation, context creation and launch, no M10-reachable code allocates or
programs a flush page and no M10-reachable code enables bus mastering.

This corrects an earlier reading of the tree. "Bus mastering is enabled persistently only by
devinit" is true, but that devinit is GV100-only — so **on the M10 nothing enables it at all**.

## 5. The paired observation

The prior standalone trials could not answer this because the register was not sampled: the trial at
`148a29c` predates the sample list that reads `0x100c10`, so its value was unobserved **[T]**.

A dedicated paired diagnostic was built to close that gap. The design was deliberately observation-only
— no driver rebuild, no register writes:

- **Identical sampler on both sides.** The stock observer (`sample.c`, byte-identical source reused on
  the standalone side) hooks exactly the stock set — `after_context`, `before/after_launch`,
  `before/after_sync`, `after_download` — and reads BAR0 `0x100c10` plus, per PBDMA unit,
  `0x3080` / `0x40014` / `0x3080` and `0x3084` / `0x42014` / `0x3084` **[S]**. It has no constructor,
  so it performs no pre-`cuInit` reads, and no signal handlers.
- **Bus mastering is taken from `PCI_COMMAND` bit 2**, read from the guest's **config space only**
  (sysfs `config` offset 4) at every sampler phase, plus config snapshots before and after the
  client **[S]**. No BAR access is involved in that measurement.
- **Same workload on both sides**: the same native-hello-words binary, SM50 cubin, seed 8675309, the
  same observer, the same strace filter, and the same client invocation apart from the preloaded
  sampler **[O]**.
- **The guest limit was raised from 45 s to 150 s** to match the stock run and give a slow-but-working
  client room **[O]**.

The sampler reads BAR0 and config space through the guest's sysfs entry for the passthrough device
(`0000:01:00.0` inside the guest, hard-coded in the sampler source), while the device under test on
the host is `0000:44:00.0`; the paired runner adds a BDF check because of that split **[S]** **[I]**.

### 5.1 What the unpatched run measured

Standalone trial `20261204-143707-3684677`, against the same stock reference **[O]**:

| phase | `PCI_COMMAND` | `0x100c10` | PBDMA unit 0 `GP_GET` | PBDMA unit 1 `GP_GET` |
|---|---|---|---|---|
| after_context | `0103` | `00000000` | `0x0` | `0x0` |
| before_launch | `0103` | `00000000` | `0x0` | `0x0` |
| after_launch | `0103` | `00000000` | `0x0` | `0x0` |
| before_sync | `0103` | `00000000` | `0x0` | `0x0` |
| after_sync | `0103` | `00000000` | `0x0` | `0x0` |
| after_download | `0103` | `00000000` | `0x0` | `0x0` |

Config snapshots outside the client agree: `before_client` and `after_client` both read `0x0103`
**[O]**. Stock reads `0x0507` at all six phases with `0x100c10` stable at `0x00048800` **[O]**.

The two divergent conditions were therefore real and simultaneously present, and the run **does not
isolate which of the two is causal** — both were changed together in the following trial.

Note also what `0x0103` decodes to: I/O space and memory decode on, **bus master clear** **[A]**.
Memory decode being on is why the BAR0 reads returned plausible device values rather than all-ones
**[O]**.

## 6. The patch

Patch commit `6a91ef8` adds a runtime-owned flush page and a bus-mastering enable to the legacy GM107
activation path **[A]**:

- `nv_rs_m10_flush_start` / `nv_rs_m10_flush_stop` in `kernel-open/nvidia/pci_adapter.c` (+90 lines),
  declared in `pci_adapter.h` (+2 lines).
- Called from `LegacyParkRuntime::activate` / `deactivate` in `src/nvidia/kernel/adapter_start.rs`
  (+11 / −1 lines).

The flush page is allocated at runtime activation and held until deactivation, mirroring stock's
init-time write but with a lifetime that spans the whole channel workload **[A]**.

### 6.1 Observed effect

Standalone trial `20261204-150414-3716382` **[O]**:

| phase | `PCI_COMMAND` | `0x100c10` | PBDMA unit 0 `GP_GET` | PBDMA unit 1 `GP_GET` |
|---|---|---|---|---|
| after_context | `0107` | `00048800` | `0x1` | `0x2` |
| before_launch | `0107` | `00048800` | `0x1` | `0x2` |
| after_launch | `0107` | `00048800` | `0x1` | `0x2` |
| before_sync | `0107` | `00048800` | `0x1` | `0x2` |
| after_sync | `0107` | `00048800` | `0x1` | `0x2` |
| after_download | `0107` | `00048800` | `0x1` | `0x2` |

- The `before_client` config snapshot still read `0x0103`; `after_client` read `0x0107` **[O]** — the
  bus-master enable happens at activation, before the client runs.
- **`GP_GET` moved for the first time**: from `0` to `1` (unit 0) and `2` (unit 1), and it stayed
  there for the rest of the run **[O]**. The 37-step offline validation gate passed before the
  hardware run, including 1069 workspace tests **[O]**.
- The workload still returned **0/64**: every word read back zero **[O]**. `cuLaunchKernel`,
  `cuCtxSynchronize`, `cuMemcpyDtoH_v2`, `cuMemFree`, `cuModuleUnload` and `cuCtxDestroy` all returned
  success **[O]**.
- The private teardown gate returned −16: the guest refused module removal while the DMA page was
  retained **[O]**.
- `PCI_COMMAND` is `0x0107` against stock's `0x0507`. The remaining difference is **bit 10
  (`0x0400`)** **[O]** — a second interrupt-disable bit that the standalone does not set. Its
  significance is not established.

**The fetch path is now live. The completion path is not.** The stall moved downstream from
"the GPU never fetched" to "the GPU fetched but the completion never came back" — see
*02-semaphore-stall-anatomy.md*.

### 6.2 Which of the two changes was causal?

**Not established.** The patch changed both variables in one step, so the trial attributes the
`GP_GET` movement to the pair, not to either member **[O]**.

The source-level reasoning suggests bus mastering is the more likely member: a missing flush page
alone blocks flushes and membars, while a plain GPFIFO read would still complete and `GP_GET` would
advance **[I]**. That is inference from the register semantics, not a measurement. A clean attribution
would need a bus-mastering-only trial with `0x100c10` left at zero.

Upstream coverage, below, is consistent with this reading but does not settle it.

### 6.3 The flush page's ownership is still unproven

The summariser deliberately keeps the register **value** separate from the page's **ownership and
lifetime** **[S]**:

- `value`: `zero` (no flush page programmed at any phase), `nonzero` (gives `page_addresses = value << 8`
  and `stable_across_phases`), or `unread`.
- `evidence` (supporting, not proving): the value is present at `process_start`, before the client's
  first call; a matching write appears in the guest mmiotrace — which proves **who programmed the
  register, not who allocated the page**.
- `ownership`: `allocation-recorded` only if a flush-page allocation record matches the address and
  the value is stable; otherwise `unproven` with `lifetime: unknown`.

For the patched standalone run the recorded verdict is **`ownership: unproven`, `lifetime: unknown`**,
with the reasons: no register-write record for the standalone side, and no flush-page allocation
record in the logs **[O]**. The decision rule applied was explicit — *bus master set, flush register
nonzero but ownership unproven: neither hypothesis is excluded until the page's owner is established* —
and the value is **never** read as "flush OK" **[O]**.

Stock is in the same position: its five writes prove the stock driver programmed `0x48800`, but no
allocation or free record exists for the page, so stock's ownership is also `unproven` **[O]**.

## 7. How this compares with upstream NVDriver

Upstream `nvdriver/nvdriver` was cloned read-only and diffed against the local base. Upstream HEAD was
`1f97fe0223e00ac799d1bdb15ba14b07860d3c34`; the merge-base with the local base `148a29c` was
`f002da37b2975830c6b7dabfac14ca219a631558`, and `148a29c..1f97fe02` spans **1021 commits** **[A]**.
Because the local tree is a fork that has not merged upstream for 1021 commits, a raw tree diff cannot
attribute a change to either side, so every "upstream changed this" claim was checked against the
merge-base **[A]**.

> **Path correction.** The brief that framed this work cited `src/nvidia/kernel/pci_adapter.c`; that
> path **does not exist upstream** — the C file is `kernel-open/nvidia/pci_adapter.c` — and the
> `FLUSH_SYSMEM` hits in `src/nvidia/kernel/dma.rs` are **not** the `0x100c10` programmer **[A]**. The
> findings below are cited from the tree, not from the brief.

### 7.1 Q1 — is `0x100c10` programmed persistently for a runtime channel workload, and does it cover GM107?

**No, not on GM107.** Upstream has five distinct `0x100c10` programmers. Four are scoped to a bring-up
level and restored, or gated to a non-GM107 chip; the fifth is genuinely persistent but lives on the
GA10x/GSP path **[A]**:

| programmer | what upstream does | GM107 reachability |
|---|---|---|
| ACR bring-up | `acr_bringup.rs:2064-2068` calls `setup_flush_page`; the implementation at `:1766-1790` reads the current value, allocates `FLUSH_BYTES`, writes `bus_addr >> FLUSH_ADDRESS_SHIFT` and saves the previous value. `cleanup()` at `:1905-1951` **restores** it (`:1908-1913`) and **releases** the page (`:1943-1951`). "Through runtime" in the comment means *through the ACR level's own runtime portion*. | **No.** `acr_bringup::run` is called only from `adapter_start.rs:854` and `pmu_bringup.rs:1666`, both on the non-legacy first-open path. GM107 dispatches at `adapter_start.rs:2882` to `boot_maxwell_pascal_pre_gsp`, which never calls `acr_bringup`. |
| Pascal flush page | `adapter_start.rs:1903-1944` `boot_maxwell_pascal_pre_gsp` opens with the gate at `:1910`: `if !runtime \|\| level == 0 \|\| profile.id != ChipId::Gp100 { return boot_maxwell_pascal_pre_gsp_inner(...) }`. GM107's `profile.id` is a Maxwell `ChipId`, so GM107 skips the block entirely. Even on GP100 the page is programmed at `:2179-2184` and **retired** at `:2208-2232` (writes `0`, verifies). | **No.** |
| PMU HSHUB update | `pmu_bringup.rs:2992-3027` writes `(mapping.address >> 8)` to `0x0010_0c10` **only if** `read32(0x0010_0c10) == 0` (`:3021-3026`). Opportunistic rather than persistent. | **No.** Reached from the non-legacy path (`adapter_start.rs:825`, `:854`). |
| BAR1 | `bar1_bringup.rs` reads the current value at `:468`, programs the register at `:479`, enables bus mastering at `:503`, and **restores both** on every exit path — `:494`, `:504` and `:669` write `saved_flush` back, and `:667-668` disables mastering if it was not already on. | **No.** |
| GA10x / GSP | `ga10x_gsp.rs:485-487` holds `sysmem_flush: DmaBuf`, documented as a persistent 4 KiB coherent DMA page programmed before GSP launch. Allocated and programmed in `program_sysmem_flush` (`:2423-2439`), called during GSP boot (`:2623`), cleared only at teardown (`:3196-3198`). This **is** a genuine session-lifetime page. | **No.** GM107 is not a GSP-RM part. The comment at `:2419-2420` notes that the original `kmemsysProgramSysmemFlushBuffer_GM107` uses `0x100c10` alone. |

**The decisive check [A]:** grepping the whole GM107 inner function `adapter_start.rs:2247-2875` for
`100c10|100_0c10|FLUSH_ADDRESS|pmu_bringup|bar1_bringup|devinit_bringup` returns **only the two
bus-master lines** at `:2258` and `:2260`. On GM107, upstream programs `0x100c10` **nowhere** in this
path.

The upstream encoding constants confirm the local patch's encoding is right: `acr_inputs.rs:31`
`FLUSH_ADDRESS_REGISTER = 0x10_0c10`, `:32` `FLUSH_ADDRESS_SHIFT = 8`, `:35` `FLUSH_BYTES = 0x1000`
**[A]**.

**Consequence [I]:** the NVMax flush page is a genuinely new capability relative to upstream — it is
allocated at runtime activation and held until deactivation, which no upstream path does on GM107.
A merge from upstream should not be expected to supply it.

### 7.2 Q2 — where is bus mastering enabled, and does it apply to the standalone GM107 path?

**Yes, with one scope limit: upstream enables it in the GM107 legacy *first-open bring-up*** — the
same function the local base routes GM107 to, and the local base has **no** bus-master call in
`adapter_start.rs` at all **[A]**.

- The helper is `kernel-open/nvidia/pci_adapter.c:372-381` `nv_rs_pci_bus_master(p, enable)` →
  `pci_set_master` / `pci_clear_master` **[A]**.
- The GM107 cold path enables it as its first act: `adapter_start.rs:2247`
  `boot_maxwell_pascal_pre_gsp_inner`, at `:2256-2263`, `let _ = nv_rs_pci_bus_master(pci, true);` —
  **before** the `level == 0` gate at `:2264` **[A]**. GM107 reaches this because the GP100-only
  wrapper returns directly into the inner function (`:1910-1911`).
- **Neither tree sets bus mastering in the initial probe.** `kernel-open/nvidia/pci_driver.c` calls
  `pci_set_master` only on recovery paths — upstream `:210` (PM resume), `:330` (runtime resume),
  `:392` (AER slot reset), with `pci_clear_master` at `:369`, `:382`; local base `:493` (PM resume),
  `:606` (runtime resume). `pci_adapter.c:70` (upstream) / `:77` (base) `pci_clear_master` is in
  `nv_rs_pci_release`, i.e. last-lease teardown **[A]**. This is consistent with the observed cold
  unpatched build sitting at `PCI_COMMAND = 0x0103` at all six checkpoints **[T]**.
- **Inference [I]:** because upstream enables bus mastering at bring-up entry and nothing in
  `adapter_start.rs:2247-2875` disables it afterwards, an upstream-based GM107 runtime should hold
  bus mastering on during a channel workload — which is what the NVMax patch achieves from the
  runtime side instead. Two caveats: the return value is discarded (`let _ =`), so a failure is
  silent; and this is inference from the absence of a disable in that range, not a hardware
  observation.

**Practical consequence [I]:** adopting upstream's `adapter_start.rs` would supersede the
bus-mastering half of the local patch, but **not** the flush-page half.

### 7.3 What was not established

- **No hardware and no decompilation** supported the upstream diff. Every upstream/base claim is a
  static-source fact; every behavioural claim is inference **[A]** **[I]**.
- **Whether upstream's GM107 runtime actually holds bus mastering** is inference from the absence of a
  disable in a source range, not an observation **[I]**.
- **Whether the T620 standalone build enters through some other entry point** was not audited — in
  particular whether its runtime activation (`LegacyParkRuntime::activate`, where the local patch
  hooks) can run without a fresh first-open bring-up in the same module lifetime. If it can, the
  upstream conclusion above needs re-checking **[A]**.
- **1021 commits** separate the trees. Only the areas named above plus `legacy_hal.rs`,
  `acr_bringup.rs`, `pmu_bringup.rs`, `bar1_bringup.rs`, `devinit_bringup.rs`, `ga10x_gsp.rs`,
  `fifo/init.rs`, `fifo/gm107.rs` and the `fifo_bringup::run` / `service_all_interrupts` call sites
  were examined. Anything outside those is unreviewed **[A]**.

## 8. Status summary

**Established [T]/[O]:**

1. The unpatched standalone build left `0x100c10` at `0` and `PCI_COMMAND` at `0x0103` (bus master
   clear) at all six checkpoints; stock held `0x48800` and `0x0507`.
2. Stock writes the flush page `0x48800` five times (four at init, one at teardown), encoding the page
   address `0x4880000` as `value << 8`.
3. No M10-reachable code in the base tree allocates a flush page or enables bus mastering.
4. A patch that does both moved PBDMA `GP_GET` from `0` to `1` / `2` for the first time
   (trial `20261204-150414-3716382`). The workload still returned 0/64.
5. Upstream enables bus mastering in the GM107 legacy bring-up but programs `0x100c10` nowhere on the
   GM107 path; its only persistent flush page is on the GA10x/GSP path.

**Not established:**

1. **Which of the two changes was causal.** Both moved in one step; bus mastering is the more likely
   member on register-semantics grounds, but that is inference.
2. **Who owns the flush page.** `ownership: unproven`, `lifetime: unknown` on the standalone side —
   and equally on stock.
3. **Whether the remaining `PCI_COMMAND` difference (bit 10, `0x0400`) matters.** Not examined.
4. **The completion-side stall.** Fixing fetch did not fix the workload; the remaining fault is
   documented separately in *02-semaphore-stall-anatomy.md*.

---

## Provenance

Derived from two internal analyses and one hardware-observation pair:

- **Phase 1 causation analysis** (stock-vs-standalone flush page and bus mastering), internal **§13**,
  **§14** and **§15** — the register-level source audit of the base tree, the design of the paired
  observation-only diagnostic, and its revision-2 review.
- **Upstream-diff analysis** against `nvdriver/nvdriver` HEAD `1f97fe02`, internal **§4G**, in
  particular sub-sections **Q1** (§4G.3) and **Q2** (§4G.4), plus §4G.6.5 and §4G.7.
- **Hardware observations**: stock reference run `20261204-140210-3651745`; unpatched paired standalone
  run `20261204-143707-3684677`; patched standalone run `20261204-150414-3716382`.

Underlying work dates: **2026-12-04** (causation analysis, both standalone trials, stock reference);
**2026-12-04 → 2026-12-05** (upstream diff).

Evidence-class legend: **[T]** observed on real hardware or in the proprietary driver's execution ·
**[O]** observed in a log, run artifact or generated report · **[A]** static analysis of driver source ·
**[D]** decompiled proprietary code · **[E]** external or emulated knowledge · **[S]** reading of the
capture and analysis tooling · **[I]** analyst inference, not established by the above.
