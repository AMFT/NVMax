"""Replay class discovery offline from an M10 capture using the original RM instructions."""
import argparse
import hashlib
import json
import struct
from pathlib import Path


def context_controls(case, client, device, command):
    """Replay the requests seen after channel registration in the one-chip trial."""
    import check_rmapi_binary as rm
    observations = []
    policy_calls = []

    def probe(handle, command, payload, owner=client):
        policy_calls.clear()
        read_start = len(rm.gpu_state["read"])
        write_start = len(rm.gpu_state["written"])
        rc, reply = case.control(owner, handle, command, params=bytes.fromhex(payload))
        reads = [(hex(reg), hex(rm.gpu_state["registers"][reg]))
                 for reg in rm.gpu_state["read"][read_start:]]
        observations.append(dict(command=hex(command), input=payload, status=hex(rc),
                                 output=reply.hex(), reads=reads,
                                 writes=rm.gpu_state["written"][write_start:]))

    if command == 0x801909:
        # Observe the nested policy check and its install, remove and apply paths.
        hooks = []
        try:
            for name in ('_nv022234rm', '_nv014872rm', '_nv050389rm', '_nv050538rm',
                         '_nv050510rm', '_nv050337rm', '_nv050526rm'):
                addr = rm.E.address_of(name)
                hooks.append(rm.E.cpu.hook_add(rm.UC_HOOK_CODE,
                    lambda cpu, pc, size, symbol: policy_calls.append(symbol),
                    name, begin=addr, end=addr))
            # Each address is the next instruction after the call in _nv050389rm.
            from unicorn.x86_const import UC_X86_REG_RAX
            policy_results = []
            for offset, label in ((0x31, "present"), (0xd0, "install"),
                                  (0xe2, "apply"), (0x114, "remove"), (0x129, "reapply")):
                addr = rm.E.address_of("_nv050389rm") + offset
                def returned(cpu, pc, size, label):
                    mask = 0xff if label == "present" else 0xffffffff
                    policy_results.append((label, hex(cpu.reg_read(UC_X86_REG_RAX) & mask)))
                hooks.append(rm.E.cpu.hook_add(rm.UC_HOOK_CODE, returned, label,
                                               begin=addr, end=addr))
            # Read the original Device and KernelPerf counters after each call.
            # Their addresses are discovered from the executing handler arguments.
            counters = {}

            def capture_counter(cpu, pc, size, data):
                key, reg, offset = data
                counters[key] = cpu.reg_read(reg) + offset

            for name, key, reg, offset in (
                ("_nv022243rm", "device_refs", rm.UC_X86_REG_RDI, 0x198),
                ("_nv014872rm", "perf_refs", rm.UC_X86_REG_RSI, 0x8821c),
            ):
                addr = rm.E.address_of(name)
                hooks.append(rm.E.cpu.hook_add(rm.UC_HOOK_CODE, capture_counter,
                             (key, reg, offset), begin=addr, end=addr))

            def sample(owner, handle, label, value):
                policy_results.clear()
                probe(handle, command, value, owner)
                observations[-1].update(
                    device=label, policy_results=policy_results.copy(), internal_policy_calls=policy_calls.copy(),
                    **{key: int.from_bytes(rm.E.read(addr, 4), "little")
                       for key, addr in counters.items()})

            for value in ('01', '01', '00', '00', '00'):
                sample(client, device, "A", value)
            rc, client_b = case.alloc(0, 0, 0, 0)
            if rc:
                raise RuntimeError(f'second client allocation failed: {rc:#x}')
            rc, device_b = case.alloc(client_b, client_b, 0, 0x80,
                                      params=rm.device_params(share=client_b, mode=2))
            if rc:
                raise RuntimeError(f'second device allocation failed: {rc:#x}')
            for owner, handle, label, value in (
                (client, device, "A", "01"), (client_b, device_b, "B", "00"),
                (client_b, device_b, "B", "01"), (client, device, "A", "00"),
                (client_b, device_b, "B", "00"),
            ):
                sample(owner, handle, label, value)
            sample(client_b, device_b, "B", "01")
            sample(client_b, device_b, "B", "01")
            policy_calls.clear()
            policy_results.clear()
            rc = case.free(client_b, client_b, device_b)
            observations.append(dict(command="free", device="B", status=hex(rc), policy_results=policy_results.copy(),
                                     internal_policy_calls=policy_calls.copy(),
                                     perf_refs=int.from_bytes(rm.E.read(counters["perf_refs"], 4), "little")))
        finally:
            for hook in hooks:
                rm.E.cpu.hook_del(hook)
    else:
        sub_rc, sub = case.alloc(client, device, 0, 0x2080, params=bytes(4))
        if sub_rc:
            raise RuntimeError(f'subdevice allocation failed: {sub_rc:#x}')
        case.cache(0)
        if command == 0x83de0309:
            rc, debugger = case.alloc(client, device, 0, 0x83de)
            if rc:
                raise RuntimeError(f'debugger allocation failed: {rc:#x}')
            probe(debugger, command, '3a000000')
        else:
            probe(sub, command, 'ffffffff' if command == 0x20801702 else '12000000ffffffff')
    return observations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mmio', type=Path, required=True)
    parser.add_argument('--resources', type=Path, required=True)
    parser.add_argument('--pci-config', type=Path, required=True, help='first 64 bytes of PCI configuration')
    parser.add_argument('--full-preinit', action='store_true', help='also execute the per-engine callbacks')
    parser.add_argument('--display-phase', choices=('cold', 'sweep', 'posted'), default='posted',
                        help='use the captured post-board display fuse at neither, sweep only, or both stages')
    parser.add_argument('--expect-stock', type=Path, help='fail unless all ordered IDs match the capture')
    parser.add_argument('--descriptor-output', type=Path, help='emit the original pre-sweep descriptor rows')
    parser.add_argument('--context-controls', type=Path, help='save GM107 original-RM context control replies')
    parser.add_argument('--command', type=lambda value: int(value, 0),
                        choices=(0x20801702, 0x2080200a, 0x83de0309, 0x801909), default=0x801909)
    args = parser.parse_args()
    import check_rmapi_binary as rm

    config = args.pci_config.read_bytes()
    if len(config) < 64:
        parser.error('a complete PCI header is required')
    identities = struct.unpack_from('<I', config, 0)[0], struct.unpack_from('<I', config, 44)[0]
    if identities != (0x13bd10de, 0x116010de):
        parser.error('capture must be from the NVIDIA M10 board')
    resources = [line.split() for line in args.resources.read_text().splitlines()]
    bars = []
    for index in (0, 1, 3):
        start, end = (int(word, 16) for word in resources[index][:2])
        if end <= start:
            parser.error('expected populated M10 GPU apertures')
        bars.append((start, end - start + 1))
    registers = {}
    posted = False
    posted_display = None
    with args.mmio.open() as trace:
        for line in trace:
            fields = line.split()
            if len(fields) < 6 or fields[1] != '4' or fields[0] not in ('R', 'W'):
                continue
            offset = int(fields[4], 16) - bars[0][0]
            if fields[0] == 'W':
                # Final PMC_ENABLE write of the captured M10 board program.
                if offset == 0x200 and int(fields[5], 16) == 0xa011212d:
                    posted = True
                continue
            if posted and offset == 0x21c04 and posted_display is None:
                posted_display = int(fields[5], 16)
            if 0 <= offset < bars[0][1]:
                registers.setdefault(offset, int(fields[5], 16))
    if (registers.get(0), registers.get(0xa00)) != (0x1173d0a2, 0x117a203d):
        parser.error('trace must contain matching M10 chip identity reads')
    for offset in (0, 8, 44):
        mirrored = struct.unpack_from('<I', config, offset)[0]
        if registers.setdefault(0x88000 + offset, mirrored) != mirrored:
            parser.error('PCFG mirror and PCI header disagree')

    # The archived guest placed this function at 01:00.0. IRQ is an inert
    # fixture in this instruction oracle. No interrupt is requested.
    pci = dict(domain=0, bus=1, slot=0, function=0, vendor=0x10de, device=0x13bd,
               subsystem_vendor=0x10de, subsystem=0x1160, irq=0, bars=bars)
    if args.display_phase != 'cold' and posted_display is None:
        parser.error('missing post-board display fuse read')
    if args.display_phase == 'posted':
        registers[0x21c04] = posted_display
    case = rm.GpuSequence('gm107-classlist', registers, pci=pci)
    if args.descriptor_output:
        case.class_table()
        rows = case.lines[-2].split()
        assert rows.pop(0) == 'descriptors'
        args.descriptor_output.write_text(json.dumps(rows, indent=2) + '\n')
    if args.display_phase == 'sweep':
        registers[0x21c04] = posted_display
    if case.sweep(run_engine_preinit=args.full_preinit, captured=registers) != 0:
        raise RuntimeError('original PreInit failed')
    case.initialized(1)  # Expose the constructed object to the control handler.
    rc, client = case.alloc(0, 0, 0, 0)
    if rc:
        raise RuntimeError(f'client allocation failed: {rc:#x}')
    rc, device = case.alloc(client, client, 0, 0x80, params=rm.device_params(share=client, mode=2))
    if rc:
        raise RuntimeError(f'device allocation failed: {rc:#x}')
    rc, output = case.control(client, device, 0x800292, params=bytes(804))
    if rc:
        raise RuntimeError(f'class-list control failed: {rc:#x}')
    count, *entries = struct.unpack('<201I', output)
    if not 0 < count <= len(entries):
        raise RuntimeError('invalid class count')
    classes = list(entries[:count])
    if args.expect_stock:
        expected = json.loads(args.expect_stock.read_text())
        if expected['class_count'] != count or classes != [int(v, 16) for v in expected['classes']]:
            raise SystemExit(f'{count} classes returned: ordered stock-list comparison failed')
    if args.context_controls:
        report = dict(original_rm_sha256=rm.DIGEST, source='offline original RM replay',
                      display_phase=args.display_phase, observations=context_controls(case, client, device, args.command))
        args.context_controls.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(dict(display_phase=args.display_phase, original_rm_sha256=rm.DIGEST, engine_preinit_callbacks=args.full_preinit,
                          engine_load_executed=False, physical_classlist_captured=False,
                          reply_sha256=hashlib.sha256(output).hexdigest(),
                          class_count=count, classes=[hex(v) for v in entries[:count]]), indent=2))


if __name__ == '__main__':
    main()
