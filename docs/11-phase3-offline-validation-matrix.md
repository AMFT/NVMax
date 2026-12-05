# Phase 3 — Offline Validation Matrix

This document specifies a validation matrix for peer-to-peer traffic across the Tesla M10
PEX8747 switch fabric, and states precisely which rows are executable today.
**The eligibility half of the matrix is executable and does not need a driver change or a
switch-setting change. The routing half is not executable as written, for a structural
reason rather than an incidental one: every peer-write path in the reference substrate depends
on a patched `nvidia-uvm` that is not present on the target host.**
The reference substrate's topology discovery **does not fit the target host's topology as
written**; that is a finding, not a tuning problem.
No row in this matrix has been executed. The cross-card and P40 cases are listed separately as
**unverified**.

---

## 1. Bottom line

1. **The substrate's discovery layer does not fit the target topology.** The substrate's primary
   discovery tool requires a **PEX8748** above every M10 group's PEX8747 upstream, requires the
   requester GPU to be the **single** non-M10 NVIDIA display-class device, and requires every
   group to hang off the **same** outer switch upstream. The target host has **no PEX8748**,
   **two PEX8747s on different root ports**, and **two P40s**. All three checks fail, in that
   order. `[S]`
2. **One eligibility instrument does fit the target host unchanged.** The collective-topology
   discovery script groups by GPU **serial**, needs no 8748 and no requester GPU, and by its own
   documentation "never writes PCI configuration, maps BARs, loads a module, or changes GPU
   state". It finds the nearest common PEX8747 and each GPU's downstream port from live parent
   chains, and walks the extended-capability list from `0x100` for Multicast ID `0x0012` — never
   at an assumed offset. The `44–47` group is exactly its expected shape: one serial, four GM107,
   one PEX8747 upstream. `[S]`
3. **The routing half is gated on a driver change, and that gate is closed.** The substrate's
   transport documentation states that CUDA offers no peer access between the RTX and the M10s,
   so an RTX kernel cannot simply store into M10 memory; a patched `nvidia-uvm` adds a guarded
   operation that rewrites a GPU page-table entry. Five patches are built by
   `transport/driver/build-uvm.sh` to an expected srcversion
   `38263E1067A39300ABB966D` and swapped in by `transport/driver/swap-uvm.sh`. Both helper
   modules (`rtx_mc_dma_map.ko`, `m10_qwen_mc_wc6.c`) are kernel modules too. **No substrate
   component moves a peer byte without a module or UVM change.** The patched `nvidia-uvm` is
   **not present on the target host** `[R]` — relayed 2026-12-04 — so the routing rows need it
   built *and* swapped in, both of which are driver changes. The routing rows are therefore
   specified and **gated, not run**. `[S]` + `[R]`
4. **The eligibility rows and every offline row are unaffected** by that gate: none of them
   touches a module. `[S]`

---

## 2. The relayed topology and the three tiers it creates

**Evidence class `[R]` — relayed, not independently re-derived, and not read from any traffic
capture.** `[R]` covers facts relayed from another party; it is deliberately distinct from `[S]`
(source reading), `[O]` (run artifact) and `[I]` (inference). Each relayed fact is named at its
use.

| Relayed fact | Consequence |
|---|---|
| `44–47` share one PEX8747 | Same switch, same root port → **intra-switch** tier |
| `4a–4d` share another PEX8747 **on a different root port** | **Cross-root-port** tier; a TLP between the two must traverse the root complex |
| Both P40s are on `pci0000:00` | **Root-complex** tier; not behind either PEX8747 |

**Unknown, and deliberately not guessed:** whether `44–47` / `4a–4d` denote **device numbers on
a shared bus** or **bus numbers**. Both readings are consistent with the relayed text, and they
imply different parent chains. Matrix row **A0** resolves it from live sysfs rather than from
assumption. `[I]`

---

## 3. Topology eligibility versus measured routing

This distinction is the core of the matrix, and the substrate already states its own version of
it. The substrate's multicast report template says of a passing RTX bus-address run:

> *"A passing RTX bus-address mode demonstrates RTX-originated writes to the PEX ingress PCI bus
> apertures under the temporary local-route ACS configuration… Matching CPU BAR1 views prove
> multicast delivery to the 4 or 24 VRAM BAR views tested; **they do not prove resident worker
> kernels consumed these scratch bytes or that vLLM switched ingress away from the CPU.**"*
> (`run_qwen38_rtx_pex_multicast.sh:199`)

| | **Topology eligibility** | **Measured routing** |
|---|---|---|
| Question | May this transaction use the peer path at all? | Did it actually stay inside the switch? |
| Established by | Config-space and capability reads; BAR / bridge-window arithmetic; register identity | Traffic observation, or a measured contrast against a known-bounced arm |
| Instruments in the substrate | `discover_m10_collective_topology.py`, `check_qwen38_mc_premap.py`, `pex_group_config.py regs()`, the ACS identity gate in `run_qwen38_rtx_local_acs_trial.sh:56-70` | **None.** No upstream-link counter, no TLP trace |
| Needs hardware? | No (read-only), except root config reads past 64 B for the ECAP walk | Yes |
| Fails how | A predicate or an arithmetic check | A byte arrives correctly **and** the path is indistinguishable from a bounced one |

