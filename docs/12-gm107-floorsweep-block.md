# The GM107 floorsweep block — implemented, executed, closed negative

**Summary.** The graphics floorsweep block that stock GM107 programs during FIFO setup was ported to
the standalone driver as a single switchable variable, gated offline, and run twice on the die. The
second run proves the block executed and wrote the same nine registers with the same values stock
writes — and every stall observable stayed byte-identical. **A correct, stock-matching floorsweep
block does not move the stall. GR floorsweep configuration is not the cause.** The die's real
geometry is now read from hardware rather than inferred from stock's writes: 1 GPC, 5 TPCs.

---

## Evidence-class legend

**[T]** observed on real hardware or in the proprietary 580.178.04 driver's own execution ·
**[O]** read out of a captured log, run artifact or machine-generated report ·
**[A]** static analysis of source · **[D]** decompiled proprietary code ·
**[E]** external or emulated knowledge · **[S]** reading of the capture and analysis tooling ·
**[I]** inference, not established by any of the above.

---

## 1. What was ported

Stock GM107 writes a floorsweep block during FIFO setup, between the `0x418880` mirror and the
partition writes (`0x4188ac` / `0x408850` / `0x408958`) — trace lines 304281–304290, immediately
before 304291–304295 **[T]**. The port places the block in exactly that position, inside
`FifoSettings::apply_with`, and makes it a **single variable**: `const GM107_FLOORSWEEP: bool` in
`rmapi_engine.rs`, with a `gm107_floorsweep` field on `LiveEngine` and restore wired into
`release_gm107_userd`.

Three files changed:

| file | change |
|---|---|
| `src/nvidia/src/gpu/gr_init.rs` | `fn tile_map` → `pub fn tile_map`. Visibility only; the GV100 path's behaviour is unchanged. |
| `src/nvidia/src/fifo/gm107.rs` | New `FloorsweepState` holding the block plus its capture/restore; `FifoSettings::apply_with` takes `Option<&mut FloorsweepState>`. `FifoSettings` itself is byte-identical to the baseline. |
| `src/nvidia/kernel/rmapi_engine.rs` | The `GM107_FLOORSWEEP` variable, the `LiveEngine` field, and the restore hook. |

## 2. Every value is computed from the die — no trace literals

| quantity | source |
|---|---|
| GPC count | `0x120078 & 0x1f` |
| per-GPC TPC count, `word_4` | `0x502608 + 0x8000 * gpc` (bits 4:0 and 20:16) |
| `total` | sum of the per-GPC counts — the branch GV100 is proven to take |
| `share` | `ceil(2^23 / total) & 0xffffff` |
| tile map | GM107's **fixed four-word** writer at `0x418980..0x41898c`: eight 3-bit fields per word, field *i* at bits `4i..4i+2`, LSB first, value = the TPC's index within its GPC. Owner map and `row_offset` come from the existing validated `tile_map()`. |
| `0x500914` | `((row_offset << 8) & 0xf00) | (count & 0xf)`, per GPC |
| `0x500910` | `(total & 0x1ff) | ((word_4 & 0xf) << 16)`, per GPC |
| `0x500918`, `0x41bfd4` | `share` |
| `0x503018` | `|= 1`, on GPC0 only |

Every register is **captured before it is written**, and `restore` undoes the block in reverse.
`release_gm107_userd` calls it **before** the `FifoSettings` restore, so a refused FIFO restore cannot
leave the block programmed.

## 3. Offline verification

**Unit tests — 5 pass** **[O]**, including `floorsweep_stock_matches_the_gm107_trace`, which feeds a
GM107-shaped mock die (1 GPC, 5 TPCs, `word_4` 4) and requires exactly `0x503018=1`,
`0x418980=0x43210`, `0x418984/0x418988/0x41898c=0`, `0x500914=0x105`, `0x500910=0x40005`,
`0x500918=0x19999a`, `0x41bfd4=0x19999a`, in that position; plus a restore test and an
off test asserting that with the variable off exactly the baseline's 11 writes occur, no floorsweep
register is read or written, and restore is a no-op.

**The kernel-module gate took three iterations** **[O]**, and the reason is worth recording:

- **v1** grew `FifoSettings` from 48 to ~244 bytes by holding the capture arrays inline. Four
  `R_X86_64_GOTPCREL` relocations appeared — two `memcpy` in `LiveEngine::activate_legacy`, one
  `memset` in `FifoSettings::capture`, one in `apply_with`. `nm` showed why: the baseline leaves
  `memcpy`/`memset` **undefined** for the kernel to resolve, while v1 had pulled compiler_builtins'
  **weak local** definitions into the module (the baseline defines only `strlen`).
