# GM107 object identity and the `0x2254` snoop base

## Summary

Two claims treated as stock-versus-standalone differences do not survive tracing. First,
**`bar1.pdb_vram` is the BAR1 translation directory, not the compute channel's page directory** —
the earlier comparison used the wrong operand, so it is withdrawn as a stock difference and survives
only as a single open field comparison. Second, **the `0x2254` BAR1 USERD snoop base *was*
programmed**: the early readback is zero, not a stale value, so the stale-value hypothesis is removed
rather than created. Two further defects surfaced while tracing: the `PdbWords::new` doc comment
cited as corroboration is a **GV100** statement, and **bits 10 and 11 are structurally constant 0
on GM107**. Two of the source analysis's own earlier items are also corrected here.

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

This document contains `[S]`, `[O]`, `[S†]` and `[I]` evidence only.

**Withheld:** every numeric value whose only source is the capture or a capture-derived artifact —
all `bar1.*` scalars, all `instance.words` scalars, `userd_mapping.bar1_offset`,
`userd_page_table.*`, `userd_base_register_writes[*].value`, `ring_va`, and the transcript values
quoted in `analysis/closed-driver-580/fifo.md`.

**Emitted:** offsets, directions, counts, orderings, presence/absence, bit-layout meanings from
source, and values from the active run's own guest log.

---

## 1. The answers

1. **`bar1.pdb_vram` is the BAR1 translation directory, not the compute channel's PDB.** The earlier
   comparison took the active channel-instance descriptor word and compared it against a different
   object's directory base. **That ranking is withdrawn as a stock difference.** The correct stock
   operand — `stock-instance.json` → `instance.words["0x200"]` — is present in the same permitted
   artifact and is a single-field read under the capture-privacy rule.
2. **The `0x2254` snoop base was programmed.** The early readback is **zero**; the
   post-acquisition readback is `0x1000fee0`; the sole writer in that window is
   `mmu::gm107_bar1::acquire`, using stock's encoding and stock's relative ordering. The earlier
   conclusion on this point is **wrong as stated**, and the finding is demoted.
3. Two further defects surfaced while tracing: the `PdbWords::new` doc comment that was cited is a
   **GV100** statement, and **bits 10 and 11 are structurally constant 0 on GM107**, so neither can
   be a difference from stock's GM107 channel PDB.

---

## 2. Object identity

### 2.1 The artifact carries two distinct objects

`stock-instance.json` top-level keys (shape only, no scalars):

```
userd_mapping            { line, bar1_offset, size }
bar1                     { instance_vram, bind_line, pdb_vram, va_limit, pde_index, pde,
                           small_table_vram, first_small_index, invalidate_select_line,
                           invalidate_trigger_line, invalidate_select, invalidate_trigger }
userd_page_table         { first_line, last_distinct_entry_line, first_entry_bar3_offset,
                           entries, page_bytes, first_pte, last_pte, slab_vram, channel_id,
                           channel_userd_vram }
trace_sha256             <scalar>
ring_va                  <scalar>
ring_entries             <scalar>
userd_base_register_writes  [ exactly 2 × { line, value } ]
captured_range           <scalar>
instance                 { line, bar3_offset, words }      words: 132 keys, 0x0 .. 0x20c
```

Verified by shape walk: `instance.words` has **132** keys and **does** contain `0x200`, `0x204`,
`0x208`, `0x20c` (and `0x8`, `0xc`, `0x48`, `0x4c`, `0xe8`). `userd_base_register_writes` is a list
of **exactly two** entries, matching `correlate.py:67`. `[S]`

### 2.2 `bar1` — the BAR1 translation directory `[S]`

`evidence/2026-12-03-m10-gpfifo/correlate.py`:

- `:24-27` — the script's own comment: *"In this guest snapshot BAR3 offsets 0 and 0xa2000 expose
  the BAR1 instance and its root. The addresses below select trace observations only."*
  `tracked = {0xe0010000200, 0xe0010000204, 0xe0010000208, 0xe00100a2008, 0xfd001704, 0xfd100cb8,
  0xfd100cbc}`. So BAR3 offsets `0x200/0x204/0x208` belong to the object at BAR3 offset **0**, which
  the comment names the **BAR1 instance**; `0xa2008` is inside its **root** at `0xa2000`, word offset
  8 = PDE index 1.
- `:116-121` — `bind_line, bind_value = last_write(0xfd001704, first)`; `pdb_lo` from
  `0xe0010000200`, `pdb_hi` from `0xe0010000204`, `limit` from `0xe0010000208`;
  `pdb = (pdb_hi << 32) | pdb_lo`.
