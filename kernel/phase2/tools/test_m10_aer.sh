#!/bin/sh
# Repeatable offline C verification for Phase 2 Tesla M10 card-wide AER,
# BAR5 quirk, .04 board validator, multi-BDF/bare-metal gating, and hwmon.
# Zero hardware access; runs cleanly on Linux (x86_64/arm64) and macOS.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

OUT="${NV_RS_AER_TEST_OUT:-$ROOT/target/m10-aer-test}"
mkdir -p "$OUT"

CC=${CC:-cc}
CFLAGS="-std=c11 -Wall -Wextra -Werror -Wno-unused-function -Wno-unused-parameter ${EXTRA_CFLAGS:-}"
INC="-I tests/pci-aer/include -I kernel-open/nvidia"

for src in pci_driver.c gpu_owner.c pci_adapter.c hwmon_adapter.c rmapi_node.c uvm_node.c; do
    # shellcheck disable=SC2086
    "$CC" $CFLAGS $INC -fsyntax-only "kernel-open/nvidia/$src"
done

# shellcheck disable=SC2086
"$CC" $CFLAGS $INC tests/pci-aer/m10_aer_tests.c -o "$OUT/m10_aer_tests"
"$OUT/m10_aer_tests"

# shellcheck disable=SC2086
"$CC" $CFLAGS $INC tests/pci-aer/rmapi_aer_tests.c -o "$OUT/rmapi_aer_tests"
"$OUT/rmapi_aer_tests"

# shellcheck disable=SC2086
"$CC" $CFLAGS $INC tests/pci-aer/owner_lifetime_tests.c -o "$OUT/owner_lifetime_tests"
"$OUT/owner_lifetime_tests"

# shellcheck disable=SC2086
"$CC" $CFLAGS $INC tests/pci-aer/p3_pex_lifecycle_tests.c -o "$OUT/p3_pex_lifecycle_tests"
"$OUT/p3_pex_lifecycle_tests"
