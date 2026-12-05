"""Compare the original M10 framebuffer handler with the three-field stock capture."""
import struct
from pathlib import Path

from check_gm107_fb_info import E, m10_fixture


def main():
    receipt = (Path(__file__).resolve().parents[1] /
               "evidence/2026-12-03-m10-fb-triplet/stock.reply").read_text().strip()
    prefix = "cmd=0x20801303 rc=0 status=0 bytes="
    assert receipt.startswith(prefix)
    stock = bytes.fromhex(receipt[len(prefix):])
    fields = (0x1a, 0x22, 0x23)
    assert len(stock) == 1028 and struct.unpack_from("<I", stock)[0] == 3
    pairs = dict(struct.iter_unpack("<II", stock[4:28]))
    assert tuple(pairs) == fields
    for indices in (fields, *( (field,) for field in fields), fields[::-1]):
        case, registers, _ = m10_fixture()
        # _nv044886rm uses the startup width at OBJBUS+0x664. The register
        # that populates it is recorded in the guest MMIO trace.
        E.wd(E.q(case.gpu + 0x1f78) + 0x664, registers[0x22438] & 31)
        request = bytearray(1028) if indices == fields else bytearray([0xa5]) * 1028
        struct.pack_into("<I", request, 0, len(indices))
        for slot, index in enumerate(indices):
            struct.pack_into("<I", request, 4 + 8 * slot, index)
        expected = request.copy()
        for slot, index in enumerate(indices):
            struct.pack_into("<I", expected, 8 + 8 * slot, pairs[index])
        rc, reply = case.control(case.client, case.subdevice, 0x20801303, params=bytes(request))
        assert rc == 0 and reply == expected
        if indices == fields:
            assert reply == stock
    print("Original instructions matched the full stock reply, each field alone, and reversed order.")


if __name__ == "__main__":
    main()