**The decisive gap: nothing in the substrate measures upstream link traffic.** Clearing ACS proves
the redirect bits are clear; it does not prove where the TLP went. That is why §6.3 specifies a
contrast arm instead of an absence-of-evidence claim.

---

## 4. Matrix A — dies 44 and 45, both directions, with a host-staged control

`44→45` and `45→44` are **unicast same-switch** cases. They do **not** need the PEX8747
Multicast capability, which is a 1→4 mechanism. They need a remapped requester PTE pointing at the
peer's BAR1 bus address, plus ACS request/completion redirect cleared on the two downstream ports
involved.

| ID | Step | Instrument / source | Gate | Pass criterion |
|---|---|---|---|---|
| **A0** | Resolve the relayed tokens to real BDFs and parent chains | `discover_m10_collective_topology.py` (read-only) | none — **eligibility only** | Two groups, one serial each, 4 GM107 per group; each group's nearest common PEX8747 identified; per-GPU downstream port identified. **Also settles the `44–47` device-versus-bus ambiguity** |
| **A1** | Read switch and endpoint identity | `pex_group_config.regs()` / `r16` (read-only) | none | Upstream and all four downstream ports are `10b5:8747`, class `0x060400`; each GPU is `10de:13bd` |
| **A2** | Locate the Multicast capability (needed for the later 1→4 case, recorded here) | `pex_group_config.mc_cap()` — ECAP walk from `0x100` | root config read past 64 B | **Exactly one** capability with ID `0x0012`; `find_multicast_capability` returns a single offset, not `"requires-root-read"` and not "found N times" |
| **A3** | Establish a 64 KiB ingress window | `prepare_six_m10_groups.py` logic (`:25-30`) — but see §8, it is 6-hardcoded | none | A 64 KiB-aligned gap inside the group's prefetchable bridge window that overlaps **no** endpoint resource (`collision_check`) |
| **A4** | Read the peer BAR1 range | sysfs `resource` row 1 | none | BAR1 present, and the intended target offset is 64 KiB-aligned and contained (the check `pex_group_config.py:193-195` performs) |
| **A5** | Read the ACS words, **without changing them** | `setpci -s <bdf> ECAP_ACS+2.w` and `ECAP_ACS+6.w` | none | Capability identity `b701`; record the original control words. **Eligibility only** |
| **A6** | Byte-correctness payload shape | row-gather shape from `pci_cluster_exchange.cuh` | none | 160-byte rows copied as 32-bit words, ≤ 64 rows per worker, owner in bits 40+, `PCI_CLUSTER_ROW_GATHER_MAX_ROWS` = 508. **No arithmetic** — see §6.1 |
| **B1** | Direction **44 → 45** | requester PTE on 44 → 45's BAR1 bus address | **gated: patched UVM** | See §6.1–§6.4 |
| **B2** | Direction **45 → 44** | requester PTE on 45 → 44's BAR1 bus address | **gated: patched UVM** | Symmetric to B1; the direction is carried in the emitted record (§6.1) |
| **C1** | **Host-staged control** | CPU moves the identical payload through pinned host memory | none | Byte-identical to B1/B2's destination bytes; supplies the no-P2P correctness reference and the latency baseline |
| **C2** | **Bounce positive control** — ACS `RR`\|`CR` **restored** to the A5 originals, same requester / target / payload | `setpci` restore path, `run_qwen38_rtx_local_acs_trial.sh:99-110` | **gated** | This is the arm that makes "no host bounce" measurable. See §6.3 |
| **D1** | Clean teardown | `q38_peer_route_tool scan`, journal, `pex_group_config restore`, ACS restore | **gated** | See §6.4 |

**Order matters and is not negotiable.** `pex_group_config.apply` disables every port's control
word first, writes the five 64-bit registers, **verifies the disabled-state readback before
enabling anything**, enables egress ports, and enables the upstream port **last**
(`:204-216`). The ACS wrapper re-reads every saved word immediately before the first mutation and
aborts if any changed (`run_qwen38_rtx_local_acs_trial.sh:91-96`).

**Precision note on "no hardware".** Rows **A0–A5** are read-only with respect to the machine —
no traffic, no mutation, no module — but they still require a live sysfs and a config-space
reader. They are *hardware-window* rows, not *no-hardware* rows. The genuinely no-hardware rows
are **O1–O4** in §7. Rows **A0–A5** are listed in §7 as well, under O5, because they need no
driver change and no switch-setting change.

---

## 5. Which rows are affected by the substrate mismatch

