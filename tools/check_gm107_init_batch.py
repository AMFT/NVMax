"""Replay fixed-size M10 initialization controls offline on fresh original-RM fixtures."""
import json
import struct

from check_gm107_fb_info import m10_fixture


def main():
    # Each case uses a new RM client and GPU fixture so a fault cannot contaminate
    # the next one. These parameter blocks contain no nested pointers.
    cases = [
        (0x20800170, struct.pack("<I", 84) + bytes(336)),
        (0x20800119, bytes(4)),
        (0x27B, bytes(4)),
        (0x2080122A, bytes(24)),
        (0x2080122B, bytes(24)),
        (0x2080122B, bytes(16) + struct.pack("<II", 1, 0)),
        (0x20801227, bytes(48)),
    ]
    results = []
    for command, request in cases:
        case, _, _ = m10_fixture()
        root_control = command == 0x27B
        handle = case.client if root_control else case.subdevice
        result = {"command": hex(command), "object": "client" if root_control else "subdevice",
                  "request": request.hex()}
        try:
            status, reply = case.control(case.client, handle, command, params=request)
            result.update(status=hex(status), reply=reply.hex())
        except RuntimeError as error:
            result["fault"] = str(error)
        results.append(result)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
