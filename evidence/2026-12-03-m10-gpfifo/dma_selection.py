"""Associate time-bracketed DMA unit register reads with observed channel ring addresses."""
import argparse
import json
import re
from pathlib import Path

from ring_readback import compare


def capture(client, console):
    rings = compare(client, console)
    current = None
    samples = {}
    decoded = []
    for tag, raw in re.findall(r"bringup note (4d530000|4d5000[13][0-9a-f]) ([a-f0-9]{8})", console):
        if tag == "4d530000":
            current = int(raw, 16)
            continue
        code = int(tag[-2:], 16)
        error = code >= 0x30
        unit, field = divmod(code - (0x30 if error else 0x10), 4)
        if current is None or unit > 1 or field > 2:
            raise ValueError("unexpected DMA note")
        words = samples.setdefault((current, unit), {})
        value = (error, int(raw, 16))
        if words.setdefault(field, value) != value:
            raise ValueError("conflicting reads within poll")
    for poll in range(1, 7):
        for unit in range(2):
            words = samples[poll, unit]
            if set(words) != {0, 1, 2} or any(err for err, _ in words.values()):
                raise ValueError("incomplete DMA register sample")
            before, base, after = (words[i][1] for i in range(3))
            matches = [r["ring_va"] for r in rings if int(r["ring_va"], 16) & 0xffffffff == base]
            stable = before == after
            active = bool(before & (1 << 13)) and stable
            decoded.append(dict(poll=poll, unit=unit, channel_before=hex(before),
                                base_low=hex(base), channel_after=hex(after), stable=stable,
                                active_at_both_reads=active, channel_id=before & 4095 if active else None,
                                matching_ring_low_words=matches))
    return decoded


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("console", type=Path)
    args = parser.parse_args()
    print(json.dumps(capture(args.client.read_text(), args.console.read_text(errors="replace")), indent=2))
