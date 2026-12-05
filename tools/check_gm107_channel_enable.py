"""Compare the original GM107 enable dispatch with observed off-to-on transitions."""
import json
import sys
from pathlib import Path

from check_maxwell_noncontext_regions import GM107_HAL_INDEX, load_emulator


def transitions(trace):
    previous = {}
    pending = {}
    with trace.open() as stream:
        for line, text in enumerate(stream, 1):
            row = text.split()
            if len(row) < 6 or row[0] not in ("R", "W") or row[1] != "4":
                continue
            offset = int(row[4], 16) - 0xfd000000
            channel, remainder = divmod(offset - 0x800004, 8)
            if remainder or not 0 <= channel < 2048:
                continue
            value = int(row[5], 16)
            if row[0] == "R":
                event = pending.pop(channel, None)
                if event and event[0] & 1 == 0 and value & 1:
                    yield channel, *event, value
                previous[channel] = value
            else:
                pending.pop(channel, None)
                before = previous.pop(channel, None)
                if before is not None:
                    pending[channel] = before, value, line


def compare(module, trace):
    cpu = load_emulator(module)
    cpu.reset()
    fifo, chip, runtime, gpu, resource = [
        cpu.allocate(n) for n in (0x10000, 4096, 4096, 0x5000, 4096)
    ]
    cpu.write(chip + 16, GM107_HAL_INDEX.to_bytes(2, "little"))
    cpu.write(runtime + 16, (2).to_bytes(2, "little"))
    cpu.call("_nv005912rm", fifo, chip, runtime)
    target = cpu.q(fifo + 0x2d0)
    assert target == cpu.by_name["_nv040207rm"]
    operations = []

    def read(args):
        operations.append(("read", args[3]))
        return before

    def write(args):
        operations.append(("write", args[3], args[4]))
        return 0

    cpu.install("_nv053907rm", read)
    cpu.install("_nv053912rm", write)
    cases = []
    for channel, before, command, line, after in transitions(trace):
        operations.clear()
        cpu.wd(resource + 0x274, channel)
        cpu.call(target, gpu, fifo, resource)
        address = 0x800004 + 8 * channel
        assert operations == [("read", address), ("write", address, command)]
        assert command == before | 0x400
        cases.append(dict(line=line, channel=channel, before=hex(before),
                          command=hex(command), after=hex(after)))
    assert len(cases) == 17
    return dict(original_enable="_nv040207rm", kernel_fifo_slot="0x2d0", cases=cases)


if __name__ == "__main__":
    print(json.dumps(compare(*map(Path, sys.argv[1:])), indent=2))
