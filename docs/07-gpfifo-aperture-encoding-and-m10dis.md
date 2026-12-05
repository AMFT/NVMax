# The GPFIFO system-memory aperture encoding, and why m10dis is not a reference for it

## Summary

**m10dis contains no GPFIFO, USERD, runlist or FIFO code at all, and it never encodes a
system-memory page-table entry itself.** It therefore cannot serve as a reference for this
project's GPFIFO system-memory aperture encoding — because that encoding does not exist in m10dis.
Its channels are entirely the stock 580.178.04 driver's, and its only aperture work delegates PTE
construction to the driver's own MMU HAL. The stock driver — and therefore m10dis — keeps **GPFIFO
and USERD in video memory**, so a system-memory GPFIFO on GM107 is a project-only design with no
precedent on this silicon or this driver branch. The comparison surfaces **four discrepancies**:
three still live, one checked and cleared.

## Evidence legend

| Marker | Meaning |
|---|---|
| `[T]` | Observed on real hardware or from the original driver |
| `[O]` | Observed in a log or run artifact |
| `[A]` | Static analysis (binary / instruction-level read) |
| `[D]` | Decompiler pseudocode |
| `[E]` | Executed original instructions (emulation / oracle) |
| `[S]` | Source reading |
| `[S†]` | Prior source study, cited from an earlier pass and not re-verified here |
| `[I]` | Inference — not established by the cited evidence |

Direct evidence and inference are kept apart throughout this document.

---

## 1. Scope and sources

Offline comparison, written 2026-12-04, after the hardware result at commit `148a29c`. No hardware
trial, no power change, no clock change, no live retry, no repository edit.

| What | Where it comes from |
|---|---|
| m10dis reference | the `m10dis` checkout at commit `cb5e8b777b3230d0880b8f81fe3f4c99d74040bb` |
| This project's driver tree | the working checkout under review, base commit `148a29c` |
| Stock GM107 instance artifact | `evidence/2026-12-03-m10-gpfifo/stock-instance.json` and `evidence/2026-12-03-m10-gpfifo/correlate.py` |
| Stock T620 capture | the stock 580.178.04 guest MMIO trace |
| New run logs | the level-3 bring-up run tagged `20261204-130849-3600443` |

---

## 2. What m10dis actually encodes

### 2.1 There is no FIFO code in m10dis `[S]`

Case-insensitive search of the whole checkout at `cb5e8b7`:

| Pattern | Hits |
|---|---|
| `fifo` | **0** |
| `gpfifo` | **0** |
| `userd` | **0** |
| `runlist` | **0** |
| `push buffer` / `channel_ring` | **0** |

m10dis touches no channel, no push buffer, no ring and no instance block. Its channel setup is
entirely the stock driver's.

### 2.2 Its only aperture work is a HAL call, never a hand-built PTE `[S]`

Every place m10dis installs a system-memory-aperture page-table entry, it asks the **stock UVM HAL**
to build it:

```c
/* transport/driver/patches/580.178.04-glm53-diagnostic-extension.patch:2220-2223  (REMAP_APPLY) */
new_pte = gpu_va_space->page_tables.hal->make_pte(UVM_APERTURE_SYS,
                                                  params->destination_gpu_sys_address,
                                                  UVM_PROT_READ_ONLY,
                                                  UVM_MMU_PTE_FLAGS_NONE);
```

The same four-argument call appears at
`580.178.04-glm53-diagnostic-extension.patch:4316-4319` (serial BAR1 path) and at
`580.178.04-qwen38-rtx-peer-multiroute.patch:215-218`. m10dis never forms a PTE word itself.

### 2.3 It replaced its own hand-written decoder with a HAL round-trip `[S]`

`580.178.04-qwen38-rtx-peer-multiroute.patch:201-220` adds:

```c
// Validate a SYS PTE using the active requester's MMU HAL. This is necessary
// for RTX-class VER2 PTEs, whose aperture and address fields differ from the
// Maxwell encoding above. Exact comparison also rejects unrequested bits.
expected_pte = gpu_va_space->page_tables.hal->make_pte(UVM_APERTURE_SYS,
                                                       expected_address, prot,
                                                       UVM_MMU_PTE_FLAGS_NONE);
return pte == expected_pte;
```

This is the transferable lesson, and it is the opposite of this project's approach: m10dis found its
own hand-written field decoder insufficient and switched to *recompute-with-the-HAL and compare
bit-exactly*. The project hand-encodes and has no such oracle.

