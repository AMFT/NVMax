"""Compile the verified, board-specific GM107 BIOS startup routines."""

import argparse
import hashlib
import os
from pathlib import Path

from check_gm107_memory_script import verify

IMAGE_SHA256 = "ff510f8ca0197604e6e0fc1c01e5801b2b6386a39eae504a41a8eb43b2623131"


POST_MEMORY_SHA256 = "adf00287f4c6a505ca285031a655daf5fa36857ed0efb4902905562ce9949bc2"


def board_startup_stages(rom):
    """Follow the six calls in this board's startup script, including empty callees."""
    pc = 0x917C
    stages = []
    routines = {0x9360: "clock", 0x9B37: "memory", 0xDF31: "post-memory"}
    while pc < 0x918E and rom[pc] == 0x5B:
        target = int.from_bytes(rom[pc + 1:pc + 3], "little")
        if rom[target] != 0x71:  # DONE at entry performs no board operations.
            if target not in routines:
                raise ValueError(f"unverified startup routine at {target:#x}")
            stages.append(routines[target])
        pc += 3
    if pc != 0x918E or rom[pc] != 0x71 or stages != list(routines.values()):
        raise ValueError("unexpected GM107 board startup sequence")
    return stages


def compile_image(rom, trace, resources, post_memory=False):
    base, end, *_ = (int(n, 16) for n in resources.read_text().splitlines()[0].split())
    if end + 1 - base != 0x1000000:
        raise ValueError("unrecognized register aperture")
    program = bytearray()
    stages = board_startup_stages(rom)
    if not post_memory:
        stages = stages[:2]
    for stage in stages:
        with trace.open() as stream:
            verify(rom, stream, base, stage=stage, program=program)
    count, digest = (1191, POST_MEMORY_SHA256) if post_memory else (984, IMAGE_SHA256)
    if len(program) != count * 32 or hashlib.sha256(program).hexdigest() != digest:
        raise ValueError("compiled program differs from the board-qualified image")
    return program


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("rom", "trace", "resources", "out"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--post-memory", action="store_true", help="include the verified VBIOS routine at 0xdf31")
    args = parser.parse_args()
    image = compile_image(args.rom.read_bytes(), args.trace, args.resources, args.post_memory)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(image)
    print(f"{len(image) // 32} operations, sha256 {hashlib.sha256(image).hexdigest()}")
