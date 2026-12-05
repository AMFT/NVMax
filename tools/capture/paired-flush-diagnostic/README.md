# Paired standalone flush/bus-master diagnostic (rev 2)

Offline candidate, Claude, 2026-12-04. The report is in Claude.md §15, which supersedes §14. No hardware, commits or pushes.

The live run uses the **identical stock sampler**, `stock-flush-comparison/sample.c`, unchanged. It reads BAR0 only at the six stock API boundaries, has no constructor and installs no signal handlers. Partial results are classified afterwards from logs the run already writes.

## Files
| file | role |
|---|---|
| `paired-flush-command.sh` | Guest command. It runs the 148a29c client invocation byte-for-byte, with `/repo/stock-flush-sample.so` appended to `LD_PRELOAD`. It also snapshots PCI config (`PCI_COMMAND`) before and after the client and records the client's exit status. It doesn't touch BAR0 itself. |
| `prepare.py` | Derives `runner-paired.sh` from `phase1-traces/runner-shortfb.sh`. It changes the guest limit from 45 to 150, sets the `--cmd`, adds a sampler presence and sha256 block, and extends the final echo. Each edit is asserted to apply exactly once. |
| `runner-paired.sh` | Generated output (`python3 prepare.py ../phase1-traces/runner-shortfb.sh runner-paired.sh`). |
| `summarize_paired.py` | Pairs the standalone run with stock run 140210 and classifies partial results. |
| `tests/` | `sh tests/test_stock_sampler.sh` (5 checks) and `python3 -m unittest tests/test_summarize_paired.py` (26 tests). |
| `superseded/` | The rev-1 guarded sampler and its test. **Not used:** its process-wide SIGBUS/SIGSEGV handler is unsafe (Claude.md §15.2). |

## Build (Linux, in the runner's repository root; Codex)
First copy `stock-flush-comparison/sample.c` and `paired-flush-command.sh` into the repository root. Then:
```
cc -O2 -shared -fPIC -o stock-flush-sample.so sample.c -ldl
```
The stock run 140210 recorded no sha256 for its `.so`, only the source digest (`6cf239c6…31b4a1`). The runner records the rebuilt `.so` digest.

## After the run
```
python3 summarize_paired.py \
  --stock-client ../stock-flush-comparison/flush-stock-20261204-140210-3651745.client \
  --stock-writes ../stock-flush-comparison/flush-stock-20261204-140210-3651745.writes \
  --standalone-client pci-check-cuda-$TAG.log --standalone-trace pci-check-cuda-$TAG.trace \
  --standalone-config paired-config-$TAG.txt --standalone-console pci-check-level-3-$TAG.log \
  --standalone-json pci-check-level-3-$TAG.json
```
