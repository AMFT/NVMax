"""Replay the GM107 class database offline and check it against the physical M10 reply.

The class descriptor list the original's engine-table constructor builds for a GM107 comes from
the original 580.178.04 instructions (the same object `tools/check_gm107_classlist.py` runs).
The prunes and the resulting class lists are produced here by `class_list()`, which applies
explicit row filters over that table.

    python3 tools/check_gm107_class_db.py \
        --mmio <stock-guest-mmio.trace> \
        --resources <guest-pci-resources> \
        --pci-config <m10-pci-header.bin> \
        --stock <stock-classlist-comparison.json>

The model is checked in the three states of the display fuse (BAR0 0x21c04,
`NV_FUSE_STATUS_OPT_DISPLAY`):

    cold at the constructor and the sweep    98 classes   == the recorded offline reply
    fuse at the sweep only                   90 classes   == the stock reply minus 0xa083
    fuse at the constructor and the sweep    91 classes   == the physical reply, id for id and in
                                                         the same order

What this tool does, precisely: the original 580.178.04 instructions produce the **descriptor
rows**, and `class_list()` then applies **explicit row filters** over that table. The tool does
**not** itself vary the value of 0x21c04 between the constructor and the sweep; the three states
are the row filters that correspond to the three outcomes.

The evidence behind the three states is not uniform, and this tool does not blur it:

* the **98** is a recorded receipt - the offline replay reply, reproduced id for id;
* the **91** and its ordered 91/91 match against the physical reply are observations of the
  original instructions with the engine callbacks still stubbed;
* the **90** is an observed count from that same replay, but there is no independent ordered
  90-id receipt. The row-filter model yields the stock reply minus 0xa083, and that ordered
  identity is this model's result, not a receipt.

The middle state is the distinction: sampling the fuse at the sweep alone is **one class short**
of the physical reply, because the `0xa083` deletion is decided by the displayless predicate
`_nv030928rm`. A NOT_SUPPORTED callback is not needed to explain the difference: the original's
own instructions, with the fuse sampled at each of the two phases, produce all three answers.

The results are *models* of the original's prune rules, applied to the table the original's own
instructions built - not measurements of the board. The writer trace and the evidence classes are
in reports/maxwell-gm107-class-list.md, which this tool does not write.
"""
import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

ENGINE_INVALID = 0xB33B1500
ENGINE_DISPLAY = 0x55952E00
ENGINE_COPY1 = 0x793CEB01
CLASS_A083 = 0xA083

# The three states the display fuse can be in.
#
# The fuse is the word at BAR0 0x21c04 (`NV_FUSE_STATUS_OPT_DISPLAY`), which
# `_nv030372rm` reads as `~val & 1`: the display engines are present when bit 0
# is clear. On the M10 the word reads 0 five times on a cold board and 1 124
# times after the final board PMC write.
#
# The three states below are **row filters over the original's own table**. They
# are not a replay that feeds a different fuse value into the constructor and
# the sweep: this tool applies the filters that correspond to the three
# outcomes, so that each outcome can be checked against a receipt.
#
#   cold at the constructor and the sweep -> 98 classes, the recorded offline reply
#   fuse at the sweep only                -> 90 classes, the physical reply minus 0xa083
#   fuse at the constructor and the sweep -> 91 classes, the physical reply, id for id
#
# Two different prunes are involved. The eight display classes are deleted by
# class id along a path the disassembly shows: when the display engine's
# PreInit answers 0x56, the driver collects the classes that engine owns and
# deletes each of them. No PreInit status is observed on the board, so that
# path is a candidate and not an observation. The 0xa083 deletion is a
# separate, explicit class-id deletion, and it is what the three outcomes
# disagree about.
#
# The constructor/sweep attribution is not this tool's: it comes from the
# original-instruction replay with the engine callbacks still stubbed, which
# produced these three counts. This tool checks that the counts and the id
# lists are the ones that replay produced.
FUSE_COLD = "cold at the constructor and the sweep"
FUSE_SWEEP_ONLY = "fuse at the sweep only"
FUSE_CONSTRUCTOR_AND_SWEEP = "fuse at the constructor and the sweep"


