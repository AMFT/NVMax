# Upstream NVDriver vs. the two Phase 1 fixes

## Summary

Upstream `nvdriver/nvdriver` covers **one** of the two Phase 1 fixes on GM107 — the bus-mastering
one — in the GM107 legacy first-open bring-up. It does **not** cover the `0x100c10` flush page for
GM107 at all: the only session-lifetime flush page upstream has lives on the GA10x/GSP path, which
Maxwell never reaches. Upstream's `service_interrupts` has no architecture guard, so the GV100
PBDMA service routine runs on Maxwell whenever an engine is active. Two further divergences bear on
the outstanding GP_GET stall, and one suspected candidate was checked and found unreachable.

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

Where a claim comes from a source tree, the tree is named in the text: `[S, upstream]` for the
upstream repository at commit `1f97fe02`, `[S, base]` for this project's base snapshot
`148a29c`.

---

## 1. Scope, provenance and method

### 1.1 The repositories

Upstream NVDriver has moved: the project that was forked from `QuixiAI/nvdriver` now lives at
**`https://github.com/nvdriver/nvdriver`**. The clone analysed here was a read-only copy of that
repository.

| Tree | Commit | Date |
|---|---|---|
| Upstream `nvdriver/nvdriver` HEAD (`master`) | `1f97fe0223e00ac799d1bdb15ba14b07860d3c34` | 2026-12-04 19:30:58 +0000 |
| This project's base snapshot | `148a29ca0dbcac386eb4499043cbc9e3383b400e` | 2026-12-04 13:11:35 -0600 |
| This project's Phase 1 patch commit | `6a91ef84fb887da4f6efc6ea0be5b555a7ff8397` | 2026-12-04 |
| Merge base of the two trees | `f002da37b2975830c6b7dabfac14ca219a631558` | — |

Neither `148a29c` nor `6a91ef8` exists upstream `[S, upstream]`. The range
`148a29c..1f97fe02` is **1021 commits**, so a raw tree diff cannot say who changed what: this
project's tree is a fork that has not merged upstream for 1021 commits `[S, upstream]`.

Every "upstream changed this" claim below was therefore checked against the **merge base**
`f002da37`, so that a fork-local addition is never misattributed to upstream.

### 1.2 Two premises in the original questions that do not match the upstream tree

Both were verified directly against the upstream checkout at `1f97fe02` `[S, upstream]`:

1. **`src/nvidia/kernel/pci_adapter.c` does not exist upstream.** The C file is
   `kernel-open/nvidia/pci_adapter.c`; there is no `src/nvidia/kernel/pci_adapter.c` at all.
2. **The `FLUSH_SYSMEM` hits in `src/nvidia/kernel/dma.rs` are not the `0x100c10` programmer.**
   See §6.5 below.

Everything below is cited from the trees themselves rather than from the premise.

### 1.3 Size of the change in the areas of interest

Lines changed between `148a29c` and `1f97fe02` `[S, upstream]`: `src/nvidia/kernel/rmapi_engine.rs`
4239, `src/nvidia/kernel/adapter_start.rs` 2285, `kernel-open/nvidia/pci_adapter.c` 531,
`kernel-open/nvidia/pci_driver.c` 413, `src/nvidia/kernel/dma.rs` 132,
`kernel-open/nvidia/dma_adapter.c` 60, `src/nvidia/src/fifo/load.rs` 24.

---

## 2. The four answers at a glance

| # | Question | Answer |
|---|---|---|
| 1 | Is `0x100c10` programmed persistently for a runtime channel workload upstream, and does that cover GM107? | **No — not on GM107.** A session-lifetime page exists **only** on the GA10x/GSP path. The ACR page is restored and the page released, the GP100 page is retired at the end of boot, and GM107 reaches none of them. `[S, upstream]` |
| 2 | Where is bus mastering enabled upstream, and does it apply to the standalone GM107 path? | **Yes — in the GM107 legacy first-open bring-up**, which is the same function this project's base routes GM107 to. The project's base has no bus-master call anywhere in `adapter_start.rs`. `[S, upstream]` `[S, base]` |
| 3 | Does upstream's `service_interrupts` have a generation guard? | **No.** No architecture or generation test appears in the function or its caller; the GV100 PBDMA/PGRAPH service path runs on Maxwell whenever the engine is active. `[S, upstream]` |
| 4 | What else changed that affects Phase 1 or the GP_GET-stall investigation? | **Three substantive divergences (§6.1–§6.3) plus two clarifications (§6.4, §6.5).** §6.2 bears on the producer-PUT vs. consumer-GET channel-identity question; §6.1 turned out not to be reachable on GM107. `[S, upstream]` `[S, base]` |