Three of the substrate's discovery requirements fail against the target topology, and they fail in
a fixed order because the two-P40 check is a flat scan of the device list **before** any topology
reasoning — so *where* the second GPU sits is irrelevant:

| Requirement in the substrate | Target host reality | Consequence |
|---|---|---|
| A PEX8748 above every group's PEX8747 upstream (`qwen38_pci_discover.py:73`) | None | Refused with `'expected 0x10b5:0x8748'` |
| Exactly one non-M10 display-class device (`qwen38_pci_discover.py:64-67`) | Two P40s | Refused with `'exactly one non-M10'` |
| Every group under the same outer switch upstream (`qwen38_pci_discover.py:86-88`) | Two PEX8747s on different root ports | Refused with `'outer switch'` |

This is the "does not fit as written" finding. The remaining size mismatches — 6 groups versus 2,
4 receivers per group, 24 workers versus 8, 6-card leader aggregation — are quantified in §8.

---

## 6. The four proof obligations

### 6.1 Proof of byte correctness

**Do not use a token hash.** The substrate's lesson log states: *"Token hashes don't tell you whether
a change hurt. Identical runs produce different logits, because the RTX kernels (attention in
particular) aren't reduction-order deterministic… Comparing runs by their LM-head logprob jitter
against a floor of identical repeats does work."* A transport test must compare **payload bytes**,
not model output.

Use **row gather** (mode 6) as the probe, because it performs no arithmetic at all: it copies
`PCI_CLUSTER_ROW_BYTES = 160` B rows as 40 32-bit words from the worker's own table into the result
record, and writes the same words to the peer's slot. There is no summation order to be ambiguous
about. `[S]`

Four independent checks, all already implemented in the substrate:

1. **Bit-exact element compare, on device.** `retained_verify_result`
   (`bench_qwen38_rtx_m10_retained_roundtrip.cu:245-282`) compares
   `__float_as_uint(observed) != __float_as_uint(expected)` per element — an integer compare, not a
   tolerance — accumulates a mismatch count atomically, and verifies every padding word beyond
   `H_ELEMENTS` equals `RETAINED_PAD`. Pass = mismatch count 0. `[S]`
2. **Independent full CPU comparison afterwards.** The same file's comment at `:243-244`:
   *"RTX checks every returned element on-device and retains every result epoch for an independent
   full CPU comparison after the exchange loop."* On-device agreement alone is not the proof; the
   retained history compared on the CPU is. `[S]`
3. **Sequence + payload + guard word.** `verify_owner_mailbox` (`:1017-1031`) throws on
   `actual[0] != seq`, then `std::memcmp` on the whole payload, then reads a **guard word** at
   `TARGET_OFF - sizeof(NvU32)` — which catches an overrun into the region below the target, not
   just corruption inside it. `[S]`
