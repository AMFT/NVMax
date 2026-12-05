# Phase 2 — C Kernel-Shim Recovery and Fencing

The NVMax C kernel shim (`kernel-open/nvidia/`) carries three hardening deltas: a defensive
`(THIS_MODULE, nv_rs_pci, task_struct)` ownership invariant, a sleeping-safe PCIe
pending-transaction (`TRPND`) drain plus a UVM link-down gate, and a fail-closed per-die
PEX8747 downstream-port `pci_reset_bus()` guard.
All three are covered by an offline host test suite that totalled **1,053 checks** at the Phase 2
commit and **1,178 checks** at the branch tip now published in `kernel/phase2/`.
**None of the three deltas has been exercised on hardware.** Every result below comes from
static reading of the committed source plus a mock-based offline suite; no GPU, no `/dev/nvidia*`
node and no PCIe transaction was involved.

---

## Scope

This document describes the Phase 2 C-shim work as it stands in the committed tree:

| Item | Value |
|---|---|
| Phase 2 branch | the project's Phase 2 working branch |
| Commit | `f4f9d4ebcd9611126fedc92e753c0ba01e50a8f8` |
| Parent | `017928b` (`Fence a single M10 die when runtime stop fails during PCI removal`) |
| Change size | 14 files, +1484 / −58 |
| Branch tip since | `a8e43af62462af60eb1fa88f97a0224fad0f2f89` — Phase 3 plus four review commits |
| Published state | Published in `kernel/phase2/`, which carries the cumulative `017928b` → `a8e43af` patch |

The three deltas land in four production files plus their headers:

| File | Delta | Change |
|---|---|---|
| `kernel-open/nvidia/gpu_owner.c` | A | Ownership invariant (acquire / rollback / release) |
| `kernel-open/nvidia/pci_driver.c` | B, C | `TRPND` drain, per-die bus-reset guard, module parameter |
| `kernel-open/nvidia/pci_driver.h` | C | Declarations for the two new bus-reset helpers |
| `kernel-open/nvidia/rmapi_node.c` | C | `active_io_vmas` accounting, `nv_rs_rmapi_has_active_clients()` |
| `kernel-open/nvidia/rmapi_node.h` | C | Declaration of `nv_rs_rmapi_has_active_clients()` |
| `kernel-open/nvidia/uvm_node.c` | B | Link-down (`0xffff`) and `TRPND == 0` gate |

Two further production files, `kernel-open/nvidia/pci_adapter.c` and
`kernel-open/nvidia/hwmon_adapter.c`, are **unchanged** by this work; they are only
syntax-checked by the harness.

The remaining eight files in the commit are test-side: `tests/pci-aer/include/linux/nv_rs_aer_mock.h`
(extended), `tests/pci-aer/include/linux/{sched.h,sched/task.h,xarray.h}` (new),
`tests/pci-aer/{m10_aer_tests.c,rmapi_aer_tests.c}` (extended),
`tests/pci-aer/owner_lifetime_tests.c` (new), and `tools/test_m10_aer.sh` (extended).

---

## Delta A — Defensive ownership invariant

### The invariant

While a GPU owner's runtime thread is live, three references are held that cannot be dropped
without the module or the PCI device being able to disappear underneath the thread:

| Reference | Held by | Released by |
|---|---|---|
| `THIS_MODULE` | `try_module_get()` | `module_put()` |
| `nv_rs_pci` | `nv_rs_pci_get()` | `nv_rs_pci_put()` |
| `task_struct` | `get_task_struct()` | `put_task_struct()` |

The point is that the *runtime thread* may still be running, or may still be runnable, after the
teardown path has decided it is finished. Without these three pins, the module's `.rodata` and the
`nv_rs_pci` object can be freed while the kernel still holds a pointer into them.

### Acquisition and rollback

`nv_rs_gpu_owner_runtime_start()` (`kernel-open/nvidia/gpu_owner.c:388`) acquires the three
references in a strict order with a full LIFO rollback on every pre-park error path:

| Line | Action | On failure |
|---|---|---|
| `gpu_owner.c:408` | `try_module_get(THIS_MODULE)` | return `-ENODEV` |
| `gpu_owner.c:412` | `nv_rs_pci_get(owner->pci)` | `module_put()` first, then return `-ENODEV` |
| `gpu_owner.c:441-442` | slot allocation | `nv_rs_pci_put()` + `module_put()` |
| `gpu_owner.c:448` | `kthread_create(...)` | on `IS_ERR`: `nv_rs_pci_put()` + `module_put()` |
| `gpu_owner.c:460-462` | `get_task_struct(task)`, then `owner->runtime_task` / `owner->runtime_pinned = true` | — |
| `gpu_owner.c:468-473` | startup-error path: `kthread_stop()` + `put_task_struct()`, then `nv_rs_pci_put()` + `module_put()` | — |

