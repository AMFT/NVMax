"""Replay the GM107 bus preinit and compare the complete original PCI BAR reply."""
from pathlib import Path
from unittest.mock import patch

import check_rmapi_binary as rm
from check_gm107_fb_info import m10_fixture


def main():
    case, registers, _ = m10_fixture()
    # The stage wrapper normally loads a GV100 transcript as fallback. This
    # experiment supplies only the GM107 guest's original register trace.
    with patch.dict(rm.STAGE_BODIES, {"kbus-preinit": (0x1f80, 1, "_nv039599rm", ())}), \
            patch.object(rm, "first_reads", return_value=registers):
        case.stage("kbus-preinit", registers)
    status, reply = case.control(case.client, case.subdevice, 0x20801803,
                                 params=bytes([0xa5]) * 200, size=200)
    fixture = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-pci-bars/original-replay.hex"
    assert status == 0, hex(status)
    assert reply == bytes.fromhex(fixture.read_text())
    print("GM107 original BAR reply matched all 200 bytes")


if __name__ == "__main__":
    main()
