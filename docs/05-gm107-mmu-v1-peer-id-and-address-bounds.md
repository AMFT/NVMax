# GM107 Maxwell MMU v1 — peer ID bit field and address bounds

## Summary

On GM107's MMU v1, the peer id is a **3-bit field at page-table-entry bits 31:29**, and the
aperture selector at bits 34:33 selects `PEER_MEMORY` for those entries. A peer aperture therefore
addresses **128 GiB per peer id** across 8 ids, because the peer/vid address field is only 25 bits
wide (bits 28:4) at 4 KiB granularity. Bits 31:29 are simultaneously the top three bits of the
28-bit *system* address field (bits 31:4), which is how one PTE layout reaches 1 TiB of system
address space. The VA space is **40 bits (1 TiB)** in both big-page modes; page tables may live only
in system or video memory, and peer identity mappings exist only in `UVM_GPU_PEER_COPY_MODE_VIRTUAL`.

## Evidence legend

| Marker | Meaning |
|---|---|
| `[T]` | Observed on real hardware or from the original driver |
| `[O]` | Observed in a log or run artifact |
| `[A]` | Static analysis (binary / instruction-level read) |
| `[D]` | Decompiler pseudocode |
| `[E]` | Executed original instructions (emulation / oracle) |
| `[S]` | Source reading |
| `[S†]` | Prior source study, cited from an earlier pass and **not** re-verified here |
| `[I]` | Inference — not established by the cited evidence |

This document contains `[S]`, `[S†]`, `[A]` and `[I]` evidence only. No hardware was touched, no
decompiler was run, and no original instructions were executed.

---

## 1. Sources, with digests

The archived 580.178.04 UVM source was read from local archive copies of the extracted kernel tree
(the two archives hold byte-identical copies):

| Archive member | Upstream path (per `abi/mmu/provenance.json`) | SHA-256 | Verified here |
|---|---|---|---|
| `abi/mmu/maxwell_mmu.c` | `.../analysis-580.178.04/extracted/kernel/nvidia-uvm/uvm_maxwell_mmu.c` | `2d39f3cdd775185712e41015a3a8723d77c327b94d60ec61783acc550b9f602a` | yes, recomputed, matches |
| `abi/mmu/maxwell_dev_mmu.h` | `.../nvidia-uvm/hwref/maxwell/gm107/dev_mmu.h` | `fc5b9bdbf960356831a6577d643f62ce9e3d188acbeabd9074465147dc25ad4c` | yes, recomputed, matches |
| `abi/mmu/mmu.c` | `.../nvidia-uvm/uvm_mmu.c` | `61dcbb1826e6104452d82d319b5b8c810e328e6a606f619e0efaa273d162bdea` | yes, recomputed, matches |

Line numbers below are 1-based within those files as archived.

**Not available in this pass** (see §5A): `uvm_types.h`, `uvm_gpu.h`, `uvm_gpu.c`,
`uvm_page_tree.c`, `uvm_mmu.h`. The analysis tree for the closed 580.178.04 driver was not
reachable from the analysis host in this pass, and the process-capture tooling rejected every call
(argument-array transport failure), so those headers could not be read.

---

## 2. The peer ID bit field (MMU v1 PTE)

### 2.1 Field definition (hardware reference)

`maxwell_dev_mmu.h`:

| Field | Bits | Line | Notes |
|---|---|---|---|
| `NV_MMU_PTE_ADDRESS_VID_PEER` | **31:29** (`(0*32+31):(0*32+32-3)`) | 75 | 3 bits |
| `NV_MMU_PTE_ADDRESS_VID_PEER_0..7` | values `0x0`..`0x7` | 76-83 | exactly **8 peer ids** |
| `NV_MMU_PTE_ADDRESS_VID` | 28:4 | 74 | 25 bits, the peer/vid address field |
| `NV_MMU_PTE_ADDRESS_SYS` | 31:4 | 73 | 28 bits, system address field |
| `NV_MMU_PTE_ADDRESS_SHIFT` | `0xc` | 102 | 4 KiB granularity |
| `NV_MMU_PTE_APERTURE` | **34:33** (`(1*32+2):(1*32+1)`) | 87 | 2 bits |
| aperture values | `0` VIDEO_MEMORY, `1` PEER_MEMORY, `2` SYSTEM_COHERENT_MEMORY, `3` SYSTEM_NON_COHERENT_MEMORY | 88-91 | |

