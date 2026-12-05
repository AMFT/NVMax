#!/usr/bin/env bash
set -euo pipefail
src=$(cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "${1:?supply a private build directory}"
cd -- "$1"
assembler=${PTXAS:-ptxas}
"$assembler" -arch=sm_50 "$src/smoke.ptx" -o smoke.cubin
ld -r -b binary -o smoke.o smoke.cubin
cc -O2 -Wall -Wextra -Werror "$src/gm107-cuda-smoke.c" smoke.o -Wl,-z,noexecstack -lcuda -o gm107-cuda-smoke
cc -O2 -Wall -Wextra -Werror "$src/gm107-appclocks.c" -lnvidia-ml -o gm107-appclocks
sha256sum gm107-cuda-smoke gm107-appclocks
