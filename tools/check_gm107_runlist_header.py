"""Execute the original GM107 KernelFifo selector, substituting only topology lookup."""
import json
import sys
from pathlib import Path

from check_maxwell_noncontext_regions import GM107_HAL_INDEX, load_emulator


def check(module):
    cpu = load_emulator(module)
    cpu.reset()
    fifo, chip, runtime, gpu = [cpu.allocate(size) for size in (0x10000, 0x1000, 0x1000, 0x1000)]
    cpu.write(chip + 16, GM107_HAL_INDEX.to_bytes(2, "little"))
    cpu.write(runtime + 16, (2).to_bytes(2, "little"))
    cpu.call("_nv005912rm", fifo, chip, runtime)
    assert cpu.q(fifo + 0x1f0) == cpu.by_name["_nv040411rm"]
    functions = {address: name for address, _, name in cpu.functions}
    lookup = functions[cpu.q(fifo + 0x1b8)]
    cases = []

    def topology(args):
        assert list(args[:5]) == [gpu, fifo, 0, 0xd334df00, 3]
        cpu.wd(args[5], graphics)
        return 0

    cpu.install(lookup, topology)
    for graphics in (0, 4):
        for runlist in (0, 4):
            result = cpu.call("_nv040411rm", gpu, fifo, runlist) & 255
            assert result == int(graphics == runlist)
            cases.append(dict(graphics=graphics, runlist=runlist, emit=result))
    return dict(selector="_nv040411rm", lookup=lookup, cases=cases)


if __name__ == "__main__":
    print(json.dumps(check(Path(sys.argv[1])), indent=2))
