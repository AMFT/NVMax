/* SPDX-License-Identifier: GPL-2.0 */
/* GM107 clock muxes and ratios are documented by Nouveau's gk104.c, selected
 * by the Linux nv117 device table. Read-only: no user-specified register,
 * divider, voltage, or clock-setting operation. Units are PLL kHz, not DDR rate. */
#ifndef NV_RS_GM107_CLOCK_SNAPSHOT_H
#define NV_RS_GM107_CLOCK_SNAPSHOT_H
#define NV_RS_GM107_CLOCK_MAP_BYTES (0x1373f4U + 4U)
struct nv_rs_clock_reader {
    void *context;
    unsigned int (*read32)(void *, unsigned int);
    unsigned int crystal_khz;
    bool error;
};
struct nv_rs_clock_snapshot {
    unsigned int crystal_khz, gpc_khz, memory_pll_khz;
};

static inline unsigned int nv_rs_clock_word(struct nv_rs_clock_reader *r, unsigned int offset)
{
    unsigned int word;
    if (r->error)
        return 0;
    word = r->read32(r->context, offset);
    if (word == ~0U || (word >> 16) == 0xbadfU) {
        r->error = true;
        return 0;
    }
    return word;
}
/* Scale the reference by the integer and optional signed fractional ratio.
 * The 16-bit bias wraps exactly as the Maxwell PLL fraction does. */
static inline unsigned int nv_rs_clock_pll(struct nv_rs_clock_reader *r,
                                         unsigned int pll, unsigned int ref, unsigned int divide)
{
    unsigned int control, coeff, n, m, p, fraction = 0;
    unsigned long long product;
    if (!ref) return 0;
    control = nv_rs_clock_word(r, pll);
    if (!(control & 1)) return 0;
    coeff = nv_rs_clock_word(r, pll + 4);
    n = (coeff >> 8) & 255; m = coeff & 255;
    p = (coeff >> 16) & 63;
    if (!p) p = 1;
    if (divide) p = divide;
    if (pll == 0x132000) p = (coeff & 0x10000000) ? 2 : 1;
    if (pll == 0x132020)
        fraction = ((nv_rs_clock_word(r, pll + 16) >> 16) + 4096) & 0xffff;
    if (r->error || !m || !n) return 0;
    product = (unsigned long long)ref * n + (((unsigned long long)fraction * ref) >> 13);
    product /= m*p;
    return product <= 8000000ULL ? (unsigned int)product : 0;
}
static inline unsigned int nv_rs_clock_source(struct nv_rs_clock_reader *r,
                                             unsigned int source_reg, unsigned int divider_reg)
{
    unsigned int source = nv_rs_clock_word(r, source_reg);
    unsigned int divider, base;
    if (r->error) return 0;
    switch (source & 3) {
    case 0: return (source & 0x30000) == 0x30000 ? 108000 : r->crystal_khz;
    case 2: return 100000;
    case 3:
        base = nv_rs_clock_pll(r,(source & 0x100) ? 0xe820 : 0xe800,r->crystal_khz,1);
        divider = nv_rs_clock_word(r,divider_reg);
        if (divider & 0x80000000U) base = base*2 / ((divider & 63) + 2);
        return r->error ? 0 : base;
    default: return 0;
    }
}
static inline unsigned int nv_rs_clock_gpc(struct nv_rs_clock_reader *r)
{
    unsigned int ref, value, divider;
    bool pll = nv_rs_clock_word(r,0x137100) & 1;
    if (pll) {
        ref = nv_rs_clock_source(r,0x137120,0x137140);
        value = nv_rs_clock_pll(r,0x137000,ref,0);
    } else {
        value = nv_rs_clock_source(r,0x137160,0x1371d0);
    }
    divider = nv_rs_clock_word(r,0x137250);
    if (divider & 0x80000000U) value = value*2 / (((divider >> (pll ? 8 : 0)) & 63) + 2);
    return r->error ? 0 : value;
}
static inline unsigned int nv_rs_clock_mem(struct nv_rs_clock_reader *r)
{
    unsigned int mux = nv_rs_clock_word(r,0x1373f4) & 15;
    unsigned int ref, low;
    if (mux != 1 && mux != 2) return 0;
    ref = nv_rs_clock_source(r,0x137320,0x137330);
    low = nv_rs_clock_pll(r,0x132020,ref,0);
    return mux == 1 ? low : nv_rs_clock_pll(r,0x132000,low,0);
}
static inline bool nv_rs_gm107_clock_snapshot(void *context, unsigned int (*read32)(void *,unsigned int),
                                             struct nv_rs_clock_snapshot *out)
{
    struct nv_rs_clock_reader r = {.context=context,.read32=read32};
    static const unsigned int crystals[] = {13500,14318,27000,25000};
    unsigned int strap = nv_rs_clock_word(&r,0x101000);
    if (r.error) return false;
    r.crystal_khz = crystals[((strap >> 21) & 2) | ((strap >> 6) & 1)];
    out->crystal_khz = r.crystal_khz;
    out->gpc_khz = nv_rs_clock_gpc(&r);
    r.error = false;
    out->memory_pll_khz = nv_rs_clock_mem(&r);
    /* Zero means the domain's selected source was unavailable or powered off. */
    return out->gpc_khz || out->memory_pll_khz;
}
#endif
