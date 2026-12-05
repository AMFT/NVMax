/* SPDX-License-Identifier: MIT */
#ifndef NV_RS_PEER_RESOURCE_H
#define NV_RS_PEER_RESOURCE_H
#include <linux/dma-mapping.h>
#include <linux/err.h>
#include <linux/scatterlist.h>
#include <linux/slab.h>

/* For importers explicitly supporting page-less PCI resources. The caller
 * verifies ownership, BAR bounds and pin lifetime before invoking this helper. */
static inline struct sg_table *
nv_rs_map_peer_resource(struct device *client, phys_addr_t address, size_t bytes,
                        enum dma_data_direction direction, unsigned long attrs)
{
    struct sg_table *segments;
    dma_addr_t dma;
    int err;

    if (!client || !bytes || bytes > UINT_MAX)
        return ERR_PTR(-EINVAL);
    segments = kzalloc(sizeof(*segments), GFP_KERNEL);
    if (!segments)
        return ERR_PTR(-ENOMEM);
    err = sg_alloc_table(segments, 1, GFP_KERNEL);
    if (err) {
        kfree(segments);
        return ERR_PTR(err);
    }
    dma = dma_map_resource(client, address, bytes, direction, attrs);
    if (dma_mapping_error(client, dma)) {
        sg_free_table(segments);
        kfree(segments);
        return ERR_PTR(-EIO);
    }
    sg_set_page(segments->sgl, NULL, bytes, 0);
    sg_dma_address(segments->sgl) = dma;
    sg_dma_len(segments->sgl) = bytes;
    return segments;
}

static inline void nv_rs_unmap_peer_resource(struct device *client, struct sg_table *segments,
                                             enum dma_data_direction direction,
                                             unsigned long attrs)
{
    dma_unmap_resource(client, sg_dma_address(segments->sgl),
                       sg_dma_len(segments->sgl), direction, attrs);
    sg_free_table(segments);
    kfree(segments);
}
#endif
