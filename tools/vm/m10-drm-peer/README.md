# Owned-buffer peer memory experiment on GM107

The experimental nvidia_rs.ko directly performs the peer DMA mapping in helper-only mode. The companion R580 nvidia-drm.ko retains the NVKMS-owned allocation, and NVIDIA 580.178.04 supplies the shader runtime. The helper registers no competing PCI driver or user-facing memory interface. Native M10 compute in nvidia_rs remains unavailable. The first physical A/B trial compiled the same mapping algorithm into the DRM adapter; the subsequent dual-reader experiment loads the provider as a separate, required kernel module.

The adapter exports only an NVKMS-owned video-memory GEM buffer. The owner retains its mapping until GEM destruction. Its own physical BAR1 must contain the entire pinned object, the object may be at most 1 MiB, and both endpoints must be M10 PCI functions. Only the paired import call can attach this page-less resource. It uses Linux DMA mapping for the consuming device. A mapping error propagates to the caller. No user-specified address is accepted. The opt-in setting defaults off and requires a guest CPU.

The [DRMShare project](https://github.com/Cinderella-Man/drmshare/blob/35b8c7cb61ba67c1dda52166d513adcea14a6696/docs/volta-dmabuf.md#gtx-750-ti--rtx-3090-maxwell--ampere-no-v100) documented a GM107 copy-engine precedent using the same NVIDIA release. Its results apply to a GTX 750 Ti paired with an RTX 3090. The [M10DIS project](https://github.com/crgregersen/m10dis/blob/cb5e8b777b3230d0880b8f81fe3f4c99d74040bb/docs/TRANSPORT.md#L28-L35) reports one M10 writing results into another's VRAM. Its model keeps expert weights local.

To reproduce the T620 build in a new private directory with the exact installed R580 kernel source and running kernel headers:

```sh
repo=$(git rev-parse --show-toplevel)
# Build the fork in this checkout against the same kernel first.
make -C "$repo" modules
lab=$(mktemp -d)
cp -a /usr/src/nvidia-580.178.04 "$lab/driver"
cd "$lab/driver"
patch -p1 < "$repo/tools/vm/m10-drm-peer/580-adapter.patch"
cp "$repo/kernel-open/nvidia/gm107_peer_provider.h" "$repo/tools/vm/m10-drm-peer/nv-rs-m10-peer.inc" nvidia-drm/
make -j8 KBUILD_EXTRA_SYMBOLS="$repo/kernel-open/Module.symvers" NV_KERNEL_MODULES="nvidia nvidia-modeset nvidia-drm" KERNEL_UNAME="$(uname -r)" modules
modinfo -p nvidia-drm.ko
sha256sum nvidia-drm.ko
```

The [guest launcher](../t620-r580/README.md) compares the stock and modified adapters while preserving host driver ownership outside the physical window. The [compute test](../gm107-peer-vulkan/README.md) requires two different patterns to match on each consuming GPU. A successful import or an exporter log alone does not prove remote shader reads.