- **v2** restored `FifoSettings` to its exact baseline shape and moved the state into
  `FloorsweepState`. GOT relocations fell 4 → 1; `memcpy` was no longer locally defined. The survivor
  was a `memset` in the monomorphised `apply_with<Gm107Bar1Registers>` that `FloorsweepState::apply`
  inlines into.
- **v3** moved `tile_map`'s 256-byte output buffer off `apply`'s stack into a `FloorsweepState` field,
  so it is zeroed once at construction rather than on every call. **GOT relocations: 0**, with only
  `strlen` locally defined — matching the baseline.

**Full gate: 37 PASS / 0 FAIL**, exit 0, `tests passed 1072 failed 0`, and the PASS step set `diff`s
identical to the pre-existing `initial-gate.log` **[O]**. `check_kernel_module.py` passes all ten
checks with zero GOT relocations; `reports/kernel-module-codegen-validation.json` regenerated itself
and lists `U memcpy` / `U memset` among the undefined kernel symbols, so the baseline's resolution
shape is restored.

Rollback was kept throughout: the baseline module and the pre-floorsweep sources were preserved
before the first build.

## 4. Two deliberate deviations, one of them pre-existing

- **Restore at teardown.** `0x503018` is put back to its captured value. Stock never clears it — it is
  never written again and not cleared at unload — so the port differs from stock in exactly this one
  respect, deliberately, so the trial is reversible **[T]**.
- **Pre-existing, not introduced here.** The validated baseline module has
  `GM107_DIAG_KEEP_FB_TIMEOUT = true`, so `0x2a04` is rewritten with its captured value rather than
  stock's `(captured & 0xc0000000) | 0x3fffffff`. That diagnostic deviation is already inside the
  baseline module and was left alone, because changing it would make the trial two variables instead
  of one **[T]**.

## 5. First trial — no observable change, and the negative was *not* yet provable

Tag `20261205-103534-663861`, module `082286ba…`, gate 37/37, runner quiet interval 60/60 clean.
The failure was the same as the baseline, from the same cause (`guest_run_rc=1`), and every
observable was identical: `put/get/fetch` `0xa`/`0x9`/`0xa` at all six phases; semaphore `ff70`/`fff0`
`1`/`0`; CUDA readback 0/64 with every word zero; all CUDA calls `status=0`; teardown note
`4d430013` = `fffffff0`; `NV_RS_VFIO_RMMOD_FAIL` with `rmmod_ok=false` **[T]**.

That run was **not** recorded as a negative, because no artifact evidenced that the block executed:
`pci-check-cuda-*.trace` is an **strace** of the CUDA client, not an MMIO trace;
`pci-check-client-*.log` is the RM-API call record. No artifact for that tag contains a single
`W`/`R` MMIO line. Searching the tag's artifacts for `0x503018`, `0x418980`, `0x418984`, `0x500914`,
`0x500910`, `0x500918` and `0x41bfd4` returns zero hits — and so does searching for `0x418880` and
`0x400500`, which `apply_with` certainly writes. **The silence was a coverage gap, not evidence of
absence** **[O]**.

## 6. Second trial — the block executed, and the line closes negative

A diagnostic-only build added five bring-up notes (`0x4d56_0001`–`0x4d56_0005`; the code range was
verified free first) recording the geometry the block computed and how many registers it wrote. **No
register sequence and no register value changed** — a note, not a second variable. Module
`c6c2d9e1…`, gate 37 PASS / 0 FAIL **[O]**.

Tag `20261205-105741-690326`, marker cleared, pre-flight clean. All five notes are present, in order,
immediately before the `0x4d55_xxxx` GR-bringup notes **[T]**:

| note | field | value | meaning |
|---|---|---|---|
| `4d560001` | `gpcs` | `00000001` | 1 GPC |
| `4d560002` | `total` | `00000005` | 5 TPCs |
| `4d560003` | `row_offset` | `00000001` | tile-map row offset |
| `4d560004` | `share` | `0019999a` | `ceil(2^23 / 5)` = 1677722 |
| `4d560005` | `written` | `00000009` | 9 registers written |

**This converts the previous run's inference into an observation: the block executed on the live die
and wrote nine registers.** The geometry is now read from the die rather than inferred from stock's
writes, and every value matches what the unit test asserts from the stock trace — so the block wrote
exactly the values stock writes **[T]**:

