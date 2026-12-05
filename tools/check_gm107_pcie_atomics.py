"""Compare each observed CUDA PCIe atomics reply with the 580.178.04 GM107 replay."""
import argparse
import json
from pathlib import Path

from check_gm107_fb_info import m10_fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args()
    calls = json.loads(args.capture.read_text())["atomics_calls"]
    assert calls, "CUDA did not issue a PCIe atomics query"
    case, _, _ = m10_fixture()
    for call in calls:
        request = bytes.fromhex(call["request"])
        response = bytes.fromhex(call["reply"])
        assert len(request) == len(response) == 112
        status, expected = case.control(case.client, case.subdevice, 0x2080182a, params=request)
        assert status == call["status"], (hex(status), call["status"])
        assert response == expected, (response.hex(), expected.hex())
    print(f"Matched status and all 112 bytes for {len(calls)} CUDA atomics call(s)")


if __name__ == "__main__":
    main()
