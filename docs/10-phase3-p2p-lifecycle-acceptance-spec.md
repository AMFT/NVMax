# Phase 3 — Peer-to-Peer / Remap Lifecycle Acceptance Specification

Phase 3 defines the lifecycle contract for cross-GPU BAR remaps in the Maxwell port: how a
remapped route is torn down when its owner dies, how an explicit sweep reclaims dead routes,
how a crash journal is replayed safely, and how a worker failure is acknowledged fast enough
to avoid a two-second stall.
Eight acceptance criteria, `P3-AC1` through `P3-AC8`, are specified below.
The criteria are derived from a reference peer-transport substrate and from the GM107 MMU v1
page-table encoding; the routing and peer-identity facts they rest on are stated in
§2 so an implementer does not have to re-derive them.
**None of these criteria has been exercised on hardware.** The offline scaffolding and its unit
tests now exist and are committed — see §1 — but every result they produce is mock-based.

---

## 1. Scope and status

### What is approved

The Phase 3 work is approved in scope as:

> Build the Phase 3 C/UVM offline peer-route and PEX8747 ACS/multicast lifecycle scaffolding plus
> the `P3-AC1..8` offline unit tests, in the Phase 2 working tree, under the same discipline as
> Phase 2: the work stays unstaged, is not committed or pushed by its author, and involves no
> hardware.

Approved 2026-12-05. The deliverable is therefore **offline scaffolding plus offline unit
tests** — the acceptance criteria in this document are the specification those tests must
satisfy.

The approval terms above describe how the work was to be *authored*. It has since been committed
and published: three commits (`be26bbd`, `14ad4f7`, `c9739a7`) on the Phase 2 working branch,
followed by four review commits, all exported under `kernel/phase2/`. The "stays unstaged, is not
committed or pushed by its author" clause no longer describes the current state.

### Status of this document

| Item | State |
|---|---|
| `P3-AC1`..`P3-AC8` | Specified, below |
| Offline scaffolding | **Committed** — `be26bbd` (peer PTE), `14ad4f7` (peer routes), `c9739a7` (PEX8747 ACS/multicast); published in `kernel/phase2/` |
| Offline unit tests | **Committed** — `tests/pci-aer/p3_pex_lifecycle_tests.c`, 125 checks passing at `a8e43af` |
| Hardware validation | Not approved, not performed |

The new suite names `P3-AC8` explicitly (automatic single-die wedge detach) and its header
describes coverage of the PEX8747 ACS relax lease, the `< 1 TiB` multicast group lifecycle and
2× M10 switch isolation. **This document does not establish that `P3-AC1` through `P3-AC7` are
covered** — the criteria remain the specification, and a reader should check the test source
rather than assume one suite satisfies all eight.

### Where the criteria come from

The criteria are derived from an existing peer-transport substrate for NVIDIA 580.178.04, by
reading its route-lifecycle patches and documentation:

| Artifact | Role in this specification |
|---|---|
| `580.178.04-qwen38-pte-lifecycle-cleanup.patch` | Post-retirement teardown hook (`P3-AC1`) |
| `580.178.04-qwen38-pte-reap-dead.patch` | Untrusted-input dead sweep (`P3-AC2`) |
| `580.178.04-qwen38-pte-rtx-peer-multiroute.patch` | Guarded restore and journal replay (`P3-AC3`) |
| `580.178.04-qwen38-pte-rtx-peer-pte-capacity.patch` | Route-lease binding (`P3-AC4`) |
| `docs/TRANSPORT.md` | Publish / acknowledge ordering, error-ack protocol, record budgets |
| `docs/INTERFACE.md` | Journal record types, restore outcomes, recoverability limits, route bounds |
| `docs/LESSONS.md` | 4 KiB-leaf constraint, the ack-must-be-peer-visible rule |
| `src/qwen38_route_journal.h` | Crash-safe journal format |
| `src/resident_cpu_mailbox_abi.cuh` | Mailbox slot layout, worker-count constant |
| `src/test_qwen38_daemon_peer_recovery.py` | Offline control-server behaviour |