**Structural consequence.** Bits 31:29 are the **top three bits of the system address field**
(31:4) in the system case, and are reused as the peer id in the peer case. A peer aperture
therefore addresses **2^25 × 4 KiB = 128 GiB per peer id**, with 8 ids. The system field spans
2^28 × 4 KiB = **1 TiB**. `[S]`

### 2.2 How UVM writes it

`maxwell_mmu.c`, `make_pte_maxwell` (lines 213-287):

```c
236    address >>= NV_MMU_PTE_ADDRESS_SHIFT;          /* >> 12 */
237    if (aperture == UVM_APERTURE_SYS) {
239        pte_bits |= HWVALUE64(_MMU, PTE, ADDRESS_SYS, address);      /* 31:4  */
240    }
241    else {
243        pte_bits |= HWVALUE64(_MMU, PTE, ADDRESS_VID, address);      /* 28:4  */
245        // peer 29:31
246        if (aperture != UVM_APERTURE_VID)
247            pte_bits |= HWVALUE64(_MMU, PTE, ADDRESS_VID_PEER, UVM_APERTURE_PEER_ID(aperture));
248    }
...
256    // aperture 34:32
261    else if (aperture >= UVM_APERTURE_PEER_0 && aperture <= UVM_APERTURE_PEER_7)
262        aperture_bits = NV_MMU_PTE_APERTURE_PEER_MEMORY;
263    else
264        UVM_ASSERT_MSG(NV_FALSE, "Invalid location: %d", aperture);
266    pte_bits |= HWVALUE64(_MMU, PTE, APERTURE, aperture_bits);
```

The peer id is written **only** on the peer branch, from `UVM_APERTURE_PEER_ID(aperture)`; the
aperture selector becomes `PEER_MEMORY` (value 1) and the code asserts the aperture is within
`PEER_0..PEER_7`. `UVM_APERTURE_PEER_ID` itself is defined in `uvm_types.h`, which is not in this
archive (§5A-1). `[S]`

Note the comment on line 256: it says `aperture 34:32`, while the hardware field is **34:33**.
See §3.6.

### 2.3 Independent binary evidence (prior `[A]`, not re-derived in this pass)

The project's closed-driver dossier `analysis/closed-driver-580/peer-p2p-recovery.md` (recovered
2026-12-02 from the host's own unstripped DKMS modules for 580.178.04) records `nvidia-uvm.ko`
(3,661,837 B, SHA-256 `cfb887ea8173031258026ebc87327b1bca6de1d2cf8047a308159c3ed48649c6`), `.text`
`0x6a1c0`, symbol `make_pte_maxwell`, 185 bytes:

| Address | Instruction | Meaning |
|---|---|---|
| `0x6a1d0` | `shr rsi, 0xc` | address >> 12 |
| `0x6a1e6` | `cmp edi, 9` | aperture 9 special case |
| `0x6a1ee` | `and eax, 0x1ffffff0` | 25-bit vid address field at bit 4 |
| `0x6a1f6` | `cmp edi, 0xb` | aperture 11 special case |
| `0x6a1fd` | `and esi, 7` | peer id = aperture & 7 |
| `0x6a200` | `shl rsi, 0x1d` | peer id -> bits **31:29** |
| `0x6a21e` | `shl rcx, 0x21` | `APERTURE_PEER` -> bit **33** |

This agrees with the source bit for bit. **Caveat:** the module binary was not on the analysis
machine for this pass, so it could not be re-verified at instruction level; it is cited as prior
instruction-level evidence, not as evidence produced here. `[A]`

