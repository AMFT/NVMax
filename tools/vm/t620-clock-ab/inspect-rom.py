#!/usr/bin/env python3
"""Decode an operator-captured M10 option ROM offline. No PCI access."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def checked_image(rom):
    if len(rom) < 512 or len(rom) > 8 * 1024 * 1024 or rom[:2] != bytes.fromhex("55 aa"):
        raise ValueError("expected a PCI option ROM up to 8 MiB")
    pcir = int.from_bytes(rom[24:26], "little")
    if pcir < 26 or pcir + 24 > len(rom) or rom[pcir:pcir + 4] != b"PCIR":
        raise ValueError("missing first PCI image header")
    if rom[pcir + 4:pcir + 8] != bytes.fromhex("de 10 bd 13"):
        raise ValueError("first PCI image does not identify 10de:13bd")
    end = int.from_bytes(rom[pcir + 16:pcir + 18], "little") * 512
    if not 512 <= end <= len(rom) or pcir + 24 > end:
        raise ValueError("first PCI image has invalid length")
    bit = rom.find(b"\xff\xb8BIT\0\0", 0, end)
    if bit <= 0 or bit + 12 > end:
        raise ValueError("missing BIT directory in first image")
    header, stride, count = rom[bit + 8:bit + 11]
    if (rom[bit + 6:bit + 8] != b"\0\1" or header < 12 or stride < 6
            or bit + header + count * stride > end or sum(rom[bit:bit + header]) % 256):
        raise ValueError("invalid BIT directory layout or checksum")
    for index in range(count):
        record = bit + header + index * stride
        if rom[record:record + 2] != b"P\2":
            continue
        length = int.from_bytes(rom[record + 2:record + 4], "little")
        offset = int.from_bytes(rom[record + 4:record + 6], "little")
        if length >= 4 and offset > 0 and offset + length <= end:
            perf = int.from_bytes(rom[offset:offset + 4], "little")
            if 0 < perf < end and rom[perf] in (0x40, 0x50):
                return end
    raise ValueError("missing version 2 power directory with a supported performance table")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rom", type=Path)
    parser.add_argument("decoder", type=Path)
    parser.add_argument("private_output", type=Path)
    args = parser.parse_args()
    with args.rom.open("rb") as stream:
        rom = stream.read(8 * 1024 * 1024 + 1)
    first_size = checked_image(rom)
    os.umask(0o077)
    args.private_output.mkdir(mode=0o700, parents=True, exist_ok=False)
    masks = ("pcir", "version", "info", "bit", "mem", "ram", "pll", "perf")
    command = [str(args.decoder.resolve())]
    for mask in masks:
        command.extend(["-p", mask])
    command.append(str(args.rom.resolve()))
    out = args.private_output / "decoder.txt"
    err = args.private_output / "decoder-stderr.txt"
    with out.open("xb") as stdout, err.open("xb") as stderr:
        result = subprocess.run(command, stdout=stdout, stderr=stderr, timeout=20, check=False)
    parsed = out.read_text(errors="replace")
    present = [name for name in ("PM_Mode", "BOOST", "CSTEP", "PLL limits", "Timing",
                                 "Timing mapping") if re.search(rf"^{name} table at ", parsed, re.M)]
    receipt = {
        "pci_id": "10de:13bd", "rom_sha256": hashlib.sha256(rom).hexdigest(),
        "rom_bytes": len(rom), "first_image_bytes": first_size,
        "first_image_checksum_mod_256": sum(rom[:first_size]) % 256,
        "decoder_sha256": hashlib.sha256(args.decoder.read_bytes()).hexdigest(),
        "decoder_exit": result.returncode, "recognized_table_headers": present,
        "memory_strap": "unspecified; timing choices require independent strap identification",
    }
    print(json.dumps(receipt, indent=2))
    if result.returncode or "PM_Mode" not in present:
        raise SystemExit("missing a decoded performance table; inspect private output")


if __name__ == "__main__":
    main()
