# `delta1/` — the M10 eviction line

A third line of committed work, published as its own area because it is **not merged** into
either the main line or the Phase 2/3 branch. It is the cumulative state of its branch from
its merge-base with the main line, at upstream paths, plus a cumulative patch.

| | |
|---|---|
| Source | branch `claude/m10-delta1-eviction` @ `0db77d591f2fb950f881c5bb92f73cf9a2422410` (2026-12-07 10:29 CST) |
| Base | `22030613a8e0c85940e2a841783da091cba2d315` — the merge-base with `minimax/m10-identity-4i0k`, itself already published |
| Contents | the 11 files under upstream `src/`, `kernel-open/` and `tools/` that this line changes from that base |
| Layout | upstream paths preserved: `src/nvidia/…`, `kernel-open/nvidia/…`, `tools/…` |
| Patch | `delta1.patch` — the cumulative diff from the base to the tip, **restricted to the exported file set** |

## How this relates to the other areas

The main line (`driver/`, `kernel/`, `tools/`, `tests/`) and this line diverged at `2203061`
and have not been reconciled. The main line went on to `592b7c0`; this line went on to
`0db77d5`. Both are published rather than silently merged, so applying this area on top of
the main-line area is a deliberate act and is not expected to apply cleanly.

## What the commits do

| Commit | Change | Published here |
|---|---|---|
| `640a34e` | **Refuse GM107 unbind and UVM root release while the host still holds a channel** | `src/nvidia/kernel/rmapi_engine.rs`, `src/nvidia/src/fifo.rs`, `src/nvidia/src/fifo/gm107_residency.rs`, `src/nvidia/src/fifo/gm107_residency_tests.rs`, `tools/test_note_code_disjointness.py` |
| `2df687e` | Format `gr_netlist_pack.rs` | `src/nvidia/tests/gr_netlist_pack.rs` |
| `87ea409` | **Require TRPND drained and handle link-down in the Maxwell UVM stop gate** | `kernel-open/nvidia/uvm_node.c` |
| `24ae9a0` | **Admit M10 subsystem 1160 for host inventory diagnostic** | `kernel-open/nvidia/pci_driver.c`, `src/nvidia/kernel/adapter_start.rs`, `tools/read_gpu_registers.py` |
| `d0c44bf` | **Follow the RM FIFO-access bracket in `service_interrupts`** | `src/nvidia/kernel/rmapi_engine.rs`, `tools/test_note_code_disjointness.py` |
| `df4e2c3` | Anchor kernel-log capture to timestamps instead of line counts | `tools/run_hardware_first_open.py` |
| `8c3aaac` | host BMC address change | **not published** — excluded path |
| `0db77d5` | VM adapter serial reports | **not published** — raw guest console logs |

## Exclusions

Two commits on this line touch only paths this repository does not publish: one changes an
excluded host-BMC administration tool that carries an internal address, and one adds raw
guest console logs. Neither appears here.

`delta1.patch` is therefore generated **over the exported file set only**, not as the full
cumulative diff. The full diff would carry the internal BMC address in an excluded path, and
publishing it unfiltered would defeat the exclusion that keeps that address out of the tree.
The patch and the published files agree with each other by construction.

## Applying it

Over an NVDriver checkout already carrying the main-line area:

```sh
git apply delta1/delta1.patch
```

The patch uses upstream paths, so apply it from the repository root. It is **not** expected
to apply cleanly against a tree that already carries the main-line tip `592b7c0`; this line
and the main line both modify `kernel-open/nvidia/pci_driver.c` and `src/nvidia/kernel/rmapi_engine.rs`.
