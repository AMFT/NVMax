# Evidence index

Hardware run artifacts for the Maxwell (GM107) bring-up on the **Tesla M10**, test die
`0000:44:00.0` (guest `0000:01:00.0`) on a Dell T620 host. Every run in this project is
identified by a tag of the form `<YYYYMMDD>-<HHMMSS>-<pid>`; the tag is the name of the
run's report and log set.

**What is kept here:** per-run summaries, structured comparison records, small client and
sampler outputs, and the crew's own per-run write-ups.

**What is not:** raw multi-megabyte guest MMIO traces and full guest console logs. Those
stay in the project's private evidence store. Where a row below says "artifacts not in this
repository", the run is real and its result is quoted, but its raw files were not available
for publication. **The four 2026-12-05 runs are in that category** — their artifacts live in
the build tree on the test host, and only their tags and measured outcomes are recorded here.

Unless stated otherwise, the workload is the same `native-hello-words` client, `sm_50`
cubin and seed `8675309` across every run, so results are directly comparable.

## Runs

| Tag | Date | Driver under test | Result |
|---|---|---|---|
| `20261203-220640-2430013` | 2026-12-03 | standalone Rust | BAR1 and PRAMIN **agreed** through a translated BAR1 page — the counterexample that shows the BAR1 walk is not broken in general. |
| `20261204-121241-3528426` | 2026-12-04 | standalone Rust (baseline) | **0/64** words. PBDMA `0xa00` shows `LBACK_TIMEOUT` + `LBDAT_TIMEOUT`; early BAR1 reads failed fast with `0xbad0ac14`. |
| `20261204-122020-3545106` | 2026-12-04 | standalone Rust | Stopped inside `cuCtxCreate` with an upstream root-port completion timeout; port recovery failed and affected sibling devices. **No words produced.** |
| `20261204-130849-3600443` | 2026-12-04 | standalone Rust, deliberately shortened framebuffer timeout | All 37 offline stages passed. `0x2a04` = `0x800003ff`, PBDMA timeouts read `0xffff`, request 135 returned, and launch/sync/download succeeded at API level — yet **0/64, every word zero**. `cuMemFree` entry recorded with no return before the 45.3844 s whole-guest deadline. No `rmmod`. Host rebind clean; fatal AER counter unchanged at 2. |
| `20261204-140210-3651745` | 2026-12-04 | **stock 580.178.04** (positive control) | **64/64.** Flush register `0x100c10` = `0x48800` at all six sample points; `PCI_COMMAND` = `0x0507` (bus master set); `GP_GET` advanced on both PBDMAs. Guest-only mmiotrace retained 846852/846852 entries. |
| `20261204-143707-3684677` | 2026-12-04 | standalone Rust (paired observation) | Flush register `0x100c10` = `0x00000000` and `PCI_COMMAND` = `0x0103` (bus master **clear**) at all six checkpoints, before and after the client. `GP_GET` zero on both sampled channels. **0/64.** CUDA cleanup calls all returned 0, but the private runtime teardown gate failed (`clean_unload=false`, `gm107_runtime_teardown=false`). Host restored; fatal AER stayed 2. |
| `20261204-150414-3716382` | 2026-12-04 | patched standalone (owned flush page + bus mastering) | Flush register `0x48800`, `PCI_COMMAND` `0x0107`. `GP_GET` **held**: unit 0 at 1, unit 1 at 2 — it moved off zero for the first time but did not advance. **0/64, every word zero.** Private runtime teardown returned `-16`; the guest refused module removal while the DMA page was retained. Host restored. |
| `151529` / `151657` / `151950` | 2026-12-04 | stock vs standalone, paired launch-queue diagnosis | Stock unit 0 CHID 8 advances PUT/GET/FETCH `0x37` → `0x38` across launch. Standalone unit 0 CHID 0 sits at 2/1/2 and unit 1 CHID 8 at 3/2/3 throughout — backlogs that already exist after context creation. Method capture found a valid method on GR and a pending GEQUAL acquisition on the copy channel. |
| `20261204-154256-3754794` | 2026-12-04 | stock 580.178.04 | Stock GM107 control report used to verify the graphics register writes. |
| `20261204-155605-3773638` | 2026-12-04 | standalone Rust, graphics framebuffer partition registers matched to stock | **Did not move the semaphore.** 0/64. |
| `20261204-160955-3793070` | 2026-12-04 | standalone Rust, isolated graphics MMU control correction (`0x418880` 1 → 0) | Closed a genuine divergence, confirmed by readback — and changed nothing else: all 13 register readbacks and all 12 CHID instance/status words are byte-identical to `155605`. Still 0/64; copy CHID 8 still waits on release 7. A clean negative result, not an inconclusive one. |
| `20261204-210114-4076924` | 2026-12-04 | stock 580.178.04 — identity capture, stock half | Trial passed (`STOCK_RUN_RC=0`), 60 consecutive clean quiet samples, restoration verified. The sampler emitted 114 `MAP` and 24 `MAPW` mapping lines. |
| `20261204-210411-4079333` | 2026-12-04 | standalone Rust — identity capture, standalone half | Completed, but **did not achieve its purpose**: the CUDA log has 6 `STOCK`, 6 `SEM` and 144 `PB` lines and **0 `MAP`, 0 `MAPW`** — the guest ran the previous trial's sampler, so the run contains no identity records and no client-mapping enumeration. The 64-word readback assert failed as in every prior standalone trial (0/64). A partial pairing table was built from pre-existing driver notes instead. See `docs/03-paired-identity-capture-and-pairing-table.md`. |
| `20261205-093139-590419` | 2026-12-05 | stock 580.178.04 — identity capture, stock half (re-run) | Trial passed: `guest_run_rc=0`, `rmmod_ok=true`, `clean_unload=true`, **64/64** words verified, `elapsed_ms` 29163.6. |
| `20261205-093426-592658` | 2026-12-05 | standalone Rust — identity capture, standalone half (re-run) | **The corrected instrumentation worked**: all twelve identity conditions present, all eight record kinds emitted, `identity_rc=0`. The driver still failed — `guest_run_rc=1`, **0/64** every word zero, `put/get/fetch` = `0xa`/`0x9`/`0xa` at all six phases, semaphore `ff70=1` / `fff0=0` at all six, teardown note `4d430013` = `fffffff0` (`EBUSY`), `NV_RS_VFIO_RMMOD_FAIL`. |
| `20261205-103534-663861` | 2026-12-05 | standalone Rust — floorsweep block, first trial (module `082286ba…`) | No observable change from the baseline, and **not** recordable as a negative: no artifact for this tag contains an MMIO line, so the block's execution was unevidenced. |
| `20261205-105741-690326` | 2026-12-05 | standalone Rust — floorsweep note build (module `c6c2d9e1…`) | **The block executed**: five bring-up notes record `gpcs=1`, `total=5`, `row_offset=1`, `share=0x19999a`, `written=9`, and the nine registers carry exactly the values stock writes. Every stall observable is identical to the baseline — **closed negative**. See `docs/12-gm107-floorsweep-block.md`. |
| `20261205-111704-714114` | 2026-12-05 | standalone Rust — computed `0x418880` GPC MMU mirror (module `118838c0…`) | `gr418880` reads `00000001` — deliberately, the mirror of this die's own 64 KiB hub — and the floorsweep registers agree with stock for the first time (`gr503018`, `gr500910`, `gr500914`, `gr500918`, `gr418980`, `gr41bfd4`). Every stall observable is identical to the baseline: 0/64, `put`/`get`/`fetch` = `0xa`/`0x9`/`0xa` at all six phases, teardown `4d430013` = `fffffff0`, `NV_RS_VFIO_RMMOD_FAIL`, 39 × `0x56`. **Closed negative.** See `docs/13-gm107-gpc-mmu-mirror.md`. |