- `:131-136` — that `pdb` is emitted as **`bar1.pdb_vram`**, inside a dict whose `instance_vram`
  comes from the **BAR1 bind register** and whose `first_small_index` is `(userd_va >> 12) & 0x7fff`
  where `userd_va` is the **BAR1 offset** taken from `0x2254` (`:69`) and reported as
  `userd_mapping.bar1_offset` (`:137`). The whole group is indexed by BAR1 offset.
- `:126` — `assert bind_value >> 28 == 8`: the bind word's aperture nibble is video memory **for the
  BAR1 instance**.
- `:130` — `assert select == (pdb >> 12) << 4`: the MMU invalidate-select register encodes
  `pdb >> 12`, so the directory the invalidate acts on is the one `pdb` names.

Independent cross-check against the active driver: `bar1_setup.rs:93`
`pub const BAR1_BLOCK: u32 = 0x1704` — the same BAR0 offset `correlate.py` calls `0xfd001704`. And
`gm107_bar1.rs:136-147` performs the matching operation on its own BAR1 root:
`invalidate(..., pdb_phys: root, pdb_is_sysmem: false, all_va: true, all_pdb: false, hubtlb_only:
true, ...)`.

**Conclusion: `bar1.pdb_vram` is the physical base of the directory that translates BAR1 offsets. It
is not the compute channel's page directory.** `[S]`

### 2.3 `instance` — the compute channel's instance block `[S]`

`correlate.py:51-65` collects a candidate image from every BAR3 page and keeps the one whose offsets
`0x48`/`0x4c` equal `expected = (ring & 0xffffffff, (ring >> 32) | ((entries.bit_length() - 1) <<
16))` — the GPFIFO ring base and log2(entry count) taken from the standalone request. That image is
emitted as `instance = hits[0]` with its own `bar3_offset` (`:65`, `:138`), i.e. a **different BAR3
offset** from the BAR1 instance at offset 0.

Its `words` cover `range(0, 0x210, 4)` (`:63-64`), and the active driver's channel image uses exactly
those offsets for the page-directory words (`channel_image.rs:22-25`):

```
RAMIN_PAGE_DIR_BASE_LO = 0x200      RAMIN_PAGE_DIR_BASE_HI = 0x204
RAMIN_ADR_LIMIT_LO     = 0x208      RAMIN_ADR_LIMIT_HI     = 0x20c
```

So the channel's own PDB descriptor is `instance.words["0x200"]` / `["0x204"]`, with the address
limit at `["0x208"]` / `["0x20c"]` — **present in the artifact already in hand**, at the same offsets,
in a different object from `bar1.pdb_vram`. `[S]`

### 2.4 What survives of the withdrawn ranking

**The active side stands, and its provenance is the driver's own log.** `rmapi_engine.rs:3430-3448`:
when `instance_write` receives exactly `[(0x204, high), (0x200, low)]`, it reads the two words back
out of the channel's private instance through the PRAMIN window and emits `4d55_0011` (offset
`0x200`) and `4d55_0012` (offset `0x204`), returning `INVALID_STATE` on mismatch. Run 130849 `[O]`:
**12 of each**, all `4d55_0011 = 0x04880006`, `4d55_0012 = 0x00000000`.

Decoding with the GM107 encoder, `legacy_hal.rs:656-684`:

```
word_200 = ((pdb_phys as u32) & 0xffff_f000) | ((volatile as u32) << 2) | ap_bits
ap_bits  : VideoMemory = 0, SysMemCoh = 2, SysMemNcoh = 3, Invalid = 0
if chip.is_maxwell_gen2() && big_page_64k { word_200 |= 1 << 11 }     // bit 11, GM20X only
word_204 = ((pdb_phys >> 32) & 0xff) as u32                            // 40-bit PDB address
```

So for the active run: bits 1:0 = `0b10` = `PdeAperture::SysMemCoh`; bit 2 = 1 (volatile); bits
31:12 give `pdb_phys` low = `0x04880000`; `word_204 = 0`, so the directory is **below 4 GiB**. `[O]`
`[S]`

**Three defects in the original ranking:**

1. **Wrong stock operand.** It compared the active *channel-instance* descriptor against
   `bar1.pdb_vram`, the *BAR1 instance's* directory base — and that field is a plain VRAM address
   (`hex(pdb)` from two words), not a `PdbWords`-style descriptor, so it was not even the same kind
   of quantity.
