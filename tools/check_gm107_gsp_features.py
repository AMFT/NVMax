"""Replay the GM107 no-GSP handler and compare the complete physical stock response."""
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSI

from check_gm107_fb_info import E, m10_fixture


def main():
    path = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-gsp-features/stock.reply"
    prefix = "cmd=0x20803601 rc=0 status=0 bytes="
    receipt = path.read_text().strip()
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    assert len(stock) == 72
    for request in (bytes(72), bytes(range(72))):
        case, _, _ = m10_fixture()
        inputs = []

        def inspect(cpu, _pc, _size, _state):
            inputs.append(E.read(cpu.reg_read(UC_X86_REG_RSI), 72))

        pc = E.by_name["_nv057957rm"]
        hook = E.cpu.hook_add(UC_HOOK_CODE, inspect, begin=pc, end=pc)
        try:
            rc, reply = case.control(case.client, case.subdevice, 0x20803601, params=request)
        finally:
            E.cpu.hook_del(hook)
        assert inputs == [bytes(72)] and rc == 0 and reply == stock
    print("All 72 bytes match stock for zero and patterned caller buffers.")


if __name__ == "__main__":
    main()
