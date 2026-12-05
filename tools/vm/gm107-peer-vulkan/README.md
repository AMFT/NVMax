# GM107 shader peer-read experiment

This Linux test binds a 256-byte storage buffer to a compute shader on a Tesla M10 selected by its complete PCI address. Each invocation reads 64 independently varying words and writes a transformed witness to a different buffer on the reading GPU's logical device. The CPU checks every word. A second seed changes the contents of the source while the same allocation, binding and shader remain in use.

In `native` mode, a transfer command on the selected GPU fills its own device-local allocation. In `dmabuf` mode the producer is an independently selected M10 DRM device. The test creates one small, process-owned linear buffer using Linux DRM CREATE_DUMB on the owner's primary node, exports that handle as a DMA-BUF, and uses the owner's supported CPU mapping to initialize it. NVIDIA's R580.178.04 scanout allocation requests video memory on devices that have it. The consumer opens the DMA-BUF through Vulkan's supported file-descriptor memory import, then reads it in the compute shader. The result buffer is host-coherent. Each CPU write to the source is bracketed by DMA-BUF CPU access synchronization. The owner object's write-combined CPU mapping is store-fenced before ending DMA-BUF CPU access. The consumer is the only queue that ever accesses this allocation: it was never submitted to scanout or a producer GPU queue. The imported Vulkan buffer acquires its first queue implicitly. A host-write to shader-read barrier and the submission order establish visibility. The host waits for the GPU fence before checking the witness or modifying the allocation again. An exporter that submits work on a different device queue would require separate inter-queue synchronization.