4. **Count cross-check.** `direct->gate` carries the owned-row count as raw bits so the receiving
   side can cross-check it (`pci_cluster_exchange.cuh:22`; `docs/INTERFACE.md:131`, "counts
   cross-checked"). A byte-perfect transfer of the wrong number of rows is still a failure. `[S]`

**Direction must be in the record.** The emitted line already carries it (`:1078`):

```
TX_SAMPLE,transport,cpu_bar1,phase,<warmup|measured>,direction,<label>,seq,<n>,
payload_bytes,<n>,control_bytes,4,store_sfence_us,<x>,receiver_check,PASS
```

B1 and B2 must use distinct `direction` labels, or "both directions" is not demonstrable from the
log. `[S]`

### 6.2 Sequence acknowledgement

The protocol is fixed in source and has one hard-won rule. `[S]`

- **Publish order: body first, `seq` last.** *"Posted writes from one source to one destination
  arrive in order, so a worker that sees the new `seq` also sees the body"*
  (`docs/TRANSPORT.md` §4). `pci_cluster_exchange.cuh` and `bench_..._roundtrip.cu:169-177` both
  write `dst_header[0] = sequence` **after** `__threadfence_system()`.
- **Ack order:** `pci_cluster_slot_ack` writes `gate`, `worker = 0`, `layer = 1`, `status = 0`, then
  `__threadfence_system()`, then `seq` **last** (`pci_cluster_exchange.cuh:91-96`).
- **Error ack:** `pci_cluster_slot_error` writes `worker = why`, `layer = 0`, `status = 1`, fence,
  then `seq` (`:99-104`). The receiver must fail at once with the cause rather than wait out a 2 s
  timeout.
- **Wait condition:** all slots show `seq ≥ expected`, wrap-safe. Workers always take `last + 1`;
  in mode 9 the doorbell may already show `last + 2`.

**The rule that must not be relaxed:** the acknowledgement goes to the **peer-visible slot**, never
to a local record. `pci_cluster_exchange.cuh:23-26`: *"The RTX does NOT read `direct`… acking only
`direct` timed out"* (2026-11-03 r18). `docs/LESSONS.md` records the same failure: *"An early
row-gather mode acknowledged only in its local record. The RTX waited 2 s for an acknowledgement that
went elsewhere. Every exit path now writes `status`, the exit bits and `seq` into the RTX-side
slot."*

**Pass criterion for B1/B2:** for every exchange, every participating slot reaches `seq ≥ expected`
with `status = 0`; and a deliberately induced worker error produces `status = 1` with the reason
bits in `worker`, observed **before** any timeout. Greppable failure signatures already exist:

| Class | `exit_bits` / sticky error |
|---|---|
| Mode 6 | `512` (config), `1024` (row) |
| Mode 7 | `2048`, `4096` |
| Mode 8 | `8192`, `16384` |
| Flag-versus-sequence | `11` |
| Reducer header | `12` |
| Leader / aggregation deadline | `64` |

### 6.3 Absence of a host bounce

**This cannot be proven by clearing ACS and observing success.** Clearing
`PCI_ACS_RR | PCI_ACS_CR` (`0x000c` at `ECAP_ACS+6.w`) makes the peer path *eligible*; it says
nothing about where the TLP went. With redirection set, a downstream port redirects a peer request
**up to the root port** — that is the switch-level bounce, and it is the thing to be excluded.

Specify a **three-arm differential**, which turns an absence-of-evidence claim into a measured
contrast:

| Arm | Configuration | Role |
|---|---|---|
| **P** (peer) | ACS `RR`\|`CR` cleared on 44's and 45's PEX8747 downstream ports | The path under test |
| **B** (bounce) | The **same** requester, target and payload, with ACS `RR`\|`CR` **restored** to the A5 originals | **Positive control for a bounce** — the switch now redirects to the root port |
| **H** (host-staged) | Identical payload moved by the CPU through pinned host memory | Correctness reference and no-P2P baseline |

**Supported conclusion:** byte correctness holds in arm P **and** arm P is distinguishable from arm
B on a measured axis (per-exchange latency or effective bandwidth), while arm B is either
correct-but-slower or fails in a predictable, recorded way. **If P ≈ B, the peer path is bouncing
and the result is negative.** That is the whole point of arm B: it is the only arm that makes "no
bounce" falsifiable.

`docs/TRANSPORT.md` §1 names the mechanism this rests on: *"With redirection off, an RTX write to
an M10 address turns around inside the PEX8748."* On the target host the turnaround point is the
**PEX8747** for 44/45 — and that is a weaker claim than the substrate's, because 44/45 have no
outer 8748 above them.

**Scope of the ACS change, and why it is narrow.** The substrate already has the same-card case:
the runner clears `RR`\|`CR` *"on the 20 PEX8747 GPU ports of the five routed cards (for the card
sums)"* (`docs/TRANSPORT.md` §1), and `run_qwen38_rtx_local_acs_trial.sh:30-37` accepts
`Q38_ACS_EXTRA_PORTS` — *"inner PEX8747 downstream ports for same-card GPU->GPU writes… Each must
be a discovered inner port; saved, cleared, verified and restored like the others."* For 44/45 the
minimal set is **two** ports (44's and 45's downstream ports), not the upstream and not the whole
card.

**Instrument gap, stated plainly:** no upstream-link counter or TLP observation exists anywhere in
the substrate. The `dmesg-before/after/diff` capture in `run_qwen38_rtx_pex_multicast.sh:95,143-144`
would catch an IOMMU fault or a PCIe error, which is necessary but not sufficient — a silent bounce
produces no kernel message. Adding a root-port traffic observable is the one instrument that would
make this obligation direct rather than inferential.

**Measurement hygiene, all binding** (from `docs/LESSONS.md`):

- Clocks must be warm and checked first. M10s drop to 135/405 MHz when parked, so *"the first
  numbers are meaningless"* otherwise.
- *"The first progress window lies"* — a rate from the first 10 s includes prefill.
- *"Pre-register the expectation"* — thresholds written down before the run.
- *"No automatic retries"* — *"Every failure in this project carried information. A retry loop
  would have hidden at least the vLLM shutdown, the indexer workspace and the slot-numbering
  bugs."* Arm B is one deliberate run, not a loop.

**What the executed code is, not what was intended.** `run_qwen38_rtx_pex_multicast.sh:155-156`
dumps SASS with `cuobjdump --dump-sass` and extracts `tx_multicast_pages|STG|MEMBAR` into
`tx-sass-extract.txt`. That proves which stores and fences the kernel actually issued — a useful
cross-check that a "pass" was not produced by a path that never issued the store.

### 6.4 Clean teardown

Five distinct obligations, each with an existing instrument. `[S]`

1. **PTE records drained.** `q38_peer_route_tool scan [MAX_ID]` is read-only and prints one
   `ACTIVE_RECORD` line per live record plus
   `SCAN_DONE,ids_checked,N,active_found,M,kernel_active_count,K`. Pass = `active_found = 0` **and**
   `kernel_active_count = 0`. `LIST_ROUTE_RECORDS` additionally reports `va_space_dead`, which
   must also be 0.
