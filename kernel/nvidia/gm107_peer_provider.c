// SPDX-License-Identifier: MIT
#include <asm/cpufeature.h>
#include <linux/dma-buf.h>
#include <linux/module.h>
#include <linux/pci.h>
#include "gm107_peer_provider.h"
#include "gm107_peer_window.h"
#include "peer_resource.h"

static bool m10_peer_helper_only;
module_param(m10_peer_helper_only, bool, 0400);
MODULE_PARM_DESC(m10_peer_helper_only, "Guest-only M10 peer mapping provider without a PCI or userspace driver");

bool nv_rs_gm107_peer_helper_mode(void)
{
    return m10_peer_helper_only;
}

int nv_rs_gm107_start_peer_helper(void)
{
    if (!boot_cpu_has(X86_FEATURE_HYPERVISOR))
        return -EOPNOTSUPP;
    pr_info("nv_rs peer provider: ready in guest\n");
    return 0;
}

static bool nv_rs_bound_m10(struct device *dev)
{
    struct pci_dev *gpu;
    if (!dev || !dev_is_pci(dev) || !dev->driver || strcmp(dev->driver->name, "nvidia"))
        return false;
    gpu = to_pci_dev(dev);
    return gpu->vendor == PCI_VENDOR_ID_NVIDIA && gpu->device == 0x13bd &&
           !pci_dev_is_disconnected(gpu);
}

struct sg_table *nv_rs_gm107_map_owned(struct device *owner,
                                       struct dma_buf_attachment *attachment,
                                       phys_addr_t pinned_address,
                                       enum dma_data_direction direction)
{
    struct sg_table *segments;
    struct pci_dev *gpu;
    struct device *client;
    size_t bytes;

    if (!m10_peer_helper_only || !attachment || !attachment->dmabuf)
        return ERR_PTR(-EOPNOTSUPP);
    bytes = attachment->dmabuf->size;
    client = attachment->dev;
    if (!nv_rs_bound_m10(owner) || !nv_rs_bound_m10(client) || owner == client)
        return ERR_PTR(-EXDEV);
    if (!bytes || bytes > SZ_1M || !PAGE_ALIGNED(bytes) || !PAGE_ALIGNED(pinned_address))
        return ERR_PTR(-EINVAL);
    gpu = to_pci_dev(owner);
    if (!(pci_resource_flags(gpu, 1) & IORESOURCE_MEM) ||
        !nv_rs_bar_contains(pci_resource_start(gpu, 1), pci_resource_len(gpu, 1),
                            pinned_address, bytes))
        return ERR_PTR(-ERANGE);
    segments = nv_rs_map_peer_resource(client, pinned_address, bytes, direction, 0);
    if (!IS_ERR(segments))
        dev_info_ratelimited(owner, "nv_rs peer provider: owned VRAM mapped for %s bytes=%zu\n",
                             dev_name(client), bytes);
    return segments;
}
EXPORT_SYMBOL(nv_rs_gm107_map_owned);

void nv_rs_gm107_unmap_owned(struct dma_buf_attachment *attachment,
                             struct sg_table *segments,
                             enum dma_data_direction direction)
{
    nv_rs_unmap_peer_resource(attachment->dev, segments, direction, 0);
}
EXPORT_SYMBOL(nv_rs_gm107_unmap_owned);