Two further facts from the same dossier, both prior `[A]`:

1. **The peer id is never programmed into a GPU.** It appears only in the page-table entry and in a
   software table at `g_uvm_global + 0x13a`; `uvm_gpu_retain_pcie_peer_access` (`0x16b90`, 585
   bytes) has no direct callees — no RM call, no register write.
2. **The peer id is direction-dependent.** `uvm_gpu_peer_aperture` (`0x16f70`) indexes a table with
   a triangular pair index *and* a direction flag, so A→B and B→A get different ids.

And the stock driver never selects a peer aperture on this hardware: `uvm_mem_gpu_physical`
(`0x21fd0`) returns only aperture 9 (remapped framebuffer) or 11 (system memory), so the peer
branch of `make_pte_maxwell` is unreachable from `mem_pte_maker` (`0x22080`);
`nvidia-smi topo -p2p r` reports `GNS` for every M10 pair, which is the RM layer's `GetP2PCaps`
verdict, not a hardware limit.

### 2.4 Cross-check against this project's own encoder

`src/nvidia/src/uvm/mmu_v1.rs:108-110` encodes `((id & 7) << 29) | PTE_APERTURE_PEER` with the
25-bit vid mask. Its pinned vector
`make_pte(Aperture::Peer(3), 0x0_8000_1000, ReadWrite, cached = true) == 0x0000_0002_6080_0011`
reproduces exactly what the NVIDIA source semantics yield, checked by hand:
`0x6000_0000` (peer 3 at bit 29) + `0x800010` (`0x80001000 >> 12 = 0x80001`, `<< 4`)
+ `0x2_0000_0000` (aperture 1 at bit 33) + `0x1` (VALID) = `0x2_6080_0011`. `[I]`

---

## 3. Address bounds

### 3.1 Virtual address space

| Quantity | Value | Source |
|---|---|---|
| VA bits | **40** (1 TiB) | `num_va_bits_maxwell`, `maxwell_mmu.c:168-171` |
| Tree depth | 1 (depth 0 = PDE directory, depth 1 = PTE table) | `page_table_depth_maxwell`, `:183-186` |
| Entry size | 8 bytes at both depths | `entry_size_maxwell`, `:126-131` |
| Entries per index | 2 at depth 0, 1 at depth 1 | `entries_per_index_maxwell`, `:40-46` |
| Entry offset within an index | 1 (`MMU_SMALL`) for depth 0 with 4 KiB pages, else 0 (`MMU_BIG`) | `entry_offset_maxwell`, `:48-56` |
| Index bits, 64 KiB big-page mode | depth 0 = 14 (VA 39:26); depth 1 = 14 for 4K (25:12), 10 for big (25:16) | `index_bits_maxwell_64`, `:129-149`; header table `:25-31` |
| Index bits, 128 KiB big-page mode | depth 0 = 13 (VA 39:27); depth 1 = 15 for 4K (26:12), 10 for big (26:17) | `index_bits_maxwell_128`, `:150-166`; header table `:32-35` |
| Page sizes | 4K + 64K, or 4K + 128K | `page_sizes_maxwell_64/128`, `:188-196` |
| Mode selection | by big page size at runtime | `uvm_hal_mmu_mode_maxwell`, `:360-367` |

Both modes close to exactly 40 VA bits: 14+14+12 = 40 and 14+10+16 = 40 (64K); 13+15+12 = 40 and
13+10+17 = 40 (128K). `[I]`

Index walking uses `num_va_bits()` minus each depth's `index_bits` (`uvm_mmu.c:1393`, `:1436-1442`),
and a directory's host-side entry count is `entries_per_index(depth) << index_bits(depth, page_size)`
(`uvm_mmu.c:531`); the entry index inside a table is
`entries_per_index(depth) * entry_index + entry_offset(depth, page_size)` (`uvm_mmu.c:563-566`).

### 3.2 Physical address bounds