The producer deliberately uses a DRM-originated buffer. Vulkan VUID-VkMemoryAllocateInfo-None-00644 requires matching physical-device lists when importing Vulkan-originated allocations. A Vulkan-originated DMA-BUF exported on one single-GPU logical device and imported on a different one would violate that rule. [Vulkan memory allocation](https://docs.vulkan.org/spec/latest/chapters/memory.html#VUID-VkMemoryAllocateInfo-None-00644) · [Vulkan resource ownership](https://docs.vulkan.org/spec/latest/chapters/resources.html#resources-sharing) · [Vulkan host write ordering](https://docs.vulkan.org/spec/latest/chapters/synchronization.html#synchronization-submission-host-writes) · [NVIDIA's R580 dumb-buffer allocation](https://github.com/NVIDIA/open-gpu-kernel-modules/blob/580.178.04/kernel-open/nvidia-drm/nvidia-drm-gem-nvkms-memory.c#L325-L377)

Build in Linux with a Vulkan 1.1 loader, Vulkan and libdrm headers, C++17, and glslang.

```sh
glslangValidator -V --target-env vulkan1.1 read.comp -o read.spv
spirv-val --target-env vulkan1.1 read.spv
g++ -std=c++17 -pthread -O2 -Wall -Wextra -Wno-missing-field-initializers \
    $(pkg-config --cflags libdrm vulkan) probe.cpp -lvulkan -o gm107-vk-peer
./gm107-vk-peer --selftest
```

Use the addresses visible in the machine running the test. These sample shell variables are guest PCI addresses. The single-reader probes take the DRM producer address followed by the shader consumer address. Capture stdout, stderr, and exit status for each stage.

```sh
a=0000:01:00.0
b=0000:02:00.0
./gm107-vk-peer read.spv "$a" "$b" groups
./gm107-vk-peer read.spv "$b" "$a" groups
./gm107-vk-peer read.spv "$a" "$a" native
./gm107-vk-peer read.spv "$b" "$b" native
./gm107-vk-peer read.spv "$a" "$a" dmabuf
./gm107-vk-peer read.spv "$b" "$b" dmabuf
./gm107-vk-peer read.spv "$a" "$b" dmabuf
./gm107-vk-peer read.spv "$b" "$a" dmabuf
```

The `groups` invocation separately reports the Vulkan physical device groups and, for a common group, the permitted operations on each device-local multi-instance heap. In this mode zero means only that the query advertises generic source reads, and 77 means it did not. No shader runs in this mode.

The CPU self-test checks the pattern generator, matrix arithmetic and reference values for the bandwidth sweep. A zero exit from a native or single-reader DMA-BUF probe requires successful shader dispatch and all 128 checked words. Exit 77 identifies an absent capability. Exit 1 identifies an API, OS or data-verification failure. Native passes establish local shader viability. Shared-buffer passes with the same PCI address establish a local export/import control. Shared-buffer passes with distinct addresses establish a shader on one physical GPU consuming data from the other GPU's exported object.

Proving persistent owner VRAM residency and the physical transfer path additionally requires trustworthy driver-side evidence that the imported range remains the identified owner's allocation and that any bounce or migration path was excluded. API readback alone does not establish this. The single-reader data checks cover the small buffer and its declared access pattern. The sections below describe the separate matrix and bandwidth workloads.

## Two readers, one matrix allocation

The `matvec` mode creates a single DRM allocation on the named weight owner. Both M10s import duplicates of the same DMA-BUF file descriptor as separate read-only storage-buffer aliases. The program creates both logical devices under one Vulkan instance. Each reader uses its own queue, descriptor, output allocation and input vector. A host worker releases both queues to submit together and neither worker calls the fence wait until both submissions have returned. The owner allocation is seeded by the CPU once per round and held immutable until both shaders have finished. These conditions verify simultaneous submission for the same weights. They do not measure physical execution overlap or model throughput.

The optional input file holds two different signed 8×8 matrices in row-major order, each encoded as 64 little-endian 32-bit integers in [-127,127]. One Vulkan dispatch per reader and round evaluates the eight integer dot products. The host verifies every result against a separate implementation using 64-bit accumulators, and emits the actual signed vectors for checking against the independent model extraction. Omitting the file uses deterministic synthetic weights. The model-derived fixture consists of re-encoded matrix values, so this test does not exercise the model's native quantized inference kernels.

```sh
glslangValidator -V --target-env vulkan1.1 matvec.comp -o matvec.spv
spirv-val --target-env vulkan1.1 matvec.spv
./gm107-vk-peer matvec.spv "$a" "$b" matvec weights.bin
./gm107-vk-peer matvec.spv "$b" "$a" matvec weights.bin
```

A successful invocation checks two distinct vectors against both matrices for 32 output values. Each command above creates its own independent allocation and destroys it after both readers complete.

## Measured local and peer reads

The bandwidth mode keeps a single reader, shader, queue, inputs and dispatch geometry constant. It creates eight 1 MiB allocations on each owner (the reader or its neighbor), writes identical deterministic data into each set once, and imports both sets. Each GPU sweep reads 8,388,608 distinct input bytes with eight dispatches. A lane reads 16 input words, mixes each with a trial-dependent constant and emits one checksum in reader-local memory. Each sweep initializes the host readback to incorrect values, then checks all 131,072 GPU checksums against a separate CPU traversal. Separate reader-local outputs for each backing and changing constants across trials allow the program to detect stale results.

Each invocation performs one warmup on each backing followed by six paired trials. The first backing alternates each round. The GPU timestamps bracket the eight dispatches, including shader arithmetic and the 512 KiB of local checksum writes. The rate divides the 8 MiB of input by that interval using decimal GB/s. Host submit-to-fence timing includes transfer of the checksums to host memory. Setup and total wall time are also recorded. With no GPU timestamps the receipt sets `gpu_timestamps=0`, leaving the GPU fields at zero. The separate host rate remains available. Report these as effective read rates for this kernel and pair. The program does not measure a full layer, model tokens per second, or PCIe link saturation. Run under the guest thermal guard and collect both owner orders.

```sh
glslangValidator -V --target-env vulkan1.1 bandwidth.comp -o bandwidth.spv
spirv-val --target-env vulkan1.1 bandwidth.spv
./gm107-vk-peer bandwidth.spv "$a" "$b" bandwidth
./gm107-vk-peer bandwidth.spv "$b" "$a" bandwidth
```

## Shader stores into an owned peer allocation

`peer-write` tests one writer GPU against two placements, a local GEM allocation and GEM memory owned by its sibling. The guest invokes it again with the writer reversed. Each 4 KiB or 8 KiB message uses one 64 KiB backing allocation, and the 4 MiB working set uses four 1 MiB allocations. Every dispatch generates a different pattern from the index and a key. The exporter preloads a canary once. The key changes every sample and every object.

A shader-write to host-read memory barrier and a fence precede a CPU observation through the original GEM mapping. Every value is checked within a Linux DMA-BUF CPU read access interval, including one canary immediately after each small message. The CPU copies values for validation after the writer fence. Each measured store goes directly to its selected GPU backing. The test includes no writing of results from host to GPU. Timing separates the GPU store dispatch interval, submission to fence, and submission to full exporter-side verification (including CPU reads and checking). The latter two intervals use a monotonic host clock. All twelve combinations use one warm-up plus six ordered alternating samples per backing. These rates describe the test kernel.

Two Vulkan queues on different physical devices require matching external ownership operations if they access the same GPU-produced data. This guest records whether each device advertises `VK_EXT_queue_family_foreign`. Its observer is the CPU, so this trial covers the shader-store leg and omits an owner-side GPU consuming step. The probe only operates on its own exported objects. [Vulkan queue ownership](https://docs.vulkan.org/spec/latest/chapters/synchronization.html#synchronization-queue-transfers) · [DMA-BUF CPU synchronization](https://docs.kernel.org/driver-api/dma-buf.html#userspace-interface-notes)

```sh
glslangValidator -V --target-env vulkan1.1 peer-write.comp -o write.spv
spirv-val --target-env vulkan1.1 write.spv
./gm107-vk-peer write.spv "$a" "$b" peer-write
./gm107-vk-peer write.spv "$b" "$a" peer-write
```

### Captured Qwen3-Next-80B activations

`make-activation-fixture.cpp` extracts one token from each of eight recorded graph calls. It reads that token's 2,048 float32 input words, its top-routed expert ID and one dequantized row from the matching GGUF gate tensor. Build the extractor against the GGUF reader's ggml-base library and run `make-activation-fixture MODEL.gguf reference.bin activation.bin`. Keep the private fixture with the model. The probe accepts the fixed A80P version 1 format and exactly eight records.

Compile `activation-pull.comp` and `activation-consume.comp` with `glslangValidator --target-env vulkan1.1 -V`. Name the second SPIR-V module `activation-consume.spv` and place it beside the first. Run `gm107-vk-peer activation-pull.spv OWNER_BDF READER_BDF activation activation.bin` in both directions under the guest thermal guard.

Each invocation first uses an allocation owned by the reader, then an allocation owned by its sibling. The process writes the captured activation bits to the owner's DRM buffer once and unmaps the CPU view before Vulkan import. A reader GPU shader pulls those words into a reader-local storage buffer. A buffer barrier publishes them to a second shader, which evaluates all eight selected gate dots. A readback runs after both dispatches. The verifier checks the 16,384 input words, eight FP64 reference dots within a forward-error bound, and 16 guard words. Logs include original graph frame, token, layer, expert and gate row. Pair the remote receipt with the kernel's peer-video-memory mapping evidence and hardware topology. This is a captured-row replay. A live producer GPU, the production CUDA worker bridge, PCIe switch-port counters, complete experts and model decode throughput each require separate evidence.

Set `M10_ACTIVATION_TIMESTAMPS=1` for a queue-clock interval around the first 64 KiB pull shader of each local control and remote trial. Setup commands complete before the first sample. The expert dot dispatch and witness readback occur after the second sample. Receipts give both device ticks, valid bits, timestamp period, elapsed nanoseconds and decimal payload GB/s. One observation includes shader dispatch and reader-local VRAM writes. It is neither switch-port bandwidth nor a model throughput measurement.
