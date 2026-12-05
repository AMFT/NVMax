# `tools/` — samplers, runners, gate and extraction tooling

Everything here was built by the crew to make Maxwell bring-up verifiable without risking the
host: an offline validation gate, register samplers that run inside a disposable VFIO guest,
paired stock-vs-standalone capture runners, and the extraction and correlation scripts that
turn raw captures into findings.

Two provenance groups are kept apart on purpose:

- **Repository tooling** — from the driver repository at the exported tip
  `2e1ff2f9c80d5cc1b91fd8ae0d66bdf22da4e5de`, paths mirroring upstream `tools/`.
- **Capture tooling** — `capture/`, the per-trial samplers, guest commands, host-side runners
  and summarizers used for the paired runs. These were not committed to the driver repository.

## Repository tooling

| Path | Files | What it is |
|---|---|---|
| top level | 76 | The offline gate and its checks: `validate_all.sh`, 44 `check_*.py` verifiers (GM107 register models, class database, RAMFC image, runlist header, FECS/GPCCS layout, memory-controller startup, PCI BARs, …), `test_note_code_disjointness.py` (added with the `2e1ff2f` refresh — `validate_all.sh` gained a gate step that calls it, so the two ship together), `oracle_maxwell_pascal.py`, `extract_gm107_firmware.py`, `compile_gm107_board.py`, `gm107_channel_world.py`, `summarize_gm107_startup.py`, and the CUDA/parity helpers. |
| `vm/` | 56 | Disposable-guest runners and observers. Top level: `run_vfio_guest.py`, `run_guest.py`, `build_guest_test.sh`, `build_initramfs.sh`, `verify_rust_guest.py`, `guest_results.py`, `test_gm107_runtime_teardown.py`, the `mm-arch-info-*` observer/guard set, and the `m10-channel-window.h` / `m10-context-call.h` client hooks. Subdirectories: `t620-r580/` (stock-driver guest with a thermal guard), `t620-probe/`, `t620-local-activation/`, `t620-clock-ab/` (clock A/B probes and ROM decoding), `gm107-peer-vulkan/` (peer transfers over Vulkan), `m10-drm-peer/`. |
| `iommu_probe/` | 2 | The IOMMU mapping probe used to measure the host's peer facts. |
| `tests/` | 3 | Tests for the tooling itself. |
| `identity-trial/` | 7 | The paired identity-capture harness: `base-runner.sh`, `stock-run.sh`, `stage.sh`, `stock-command.sh`, `standalone.sh`, `sampler.c`, `module.sha256`. |

`identity-trial/` deserves a note. It is the **corrected** harness: the runner was repointed
to the identity guest command, the sampler gained a constructor that prints its own loaded
path, and the guest side now exits unless that banner appears in the client log. Those fixes
were made after the capture that ran on 2026-12-04 missed its purpose — see
`docs/03-paired-identity-capture-and-pairing-table.md`. **The corrected harness has since been run**,
on 2026-12-05: all twelve identity conditions were present and `identity_rc=0`, so both instrumentation
defects are closed as fixed. See `docs/03-…` §10.

## Capture tooling — `capture/`

| Directory | What it captured |
|---|---|
| `launch-report/` | `sampler.c` plus the staging scripts for the queue-state and geometry captures. |
| `launch-sem/` | `sampler.c`, `decode.py` and `capture.inc` for the semaphore and method captures. |
| `launch-queue/` | `queue-sample.c` and the standalone staging for the paired launch-queue diagnosis. |
| `launch-gr/` | `gr.c`, `retirement.c` and the release/retirement staging for the graphics-FIFO work. |
| `launch-method/` | `method.c` and staging for the method-class capture. |
| `paired-flush-diagnostic/` | The paired stock-vs-standalone flush and bus-master diagnostic: `prepare.py`, `runner-paired.sh`, `paired-flush-command.sh`, `summarize_paired.py`, its tests, and the superseded first sampler. |
| `stock-flush-comparison/` | The stock positive-control harness: `run.sh`, `base.{py,sh}`, `prepare.py`, `sample.c`, `stock-diag-vfio.py`, `stock-flush-command.sh`, `summarize.py`. |

The `base-runner.sh` in each capture directory is a **host-side orchestration wrapper**, not a
generic tool: it pauses the host dashboard, enforces a quiet interval that aborts on the first
blocked NVIDIA worker, and carries the restore trap and recovery cut-off re-checks. Each one is
a substitution variant of the same runner, differing in which guest command and sampler it
invokes — which is exactly the difference between trials, so all of them are kept.

## Not included

- Host BMC administration (`idrac_power.py`) — not driver tooling, and it carries an internal
  host address.
- Inference-workload labs (`m10-layer8`, `m10-experts80`, `m10-moe-*`, `qnext-expert-graph`,
  `bench/`, `vm/m10-expert-dispatch`, `vm/t620-expert-guest`, `vm/t620-cpu-placement`) —
  workload experiments rather than bring-up or verification tooling.
- Artifact collectors that embed a private host address.