### 2.4 `UVM_MMU_PTE_FLAGS_NONE` leaves the VOL bit to the HAL `[S]`+`[I]`

The project's own recovered disassembly of `make_pte_maxwell` (`nvidia-uvm.ko` `.text` `0x6a1c0`,
recorded in `analysis/closed-driver-580/peer-p2p-recovery.md:15-57`) shows the VOL bit (PTE bit 32)
is conditional on the fourth argument, documented there as "set when not cached". m10dis passes
`UVM_MMU_PTE_FLAGS_NONE`. **Whether that yields VOL set or clear is decided inside the stock HAL,
and the branch that decides it for system memory is not decoded anywhere in the project** — see §5.3.

---

## 3. What this project encodes

The full chain, GPFIFO and USERD, all `[S]`:

| Step | Location | What happens |
|---|---|---|
| 1 | `kernel-open/uvm_bridge/uvm_bridge.c:865-880` | `userd_cpu = alloc_pages_exact(PAGE_SIZE, …)`; `gpfifo_cpu = alloc_pages_exact(PAGE_ALIGN(entries * 8), …)`; then `userd_phys = virt_to_phys(userd_cpu)`, `gpfifo_phys = virt_to_phys(gpfifo_cpu)` |
| 2 | `kernel-open/uvm_bridge/uvm_bridge.c:879-880` | both CPU physical addresses go to `nv_rs_uvm_iface_channel_allocate(…)` |
| 3 | `src/nvidia/kernel/uvm_interface_ffi.rs:686-694` | `uvm_hw_map_range(gpu_id, pde3, pde0, gpfifo_va, gpfifo_phys, gpfifo_bytes, MapTarget::SysMemCoh)` |
| 4 | `src/nvidia/kernel/rmapi_engine.rs:1018-1069` | Maxwell branch: per 4 KiB page, `mmu_v1::linear_pte(target, phys)` into the small-page table, then `flush_bus()` + `flush_tlb(pde3)` |
| 5 | `src/nvidia/src/gpu/legacy_hal.rs:556-576` | `linear_pte`: `SysMemCoh | PeerWindow → PteAperture::SysMemCoh` (2) and **`volatile: aperture == SysMemCoh` → `true`** |
| 6 | `src/nvidia/src/gpu/legacy_hal.rs:516-539` | `encode_pte`: aperture at bits **34:33**, VOL at bit **32**, system address `((phys >> 12) & 0x0fff_ffff) << 4` (28-bit page number, 1 TiB) |
| 7 | `src/nvidia/kernel/rmapi_engine.rs:1265-1332` | instance block in VRAM; `0x48/0x4c` = **GP_BASE = `gpfifo_va`** + `log2(entries) << 16`; `0x08/0x0c` = USERD `(userd_phys as u32) | 2` ("Aperture::SystemCoherent = 2"); `0x200/0x204` = PDB `(pde3 & !0xfff) | 0xc00`; `0x298/0x29c` and `0x2a0/0x2a4` + 63 further subcontext pairs up to `0x69c`; bind via `fifo::ccsr_binding(inst, Aperture::Video)` |

Two structural points that are *correct* and worth stating, because they narrow the search:

- **GP_BASE is a virtual address, and that matches the original.**
  `analysis/closed-driver-580/fifo.md:208` (`0x48 GP_BASE` = `va_lo`; `0x4c` =
  `(va >> 32) & 0xff | log2(entries) << 16`) and `:238` (traced `64000 / c0001` = GPFIFO VA
  `0x1_00064000`, 4096 entries). The stock GM107 artifact agrees in kind: `stock-instance.json`
  records `ring_va` and `ring_entries = 1024`, and the evidence README states the captured ring
  address is `0x200000000`. **So the PBDMA's fetch of the GPFIFO entry is translated through the
  channel's page directory** — which is exactly why the aperture encoding matters.
- **`linear_mapping_fits` and the 28-bit field agree** (`legacy_hal.rs:544-554` gives 40 address
  bits for `SysMemCoh`; `encode_pte` masks 28 page-number bits = 1 TiB), and m10dis's own Maxwell
  field masks agree with this project's (`peer-p2p-recovery.md:132-136`: aperture `34:33`, system
  address `31:4`, VOL bit 32).

---

## 4. Field-by-field comparison

