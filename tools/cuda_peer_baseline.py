#!/usr/bin/env python3
"""Check stock CUDA peer access for two explicit PCI addresses. No toolkit required.

Writes a 1 KiB pattern to memory allocated by this process on each GPU. After
checking a host-staged copy in both directions, a single CUDA block on each
supported accessor reads and changes the owner's allocation. Both the local
read witness and the owner's final bytes must match. These are correctness
checks, not a measurement of the physical route, speed, or cross-VM isolation.

Exit 0: requested checks passed. Exit 1: a check failed. Exit 77: CUDA is
unavailable or a requested peer direction is unsupported. --query-only avoids
creating contexts or launching work. The normal run creates private CUDA
contexts (each incurs driver overhead) and destroys them on exit.
--request-mapping also calls cuCtxEnablePeerAccess on pairs that report false.
The kernel only launches after that API has granted access.
"""
import argparse
import ctypes as C
from contextlib import ExitStack
import json
import os
import re
import sys

INT, UINT, PTR, DEV_PTR, SIZE = C.c_int, C.c_uint, C.c_void_p, C.c_uint64, C.c_size_t
WORDS = 256
DATA = UINT * WORDS
MASK = 0xA53CD7E1
PTX = b"""
.version 4.2
.target sm_50
.address_size 64
.visible .entry check_peer(.param .u64 remote, .param .u64 witness, .param .u32 mask) {
    .reg .b32 %r<5>;
    .reg .b64 %rd<6>;
    ld.param.u64 %rd1, [remote];
    ld.param.u64 %rd2, [witness];
    ld.param.u32 %r1, [mask];
    mov.u32 %r2, %tid.x;
    mul.wide.u32 %rd3, %r2, 4;
    add.u64 %rd4, %rd1, %rd3;
    add.u64 %rd5, %rd2, %rd3;
    ld.global.u32 %r3, [%rd4];
    st.global.u32 [%rd5], %r3;
    xor.b32 %r4, %r3, %r1;
    st.global.u32 [%rd4], %r4;
    ret;
}
"""


class NoCuda(Exception):
    pass


class PeerMappingUnsupported(RuntimeError):
    pass


class Cuda:
    def __init__(self):
        try:
            self.lib = C.CDLL('libcuda.so.1')
        except OSError as exc:
            raise NoCuda('libcuda.so.1 unavailable') from exc
        pointer = C.POINTER
        signatures = {
            'cuInit': [UINT],
            'cuDeviceGetByPCIBusId': [pointer(INT), C.c_char_p],
            'cuDeviceCanAccessPeer': [pointer(INT), INT, INT],
            'cuCtxCreate_v2': [pointer(PTR), UINT, INT],
            'cuCtxSetCurrent': [PTR],
            'cuCtxDestroy_v2': [PTR],
            'cuCtxEnablePeerAccess': [PTR, UINT],
            'cuCtxDisablePeerAccess': [PTR],
            'cuMemAlloc_v2': [pointer(DEV_PTR), SIZE],
            'cuMemcpyHtoD_v2': [DEV_PTR, PTR, SIZE],
            'cuMemcpyDtoH_v2': [PTR, DEV_PTR, SIZE],
            'cuModuleLoadData': [pointer(PTR), PTR],
            'cuModuleGetFunction': [pointer(PTR), PTR, C.c_char_p],
            'cuLaunchKernel': [PTR, UINT, UINT, UINT, UINT, UINT, UINT,
                               UINT, PTR, pointer(PTR), pointer(PTR)],
            'cuCtxSynchronize': [],
            'cuGetErrorName': [INT, pointer(C.c_char_p)],
        }
        for name, args in signatures.items():
            func = getattr(self.lib, name)
            func.argtypes = args
            func.restype = INT
        self.call('cuInit', 0)

    def call(self, name, *args):
        result = getattr(self.lib, name)(*args)
        if result == 100 and name == 'cuInit':
            raise NoCuda('CUDA reports no devices')
        if result:
            error = C.c_char_p()
            self.lib.cuGetErrorName(result, C.byref(error))
            label = error.value.decode() if error.value else str(result)
            if name == 'cuCtxEnablePeerAccess' and result == 217:
                raise PeerMappingUnsupported(f'{label} ({result})')
            raise RuntimeError(f'{name}: {label} ({result})')

    def device(self, address):
        dev = INT()
        self.call('cuDeviceGetByPCIBusId', C.byref(dev), address.encode())
        return dev.value

    def can_access(self, accessor, owner):
        result = INT()
        self.call('cuDeviceCanAccessPeer', C.byref(result), accessor, owner)
        return bool(result.value)

    def allocate(self, dev, stack):
        ctx = PTR()
        self.call('cuCtxCreate_v2', C.byref(ctx), 0, dev)
        # Context destruction frees its module and allocations even after errors.
        stack.callback(self.call, 'cuCtxDestroy_v2', ctx)
        buf = DEV_PTR()
        self.call('cuMemAlloc_v2', C.byref(buf), C.sizeof(DATA))
        return ctx, buf

    def write(self, allocation, words):
        ctx, buf = allocation
        self.call('cuCtxSetCurrent', ctx)
        self.call('cuMemcpyHtoD_v2', buf, C.byref(DATA(*words)), C.sizeof(DATA))
        # The consumer may be a different context. Pageable HtoD can return after staging.
        self.call('cuCtxSynchronize')

    def read(self, allocation):
        ctx, buf = allocation
        self.call('cuCtxSetCurrent', ctx)
        data = DATA()
        self.call('cuMemcpyDtoH_v2', C.byref(data), buf, C.sizeof(data))
        return list(data)

    def local_kernel(self, allocation):
        ctx, original = allocation
        self.call('cuCtxSetCurrent', ctx)
        witness = DEV_PTR()
        self.call('cuMemAlloc_v2', C.byref(witness), C.sizeof(DATA))
        expected = pattern(0xB654321)
        self.write((ctx, witness), [0] * WORDS)
        self.write((ctx, original), expected)
        self._kernel((ctx, witness), allocation, peer_access=False)
        return self.read((ctx, witness)) == expected and self.read(allocation) == [x ^ MASK for x in expected]

    def peer_kernel(self, accessor, owner):
        self._kernel(accessor, owner, peer_access=True)

    def _kernel(self, accessor, owner, peer_access):
        ctx, witness = accessor
        peer, remote = owner
        self.call('cuCtxSetCurrent', ctx)
        mod, fn = PTR(), PTR()
        self.call('cuModuleLoadData', C.byref(mod), C.cast(C.c_char_p(PTX), PTR))
        self.call('cuModuleGetFunction', C.byref(fn), mod, b'check_peer')
        mask = UINT(MASK)
        args = (PTR * 3)(C.addressof(remote), C.addressof(witness), C.addressof(mask))
        if peer_access:
            self.call('cuCtxEnablePeerAccess', peer, 0)
        try:
            self.call('cuLaunchKernel', fn, 1, 1, 1, WORDS, 1, 1, 0, None, args, None)
            self.call('cuCtxSynchronize')
        finally:
            if peer_access:
                self.call('cuCtxDisablePeerAccess', peer)