2. **The corroborating doc comment is a GV100 statement.** `channel_image.rs:64-67` documents
   `PdbWords::new` as `kgmmuInstBlkPageDirBaseGet_GV100`, and its *"only the video memory case was
   observed"* refers to the aperture derivation in that GV100 routine. The active GM107 branch does
   **not** use `PdbWords::new` (bit 10 clear). The comment is therefore not evidence about the GM107
   channel PDB, and cannot support "the active run executes a stock configuration never observed".
3. **Bits 10 and 11 cannot be differences on GM107.** `encode_inst_pdb` never sets bit 10 on any chip
   (`PDB_VER2 = 1 << 10`, `channel_image.rs:36`, is used only by the GV100 `PdbWords::new` at `:69`).
   Bit 11 is set only under `chip.is_maxwell_gen2() && big_page_64k`, and `legacy_hal.rs:173-175`
   defines `is_maxwell_gen2` as `Gm200 | Gm204 | Gm206` — **GM107 is `is_maxwell_gen1`** (`:169-171`).
   The condition therefore fails on its first conjunct for GM107.

**Correction to an earlier correction.** An earlier note recorded that bit-11-clear is caused by the
explicit `big_page_64k = false` at `channel.rs:1880` "not by `is_maxwell_gen2()`". That is backwards:
on GM107 `is_maxwell_gen2()` is false, so the `&&` short-circuits and `big_page_64k` is **redundant**,
not operative. The chip predicate is the cause.

**What remains** is a single open comparison, not a difference: whether stock's GM107
`instance.words["0x200"]` carries `ap_bits = 2` and bit 2 set, or a video-memory aperture. Bits 10
and 11 are structurally 0 on both sides and drop out. The operand is a single-field read of a
permitted artifact and needs authorisation under the capture-privacy rule
(`reports/t620-m10-preupload-phase-map.md:424`).

---

## 3. The `0x2254` snoop base

### 3.1 The active run's own observations `[O]`

Run `20261204-130849-3600443`, kernel timestamps, in emission order:

| t (s) | note | register | value |
|---|---|---|---|
| 8.697213 | `4d55_0001` | — | `0x00000103` — 259 table entries verified, no mismatch |
| 8.697221 | `4d55_0002` | `BAR1_BLOCK` `0x1704` | `0x00000000` |
| 8.697225 | `4d55_0003` | `BIND_STATUS` `0x1710` | `0x00000000` |
| **8.697229** | **`4d55_0004`** | **`0x2254`** | **`0x00000000`** — early readback |
| 8.697233 | `4d55_000b` | `0x1714` | `0x40000000` |
| 8.697238 | `4d55_000c` | `0x100c80` | `0x00208001` |
| 8.697242 | `4d55_000d` | `0x17e264` | `0x3f800ff3` |
| 8.697345-8.697375 | `4d55_0007/8/9/a` ×2 | — | both marker round-trips matched |
| 9.053941 | `4d55_0013` | — | `0x00100000` — USERD cleared, 1 MiB |
| 9.053978 | `4d55_0005` | — | `0x00000002` — 2 successful reads |
| 9.053983 | `4d55_0006` | — | `0x00000000` — acquisition OK |
| **9.053987** | **`4d55_000e`** | **`0x2254`** | **`0x1000fee0`** — post-acquisition readback |

Identical `4d55_0004 = 0` / `4d55_000e = 0x1000fee0` in runs `121241` and `122020`. Both notes are
**reads**: `rmapi_engine.rs:2487-2498` (the six-register readback loop) and `:2557`
(`nv_rs_bringup_note(pci, 0x4d55_000e, self.rd32(0x2254))`).

### 3.2 The early readback is zero — no stale value, no earlier writer

The review question was that a read does not prove which writer set the register. Here the early read
is `0x00000000`, so it removes a hypothesis rather than creating one: there is **no residual or
inherited** snoop base, and nothing had programmed `0x2254` before the BAR1 acquisition. The
`4d55_0004` / `4d55_000e` pair brackets the acquisition, and the value changes from 0 to `0x1000fee0`
across it.

### 3.3 The writer is `mmu::gm107_bar1::acquire` `[S]`

`src/nvidia/src/mmu/gm107_bar1.rs`:

- `:76-81` — precondition: `io.read32(BAR1_BLOCK)? != 0 || io.read32(BIND_STATUS)? & 3 != 0 ||
  io.read32(BAR1_USERD_BASE)? != 0` → `Err(status::IN_USE)`. The acquisition **requires**
  `0x2254 == 0`. `4d55_0006 = 0x00000000` proves it did not refuse, so `0x2254` was 0 on entry — an
  independent confirmation of §3.2 from the return status, not only from the read note.
- `:88-93` — `binding.userd = (1 << 28) | (va >> 12) as u32`.
- `:97` — `bind_and_probe(io, instance, root, use_aperture)`: BAR1 instance bind at `:131`, MMU
  invalidate at `:136-147`, then `use_aperture` at `:148`.
- `:98` — `crate::fifo::load::set_bar1_userd_base(io, 1, va)`.
- `:99-101` — `if io.read32(BAR1_USERD_BASE)? != binding.userd { return Err(INVALID_STATE) }` — the
  driver verifies its own write.

`fifo/load.rs:728-739` gives the encoding: `base = (offset >> 12) & 0x0fff_ffff` when
`enable & 0xff != 0`, then `io.write32(BAR1_USERD_BASE, base | (enable & 1) << 28)`. With
`enable = 1` and `va >> 12 = 0xfee0`: `0x1000_0000 | 0x0000_fee0 = 0x1000fee0` — **exactly the
observed readback**. `0x2254` is therefore a single global BAR0 register, written once, not a
per-channel register (`fifo.md:50` places `userdBar1MapStartOffset` in `userdInfo` at
KernelFifo+0x398, a per-FIFO field).

### 3.4 The `fifo_bringup` path did not run — and is not in this ladder `[S]`+`[O]`

- `fifo_bringup.rs:86` `const NOTE_USERD_BASE: u32 = 0x4649_000d`; `:822-826` calls
  `load::set_bar1_userd_base(&mut io, 1, 0)` inside `if outcome == Ok(NvStatus::OK)` and notes the
  result. Note the argument: **offset 0**, so it would write `0x10000000` — enable set, page index 0.
- `fifo_bringup.rs:64` `pub(crate) const NOTE_STAGE: u32 = 0x4649_0001`; `adapter_start.rs:760` and
  `:1305` emit it with `STAGE_NOT_RUN = 0xffff_0003` when the stage does not run.
- `adapter_start.rs:1022` documents `fifo_bringup` as part of **Levels 5–9**. Run 130849 used
  `--bringup-level 3`.
- **The 130849 note-code inventory contains no `4649`-prefixed code at all** — not `0x4649_0001`
  (stage), not `0x4649_000d` (snoop base), not `0x4649_0300` (`NOTE_READBACK`, whose unconditional
  `log_registers(..., &READBACK, NOTE_READBACK)` at `:827` includes `0x2254` at index 8), not
  `0x4649_0400` (`AFTER_UNLOAD`). So the whole stage is absent, not merely its PostLoad branch.

**Grep artifact, recorded so it is not re-derived.** A naive `grep 4649` on the console log returns 5
hits at lines 200-204. All five are the single boot timestamp `[ 0.446497]` — the digit string
`446497` contains `4649`. There is no `4649` note, so the earlier finding of "no `4649xxxx` note of
any kind" is correct.

**The two writers conflict if both run.** `fifo_bringup`'s step writes page index 0, which would
clobber `acquire`'s verified `0x1000fee0`; and if it ran *before* `acquire`, `acquire` would have
refused with `IN_USE` at `:78`. Neither happened, so the PostLoad step ran neither before nor after.

### 3.5 Encoding and ordering agree with stock

- **Encoding.** `load.rs:733-738` is the same formula `fifo.md:129` records for `_nv040417rm` /
  `kfifoSetupBar1UserdSnoop_GM107`: `0x2254 = 0x10000000 | offset >> 12`.
- **Ordering.** Stock: `correlate.py:129`
  `assert last < select_line < trigger_line < matched_maps[0] < snoop[0]["line"]` — invalidate select,
  invalidate trigger, the 1 MiB BAR1 mapping, then the snoop write. Active: BAR1 instance bind
  (`gm107_bar1.rs:131`) → invalidate (`:136-147`) → aperture map, marker round-trip, USERD clear,
  unmap (`rmapi_engine.rs:2514-2549`) → snoop write (`:98`) → verify (`:99`). **Same relative order.**
- **Window size.** Active `4d55_0013 = 0x00100000`; stock `userd_mapping.size = 0x100000` (a literal
  in `correlate.py:137`). Both 1 MiB.