| Field | m10dis | This project | Verdict |
|---|---|---|---|
| GPFIFO location | stock driver; **video memory** | **system memory**, `MapTarget::SysMemCoh` | **different design, no reference** |
| USERD location | stock driver; **video memory** | **system memory**, target `2` | **different design, no reference** |
| GP_BASE (inst `0x48/0x4c`) | not touched | VA + `log2(entries) << 16` | matches the original `[S]` |
| PTE construction | `hal->make_pte(UVM_APERTURE_SYS, …, UVM_MMU_PTE_FLAGS_NONE)` | hand-encoded `mmu_v1::encode_pte` | **no oracle on this side** |
| Aperture bits 34:33 | `2` for sysmem (HAL) | `2` (`SysMemCoh`) | agree |
| System address field | bits 31:4, 28-bit page number | bits 31:4, `0x0fff_ffff` | agree |
| **VOL, bit 32** | **decided by the HAL from `UVM_MMU_PTE_FLAGS_NONE`; undecoded** | **unconditionally set** by `linear_pte` | **unresolved — see §5.3** |
| PTE validation | recompute with HAL, compare bit-exactly | none | **this project has no check** |
| Address fed to the PTE | device/DMA address of the target window | `virt_to_phys()` of a kernel page, never DMA-mapped | **checked — correct for this guest (§5.4)** |
| Instance-block word set | not touched | GV100 superset (see §5.1) | **discrepancy** |

---

## 5. The four discrepancies

### 5.1 The instance block written for a UVM channel is GV100-shaped, not GM107 — **LIVE** `[S]`+`[O]`

The project owns **two** RAMFC models in `src/nvidia/src/fifo.rs`:

- `initialize_ramfc` (`:88-94`) — the general/GV100 path, image length `0x228`;
- `initialize_gm107_ramfc` (`:96-103`) — *"GM107's original FIFO dispatch writes a **512-byte
  RAMFC** and preserves the following MMU-owned words. The separate USERD phase supplies offsets
  8/12."* It additionally writes `0x9c = 0x100` (`:131-133`) and then calls
  `services.flush_system_memory(memory)` (`:147-152`) before returning.

`uvm_bind_ce_channel` (`rmapi_engine.rs:1265-1332`) calls **neither**. It hand-writes the GV100 word
set directly. Measured against the project's own GM107 model:

| Word | GM107 model | `uvm_bind_ce_channel` | Stock GM107 image |
|---|---|---|---|
| `0x9c` | written (`0x100`) | **not written** | **present** |
| `0x218` (VEID) | outside the 512-byte RAMFC | written `0` | not in the captured image |
| `0x220/0x224` (method buffer) | not written | written | not in the captured image |
| `0x298/0x29c` (SC_PDB_VALID) | not written | written | not in the captured image |
| `0x2a0/0x2a4` + 63 pairs (SC_PAGE_DIR_BASE) | not written | written, up to `0x69c` | not in the captured image |
| `flush_system_memory` | called | **not called** | n/a |

The captured stock GM107 instance image is decisive support. `correlate.py` reconstructs it from
**writes only** (`if row[0] != b"W": continue`) inside one BAR3 mapping, so its `instance/words` are
the offsets the stock driver actually wrote. That set is **132 words, offsets `0x000`–`0x20c`,
contiguous** — it contains `0x9c`, and it contains **nothing** at `0x218`, `0x220`, `0x224`,
`0x298`, `0x29c`, `0x2a0` or `0x2a4`.

Stated precisely: the capture covers one channel instance page in one window, so it is evidence
about *that* image rather than proof that GM107 lacks those offsets. Combined with the GV100
provenance of the constants (`src/nvidia/src/rmapi/channel_image.rs:22-30` names them
`RAMIN_*`/`RAMFC_VEID_WORD`, and `PdbWords::new` is documented as
`kgmmuInstBlkPageDirBaseGet_GV100`), the delta is specific and fully checkable offline.

### 5.2 The PDB word declares version-2 page tables while the tables are version-1 — **LIVE** `[S]`

`rmapi_engine.rs:1281` writes `pdb_lo = (pde3 & !0xfff) | 0xc00`. Per the project's own constants
(`channel_image.rs:36-37`) that is `PDB_VER2 (1 << 10) | PDB_BIG_PAGE_64K (1 << 11)`, and the traced
GV100 decode agrees: `fifo.md:232` *"PDB, video memory, **VER2 (bit 10)**, 64K big pages (bit 11)"*;
`rmapi-memory-mapping-notes.md:477` *"bit 11 `BIG_PAGE_SIZE_64KB`, bit 10 (version-2 page table
format)"*.

