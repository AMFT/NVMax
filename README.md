# NVMax

![NVMax — Tesla M10, quad-die Maxwell](assets/nvmax.jpg)

**A port of the NVDriver project to Maxwell chips.**

NVMax adapts the [NVDriver](https://github.com/nvdriver/nvdriver) Rust GPU driver to NVIDIA's Maxwell architecture (GM107), targeting the **Tesla M10** — a quad-die server card with four GM107 GPUs and 32 GB of GDDR5 on a single PCIe board.

## Why

The M10 is cheap, plentiful, and almost entirely unsupported by modern open drivers for compute: four dies per card, 8 GB each. Four cards pool **16 dies and 128 GB** of VRAM behind PCIe switches — an attractive target for large-model inference *if* the dies can be driven properly, with peer-to-peer transfers and sane clocks. NVDriver upstream targets newer architectures; NVMax is the Maxwell port.

## Goals

- Full GM107 bring-up in the Rust driver: channel/FIFO setup, runlist submission, memory management, interrupt service — at parity with the proprietary 580-series driver on the same hardware
- Peer-to-peer DMA across dies and cards over the PEX8747 PCIe switch fabric
- Custom clock control
- A test rig and offline gate that make every change verifiable without risking the host

## Status

Active reverse-engineering and bring-up (December 2026). The driver boots the card and submits work; a graphics completion-semaphore stall is under active investigation with paired stock-vs-custom captures. The C kernel shim carries hardened teardown/recovery paths (pending-transaction drain, per-die bus-reset fencing, module-ownership invariants), and a Phase 3 peer-to-peer layer (bounds-checked peer PTE mapping, route records with a crash journal, and opt-in PEX8747 ACS relax) is committed on its own branch. Both are covered by an offline suite of **1,178 checks** measured at the published pin — 926 in the AER suite plus 252 host PCI fixture checks — none of which touches hardware. See `docs/` for the findings as they land.

## Layout

- `driver/` — the Rust driver, Maxwell port
- `kernel/` — the C kernel shim and recovery/fencing paths
- `delta1/` — the M10 eviction line, published unmerged alongside the main line
- `tools/` — register sampler, paired-capture runners, offline validation gate
- `docs/` — reverse-engineering findings and design notes
- `evidence/` — index of hardware run artifacts

## Credit

NVMax is a port of **[NVDriver](https://github.com/nvdriver/nvdriver)** and would not exist without that project and its maintainers. It also builds on NVIDIA's open kernel modules and on public Maxwell documentation work by the Nouveau project. Upstream attribution is preserved in `NOTICE.txt` and upstream NVDriver's licence in `licenses/nvdriver-LICENSE.txt`; the GPL-2.0 text the kernel shim requires is in `licenses/COPYING-GPL-2.0.txt`. `docs/00-provenance-and-scope.md` §1 records the provenance of each file.

## License

See `licenses/` and `NOTICE.txt`; upstream components remain under their original licenses.