| Path | Field | Bits | Shift | Reach |
|---|---|---|---|---|
| PTE, system aperture | `NV_MMU_PTE_ADDRESS_SYS` | 31:4 (28 b) | 12 | **2^40 = 1 TiB** |
| PTE, video aperture | `NV_MMU_PTE_ADDRESS_VID` | 28:4 (25 b) | 12 | **2^37 = 128 GiB** |
| PTE, peer aperture | `NV_MMU_PTE_ADDRESS_VID` + `ADDRESS_VID_PEER` | 28:4 + 31:29 | 12 | 128 GiB per id, 8 ids |
| PDE, big half (word 0) | `ADDRESS_BIG_SYS` / `ADDRESS_BIG_VID` | 31:4 / 28:4 | 12 | 1 TiB / 128 GiB |
| PDE, small half (word 1) | `ADDRESS_SMALL_SYS` / `ADDRESS_SMALL_VID` | 63:36 / 60:36 | 12 | 1 TiB / 128 GiB |
| PDE peer fields (hardware only) | `ADDRESS_BIG_VID_PEER` 31:29, `ADDRESS_SMALL_VID_PEER` 63:61 | 3 b each | — | **never written by UVM** |

`maxwell_dev_mmu.h:39-42` (big half), `:54-58` (small half, `NV_MMU_PDE_ADDRESS_SHIFT 0xc`),
`:73-75`, `:102` (PTE). `make_pde_maxwell` (`maxwell_mmu.c:64-124`) emits only
`APERTURE_BIG/SMALL` and `ADDRESS_BIG/SMALL_SYS` or `_VID`, so **page tables themselves must live
in system or video memory, never in a peer aperture** — even though the hardware defines peer
fields in the PDE. `[S]`

`poisoned_pte_maxwell` (`:299-315`) documents the video-memory bound directly: the poison address
`0x1bad000000` "has to fit within 37 bits (max address width of vidmem)". `[S]`

### 3.3 Page-table allocation sizes

`allocation_size(depth, page_size) = entry_size(depth) << index_bits(depth, page_size)`
(`maxwell_mmu.c:173-181`), used as the physical allocation size (`uvm_mmu.c:521`, `:537`,
`:865-867`) and to build `mmu_kernel_chunk_sizes` for both big-page modes (`uvm_mmu.c:618-640`,
`:2446-2447`):

| Mode | Depth 0 (directory) | 4K PTE table | Big PTE table |
|---|---|---|---|
| 64 KiB big page | 8 << 14 = **128 KiB** | 8 << 14 = **128 KiB** | 8 << 10 = **8 KiB** |
| 128 KiB big page | 8 << 13 = **64 KiB** | 8 << 15 = **256 KiB** | 8 << 10 = **8 KiB** |

**Geometry note `[I]`**: the physical table is 8 bytes per index, i.e. one packed dual-half PDE per
index (`NV_MMU_PDE__SIZE 8`, `maxwell_dev_mmu.h:59`; both halves are written into one `NvU64` by
`make_pde_maxwell`), while `entries_per_index = 2` at depth 0 is the **host-side** bookkeeping (two
child pointers per index, big and small). The physical slot computation itself lives in
`uvm_page_tree.c`, which is not in this archive (§5A-3) — worth confirming before trusting any
Maxwell page-table writer's directory stride. This project's Rust writer writes one `u64` per
`pde_index` (`src/nvidia/kernel/uvm_page_tree.rs:233`, `:249`), which matches the packed-PDE
reading.

### 3.4 Per-aperture page size and peer identity windows

- Largest page size is aperture dependent (`uvm_mmu.c:154-169`): video mappings are clamped to
  `gpu->mem_info.max_vidmem_page_size`; system **and peer** mappings use
  `1 << __fls(hal->page_sizes())`, i.e. the mode's big page size. The source comment at `:154-157`
  states peer mappings take the biggest page size.