On the same chip, `uvm_map_range` (`rmapi_engine.rs:1030-1066`) and `uvm_alloc_page_directory`
(`:988-993`) take the `arch_mode.is_maxwell()` branch and build a **Maxwell MMU v1** directory:
`init_levels_gm10x(16)`, a dual big/small level-0 PDE (`encode_pde_multi`), 8-byte PTEs with the
aperture at bits 34:33.

So the instance block tells the MMU the directory is version-2 while the directory contains
version-1 entries. Since GP_BASE is a VA (§3), the GPFIFO fetch is translated through exactly this
directory.

**What is not established:** whether bit 10 carries that meaning on GM107. `bar1_setup.rs:727`
writes the same `| 0xc00` for the BAR1 instance block, so the constant is applied uniformly. The
arbiter is word `0x200` of the stock GM107 instance image — present in the artifact, but a
value-level comparison, which the capture allowlist does not permit (§7).

### 5.3 The VOL bit on a SysMemCoh PTE is asserted, contradicted in-repo, and has no oracle — **LIVE** `[S]`

`linear_pte` sets bit 32 for every `SysMemCoh` mapping (`legacy_hal.rs:568`). The project's own
reference value for the same aperture has it **clear**:

```rust
/* src/nvidia/src/gpu/legacy_hal.rs:2126, 2164-2169 */
let peer = mmu_v1::PteParams { …, volatile: false, aperture: PteAperture::Peer, … };
// "this is the aperture the m10dis reference uses for PCIe peer traffic"
let sys = mmu_v1::PteParams { aperture: PteAperture::SysMemCoh,
                              phys_addr: 0x0000_9000_0000, ..peer };
assert_eq!(mmu_v1::encode_pte(sys), 0x0000_0004_0090_0001);   // bit 32 clear
```

`linear_pte` on the same address would produce `0x0000_0005_0090_0001` (bit 32 set). The comment
attributes the encoding to m10dis, but §2.2 shows m10dis never produces such a word — it calls the
HAL. **m10dis can neither confirm nor refute this bit.**

The one artefact that could settle it is not decoded: `make_pte_maxwell`'s system-memory branch.
The recovered disassembly (`peer-p2p-recovery.md:19-45`) stops at the peer path; the two
special-cased apertures are 9 and 11, and 11 is the system-memory case (`:66-70`), whose body at
`nvidia-uvm.ko` `.text` `0x6a245` was never read. `nvidia-uvm.ko` (SHA `cfb887ea…49c6`) is not on
the analysis machine.

### 5.4 GPFIFO and USERD addresses are `virt_to_phys()` — **CHECKED AND CLEARED** `[S]`

`uvm_bridge.c:876-877` passes `virt_to_phys()` results into the PTE address field and into the USERD
word, and there is **no `dma_map_*` or `dma_sync_*` call anywhere in `uvm_bridge.c`**. That is only
correct if the guest has no translating IOMMU, so the guest configuration was checked rather than
left open:

- `tools/vm/run_vfio_guest.py:600` — the CUDA guest's kernel command line is
  `console=ttyS0 rdinit=/init panic=-1 nokaslr pci=realloc` (plus `firmware_class.path=` only for
  `m10_cold_board`). **No `intel_iommu=on`, no `iommu=pt`, no `iommu.strict`.**
- `tools/vm/run_vfio_guest.py:631-672` — the QEMU line is `-machine q35,accel=kvm` with
  `-device vfio-pci,host=…` behind `pcie-root-port`. There is **no `-device intel-iommu` and no
  `kernel-irqchip=split`**, so QEMU publishes no DMAR table and the guest kernel finds no IOMMU.
- The `guest_iommu` gate exercises a **different** runner (`tools/vm/run_guest.py --iommu`,
  `tools/validate_all.sh:25`, recorded as `intel_iommu=on iommu.strict=1`). It is not the CUDA path.

So in the CUDA guest the device's DMA address **is** the guest-physical address, and `virt_to_phys`
returns exactly that. **This candidate is cleared.** The absence of a `dma_map_*` call is therefore
not a defect on this configuration.

