"""Compare the original GM107 mask controls to the stock single-M10 replies offline."""
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSI

from check_gm107_fb_info import E, m10_fixture

STOCK = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-cluster-masks/stock.reply"


def replay(command, index):
    case, registers, _ = m10_fixture()
    # Populate the original RM's otherwise uninitialized graphics unit cache
    # from the earlier stock MMIO transcript, independently of the reply file.
    gpc = ((1 << registers[0x22430]) - 1) & ~registers[0x21c1c]
    tpc = ((1 << registers[0x22434]) - 1) & ~registers[0x21c38]
    assert gpc == 1
    visits = []

    def fill_cache(cpu, pc, _size, _state):
        owner = cpu.reg_read(UC_X86_REG_RSI)
        E.write(owner + 0x298, b"\x01")
        E.wd(owner + 0x110, gpc)
        E.wd(owner + 0x114, tpc)
        info = E.allocate(464)
        E.wd(info + 0xa4, gpc.bit_count())
        E.wq(owner + 0x290, info)
        visits.append(pc)

    symbol = "_nv041173rm" if command == 0x2080122a else "_nv041177rm"
    pc = E.by_name[symbol]
    hook = E.cpu.hook_add(UC_HOOK_CODE, fill_cache, begin=pc, end=pc)
    try:
        request = struct.pack("<6I", 0, 0, 0, 0, index, 0)
        rc, reply = case.control(case.client, case.subdevice, command, params=request)
    finally:
        E.cpu.hook_del(hook)
    assert visits == [pc] and rc == 0
    return reply


def main():
    lines = STOCK.read_text().splitlines()
    assert len(lines) == 2
    for command, line in zip((0x2080122a, 0x2080122b), lines):
        prefix = f"cmd={command:#x} rc=0 status=0 bytes="
        assert line.startswith(prefix)
        assert replay(command, 0) == bytes.fromhex(line[len(prefix):])
    assert replay(0x2080122b, 1) == struct.pack("<6I", 0, 0, 0, 0, 1, 0)
    print("Matched both 24-byte stock replies and checked the absent-GPC path in replay.")


if __name__ == "__main__":
    main()
