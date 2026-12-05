#!/usr/bin/env python3
"""Extract the GM107 GR netlist catalog from the 580.178.04 driver object.

The original driver carries the GM107 GR images inside its own read-only
data, as a raw-deflate catalog behind a 24-byte descriptor. This tool copies
the stored bytes of that descriptor, unchanged, into one container file in the
shape `src/nvidia/src/gpu/firmware_pack.rs` parses, so the driver can load it
through the Linux firmware loader.

The payload is proprietary NVIDIA firmware. It is therefore written only to a
file outside this checkout: the repository is public, and this tool refuses any
output path that resolves inside it. The manifest written into the tree
records sizes and digests only, and no local absolute path.

The descriptor address is the one this project's analysis database uses, as
for the GV100 container. It is not hard coded: it is read out of the GM107
catalog accessor's own instruction, and the GV100 accessor's address is
resolved the same way and checked against the documented key. That check is
the control that makes the address meaningful.

Nothing here touches hardware, selects a catalog for a chip or authenticates
the payload.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import zlib

from elftools.elf.elffile import ELFFile

ROOT = Path(__file__).resolve().parents[1]
MAGIC = b"NVRSFW01"
VERSION = 1
PREFIX = 48
RECORD = 64

# SHA-256 of the 580.178.04 driver object this project's analysis database
# holds. The tool refuses any other object unless the expected digest is
# overridden.
ANALYSIS_DIGEST = "5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b"

# The GM107 and GV100 GR netlist catalog accessors. Each holds the address of
# its catalog descriptor as an immediate in a `mov rdi`/`mov rax`.
GM107_ACCESSOR = "_nv032796rm"
GV100_ACCESSOR = "_nv032830rm"
# The GV100 descriptor address this project documents. The extractor resolves
# it the same way as the GM107 one and refuses to continue if the two do not
# agree, which is what makes the resolved address meaningful.
GV100_DESCRIPTOR = 0x1148528
# Base of `.rodata` in this project's analysis-database address space. The
# driver object's own ELF headers place `.rodata` lower; the descriptor keys
# this project uses are the analysis-database ones, and the GV100 control
# above is what pins that convention.
PROJECT_RODATA_BASE = 0x0111D660

# The region ids `gr_images.rs` assigns for a Falcon (owner650 state 1):
# FECS instructions, FECS data, GPCCS instructions, GPCCS data.
FALCON_REGIONS = {1: "fecs_inst", 0: "fecs_data", 3: "gpccs_inst", 2: "gpccs_data"}
# Structure the GM107 catalog must have before this tool writes anything.
EXPECTED_REGIONS = 32
EXPECTED_DECODED = 71624
EXPECTED_SIZES = {1: 16212, 0: 1944, 3: 9309, 2: 2044}
EXPECTED_DIGESTS = {
    1: "bedd215f2dfd698c121559e52ed8a3f492ba5a7074614869adb0c2a9e29a5f1e",
    0: "eee94d6fda1823f9b669fbba5679a21213ff4af38c919da3a4fe4757a7f0101b",
    3: "c4086994e68b42a6dbc611b6bba8576f0e9f07006290aa1b2b5df3a933ee9100",
    2: "a8d30c5cb5f864a85de6b5d6e9abed48b6b2d9a5101480a98d381cd7d2fb0ff5",
}
# `mov rdi, imm32` and `mov rax, imm32` in 64-bit form.
MOV_RDI_IMM32 = b"\x48\xbf"
MOV_RAX_IMM32 = b"\x48\xb8"


def refuse_inside_checkout(path: Path) -> None:
    """Refuse an output that lands inside this public checkout."""
    checkout = ROOT.resolve()
    target = path.expanduser().resolve()
    if target == checkout or checkout in target.parents:
        raise SystemExit(
            f"refusing to write the proprietary GM107 payload inside the public "
            f"checkout ({target}); choose a path outside {checkout}"
        )


def accessor_descriptor(elf, symbols, name: str) -> tuple:
    """The `.rodata` offset of the catalog descriptor an accessor carries.

    The accessor loads the descriptor into `rdi` and `rax` with a 32-bit
    immediate that a relocation fills in; the relocation names a `.rodata`
    object and carries the addend. Both immediates must carry a relocation of
    that kind and both must resolve to the same offset.
    """
    from capstone import CS_ARCH_X86, CS_MODE_64, Cs
    from capstone.x86 import X86_OP_IMM, X86_OP_REG

    symbol = next((item for item in symbols if item.name == name), None)
    if symbol is None or not symbol["st_size"]:
        raise SystemExit(f"accessor not found: {name}")
    section = elf.get_section(symbol["st_shndx"])
    index = symbol["st_value"] - section["sh_addr"]
    body = section.data()[index:index + symbol["st_size"]]
    rodata_index = elf.get_section_index(".rodata")
    relocations = {
        relocation["r_offset"]: relocation
        for relocation in elf.get_section_by_name(".rela.text").iter_relocations()
    }
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    offsets = {}
    for instruction in md.disasm(body, symbol["st_value"]):
        if instruction.mnemonic != "mov" or len(instruction.operands) != 2:
            continue
        destination, source = instruction.operands
        if destination.type != X86_OP_REG or source.type != X86_OP_IMM:
            continue
        register = instruction.reg_name(destination.reg)
        if register not in ("rdi", "rax"):
            continue
        site = instruction.address + instruction.imm_offset - section["sh_addr"]
        relocation = relocations.get(site)
        if relocation is None:
            raise SystemExit(f"{name}: the {register} immediate at {site:#x} has no relocation")
        if relocation["r_info_type"] != 11:
            raise SystemExit(f"{name}: the {register} immediate is not a 32-bit absolute")
        target = symbols[relocation["r_info_sym"]]
        if target["st_shndx"] != rodata_index:
            raise SystemExit(f"{name}: the {register} immediate does not name .rodata")
        offsets[register] = target["st_value"] + relocation["r_addend"]
    if set(offsets) != {"rdi", "rax"}:
        raise SystemExit(f"{name} does not load the descriptor twice: {sorted(offsets)}")
    if len(set(offsets.values())) != 1:
        raise SystemExit(f"{name} loads two different descriptor offsets: {offsets}")
    return offsets["rdi"]


def read_descriptor(raw: bytes, offset: int):
    """Return (decoded_size, stored_bytes, flags, stored_payload).

    `offset` is the descriptor's offset inside `.rodata`, which is the
    object-independent fact; the container key is formed from it separately.
    """
    with io.BytesIO(raw) as stream:
        elf = ELFFile(stream)
        rodata = elf.get_section_by_name(".rodata")
        symbols = list(elf.get_section_by_name(".symtab").iter_symbols())
        blob = rodata.data()
        if offset < 0 or offset + 24 > len(blob):
            raise SystemExit("descriptor is outside .rodata")
        decoded, stored = struct.unpack_from("<II", blob, offset)
        flags = struct.unpack_from("<I", blob, offset + 16)[0]
        relocations = [
            relocation
            for relocation in elf.get_section_by_name(".rela.rodata").iter_relocations()
            if relocation["r_offset"] == offset + 8
        ]
        if len(relocations) != 1:
            raise SystemExit(f"expected one storage relocation, found {len(relocations)}")
        relocation = relocations[0]
        symbol = symbols[relocation["r_info_sym"]]
        if symbol["st_shndx"] != elf.get_section_index(".rodata"):
            raise SystemExit("storage relocation does not point into .rodata")
        stored_offset = symbol["st_value"] + relocation["r_addend"]
        packed = blob[stored_offset:stored_offset + stored]
        if len(packed) != stored:
            raise SystemExit("stored bytes leave .rodata")
    return decoded, stored, flags, packed


def decode_catalog(decoded: int, packed: bytes):
    decoder = zlib.decompressobj(-15)
    data = decoder.decompress(packed, decoded + 1)
    if not decoder.eof or len(data) != decoded:
        raise SystemExit("catalog does not inflate to its declared size")
    word, count = struct.unpack_from("<II", data, 0)
    regions = []
    for index in range(count):
        kind, length, start = struct.unpack_from("<III", data, 8 + index * 12)
        if start + length > len(data):
            raise SystemExit(f"region {kind} leaves the decoded catalog")
        blob = data[start:start + length]
        regions.append(
            {
                "id": kind,
                "size": length,
                "offset": start,
                "sha256": hashlib.sha256(blob).hexdigest(),
                "role": FALCON_REGIONS.get(kind, ""),
            }
        )
    return word, count, regions, data


def build_container(digest: str, descriptor: int, decoded: int, stored: int, flags: int,
                    packed: bytes) -> bytes:
    table_end = PREFIX + RECORD
    table = struct.pack(
        "<8I", descriptor, 0, 0, decoded, stored, flags, table_end, 0
    ) + hashlib.sha256(packed).digest()
    return (
        MAGIC
        + struct.pack("<II", VERSION, 1)
        + bytes.fromhex(digest)
        + table
        + packed
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--object",
        type=Path,
        default=Path("/usr/src/nvidia-srv-580.178.04/nvidia/nv-kernel.o_binary"),
        help="the 580.178.04 driver object to read",
    )
    parser.add_argument("--output", type=Path, required=True,
                        help="container file to write; must be outside the checkout")
    parser.add_argument("--report", type=Path,
                        default=ROOT / "reports/gm107-firmware-pack.json")
    parser.add_argument("--expect-sha256", default=ANALYSIS_DIGEST,
                        help="digest the object must have")
    arguments = parser.parse_args()

    source = arguments.object
    if not source.is_file():
        raise SystemExit(f"object not found: {source}")
    refuse_inside_checkout(arguments.output)

    # One read, one digest, and the same bytes parsed below.
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != arguments.expect_sha256:
        raise SystemExit(f"object digest {digest} is not the expected {arguments.expect_sha256}")

    with io.BytesIO(raw) as stream:
        elf = ELFFile(stream)
        symbols = list(elf.get_section_by_name(".symtab").iter_symbols())
        gm107_offset = accessor_descriptor(elf, symbols, GM107_ACCESSOR)
        gv100_offset = accessor_descriptor(elf, symbols, GV100_ACCESSOR)
    gv100_descriptor = PROJECT_RODATA_BASE + gv100_offset
    if gv100_descriptor != GV100_DESCRIPTOR:
        raise SystemExit(
            f"the GV100 control resolved to {gv100_descriptor:#x}, not the documented "
            f"{GV100_DESCRIPTOR:#x}; the address convention is not established"
        )
    gm107_descriptor = PROJECT_RODATA_BASE + gm107_offset

    decoded, stored, flags, packed = read_descriptor(raw, gm107_offset)
    if flags & 1 == 0:
        raise SystemExit("the GM107 catalog is not a raw-deflate payload")
    if decoded != EXPECTED_DECODED or stored == 0:
        raise SystemExit(f"descriptor is not the GM107 one: decoded size {decoded}")
    word, count, regions, data = decode_catalog(decoded, packed)
    if count != EXPECTED_REGIONS:
        raise SystemExit(f"catalog has {count} regions, expected {EXPECTED_REGIONS}")
    by_id = {region["id"]: region for region in regions}
    for region_id, size in EXPECTED_SIZES.items():
        region = by_id.get(region_id)
        if region is None:
            raise SystemExit(f"catalog has no region {region_id}")
        if region["size"] != size:
            raise SystemExit(f"region {region_id} has size {region['size']}, expected {size}")
        if region["sha256"] != EXPECTED_DIGESTS[region_id]:
            raise SystemExit(f"region {region_id} does not match the recorded digest")

    container = build_container(digest, gm107_descriptor, decoded, stored, flags, packed)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation: never overwrite an existing file, and in particular
    # never the object this container was read from.
    try:
        with open(arguments.output, "xb") as handle:
            handle.write(container)
    except FileExistsError:
        raise SystemExit(f"refusing to overwrite an existing file: {arguments.output}")

    manifest = {
        "scope": "Stored bytes of the GM107 GR netlist catalog descriptor, copied unchanged "
                 "from the 580.178.04 driver's own read-only data. The payload stays packed "
                 "and unauthenticated. No chip selection, hardware boot or GPU readiness is "
                 "proven.",
        "source_object_name": source.name,
        "source_sha256": digest,
        "container_name": arguments.output.name,
        "container_sha256": hashlib.sha256(container).hexdigest(),
        "container_format": "NVRSFW01 version 1, one record",
        "record": {
            "descriptor": gm107_descriptor,
            "descriptor_rodata_offset": hex(gm107_offset),
            "descriptor_provenance": f"read out of the relocation at the immediate of "
                                     f"{GM107_ACCESSOR}; the {GV100_ACCESSOR} accessor was "
                                     f"resolved the same way and matched the documented "
                                     f"{GV100_DESCRIPTOR:#x}",
            "bundle": 0,
            "tag": 0,
            "decoded_size": decoded,
            "stored_bytes": stored,
            "flags": flags,
            "stored_sha256": hashlib.sha256(packed).hexdigest(),
        },
        "catalog": {
            "header_word0": hex(word),
            "region_count": count,
            "decoded_sha256": hashlib.sha256(data).hexdigest(),
            "falcon_regions": {
                FALCON_REGIONS[region_id]: by_id[region_id] for region_id in EXPECTED_SIZES
            },
        },
    }
    arguments.report.parent.mkdir(parents=True, exist_ok=True)
    arguments.report.write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"container": arguments.output.name, "descriptor": hex(gm107_descriptor),
                      "decoded_size": decoded, "region_count": count}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