Two residual notes, neither of which reopens it: this is a source-level conclusion about the guest,
and a one-line confirmation inside that guest (`cat /proc/cmdline`, `dmesg | grep -i dmar`) would
close it empirically; and the host's IOMMU is translating
(`peer-p2p-recovery.md:341-358, 373-390`), which constrains the host's view only — under VFIO the
host domain maps guest-physical to host-physical, so the guest's numbers are the ones the page table
must carry.

### 5.5 No reference exists for a system-memory GPFIFO on this silicon `[S]`

Every source that describes what the stock 580.178.04 driver does puts both objects in video memory:

| Source | Statement |
|---|---|
| `analysis/closed-driver-580/uvm.md:183` | "1024 GPFIFO entries, **GPFIFO and USERD in video memory**" |
| `analysis/closed-driver-580/uvm.md:342` | "channel_allocate (GPFIFO, notifier, **USERD in video memory through BAR1**, …)" |
| `analysis/closed-driver-580/uvm.md:358` | "two channels per usable copy engine with **USERD and GPFIFO in video memory behind BAR1**" |
| `analysis/closed-driver-580/rmapi-userspace.md:173` | libcuda's `0xc36f`: `gpFifoOffset` is the **GPU VA** of a 2 MiB video allocation, `userdOffset[0]` an offset in the same allocation |
| `analysis/closed-driver-580/fifo.md:277` | kernel channels' USERD at `0x7eee20000`… (video memory) |
| `stock-instance.json` | `channel_userd_vram`, `slab_vram`, and a `userd_page_table` of **256 × 4096 B** with a 1 MiB BAR1 mapping |

m10dis runs that driver, so it inherits the same placement. **The system-memory GPFIFO is a
project-only design.** That is not a defect by itself — it is the reason no reference can validate
it.

### 5.6 Side observation: the V100-derived FIFO timeout programming does not land on GM107 `[O]`

`0x2a04` is *logged*, not gated (`fifo_bringup.rs:151-159`, `WATCHED`/`READBACK`). The V100
transcript expects a readback of `0x800f4240`. On the test platform:

| Run | `0x2a04` |
|---|---|
| `20261204-130849-3600443` | `0x800003ff` |
| `20261204-121241-3528426` | `0x800003ff` |
| `20261204-122020-3545106` | `0xbfffffff` |

The same dump shows PBDMA timeout registers `0x4012c` / `0x4212c` reading `0xffff` — the value from
the *first* write loop (`fifo/init.rs:113-124`) — not the `0xf4240` the second loop writes
(`:125-127`). So a V100-derived register model is not behaving as modelled on GM107. This is the
same class of problem as §5.1/§5.2 and is offered as corroboration, not as a fetch finding.

---

## 6. The fetch evidence

Direct observations:

1. `[O]` **Consumed index is zero everywhere, submitted index advances.** Across 300 observations on
   12 channels the consumed index was zero, while the submitted index reached 91 (copy channel 8,
   runlist 4) and 57 (graphics channel 0). The stock run's comparable busy channels showed 88/88 and
   51/51 (`evidence/2026-12-03-m10-gpfifo/README.md:45`).
2. `[O]` **Runlists are populated but nothing consumes.** Runlists reported 9 and 4 entries with the
   pending bit clear; both copy-engine enable bits were clear in every poll (`README.md:35,37`).
3. `[O]` **New run `148a29c`: the client sees success while nothing executes.**
   `pci-check-cuda-20261204-130849-3600443.log` records `cuLaunchKernel`, `cuCtxSynchronize` and
   `cuMemcpyDtoH` all returning status 0, then `cuda comparison 0/64 words matched`, all 64 words
   zero; `cuMemFree` never returns.
4. `[O]` **Interrupt servicing is refused.** Every `0x20801702` in the new run returns `0x56`
   (`NV_ERR_NOT_SUPPORTED`), seq 135 through 162, while the project's own offline replay of the
   original RM returned success for the same snapshot (`README.md:63`).
5. `[O]` **No GPU-visible fault has been tied to the GPFIFO.** The TLB-invalidate acknowledgement
   matched stock in 128 directory-specific triggers (`README.md:47`), which establishes neither
   page-table contents nor copy completion.

### 6.1 What follows, as inference `[I]`

