/* SPDX-License-Identifier: MIT */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include "../../../kernel-open/nvidia/gm107_peer_window.h"

int main(void)
{
    const uint64_t base = 0x200000000ULL, span = 256ULL << 20;
    assert(nv_rs_bar_contains(base, span, base, span));
    assert(nv_rs_bar_contains(base, span, base + span - 4096, 4096));
    assert(!nv_rs_bar_contains(base, span, base + span - 4095, 4096));
    assert(!nv_rs_bar_contains(base, span, base - 1, 1));
    assert(!nv_rs_bar_contains(base, span, base + span, 1));
    assert(!nv_rs_bar_contains(base, span, base, 0));
    assert(!nv_rs_bar_contains(base, span, base + 1, UINT64_MAX));
    assert(!nv_rs_bar_contains(0, span, 0, 4096));
    return 0;
}