2. **Journal complete.** Record types are `DMA`, `PTE`, `PTE_RESTORED`, `DMA_UNMAPPED`,
   `OWNER_RELEASED`, `CLOSED`, `RECOVERED`. The journal is crash-safe: `q38_route_journal.h` does
   `fflush` + `fsync` per line and **throws** if either fails, appending each acquisition *before*
   the caller can use it and each release *after* it succeeds. Pass = journal ends in `CLOSED`
   (or `RECOVERED`), and `UNREGISTER_PEER_CLIENT` requires exactly that.
3. **Restore outcomes clean.** `q38_peer_route_tool restore JOURNAL` replays newest-first and
   exits 0 only when no PTE ended `FAILED`. Outcomes: `RESTORED` (original written back **and read
   back**), `NOT_ACTIVE`, `VA_SPACE_GONE` (nothing written, record stays), `PTE_CHANGED` (PTE no
   longer holds the temporary value; nothing written), `FAILED` (blocking). Order is PTE → DMA
   unmap → owner release, and **DMA/owner records are left untouched if any PTE failed**
   (exit 3).
4. **Multicast registers exactly restored.** `pex_group_config.restore` disables control,
   rewrites the five 64-bit registers, restores control, then compares the live registers against
   the snapshot and raises on any difference, printing `RESTORE,PASS`. Every run's result also
   carries `mc_registers_unchanged`.
5. **ACS restored, with a readback.** `restore_controls` walks the changed ports in reverse order
   and emits `ACS_RESTORE,bdf,<bdf>,expected,0x…,observed,0x…,match,<0|1>` per port, then
   `ACS_RESTORE_COMPLETE`.

**Two teardown properties that must be designed for, not discovered.**

- **The quiescence gate.** `run_qwen38_rtx_local_acs_trial.sh:136-142` will **not** restore ACS
  unless the PoC log contains `SAFE_TO_UNMAP,all acquired GPU and PTE objects released`. Otherwise
  it prints `PRESERVE,unsafe or ambiguous PoC cleanup; ACS remains temporary` and **exits 90** —
  deliberately leaving the route in place rather than restoring into a live state. Its comment is
  explicit: *"On ambiguity, intentionally leave the saved route and resources in place for
  recovery; do not run an unconditional exit trap."*
  `run_qwen38_rtx_pex_multicast.sh:124-127` does the same for the module:
  `PRESERVE,module remains loaded because cleanup safety was not proved`. **A teardown that
  "restores everything" without that marker is not this protocol.**
- **Recoverability is asymmetric and time-limited.** `docs/INTERFACE.md:57-64`: requester-side
  `RTX_PEX_PTE` leaves live in the **client's own** address space and **cannot** be restored after
  the client dies (the UVM lifecycle hook or `REAP_DEAD` releases them); M10-side records can be
  restored **only while the daemon's services and the M10 page tables still exist**, and *"Stopping
  the daemon first makes them unrecoverable until a UVM reload."* `STOP` is refused while a peer
  client is registered unless forced.

**A known, documented gap in the substrate itself, which the matrix must carry.**
`docs/INTERFACE.md:139`: *"if the client dies without closing, `RECOVER_PEER_CLIENT` does not yet
restore `ple_reserved[1..2]` (the route journal has no record type for it)."* It is mitigated in the
substrate because a stale size is still a true upper bound and the words are read only by mode 6 —
but it means **"teardown is complete" is not literally assertable for a crashed client**, only for a
clean close.

**Two budgets, not one.** `docs/TRANSPORT.md` §3: the patched module holds **512** PTE records,
with a 24-worker decode session using **141**. `docs/INTERFACE.md:141` separately reports mode 10
at N = 4 using *"54 of the module's 64 routes, 318 route pages and 42 request pages."* Do not
conflate the record table with the module's route count. A 2-GPU pair test sits far inside both.
`[S]`

---

## 7. Executable offline right now, with no hardware