- Because GP_BASE is a VA on GM107 (§3), **a fetch that never happens is a translation failure, not
  an address-arithmetic failure in the ring itself.** The three things the fetch depends on are
  (a) the instance-block PDB word being right for a Maxwell v1 directory (§5.2), (b) the GPFIFO PTE
  being right (§5.3), and (c) the address in that PTE being one the GPU can actually reach — which
  §5.4 checks and clears. **The first two remain unverified or contradicted.**
- The evidence still cannot distinguish "FIFO selected a scheduled channel and never fetched its
  ring" from "hardware consumed entries without updating the observed USERD slot" — the README's own
  open question. §5.1 and §5.4 make the first substantially more likely, because a GM107 instance
  block missing its `0x9c` word and its system-memory flush, or a USERD pointer the IOMMU cannot
  translate, would both produce exactly this silence.
- Nothing here identifies which of §5.1–§5.4 is the operative one. They are independent, and more
  than one may be live.

**This is the boundary.** Everything in §6's numbered list is an observation from the run's own
artifacts. Everything in §6.1 is inference built on those observations plus the static analysis, and
none of it is established by them.

---

## 7. Capture-privacy compliance

The allowlist at `reports/t620-m10-preupload-phase-map.md:424` is closed, and the 2026-12-04
extension covers only the clock registers. Accordingly:

- From the stock capture and from `stock-instance.json` (which is capture-derived) only
  **direction and offset** are reported. The BAR0 offsets named in this document (`0x2254`, `0x2a04`,
  `0x4012c`, `0x4212c`, `0x21c04`, `0x70000`) are offsets; the `0x2a04` values in §5.6 come from
  the **driver's own guest log** (`bringup note 6f002a04 …`), not from the capture.
- **No instance-block word value is emitted from `stock-instance.json`,** including word `0x200` —
  which is precisely the value that would settle §5.2. Emitting that single value-level comparison
  would require a separate authorisation against the same privacy rule.
- No firmware payload value was read or reported. No credential or key was used or revealed. Zero
  repository writes.

---

## 8. What would settle each item, offline first

| # | Item | Cheapest decisive check | Needs hardware? |
|---|---|---|---|
| 1 | §5.1 word set | Diff `uvm_bind_ce_channel`'s write set against `fifo::initialize_gm107_ramfc` + the captured stock GM107 image offsets. A unit test that builds the GM107 RAMFC image and asserts `uvm_bind_ce_channel`'s words are a subset would lock it | **No** |
| 2 | §5.3 VOL bit | Decode `make_pte_maxwell`'s `aperture == 11` branch at `nvidia-uvm.ko` `.text` `0x6a245`. Requires `nvidia-uvm.ko` (SHA `cfb887ea…49c6`) on the analysis machine, or the analysis-project binding | **No** |
| 3 | §5.2 VER2 bit | Value-level comparison of the stock GM107 instance word `0x200` against `PdbWords::new` — needs authorisation to emit that one value | **No** |
| 4 | §5.4 address provenance | **Done — cleared.** Optional empirical confirmation inside the CUDA guest: `cat /proc/cmdline`, `dmesg \| grep -i dmar` | No |
| 5 | §5.5 precedent | None available: no reference implements a system-memory GPFIFO on GM107. If one is wanted, the only route is a hardware test | Yes |

---

## 9. Version hygiene

Only 580.178.04 artifacts entered any claim: the m10dis checkout's
`transport/driver/abi/580.178.04/` and its 580.178.04 patches, the 580.178.04 RM object and module,
the 580.178.04 stock capture, and the project's 580.178.04 analysis. No 580.159.03 artifact was used.

---

## Provenance

**Source analysis.** *m10dis vs. the present GPFIFO system-memory aperture encoding* — written
**2026-12-04**, offline comparison only.

**Scope of the underlying work.** Read-only comparison of the `m10dis` checkout at
`cb5e8b777b3230d0880b8f81fe3f4c99d74040bb`, this project's driver tree at base commit `148a29c`,
the stock GM107 instance artifact `evidence/2026-12-03-m10-gpfifo/stock-instance.json`, and the
stock 580.178.04 guest MMIO capture. No hardware trial, no power change, no clock change, no live
retry, no repository edit.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver ·
`[O]` observed in a log or run artifact · `[A]` static analysis (binary / instruction-level read) ·
`[D]` decompiler pseudocode · `[E]` executed original instructions (emulation / oracle) ·
`[S]` source reading · `[S†]` prior source study, cited but not re-verified here ·
`[I]` inference — not established by the cited evidence.
