/* SPDX-License-Identifier: MIT
 * Guest-only Linux 7/R580 adapter. Export a pinned, owned NVKMS video-memory
 * GEM object. Never accept an address from userspace. Keep the GEM reservation
 * and lifetime on the dma-buf through its last attachment.
 */
#include <asm/cpufeature.h>
#include <linux/dma-buf.h>
#include <linux/dma-mapping.h>
#include <linux/pci.h>
#include <linux/scatterlist.h>
#include "gm107_peer_provider.h"

static bool m10_peer_dmabuf;
module_param(m10_peer_dmabuf, bool, 0400);
MODULE_PARM_DESC(m10_peer_dmabuf, "Guest-only GM107 owned video-memory peer test");

static bool nv_rs_m10_endpoint(struct device *dev)
{
    struct pci_dev *gpu;
    if (!dev || !dev_is_pci(dev))
        return false;
    gpu = to_pci_dev(dev);
    return gpu->vendor == PCI_VENDOR_ID_NVIDIA && gpu->device == 0x13bd &&
           !pci_dev_is_disconnected(gpu);
}

static struct sg_table *nv_rs_map_m10_object(struct dma_buf_attachment *attachment,
                                            enum dma_data_direction direction)
{
    struct drm_gem_object *gem = attachment->dmabuf->priv;
    struct nv_drm_gem_nvkms_memory *object = to_nv_nvkms_memory(to_nv_gem_object(gem));
    struct device *owner = gem->dev->dev, *client = attachment->dev;
    struct sg_table *segments;
    phys_addr_t address;
    int error;

    if (!nv_rs_m10_endpoint(owner) || !nv_rs_m10_endpoint(client) || owner == client)
        return ERR_PTR(-EXDEV);
    if (gem->size == 0 || gem->size > SZ_1M || !PAGE_ALIGNED(gem->size) ||
        !nvKms->isVidmem(object->base.pMemory))
        return ERR_PTR(-EINVAL);
    error = __nv_drm_gem_nvkms_map(object);
    if (error || !object->physically_mapped)
        return ERR_PTR(error ? error : -ENXIO);
    address = (uintptr_t)object->pPhysicalAddress;
    segments = nv_rs_gm107_map_owned(owner, attachment, address, direction);
    if (IS_ERR(segments))
        return segments;
    dev_info_ratelimited(owner, "nv_rs peer: owned VRAM mapped for %s bytes=%zu\n",
                         dev_name(client), gem->size);
    return segments;
}

static void nv_rs_unmap_m10_object(struct dma_buf_attachment *attachment,
                                   struct sg_table *segments,
                                   enum dma_data_direction direction)
{
    nv_rs_gm107_unmap_owned(attachment, segments, direction);
}

/* The R580 generic PRIME helper does not set allow_peer2peer. Authorize
 * only an attachment synchronously made by our paired importer. This importer
 * handles page-less SG tables and pins the object through GEM destruction. */
struct nv_rs_import_request {
    struct list_head entry;
    struct task_struct *task;
    struct dma_buf *buf;
    struct device *client;
};
static LIST_HEAD(nv_rs_imports);
static DEFINE_SPINLOCK(nv_rs_import_lock);

static int nv_rs_m10_attach(struct dma_buf *buf, struct dma_buf_attachment *attach)
{
    struct nv_rs_import_request *request;
    bool known = false;
    spin_lock(&nv_rs_import_lock);
    list_for_each_entry(request, &nv_rs_imports, entry) {
        if (request->task == current && request->buf == buf && request->client == attach->dev) {
            known = true;
            break;
        }
    }
    spin_unlock(&nv_rs_import_lock);
    return known ? drm_gem_map_attach(buf, attach) : -EOPNOTSUPP;
}

struct drm_gem_object *nv_rs_import_m10_object(struct drm_device *dev, struct dma_buf *buf)
{
    struct nv_rs_import_request request = { .task = current, .buf = buf, .client = dev->dev };
    struct drm_gem_object *obj;
    if (!nv_rs_m10_endpoint(dev->dev))
        return ERR_PTR(-EXDEV);
    spin_lock(&nv_rs_import_lock);
    list_add(&request.entry, &nv_rs_imports);
    spin_unlock(&nv_rs_import_lock);
    obj = drm_gem_prime_import(dev, buf);
    spin_lock(&nv_rs_import_lock);
    list_del(&request.entry);
    spin_unlock(&nv_rs_import_lock);
    return obj;
}

static const struct dma_buf_ops nv_rs_m10_ops = {
    .attach = nv_rs_m10_attach, .detach = drm_gem_map_detach,
    .map_dma_buf = nv_rs_map_m10_object, .unmap_dma_buf = nv_rs_unmap_m10_object,
    .release = drm_gem_dmabuf_release,
};

bool nv_rs_m10_owns_export(const struct dma_buf *buf)
{
    return buf->ops == &nv_rs_m10_ops;
}

struct dma_buf *nv_rs_m10_prime_export(struct drm_gem_object *gem, int flags)
{
    struct nv_drm_gem_object *object = to_nv_gem_object(gem);
    DEFINE_DMA_BUF_EXPORT_INFO(info);

    if (!m10_peer_dmabuf || !boot_cpu_has(X86_FEATURE_HYPERVISOR) ||
        !nv_rs_m10_endpoint(gem->dev->dev) || object->ops != &nv_gem_nvkms_memory_ops ||
        !object->pMemory || !nvKms->isVidmem(object->pMemory))
        return drm_gem_prime_export(gem, flags);
    if (gem->size == 0 || gem->size > SZ_1M)
        return ERR_PTR(-E2BIG);
    info.ops = &nv_rs_m10_ops;
    info.size = gem->size;
    info.priv = gem;
    info.flags = flags;
    info.resv = gem->resv;
    dev_info_ratelimited(gem->dev->dev, "nv_rs peer: exporting owned VRAM bytes=%zu\n",
                         gem->size);
    return drm_gem_dmabuf_export(gem->dev, &info);
}
