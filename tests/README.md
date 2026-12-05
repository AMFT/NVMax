# `tests/` — crew test clients and mocks

The 9 files under upstream `tests/` that differ between the fork point
`f002da37b2975830c6b7dabfac14ca219a631558` and the exported tip
`2e1ff2f9c80d5cc1b91fd8ae0d66bdf22da4e5de`. Paths mirror upstream, so this directory can be
copied straight over an NVDriver checkout's `tests/`.

| Path | What it is |
|---|---|
| `hardware/native_hello.rs` | The `native-hello-words` client used by every hardware run in `evidence/` — the binary whose 64-word readback is the pass/fail signal. |
| `hardware/README.txt`, `hardware/test_cuda_peer_baseline.py` | How the hardware client is driven, and the CUDA peer-access baseline test. |
| `dma-mock/linux/types.h` | Kernel type shims for the DMA mock. |
| `native-compute/include/` | Headers for the native-compute path (`clc3c0qmd.h`) plus their README. |
| `vm/edu_adapter_test.c`, `vm/rmapi_user_test.c`, `vm/test_result_gate.py` | Guest-side adapter and RMAPI user tests, and the gate that validates a run's result record. |

The Phase 2 and Phase 3 offline suite lives separately under `kernel/phase2/tests/pci-aer/`,
because it belongs to the Phase 2/3 branch rather than this tip.