`kthread_create()` replaced the previous `kthread_run()`. `kthread_run()` starts the thread
immediately and returns an already-running task; `kthread_create()` returns a stopped task that
the caller must explicitly `wake_up_process()`. The explicit reference is what makes the
`get_task_struct()` / `put_task_struct()` pair meaningful: the kernel's own task reference is
released by `kthread_stop()`, and the driver's reference is a separate, explicit pin. `[S]`

### Release

`nv_rs_gpu_owner_runtime_stop()` (`kernel-open/nvidia/gpu_owner.c:496`) releases in this order:

1. `wait_for_completion(&owner->runtime_stopped)` — the thread has acknowledged the stop.
2. `kthread_stop()` + `put_task_struct()` on `owner->runtime_task` (`gpu_owner.c:513-517`).
3. **Only if the stop was clean** (`err == 0`): `nv_rs_pci_put()` and `module_put()`
   (`gpu_owner.c:520-524`), guarded by `owner->runtime_pinned`.
4. **If the stop was refused** (`err != 0`): the `(THIS_MODULE, nv_rs_pci)` pin is
   **permanently retained**. `owner->runtime_stop_failed` is set to `true` and the owner is not
   cleared as if the teardown had succeeded (`gpu_owner.c:534`).

Retaining the pin on a refused stop is a deliberate leak. It costs one module reference and one
PCI reference for the lifetime of the loaded module, and it is the only choice that cannot
produce a use-after-free. A subsequent stop returns the remembered failure, and a subsequent
reopen reports it rather than reporting a stale success (`gpu_owner.c:486-490`, `:502`).

### What it closes

The invariant is directed at two named failure scenarios carried forward from the preceding
phase:

- **Scenario 2a** — `rmmod` leaves the runtime thread in `D` state, and the module's
  `iomem_resource` `.rodata` is read after the module text has been freed.
- **Scenario 2b** — the raw `eng.pci` pointer is dereferenced after the PCI object is gone.

That these two scenarios are closed is a **source-level argument** about the ownership
discipline, not a reproduction of either crash. `[A]` The offline suite exercises the
acquire/release accounting and the refusal path; it does not reproduce a `D`-state `rmmod`.

---

## Delta B — Sleeping-safe `TRPND` drain and the UVM link-down gate

### The hazard

`PCI_EXP_DEVSTA_TRPND` asserts that the endpoint has one or more transactions still in flight
toward it. On GM107 the relevant in-flight traffic is:

- `GEQUAL` semaphore read TLPs issued by the channel engine, and
- the `0x100c10` sysmembar flush write.

While `TRPND` is set, returning a host DMA page to the allocator can let the host reuse memory
that the endpoint is still reading from, or that the endpoint is still writing into.

### The drain

`nv_rs_pci_drain_trpnd_unlocked()` (`kernel-open/nvidia/pci_driver.c:544`) is the single drain
routine. It returns `true` immediately for a null or disconnected device, and for a
`PCI_COMMAND` read that fails or returns `0xffff`. Otherwise it calls
`pci_wait_for_pending_transaction(pdev)`; on failure it returns `false` and logs a `dev_warn()`
naming the BDF, and on success it returns `true`.

Three properties are load-bearing:

1. **It sleeps.** `pci_wait_for_pending_transaction()` is a sleeping call. The function name and
   its header comment both state that it must never be called while holding `nv_rs_aer_lock`,
   `nv_rs_rmapi_lock`, or any spinlock.
2. **It is fail-visible.** A stuck `TRPND` returns `false` and logs. It is not silently ignored.
3. **It is safe on a dead link.** A disconnected device or a config read that returns `0xffff`
   is treated as "nothing left to drain" and returns `true`, because no further endpoint TLP can
   complete.

### Where the drain is called

All three call sites are on paths that already clear `PCI_COMMAND_MASTER` first, and all three
release the relevant mutex before draining:

| Path | Function | Call site |
|---|---|---|
| Single-die non-AER wedge | `nv_rs_pci_fence_wedged_single()` (`pci_driver.c:760`) | `pci_driver.c:797` |
| Frozen-channel AER | `nv_rs_aer_error_detected()` | `pci_driver.c:1227` |
| Failed `slot_reset` | `nv_rs_aer_fence_and_drain_failed_reset()` (`pci_driver.c:1253`) | `pci_driver.c:1269` |