`0x503018 |= 1`; `0x418980 = 0x43210`; `0x418984` / `0x418988` / `0x41898c = 0`; `0x500914 = 0x105`;
`0x500910 = 0x40005`; `0x500918 = 0x19999a`; `0x41bfd4 = 0x19999a`.

It also retires the `total`-branch question in practice. That branch — sum versus max-per-GPC, selected
by `graphics+0x15ca` — was undecidable from a 1-GPC trace, and on this die it remains undecidable in
principle, but it cannot matter: `sum = 5` and `max × 1 = 5` coincide, and the value actually written,
`0x500910 = 0x40005`, is what stock writes.

**Verdict — closed, negative.** Every observable is identical to the baseline:

| observable | baseline | floorsweep (note build) |
|---|---|---|
| unit0 `put` / `get` / `fetch` | `0xa` / `0x9` / `0xa` at all six phases | identical |
| semaphore `ff70` / `fff0` | `1` / `0` at all six phases | identical |
| `command_ok` / `command` / `flush` | `1` / `0107` / `00048800` at all six | identical |
| CUDA readback | 0/64, every word `00000000` | identical |
| teardown note `4d430013` | `fffffff0` (−16, `EBUSY`) | identical |
| `NV_RS_VFIO_RMMOD_FAIL` / `rmmod_ok` | yes / false | identical |
| `guest_run_rc` | 1 | 1 |
| `qemu_rc` / `timed_out` / `restored_to_nvidia` | 0 / false / true | identical |
| `0x56` (`NOT_SUPPORTED`) RM calls | many | 39 |

Stated plainly: **a correct, stock-matching floorsweep block does not move the stall at all. GR
floorsweep configuration is not the cause.**

## 7. What this narrows

The command is fetched by GR (`fetch = put`) and never retired (`get` stuck at `0x9`), with the
semaphore never signalled and `cuCtxSynchronize` returning 0 regardless. With GR partitioning now
excluded, that points **downstream of floorsweep — toward the retirement/semaphore path** rather than
GR partitioning **[I]**. See *02-semaphore-stall-anatomy.md* §10.

## 8. Where the code lives

Both changes are committed on the driver's Maxwell branch, one commit per change:

| commit | subject |
|---|---|
| `a1035c62fc376a1e13680bcc1f0634a0ba424b71` | Program stock GM107 GR floorsweep before the partition writes |
| `397494bfbbaec7e75dfd3c7afabba913eb247a68` | Record floorsweep geometry so a run can prove the block executed |

Extraction fidelity was checked in both directions: before committing, the three source files were
hashed against the build tree's pre-floorsweep backups and matched exactly, so the build tree's known
drift from the repository could not leak in; after committing, all three blobs at `HEAD` were hashed
against the on-disk sources that produced the gated module and matched exactly **[O]**.

Run artifacts for both trials were deliberately **not** committed; they live in the build tree on the
test host. `evidence/README.md` lists the tags and outcomes.

## 9. Next step — taken, and closed negative

The next isolated step was the `0x418880` mirror fix, with its own offline gate: revert to the
computed mirror `0xf300187f & read(0x100c80)`, which yields 1 on this die because
`0x100c80 = 0x208001`. The alternative — moving `0x100c80` bit 0 and the page-table big-page size to
128 KiB together — changes the page-table format and carries a far larger blast radius, and was not
taken.

**It has since been implemented and executed** (`30799aa`, tag `20261205-111704-714114`): `gr418880`
reads `1` on the die, six floorsweep registers agree with stock for the first time, and every stall
observable is unchanged — a second closed negative. See *13-gm107-gpc-mmu-mirror.md*. What remains
open is in *02-semaphore-stall-anatomy.md* §8.

---

## Provenance

Derived from the crew's floorsweep implementation and trial reports of **2026-12-05**: the
implementation and its three-iteration module-gate history, the first trial and its coverage-gap
analysis, and the note build with the geometry read from the die and the negative verdict. Hardware
observations referenced: `20261205-103534-663861` (first trial) and `20261205-105741-690326` (note
build). The block's register sequence and placement derive from the identified stock GM107 MMIO
buffer, trace lines 304281–304295.

Evidence-class legend: **[T]** observed on real hardware or in the proprietary driver's execution ·
**[O]** observed in a log, run artifact or generated report · **[A]** static analysis of driver
source · **[D]** decompiled proprietary code · **[E]** external or emulated knowledge · **[S]** reading
of the capture and analysis tooling · **[I]** analyst inference, not established by the above.
