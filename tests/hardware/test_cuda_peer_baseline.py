"""CPU-only access, verification, and cleanup checks for cuda_peer_baseline."""
import importlib.util
from pathlib import Path
import unittest


script = Path(__file__).resolve().parents[2] / 'tools' / 'cuda_peer_baseline.py'
spec = importlib.util.spec_from_file_location('cuda_peer_baseline', script)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
BDFS = ['0000:41:00.0', '0000:81:00.0']


class FakeCuda:
    def __init__(self, supported=(True, True), corrupt=None):
        self.supported = supported
        self.corrupt = corrupt
        self.buffers = {}
        self.kernels = []

    def device(self, address):
        return BDFS.index(address)

    def can_access(self, accessor, owner):
        return self.supported[accessor]

    def allocate(self, dev, stack):
        self.buffers[dev] = []
        stack.callback(self.buffers.pop, dev)
        return dev

    def write(self, allocation, words):
        self.buffers[allocation] = list(words)

    def read(self, allocation):
        return list(self.buffers[allocation])

    def local_kernel(self, allocation):
        return True

    def peer_kernel(self, accessor, owner):
        if not self.supported[accessor]:
            raise AssertionError('unsupported access attempted')
        self.kernels.append((accessor, owner))
        if self.corrupt != 'local':
            self.buffers[accessor] = self.read(owner)
        if self.corrupt != 'remote':
            self.buffers[owner] = [x ^ probe.MASK for x in self.buffers[owner]]


class PeerBaselineTests(unittest.TestCase):
    def test_success_requires_both_directions(self):
        cuda, report = FakeCuda(), {}
        self.assertEqual(probe.run(cuda, BDFS, False, report), 0)
        self.assertEqual(cuda.kernels, [(0, 1), (1, 0)])
        self.assertTrue(all(r['host_staged'] == r['peer_kernel'] == 'passed'
                            for r in report['directions']))
        self.assertEqual(cuda.buffers, {})

    def test_unsupported_directions_are_never_exercised(self):
        for support in [(False, False), (True, False), (False, True)]:
            with self.subTest(support=support):
                cuda, report = FakeCuda(support), {}
                self.assertEqual(probe.run(cuda, BDFS, False, report), 77)
                self.assertEqual(cuda.kernels, [(i, 1-i) for i in range(2) if support[i]])
                for i, result in enumerate(report['directions']):
                    self.assertEqual(result['host_staged'], 'passed')
                    self.assertEqual(result['peer_kernel'], 'passed' if support[i] else 'skipped_unsupported')
                self.assertEqual(cuda.buffers, {})

    def test_explicit_mapping_records_each_denial_without_a_kernel(self):
        cuda, report = FakeCuda((False, False)), {}
        requests = []
        def deny(accessor, owner):
            requests.append((accessor, owner))
            raise probe.PeerMappingUnsupported('CUDA_ERROR_PEER_ACCESS_UNSUPPORTED (217)')
        cuda.peer_kernel = deny
        self.assertEqual(probe.run(cuda, BDFS, False, report, request_mapping=True), 77)
        self.assertEqual(requests, [(0, 1), (1, 0)])
        self.assertTrue(all(d['peer_kernel'] == 'not_launched_mapping_denied'
                            for d in report['directions']))
        self.assertFalse(cuda.buffers)

    def test_granted_mapping_still_requires_verified_data(self):
        cuda, report = FakeCuda(corrupt='remote'), {}
        cuda.can_access = lambda accessor, owner: False
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            probe.run(cuda, BDFS, False, report, request_mapping=True)
        self.assertEqual(cuda.kernels, [(0, 1)])

    def test_local_controls_can_run_without_peer_access(self):
        cuda, report = FakeCuda(), {}
        self.assertEqual(probe.run(cuda, BDFS, False, report, local_only=True), 0)
        self.assertEqual(cuda.kernels, [])
        self.assertTrue(all(r['local_kernel'] == 'passed' and r['peer_kernel'] == 'skipped_by_request'
                            for r in report['directions']))

    def test_bad_local_kernel_prevents_any_peer_attempt(self):
        cuda, report = FakeCuda(), {}
        cuda.local_kernel = lambda allocation: False
        with self.assertRaisesRegex(RuntimeError, 'same-GPU kernel'):
            probe.run(cuda, BDFS, False, report)
        self.assertEqual(cuda.kernels, [])

    def test_no_query_only_allocations(self):
        cuda, report = FakeCuda((False, True)), {}
        def forbid(*args):
            self.fail('query-only tried to allocate')
        cuda.allocate = forbid
        self.assertEqual(probe.run(cuda, BDFS, True, report), 0)
        self.assertEqual(cuda.kernels, [])
        self.assertEqual([r['can_access_peer'] for r in report['directions']], [False, True])

    def test_verify_remote_load_and_store_independently(self):
        for corrupt in ('local', 'remote'):
            with self.subTest(corrupt=corrupt):
                cuda, report = FakeCuda(corrupt=corrupt), {}
                with self.assertRaisesRegex(RuntimeError, 'verification failed'):
                    probe.run(cuda, BDFS, False, report)
                self.assertEqual(report['directions'][0]['peer_kernel'], 'failed')
                self.assertEqual(cuda.buffers, {})

    def test_missing_host_copy_blocks_peer_work(self):
        cuda, report = FakeCuda(), {}
        cuda.write = lambda *args: None
        with self.assertRaisesRegex(RuntimeError, 'host-staged'):
            probe.run(cuda, BDFS, False, report)
        self.assertEqual(cuda.kernels, [])
        self.assertEqual(cuda.buffers, {})

    def test_addresses_and_duplicate_selection(self):
        self.assertEqual(probe.bdf('00000000:0A:1F.7'), '0000:0a:1f.7')
        for bad in ('0', '0000:41:21.0', '0000:41:00.8', '00010000:41:00.0'):
            with self.assertRaises(probe.argparse.ArgumentTypeError):
                probe.bdf(bad)
        with self.assertRaisesRegex(ValueError, 'same CUDA device'):
            probe.run(FakeCuda(), [BDFS[0], BDFS[0]], False, {})


if __name__ == '__main__':
    unittest.main()