---

## 2. Background — the GM107 MMU v1 facts the routing depends on

Phase 3's route table is keyed by a peer aperture, so the acceptance criteria below presuppose a
specific page-table encoding. These facts were established by reading the NVIDIA 580.178.04 UVM
sources for Maxwell (`uvm_maxwell_mmu.c`, `gm107/dev_mmu.h`, `uvm_mmu.c`), with three archived
copies whose SHA-256 digests were recomputed and matched.

### 2.1 Peer identifier and aperture encoding

| Field | Bits | Notes |
|---|---|---|
| `NV_MMU_PTE_ADDRESS_VID_PEER` | **31:29** | 3 bits; values `NV_MMU_PTE_ADDRESS_VID_PEER_0..7` — exactly 8 peer ids |
| `NV_MMU_PTE_ADDRESS_VID` | 28:4 | 25 bits, the peer / video address field |
| `NV_MMU_PTE_ADDRESS_SYS` | 31:4 | 28 bits, the system address field |
| `NV_MMU_PTE_ADDRESS_SHIFT` | `0xc` | 4 KiB granularity |
| `NV_MMU_PTE_APERTURE` | **34:33** | 2 bits: `0` VIDEO_MEMORY, `1` PEER_MEMORY, `2` SYSTEM_COHERENT_MEMORY, `3` SYSTEM_NON_COHERENT_MEMORY |

The structural consequence matters for every route record: bits 31:29 are the **top three bits of
the 28-bit system address field** in the system case, and are **reused as the peer id** in the
peer case. A peer aperture therefore addresses **2²⁵ × 4 KiB = 128 GiB per peer id**, with eight
ids available.

`make_pte_maxwell()` writes the peer id **only** on the peer branch, from
`UVM_APERTURE_PEER_ID(aperture)`; the aperture selector becomes `PEER_MEMORY` (value 1) and the
code asserts the aperture lies within `UVM_APERTURE_PEER_0..PEER_7`.

### 2.2 Three properties that constrain the route lifecycle

1. **The peer id is never programmed into a GPU.** It appears only in the page-table entry and in
   a software table at `g_uvm_global + 0x13a`. `uvm_gpu_retain_pcie_peer_access` has no direct
   callees — no RM call, no register write. `[A]`
2. **The peer id is direction-dependent.** `uvm_gpu_peer_aperture` indexes a table with a
   triangular pair index *and* a direction flag, so A→B and B→A receive different ids. `[A]`
   A route table that does not carry the direction in the key will alias.
3. **The stock driver never selects a peer aperture on this hardware.** `uvm_mem_gpu_physical`
   returns only aperture 9 (remapped framebuffer) or 11 (system memory), so the peer branch of
   `make_pte_maxwell` is unreachable from `mem_pte_maker`. `nvidia-smi topo -p2p r` reports `GNS`
   for every M10 pair — that is the RM layer's `GetP2PCaps` verdict, not a hardware limit. `[S]`

### 2.3 Address-space and page-table constraints

| Quantity | Value |
|---|---|
| VA bits | **40** (1 TiB) |
| Tree depth | 1 (depth 0 = PDE directory, depth 1 = PTE table) |
| Entry size | 8 bytes at both depths |
| Page sizes | 4K + 64K, or 4K + 128K, selected at runtime by big-page size |
| PTE system-aperture reach | 2⁴⁰ = 1 TiB (31:4, shift 12) |
| PTE video / peer-aperture reach | 2³⁷ = 128 GiB (28:4, shift 12), 128 GiB per peer id |
| PDE peer fields | `ADDRESS_BIG_VID_PEER` 31:29, `ADDRESS_SMALL_VID_PEER` 63:61 — **never written by UVM** |

`make_pde_maxwell()` emits only `APERTURE_BIG/SMALL` and `ADDRESS_BIG/SMALL_SYS` or `_VID`.
**Page tables themselves must live in system or video memory, never in a peer aperture**, even
though the hardware defines peer fields in the PDE. `[S]`

