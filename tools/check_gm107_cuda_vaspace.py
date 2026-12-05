"""Replay the CUDA client's captured 0x90f1 allocation using stock RM instructions."""
from pathlib import Path
from unittest.mock import patch

import check_rmapi_binary as rm
from check_gm107_fb_info import m10_fixture


def verify(request_line, stock_path):
    request = bytes.fromhex(request_line.split("bytes=")[1])
    allocation, caps, release = stock_path.read_text().splitlines()
    prefix = "alloc rc=0 status=0 bytes="
    assert allocation.startswith(prefix) and release == "free rc=0 status=0"
    expected = bytes.fromhex(allocation[len(prefix):])
    assert len(request) == len(expected) == 56
    case, registers, _ = m10_fixture()
    with patch.object(rm, "first_reads", return_value=registers):
        case.stage("kms-preinit", registers)
    rc, handle = case.alloc(case.client, case.device, 0x90000001, 0x90f1, params=request)
    output = bytes.fromhex(case.lines[-1].split(" -> ")[1].split()[2])
    assert rc == 0 and output == expected
    assert case.free(case.client, 0, handle) == 0
    # These format values are from the physical stock control on the same handle.
    prefix = "caps rc=0 status=0 bytes="
    assert caps.startswith(prefix)
    geometry = bytes.fromhex(caps[len(prefix):])
    assert len(geometry) == 192
    assert int.from_bytes(geometry[:4], "little") == 40
    assert int.from_bytes(geometry[12:16], "little") == 131072


def main():
    evidence = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-vaspace"
    external, failure = (evidence / "before.log").read_text().splitlines()
    assert "cls=0x90f1" in external and "status=0x56" in failure
    verify(external, evidence / "stock.reply")
    managed = (evidence / "managed-request.txt").read_text().strip()
    verify(managed, evidence / "managed-stock.reply")
    print("Both 56-byte replies match original instructions; both replayed spaces freed successfully.")


if __name__ == "__main__":
    main()
