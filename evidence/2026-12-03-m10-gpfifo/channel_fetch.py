"""Summarize the two active producers alongside the independent CCSR observations."""
import argparse
import json
from pathlib import Path

import queue_positions
import scheduler_state


def capture(path):
    queues = queue_positions.standalone(path)
    scheduler = scheduler_state.standalone(path)
    if queues.keys() != scheduler.keys() or not queues:
        raise ValueError("missing paired USERD and scheduler observations")

    rows = []
    for sample, channels in sorted(queues.items()):
        row = {"poll": sample}
        for channel, register in [(0, "0x800004"), (8, "0x800044")]:
            indices = channels[channel]
            row[str(channel)] = {
                "time": indices["time"],
                "get": hex(indices["get"]),
                "put": hex(indices["put"]),
                "ccsr": scheduler[sample].get(register),
            }
            for name in ("bar1_get", "bar1_put", "bar1_status"):
                if name in indices:
                    row[str(channel)][name] = hex(indices[name])
        rows.append(row)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("guest_console", type=Path)
    print(json.dumps(capture(parser.parse_args().guest_console), indent=2))