Largest page size is aperture-dependent: video mappings are clamped to
`gpu->mem_info.max_vidmem_page_size`, while system **and peer** mappings use the mode's big
page size.

Peer identity mappings are created **only** when
`gpu->parent->peer_copy_mode == UVM_GPU_PEER_COPY_MODE_VIRTUAL` and the peer has memory; the
size is `ALIGN_UP(peer->mem_info.max_allocatable_address + 1, page_size)`, asserted
`<= UVM_PEER_IDENTITY_VA_SIZE`, and the window base is
`gpu->parent->peer_va_base + UVM_PEER_IDENTITY_VA_SIZE * uvm_id_gpu_index(gpu_id)`.

### 2.4 PTE fields the writer always sets

`VALID` = 1 (bit 0); `PRIVILEGE` = 0 (bit 1); `ENCRYPTED` = 0 (bit 3); `LOCK` = 0 (bit 35);
`KIND` = `PITCH` (bits 43:36); `COMPTAGLINE` = 0; `READ_DISABLE` = 0 (bit 62); `VOL` (bit 32) =
`!(flags & UVM_MMU_PTE_FLAGS_CACHED)`; `READ_ONLY` (bit 2) and `WRITE_DISABLE` (bit 63) =
`(prot == UVM_PROT_READ_ONLY)`.

Unmapped and poison entries: `unmapped_pte_maxwell` returns 0 for 4 KiB pages, and
`VALID=0 | PRIVILEGE=1 | VOL=0` for big pages. `poisoned_pte_maxwell` is a read-only video PTE at
`0x1bad000000` with `PRIVILEGE` set; its comment states the impossible-address backup "will
trigger an interrupt starting with GM20x. On earlier GPUs the upper bits will be silently
dropped". GM107 is pre-GM20x, so **on GM107 only the PRIV violation identifies a bad PTE**.

### 2.5 The project's own encoder

`src/nvidia/src/uvm/mmu_v1.rs:108-110` encodes `((id & 7) << 29) | PTE_APERTURE_PEER` with the
25-bit vid mask. Its pinned vector

```
make_pte(Aperture::Peer(3), 0x0_8000_1000, ReadWrite, cached = true) == 0x0000_0002_6080_0011
```

reproduces the NVIDIA source semantics exactly: `0x6000_0000` (peer 3 at bit 29) + `0x800010`
(`0x80001000 >> 12 = 0x80001`, `<< 4`) + `0x2_0000_0000` (aperture 1 at bit 33) + `0x1` (VALID).

### 2.6 The 4 KiB-leaf constraint

The substrate's own lesson log records that **64 KiB leaves do not work** — the UVM query path
frees the big-page table before the PTE write. Every PTE restore in Phase 3 must therefore
enforce a 4 KiB leaf and reject 64 KiB big-page leaves.

### 2.7 A divergence that must not be conflated

The reference substrate does **not** use the peer aperture. It builds a **system-memory** aperture
PTE whose address field carries the owner GPU's BAR1 bus address as the requester sees it. That
depends on the requester's 1 TiB system-aperture reach and on the host's BAR1 layout — a live
PCIe fact.

Consequently: a pass on the substrate's remap path **does not** establish stock RM peer mapping.
The two are different code paths (the substrate's `UVM_GLM53_MULTI_PTE_REMAP`-style rewrite of a
PTE to a chosen physical PCIe address, versus the GM107 MMU v1 peer-id encoding described in
§2.1). **Both must be settled; neither implies the other.** `[S]` + `[I]`

---

## 3. Part I — Dead-VA cleanup and route-table reclamation (`P3-AC1`..`P3-AC4`)

### `P3-AC1` — Post-retirement VA-space teardown hook

**Requirement.** When a client that owns a remapped 4 KiB request leaves — by crashing
(`SIGKILL`) or by destroying its VA space without performing an explicit unroute — cleanup must
run **strictly after** page-table and RM VA-space retirement.

**Normative detail.**

1. The cleanup hook fires only once the owning VA space has reached `VA_SPACE_STATE_DEAD`. A
   VA space in state `INIT` or `LIVE` must be rejected by the hook.
