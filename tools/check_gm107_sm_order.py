"""Replay the stock SM-order copy from a cache built using the saved M10 topology."""
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX

from check_gm107_fb_info import E, m10_fixture


def main():
    path = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-sm-order/stock.reply"
    prefix = "cmd=0x2080121b rc=0 status=0 bytes="
    receipt = path.read_text().strip()
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    assert len(stock) == 9240
    case, registers, _ = m10_fixture()
    gpc = ((1 << registers[0x22430]) - 1) & ~registers[0x21c1c]
    tpc = ((1 << registers[0x22434]) - 1) & ~registers[0x21c38]
    assert (gpc, tpc) == (1, 31)
    cache = E.allocate(0x1110)
    E.write(cache, b"\x01")
    for i in range(tpc.bit_count()):
        E.write(cache + 0x28 + i * 18, struct.pack("<9H", 0, i, 0, i, 0, 0, 0, 0, 0))
    E.write(cache + 0x1108, struct.pack("<HH", tpc.bit_count(), tpc.bit_count()))
    # The emulator reaches the original default-instance lookup but has no posted GR cache.
    def attach(cpu, _pc, _size, _state):
        E.wq(cpu.reg_read(UC_X86_REG_RAX) + 0x1c0, cache)

    pc = E.by_name["_nv058169rm"] + 0xc8
    hook = E.cpu.hook_add(UC_HOOK_CODE, attach, begin=pc, end=pc)
    try:
        for fill in (0, 0xa5):
            request = bytearray([fill]) * 9240
            request[0x2408:] = bytes(16)  # default instance
            expected = request.copy()
            expected[:90] = stock[:90]
            expected[0x2400:0x2404] = stock[0x2400:0x2404]
            rc, reply = case.control(case.client, case.subdevice, 0x2080121b, params=bytes(request))
            assert rc == 0 and reply == expected
            if fill == 0:
                assert reply == stock
    finally:
        E.cpu.hook_del(hook)
    print("All 9,240 stock bytes matched. Unwritten bytes retained their sentinel values.")


if __name__ == "__main__":
    main()