### Graphics GR-FIFO correction (tag not recorded in the material available for this index)

On the same die, correcting the graphics FIFO register `0x400500` moved unit 0 `GP_GET`
from 1 to 9, and the **first seven graphics pushbuffers match stock byte for byte**. The
graphics completion releases 1 through 7 to `0x20258fff0` never became visible to the
standalone client, and the copy channel waits for release 7. Stock records `0x33` after
context and `0x38` after launch. Artifacts: `2026-12-04-m10-launch-queue/`.

## Directories

| Directory | Contents |
|---|---|
| `2026-12-03-m10-gpfifo/` | The GM107 GPFIFO evidence set: the crew's write-up, `correlate.py`, stock instance image, channel status polls, scheduler state, interrupt-poll comparison, ring allocation and table requests, and the FIFO/AER correlation logs. Covers the baseline and short-timeout runs. |
| `2026-12-04-m10-launch-queue/` | Paired launch-queue and semaphore diagnosis: `semaphore-comparison.json`, the three word sets (`words.json`, `standalone-words.json`, `geometry-words.json`), the stock/standalone/corrected client transcripts, `gr.c`, `retirement.c`, `retired.log`, and the queue sampler source. |
| `2026-12-04-m10-owned-flush/` | Run `20261204-150414-3716382`: `comparison.json`, `owned-gate.log`, `words.json`, the paired config, and the CUDA-side log. |
| `2026-12-04-m10-paired-flush/` | Run `20261204-143707-3684677`: `comparison.json`, the paired config showing `command=0103` before **and** after the client, `words.json`, and the CUDA/temperature logs. |
| `2026-12-04-m10-stock-control/` | Run `20261204-140210-3651745` (stock positive control): the retained init-write subset, the client transcript, and the guest summary record. |
| `2026-12-04-m10-phase1-trials/` | Runs `20261204-121241-3528426`, `20261204-122020-3545106` and `20261204-130849-3600443`: host sysfs snapshots, the short-framebuffer gate and host-before records, the CUDA-side log, and the structured level-3 record for the short-timeout trial. |

## Reading the numbers

- **Word count** — the client downloads 64 words and compares them against an independent
  reference. `64/64` is a pass; `0/64` means every word came back zero.
- **`0x100c10`** — `NV_PFB_FBHUB_PCIE_FLUSH_SYSMEM_ADDR`, the BAR0 system-memory flush page
  register. Stock holds `0x48800`; the unpatched standalone driver left it at 0.
- **`PCI_COMMAND`** — `0x0103` has the bus-master bit clear; `0x0507` and `0x0107` have it set.
- **`GP_GET`** — the consumer pointer of a PBDMA channel. A channel that never advances is
  not consuming its pushbuffer.
- **Fatal AER counter** — the host's upstream PCI fatal-error total for the root port. It
  stayed at 2 across these runs; no new AER or Xid was observed.

## Provenance

Compiled from the crew's run records and coordinator status notes for 2026-12-03 through
2026-12-05. The three `2026-12-03` / `2026-12-04` directories taken from the driver
repository are the crew's own evidence tree, unchanged. The paired-flush, stock-control and
phase1-trials directories are curated subsets of run artifacts that were not committed to
the driver repository; raw traces and full guest logs were deliberately left out.