def load_registers(mmio, resources, pci_config):
    """The M10's BAR0 reads and its PCI header, exactly as check_gm107_classlist.py takes them."""
    config = pci_config.read_bytes()
    if len(config) < 64:
        raise SystemExit("a complete PCI header is required")
    identities = struct.unpack_from("<I", config, 0)[0], struct.unpack_from("<I", config, 44)[0]
    if identities != (0x13BD10DE, 0x116010DE):
        raise SystemExit("capture must be from the NVIDIA M10 board")
    rows = [line.split() for line in resources.read_text().splitlines()]
    bars = []
    for index in (0, 1, 3):
        start, end = (int(word, 16) for word in rows[index][:2])
        if end <= start:
            raise SystemExit("expected populated M10 GPU apertures")
        bars.append((start, end - start + 1))
    registers = {}
    with mmio.open() as trace:
        for line in trace:
            fields = line.split()
            if len(fields) < 6 or fields[:2] != ["R", "4"]:
                continue
            offset = int(fields[4], 16) - bars[0][0]
            if 0 <= offset < bars[0][1]:
                registers.setdefault(offset, int(fields[5], 16))
    if (registers.get(0), registers.get(0xA00)) != (0x1173D0A2, 0x117A203D):
        raise SystemExit("trace must contain matching M10 chip identity reads")
    for offset in (0, 8, 44):
        mirrored = struct.unpack_from("<I", config, offset)[0]
        registers.setdefault(0x88000 + offset, mirrored)
    return registers, bars


