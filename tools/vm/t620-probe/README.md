# T620 inventory guest

`probe.py` boots Linux `7.0.14-26-pve` in a disposable, single-vCPU KVM guest with 768 MiB RAM, a static BusyBox initramfs, a serial console, and no disks, network, host filesystem mounts, or monitor. Each run writes a JSON result and its serial log under the operator's private `runs/` directory. The VM exits after its init finishes or a 95-second watchdog expires.

Stage these scripts in the unprivileged research account, supply the Debian BusyBox static executable with `--busybox PATH`, and point `--module` at a trusted standalone inventory-guarded `nvidia_rs.ko` built for the pinned kernel. The host-side checks require the T620's singleton IOMMU groups and the M10's PCI ID. The operator owns workload draining, VFIO binding, host recovery, and the decision to release each device.

An empty-device smoke uses the physical run's QEMU privilege drop and exercises the staged kernel module load/unload lifecycle.

```sh
./probe.py --vfio-smoke --module "$module_path" --busybox "$busybox_path"
```

After the selected endpoints have been drained and bound to VFIO, pass one explicit `--device "$host_bdf"` per M10. Add `--chip-id` to request the separately guarded GPU identity read from the inventory-only driver in the guest. By default the guest reads PCI inventory and the driver's per-device status and PCIe capabilities.

```sh
./probe.py --module "$module_path" --busybox "$busybox_path" --device "$host_bdf"
```

A physical success requires the expected emulated-root-port mapping for each device, guest BAR sizes matching the host, actual sysfs binding, the inventory-only driver marker and capabilities, module unload, and release of every guest device. The result establishes binding and inventory only. Real compute, DMA, interrupts, P2P, and CUDA workloads require separate tests. Guest PCIe link and capability fields describe what QEMU exposes. Hardware reset and memory layout can be affected by normal passthrough attachment and release.

The launcher uses the system QEMU binary, a process time limit, Linux no-new-privileges, and QEMU's syscall sandbox. Physical runs acquire the VFIO handles and memory lock limit at startup and drop to the invoking account via QEMU's user setting. The launcher contains no host bind/unbind, PCI reset, new-ID, service or power commands.

## GM107 physical capacity

Pass `--chip-id --vram-capacity` with explicitly selected M10 functions to measure each one's memory partition geometry and capacity. The guest verifies each chip identity, and the host compares the independently measured total with the stock T620 M10 baseline of 8,192 MiB per GPU. Separate positive chip identification and capacity settings are required. Inventory mode keeps compute and DMA disabled.

The measurement follows Nouveau in Linux v6.17 (commit `e5f0a698b34ed76002dc5cff3804a61c80233a7a`). The GM107 uses a 32-bit disabled-subpartition mask. The probe checks the FBP and FBPA counts, reads the capacity only of enabled subpartitions, and aggregates these by framebuffer partition. A maximum of 32 amount registers can be read. All reads use fixed hardware register locations in BAR0. [GM107 hardware callbacks](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/drivers/gpu/drm/nouveau/nvkm/subdev/fb/ramgm107.c#L25-L42) · [FBPA grouping](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/drivers/gpu/drm/nouveau/nvkm/subdev/fb/ramgf108.c#L27-L42) · [Capacity units and address layout](https://github.com/torvalds/linux/blob/e5f0a698b34ed76002dc5cff3804a61c80233a7a/drivers/gpu/drm/nouveau/nvkm/subdev/fb/ramgf100.c#L464-L565).

The `common_mib` field records the smallest nonempty FBP capacity multiplied by the number of nonempty FBPs. Any remaining memory is reported separately as `mixed_mib`. Nouveau places mixed memory higher in the physical address space, and reserves memory for VGA and firmware when creating its allocator. This inventory leaves the allocator disabled. Available memory, valid allocation ranges and peer accessibility require independent verification.