2. Cleanup zeroes the route records owned by that VA space and drops the retained `va_space`
   references.
3. Across repeated crash loops, the route tables must return to **zero leaked slots**.

**Budgets under test.**

| Table | Capacity | Occupancy recorded |
|---|---|---|
| PTE record table | 512 entries | 141 records at mode 1; 360 records at mode 10, N = 4 |
| BAR1 owner table | 64 entries | 54 entries at mode 10, N = 4 |

**Note on the mode-10 figures.** A second, independent analysis of the same configuration
reports "54 of the module's 64 routes, 318 route pages and 42 request pages", and explicitly
warns against conflating the PTE record table with the module's route count. `318 + 42 = 360`,
which is consistent with a single PTE-record total split across two record classes — but no
source states that mapping. Treat **360** as the expected PTE-record total and confirm the split
against the substrate's accounting code before either figure is used as a hard threshold. `[I]`

**Why the ordering is load-bearing.** The hook runs after retirement precisely so that it cannot
free a page table that the dying client is still in the middle of tearing down. Running the
hook before retirement would race the client's own teardown.

### `P3-AC2` — Untrusted-input `REAP_DEAD` sweep

**Requirement.** An explicit `REAP_DEAD` operation must **ignore all caller-supplied addresses
and IDs**.

**Normative detail.**

1. The sweep selects records solely by the state of their retained `va_space`.
2. A record is reclaimed **only** when its retained `va_space` is `DEAD`.
3. A record whose retained `va_space` is `LIVE` must never be touched — **even if the PTE word
   currently reads `0x0`**.

**Why this is specified the way it is.** `0x0` is the value `unmapped_pte_maxwell` returns for an
unmapped 4 KiB page. A sweep that inferred liveness from the PTE word would treat a live worker
VA space as dead the moment a page happened to be unmapped, and would tear down a route that the
worker is still using. The retained `va_space` reference is the authoritative signal, not the
page-table word. `[I]`

**Acceptance implication.** The sweep's input is therefore untrusted by construction: passing an
address, an id, or nothing at all must produce the same reclaim set.

### `P3-AC3` — Surviving-peer guarded `RESTORE` and crash-journal replay

**Precondition.** Resident M10 worker VA spaces remain `LIVE` across a client crash. Two route
classes are affected:

| Route class | Target |
|---|---|
| `return_routes` | leader / RTX BAR1 |
| `agg_routes` | card-leader BAR1 `+0x28000` |

**Normative detail — the restore must satisfy all four of these, in this order.**

1. **Refuse while the client is alive.** Recovery is refused with `PEER_CLIENT_STILL_RUNNING`
   while the client PID is alive, or when `!clients_quiesced`.
2. **Park the workers before restoring PTEs.** Worker parking must precede any PTE write, so
   that no posted write can be issued through a half-restored BAR1 PTE.
3. **Replay the journal newest-first, under a compare-and-swap guard.** The write of
   `original_pte` happens **only if** the live 4 KiB leaf still equals `temporary_pte`. Only
   4 KiB leaves are permitted; 64 KiB big-page leaves are rejected.
4. **Finish the teardown only on a clean sweep.** Unmap the requester DMA, release the BAR1
   owners, and restore the per-worker row-gather bounds (`ple_reserved[1..2]`) **if and only if
   zero PTEs returned `FAILED`**.

**Failure handling.** On `FAILED`:

- latch `RECOVERY_FAILED`,
- keep the CPU mailbox mapped,
- block `STOP`.

**Recoverability asymmetry.** Requester-side records leave live in the **client's own** address
space and cannot be restored after the client dies. M10-side records can be restored only while
the daemon's services and the M10 page tables still exist; stopping the daemon first makes them
unrecoverable until a UVM reload. `STOP` is refused while a peer client is registered unless
forced.

**Known gap carried by this criterion.** The substrate's own interface notes record that
`RECOVER_PEER_CLIENT` does not yet restore `ple_reserved[1..2]`, because the route journal has no
record type for it. In the substrate this is tolerated because a stale size is still a true upper
bound and the affected words are read only by the row-gather mode. **This means "teardown is
complete" is not literally assertable for a crashed client** — only for a clean close. The
criterion's fourth clause above is therefore the *closure* of that gap, and an implementation must
either close it or state explicitly that it has not.

