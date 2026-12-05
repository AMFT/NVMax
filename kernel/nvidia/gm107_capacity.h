/* SPDX-License-Identifier: GPL-2.0 */
#ifndef NV_RS_GM107_CAPACITY_H
#define NV_RS_GM107_CAPACITY_H

/* Read-only GM107 inventory. Register meanings and partition grouping follow
 * Nouveau ramgm107.c, ramgf108.c and ramgf100.c in Linux v6.17. Expose only
 * physical counts. A physical capacity does not grant an allocation. */
/* The sole supported PCI device 10de:13bd is an M10 with 8 GiB per
 * function. This SKU ceiling rejects impossible register data before it
 * can be reported. The algorithm still measures the actual MiB. */
#define NV_RS_M10_MAX_PHYSICAL_MIB 8192U
#define NV_RS_GM107_FBP_COUNT     0x022438U
#define NV_RS_GM107_FBPA_COUNT    0x02243cU
#define NV_RS_GM107_FBPA_DISABLED 0x021c14U
#define NV_RS_GM107_FBPA_MIB(i)   (0x11020cU + 0x1000U * (i))
#define NV_RS_GM107_MAX_FBPAS     32U  /* width of the hardware disable mask */
#define NV_RS_GM107_CAP_MAP_BYTES (NV_RS_GM107_FBPA_MIB(NV_RS_GM107_MAX_FBPAS - 1) + 4)

struct nv_rs_gm107_capacity {
    unsigned int fbps, fbpas, disabled, active_fbps, active_fbpas;
    unsigned long long physical_mib, common_mib;
};

static inline bool nv_rs_gm107_capacity(
    void *context, unsigned int (*read32)(void *, unsigned int),
    struct nv_rs_gm107_capacity *out)
{
    struct nv_rs_gm107_capacity found = {0};
    unsigned int fbp, bank, per_fbp;
    unsigned long long smallest_fbp_mib = ~0ULL;

    found.fbps = read32(context, NV_RS_GM107_FBP_COUNT);
    found.fbpas = read32(context, NV_RS_GM107_FBPA_COUNT);
    if (!found.fbps || found.fbpas > NV_RS_GM107_MAX_FBPAS ||
        found.fbpas < found.fbps || found.fbpas % found.fbps)
        return false;
    per_fbp = found.fbpas / found.fbps;
    found.disabled = read32(context, NV_RS_GM107_FBPA_DISABLED);
    for (fbp = 0; fbp < found.fbps; ++fbp) {
        unsigned long long fbp_mib = 0;
        for (bank = fbp * per_fbp; bank < (fbp + 1) * per_fbp; ++bank) {
            unsigned int mib;
            if (found.disabled & (1U << bank))
                continue;
            mib = read32(context, NV_RS_GM107_FBPA_MIB(bank));
            if (!mib || mib > NV_RS_M10_MAX_PHYSICAL_MIB ||
                found.physical_mib + fbp_mib + mib > NV_RS_M10_MAX_PHYSICAL_MIB)
                return false;
            found.active_fbpas++;
            fbp_mib += mib;
        }
        if (fbp_mib) {
            found.active_fbps++;
            found.physical_mib += fbp_mib;
            if (fbp_mib < smallest_fbp_mib)
                smallest_fbp_mib = fbp_mib;
        }
    }
    if (!found.active_fbps)
        return false;
    found.common_mib = smallest_fbp_mib * found.active_fbps;
    *out = found;
    return true;
}
#endif