def bdf(value):
    if not re.fullmatch(r'[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\.[0-7]', value):
        raise argparse.ArgumentTypeError('expected PCI address such as 0000:41:00.0')
    domain, rest = value.lower().split(':', 1)
    normalized = int(domain, 16)
    if normalized > 0xffff:
        raise argparse.ArgumentTypeError('PCI domain exceeds 16 bits')
    return f'{normalized:04x}:{rest}'


def pattern(seed):
    return [((i + 1) * 0x9E3779B1 ^ seed) & 0xffffffff for i in range(WORDS)]


def run(cuda, addresses, query_only, report, local_only=False, request_mapping=False):
    dev = [cuda.device(a) for a in addresses]
    if dev[0] == dev[1]:
        raise ValueError('addresses resolve to the same CUDA device')
    directions = report['directions'] = []
    for i in range(2):
        directions.append(dict(accessor=addresses[i], owner=addresses[1-i],
                               can_access_peer=cuda.can_access(dev[i], dev[1-i]),
                               host_staged='not_run', peer_kernel='not_run'))
    if query_only:
        return 0
    with ExitStack() as stack:
        buffers = [cuda.allocate(d, stack) for d in dev]
        for i, buf in enumerate(buffers):
            directions[i]['local_kernel'] = 'failed'
            if not cuda.local_kernel(buf):
                raise RuntimeError('same-GPU kernel read or write verification failed')
            directions[i]['local_kernel'] = 'passed'
        for i, direction in enumerate(directions):
            direction['host_staged'] = 'failed'  # set to passed only after readback
            expected = pattern(0x12345678 + i)
            local, remote = buffers[i], buffers[1-i]
            cuda.write(local, expected)
            cuda.write(remote, [0] * WORDS)
            cuda.write(remote, cuda.read(local))
            if cuda.read(remote) != expected:
                raise RuntimeError('host-staged pattern mismatch')
            direction['host_staged'] = 'passed'

        for i, direction in enumerate(directions):
            if local_only:
                direction['peer_kernel'] = 'skipped_by_request'
                continue
            if not direction['can_access_peer'] and not request_mapping:
                direction['peer_kernel'] = 'skipped_unsupported'
                continue
            direction['peer_kernel'] = 'failed'
            local, remote = buffers[i], buffers[1-i]
            expected = pattern(0xACE02468 + i)
            cuda.write(local, [0] * WORDS)
            cuda.write(remote, expected)
            try:
                cuda.peer_kernel(local, remote)
            except PeerMappingUnsupported as exc:
                direction['peer_enable_error'] = str(exc)
                direction['peer_kernel'] = 'not_launched_mapping_denied'
                continue
            if cuda.read(local) != expected or cuda.read(remote) != [x ^ MASK for x in expected]:
                raise RuntimeError('peer kernel read or write verification failed')
            direction['peer_kernel'] = 'passed'
    return 0 if local_only or all(d['peer_kernel'] == 'passed' for d in directions) else 77


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('first', type=bdf)
    parser.add_argument('second', type=bdf)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--query-only', action='store_true')
    mode.add_argument('--local-only', action='store_true', help='exercise same-GPU kernels and host staging only')
    mode.add_argument('--request-mapping', action='store_true',
                      help='request a CUDA peer mapping even if the capability query says unavailable')
    args = parser.parse_args()
    if args.first == args.second:
        parser.error('select two distinct PCI addresses')
    report = {'addresses': [args.first, args.second], 'query_only': args.query_only}
    if args.request_mapping:
        report['request_mapping'] = True
    os.environ['CUDA_CACHE_DISABLE'] = '1'  # no persistent JIT cache for this probe
    try:
        code = run(Cuda(), report['addresses'], args.query_only, report, args.local_only, args.request_mapping)
    except NoCuda as exc:
        report['reason'] = str(exc)
        code = 77
    except (RuntimeError, AttributeError, ValueError, OSError) as exc:
        report['error'] = str(exc)
        code = 1
    report['status'] = {0: 'passed', 1: 'failed', 77: 'skipped'}[code]
    print(json.dumps(report, indent=2))
    return code


if __name__ == '__main__':
    sys.exit(main())