### `P3-AC4` — Native fd-bound route lease

**Requirement.** Bind cross-GPU BAR1 / multicast PTE remaps to an explicit kernel file-descriptor
lease, so that client death automatically quiesces dependent peer routes **before** the target
BAR1 and host apertures are unmapped.

**Normative detail.**

1. The lease is bound to the kernel fd that owns the remap.
2. On client death, the dependent peer routes are quiesced first; the target BAR1 and host
   apertures are unmapped only afterwards.
3. The remap key covers both route shapes:
   - `mmu_v1::Aperture::Peer(id)` — 37-bit / 128 GiB reach, 3-bit id `0..=7`;
   - `MapTarget::PeerWindow` — `< 1 TiB`.

**Why a lease rather than an explicit unroute.** `P3-AC1` and `P3-AC3` both describe what happens
after a client dies, which means the teardown path must be reachable without client cooperation.
An fd-bound lease makes the kernel the owner of that decision, so it fires on process death
rather than depending on a well-behaved client to issue an unroute. `[I]`

---

## 4. Part II — Worker error acknowledgments, mailbox reset and Phase 2 fence coupling (`P3-AC5`..`P3-AC8`)

### `P3-AC5` — Fast-fail error acknowledgement to the remote return slot

**Requirement.** On any worker bounds or header error (`exit_bits` in the range `512`..`16384`)
while `RTX_BAR1_RETURN` is active, write an error acknowledgement into the **remapped remote**
`Q38CpuMailboxSlot`.

**Normative detail — the write order is fixed.**

| Step | Field | Value |
|---|---|---|
| 1 | `status` | `1` |
| 2 | `worker` | `exit_bits` (the exact reason bits) |
| 3 | — | `__threadfence_system()` |
| 4 | `seq` | **last** |

The coordinator must wake immediately with sticky error `4` and the exact `exit_bits`, with
**zero** 2-second timeout.

**Why `seq` is written last.** Posted writes from one source to one destination arrive in order,
so a worker that observes the new `seq` also observes the body and the error bits. Writing `seq`
first would let the coordinator see a sequence advance while the error payload is still in
flight.

**The rule that must not be relaxed.** The acknowledgement goes to the **peer-visible slot**,
never to a local record. The substrate's lesson log records the failure this prevents: an early
row-gather mode acknowledged only in its local record, the peer waited 2 s for an acknowledgement
that went elsewhere, and every exit path now writes `status`, the exit bits and `seq` into the
peer-side slot.

**Greppable failure signatures already in use.**

| Class | `exit_bits` / sticky error |
|---|---|
| Mode 6 | `512` (config), `1024` (row) |
| Mode 7 | `2048`, `4096` |
| Mode 8 | `8192`, `16384` |
| Flag-versus-sequence mismatch | `11` |
| Reducer header mismatch | `12` |
| Leader / aggregation deadline | `64` |

### `P3-AC6` — Dual-slot `status` / `exit_reason` clear before `WAKE`

**Requirement.** On relaunch or `WAKE_WORKERS`, `status` and `exit_reason` must be zeroed in
**both** the host return memory **and** the direct / remapped `Q38CpuMailboxSlot` — **before**
`ready` is published.

**Normative detail.**

1. Both slots are cleared, not just the one the coordinator happens to read.
2. The clear happens before the `ready` publication, not after.

**Why the order is fixed.** A `ready` that is visible before `status` is cleared lets a coordinator
read a stale error from a previous epoch and treat it as current. Clearing only one of the two
copies leaves the same trap on whichever side is read second. `[I]`

### `P3-AC7` — Monotonic `seq`, `seq & 1` slot index, and reducer credit proofs

**Requirement.**

