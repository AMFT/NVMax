"""Compare 580.178.04 name controls with captured short, ASCII, and wide M10 strings."""
from pathlib import Path

from check_gm107_fb_info import m10_fixture


def main():
    evidence = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-names/stock.reply"
    for receipt, (cmd, flag, size) in zip(evidence.read_text().splitlines(), [
        (0x20800111, 0, 64),
        (0x20800110, 0, 132),
        (0x20800110, 1, 132),
        (0x20800110, 2, 132),
    ], strict=True):
        prefix = f"cmd={cmd:#x} rc=0 status=0 bytes="
        assert receipt.startswith(prefix)
        expected = bytes.fromhex(receipt[len(prefix):])
        assert len(expected) == size
        for fill in (0, 0xa5):
            case, _, _ = m10_fixture()
            request = bytearray([fill]) * size
            if cmd == 0x20800110:
                request[:4] = flag.to_bytes(4, "little")
            rc, reply = case.control(case.client, case.subdevice, cmd, params=bytes(request))
            assert rc == 0
            if fill == 0 or cmd == 0x20800111:
                assert reply == expected
            else:
                end = 4 + len("Tesla M10\0") * (2 if flag else 1)
                assert reply == expected[:end] + request[end:]
    print("All four name replies matched stock, including untouched caller padding in replay.")


if __name__ == "__main__":
    main()