---

## 3. Q1 — is `0x100c10` programmed persistently for a runtime channel workload, and does it cover GM107?

**Not on GM107.** Upstream does have one genuinely persistent page, but only on the GA10x/GSP path.
Upstream has five distinct `0x100c10` programmers; four are scoped to a bring-up level and
restored, or gated to a non-GM107 chip, and the fifth is not reachable from GM107 `[S, upstream]`.

### 3.1 The register and its encoding

`src/nvidia/src/gpu/acr_inputs.rs:31` defines `FLUSH_ADDRESS_REGISTER = 0x10_0c10`; `:32` defines
`FLUSH_ADDRESS_SHIFT = 8`; `:35` defines `FLUSH_BYTES = 0x1000` `[S, upstream]`. This project's
Phase 1 patch uses the same `(dma_addr >> 8)` encoding, so the shift matches upstream exactly
`[S, base]` `[S, upstream]`.

### 3.2 Programmer A — ACR bring-up. Scoped to the ACR level, and not on the GM107 path

- `src/nvidia/kernel/acr_bringup.rs:2064-2068` calls `setup_flush_page(&mut io)`, with the comment:
  *"Program a live coherent DMA sysmem flush page in `NV_PFB_FBHUB_PCIE_FLUSH_SYSMEM_ADDR`
  (`0x100c10`) before ACR load and keep it mapped through runtime and ACR unload (restored and
  released in `cleanup()`)"* `[S, upstream]`.
- The implementation at `acr_bringup.rs:1766-1790` reads the current value, allocates
  `FLUSH_BYTES`, writes `bus_addr >> FLUSH_ADDRESS_SHIFT`, and saves the previous value in
  `io.flush_saved` `[S, upstream]`.
- **It is not persistent.** `cleanup()` at `acr_bringup.rs:1905-1951` **restores** the saved value
  (`:1908-1913`) and **releases** the page (`:1943-1951`). "Through runtime" in that comment means
  *through the ACR level's own runtime portion*, not a channel workload after bring-up
  `[S, upstream]`.
- **It does not cover GM107.** `acr_bringup::run` is called only from
  `src/nvidia/kernel/adapter_start.rs:854` and `src/nvidia/kernel/pmu_bringup.rs:1666`, both on the
  non-legacy first-open path. GM107 dispatches at `adapter_start.rs:2882` to
  `boot_maxwell_pascal_pre_gsp`, which never calls `acr_bringup` `[S, upstream]`.
- Absent at the merge base `f002da37` — an upstream addition `[S, upstream]`.

### 3.3 Programmer B — the Pascal flush page. Gated to GP100 only, and retired at the end of boot

- `adapter_start.rs:1903-1944` `boot_maxwell_pascal_pre_gsp` opens with the gate at `:1910`:
  `if !runtime || level == 0 || profile.id != ChipId::Gp100 { return boot_maxwell_pascal_pre_gsp_inner(...) }`.
  **GM107's `profile.id` is a Maxwell `ChipId`, so GM107 skips this block entirely** and goes
  straight to the inner function `[S, upstream]`.
- Even on GP100 it is not a runtime page: programmed at `:2179-2184` (read previous value, write,
  verify by read-back) and **retired** at `:2208-2232` (writes `0`, verifies), invoked at `:1943`
  immediately after `boot_maxwell_pascal_pre_gsp_inner` returns `[S, upstream]`.
- The ownership machinery (`PascalFlushPage` `:1958`, `PascalFlushOwnerStore` `:1974`,
  `PascalFlushRetireFailure` `:2128`) exists only to make that boot-scoped lifetime safe
  `[S, upstream]`.

### 3.4 Programmer C — PMU HSHUB update. Conditional, and not on the GM107 path

`src/nvidia/kernel/pmu_bringup.rs:2992-3027` writes `(mapping.address >> 8)` to `0x0010_0c10`
**only if** `read32(0x0010_0c10) == 0` (`:3021-3026`), using the PMU `buffer` mapping. It never
restores the value, but it is opportunistic rather than a persistent runtime page, and
`pmu_bringup` is reached from the non-legacy path (`adapter_start.rs:825`, `:854`), not from
`boot_maxwell_pascal_pre_gsp_inner` `[S, upstream]`.

