"""Exercise the original GM107 page-size writer with the M10 partition broadcast adapter."""
from rmapi_binary_emulator import Emulator


def verify():
    emu = Emulator()
    gpu = emu.allocate(0x5000)
    partition = emu.allocate(0x80)
    adapter = emu.allocate(0x80)
    vtable = emu.allocate(0x80)
    rd = emu.allocate(16)
    wr = emu.allocate(16)
    emu.wq(partition + 0x50, adapter)
    emu.wq(adapter, vtable)
    emu.wq(vtable + 0x28, rd)
    emu.wq(vtable + 0x40, wr)
    emu.wb(gpu + 0x915, 1)
    emu.install("_nv045002rm", lambda args: emu.wq(args[3], partition) or 0)
    regs = {}
    events = []

    def read(reg):
        events.append(("read", reg, regs[reg]))
        return regs[reg]

    def write(reg, value):
        events.append(("write", reg, value))
        regs[reg] = value
        return 0

    emu.install("_nv053907rm", lambda a: read(a[3]))
    emu.install("_nv053912rm", lambda a: write(a[3], a[4]))
    emu.install(rd, lambda a: read(0x17e000 + a[1]))
    emu.install(wr, lambda a: write(0x17e000 + a[1], a[2]))
    for size in (0x10000, 0x20000):
        for mmu, part in [(0x208001, 0x3f800ff3), (0x208000, 0x3f800ff1)]:
            regs.update({0x100c80: mmu, 0x17e264: part})
            events.clear()
            emu.call("_nv045759rm", gpu, 0, size)
            assert events == [
                ("read", 0x100c80, mmu),
                ("write", 0x100c80, mmu & ~1 if size == 0x20000 else mmu | 1),
                ("read", 0x17e264, part),
                ("write", 0x17e264, part | 2 if size == 0x20000 else part & ~2),
            ]
    print("4/4 original GM107 page-mode register sequences passed")


if __name__ == "__main__":
    verify()