1. **Monotonic consumption.** Workers consume strictly `last + 1`, wrap-safe.
2. **Slot index derivation.** In pipelined mode 9, the two-slot index is derived from `seq & 1`.
3. **Credit proof.** Peer acknowledgements are held until the card-leader credit
   `token(seq, R)` proves slot `s` is free for `seq + 2`.
4. **Reducer mismatch surfacing.** Reducer flag / header mismatches are surfaced as sticky errors
   `11` and `12`.

**Consequence for the wait condition.** The receiver's wait condition is "all slots show
`seq ≥ expected`", wrap-safe. Workers always take `last + 1`; in mode 9 the doorbell may already
show `last + 2`, so an implementation that assumes a strict `+1` step at the consumer will stall
against a pipelined producer.

### `P3-AC8` — Phase 2 wedge / PEX8747 fence ↔ Phase 3 peer fault coupling

**Precondition, carried from Phase 2.** A fenced M10 die — one fenced by
`nv_rs_pci_fence_wedged_single()`, or card-wide by `nv_rs_aer_error_detected()`, with
`PCI_COMMAND_MASTER == 0` and `TRPND` drained — **cannot emit posted error-acknowledgement writes
over PCIe**. The acknowledgement required by `P3-AC5` is therefore unreachable on a fenced die.

**Normative detail.**

1. **Health polling must abort, not wait.** Peer and daemon health polling must translate
   `aer_fenced` / `io_fenced` on any participating die into an **immediate coordinator abort**. It
   must never spin on missing card-leader peer flags, and must never wait out a 2 s timeout.
2. **Restore across the fence.** A guarded `RESTORE` on the healthy surviving dies (`1..3` plus
   the requester) cleanly restores routes that point into the fenced die's BAR1.
3. **Restore inside the fence.** Routes inside the fenced die's own MMU must **skip BAR MMIO**
   (`aer_fenced == true`) and reclaim their software slots once `BME == 0 && TRPND == 0`.

**Why the two halves differ.** A route whose *target* is the fenced die's BAR1 can be restored by
writing into the surviving dies' page tables — the surviving dies are the writers, and they are
healthy. A route whose *page table* lives in the fenced die cannot be restored at all, because
the write would itself be a posted write to a fenced endpoint. The only safe action is to release
the software slot once the die is quiescent. `[I]`

**Coupling to Phase 2.** This criterion depends on the Phase 2 fencing state being observable
and authoritative. The relevant Phase 2 facts, all in the C kernel shim, are:

| Phase 2 fact | Location |
|---|---|
| `nv_rs_pdev_is_aer_fenced(pdev)` | `kernel-open/nvidia/pci_driver.c` |
| `nv_rs_pci_fence_wedged_single(pdev)` | `kernel-open/nvidia/pci_driver.c` |
| `nv_rs_aer_error_detected()` — card-wide fence | `kernel-open/nvidia/pci_driver.c` |
| `PCI_COMMAND_MASTER == 0` after fencing | `kernel-open/nvidia/pci_driver.c` |
| `TRPND` drained before the die is declared quiescent | `kernel-open/nvidia/pci_driver.c` |
| `nv_rs_uvm_maxwell_stopped()` — the UVM-side quiescence gate | `kernel-open/nvidia/uvm_node.c` |

---

## 5. What these criteria do **not** establish

The following remain open and are **not** settled by any criterion in this document.

| Open question | Why it is not settled here |
|---|---|
| Which big-page mode GM107 actually runs (64 KiB vs 128 KiB) | RM decides at runtime; it fixes the index bits, the table sizes and the peer mapping page size. Affects the 4 KiB-leaf constraint in `P3-AC3` |
| The peer ids actually allocated for the M10 pairs, and whether any are allocated at all | Runtime table at `g_uvm_global + 0x13a`, direction-dependent; stock reports `GNS` |
| `peer_copy_mode` on the target system | If it is not `VIRTUAL`, peer identity mappings are never created and the 1 TiB windows stay empty |
| Whether a peer-aperture PTE produces working M10↔M10 traffic | A live PCIe fact; not answerable offline |
| The VA range the resource manager actually grants the M10's UVM VA space | Whether the full 40-bit tree is usable |
| `max_vidmem_page_size` on the card | Whether video mappings are clamped below the mode's big page size |
| GM107 vs GM20x poison behaviour | Upper address bits are silently dropped pre-GM20x, so only the PRIV violation identifies a bad PTE on GM107 |
| Whether a pass on the substrate's remap path implies stock RM peer mapping | Different code paths — see §2.7 |

