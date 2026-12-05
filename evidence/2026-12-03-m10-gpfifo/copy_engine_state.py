"""Connect the M10 PTOP entries to PMC changes in the archived physical trace."""
import argparse
import json
from pathlib import Path


def capture(trace, polls):
    topology = {}
    control = []
    local_access = {}
    with trace.open() as stream:
        for line, raw in enumerate(stream, 1):
            row = raw.split()
            if len(row) < 6 or row[0] not in ("R", "W") or row[1] != "4":
                continue
            reg, value = (int(v, 16) for v in row[4:6])
            offset = reg - 0xfd000000
            if 0x22700 <= offset < 0x22800 and row[0] == "R":
                assert topology.setdefault(offset, value) == value
            if offset in (0x104f10, 0x106f10):
                local_access[line] = (row[0], offset, value)
            if offset == 0x200:
                control.append((line, row[0], value))
    # PTOP ENUM records describe runlist and reset-bit index. ENGINE_TYPE ends
    # the chain on this chip. See Linux Nouveau gk104_top_parse.
    engines = {}
    entry = {}
    for off, value in sorted(topology.items()):
        kind = value & 3
        if not kind:
            continue
        if kind == 2:
            if value & 4:
                entry["reset_bit"] = (value >> 9) & 31
            if value & 16:
                entry["runlist"] = (value >> 21) & 15
        if kind == 3:
            entry["type"] = (value & 0x7ffffffc) >> 2
        if not value >> 31:
            engines[entry["type"]] = entry
            entry = {}
    result = {}
    for kind, name in [(1, "CE0"), (3, "CE2")]:
        engine = engines[kind]
        mask = 1 << engine["reset_bit"]
        edges = []
        for prev, curr in zip(control, control[1:]):
            if prev[1] == "R" and curr[1] == "W" and prev[2] ^ curr[2] == mask:
                edges.append(dict(line=curr[0], enabled=bool(curr[2] & mask),
                                  before=hex(prev[2]), after=hex(curr[2])))
        assert [e["enabled"] for e in edges] == [True, False]
        enabled = sum(bool(int(s["0x200"], 16) & mask) for s in polls.values())
        register = 0x104f10 if name == "CE0" else 0x106f10
        next_line = edges[0]["line"] + 1
        assert local_access[next_line] == ("R", register, 0)
        assert local_access[next_line + 1] == ("W", register, 0)
        result[name] = dict(local_register=hex(register), read_line=next_line,
                            write_line=next_line + 1, read_value=0, written_value=0, **engine, stock_transitions=edges, standalone_enabled_polls=enabled)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock_trace", type=Path)
    parser.add_argument("standalone_polls", type=Path)
    args = parser.parse_args()
    print(json.dumps(capture(args.stock_trace, json.loads(args.standalone_polls.read_text())), indent=2))
