"""Execute the GM107 TLB trigger and directory selector in NVIDIA's 580.178.04 RM."""
from rmapi_binary_emulator import Emulator


def verify():
    machine = Emulator()
    gpu = machine.allocate(0x5000)
    fifo = machine.allocate(0x200)
    params = machine.allocate(0x40)
    machine.wb(gpu + 0x915, 1)
    machine.wq(fifo + 0x170, machine.by_name["_nv040940rm"])
    machine.wq(params, 0x1ff6a0000)
    writes = []
    reads = []
    machine.install("_nv053912rm", lambda a: writes.append((a[3], a[4])) or 0)

    def read(args):
        assert args[3] == 0x100c80
        return reads.pop(0)

    machine.install("_nv053907rm", read)
    machine.install("_nv059505rm", lambda _: timeout)
    machine.install("_nv049819rm", lambda _: 0)
    for all_directories in (False, True):
        trigger = 0x80000005 | (2 if all_directories else 0)
        machine.wd(params + 0x10, trigger)
        expected = [] if all_directories else [(0x100cb8, 0x1ff6a00)]
        expected.append((0x100cbc, trigger))
        for sequence, timeout, status in (([0x208000], 0, 0),
                                          ([0x200000, 0x208000], 0, 0),
                                          ([0x200000], 0x65, 0x65)):
            writes.clear()
            reads[:] = sequence
            assert machine.call("_nv040663rm", gpu, fifo, params) == status
            assert writes == expected and not reads
    print("6/6 original GM107 selector, acknowledgement and timeout cases passed")


if __name__ == "__main__":
    verify()