def class_list(rows, removed_engines=(), removed_classes=()):
    """gpuGetClassList: the database without the invalid rows, minus the pruned ones, with a
    class equal to the previous one skipped."""
    out, previous = [], 0
    for klass, engine in rows:
        if klass == 0xFFFFFFFF or engine == ENGINE_INVALID:
            continue
        if engine in removed_engines or klass in removed_classes:
            continue
        if klass == previous:
            continue
        out.append(klass)
        previous = klass
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mmio", type=Path, required=True)
    parser.add_argument("--resources", type=Path, required=True)
    parser.add_argument("--pci-config", type=Path, required=True)
    parser.add_argument("--stock", type=Path, required=True,
                        help="the recorded physical class-list comparison")
    parser.add_argument("--offline", type=Path,
                        help="the recorded offline replay reply to compare id for id")
    args = parser.parse_args()

    import check_rmapi_binary as rm

    registers, bars = load_registers(args.mmio, args.resources, args.pci_config)
    # The archived guest placed this function at 01:00.0. IRQ is an inert fixture.
    pci = dict(domain=0, bus=1, slot=0, function=0, vendor=0x10DE, device=0x13BD,
               subsystem_vendor=0x10DE, subsystem=0x1160, irq=0, bars=bars)
    case = rm.GpuSequence("gm107-class-db", registers, pci=pci)
    gpu = case.gpu

    base, count = rm.E.q(gpu + 0xD90), rm.E.d(gpu + 0xD98)
    rows = [struct.unpack("<II", rm.E.read(base + 8 * index, 8)) for index in range(count)]

    # The three fuse states, each one a prune set over the original's own rows.
    cold_both = class_list(rows, removed_engines=(ENGINE_COPY1,), removed_classes=(CLASS_A083,))
    fuse_sweep_only = class_list(rows, removed_engines=(ENGINE_DISPLAY, ENGINE_COPY1),
                                 removed_classes=(CLASS_A083,))
    fuse_both = class_list(rows, removed_engines=(ENGINE_DISPLAY, ENGINE_COPY1))

    stock = json.loads(args.stock.read_text())
    stock_classes = [int(value, 16) for value in stock["classes"]]

    report = {
        "subject": "GM107 (Tesla M10) class list: construction, pruning and the Rust "
                   "runtime's coverage",
        "original_driver": {"sha256": rm.DIGEST},
        "chip_dispatch": {
            "installer": "_nv005978rm",
            "chip_index_encoder": "_nv006052rm",
            "gm107": {"arch": 0x11, "impl": 0x07, "chip_index": 0x18},
            "gm107_accessors": {
                "gpu+0x2e8": {"function": "_nv030499rm", "rows": 0x31,
                              "table": "0x30021c40"},
                "gpu+0x2f0": {"function": "_nv030658rm", "rows": 1, "table": "0x30021dc8"},
                "generic": {"function": "_nv030557rm", "rows": 0x36, "table": "0x30021de0"},
            },
        },
        "descriptor_list": {
            "count": len(rows),
            "rows": [[f"0x{klass:x}", f"0x{engine:x}"] for klass, engine in rows],
        },
        "class_database": {
            "builder": "_nv030181rm",
            "dropped": [[f"0x{klass:x}", f"0x{engine:x}"]
                        for klass, engine in rows if engine == ENGINE_INVALID],
            "after_builder": len([1 for _, engine in rows if engine != ENGINE_INVALID]),
        },
        "base_preinit_sweep": {
            "function": "_nv031220rm",
            "removals_in_the_replay": [
                {"class": "0xb0b5", "engine": "0x793ceb01",
                 "via": "_nv030260rm(gpu, 0x793ceb01)",
                 "reason": "copy engine 1 has no engine object"},
                {"class": "0xa083", "engine": "0x7ef3cb00", "via": "_nv030258rm(gpu, 0xa083)",
                 "reason": "the displayless predicate _nv030928rm returned 0"},
            ],
            "deleter_semantics": "_nv013519rm resumes scanning at the removed index after "
                                 "compacting (0x105e1c4b-0x105e1c4d), so it removes every row "
                                 "that matches the filter",
        },
        "displayless_predicate": {
            "function": "_nv030928rm",
            "call_site": "0x105d8123 -> je 0x105d83b8 -> _nv030258rm(gpu, 0xa083)",
            "evaluation_order": [
                "GPU+0x6d63 != 0 -> true immediately, neither child is inspected",
                "*(GPU+0x1f70) != 0 and its +0x190a == 0 -> false",
                "GPU+0x1f58 != 0 -> false (tested for null only)",
                "GPU+0x6d64 != 0 -> true (reached only when the two tests above did not decide)",
                "registry key 0x34c5e680 reads 1 -> true (reached only when the test above did "
                "not decide)",
                "the registry read fails or its value is not 1 -> false",
            ],
        },
        "display_class_pruning": {
            "site": "0x105d8064 (per-engine PreInit dispatcher _nv026850rm(gpu, child)) "
                    "-> 0x105d82a0",
            "condition": "the engine's PreInit answers 0x56 and the engine descriptor is "
                         "0x55952e00",
            "action": "_nv030463rm(gpu, &count, array, 0x55952e00) collects the classes that "
                      "engine owns and _nv030258rm deletes each of them by class id",
            "classes": ["0x73", "0x917a", "0x917b", "0x917e", "0x927c", "0x9470", "0x9471",
                        "0x947d"],
        },
        "display_fuse": {
            "word": "0x21c04",
            "name": "NV_FUSE_STATUS_OPT_DISPLAY",
            "reader": "_nv030372rm returns ~val & 1: the display engines are present when "
                      "bit 0 is clear",
            "board_reads": "the M10 reads 0 five times on a cold board and 1 124 times after "
                           "the final board PMC write; the reads are ordered, and the order "
                           "does not by itself establish that the PMC write latched the word",
            "class": "T",
        },
        "fuse_states": {
            FUSE_COLD: {
                "count": len(cold_both),
                "classes": [f"0x{value:x}" for value in cold_both],
                "prune_set": {"removed_engines": ["0x793ceb01"], "removed_classes": ["0xa083"]},
                "receipt": "the recorded offline replay reply",
                "class": "E",
            },
            FUSE_SWEEP_ONLY: {
                "count": len(fuse_sweep_only),
                "classes": [f"0x{value:x}" for value in fuse_sweep_only],
                "prune_set": {"removed_engines": ["0x55952e00", "0x793ceb01"],
                              "removed_classes": ["0xa083"]},
                "receipt": "the physical reply without 0xa083: the eight display classes are "
                           "gone and 0xa083 is deleted as well",
                "class": "E",
            },
            FUSE_CONSTRUCTOR_AND_SWEEP: {
                "count": len(fuse_both),
                "classes": [f"0x{value:x}" for value in fuse_both],
                "prune_set": {"removed_engines": ["0x55952e00", "0x793ceb01"],
                              "removed_classes": []},
                "receipt": "the physical reply: the same ids in the same order",
                "class": "E",
            },
        },
        "original_instruction_replay": {
            "source": "the original 580.178.04 instructions with the engine callbacks still "
                      "stubbed, with the display fuse sampled at the constructor and the sweep",
            "configurations": {
                FUSE_COLD: {"classes": 98},
                FUSE_SWEEP_ONLY: {"classes": 90},
                FUSE_CONSTRUCTOR_AND_SWEEP: {"classes": 91, "ordered_match_with_stock": "91/91"},
            },
            "note": "the counts and the ordered 91/91 match are observations of that replay; the "
                    "fuse_states above are this tool's row filters over the original's own table",
            "class": "O",
        },
        "replay_result": {
            "count": len(cold_both),
            "classes": [f"0x{value:x}" for value in cold_both],
        },
        "displayless_model": {
            "count": len(fuse_both),
            "classes": [f"0x{value:x}" for value in fuse_both],
            "prune_set": {"removed_engines": ["0x55952e00", "0x793ceb01"], "removed_classes": []},
            "matches": "the 91 ordered ids of the physical reply (the set and the relative "
                       "order)",
        },
        "stock_reply": {
            "source": stock.get("source", "the recorded physical comparison"),
            "count": len(stock_classes),
            "classes": [f"0x{value:x}" for value in stock_classes],
        },
    }
    report["difference"] = {
        "stock_only": [f"0x{value:x}" for value in stock_classes
                       if value not in set(cold_both)],
        "replay_only": [f"0x{value:x}" for value in cold_both if value not in set(stock_classes)],
        "sweep_only_vs_stock": [f"0x{value:x}" for value in fuse_sweep_only
                                if value not in set(stock_classes)],
        "sweep_only_missing_vs_stock": [f"0x{value:x}" for value in stock_classes
                                        if value not in set(fuse_sweep_only)],
    }

    print(f"descriptor rows        {len(rows)}")
    print(f"class database rows     {report['class_database']['after_builder']}")
    print(f"{FUSE_COLD}: {len(cold_both)}")
    print(f"{FUSE_SWEEP_ONLY}: {len(fuse_sweep_only)}")
    print(f"{FUSE_CONSTRUCTOR_AND_SWEEP}: {len(fuse_both)}")
    print(f"physical reply          {len(stock_classes)}")
    print(f"model == physical reply (ids and order) {fuse_both == stock_classes}")

    ok = fuse_both == stock_classes
    # The sweep-only state is one class short of the physical reply, and the
    # class it is short is 0xa083. The comparison is on the ordered list, so a
    # reordered or duplicated list would fail it.
    sweep_only_expected = [value for value in stock_classes if value != CLASS_A083]
    sweep_only_same = fuse_sweep_only == sweep_only_expected
    print(f"fuse at the sweep only == the physical reply without 0xa083 (ids and order) "
          f"{sweep_only_same}")
    ok = ok and sweep_only_same

    if args.offline:
        recorded = [int(value, 16) for value in
                    json.loads(args.offline.read_text())["classes"]]
        same = recorded == cold_both
        print(f"cold == recorded offline reply (ids and order) {same}")
        ok = ok and same

    print(json.dumps(report["difference"], indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
