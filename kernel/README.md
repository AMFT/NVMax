# `kernel/` — the C kernel shim

The Rust core is statically linked into a minimal Linux C shim. This directory holds the
crew's changes to that shim, in two clearly separated states, because the newest work lives
on two branches that are **not merged into each other**.

## 1. Main line — `nvidia/`, `Kbuild`

| | |
|---|---|
| Source | branch `minimax/m10-identity-4i0k` @ `883ccf973f9a38d0ddb906fe3d76dd834fcbded4` |
| Contents | the 23 files under upstream `kernel-open/` that differ between the fork point `f002da37` and this tip |
| Layout | `kernel/` **is** upstream `kernel-open/`: `kernel/nvidia/*.c` → `kernel-open/nvidia/*.c` |

What the main-line delta covers: the GM107-specific shim pieces (`gm107_capacity.h`,
`gm107_clock_snapshot.h`, `gm107_peer_provider.{c,h}`, `gm107_peer_window.h`), the PCI
adapter and driver paths touched by the owned flush page and bus-mastering work
(`pci_adapter.{c,h}`, `pci_driver.{c,h}`), module ownership and node handling
(`gpu_owner.{c,h}`, `rmapi_node.{c,h}`, `uvm_node.{c,h}`), plus `diagnostic.c`,
`dmabuf_p2p.c`, `irq_adapter.c`, `nano_timer_adapter.c`, `rom_fw_adapter.c` and the
compatibility headers.

## 2. Phase 2 hardening — `phase2/`

| | |
|---|---|
| Source | branch `antigravity/m10-phase2-multidie` @ `f4f9d4ebcd9611126fedc92e753c0ba01e50a8f8` (2026-12-05), parent `017928b` |
| Base of that branch | `d8e7014` — an earlier point on the Maxwell line, **not** the exported main-line tip |
| Contents | the 14 files of the Phase 2 commit, at upstream paths, plus `phase2.patch` (the exact commit diff) |

The three deltas, all documented in `docs/09-phase2-c-shim-recovery-and-fencing.md`:

1. A defensive `(THIS_MODULE, nv_rs_pci, task_struct)` **ownership invariant** in `gpu_owner.c`.
2. A sleeping-safe PCIe pending-transaction (**`TRPND`**) drain in `pci_driver.c`, plus a
   `uvm_node.c` link-down (`0xffff`) and `TRPND == 0` gate.
3. A fail-closed **per-die PEX8747 downstream-port `pci_reset_bus()` guard** in
   `pci_driver.{h,c}` and `rmapi_node.{h,c}`.

The offline suite that covers them is included: `phase2/tests/pci-aer/` (mock headers,
`m10_aer_tests.c`, `rmapi_aer_tests.c`, `owner_lifetime_tests.c`) and
`phase2/tools/test_m10_aer.sh`. **None of the three deltas has been exercised on hardware**;
the 1,053 checks are offline, mock-based results.

### Why the two states are separate

The Phase 2 branch was cut from `d8e7014`, and the main line has since changed
`pci_adapter.c`, `pci_driver.c`, `gpu_owner.c`, `rmapi_node.c` and `uvm_node.c` for the
owned-flush work. So the Phase 2 versions of those files and the main-line versions are
genuinely different states of the same code, not a superset. Rather than merge them
silently, both are published:

- `kernel/nvidia/…` — main-line state (matches `driver/`).
- `kernel/phase2/kernel-open/nvidia/…` — Phase 2 branch state.

### Applying Phase 2

```sh
cp -R kernel/. <nvdriver>/kernel-open/          # main-line shim
git -C <nvdriver> apply kernel/phase2/phase2.patch
```

Expect conflicts in the files listed above: `phase2.patch` was generated against `017928b`,
whose shim predates the main line's owned-flush changes. Resolve by taking the Phase 2
hunks (ownership invariant, `TRPND` drain, bus-reset guard) on top of the main-line file.