The AER path drains across a **refcounted sibling snapshot**: `sib_devs[]` holds a `pci_dev_get()`
reference per sibling die, and each reference is released with `pci_dev_put()` after the drain.
The drain is skipped when `perm_failure` is set, because the domain is already being torn down
under a permanent failure rather than a recoverable one.

`nv_rs_aer_fence_and_drain_failed_reset()` (`pci_driver.c:1253`) was factored out of
`nv_rs_aer_slot_reset()`. It fences the fault domain under `nv_rs_aer_lock`, snapshots the
siblings, **unlocks**, and only then drains. Two call sites in `nv_rs_aer_slot_reset()` use it —
the `pci_enable_device_mem()` failure and the BAR0 `BOOT0` check failure — and both then return
`PCI_ERS_RESULT_DISCONNECT`.

### The UVM gate

`nv_rs_uvm_maxwell_stopped()` (`kernel-open/nvidia/uvm_node.c:324`) decides whether the Maxwell
UVM teardown may free and unmap its PDB / PTE / sysmem pages. The committed version replaces the
previous two-condition check with a four-stage gate:

1. `!owner` or the PCI device not yet removed → **not stopped**.
2. No `owner->device` → **stopped**.
3. Disconnected, or `PCI_COMMAND` read fails or returns `0xffff` → **stopped** (the link-down
   fix; see below).
4. `PCI_COMMAND_MASTER` set → **not stopped**.
5. `PCI_EXP_DEVSTA_TRPND` set → **not stopped**.
6. Otherwise → **stopped**.

- The `0xffff` / disconnected early return is the **link-down fix**. Without it, a die that has
  dropped off the bus makes `nv_rs_uvm_retire_work` retry on a 100 ms timer indefinitely, because
  `PCI_COMMAND` can never be read back as "master disabled" from a dead link.
- The `PCI_COMMAND_MASTER` test rejects a die that is still a bus master.
- The `TRPND` test rejects a die that still has transactions in flight, so UVM never frees or
  unmaps Maxwell pages while a `GEQUAL` read TLP or a `0x100c10` sysmembar flush write is still
  draining through the PEX8747 switch.

Note the asymmetry with the drain helper: the drain helper treats `0xffff` as "nothing to drain",
and the UVM gate treats `0xffff` as "stopped". Both are the same physical statement — a dead link
will not complete further TLPs — applied at two different decision points.

---

## Delta C — Fail-closed per-die PEX8747 downstream-port reset guard

### The module parameter

The reset path is **opt-in and off by default**:

```c
/* pci_driver.c:93 */
static bool m10_reset_wedged_on_remove;
module_param(m10_reset_wedged_on_remove, bool, 0644);
MODULE_PARM_DESC(m10_reset_wedged_on_remove,
    "Opt-in secondary bus reset of an isolated PEX8747 downstream port when a "
    "single Tesla M10 die wedges on remove (default: 0)");
```

It is consulted only in `nv_rs_remove()` (`pci_driver.c:895`), and only after the runtime teardown
has failed and `nv_rs_pci_fence_wedged_single()` has fenced the die. A refusal from the guard is
logged as a warning naming the die and the errno; it is never escalated to a panic.

### The topology gate

`nv_rs_m10_can_reset_single_die_bus()` (`pci_driver.c:808`) answers one question: is this the
only function on a dedicated PEX8747 Downstream Port secondary bus? It requires **all** of:

| Invariant | Test |
|---|---|
| Tesla M10 | `nv_rs_is_tesla_m10_pdev()`: vendor `0x10de`, device `0x13bd`, subsystem vendor `0x10de`, subsystem device `0x1160` (`pci_driver.c:100-104`) |
| Not a bridge | `!pdev->subordinate` |
| Dedicated downstream port | `bus->self` is a PCIe bridge of type `PCI_EXP_TYPE_DOWNSTREAM` |
| Sole device | `list_is_singular(&bus->devices)` **and** the first entry is `pdev` |
| No child buses | `list_empty(&bus->children)` |

The PEX8747 layout this models is `44:00.0`, `45:00.0`, `46:00.0`, `47:00.0` — four dies, each on
its own downstream port secondary bus. A root port, an upstream bridge, a shared secondary bus, or
a bus with any sibling device fails the gate with `-EXDEV`.

### The quiescence gate

