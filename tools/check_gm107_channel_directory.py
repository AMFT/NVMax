"""Compare the original M10 channel constructor with and without a registered directory."""
import argparse
import json
import re
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX, UC_X86_REG_RSI

import gm107_channel_world as world
import check_rmapi_memory_binary as memory


def run(register, backing=False):
    fixture = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-gpfifo/channel-directory-input.json"
    if backing:
        fixture = fixture.with_name("channel-backing-input.json")
    capture = json.loads(fixture.read_text())
    case = world.m10_case("channel-directory")
    result = {"trial": capture["trial"], "register": register, "allocations": [], "checkpoints": []}

    def checkpoint(cpu, pc, size, _):
        register_id = UC_X86_REG_RSI if pc == 0x105c3a67 else UC_X86_REG_RAX
        result["checkpoints"].append([hex(pc), hex(cpu.reg_read(register_id))])
        if backing and pc == 0x105c3a67 and cpu.reg_read(register_id) == 0:
            result["recent_original_calls"] = world.E.calls[-20:]

    for pc in (0x1050ead6, 0x1050eea7, 0x105c3a67):
        world.E.cpu.hook_add(UC_HOOK_CODE, checkpoint, begin=pc, end=pc)
    for line in capture["allocations"]:
        fields = dict(re.findall(r"(\w+)=([0-9a-fx]+)", line))
        klass, parent, handle = (int(fields[k], 16) for k in ("cls", "parent", "handle"))
        if klass != 0xa16f:
            parent = memory.DEVICE
        try:
            status, allocated = case.alloc(memory.CLIENT, parent, handle, klass,
                                          params=bytes.fromhex(fields["bytes"]))
        except RuntimeError as error:
            if not (register and klass == 0xa16f and "UC_ERR_READ_UNMAPPED" in str(error)
                    and "_nv043696rm" in str(error)):
                raise
            result["fixture_stop"] = "_nv043696rm"
            break
        result["allocations"].append([hex(klass), hex(status)])
        if klass == 0x90f1 and register:
            case.uvm()
            assert case.run.dup_address_space(case.uvm_device, memory.CLIENT, allocated) == 0
            # Synthetic coherent system-memory root, described to the original RM.
            assert case.run.set_page_directory(case.run.spaces[-1], 0x200000, 8192, 0) == 0
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--register", action="store_true")
    parser.add_argument("--backing", action="store_true", help="replay the captured system-memory objects")
    args = parser.parse_args()
    print(json.dumps(run(args.register, args.backing), indent=2))
