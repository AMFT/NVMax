/* SPDX-License-Identifier: MIT */
#ifndef NV_RS_GM107_PEER_PROVIDER_H
#define NV_RS_GM107_PEER_PROVIDER_H
#include <linux/dma-direction.h>
#include <linux/types.h>

struct dma_buf_attachment;
struct device;
struct sg_table;

/* Kernel-internal contract: caller retains its NVKMS video-memory GEM and its
 * fixed BAR mapping until detach. The caller supplies the address returned for
 * that GEM object. No userspace address or PCI offset is accepted. */
struct sg_table *nv_rs_gm107_map_owned(struct device *owner,
                                       struct dma_buf_attachment *attachment,
                                       phys_addr_t pinned_address,
                                       enum dma_data_direction direction);
void nv_rs_gm107_unmap_owned(struct dma_buf_attachment *attachment,
                             struct sg_table *segments,
                             enum dma_data_direction direction);

bool nv_rs_gm107_peer_helper_mode(void);
int nv_rs_gm107_start_peer_helper(void);
#endif
