"""Compare the GM107 device framebuffer capability query with the stock test VM."""
from pathlib import Path

from check_gm107_fb_info import E, m10_fixture


def main():
    capture = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-fb-caps/stock.reply"
    prefix = "cmd=0x801307 rc=0 status=0 bytes="
    receipt = capture.read_text().strip()
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    assert len(stock) == 3
    for fill in (0, 0xa5):
        case, _, _ = m10_fixture()
        # _nv041619rm fetches the region-state table at KernelMemorySystem+0x290.
        # The minimal fixture omits it. Supply a zeroed table, independent of stock output.
        kernel_memory = E.q(case.gpu + 0x1ec8)
        assert kernel_memory and not E.q(kernel_memory + 0x290)
        E.wq(kernel_memory + 0x290, E.allocate(512))
        rc, reply = case.control(case.client, case.device, 0x801307, params=bytes([fill]) * 3)
        assert rc == 0 and reply == stock
    print("All three stock bytes match original instructions with both input patterns.")


if __name__ == "__main__":
    main()