- **BAR1 region.** Active `va >> 27 == 1`; stock `correlate.py:123` asserts `userd_va >> 27 == 1`.
  Both windows sit in the same BAR1 region under the 128 KiB big-page format.

### 3.6 The "two artifacts do not reconcile" item is retracted

An earlier item claimed `correlate.py:67`'s "exactly two writes" conflicts with `fifo.md:50`'s
read-back at transcript line 167137. **It does not.** `correlate.py:39` skips every row that is not
`W`, so it counts **writes only**; 167137 is a **read**, invisible to it. A read-back of a non-zero
value is satisfied by the earlier write and requires no further write. `stock-instance.json` itself
records `userd_base_register_writes` as exactly two entries, consistent with `correlate.py:67`. This
was the same error class the review flagged — treating a read as evidence about a writer.

### 3.7 What remains genuinely open on `0x2254`

- **Page index.** Active `0xfee0` (BAR1 offset `0xfee0000`). Stock's PostLoad step uses offset 0,
  and `fifo.md:278` records that stock's snoop base points at a BAR1 range *different* from the
  kernel channels' USERD offsets, concluding those channels do not use the preallocated block —
  marked `[I]` there. A different page index is a **difference, not an established error**.
  `fifo.md:386` (open question 5) still lists "role of the preallocated block and 0x2254" as
  unsettled.
- **Unload clear.** `fifo_bringup.rs:653` (`run_unload` → `set_bar1_userd_base(io, 0, 0)`) and
  `gm107_bar1.rs:41` (`UserdBinding::release`) both clear the register and verify it. Run 130849
  never unloaded the module (`rmmod_ok: false`, `clean_unload: false`), so this run gives **no
  evidence either way**.
- **Why `0x4649_0001` was not emitted** for a stage that did not run — `adapter_start.rs:760`/`:1305`
  should emit `STAGE_NOT_RUN`. Absent. Cause undetermined; one-line check.

---

## 4. The corrected ranking

| Prior rank | Status now |
|---|---|
| 1 — PDB in system memory where stock's is video memory | **Withdrawn as a difference.** Wrong stock operand, GV100-only corroboration, and bits 10/11 structurally 0 on GM107. Reduces to one open single-field comparison (`instance.words["0x200"]` bits 1:0 and 2). |
| 2 — BAR1 USERD snoop base did not run | **Demoted and re-stated.** The snoop base *was* programmed, with stock's encoding and stock's relative ordering. The step that did not run belongs to `fifo_bringup`, which is in Levels 5–9 and outside this run's level-3 ladder. |
| 3 — directory words have no GM107 oracle; two disagreeing `0x208` formulas | **Retired as a behavioural difference.** A separate analysis of the two `0x208` VA-limit formulas found they produce a bit-identical `0x208`/`0x20c` pair (`0x0000ffffffffff` either way, XOR `0x0`) on the exact channel inputs of this run, and that the disagreement is inert at every `encode_inst_pdb` call site in the tree. What survives is a **documentation defect**: `channel_image.rs:83-85` documents `(vaLimit & mask) | 0xfff` while the code applies no mask, and `legacy_hal.rs:678` applies both a mask and a subtraction. Anyone who later raises a Gm107 `limit` above `2^40 − 1`, or adds a call site with `va_base != 0`, re-opens a real divergence. |
| 4 — bulk zeroing of the whole `0x1000` page | Unchanged. |
| 5 — GM107 slot order uncorroborated | Unchanged. |
| 6 — latent `gp_base_lo` masking | Unchanged. |

**Net effect:** the top of the earlier ranking was carried by two claims that do not survive tracing.
Ranks 4–6 are now the leading reachable differences, and the surviving `0x208` item is a
documentation defect rather than a behavioural one.

---

## 5. Uncertainty

1. **Stock's channel-instance `0x200` is still unread here.** Whether stock's GM107 channel PDB uses
   a video-memory aperture or SysMemCoh+volatile is undetermined. The operand is
   `stock-instance.json` → `instance.words["0x200"]`; the active operand (`0x04880006`) is already
   public from the driver's own log. Needs authorisation under the capture-privacy rule
   (`reports/t620-m10-preupload-phase-map.md:424`).
2. **Whether GM107's real encoder could set bit 10 or 11 is argued from this codebase's encoder.**
   `legacy_hal.rs:671-675` is presented as "Exact `_nv040836rm`" for bit 11 on GM20X. The original
   routine was not verified against the closed driver, so "structurally 0 on GM107" is a statement
   about this codebase's encoder, not a proof about stock's.