| Row | What | Why it is offline |
|---|---|---|
| **O1** | `python3 src/test_qwen38_pci_discover.py --synthetic-only` | Builds synthetic sysfs trees via `Q38_PCI_SYSFS_DEVICES` / `Q38_NVIDIA_SMI_CSV` and runs the real discovery against them. `--synthetic-only` skips the live half entirely. Baseline for the discovery, `--env` and `--topology` contracts |
| **O2** | The two-P40 refusal, already covered | `refuse_two_rtx_gpus` asserts exit 2 with `'exactly one non-M10'` (`test_qwen38_pci_discover.py:132`). The check is a flat scan of the device list **before** any topology reasoning (`qwen38_pci_discover.py:64-67`), so **where** the second GPU sits is irrelevant — the target host's two P40s trip exactly this |
| **O3** | `python3 src/test_qwen38_daemon_peer_recovery.py` | `docs/INTERFACE.md:120`: *"Offline (no GPU): the real control server with a fake manager and fake tool… 18/18 on 2026-11-02."* Exercises register / second-register refusal, the `STOP` guard, `UNREGISTER` needing `CLOSED`, recovery refusing a live client, **parking before restoring**, keeping the mailbox on tool failure, and `LIST_ROUTE_RECORDS`. This is the teardown **control logic** (§6.4 obligations 1–3) validated without hardware |
| **O4** | `q38_peer_route_tool restore` against a journal of nonexistent ids | `docs/INTERFACE.md:121`: the parser and `NOT_ACTIVE` path against the loaded UVM; the kernel returns before any page-table access; run 2026-11-02 with the kernel active count unchanged |
| **O5** | A0–A5 above | All read-only: sysfs, `lspci -vv`, and root config-space reads. No traffic, no mutation, **no driver change, no switch-setting change** — but a live machine is required |

**One addition the synthetic suite needs, and it is small and well-defined.**
`build()` (`test_qwen38_pci_discover.py:52-95`) always inserts a PEX8748 outer port above every
group upstream, so **no existing case can express "M10 group not behind a PEX8748"** — which is
the target host's shape. The variant required: `groups=2`, each group's PEX8747 upstream parented
by a **root port** rather than an 8748, the two root ports distinct, and two P40s placed on
`pci0000:00`. Expected result, in order:

1. `refuse` on `'exactly one non-M10'` (the P40s);
2. with the P40s removed, `refuse` on `'expected 0x10b5:0x8748'` from `need(outer, PEX8748, …)`
   at `qwen38_pci_discover.py:73`;
3. with a hypothetical single requester GPU added behind one switch, `refuse` on `'outer switch'`
   from `:86-88`, because the two groups have different parents.

**This turns "the substrate does not fit" from an assertion into a reproducible offline result.**
It is a change to the substrate's test tree, not to the driver.

---

## 8. Re-parameterisation prerequisites — quantified

These are code changes in the substrate, so they belong to whoever owns that tree. They are
recorded so the cost is known before anything is scheduled. `[S]`

| Assumption | Where | Target-host reality |
|---|---|---|
| **24 workers** | `resident_cpu_mailbox_abi.cuh:5` `Q38_CPU_MAILBOX_WORKERS = 24`; feeds `Q38_CPU_MAILBOX_SLOTS_BYTES` (24 × 16,384 = **393,216** = 384 KiB) and `Q38_BATCH_BYTES`, three `static_assert`s, and `Q38_CPU_MAILBOX_BYTES`. Also `pci_cluster_lm_validate`'s `me >= 24` | **8** M10 GPUs (2 × 4). The shared-memory total is **16,887,808 B** at 24 workers and would become **6,074,368 B** at 8. This is a compile-time ABI change, not a constant tweak |
| **6 card groups** | `prepare_six_m10_groups.py:10` (`len(groups) != 6` → `SystemExit`); `run_qwen38_rtx_pex_multicast.sh:47` (`assert len(rows) == 6`) and `:58` (`assert len(records) == 24`); `check_qwen38_mc_premap.py:18` | **2** groups |
| **A PEX8748 outer switch** | `qwen38_pci_discover.py:73`, `:84-85`, `:86-88`; the outer path in `pex_group_config.py`; `run_qwen38_rtx_local_acs_trial.sh:60-61` (expected device `0x8748` for outer, `0x8747` for inner) | **None** |
| **Exactly one requester GPU** | `qwen38_pci_discover.py:64-67` | **Two** P40s, and no RTX-role card |
| **4 receivers per group** | `pex_group_config.py` `capture` / `apply` take `--ports nargs=4 --gpus nargs=4 --map-bus nargs=4`, and `apply` sets `receive = 1` on **every** egress port (`:196`) | Fits `44–47` exactly. A **2-receiver** group for a 44/45-only multicast test is not expressible without a change |
| **6-card leader aggregation** | `docs/TRANSPORT.md` §6: worker 0 of each card is leader, cards 0–4 routed and card 5 shared; `Q38_RTX_PEER_LEADER_AGG` | **2** cards. The leader/peer role split and the "shared card" concept need redefinition, not rescaling |

### Two small defects found while reading, both worth recording

- **8748 / 8749 label inconsistency.** `run_qwen38_rtx_local_acs_trial.sh:76-77` writes
  `role=outer_pex8749_downstream` with `id=10b5:8748`, and the report template at
  `run_qwen38_rtx_pex_multicast.sh:167` says *"outer-PEX8749 route trial"*. The device id is `8748`
  everywhere else. Harmless on the substrate's rig; actively misleading on a host whose switches
  are `8747`.
