"""Verify the original RM lookup with the default-instance cache from the stock M10."""
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX

from check_gm107_fb_info import m10_fixture
from check_rmapi_binary import E, user

ROOT = Path(__file__).resolve().parents[1]
STOCK = ROOT / "evidence/2026-12-03-m10-gr-info/stock.reply"


def verify(rows, indices):
    case, _, _ = m10_fixture()
    table = user(b"".join(struct.pack("<II", *row) for row in rows))

    def attach_measured_cache(cpu, _pc, _size, _state):
        # _nv013957rm+0x100 resolves the graphics instance's cached info.
        # The replay fixture lacks instance initialization. Supply its cache
        # pointer and ready flag, then execute the original lookup unchanged.
        instance = cpu.reg_read(UC_X86_REG_RAX)
        cache = E.q(instance + 0x1c0)
        assert cache
        E.write(cache, b"\x01")
        E.wq(cache + 8, table)

    pc = E.by_name["_nv013957rm"] + 0x100
    hook = E.cpu.hook_add(UC_HOOK_CODE, attach_measured_cache, begin=pc, end=pc)
    entries = user(b"".join(struct.pack("<II", i, 0xa5a5a5a5) for i in indices))
    request = struct.pack("<IIQQQ", len(indices), 0, entries, 0, 0)
    try:
        status, reply = case.control(case.client, case.subdevice, 0x20801201, params=request)
    finally:
        E.cpu.hook_del(hook)
    assert status == 0 and reply == request
    assert E.read(entries, len(indices) * 8) == b"".join(
        struct.pack("<II", *rows[i]) for i in indices
    )


def main():
    prefix = "cmd=0x20801201 rc=0 status=0 bytes="
    receipt = STOCK.read_text().strip()
    assert receipt.startswith(prefix)
    rows = list(struct.iter_unpack("<II", bytes.fromhex(receipt[len(prefix):])))
    assert [i for i, _ in rows] == list(range(58))
    for indices in (range(58), range(57, -1, -1), [8, 7, 8]):
        verify(rows, indices)
    print("Original GR lookup matched the stock cache in forward, reverse and duplicate-index cases.")


if __name__ == "__main__":
    main()