`nv_rs_m10_try_reset_wedged_die_bus()` (`pci_driver.c:836`) then requires full quiescence before
touching the bus:

| Condition | Failure |
|---|---|
| `nv_rs_pdev_is_aer_fenced(pdev)` (`pci_driver.c:450`) | `-EBUSY` |
| Not disconnected, config read succeeds and is not `0xffff` | `-EBUSY` |
| `PCI_COMMAND_MASTER == 0` | `-EBUSY` |
| `PCI_EXP_DEVSTA_TRPND` clear (and not `0xffff`) | `-EBUSY` |
| `!nv_rs_rmapi_has_active_clients(pdev)` | `-EBUSY` |

`nv_rs_rmapi_has_active_clients()` (`kernel-open/nvidia/rmapi_node.c:1688`) is the client-side
half. It walks the RMAPI GPU node table under `nv_rs_rmapi_lock` and reports *active* if, for the
node matching `pdev`:

- the node's `active_io_vmas` counter is greater than zero, **or**
- any open device file in `nv_rs_rmapi_open_devices` belongs to that GPU index.

The `active_io_vmas` counter is new. It is an `atomic_t` on the GPU node
(`rmapi_node.c:147`), incremented and decremented in the VMA open/close hooks
(`rmapi_node.c:1288-1303`) and on the `mmap` path (`rmapi_node.c:1410-1411`). The node is
reached from the VMA through `vma->vm_private_data = node`, set at `rmapi_node.c:1394`. The
existing per-file counter tracks the `file`; the new per-node counter survives VMA splits and
fd-close, which is what the reset guard needs — a client that closes its fd while leaving a
mapping alive must still block the reset.

The file-level `active_io_vmas` on `struct nv_rs_rmapi_file` (`rmapi_node.c:122`) is unchanged.
`nv_rs_rmapi_release()` additionally clears `file->private_data` before freeing the context
(`rmapi_node.c:980`), so a VMA whose `vm_file` still points at a released file reads a null
context rather than freed memory.

### The reset and the restore

`pci_reset_bus(pdev)` is issued at `pci_driver.c:858`, and only after every gate above has
passed. On success the sequence is: `pci_restore_state(pdev)` (`pci_driver.c:866`) to restore the
saved PCI configuration; `nv_rs_m10_disable_io_bar5(pdev)` (`pci_driver.c:867`) to restore the
BAR5 I/O quirk; `pci_clear_master(pdev)` (`pci_driver.c:868`); and a defensive re-read of
`PCI_COMMAND` that re-clears `MASTER` if it came back (`pci_driver.c:869-872`).

The `PCI_COMMAND_MASTER == 0` state is preserved across the reset: the die comes back fenced, not
live.

### Sibling isolation

`pci_reset_bus()` resets the secondary bus of the upstream bridge, so a mis-scoped call would
reset every die behind that bridge. The topology gate is what prevents that: each M10 die sits on
its own PEX8747 Downstream Port secondary bus, so resetting one die's bus does not reach dies
`1..3` on the adjacent downstream ports. The offline suite asserts this directly by counting
`bus_resets` on the sibling buses and requiring it to stay at zero.

---

## Offline verification

### The harness

`tools/test_m10_aer.sh` is the repeatable entry point. It is a POSIX shell script that runs
cleanly on Linux (`x86_64`, `arm64`) and on macOS, and it performs **no hardware access**. It:

1. Syntax-checks six production C files with
   `-std=c11 -Wall -Wextra -Werror` (plus `-Wno-unused-function`, `-Wno-unused-parameter`,
   `-Wno-format`).
2. Builds and runs three test binaries from `tests/pci-aer/`.

The include path is `-I tests/pci-aer/include -I kernel-open/nvidia`. The mock layer in
`tests/pci-aer/include/linux/nv_rs_aer_mock.h` supplies the kernel primitives the production
files call, including `pci_wait_for_pending_transaction()`,
`pci_read_config_word()`, `pcie_capability_read_word()`, `pci_reset_bus()`,
`pci_dev_is_disconnected()` and `kthread_create()` / `kthread_stop()`.

### Reported totals at `f4f9d4e`