- **Slot header size.** `docs/TRANSPORT.md` §5 calls `Q38CpuMailboxSlot` *"10,260 B: a 20 B header
  and one FP32 row of 2560"*. The struct is `seq, status, worker, layer` (**16 B**) + `result[2560]`
  (10,240 B) + `gate` (**4 B**) = 10,260 B, with `gate` **after** the result array. The total is
  right; "20 B header" is not, and anyone computing an offset from it would be wrong.

---

## 9. Cross-card and P40 cases — listed separately, **unverified**

Not started, not specified beyond what is written here, and each blocked on something the 44/45
case is not.

| Case | Tier | Why it is a different question | Status |
|---|---|---|---|
| **44 ↔ 4a** (and all 4×4 cross-card pairs) | Cross-root-port | The two PEX8747s are on **different root ports**, so a TLP must reach the root complex. Clearing ACS on the downstream ports does not make this switch-local, and whether the root complex permits P2P between two root ports is a platform property the substrate never had to answer — its rig puts everything under one 8748 | **Unverified.** Not eligible for the 44/45 instrument set |
| **4a–4d intra-switch** | Intra-switch | Same shape as 44/45 and would use the same rows, but it is a second card with its own serial, upstream, downstream ports, bridge window and BAR1 ranges — every A0–A5 value must be re-derived, not copied | **Unverified.** Cheap once 44/45 is settled, but not started |
| **P40 ↔ M10** (either card) | Root-complex | The P40s are on `pci0000:00`, not behind either PEX8747. This crosses the root complex in both directions and involves a **different chip** (GP102 vs GM107), so the MMU v1 40-bit VA and the peer-id encoding do not carry over | **Unverified.** Out of the substrate's experience entirely |
| **P40 ↔ P40** | Root-complex | Whether the two P40s share a root port is **not stated** in the relayed topology | **Unverified.** Needs A0-equivalent discovery first |
| **1→4 multicast on 44–47** | Intra-switch | Requires the PEX8747 Multicast capability (A2) and a 4-receiver group. Distinct from the unicast pair test | **Unverified.** Blocked on the `nargs=4` / `recv` finding in §8 |
| **Outer-group equivalent** | — | `pex_group_config.outer_discover` hardcodes `0x8748` (`:101`, `:115`, `:128`, `:146`, `:151`) and requires an **empty downstream port** for the window (`:102-103`). The target host has no 8748 | **Structurally unavailable.** Not a tuning problem |

---

## 10. Uncertainty

- **The `44–47` / `4a–4d` form is not established** — device numbers on one bus, or bus numbers. A0
  settles it. It was not guessed. `[I]`
- **The P40s' PCI class is not known.** `qwen38_pci_discover.py:64` selects on
  `class.startswith('0x03')`. A Tesla P40 normally enumerates display-class, which would make both
  P40s match and trip `len(rtx) != 1` — but that is a live-sysfs fact, resolvable read-only, and
  it was not assumed. `[I]`
- **The patched `nvidia-uvm` is not on the target host.** Relayed 2026-12-04 `[R]`, so it is no
  longer an open unknown. Consequence, recorded so it is not re-litigated: the routing rows need
  the module **built** (`transport/driver/build-uvm.sh`, version-pinned to expected srcversion
  `38263E1067A39300ABB966D`) **and swapped in** (`transport/driver/swap-uvm.sh`, which keeps a
  fallback to the original). The swap additionally requires every `/dev/nvidia*` user gone —
  `docs/LESSONS.md`: *"That includes the fan controller (it reads GPU temperatures) and any
  `nvtop` left open."* Both steps are driver changes, so **B1/B2/C2/D1 are outside a
  no-driver-change scope entirely**, not merely unauthorized. A0–A5 and O1–O5 are unaffected.
- **A pass on the patched-UVM remap path does not establish stock RM peer mapping.** The
  substrate's mechanism rewrites a PTE to a chosen physical PCIe address via
  `UVM_GLM53_MULTI_PTE_REMAP`; that is a different code path from the GM107 MMU v1 peer-id
  encoding (3-bit peer id at PTE bits 31:29, aperture bits 34:33 = `PEER_MEMORY`, 128 GiB per
  peer id, and peer identity mappings only under `UVM_GPU_PEER_COPY_MODE_VIRTUAL`). Both must be
  settled; neither implies the other. `[S]` + `[I]`
- **Whether GM107's peer BAR1 aperture is reachable at all without the patched path** is the very
  question B1/B2 would answer, and it is not answerable offline.
- **No upstream-link instrument exists**, so §6.3 is a contrast design rather than a direct
  measurement. Stated as a gap, not papered over.

---

## 11. Effect on the open hardware questions

The open-item list that needs physical scheduling includes GM107's actual big-page mode, the peer
ids allocated for the M10 pairs, `peer_copy_mode`, and whether a peer-aperture PTE yields working
M10↔M10 traffic. **This matrix is the specification that would settle the last three**: A0–A5
establish eligibility, B1/B2 with C1/C2 establish measured routing, and §6.4 establishes that the
attempt leaves the machine clean.

