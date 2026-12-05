# `driver/` — the Rust driver, Maxwell port

**This directory is a delta, not a complete driver.** It contains the 65 files under
`src/` that differ between the upstream fork point and the crew's newest committed state.
Copy it over an NVDriver checkout at the fork point to obtain that state; see
`docs/00-provenance-and-scope.md`.

| | |
|---|---|
| Upstream fork point | `f002da37b2975830c6b7dabfac14ca219a631558` (nvdriver/nvdriver) |
| Exported tip | `397494bfbbaec7e75dfd3c7afabba913eb247a68` (2026-12-05 11:03 CST) |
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
- A preserved pre-existing GM107 GR-FIFO register-list change (`542d123`), whose original
  authorship could not be established.

## `patches/` — committed work that is *not* merged into this tip

Two lines of committed work are not ancestors of the exported tip. They are provided as
patches so nothing is lost; applying them is deliberate.

| Patch | Range | What it adds |
|---|---|---|
| `0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch` | `af9af16` → `b4001df` | The **Maxwell interrupt-service guard**: the GV100 service routine polls PGRAPH `0x400100` and may touch PBDMA units 2..13, `0x100e60`, `0x259c`, `0x2a00` and Volta-only `0x407024`/`0x419bf0`, none of which the stock GM107 trace reads — so on Maxwell it returns early. Plus the bounded GM107 access-trace recorder and the two-sample queue discriminator. |
| `0002-cuda-timing-and-whole-guest-deadline-reporting.patch` | `b4001df` → `aab608e` | Monotonic-clock CUDA API markers, and reporting that keeps the configured whole-guest deadline separate from observed API call times. |

The guard matters when reading the findings: the exported tip does **not** contain it, so a
tree built from `driver/` alone still runs the GV100 interrupt-service path on GM107 until
patch `0001` is applied.

## Applying

```sh
cp -R driver/src/. <nvdriver>/src/
git -C <nvdriver> apply driver/patches/0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch
git -C <nvdriver> apply driver/patches/0002-cuda-timing-and-whole-guest-deadline-reporting.patch
```

`kernel/` carries the matching C-shim delta; `kernel/phase2/` carries the Phase 2 hardening
branch, which is separate again.