| Suite | Source | Result |
|---|---|---|
| `-fsyntax-only`, 6 production C files | `tools/test_m10_aer.sh` | **6/6 PASS, 0 warnings** |
| `m10_aer_tests` (links the real `uvm_node.c`) | `tests/pci-aer/m10_aer_tests.c` | **439/439 PASS** |
| `rmapi_aer_tests` | `tests/pci-aer/rmapi_aer_tests.c` | **193/193 PASS**, 465 lock-order events verified acyclic |
| `owner_lifetime_tests` | `tests/pci-aer/owner_lifetime_tests.c` | **169/169 PASS**, scenarios 1a / 1b / 2a / 2b / 3 |
| Host PCI fixtures (`x86_64`) | `src/nvidia/kernel/pci-fixtures.c` + `tests/pci-mock/ffi.c` | **252/252 PASS** |
| **Total** | | **1,053** |

Both `arm64` and `-arch x86_64` builds are covered; the host PCI fixture suite is `x86_64`-only.
All three test binaries report `physical_device_access: false` in their JSON summary.

### Reported totals at `a8e43af` — the published pin

The branch has since advanced. Three Phase 3 commits and four review commits landed on it, one
of which (`10a1f0b`) dropped `-Wno-format` from the build and another (`a8e43af`) made the gate
pass under gcc as well as clang. A fourth test binary joined the suite. These totals were
**measured at `a8e43af`**, not carried forward:

| Suite | Source | Result |
|---|---|---|
| `-fsyntax-only`, 6 production C files | `tools/test_m10_aer.sh` | 6/6 PASS, 0 warnings, `-Wno-format` removed |
| `m10_aer_tests` | `tests/pci-aer/m10_aer_tests.c` | **439/439 PASS** |
| `rmapi_aer_tests` | `tests/pci-aer/rmapi_aer_tests.c` | **193/193 PASS**, 465 lock-order events verified acyclic |
| `owner_lifetime_tests` | `tests/pci-aer/owner_lifetime_tests.c` | **169/169 PASS**, scenarios 1a / 1b / 2a / 2b / 3 |
| `p3_pex_lifecycle_tests` (new, Phase 3) | `tests/pci-aer/p3_pex_lifecycle_tests.c` | **125/125 PASS** |
| Host PCI fixtures (`x86_64`) | `src/nvidia/kernel/pci-fixtures.c` + `tests/pci-mock/ffi.c` | **252/252 PASS** |
| **Total** | | **1,178** |

Measured on x86_64 Linux (gcc 14.2.0, rustc 1.100.0); the AER suite also runs unchanged on
macOS and arm64. Every binary reports `physical_device_access: false`. The host fixture suite
remains `x86_64`-only — it compiles `pci-fixtures.c`, which uses the x86 `sfence` instruction,
so it does not build on arm64.

The `owner_lifetime_tests` binary names its covered scenarios explicitly:
`1a_normal_rmapi`, `1b_normal_non_rmapi`, `2a_refused_with_rmapi`,
`2b_refused_without_rmapi`, `3_startup_and_idempotency`.

### What the lock-mask assertion actually proves

`rmapi_aer_tests.c` maintains a `lock_mask` and a `lock_events` counter, incremented on every
lock acquisition. The mock's `pci_wait_for_pending_transaction()` calls a hook that asserts
`(lock_mask & (LK_MMAP | LK_AER | LK_RMAPI | LK_PCI | LK_IMMAP)) == 0`, with the comment that
`pci_wait_for_pending_transaction` sleeps and must never run under any driver or mm lock.

Across **465 lock events**, the assertion held — that is, every drain call was made with no
driver lock and no mm lock held. This is the mechanical evidence for the "sleeping-safe" property
of Delta B, and it is the property that would otherwise be a comment in the source. The companion
assertion `nv_mock_on_sync_irq()` applies the same rule to `synchronize_irq()`.

### Limits of the harness

- The mock's `pci_wait_for_pending_transaction()` returns success or failure according to the
  mock's own `cfg_devsta` state and a `trpnd_clear_on_wait` flag. It does **not** model real
  PCIe transaction latency, so the suite proves the *ordering and locking discipline* of the
  drain, not that a real GM107 `TRPND` bit clears in the expected time.
- The suite proves the guard's **decision logic** — the `-EXDEV` / `-EBUSY` verdicts, the
  sibling `bus_resets == 0` counter, and the retained-reference accounting — not that a real
  `pci_reset_bus()` on a PEX8747 recovers a wedged die.
- The 252 host PCI fixture checks were, at `f4f9d4e`, reported from the earlier Phase 2
  verification pass: the consolidation commit recorded that they were **not re-run at commit
  time**, so the 1,053 total was the sum of two sets, one re-verified immediately before the
  commit and one carried forward. **They have since been re-run** at `a8e43af` and still report
  252/252, which is why the published total is now 1,178 rather than 1,053.

---