- **Peer identity mappings** (`uvm_mmu.c:2384-2426`) are created **only** when
  `gpu->parent->peer_copy_mode == UVM_GPU_PEER_COPY_MODE_VIRTUAL` and the peer has memory; size =
  `ALIGN_UP(peer->mem_info.max_allocatable_address + 1, page_size)`, asserted
  `<= UVM_PEER_IDENTITY_VA_SIZE`; NVSwitch-connected pairs add 47-bit fabric routing bits (not
  applicable to GM107).
- Peer window bases (`uvm_mmu.c:2450-2462`) =
  `gpu->parent->peer_va_base + UVM_PEER_IDENTITY_VA_SIZE * uvm_id_gpu_index(gpu_id)`. Prior `[A]`:
  `uvm_mmu_init_gpu_peer_addresses` (`0x5ebf0`) fills 16 peer-window entries at `gpu + 0xd0`,
  **1 TiB apart** — consistent with a 1 TiB `UVM_PEER_IDENTITY_VA_SIZE`, whose definition is in a
  header this pass could not read.

### 3.5 Fixed PTE fields UVM always writes (MMU v1)

VALID = 1 (bit 0); PRIVILEGE = 0 (bit 1); ENCRYPTED = 0 (bit 3); LOCK = 0 (bit 35); KIND =
`PITCH` (bits 43:36); COMPTAGLINE = 0; READ_DISABLE = 0 (bit 62); VOL (bit 32) =
`!(flags & UVM_MMU_PTE_FLAGS_CACHED)`; READ_ONLY (bit 2) and WRITE_DISABLE (bit 63) =
`(prot == UVM_PROT_READ_ONLY)` (`maxwell_mmu.c:221-284`; `make_sked_reflected_pte_maxwell`
`:289-297` sets VALID + KIND `SMSKED_MESSAGE`). `[S]`

Unmapped/poison entries: `unmapped_pte_maxwell` (`:198-211`) returns 0 for 4K pages and
`VALID=0 | PRIVILEGE=1 | VOL=0` for big pages; `poisoned_pte_maxwell` (`:299-315`) is a read-only
video PTE at `0x1bad000000` with PRIVILEGE set. The comment there states the impossible-address
backup "will trigger an interrupt starting with GM20x. On earlier GPUs the upper bits will be
silently dropped" — GM107 is pre-GM20x, so on GM107 only the PRIV violation identifies a bad PTE.
`[S]`

### 3.6 Two inaccuracies in NVIDIA's own comments (no functional effect)

- `maxwell_mmu.c:256` says `// aperture 34:32`; the hardware field is **34:33**
  (`maxwell_dev_mmu.h:87`). The code uses `HWVALUE64`, so it writes the real field.
- `maxwell_mmu.c:274` says `// comptagline 61:44`; the hardware field is **60:44**
  (`maxwell_dev_mmu.h:95`). UVM writes 0, so nothing depends on it.

Both are comment-only defects with no functional consequence, but they matter to anyone reading
the source as a specification. `[S]`

---

## 4. What this establishes

1. On GM107 MMU v1 the peer id is a **3-bit field at PTE bits 31:29**, values 0..7, written only
   for peer apertures, with `APERTURE = 1` at bits 34:33.
2. A peer aperture addresses **128 GiB per peer id** (25-bit field at bits 28:4, 4 KiB
   granularity); bits 31:29 are the top of the 28-bit system address field in the system case,
   whose reach is **1 TiB**.
3. The VA space is **40 bits (1 TiB)** in both big-page modes; page tables themselves may only
   live in system or video memory.
4. Peer identity mappings exist only in `UVM_GPU_PEER_COPY_MODE_VIRTUAL`, sized by the peer's
   allocatable memory and placed `UVM_PEER_IDENTITY_VA_SIZE` apart from `peer_va_base`.
5. The stock driver never selects a peer aperture on an M10 pair (apertures 9/11 only, plus an RM
   `GNS` P2P verdict), so the peer path is present but unused.

---

## 5. What still requires a transfer

### 5A. File/archive transfer only — no hardware needed

