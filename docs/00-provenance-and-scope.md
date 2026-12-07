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

Upstream attribution and licence files are preserved verbatim in this repository:
`NOTICE.txt` and `licenses/supported-gpus.txt` are byte-identical to the fork point
(upstream blobs `044e122c…` and `9a1f7c6e…`). Two further licence files were added on
2026-12-05 and are **not** fork-point files:

| File | What it is | Provenance |
|---|---|---|
| `licenses/nvdriver-LICENSE.txt` | upstream NVDriver's root `LICENSE` — MIT, *Copyright (c) 2026 QuixiAI / Eric Hartford* | byte-identical to upstream blob `0a0beaae94cc36f5cd7aed954fa2c42fe8dbe3d6` (1080 bytes), retrieved 2026-12-05 |
| `licenses/COPYING-GPL-2.0.txt` | the GNU General Public License, version 2 | verbatim FSF text from `https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt`, 17,984 bytes, sha256 `edaef632cbb643e4e7a221717a6c441a4c1a7c918e6e4d56debc3d8739b233f6` |

Two qualifications matter for compliance:

1. **Upstream had no `LICENSE` file at the fork point.** It was added upstream one day later,
   on 2026-12-01, by commit `33ff608a884fad3d16b41701ae23a78fa357ca4d` ("Add MIT LICENSE and
   unify repository SPDX/Cargo/module licensing"), which also relicensed upstream's
   `kernel-open/` and `tests/vm/` SPDX headers from GPL-2.0 to MIT. At the fork point
   `kernel-open/nvidia/gpu_owner.c` carries `SPDX-License-Identifier: GPL-2.0`, so the C shim
   exported here remains a GPL-2.0 derivative — which is why the GPL-2.0 text is in this tree.
2. **NVIDIA's own licence file is not reproduced here.** The open-kernel tag this work derives
   from (`580.178.04`) ships a single `COPYING` (19,391 bytes) that grants MIT for the
   individual files and embeds an older editorial revision of the same GPL-2.0 text. The
   canonical FSF text is used instead; the licence is the same document in both.

## 2. What was exported, and from where

The exported state is the **latest committed state** of the crew's work at the time of
publication — `592b7c0`, 2026-12-07 10:29 CST on the main line, `a8e43af`, 2026-12-05
14:22 CST on the Phase 2/3 branch, and `0db77d5`, 2026-12-07 10:29 CST on the delta1 line.
Three branches carry the newest work and they are **not merged into each other**, so all
three are represented here rather than silently reconciled.

| Area | Source ref | Commit | Contents |
|---|---|---|---|
| `driver/` | branch `minimax/m10-identity-4i0k` | `592b7c03cd4f3894c860a87404b60a8f46037c41` (2026-12-07 10:29 CST) | 66 files under `src/` that differ between the fork point and this tip |
| `kernel/` | same branch | `592b7c03cd4f3894c860a87404b60a8f46037c41` | 23 files under `kernel-open/` that differ between the fork point and this tip |
| `kernel/phase2/` | branch `antigravity/m10-phase2-multidie` | `a8e43af62462af60eb1fa88f97a0224fad0f2f89` (2026-12-05 14:22 CST) | the 22 files the Phase 2 and Phase 3 commits touch, at upstream paths, plus `phase2.patch` |
| `delta1/` | branch `claude/m10-delta1-eviction` | `0db77d591f2fb950f881c5bb92f73cf9a2422410` (2026-12-07 10:29 CST) | the 11 files this line changes from its merge-base `2203061`, at upstream paths, plus `delta1.patch` |
| `driver/patches/` | branches `codex/m10-claude-phase1`, `codex/m10-cuda-timing`, `codex/preserved-bus-info-v2-20261204` | `b4001df373cfd0452e05435b1060c0b372863908`, `aab608e1abb0d11c9b889d10bcd9944e2702eda4`, `ea62c7ee70ac1ffd8287d586c2f6272dc66362b7` | three unmerged lines, as patches |
| `tools/` | same branch, plus capture tooling | `592b7c03cd4f3894c860a87404b60a8f46037c41` | curated tooling; see `tools/README.md` |
| `tests/` | same branch | `592b7c03cd4f3894c860a87404b60a8f46037c41` | 9 files under `tests/` that differ between the fork point and this tip |
| `docs/`, `evidence/` | crew analyses and run records | — | see below |

`kernel/phase2/` is deliberately **not** re-pinned. Its branch has advanced past `a8e43af`
by one commit, but that commit touches only an excluded path, so the published content is
unchanged and the measured suite totals in `docs/09` still describe exactly what is
published here.

### The exported driver tip, in lineage order

`148a29c` (short-timeout trial) → `6a91ef8` (**owned GM107 flush page + PCI bus mastering**)
→ `dd29b9b`, `7ef80f4`, `6baa119`, `8e30a1f`, `c8acc61`, `f61a410` (GM107 graphics FIFO,
semaphore waits, framebuffer partition geometry) → `b82f67a` (owned-flush line tip,
2026-12-04 16:03) → `542d123` (preserve a pre-existing GM107 GR-FIFO register-list change —
**authorship unverified**) → `aff4fe1` (**per-channel identity instrumentation**) → `883ccf9`
(identity capture harness: runner repoint, guest assertions, sampler banner) → `a1035c6`
(**stock GM107 GR floorsweep block**) → `397494b` (floorsweep geometry notes, so a run can prove
the block executed) → `30799aa` (**computed `0x418880` GPC MMU mirror** — closed negative, see
`docs/13-gm107-gpc-mmu-mirror.md`) → `2203061` (a note-code disjointness gate step; `tools/`)
→ `06a05b5` (**bounded owner drain at unload, with a timeout and a warning**; `kernel-open/`)
→ `16304d6` (`READ_ONCE`/`WRITE_ONCE` on every `runtime_parked` access; `kernel-open/`)
→ `2e1ff2f` (formatting only; `src/nvidia/tests/gr_netlist_pack.rs`) → `de6f7f3`
(**accept any GM107 board status with bit 2 set** — the die carries an extra pending
bit 1 that predates driver observation; `src/nvidia/src/gpu/gm107_board.rs`) → `3f3650c`
(**non-x86-64 hosts report `Unknown`** — there are no CPUID leaves to scan, so Apple
Silicon development machines no longer fail the build; `src/nvidia/src/hypervisor.rs`)
→ `4c079ce` (**always pass `firmware_class.path`** — level ≥ 5 bring-up requests the
firmware containers regardless of `m10_cold_board`, so the guest loader always points at
the repo copy; `tools/vm/run_vfio_guest.py`) → `592b7c0` (**log errno and raw values for
the M10 capacity register reads** — the lease read collapses every failure to `~0U`, so
the kernel log now distinguishes `-ERANGE`, `-ENODEV` and an all-ones response;
`kernel-open/nvidia/pci_driver.c`).

Three commits between `2e1ff2f` and `592b7c0` touch only paths this repository does not
export, so they contribute no published content: `dde2808` (an excluded host-BMC tool and
an internal analysis note), `fb35b74` (a root-level build file) and `b572df0` (an internal
verification log).

## 3. What is *not* merged into the exported tip

Three lines of committed work are not ancestors of the exported tip. They are shipped as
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
3. **`0003-preserved-bus-info-v2.patch`** (`8678fd1` → `ea62c7e`, one commit) — a preserved
   pre-existing `BUS_GET_INFO_V2` change across `rmapi_engine.rs`, `rmapi/channel.rs`,
   `rmapi/gpu.rs` and `rmapi/gpu_tests.rs` (729 insertions), whose original authorship could not be
   established.

**These patches are diffs between commits on their own lines, not add-ons to the exported tip.**
Verified against the exported tip: `0001` does not apply (`rmapi_engine.rs:194`,
`fifo/gm107.rs:5`); `0002` applies cleanly; `0003` applies only for its three
`src/nvidia/src/rmapi/` files, because `rmapi_engine.rs:173` conflicts with the identity
instrumentation that rewrote that file. `driver/README.md` records each patch's own base.

Two further unmerged commits carry no driver or kernel code and are not exported: `7c5a45c`
(an evidence directory for the 2026-12-03 native-CUDA retry) and `b243d6c` (one report file for the
2026-12-02 single-M10 attempt).

The Phase 2 kernel hardening is likewise a separate branch; see `kernel/README.md`.

## 4. Work that had not landed anywhere at publication

**None.** Every line of work described in `docs/` is now committed, and the Phase 2/3 branch
state is published in `kernel/phase2/`.

The most recent change of this kind: the **Phase 3 offline peer-route and PEX8747
ACS/multicast scaffolding** and its `P3-AC1`..`P3-AC8` unit tests were described in an earlier
revision of this document as *approved, not committed*. They have since landed as three commits
on `antigravity/m10-phase2-multidie` and are exported here:

| Commit | What it adds |
|---|---|
| `be26bbd` | Phase 3 (Maxwell peer PTE): bounds-checked 4 KiB peer VRAM and PeerWindow mapping |
| `14ad4f7` | Phase 3 (peer routes): route-record, crash-journal, lease and mailbox lifecycle engine |
| `c9739a7` | Phase 3 (PEX8747): opt-in ACS relax and sub-1 TiB multicast lifecycle |

Four review commits followed them on the same branch and are also exported: `13b6b1c` (bound the
owner drain at unload with a timeout and a warning), `89ca6c4` (`READ_ONCE`/`WRITE_ONCE` on every
`runtime_parked` access), `10a1f0b` (drop `-Wno-format` from the offline AER build) and `a8e43af`
(make the offline AER gate pass under gcc as well as clang). The specification and validation
matrix remain in `docs/10-…` and `docs/11-…`; the code is now in `kernel/phase2/`.

Three items that were outstanding when this export was first assembled have since landed and are
reflected here:

- The **floorsweep block** is committed (`a1035c6`, `397494b`) and its line is **closed negative** —
  see `docs/12-gm107-floorsweep-block.md`.
- The **authorized re-run of the paired identity capture** ran on 2026-12-05; the corrected
  instrumentation worked, and the driver still fails at the same place. See `docs/03-…` §10 and
  `docs/02-…` §10.
- The **`0x418880` mirror fix** is committed (`30799aa`) and is in the exported tip. It was built,
  gated and run on the die: `gr418880` reads `1`, six floorsweep registers match stock for the first
  time, and the stall did not move — a second **closed negative**. See
  `docs/13-gm107-gpc-mmu-mirror.md`.

## 5. Deliberate exclusions

| Excluded | Why |
|---|---|
| Raw multi-megabyte guest MMIO traces and full guest console logs | size; they stay in the project's private evidence store. `evidence/` keeps summaries and structured records. |
| The crew's internal coordination notes | they are working files, not documentation. `docs/` contains cleaned, standalone documents. |
| `tools/t620/idrac_power.py` | host BMC administration, not driver tooling; it also carries an internal BMC address. |
| Inference-workload labs: `m10-layer8`, `m10-experts80`, `m10-moe-layer`, `m10-moe-lab`, `qnext-expert-graph`, `bench/`, `vm/m10-expert-dispatch`, `vm/t620-expert-guest`, `vm/t620-cpu-placement` | workload experiments, not bring-up, verification or capture tooling. |
| Artifact-collection helpers that embed a private host address | guardrail. |
| The `analysis/` and `reports/` paths the delta1 line changes | internal analysis notes and raw guest console logs; neither is driver, kernel, tooling or test content. |
| Excluded paths inside `delta1/delta1.patch` | the patch is restricted to the exported file set. The full cumulative diff would carry the internal BMC address that `tools/t620/idrac_power.py` is excluded for, so publishing it unfiltered would defeat the exclusion. |

## 6. Guardrails observed

- No credentials, API keys, tokens, private keys or personal data in the tree.
- Where a source records that a hardware capture was reported as **direction and offset only**,
  or that a firmware payload value was deliberately not read, that restriction is preserved
  in the corresponding document.
- Nothing in this repository was produced by touching hardware during publication; the export
  is a read-only extraction of committed state plus curated run summaries.

### Redaction on export

Personal names are redacted when a file is written to this repository. The substitution is
mechanical and is applied to **every** exported file, not only the ones that needed it. Four
rules exist: a home-directory path under `/Users/` has its account-name component replaced with
`<user>`; a home-directory path under `/home/` has its account-name component replaced with
`<user>`; one first name in a source comment is replaced with "the operator"; and a
virtio-serial port name that carried an organisation identifier is replaced with a neutral one.

The rules are stated without quoting the names they remove, because quoting them here would
publish exactly what the redaction exists to withhold.

Six files are affected as of this revision:

| File | What was redacted |
|---|---|
| `tools/rmapi_binary_emulator.py` | a `/home/` path carrying another person's account name |
| `tools/check_maxwell_mc_native_prelude.py` | a `/Users/` path |
| `tools/check_gm107_fb_info.py` | two `/Users/` paths |
| `tools/check_m10_arch_info.py` | a first name in a comment |
| `tools/vm/t620-clock-ab/nouveau-init.sh` | a virtio-serial port name |
| `tools/vm/t620-clock-ab/nouveau_reference.py` | the same port name, on the creating side |

The last two are a matched pair: one side creates the port and the other looks it up by
name, so both are rewritten together and the lookup still resolves.

**Redaction must be re-applied after every extraction.** The extraction step writes verbatim
committed bytes, so a refresh that does not re-run the redaction pass silently republishes
every name and home path a previous revision removed. The maintenance script now re-applies
the rules to the whole tree after extracting, and refuses to report success while any
redaction target survives anywhere in the tree.

**This is the one place where a published file is not byte-identical to its committed source.**
Everything else in this repository is verbatim. The divergence is deliberate, it is limited to
the substitutions above, and it is reproducible: the export tooling can verify that each
published file equals its source blob *with the redaction applied*, and that no redacted name
survives anywhere in the tree. Path shape, file modes and every other byte are unchanged — the
redacted defaults were machine-specific paths that only resolved on the machine they were
written on, so no working behaviour is lost.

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

# Phase 2 + Phase 3 is a separate branch; expect conflicts, see kernel/README.md
git apply /path/to/NVMax/kernel/phase2/phase2.patch
```

`phase2.patch` is the **cumulative** diff from the Phase 2 branch base `017928b` to `a8e43af`, so
it carries the Phase 2 deltas, the three Phase 3 commits and the four review commits in one patch
(22 files). `kernel/phase2/` publishes the same 22 files at their `a8e43af` content under upstream
paths — including Rust under `kernel/phase2/src/`, because Phase 3 is not kernel-only. The files
and the patch are generated from the same commit range, so they cannot disagree.

The patches in `driver/patches/` are **not** add-ons to the state above. Each is a diff between two
commits on its own line, and `0001` — the one carrying the Maxwell interrupt-service guard — does
not apply to it. **The results below were verified against a full checkout at the exported tip
`2e1ff2f`, not against the fork-point-plus-`cp` tree above** — `0002` touches `tests/` and
`tools/`, which the `cp` procedure does not update, so it applies cleanly in one tree and fails in
the other:

```sh
# 0001 + 0002 belong to a tree at af9af16, applied in that order:
git checkout af9af16
git apply /path/to/NVMax/driver/patches/0001-maxwell-service-guard-access-trace-and-queue-discriminator.patch
git apply /path/to/NVMax/driver/patches/0002-cuda-timing-and-whole-guest-deadline-reporting.patch

# 0003 belongs to a tree at 8678fd1; against the exported tip only its three
# src/nvidia/src/rmapi/ files apply:
git apply --include='src/nvidia/src/rmapi/*' /path/to/NVMax/driver/patches/0003-preserved-bus-info-v2.patch
```

`driver/README.md` records the verified result for each patch against the exported tip.

`tools/` mirrors the upstream `tools/` layout and can be copied over it directly;
`tools/capture/` and `tools/identity-trial/` are additions.

## 10. How this snapshot is maintained

This repository is a **published snapshot**, not the working repository. The crew's development
history lives in a private Forgejo repository; what appears here is re-extracted from it. The pin
table in §2 is the contract: every area records the exact commit it was extracted from, so a
reader can tell precisely which committed state they are looking at.

**The refresh trigger is a number, not a memory.** For each area:

```sh
git -C <working-repo> rev-list --count <pinned-commit>..<branch-tip>
git -C <working-repo> diff --name-only <pinned-commit> <branch-tip> -- <area-path>
```

A refresh is due when **any area is 5 or more commits behind** its branch tip. Landing a phase is
also a reason to refresh, regardless of the count, because the docs describe what has and has not
been committed.

**A refresh is a script, not a hand procedure.** The extraction rule is mechanical — *the files
that differ between the fork point and the chosen tip*, per area — so it is implemented as a
script that:

1. verifies that the pins it holds still match the pin table in this document, and refuses to run
   if the two disagree;
2. re-extracts every area at the current tips, updating only files that are already exported and
   **reporting** rather than silently adding anything new, so `tools/` curation stays a human
   decision;
3. regenerates `kernel/phase2/phase2.patch` and the phase2 file set from the same commit range;
4. refuses outright to write any path on the §5 exclusion list;
5. never pushes. Publishing is a separate, deliberate act.

What the script cannot do is write prose. After every extraction the pin table, the lineage list,
the READMEs and any measured figures in `docs/` are updated by hand, the tree is swept for
credentials and private addresses, and the diff is reviewed before it is committed.

The script also enforces the redaction in §6: it writes every file through the substitution
filter, refuses to finish if a personal name survives anywhere in the tree, and its `verify` mode
checks each published file against its source blob *with the redaction applied* — so the one
deliberate divergence from verbatim is itself mechanically checkable.

The script itself is **deliberately not published here**: it operates against the private working
repository and its remotes, which are not part of this snapshot.
