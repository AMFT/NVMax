"""Validate the M10 graphics-capability encoder against the original RM instructions."""
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSI

import check_rmapi_binary as rm
from check_gm107_fb_info import E, m10_fixture

STOCK = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-gr-caps/stock.reply"


def main():
    prefix = "cmd=0x20801227 rc=0 status=0 bytes="
    receipt = STOCK.read_text().strip()
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    assert len(stock) == 48
    case, _, _ = m10_fixture()
    # The generic emulator overrides both GPU policy getters for its Volta tests.
    # Let the original load the actual fields of the posted GM107 fixture here.
    for name in ("_nv030607rm", "_nv030593rm"):
        E.cpu.hook_del(rm.HOOKS.pop(name))
        E.handlers.pop(name)

    caches = []
    def populate(cpu, _pc, _size, _state):
        cache = cpu.reg_read(UC_X86_REG_RSI)
        caches.append(cache)
        E.write(cache, b"\x01")
        E.write(cache + 16, stock[:23])

    pc = E.by_name["_nv058160rm"] + 0x87
    hook = E.cpu.hook_add(UC_HOOK_CODE, populate, begin=pc, end=pc)
    try:
        rc, reply = case.control(case.client, case.subdevice, 0x20801227, params=bytes(48))
    finally:
        E.cpu.hook_del(hook)
    assert rc == 0 and reply == stock and len(caches) == 1

    # Exercise the initialized-table merge independently of RM control caching.
    buf = E.allocate(48)
    def merge(bits):
        data = bits.to_bytes(23, "little") + bytes([0xa5]) + bytes(16) + b"\x02" + bytes([0xa5])*7
        E.write(buf, data)
        E.call("_nv013959rm", case.gpu, caches[0], buf)
        out = E.read(buf, 48)
        assert out[23:] == data[23:]
        return int.from_bytes(out[:23], "little")

    required = merge(0)
    allowed = merge((1 << 184) - 1)
    for bit in range(184):
        assert merge(1 << bit) == ((1 << bit) & allowed) | required
    print("Matched all 48 stock bytes and verified all 184 single-bit merge inputs.")
    print("allowed", allowed.to_bytes(23, "little").hex())
    print("required", required.to_bytes(23, "little").hex())


if __name__ == "__main__":
    main()