1. `uvm_types.h` — numeric aperture enum (the binary implies SYS = 9, VID = 11, peers =
   `aperture & 7`), `UVM_APERTURE_PEER_ID`, `UVM_MAX_GPUS`, `UVM_PEER_IDENTITY_VA_SIZE`.
2. `uvm_gpu.h` / `uvm_gpu.c` — `peer_va_base`, `peer_copy_mode` selection,
   `uvm_gpu_peer_aperture` pair/direction table, `uvm_gpu_get_peer_mapping`.
3. `uvm_page_tree.c` — the physical PDE slot computation, to confirm the 8-byte packed PDE per index
   against `entries_per_index = 2`.
4. `uvm_mmu.h` — `uvm_mmu_mode_hal_t`, `UVM_MMU_PTE_FLAGS_*`, `uvm_page_directory_t`.
5. `diff -rq` between the extracted (nvidia-srv) tree and
   `reference/open-gpu-kernel-modules-580.178.04` for the two Maxwell files.
6. `nvidia-uvm.ko` (SHA `cfb887ea…49c6`) if instruction-level re-verification of
   `make_pte_maxwell` is wanted.

### 5B. Physical / live machine — cannot be settled offline

1. Which big-page mode GM107 actually runs (64 KiB vs 128 KiB). RM decides at runtime; it fixes
   the index bits, the table sizes and the peer mapping page size.
2. The peer ids actually allocated for the M10 pairs, and whether any are allocated at all (runtime
   table at `g_uvm_global + 0x13a`, direction dependent; stock reports `GNS`).
3. `peer_copy_mode` on this system: if it is not `VIRTUAL`, the peer identity mappings are never
   created and the 1 TiB windows at `gpu + 0xd0` stay empty.
4. Whether a peer-aperture PTE produces working M10↔M10 traffic at all. The known-good reference
   (m10dis, same 580.178.04 branch) does **not** use the peer aperture: it builds a
   **system-memory** aperture PTE whose address field carries the owner GPU's BAR1 bus address as
   the requester sees it. That depends on the requester's 1 TiB system-aperture reach and on the
   test platform's BAR1 layout — a live PCIe fact. Standing safety rule for that platform: never
   touch a GPU BAR through `/dev/mem`.
5. GM107 vs GM20x poison behaviour (upper address bits silently dropped pre-GM20x).
6. The VA range RM actually grants the M10's UVM VA space (whether the full 40-bit tree is usable).
7. `max_vidmem_page_size` on this card, i.e. whether video mappings are clamped below the mode's
   big page size.

---

## 6. Files

- Local archive copies of the extracted 580.178.04 UVM tree, members
  `abi/mmu/{maxwell_mmu.c,maxwell_dev_mmu.h,mmu.c}` plus `abi/mmu/provenance.json`.
- Project code reviewed read-only: `src/nvidia/src/uvm/mmu_v1.rs`,
  `src/nvidia/kernel/uvm_page_tree.rs`.
- Prior closed-module dossier: `analysis/closed-driver-580/peer-p2p-recovery.md`.

---

## Provenance

**Source analysis.** *GM107 Maxwell MMU v1 — peer ID bit field and address bounds* — internal
section **Phase 3 (offline)**, prepared **2026-12-04**.

**Scope of the underlying work.** Offline research only: no repository was edited, the target
hardware was not accessed, no clock was changed, and no hardware experiment was started. Every
operation was a read — archive members streamed to stdout, `grep`/`sed`/`nl`, `shasum`. Target:
NVIDIA 580.178.04, Tesla M10 (GM107), Maxwell-1 profile, **MMU v1**.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver ·
`[O]` observed in a log or run artifact · `[A]` static analysis (binary / instruction-level read) ·
`[D]` decompiler pseudocode · `[E]` executed original instructions (emulation / oracle) ·
`[S]` source reading · `[S†]` prior source study, cited but not re-verified here ·
`[I]` inference — not established by the cited evidence.
