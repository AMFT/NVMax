# `driver/` — the Rust driver, Maxwell port

**This directory is a delta, not a complete driver.** It contains the 65 files under
`src/` that differ between the upstream fork point and the crew's newest committed state.
Copy it over an NVDriver checkout at the fork point to obtain that state; see
`docs/00-provenance-and-scope.md`.

| | |
|---|---|
| Upstream fork point | `f002da37b2975830c6b7dabfac14ca219a631558` (nvdriver/nvdriver) |
| Exported tip | `592b7c03cd4f3894c860a87404b60a8f46037c41` (2026-12-07 10:29 CST) |
| Layout | upstream paths preserved: `src/nvidia/src/…`, `src/nvidia/kernel/…`, `src/nvidia/tests/…` |

## Composition

| Path | Files | What lives there |
|---|---|---|
| `src/nvidia/src/` | 45 | The driver proper: GM107 FIFO and channel construction (`fifo/`, `rmapi/`), MMU and VA-space work (`mmu/`, `uvm/`), GPU/board bring-up (`gpu/`), and the register-level models. |
| `src/nvidia/kernel/` | 14 | The kernel-side glue: RM API engine and node handling, adapter start, UVM interface FFI, and the runlist/instance paths the identity instrumentation hooks. |
| `src/nvidia/tests/` | 5 | Hardware and oracle tests for the Maxwell paths (cold board, FECS handshake, native UVM, GR netlist). |
| `src/nvidia/Makefile` | 1 | Build glue changed by the port. |

## What the exported state contains

- **The owned GM107 flush page and PCI bus mastering** (`6a91ef8`) — the change that moved
  `GP_GET` off zero for the first time. See `docs/01-phase1-flush-page-and-bus-mastering.md`.
- **GM107 graphics FIFO opening, semaphore-wait recording and framebuffer partition geometry**
  (`6baa119` … `f61a410`, `c8acc61`).
- **Per-channel identity instrumentation** (`aff4fe1`) — identity records emitted from the RM
  path that actually builds and submits runlist entries, rather than the GV100-only paths
  instrumented earlier. See `docs/03-paired-identity-capture-and-pairing-table.md`.
- **The stock GM107 GR floorsweep block** (`a1035c6`) behind a single `GM107_FLOORSWEEP`
  variable, plus geometry notes (`397494b`) that let a run prove the block executed. The line is
  closed negative — see `docs/12-gm107-floorsweep-block.md`.
- **The computed `0x418880` GPC MMU mirror** (`30799aa`) — the register is written as
  `0xf300187f & read(0x100c80)` instead of a literal, so the graphics MMU no longer contradicts this
  die's 64 KiB hub and page tables. On the die it reads `1`, six floorsweep registers match stock for
  the first time, and the stall did not move — a second closed negative. See
  `docs/13-gm107-gpc-mmu-mirror.md`.
- A preserved pre-existing GM107 GR-FIFO register-list change (`542d123`), whose original
  authorship could not be established.

The driver changes after `30799aa` are `2e1ff2f`, which reformats
`src/nvidia/tests/gr_netlist_pack.rs` and changes no behaviour; `de6f7f3`, which accepts any
GM107 board status with bit 2 set rather than requiring exactly `4`, because the die carries
an extra pending bit 1 that predates driver observation; and `3f3650c`, which adds a
non-x86-64 `detect_current_x86` that reports `Unknown` — there are no CPUID leaves to scan on
such a host, so Apple Silicon development machines no longer fail to build.

## `patches/` — committed work that is *not* merged into this tip

Three lines of committed work are not ancestors of the exported tip. They are provided as patches
so nothing is lost. **Each patch is a diff between two commits on its own line, not an add-on to
this tip** — see *Applying* below for what does and does not apply.

| Patch | Range | What it adds |
|---|---|---|
| `0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch` | `af9af16` → `b4001df` | The **Maxwell interrupt-service guard**: the GV100 service routine polls PGRAPH `0x400100` and may touch PBDMA units 2..13, `0x100e60`, `0x259c`, `0x2a00` and Volta-only `0x407024`/`0x419bf0`, none of which the stock GM107 trace reads — so on Maxwell it returns early. Plus the bounded GM107 access-trace recorder and the two-sample queue discriminator. |
| `0002-cuda-timing-and-whole-guest-deadline-reporting.patch` | `b4001df` → `aab608e` | Monotonic-clock CUDA API markers, and reporting that keeps the configured whole-guest deadline separate from observed API call times. |
| `0003-preserved-bus-info-v2.patch` | `8678fd1` → `ea62c7e` | A preserved pre-existing `BUS_GET_INFO_V2` change — `rmapi_engine.rs`, `rmapi/channel.rs`, `rmapi/gpu.rs`, `rmapi/gpu_tests.rs`, 729 insertions — whose original authorship could not be established. |

The guard matters when reading the findings: the exported tip does **not** contain it, so a
tree built from `driver/` alone still runs the GV100 interrupt-service path on GM107. Patch `0001`
cannot be applied to that tree — see below.

## Applying

```sh
cp -R driver/src/. <nvdriver>/src/          # the exported tip state
```

The patches do not compose with that state. Verified results — measured against a **full checkout
at the exported tip `2e1ff2f`**, not against the fork-point-plus-`cp` tree above, because `0002`
also touches `tests/` and `tools/`. **These results were not re-measured at the current tip
`592b7c0`.** The two driver files that changed since (`gm107_board.rs` and `hypervisor.rs`) are
not among the failure sites recorded below, but the composition has not been re-run:

| Patch | Its own base | Against the exported tip (`2e1ff2f`) |
|---|---|---|
| `0001` | a tree at `af9af16` — applies cleanly, and `0002` then applies on top | **fails**: `src/nvidia/kernel/rmapi_engine.rs:194` and `src/nvidia/src/fifo/gm107.rs:5` |
| `0002` | a tree at `b4001df` | applies cleanly |
| `0003` | a tree at `8678fd1` | **fails as a whole**: `src/nvidia/kernel/rmapi_engine.rs:173`. Its other three files apply with `git apply --include='src/nvidia/src/rmapi/*'` |

To use `0001` and `0002` as intended, check out `af9af16` in a full nvdriver clone and apply them in
order; that tree then lacks everything the main line added afterwards. Merging any of these lines
into the exported tip is a real merge, with conflicts in `rmapi_engine.rs`, `fifo.rs` and
`fifo/gm107.rs`.

`kernel/` carries the matching C-shim delta; `kernel/phase2/` carries the Phase 2 hardening
branch, which is separate again.
