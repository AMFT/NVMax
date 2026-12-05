## M10 runtime flush and bus-master comparison

Trial 20261204-150414-3716382 ran once on physical 0000:44:00.0 with driver commit 6a91ef8. Module SHA-256 is in owned-gate.log. All 37 validation steps passed, including 1,069 Rust tests. The native-hello client, SM50 cubin, seed 8675309 and six-checkpoint sampler were identical to stock trial 20261204-140210-3651745 and standalone baseline 20261204-143707-3684677.

| Measurement | Stock | Previous standalone | Patched standalone |
|---|---|---|---|
| Flush register | 0x48800 | 0 | 0x48800 |
| PCI_COMMAND after context | 0x0507 | 0x0103 | 0x0107 |
| GP_GET at six checkpoints | Advanced on both units | Both zero | Unit 0 held at 1, unit 1 held at 2 |
| Correct words | 64/64 | 0/64 | 0/64, every word zero |

CUDA returned success from launch, synchronize, download, free, module unload and context destroy. Private runtime teardown returned -16. The guest kernel refused module removal while the DMA page was retained. Guest exit returned the chip to the host NVIDIA driver. Dashboard and P40 service active. Upstream PCI fatal error total stayed at two. Six-minute coordinator checks remain paused.

The module logged its owned flush page at 8.250355 s with encoded address 0x48800 and PCI command 0x107. The queue pointers were already nonzero at the first measurement after context creation. These snapshots do not identify which setup commands were consumed or prove the test kernel executed. Compare the producer's published PUT and channel identity with the matching consumer GET across the launch boundary next.