3. **`bar1.pdb_vram`'s low 12 bits are zero** in the artifact, i.e. that object stores a bare address
   with no `PdbWords`-style descriptor flags — even though `correlate.py:122-125` decodes its root PDE
   under a 128 KiB big-page format. Why the two encodings differ was not resolved, and it is not
   needed for either answer.
4. **The `0x2254` writer attribution rests on the bracket being tight.** `4d55_0004` and
   `4d55_000e` are 0.357 s apart and `acquire` is the only `0x2254` writer in `src/nvidia` in that
   path (`gm107_bar1.rs:41`, `:98`; `fifo_bringup.rs:653`, `:824`). A writer outside `src/nvidia` —
   the preloaded observer, or a prior module instance — is excluded for the *early* side by the zero
   read and by `acquire`'s `IN_USE` precondition returning OK, but not for the post-acquisition side
   by anything except the 0.357 s window and `acquire`'s own read-back verification at `:99`.
5. **`fifo.md:278`'s stock snoop-base comparison is `[I]` in the source document**, and its operand is
   withheld. Only the structural claim is reported here (a different BAR1 range from the kernel
   channels' USERD), not the numbers.
6. **Run 130849 never unloaded the module**, so nothing here speaks to the unload clear, the
   `AFTER_UNLOAD` readback, or `UserdBinding::release`.

---

## 6. Verification performed

```sh
# object identity: shape only, no scalars
cd .../evidence/2026-12-03-m10-gpfifo
python3 -c "import json;d=json.load(open('stock-instance.json'));print(list(d.keys()));
print(list(d['bar1'].keys()));print(list(d['instance'].keys()));
print('instance.words keys:',len(d['instance']['words']));
print([k in d['instance']['words'] for k in ('0x200','0x204','0x208','0x20c')]);
print('userd_base_register_writes len:',len(d['userd_base_register_writes']))"
# -> 132 words; 0x200/0x204/0x208/0x20c all present; 2 snoop writes

# the 0x2254 bracket, all three runs
cd .../phase1-traces
for f in pci-check-level-3-20261204-*.log; do
  grep -oE "^\[ *[0-9.]+\] .*bringup note (4d550004|4d55000e|4d550006) [0-9a-f]{8}" "$f"; done
# -> 4d550004 00000000 then 4d550006 00000000 then 4d55000e 1000fee0, identical in all three

# no 4649 note code of any kind
grep -oE "bringup note 4649[0-9a-f]{4}" pci-check-level-3-20261204-130849-3600443.log | sort -u
# -> empty
grep -n "4649" pci-check-level-3-20261204-130849-3600443.log
# -> 5 hits, all the boot timestamp [ 0.446497] ("446497" contains "4649")

# every 0x2254 writer in src
grep -rn "BAR1_USERD_BASE\|0x2254" src/nvidia --include=*.rs
# -> writers: gm107_bar1.rs:41 (release), :98 (acquire); fifo_bringup.rs:653 (unload), :824 (PostLoad)
# -> readers: rmapi_engine.rs:2490, :2557; fifo_bringup.rs:157, :160 (READBACK/AFTER_UNLOAD lists)
# -> bar1_bringup.rs:13 comment only
```

Read-only throughout. No hardware, no clock changes, no repository edits, no commits, no pushes.

---

## Provenance

**Source analysis.** *Object identity of `bar1.pdb_vram`, and the `0x2254` snoop base* — internal
section **§4D** of the project's offline coordination report, written **2026-12-04**, in response to
a review of the earlier §4C ranking. The rank-3 status in §4 above incorporates the later §4E
analysis of the two `0x208` VA-limit formulas (same date).

**Scope of the underlying work.** Worked only from existing permitted stock evidence: the committed
artifacts under `evidence/2026-12-03-m10-gpfifo/`, `analysis/closed-driver-580/fifo.md`, and the
tested checkout's source. The MMIO trace was not parsed in this pass — no new capture extraction.
No hardware, no clock changes, no repository edits, no commits, no pushes.

**Evidence-class legend.** `[T]` observed on real hardware or from the original driver ·
`[O]` observed in a log or run artifact · `[A]` static analysis (binary / instruction-level read) ·
`[D]` decompiler pseudocode · `[E]` executed original instructions (emulation / oracle) ·
`[S]` source reading · `[S†]` prior source study, cited but not re-verified here ·
`[I]` inference — not established by the cited evidence.
