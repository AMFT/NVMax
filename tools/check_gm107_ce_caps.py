"""Compare the original CE handler on the saved M10 fixture to the stock guest."""
from pathlib import Path

from check_gm107_fb_info import m10_fixture


def main():
    capture = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-ce-caps/stock.reply"
    prefix = "cmd=0x20802a0a rc=0 status=0 bytes="
    receipt = capture.read_text().strip()
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    assert len(stock) == 136
    case, _, _ = m10_fixture()
    for fill in (0, 0xa5):
        rc, reply = case.control(case.client, case.subdevice, 0x20802a0a,
                                 params=bytes([fill]) * 136)
        assert rc == 0 and reply == stock
    print("All 136 stock bytes match original-instruction replay for both input patterns.")


if __name__ == "__main__":
    main()
