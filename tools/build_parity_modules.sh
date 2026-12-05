#!/bin/sh
# Build the parity suite's own kernels as cubins.
#
# The suite's kernels are written as PTX and handed to the driver, which
# compiles them when the module is loaded. That cannot work on the T620: the
# stock driver returns CUDA_ERROR_INVALID_PTX for every target and
# libnvidia-ptxjitcompiler.so segfaults, and the replacement driver has no PTX
# compiler at all. The kernels are therefore compiled ahead of time with ptxas
# and loaded as cubins; CUDA_PARITY_MODULE_DIR points the suite at the
# directory this script writes.
#
# The PTX comes from the suite's own --emit-ptx mode, so the cubin and the PTX
# can never drift apart: the same source, retargeted to the same architecture.
#
# usage: tools/build_parity_modules.sh <sm_XX> [outdir] [ptxas]
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SM=${1:-sm_70}
SLUG=$(echo "$SM" | sed "s/sm_/sm/")
OUT=${2:-$ROOT/target/hardware-hello/modules-$SLUG}
PTXAS=${3:-${PTXAS:-ptxas}}
ARCH=${SM#sm_}

SUITE="$ROOT/target/vm-module/cuda-parity-arch"
if [ ! -x "$SUITE" ]; then
    echo "building the parity suite first"
    sh "$ROOT/tools/vm/build_guest_test.sh"
fi

mkdir -p "$OUT"
"$SUITE" --emit-ptx "$OUT" "$SM" >/dev/null

for m in shmem_atomic fp64_3d wmma_shfl global_and_tex; do
    if [ "$ARCH" -lt 70 ] && [ "$m" = "wmma_shfl" ]; then
        # The wmma instructions are Volta-only; ptxas rejects them below sm_70
        # and the suite already reports that check as skipped there.
        echo "skipping $m: the wmma instructions need sm_70 or higher"
        continue
    fi
    "$PTXAS" -arch="$SM" -o "$OUT/$m.cubin" "$OUT/$m.ptx"
    echo "built $OUT/$m.cubin"
done

echo "module cubins for $SM are in $OUT"
