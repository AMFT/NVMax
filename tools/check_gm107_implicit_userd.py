"""Replay the captured channel allocation with a modeled, already published USERD slab."""
import json
import re
import struct

import check_rmapi_channel_binary as channel
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RDI, UC_X86_REG_RSI, UC_X86_REG_RCX, UC_X86_REG_R8
import gm107_channel_world as world
import check_rmapi_memory_binary as memory


def replay(compute_params=None):
    evidence = Path(__file__).resolve().parents[1] / "evidence/2026-12-03-m10-gpfifo"
    capture = json.loads((evidence / "channel-backing-input.json").read_text())
    stock = json.loads((evidence / "stock-instance.json").read_text())
    base = int(stock["userd_page_table"]["slab_vram"], 16)
    case = world.m10_case("gm107-userd-slab")
    machine = world.E
    slot = machine.q(case.gpu + 0x22d0) + 0x358
    assert machine.q(slot) == 0
    assert machine.call("_nv043694rm", slot, case.gpu, 0x100000, 0x200, 1, 2, stack=(2, 0)) == 0
    descriptor = machine.q(slot)
    machine.wd(descriptor + 0xa0, 0x72)
    # Model the page addresses of the independently observed contiguous VRAM allocation.
    # The original descriptor decides how many translation entries it owns.
    assert machine.q(descriptor + 0x30) == 0x100000
    assert machine.q(descriptor + 8) & 0x400
    machine.wq(descriptor + 0x178, base)
    assert machine.call("_nv043721rm", descriptor, 1, 0) == base
    clones = []

    def clone(cpu, pc, size, unused):
        if cpu.reg_read(UC_X86_REG_RSI) == descriptor:
            clones.append([hex(cpu.reg_read(r)) for r in (UC_X86_REG_RCX, UC_X86_REG_R8)])

    addr = machine.by_name["_nv043696rm"]
    machine.cpu.hook_add(UC_HOOK_CODE, clone, begin=addr, end=addr)
    results = []
    for line in capture["allocations"]:
        f = dict(re.findall(r"(\w+)=([0-9a-fx]+)", line))
        klass = int(f["cls"], 16)
        parent = int(f["parent"], 16) if klass == 0xa16f else memory.DEVICE
        before = len(channel.constructed["channel"])
        rc, handle = case.alloc(memory.CLIENT, parent, int(f["handle"], 16), klass,
                                params=bytes.fromhex(f["bytes"]))
        if klass == 0xa16f:
            assert rc == 0
            ref = channel.new_object("channel", before)
            instance = channel.descriptor(machine.q(machine.q(ref + 0x290)))[1]
            userd = channel.descriptor(machine.q(ref + 0x310))[1]
            chid = machine.d(ref + 0x274)
            assert userd == base + chid * 512
            assert (instance & ~4095) in channel.windows["fb"]["pages"]
            image = machine.read(channel.FB_WINDOW + instance, 4096)
            reply = bytes.fromhex(case.request_line().split()[-2])
            alloc_result = dict(chid=chid, instance=hex(instance), userd=hex(userd),
                                reply=reply.hex(), instance_nonzero={
                                    hex(4 * i): hex(v) for i, v in enumerate(struct.unpack("<1024I", image)) if v
                                })
            diagnostics = list(memory.state["diag"])
            address_request = struct.pack("<III", handle, 0, 0)
            status, address_reply = case.control(memory.CLIENT, memory.CLIENT, 0xd01,
                                                 params=address_request)
            assert status == 0 and address_reply == struct.pack("<III", handle, 0, 2)
            alloc_result["address_space_type"] = struct.unpack_from("<I", address_reply, 8)[0]
            if compute_params is not None:
                if len(compute_params) != 16:
                    raise ValueError("Expected the 16-byte Maxwell compute allocation parameters")
                result, ids = case.channel_list([handle], client=memory.CLIENT, device=memory.DEVICE)
                assert result == 0 and ids == [chid]
                start = len(memory.state["diag"])
                result, child = case.alloc(memory.CLIENT, handle, 0x5c00001a, 0xb0c0,
                                           params=compute_params)
                alloc_result["compute"] = dict(status=hex(result),
                                               diagnostics=list(memory.state["diag"][start:]))
                if result:
                    # This probe ends at the constructor result. Teardown after a failed
                    # GR allocation needs additional original-driver fixture objects.
                    return dict(trial=capture["trial"], channel=alloc_result, channel_free=None)
                assert case.free(memory.CLIENT, 0, child) == 0
            free_status = case.free(memory.CLIENT, 0, handle)
            assert free_status == 0
        results.append([hex(klass), hex(rc)])
        if klass != 0xa16f:
            assert rc == 0
        if klass == 0x90f1:
            case.uvm()
            assert case.run.dup_address_space(case.uvm_device, memory.CLIENT, handle) == 0
            space = case.run.spaces[-1]
            # Same space, coherent aperture and address. Change only the root size.
            directory_status = {}
            for entries in (0, 512, 4096, 8191, 8193, 16384, 8192):
                rc = case.run.set_page_directory(space, 0x200000, entries, 0)
                assert rc == (0 if entries == 8192 else 0x1f)
                directory_status[str(entries)] = hex(rc)
    return dict(trial=capture["trial"], modeled_slab_base=hex(base), allocations=results,
                directory_status=directory_status,
                userd_clone_args=clones, diagnostics=diagnostics,
                channel=alloc_result, channel_free=hex(free_status))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compute-params", type=bytes.fromhex, metavar="HEX",
                        help="also replay the captured compute-child allocation")
    print(json.dumps(replay(parser.parse_args().compute_params), indent=2))