### 3.5 Programmer D — BAR1. Deliberately temporary

- `src/nvidia/kernel/bar1_bringup.rs` reads the current value at `:468`, programs
  `FLUSH_ADDRESS_REGISTER` at `:479`, enables bus mastering at `:503`, and **restores both** on
  every exit path: `:494`, `:504` and `:669` write `saved_flush` back, and `:667-668` does
  `if !master_was_on { nv_rs_pci_bus_master(pci, false) }`. Nothing survives the call
  `[S, upstream]`.
- `src/nvidia/kernel/devinit_bringup.rs:442` enables bus mastering for Falcon DMA (*"Stock
  nv_pci_probe enables PCI bus mastering before any Falcon DMA"*), but it contains **no**
  `FLUSH_ADDRESS_REGISTER` reference at all — it is a bus-mastering site, not a flush-page
  programmer `[S, upstream]`.
- Neither is called from the GM107 inner path `[S, upstream]`.

### 3.6 The one persistent page upstream does have — and it is not GM107

`src/nvidia/kernel/ga10x_gsp.rs:485-487` holds `sysmem_flush: DmaBuf`, documented as *"Persistent
4 KiB coherent DMA page programmed into `NV_PFB_NISO_FLUSH_SYSMEM_ADDR(_HI)` (`0x100c10`/`0x100c40`)
before GSP launch to prevent strict-IOMMU `IO_PAGE_FAULT`."* It is allocated and programmed in
`program_sysmem_flush` (`:2423-2439`), called during GSP boot (`:2623`), and cleared only at
teardown (`:3196-3198`). That is a genuine session-lifetime page — **but it lives on the GA10x/GSP
path**. `ga10x_gsp.rs:2419-2420` notes only in a comment that the original's
`kmemsysProgramSysmemFlushBuffer_GM107` uses `0x100c10` alone. GM107 is not a GSP-RM part, so it
never reaches this `[S, upstream]`.

### 3.7 The decisive check

Grepping the whole GM107 inner function, `adapter_start.rs:2247-2875`, for
`100c10|100_0c10|FLUSH_ADDRESS|pmu_bringup|bar1_bringup|devinit_bringup` returns **no match at
all**; the only bus-mastering in that range is the `nv_rs_pci_bus_master` call at `:2260`
`[S, upstream]`. On GM107, upstream programs `0x100c10` **nowhere** in this path.

### 3.8 What this means for this project's patch

`[I]` The Phase 1 flush page is a genuinely new capability relative to upstream: it is allocated at
runtime activation and held until deactivation, and no upstream path does that on GM107. A merge
from upstream should not be expected to supply it.

`[S, base]` The patch commit `6a91ef8` implements this as `nv_rs_m10_flush_start` /
`nv_rs_m10_flush_stop` in `kernel-open/nvidia/pci_adapter.c` (declared in `pci_adapter.h`), called
from `LegacyParkRuntime::activate` / `deactivate` in `src/nvidia/kernel/adapter_start.rs`.

---

## 4. Q2 — where is bus mastering enabled, and does it apply to the standalone GM107 path?

**Yes — with one scope limit: the enable sits in the GM107 legacy *first-open bring-up*.** That is
the same function this project's base routes GM107 to, and this project's base has no bus-master
call there at all `[S, upstream]` `[S, base]`. Whether the standalone build's runtime checkpoints
always follow that bring-up in the same module lifetime is **not** established (§7 item 5).

- The helper is `kernel-open/nvidia/pci_adapter.c:372-381`
  `nv_rs_pci_bus_master(p, enable)` → `pci_set_master` / `pci_clear_master` `[S, upstream]`.
- **The GM107 cold path enables it as its first act.**
  `src/nvidia/kernel/adapter_start.rs:2247` `boot_maxwell_pascal_pre_gsp_inner`, at `:2256-2263`:
  `unsafe extern "C" { fn nv_rs_pci_bus_master(pci: *mut core::ffi::c_void, enable: bool) -> i32; }`
  then `let _ = nv_rs_pci_bus_master(pci, true);` — before the `level == 0` gate at `:2264`.
  GM107 reaches this because the GP100-only wrapper returns directly into the inner function
  (`:1910-1911`) `[S, upstream]`.
- **This project's base has no bus-master call in `adapter_start.rs` at all**
  (`git show 148a29c:src/nvidia/kernel/adapter_start.rs | grep bus_master` → no match). The merge
  base `f002da37` has none either, so this is an upstream addition `[S, base]` `[S, upstream]`.
- **Neither tree sets bus mastering in the initial probe.** `kernel-open/nvidia/pci_driver.c` calls
  `pci_set_master` only on recovery paths: upstream `:210` (PM resume), `:330` (runtime resume),
  `:392` (AER slot reset), with `pci_clear_master` at `:369` and `:382`; this project's base `:493`
  (PM resume) and `:606` (runtime resume). `pci_adapter.c:70` (upstream) / `:77` (base)
  `pci_clear_master` sits in `nv_rs_pci_release`, i.e. last-lease teardown `[S, upstream]`
  `[S, base]`.
- This is consistent with the hardware record that a cold unpatched build sat at
  `PCI_COMMAND = 0x0103` (bus master clear) at all six sampler checkpoints, while stock
  580.178.04 held `0x0507` `[T]`.

`[I]` Because upstream enables bus mastering at bring-up entry, and nothing in
`adapter_start.rs:2247-2875` disables it afterwards, an upstream-based GM107 runtime should hold
bus mastering on during a channel workload — which is what the Phase 1 patch achieves from the
runtime side instead. Two caveats: the return value is discarded (`let _ =`), so a failure is
silent; and this is inference from the absence of a disable in that range, not a hardware
observation.

`[I]` **Practical consequence:** adopting upstream's `adapter_start.rs` would supersede the
bus-mastering half of `6a91ef8`, but **not** the flush-page half. Merging upstream wholesale would
also bring in the 1021 commits behind it, including the FIFO changes in §6.

---

## 5. Q3 — does upstream's `service_interrupts` have a generation guard?

**No. Upstream has no equivalent of the Maxwell early-return guard, and it runs the GV100 service
path on GM107 whenever the engine is active** `[S, upstream]`.

- `src/nvidia/kernel/rmapi_engine.rs:3782` `pub fn service_interrupts(&mut self)`. Its only guards
  are `if !self.active || self.pci.is_null() { return; }` (`:3783-3785`) and
  `if fifo == u32::MAX { return; }` (`:3787-3789`). **There is no architecture or generation
  test** `[S, upstream]`.
- It then polls `0x2100`, services runlist events at `0x2a00` (`:3790-3795`), calls
  `clear_pfifo_pbdma_intrs()` when other FIFO bits are set (`:3796-3798`), and loops up to 64 times
  on PGRAPH `0x400100` (`:3799-3809`), touching `0x407024` (`:3814-3820`) and `0x419bf0`
  (`:3825-3846`). Those are exactly the Volta-only registers named in the Maxwell
  service-guard patch that this project carries `[S, upstream]`.
- The caller `rmapi_engine.rs:5399-5405` `service_all_interrupts()` is
  `for eng in engines { if eng.active { eng.service_interrupts(); } }` — no generation filter
  `[S, upstream]`.
- `service_all_interrupts` has exactly **one** call site: `src/nvidia/kernel/rmapi_node.rs:3686`,
  reached on RM escape `0x2a` when the caller owns `hClient` and `cmd == 0x2080_1702`. There is no
  GPU-generation test on that path either, so a GM107 client issuing that escape runs the GV100
  service routine `[S, upstream]`.
- `[I]` This is the same RM control that the project's own outstanding-request records list as a
  live guest request (`MC_SERVICE_INTERRUPTS`, sequence 135), so it is a live path on this hardware,
  not a theoretical one.
- `[S, base]` This project's guard is `if self.arch_mode.is_maxwell() { return; }`, inserted at
  `rmapi_engine.rs:2991`. Upstream's function body at `1f97fe02` contains no such test, so the
  guard remains this project's to keep.
- Two unrelated upstream functions share the name and must not be confused with it:
  `src/nvidia/src/fifo/load.rs:653` (called at `:717`) and the
  `Services::service_interrupts(&[u8; 4])` trait method (`src/nvidia/kernel/pci.rs:321`,
  `src/nvidia/src/gpu/pmu_wait.rs:76`) `[S, upstream]`.

---

## 6. Q4 — what else changed that affects Phase 1 or the GP_GET-stall investigation?

Three substantive divergences (§6.1–§6.3) and two clarifications (§6.4, §6.5). **§6.2 is the one
that bears on the producer-PUT vs. consumer-GET question.** §6.1 looked like the strongest
candidate on a first pass and turned out not to be reachable on GM107 at all — the reachability
check is recorded there.

### 6.1 Upstream removed the artificial preempt bound and the preempt-abort in the FIFO load — but this is **not** on the GM107 path

- `[S, base]` This project's base `src/nvidia/src/fifo/load.rs` carries a bound the original does
  not have: `Inputs.max_preempt_polls: NonZeroU32` (`:242-243`, documented as *"A bound the original
  does not have"*), `TIMEOUT_BOUND = NvStatus(0xffff)` (`:246-247`), the loop
  `for _ in 0..inputs.max_preempt_polls.get()` (`:372`), `services.service_recovery()?` (`:380`),
  and `Err(TIMEOUT_BOUND)` (`:382`).
- `[S, base]` This project's base `src/nvidia/kernel/fifo_bringup.rs` sets
  `MAX_PREEMPT_POLLS: u32 = 64` (`:145`), `STOP_INTERRUPT_SERVICE` (`:132`), and
  `service_recovery()` → `self.stop(STOP_INTERRUPT_SERVICE)` (`:507-509`), where `stop()` returns
  `Err(NvStatus::NOT_SUPPORTED)` (`:286-289`). **So in this base a preempt still pending at a poll
  aborts the FIFO load level.**
- `[S, upstream]` Upstream deleted all of it: `load.rs` has no `max_preempt_polls` and no
  `TIMEOUT_BOUND`, and the wait is now `loop {`; `service_recovery` is void and a no-op
  (`fifo_bringup.rs:514` `fn service_recovery(&mut self) {}`), documented as *"The function returns
  void, which is why a preempt still pending at a poll does not end the level."*
- `[S, upstream]` The merge base `f002da37` **has** the bound, so this is an upstream removal, not a
  local addition.
- `[S, upstream]` **Reachability — the correction.** `fifo/load.rs` is consumed only by
  `fifo_bringup.rs` (`load::load` at `:649`, `load::Inputs` at `:753`), and `fifo_bringup::run` is
  called only from `adapter_start.rs:807`, `:836`, `:850`, `:1340` — all on the **non-legacy**
  first-open path. The GM107 inner function `adapter_start.rs:2247-2875` contains no `load::`,
  `fifo_bringup` or `legacy_fifo` reference at all.
- `[I]` **Consequence:** drop this as a GM107 GP_GET-stall candidate. It remains a real
  base-to-upstream divergence worth porting for the Volta/GSP path, and it is a deviation from the
  original driver that upstream has already corrected — but it cannot explain a stall on GM107.

### 6.2 GM107 runlist entry encoding differs between this base and upstream

- `[S, base]` The base routes GM107 through `src/nvidia/src/gpu/legacy_hal.rs`:
  `gm107_compute_runlist` (`:1532`), `gm107_group_entry` (`:1571`) and `gm107_channel_entry`
  (`:1586`), used at `src/nvidia/kernel/rmapi_engine.rs:3263`, `:3602`, `:3632`.
  - `gm107_group_entry` → `[group | (1 << 13) | (scale << 14) | (timeout << 18) | (channels << 26), 0]`
  - `gm107_channel_entry` → `[entry[2] & 0xfff, (entry[3] << 20) | (entry[2] >> 12)]`, rejecting
    `entry[0] & 0x30 != 0` or `entry[3] > 0xff`.
- `[S, upstream]` Upstream has **no** `gm107_*` encoders in `legacy_hal.rs` (the only `gm107`
  there is an unrelated `mmu_v1::encode_inst_pdb` test). `rmapi_engine.rs:4362-4420` routes
  legacy 8-byte runlists by `is_pascal()`: Pascal to `encode_pascal_runlist_tsg` /
  `encode_pascal_runlist_channel` (`legacy_hal.rs:1720`, `:1734`), **everything else — Maxwell
  included — to `encode_runlist_tsg_v1` / `encode_runlist_channel_v1`** (`:1705`, `:1697`).
  - `encode_runlist_tsg_v1` → `[1 | (timeout & 0xf) << 8 | (scale & 0xf) << 12 | tsg_length << 16, tsg_id & 0xfff]`
  - `encode_runlist_channel_v1` → `[chid & 0x0fff, 0]`
- `[S, upstream]` `[S, base]` **The two are not the same layout.** The base's `gm107_group_entry`
  is bit-for-bit the shape of upstream's *Pascal* `encode_pascal_runlist_tsg`
  (`id | (1<<13) | scale<<14 | timeout<<18 | length<<26, 0`), while upstream gives Maxwell the v1
  layout with `TYPE_TSG` in bit 0 and `tsg_id` in word 1. And the base's GM107 channel entry
  carries the **VRAM instance page in word 1**, where upstream's v1 writes **`0`**.
- `[I]` This sits directly on the producer-PUT vs. consumer-GET channel-identity question: word 1 of
  the channel runlist entry is where the base binds the instance page. **Which encoding is correct
  for GM107 is not established by this diff** — it needs disassembly of the original 580.178.04
  routines and/or a hardware read-back. It is a divergence to resolve, not a bug in either tree.

### 6.3 This base carries a fork-local M10-trace FIFO settings layer that upstream never had — attribution corrected

- `[S, base]` `src/nvidia/src/fifo/gm107.rs` (153 lines, declared at `src/nvidia/src/fifo.rs:5`)
  holds `FifoSettings` over `[0x12d0, 0x26a4, 0x26ac, 0x2a04, 0x4012c, 0x4212c]`. Its `apply()` writes
  `0x2a04 = (saved & 0xc000_0000) | 0x3fff_ffff`, `0x12d0 = (bar1 >> 26) & 0x3fff`,
  `0x26a4 = 0xc242`, `0x26ac = 0x100`, and `0x4012c`/`0x4212c = 0xffff`. It is live in the base:
  `rmapi_engine.rs:347` holds `gm107_fifo_settings`, captured and applied at `:2226-2234`.
- `[S, upstream]` **Upstream did not delete this — the fork added it.** `git ls-tree f002da37 --
  src/nvidia/src/fifo/gm107.rs` is **empty**, and `FifoSettings` appears **nowhere** at the merge
  base. A first pass read the base-to-HEAD diffstat ("153 lines deleted") as an upstream deletion;
  the merge-base check reverses that. Upstream HEAD also has no `FifoSettings`,
  `gm107_fifo_settings` or `FbTimeout` anywhere.
- `[S, upstream]` The registers in question are programmed by the generic
  `src/nvidia/src/fifo/init.rs`, which is present at the merge base as blob `fbe96fc0` — **identical
  to the base's blob**, so it is not a base-to-HEAD change. Its `initialize_timeouts`
  (`init.rs:105-127`) writes `0x2a04 = (raw & 0xc000_0000) | 1_000_000` and
  `0x4012c + index * 0x2000` = `first` then `1_000_000`; `:50`, `:58` write `0x12d0`.
- `[I]` So the GM107 runtime applies an **extra** M10-trace-derived layer on top of `init.rs` that
  upstream has never had, and the two disagree on the FB timeout period at `0x2a04`
  (`0x3fff_ffff` vs `1_000_000`). Since this layer is local, it is a candidate for explaining
  GM107-specific behaviour this tree does not share with upstream. Which period the stock GM107
  trace requires should be confirmed before the next FIFO experiment.

### 6.4 The ACR flush page is new upstream

Absent at `f002da37`, present at `1f97fe02`, and irrelevant to GM107 — see §3.2 `[S, upstream]`.

### 6.5 The `dma.rs` `FLUSH_SYSMEM` hits are not a `0x100c10` programmer

`src/nvidia/kernel/dma.rs:44`, `:267`, `:378` call `nv_rs_dma_flush_sysmem`, implemented at
`kernel-open/nvidia/dma_adapter.c:344-355` — its whole body is a lookup plus `mb()`, commented
*"Exact580 SYSTEM_MEMORY kbusFlushSingle path: full CPU fence."* It never touches `0x100c10`
`[S, upstream]`. The base has the same function (`dma.rs:37`, `:223`, `:332`;
`dma_adapter.c:309`), so this is **not** a base-to-HEAD difference in behaviour `[S, base]`.

---

## 7. What was not established

1. **No hardware, no decompiler.** Nothing here was checked against 580.178.04 disassembly or
   against the hardware. Every source claim is a static-source fact; every behavioural claim is
   `[I]`.
2. **Which GM107 runlist encoding is correct** (§6.2) is open. The diff proves the trees differ,
   not which one matches stock.
3. **The producer-PUT vs. consumer-GET channel identity was not traced.** That question was asked
   explicitly. What §6.2 establishes is only that the base and upstream write *different words*
   into the GM107 TSG header and channel runlist entries. That identifies **neither** the channel
   the producer PUT belongs to **nor** the channel the sampled consumer GET belongs to, and it does
   not follow either across the launch boundary. Resolving that needs the preserved trial records
   correlated by CHID, USERD, instance page and RAMFC — not a source diff.
4. **Whether upstream's GM107 runtime actually holds bus mastering** (§4) is inference from the
   absence of a disable in `adapter_start.rs:2247-2875`, not an observation.
5. **"Standalone GM107 path"** — it was confirmed that GM107 dispatches to
   `boot_maxwell_pascal_pre_gsp` in both trees (`adapter_start.rs:2882` upstream, `:2594` in the
   base) and that the doc comment names *"Maxwell (`GM107`–`GM206`) and Pascal
   (`GP100`–`GP108`)"`. Whether the standalone build enters through some other entry point was
   **not** audited — in particular whether its runtime activation (`LegacyParkRuntime::activate`,
   where the patch hooks) can run without a fresh first-open bring-up in the same module lifetime.
   If it can, §4's conclusion needs re-checking.
6. **1021 commits** separate the trees. Only the areas named in the questions plus `legacy_hal.rs`,
   `acr_bringup.rs`, `pmu_bringup.rs`, `bar1_bringup.rs`, `devinit_bringup.rs`, `ga10x_gsp.rs`,
   `fifo/init.rs`, `fifo/gm107.rs` and the `fifo_bringup::run` / `service_all_interrupts` call
   sites were examined. Anything outside those is unreviewed.
7. **Only raw Markdown was checked.** The source analysis was verified as text and heading
   structure; it was not rendered and inspected at desktop size.

---

## 8. How the claims can be re-checked

Every upstream citation above is a plain read of the upstream checkout, and every merge-base
attribution is a plain `git` query. None of these commands changes repository state:

```sh
git clone --quiet https://github.com/nvdriver/nvdriver upstream   # read-only clone
cd upstream
git rev-parse HEAD                        # 1f97fe0223e00ac799d1bdb15ba14b07860d3c34
git merge-base 1f97fe02 148a29ca0dbcac386eb4499043cbc9e3383b400e
                                           # f002da37b2975830c6b7dabfac14ca219a631558
git rev-list --count 148a29c..1f97fe02   # 1021

# §3.7 — no flush programmer on the GM107 path
git show 1f97fe02:src/nvidia/kernel/adapter_start.rs | sed -n '2247,2875p' \
  | grep -nE "100c10|100_0c10|FLUSH_ADDRESS|pmu_bringup|bar1_bringup|devinit_bringup"  # no match

# §6.3 — the FIFO settings layer is fork-local, not an upstream deletion
git ls-tree f002da37 -- src/nvidia/src/fifo/gm107.rs               # empty
git grep -c "FifoSettings" f002da37 -- src/                       # no match

# §6.1 — upstream removed the preempt bound
git show 1f97fe02:src/nvidia/src/fifo/load.rs \
  | grep -n "max_preempt_polls\|TIMEOUT_BOUND"                     # no match
```

---

## Provenance

**Source analysis.** *Upstream diff vs. the two Phase 1 fixes* — internal section **§4G** of the
project's offline coordination report, read together with the upstream-diff question brief that
posed the four questions. Work performed **2026-12-04** (upstream HEAD dated 2026-12-04
19:30:58 +0000).

**Scope of the underlying work.** Read-only, offline source comparison against a read-only clone of
`https://github.com/nvdriver/nvdriver` at `1f97fe0223e00ac799d1bdb15ba14b07860d3c34`, plus the
project's base snapshot `148a29ca0dbcac386eb4499043cbc9e3383b400e` and patch commit
`6a91ef84fb887da4f6efc6ea0be5b555a7ff8397`. No driver file was edited, no hardware was touched,
and no credential or key was used or revealed.

**Re-verification for this document.** The upstream line citations in §3, §4, §5 and §6 were
re-checked directly against the upstream checkout at `1f97fe02` (file reads only, no checkout, no
commit), and the local-tree citations in §6.2 and §6.3 were re-checked against the project's
working tree.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver ·
`[O]` observed in a log or run artifact · `[A]` static analysis (binary / instruction-level read) ·
`[D]` decompiler pseudocode · `[E]` executed original instructions (emulation / oracle) ·
`[S]` source reading · `[I]` inference — not established by the cited evidence.