**None of it is offline-decidable**, and none of it has been authorized or run. The substrate's
4 KiB-leaf constraint (*"64 KiB leaves don't work… the UVM query path frees the big-page table
before the PTE write"*) is the direct reason GM107's big-page mode is on that list.

---

## 12. The outstanding decision on the routing rows

The routing rows (B1, B2, C2, D1) are **specified and currently unrunnable**. The open decision
is between two options.

**Option A — authorize the patched-UVM build and swap.** *Yields, if it works:* whether GM107
intra-PEX8747 peer writes deliver bytes at all through the remap path; whether a host bounce is
present (via the P/B/H contrast, §6.3); and whether the teardown returns the machine clean
(§6.4). All three are real and none is answerable offline. *Costs:* five patches against
580.178.04, version-pinned to expected srcversion `38263E1067A39300ABB966D`; a swap script that
keeps a fallback to the original but requires every `/dev/nvidia*` user gone first; an unknown
amount of harness work — a 44/45 **unicast** pair test needs no multicast, so the 6-group and
`nargs=4` hardcodes may not bind, but **whether a 44/45-only harness can be assembled from
`bench_qwen38_rtx_m10_retained_roundtrip.cu` plus `rtx_mc_dma_map.ko` without modification is not
established**; and two helper kernel modules. *Does not settle:* the `peer_copy_mode` / peer-id /
stock-peer-PTE questions; any cross-card or P40 case; and the upstream-link instrument gap, which
stays a contrast rather than a direct measurement.

**Option B — close the routing rows as unverified.** *Means:* B1, B2, C2 and D1 move from
"specified, gated" to "unverified, closed", and the §9 unverified list absorbs them. The matrix
stays in the documentation as a specification, so nothing is lost if the question is reopened.
*Stays open:* whether GM107 intra-switch peer writes work at all; the host-bounce question; and
the teardown behaviour. None of these becomes false — they become unasked. *Unaffected either
way:* rows A0–A5 (eligibility) and O1–O5 (offline). Neither needs a module.

**The standing recommendation from the analysis that produced this matrix is Option B, with a
read-only precursor first** — rows A0–A5 on the target host: read-only, no driver change, no
switch-setting change, a hardware window only. It resolves the `44–47` device-versus-bus
ambiguity, establishes switch and endpoint identity, locates the Multicast capability by ECAP
walk, finds a 64 KiB ingress window with a collision check, reads the peer BAR1 range, and records
the ACS words **without changing them**. That output is what turns the driver-change option from
"unknown size" into "known size", and it is independently useful under either option.

**Pre-registration requirement — binding on whichever option runs.** Before any run under the
driver-change option: the pass/fail thresholds for the P/B/H contrast must be **written down
first**, with the axis and the margin named (no thresholds are invented here — that is the
runner's to set, and inventing them would defeat the purpose); arm B (ACS restored) is **one
deliberate run**, not a retry loop; and clocks must be warm and checked first, with no rate taken
from the first progress window.

---

## Provenance

**Source analysis.** *Offline Phase 3 validation matrix* — internal section **§4F** of the
project's offline coordination report, performed **2026-12-04**, read together with the reference
peer-transport substrate at commit `cb5e8b777b3230d0880b8f81fe3f4c99d74040bb`. This document was
written 2026-12-05.

**Scope of the underlying work.** Read-only reading of the substrate's `docs/TRANSPORT.md`,
`docs/LESSONS.md`, `docs/HARDWARE.md`, `docs/CODE_MAP.md`, `docs/INTERFACE.md`,
`transport/README.md`, and the worker/collector sources named inline. No hardware was accessed, no
driver was edited, no switch setting was changed, no repository was edited, and nothing was
pushed. The substrate checkout was unmodified at `cb5e8b7` with an empty `git status`.
**Nothing in this matrix is capture-derived**: no traffic capture or capture-derived artifact was
read, and no MMIO value appears anywhere in this document.

**Relayed facts.** Two classes of fact here are relayed rather than independently derived, and
each is marked `[R]` at its use: the target host's PCIe topology (§2), and the
patched-`nvidia-uvm` availability statement (§1, §10, relayed 2026-12-04). Everything else is
source reading of the substrate (`[S]`) or this analysis's own reasoning (`[I]`).

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver · `[O]`
observed in a log or run artifact · `[A]` static analysis — reasoning over structure, not
executed · `[D]` decompiler pseudocode · `[E]` executed original instructions (emulation /
oracle) · `[S]` source reading — the cited text was read directly · `[I]` inference — this
document's own reasoning, not established by any source · `[R]` relayed — a fact reported by
another party rather than independently derived.

**Status of the rows.** No row in this matrix has been executed. Rows O1–O4 are executable with no
hardware; rows A0–A5 are executable on a live machine with no driver change and no
switch-setting change; rows B1, B2, C2 and D1 are specified and gated on a driver change that has
not been made. Every row in §9 is unverified.
