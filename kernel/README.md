# `kernel/` — the C kernel shim

The Rust core is statically linked into a minimal Linux C shim. This directory holds the
crew's changes to that shim, in two clearly separated states, because the newest work lives
on two branches that are **not merged into each other**.

## 1. Main line — `nvidia/`, `Kbuild`

| | |
|---|---|
| Source | branch `minimax/m10-identity-4i0k` @ `2e1ff2f9c80d5cc1b91fd8ae0d66bdf22da4e5de` (2026-12-05 12:43 CST) |
| Contents | the 23 files under upstream `kernel-open/` that differ between the fork point `f002da37` and this tip |
| Layout | `kernel/` **is** upstream `kernel-open/`: `kernel/nvidia/*.c` → `kernel-open/nvidia/*.c` |

What the main-line delta covers: the GM107-specific shim pieces (`gm107_capacity.h`,
`gm107_clock_snapshot.h`, `gm107_peer_provider.{c,h}`, `gm107_peer_window.h`), the PCI
adapter and driver paths touched by the owned flush page and bus-mastering work
(`pci_adapter.{c,h}`, `pci_driver.{c,h}`), module ownership and node handling
(`gpu_owner.{c,h}`, `rmapi_node.{c,h}`, `uvm_node.{c,h}`), plus `diagnostic.c`,
`dmabuf_p2p.c`, `irq_adapter.c`, `nano_timer_adapter.c`, `rom_fw_adapter.c` and the
compatibility headers.

Two commits after the previously published pin changed `gpu_owner.c` only:

- `06a05b5` — **bounds the owner drain at unload** with a timeout and a `WARN`, so a
  wedged drain can no longer stall module unload indefinitely.
- `16304d6` — uses `READ_ONCE`/`WRITE_ONCE` for **every** `runtime_parked` access, so the
  flag is no longer read or written as a plain variable.

## 2. Phase 2 and Phase 3 — `phase2/`

| | |
|---|---|
| Source | branch `antigravity/m10-phase2-multidie` @ `a8e43af62462af60eb1fa88f97a0224fad0f2f89` (2026-12-05 14:22 CST) |
| Base of that branch | `d8e7014` — an earlier point on the Maxwell line, **not** the exported main-line tip |
| Contents | the 22 files the Phase 2, Phase 3 and review commits touch, at upstream paths, plus `phase2.patch` |
| Patch | the **cumulative** diff from the branch base `017928b` to `a8e43af` |

`phase2/` is no longer kernel-only: Phase 3 added Rust, so this directory now carries
`phase2/src/` alongside `phase2/kernel-open/`, `phase2/tests/` and `phase2/tools/`. The
directory keeps its original name so existing links and apply instructions stay valid.

### The Phase 2 deltas

All three are documented in `docs/09-phase2-c-shim-recovery-and-fencing.md`:

1. A defensive `(THIS_MODULE, nv_rs_pci, task_struct)` **ownership invariant** in `gpu_owner.c`.
2. A sleeping-safe PCIe pending-transaction (**`TRPND`**) drain in `pci_driver.c`, plus a
   `uvm_node.c` link-down (`0xffff`) and `TRPND == 0` gate.
3. A fail-closed **per-die PEX8747 downstream-port `pci_reset_bus()` guard** in
   `pci_driver.{h,c}` and `rmapi_node.{h,c}`.

### The Phase 3 commits

| Commit | What it adds |
|---|---|
| `be26bbd` | Phase 3 (Maxwell peer PTE): bounds-checked 4 KiB peer VRAM and PeerWindow mapping |
| `14ad4f7` | Phase 3 (peer routes): route-record, crash-journal, lease and mailbox lifecycle engine |
| `c9739a7` | Phase 3 (PEX8747): opt-in ACS relax and sub-1 TiB multicast lifecycle |

The specification and validation matrix are in `docs/10-phase3-p2p-lifecycle-acceptance-spec.md`
and `docs/11-…`. Four review commits followed on the same branch and are also exported:
`13b6b1c` (bound the owner drain at unload), `89ca6c4` (`READ_ONCE`/`WRITE_ONCE` on every
`runtime_parked` access), `10a1f0b` (drop `-Wno-format` from the offline AER build) and
`a8e43af` (make the offline AER gate pass under gcc as well as clang).

### The offline suite

`phase2/tests/pci-aer/` and `phase2/tools/test_m10_aer.sh` are included, and the suite now
builds four binaries rather than three. The totals below were **measured at `a8e43af`**, not
carried forward from an earlier pass:

| Suite | Source | Result |
|---|---|---|
| `-fsyntax-only`, 6 production C files | `tools/test_m10_aer.sh` | 6/6 PASS, 0 warnings |
| `m10_aer_tests` (links the real `uvm_node.c`) | `tests/pci-aer/m10_aer_tests.c` | **439/439 PASS** |
| `rmapi_aer_tests` | `tests/pci-aer/rmapi_aer_tests.c` | **193/193 PASS**, 465 lock-order events verified acyclic |
| `owner_lifetime_tests` | `tests/pci-aer/owner_lifetime_tests.c` | **169/169 PASS**, scenarios 1a / 1b / 2a / 2b / 3 |
| `p3_pex_lifecycle_tests` (Phase 3) | `tests/pci-aer/p3_pex_lifecycle_tests.c` | **125/125 PASS** |
| Host PCI fixtures | `src/nvidia/kernel/pci-fixtures.c` + `tests/pci-mock/ffi.c` | **252/252 PASS** |
| **Total** | | **1,178** |

Measured on x86_64 Linux (gcc 14.2.0, rustc 1.100.0); the AER suite also runs unchanged on
macOS and arm64. The host PCI fixture suite is **x86_64-only** — it compiles
`src/nvidia/kernel/pci-fixtures.c`, which uses the x86 `sfence` instruction, so it does not
build on arm64. Every binary reports `physical_device_access: false`.

The 252 host-fixture checks were **re-run for this publication**; an earlier revision of
`docs/09` recorded them as carried forward and not re-run at commit time.

**None of the Phase 2 or Phase 3 deltas has been exercised on hardware.** These are offline,
mock-based results; see `docs/09-…` for what that does and does not establish.

### Why the two states are separate

The Phase 2 branch was cut from `d8e7014`, and the main line has since changed
`pci_adapter.c`, `pci_driver.c`, `gpu_owner.c`, `rmapi_node.c` and `uvm_node.c` for the
owned-flush work. So the Phase 2 versions of those files and the main-line versions are
genuinely different states of the same code, not a superset. Rather than merge them
silently, both are published:

- `kernel/nvidia/…` — main-line state (matches `driver/`).
- `kernel/phase2/kernel-open/nvidia/…` and `kernel/phase2/src/…` — Phase 2/3 branch state.

### Applying Phase 2 and Phase 3

```sh
cp -R kernel/. <nvdriver>/kernel-open/          # main-line shim
git -C <nvdriver> apply kernel/phase2/phase2.patch
```

Expect conflicts in the files listed above: `phase2.patch` is generated against `017928b`,
whose shim predates the main line's owned-flush changes. Resolve by taking the Phase 2
hunks (ownership invariant, `TRPND` drain, bus-reset guard) on top of the main-line file.
Because Phase 3 is Rust, applying the patch to a tree that already carries the main line's
`src/` will also conflict there — `phase2/src/` is the branch's state of those files, and
reconciling it with `driver/src/` is a real merge, not a copy.
