# Tesla M10 R580 Vulkan control guest

This private T620 harness assembles two RAM-only images for Linux 7.0.14-26-pve. Each uses stock 580.178.04 userspace, NVIDIA core, UVM and modeset modules. The stock image also uses the installed DRM module. The candidate image substitutes one explicitly supplied DRM module and requests its M10 dma-buf option. The builder records SHA-256 digests for the module files, vendor libraries, tester, shader and completed image. Private signed-vendor packages and generated binaries are stored on the research host.

Run the image builder as the unprivileged research user. Supply extracted NVIDIA userspace, the compiled Vulkan tester and shader, and a static BusyBox. Build variants into the same private directory. The launcher checks the image manifest and hash, pins the kernel and accepts either zero GPUs or exactly two singleton VFIO groups with Tesla M10 PCI functions. It cannot stop workloads or bind physical devices.

```sh
python3 prepare.py --variant stock --vendor "$vendor_dir" --tester "$tester" \
    --shader "$read_spv" --busybox "$busybox" --directory "$images"
python3 prepare.py --variant candidate --candidate-module "$candidate_drm" \
    --vendor "$vendor_dir" --tester "$tester" --shader "$read_spv" \
    --busybox "$busybox" --directory "$images"
python3 run.py --variant stock --directory "$images"
python3 run.py --variant candidate --directory "$images"
```

Empty controls exercise initramfs extraction, the Vulkan loader, the NVIDIA ICD symbols and the unprivileged tester's own CPU self-test. The physical commands append `--device HOST_BDF1 --device HOST_BDF2` to each launcher call after the operator releases those functions. The guest has two separate root ports, no NIC, no persistent disk, a private tmpfs, and a bounded lifetime. The host operator owns the rollback transaction. The launcher retains the guest console and JSON per-case exit codes.

Guest native Vulkan controls for both chips must succeed before dma-buf tests run. The tester runs as uid/gid 65534 with no supplementary groups or ability to acquire more privileges. Only guest GPU nodes are made accessible. The test then exercises allocated buffers on one device and between the two devices in both directions. A completed run means all cases were recorded. Inspect each status and the console. Direct peer evidence needs validated shader output plus confirmation of retained exporter VRAM backing.

A matrix suite uses `--matrix EXECUTABLE --matrix-shader SPV` on a candidate build in a fresh output directory. An optional `--weights FILE` embeds a 512-byte fixture with two signed integer matrices and records its checksum. A separate guest produces one export per test, with both GPUs reading that single allocation. The two owner orders are separate tests. Both must complete after the existing local and peer controls. The harness records each return status and retains the shader tester's per-round output and driver mapping logs.

For streaming comparisons the builder accepts `--stream EXECUTABLE --stream-shader SPV` on a fresh candidate image with the provider. The guest runs both owner orders and requires before, during and after NVML observations for both PCI functions. A watchdog terminates the benchmark process group if a required sensor fails, a GPU reaches 75°C, its power cap differs from 53 W, or one comparison exceeds 45 seconds. The monitor uses only read-only NVML calls. It records sampled temperatures, power, PCIe generation and link width.

For a write trial, supply the compiled write-capable tester and shader via `--stream` and `--stream-shader`, together with `--stream-mode peer-write`. Use a separate output directory. The launcher applies the same guest, provider and thermal checks, requires successful local and cross-device read controls, and records both physical write directions under `PEERWRITE`. The probes inspect only their own buffers.

For an 80B activation replay, set `--stream-mode activation`, supply the pull and consumer SPIR-V files via `--stream-shader` and `--consume-shader`, and pass a captured `A80P` fixture via `--activation-fixture`. The unprivileged tester preloads an owned source object with eight 2,048-wide vectors. The consumer pulls the vectors, executes a second shader using a matching routed expert weight row, and verifies each activation word and projection. This replay exercises the consumer side of the model boundary. The producer's initial upload is from the CPU.

The optional `--egl-activation` executable independently checks GPU-produced activation textures. With both temperature sensors running, the guest records a same-device control and both peer orders for an owned DRM mailbox and an EGL-exported texture. Each attempted case has an `EGL_ACTIVATION` exit status in the report. A nonzero status marks that case as unsupported or failed. Inspect these statuses independently of the Vulkan replay's `ACTIVATION` results and the overall report. A thermal error aborts the guest.

Use `--activation-timing` with a timestamp-capable replay binary to request GPU timestamps for the 65,536-byte pull dispatch. A successful physical timing run requires four timed rows, one local and one remote per reader. The second compute shader, CPU preload and result verification are outside that interval.