Every item above is a hardware fact. None of them can be closed by an offline unit test.

**Residual design risk in the specified criteria** — this document's own reasoning, marked `[I]`:

- **The `P3-AC3` CAS guard is advisory, not atomic across the restore.** It compares the live
  leaf against `temporary_pte` before writing `original_pte`. A writer that changes the leaf
  between the read and the write is not prevented by the guard itself; the guard only makes the
  common race detectable.
- **The `P3-AC2` "ignore all caller-supplied addresses and IDs" rule removes the only useful
  scoping mechanism.** A caller cannot request that a specific dead route be reclaimed
  immediately. That is the intent, but it means reclamation latency is bounded by the sweep, not
  by the caller.
- **`P3-AC8`'s split between "restore across the fence" and "reclaim inside the fence" requires
  the implementation to know, per route, whether the route's *page table* or its *target* is the
  fenced resource.** A route table that records only the target cannot make that distinction.
- **The `P3-AC6` dual clear depends on both slot copies being reachable.** If the remapped slot
  is unreachable because the remap has already been torn down, the "before `ready`" ordering
  cannot be enforced against it.

---

## Provenance

**Source analysis.** *Phase 3 `m10dis` lifecycle acceptance spec (`P3-AC1`..`P3-AC8`)* — internal
sections **§3–§4** of the project's offline coordination report, read together with *GM107
Maxwell MMU v1 — peer ID bit field and address bounds* (internal section **Phase 3 (offline)**,
prepared **2026-12-04**) and the Phase 3 scope approval dated **2026-12-05**. This document was
written 2026-12-05.

**Scope of the underlying work.** Offline reading of the NVIDIA 580.178.04 UVM sources for Maxwell
(`uvm_maxwell_mmu.c`, `gm107/dev_mmu.h`, `uvm_mmu.c`, three archived copies with SHA-256 digests
recomputed and matched), of the reference peer-transport substrate's route-lifecycle patches and
documentation, and of the committed Phase 2 C shim. No repository was edited, no hardware was
accessed, no clock was changed, and no hardware experiment was started. The GM107 analysis also
cites, without re-verifying, a prior instruction-level reading of the closed `nvidia-uvm` module
(`SHA-256 cfb887ea…49c6`), because the module binary was not present on the analysis machine;
those citations are marked `[A]` and are distinct from the `[S]` source reading.

**Re-verification for this document.** The Phase 2 symbols referenced by `P3-AC8` were re-read
directly from the committed tree at `f4f9d4e` (`git show`, file reads only — no checkout, no
commit, no working-tree change). The MMU bit positions, address bounds and PTE field semantics in
§2 are reproduced from the cited analysis and were not independently re-derived.

**Note on the branch advancing.** That re-verification was performed against `f4f9d4e`. The branch
has since moved to `a8e43af`, and five of the Phase 2 C-shim files changed on the way
(`gpu_owner.c`, `pci_driver.c`, `pci_driver.h`, `rmapi_node.c`, `uvm_node.c`). Symbol names and
line references quoted in this document were not re-checked against the published tip.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver · `[O]`
observed in a log or run artifact · `[A]` static analysis — reasoning over structure, not
executed · `[D]` decompiler pseudocode · `[E]` executed original instructions (emulation /
oracle) · `[S]` source reading — the cited text was read directly · `[S†]` prior source study,
cited but not re-verified here · `[I]` inference — this document's own reasoning, not established
by any source · `[R]` a fact relayed from another party rather than independently derived.

No relayed fact is used in this document except where explicitly labelled. The criteria in §3 and
§4 are derived from the reference substrate; the residual-risk and "does not establish" items in
§5 is this document's own reasoning, marked `[I]`, and identifies what would settle each item.
