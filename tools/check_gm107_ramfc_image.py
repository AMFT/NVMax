"""Execute the original RAMFC writer with the captured GM107 chip dispatch table."""
import json
import struct

import gm107_channel_world as world


def capture():
    case = world.m10_case("gm107-ramfc")
    machine = world.E
    gpu = case.gpu
    fifo = machine.q(gpu + 0x22d8)
    chan, res, group, bus, image = [machine.allocate(n) for n in (4096, 4096, 1024, 4096, 4096)]
    assert machine.q(fifo + 0x458) == machine.by_name["_nv028000rm"]
    machine.wq(chan + 0x470, res)
    machine.wq(chan + 0x398, group)
    machine.wq(gpu + 0x1f80, bus)
    # Only services outside RAMFC byte construction are replaced.
    machine.wq(bus + 0x4a8, machine.by_name["_nv028289rm"])  # flush returns success
    machine.install("_nv027715rm", lambda _: 0)  # software timeslice registration
    machine.install("_nv031390rm", lambda _: 0)  # physical (non-virtual) GPU
    machine.install("_nv052705rm", lambda a: machine.write(a[0], bytes([a[1] & 255]) * a[2]) or 0)
    cases = []
    for ring, entries, chid, privileged, timeout, mask in (
        (0x200000000, 1024, 8, 1, 0, 0),
        (0x1234567800, 256, 17, 0, 1, 5),
        (0x401008, 32, 2047, 1, 0, 2),
    ):
        machine.wd(res + 0x274, chid)
        machine.wb(chan + 0x3f8, privileged)
        machine.wb(chan + 0x36c, timeout)
        machine.wd(chan + 0x160, mask)
        machine.write(image, bytes([0xa5]) * 1024)
        status = machine.call("_nv028300rm", gpu, fifo, chan, image, ring, entries)
        assert status == 0 and machine.read(image + 512, 512) == bytes([0xa5]) * 512
        words = list(struct.unpack("<128I", machine.read(image, 512)))
        cases.append({"input": [ring, entries, chid, privileged, timeout, mask],
                      "nonzero": {hex(4 * i): hex(v) for i, v in enumerate(words) if v}})
    return cases


if __name__ == "__main__":
    print(json.dumps(capture(), indent=2))
