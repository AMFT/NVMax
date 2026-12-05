/* SPDX-License-Identifier: MIT */
#ifndef NV_RS_GM107_PEER_WINDOW_H
#define NV_RS_GM107_PEER_WINDOW_H
/* Subtraction avoids wrapping address + length. A BAR is an aperture, not
 * proof of allocation ownership. The caller must retain a pinned object. */
static inline bool nv_rs_bar_contains(unsigned long long base,
                                      unsigned long long span,
                                      unsigned long long address,
                                      unsigned long long length)
{
    return base && length && address >= base && address - base < span &&
           length <= span - (address - base);
}
#endif
