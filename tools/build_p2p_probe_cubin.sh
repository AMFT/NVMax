#!/bin/sh
# Build the peer-to-peer probe kernels as a cubin.
#
# The probe kernels live in tools/cuda_p2p_peer_probe.ptx. The T620's PTX JIT
# is broken: the stock driver returns CUDA_ERROR_INVALID_PTX for every target
# and libnvidia-ptxjitcompiler.so segfaults, so the kernels are compiled ahead
# of time with ptxas and handed to the driver as a cubin.
#
# The cubin must match the compute capability of the card under test exactly.
# A cubin for the wrong architecture does not load, and the failure looks like
# a driver bug rather than a build mistake. Use tools/cuda_sm_selector.py to
# pick the target:
#
#   python3 tools/cuda_sm_selector.py --bdf 0000:44:00.0   # -> sm_50 (M10)
#   python3 tools/cuda_sm_selector.py --bdf 0000:02:00.0   # -> sm_61 (P40)
#
# usage: tools/build_p2p_probe_cubin.sh <sm_XX> [outdir] [ptxas]
set -e

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SM=${1:-sm_50}
SLUG=$(echo "$SM" | sed "s/sm_/sm/")
OUT=${2:-$ROOT/target/hardware-hello/p2p-probe-$SLUG}
PTX=$ROOT/tools/cuda_p2p_peer_probe.ptx

# ptxas is often not on PATH. The T620 carries the toolkit at
# /usr/local/cuda-12.4, and the VFIO guest shares the host's /usr over 9p, so
# the toolkit is visible in the guest too. Without ptxas there is no cubin and
# the probe's kernel stage - the only stage that proves peer DMA - is skipped.
if [ -z "${3:-}" ] && [ -z "${PTXAS:-}" ]; then
    for candidate in ptxas \
        /usr/local/cuda/bin/ptxas \
        /usr/local/cuda-*/bin/ptxas \
        /opt/cuda/bin/ptxas \
        /opt/cuda-*/bin/ptxas; do
        if command -v "$candidate" >/dev/null 2>&1; then
            PTXAS="$candidate"
            break
        fi
    done
fi
PTXAS=${3:-${PTXAS:-ptxas}}

if [ ! -f "$PTX" ]; then
    echo "missing $PTX" >&2
    exit 2
fi

if ! command -v "$PTXAS" >/dev/null 2>&1; then
    echo "ptxas not found (looked on PATH and in the standard CUDA toolkit" >&2
    echo "directories). Set PTXAS or pass it as the third argument. Without it" >&2
    echo "the probe's kernel stage cannot run and the peer path is not proven." >&2
    exit 2
fi

mkdir -p "$OUT"
# CUDA 12.x warns that sm_50 is deprecated. The warning is expected and is
# not suppressed: it records that the toolkit in use is the last one that
# still supports Maxwell.
"$PTXAS" -arch="$SM" -o "$OUT/cuda_p2p_peer_probe.cubin" "$PTX"

echo "cubin for $SM: $OUT/cuda_p2p_peer_probe.cubin"