## Hardware verification status

**None.** The following were *not* done for any part of this work:

- No Tesla M10 was powered, probed, fenced, reset or removed.
- No `/dev/nvidia*` node was opened.
- No `rmmod`, no PCI hot-remove, no AER error injection was performed.
- No `pci_reset_bus()` was issued against a real PEX8747 downstream port.
- No `TRPND` bit was observed on real hardware.

Consequently, the following remain **unverified on hardware**:

| Item | Status |
|---|---|
| That the ownership invariant actually prevents the 2a / 2b use-after-free | Unverified on hardware; argued from source `[A]` |
| That a real `TRPND` bit drains within the expected window after `PCI_COMMAND_MASTER` is cleared | Unverified on hardware |
| That `pci_wait_for_pending_transaction()` returns success on a real PEX8747 downstream port | Unverified on hardware |
| That `pci_reset_bus()` on a real PEX8747 downstream port leaves the three sibling dies usable | Unverified on hardware; the sibling-isolation assertion is against the mock `[O]` |
| That the `0xffff` link-down early return matches real D3cold / link-drop behaviour | Unverified on hardware |

The `m10_reset_wedged_on_remove` parameter being off by default is consistent with this status:
the reset path is reachable only by an explicit operator opt-in.

---

## Residual risk and open items

- **The refused-stop path leaks by design.** A `runtime_stop_failed` owner holds its module and
  PCI references for the lifetime of the module load. This is the safe choice, but a module that
  has seen one refused stop can never be unloaded cleanly without a reboot.
- **`nv_rs_rmapi_has_active_clients()` is a snapshot.** It takes `nv_rs_rmapi_lock` and reads two
  counters / a list. A client that opens a new mapping immediately after the check returns will
  not be seen. The guard is a fail-closed approximation, not a proof of quiescence. `[I]`
- **The topology gate models one switch layout.** It assumes each M10 die owns its own PEX8747
  Downstream Port secondary bus. A different layout — two dies behind one downstream port, say —
  would be rejected with `-EXDEV`: the intended fail-closed behaviour, but the reset path is
  unavailable there.
- **`PCI_EXP_DEVSTA` read failure is not a blocker.** In the UVM gate, a failed
  `pcie_capability_read_word()` falls through to "stopped" rather than "not stopped". The drain
  helper, by contrast, treats a `0xffff` config read as "nothing to drain". Both are documented
  above; they are the same assumption at two sites.

---

## Provenance

**Source analysis.** *Phase 2 C-shim post-`6a91ef8` deltas verified (1,053 offline checks)* —
internal sections **§1–§2** of the project's offline coordination report, read together with the
committed Phase 2 C shim itself. The deltas were authored and verified offline on **2026-12-04**
(report updated 21:20 CST) and consolidated into commit
`f4f9d4ebcd9611126fedc92e753c0ba01e50a8f8` on **2026-12-05**. This document was written
2026-12-05.

**Scope of the underlying work.** Offline static review and mock-based host testing of the C
kernel shim. No GPU was powered, probed, fenced, reset or removed; no `/dev/nvidia*` node was
opened; no `rmmod`, PCI hot-remove or AER error injection was performed; no real
`pci_reset_bus()` was issued against a PEX8747 downstream port; and no `TRPND` bit was observed on
real hardware. The Phase 2 change itself touches only `kernel-open/nvidia/` and `tests/pci-aer/`,
with no Rust-side (`src/`) modification — that remains true of Phase 2, but **not** of the branch
as published: the three Phase 3 commits that followed add Rust under `src/nvidia/`, which is why
`kernel/phase2/` now carries a `src/` subtree.

**Re-verification for this document.** Every function name, line number, register value,
constant and module-parameter semantic quoted above was re-read directly from the committed tree
at `f4f9d4e` (`git show`, file reads only — no checkout, no commit, no working-tree change). Line
references are against that committed tree, not against any working-tree state.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver · `[O]`
observed in a log or run artifact, including offline test-suite output · `[A]` static analysis —
reasoning over source or structure, not executed · `[D]` decompiler pseudocode · `[E]` executed
original instructions (emulation / oracle) · `[S]` source reading — the cited text was read
directly · `[I]` inference — this document's own reasoning, not established by any source.

Markers in this document were applied during writing; the underlying report states its results
without a marker taxonomy. Where the report asserted a conclusion — for example that the ownership
invariant "closes" the 2a / 2b use-after-free — that assertion is carried here as `[A]`, because
it is a source-level argument and no reproduction is recorded.
