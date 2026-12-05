# Provenance and scope

**Summary.** This repository is the crew's Maxwell work as a **delta against upstream
NVDriver**, not a standalone buildable tree. Everything here was produced between
2026-11-30 and 2026-12-05 on the Tesla M10 (GM107) bring-up. This document records exactly
which upstream commit the delta is measured against, which committed state was exported,
what is deliberately absent, and how to apply the pieces.

---

## 1. Relationship to upstream

NVMax is a port of **[NVDriver](https://github.com/nvdriver/nvdriver)**. The crew's work
begins at the last upstream commit in the fork:

| | |
|---|---|
| Fork point (last upstream commit) | `f002da37b2975830c6b7dabfac14ca219a631558` — 2026-11-30, *"Port Tier 1 & Tier 2 580.178.04 subsystems"* |
| Upstream project | `nvdriver/nvdriver` (previously `QuixiAI/nvdriver`) |
| Everything after the fork point | the crew's work, and the subject of this repository |

Upstream attribution and licence files are preserved verbatim at the repository root
(`NOTICE.txt`, `licenses/`).

## 2. What was exported, and from where

The exported state is the **latest committed state** of the crew's work at the time of
publication (2026-12-05). Two branches carry the newest work and they are **not merged into
each other**, so both are represented here rather than silently reconciled.

| Area | Source ref | Commit | Contents |
|---|---|---|---|
| `driver/` | branch `minimax/m10-identity-4i0k` | `883ccf973f9a38d0ddb906fe3d76dd834fcbded4` (2026-12-05 09:21 CST) | 64 files under `src/` that differ between the fork point and this tip |
| `kernel/` | same tip | `883ccf9` | 23 files under `kernel-open/` that differ between the fork point and this tip |
| `kernel/phase2/` | branch `antigravity/m10-phase2-multidie` | `f4f9d4ebcd9611126fedc92e753c0ba01e50a8f8` (2026-12-05 09:18 CST) | the Phase 2 C-shim commit's 14 files, plus `phase2.patch` |
| `driver/patches/` | branches `codex/m10-claude-phase1`, `codex/m10-cuda-timing` | `b4001df373cfd0452e05435b1060c0b372863908`, `aab608e1abb0d11c9b889d10bcd9944e2702eda4` | two unmerged lines, as patches |
| `tools/` | same tip, plus capture tooling | `883ccf9` | curated tooling; see `tools/README.md` |
| `docs/`, `evidence/` | crew analyses and run records | — | see below |

### The exported driver tip, in lineage order

`148a29c` (short-timeout trial) → `6a91ef8` (**owned GM107 flush page + PCI bus mastering**)
→ `dd29b9b`, `7ef80f4`, `6baa119`, `8e30a1f`, `c8acc61`, `f61a410` (GM107 graphics FIFO,
semaphore waits, framebuffer partition geometry) → `b82f67a` (owned-flush line tip,
2026-12-04 16:03) → `542d123` (preserve a pre-existing GM107 GR-FIFO register-list change —
**authorship unverified**) → `aff4fe1` (**per-channel identity instrumentation**) → `883ccf9`
(identity capture harness: runner repoint, guest assertions, sampler banner).

## 3. What is *not* merged into the exported tip

Two lines of committed work are not ancestors of the exported tip. They are shipped as
patches in `driver/patches/` so nothing is lost, and applying them is a deliberate act:

1. **`0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch`**
   (`af9af16` → `b4001df`, three commits) — most importantly the **Maxwell interrupt-service
   guard**: the GV100 service routine polls PGRAPH `0x400100` and may touch PBDMA units 2..13,
   `0x100e60`, `0x259c`, `0x2a00` and Volta-only `0x407024`/`0x419bf0`, none of which the stock
   GM107 trace reads, so on Maxwell it returns early. Also the bounded GM107 access-trace
   recorder and the two-sample queue discriminator.
2. **`0002-cuda-timing-and-whole-guest-deadline-reporting.patch`** (`b4001df` → `aab608e`,
   two commits) — monotonic-clock CUDA API markers and separate reporting of the configured
   whole-guest deadline versus observed API timestamps.

The Phase 2 kernel hardening is likewise a separate branch; see `kernel/README.md`.

## 4. Work that had not landed anywhere at publication

- The **floorsweep block** (stock `0x503018 |= 1`, tile map `0x418980`,
  `0x500910`/`0x500914`/`0x500918`, `0x41bfd4`) — approved, not committed.
- The **Phase 3 offline peer-route and PEX8747 ACS/multicast scaffolding** and its
  `P3-AC1`..`P3-AC8` unit tests — approved, not committed. Its specification and validation
  matrix are in `docs/10-…` and `docs/11-…`.
- The **authorized re-run of the paired identity capture** with the corrected instrumentation
  — not run. `docs/03-…` states plainly that the capture that did run missed its purpose.

## 5. Deliberate exclusions

| Excluded | Why |
|---|---|
| Raw multi-megabyte guest MMIO traces and full guest console logs | size; they stay in the project's private evidence store. `evidence/` keeps summaries and structured records. |
| The crew's internal coordination notes | they are working files, not documentation. `docs/` contains cleaned, standalone documents. |
| `tools/t620/idrac_power.py` | host BMC administration, not driver tooling; it also carries an internal BMC address. |
| Inference-workload labs: `m10-layer8`, `m10-experts80`, `m10-moe-layer`, `m10-moe-lab`, `qnext-expert-graph`, `bench/`, `vm/m10-expert-dispatch`, `vm/t620-expert-guest`, `vm/t620-cpu-placement` | workload experiments, not bring-up, verification or capture tooling. |
| Artifact-collection helpers that embed a private host address | guardrail. |

## 6. Guardrails observed

- No credentials, API keys, tokens, private keys or personal data in the tree.
- Where a source records that a hardware capture was reported as **direction and offset only**,
  or that a firmware payload value was deliberately not read, that restriction is preserved
  in the corresponding document.
- Nothing in this repository was produced by touching hardware during publication; the export
  is a read-only extraction of committed state plus curated run summaries.

## 7. Evidence classes

The findings documents carry the crew's evidence markers. In short:

| marker | meaning |
|---|---|
| **[T]** | observed on real hardware, or in the proprietary 580.178.04 driver's own execution |
| **[O]** | read out of a captured log, run artifact or machine-generated report |
| **[A]** | static analysis of source |
| **[D]** / **[E]** | decompiled proprietary code / emulated or external knowledge |
| **[S]** | reading of the capture and analysis tooling itself |
| **[I]** | inference — not established by any of the above |

Each document repeats the legend it uses.

## 8. References to internal working notes

Some source comments, tool headers and evidence write-ups cite the crew's internal working
notes by file and section id — for example `MiniMax.md 4I.0k` in the identity instrumentation
and capture harness, or `Codex live trial 148a29c` in a Phase 2 test. Those notes are
deliberately **not** part of this repository. The code is published verbatim from its
committed state, so those references are left as they are; the public equivalents are:

| Internal reference topic | Public document |
|---|---|
| Identity instrumentation and the paired capture (`4I`, `4I.0j`, `4I.0k`) | `docs/03-paired-identity-capture-and-pairing-table.md` |
| Flush page, bus mastering, paired diagnostic (`§13`–`§15`, `4G`) | `docs/01-phase1-flush-page-and-bus-mastering.md`, `docs/04-upstream-diff-conclusions.md` |
| Semaphore stall, `gr400124` / `gr503018`, MMU correction (`4H`, `§16`–`§17`) | `docs/02-semaphore-stall-anatomy.md` |
| Phase 2 deltas and their offline suite | `docs/09-phase2-c-shim-recovery-and-fencing.md` |

## 9. How to apply the delta

```sh
git clone https://github.com/nvdriver/nvdriver && cd nvdriver
git checkout f002da37b2975830c6b7dabfac14ca219a631558   # the fork point

cp -R /path/to/NVMax/driver/src/. src/          # Rust driver delta
cp -R /path/to/NVMax/kernel/. kernel-open/      # C shim delta (main line)

# optional, in order — these are not merged into the exported tip
git apply /path/to/NVMax/driver/patches/0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch
git apply /path/to/NVMax/driver/patches/0002-cuda-timing-and-whole-guest-deadline-reporting.patch
git apply /path/to/NVMax/kernel/phase2/phase2.patch   # Phase 2 hardening; expect conflicts, see kernel/README.md
```

`tools/` mirrors the upstream `tools/` layout and can be copied over it directly;
`tools/capture/` and `tools/identity-trial/` are additions.
