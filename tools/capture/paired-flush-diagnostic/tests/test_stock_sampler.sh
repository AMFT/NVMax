#!/bin/sh
# Offline checks of the identical stock sampler as the live candidate uses it.
# It builds stock-flush-comparison/sample.c unchanged, then checks that it
# exports exactly the four stock cu* hooks and nothing that runs at load.
# (Host-built here; the live .so is built on Linux by Codex: see README.)
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
src=$here/../stock-flush-comparison/sample.c
out=${TMPDIR:-/tmp}/stock-sampler-test.$$
mkdir -p "$out"
trap 'rm -rf "$out"' EXIT
pass=0
check() { if eval "$2"; then pass=$((pass + 1)); echo "ok   $1"; else echo "FAIL $1"; exit 1; fi; }

check "source digest is the stock run's" \
  "[ \"\$(shasum -a 256 '$src' | cut -d' ' -f1)\" = 6cf239c62dbffdfed7bc3f5da63feb9b107a8a443629a8252ae28d893131b4a1 ]"
check "builds unchanged" "cc -O2 -shared -fPIC -o '$out/s.so' '$src' -ldl 2>'$out/err' || cc -O2 -shared -fPIC -o '$out/s.so' '$src' 2>'$out/err'"
syms=$(nm -g "$out/s.so" | awk '$2=="T"{sub(/^_/,"",$3); print $3}' | sort | tr '\n' ' ')
check "exports exactly the four stock hooks ($syms)" \
  "[ '$syms' = 'cuCtxCreate_v2 cuCtxSynchronize cuLaunchKernel cuMemcpyDtoH_v2 ' ]"
check "no load-time initializer" \
  "! (otool -l '$out/s.so' 2>/dev/null | grep -q __mod_init_func) && ! (readelf -S '$out/s.so' 2>/dev/null | grep -q init_array)"
check "no signal handling" "! grep -Eq 'sigaction|signal\\(|setjmp' '$src'"
echo "$pass/5 passed"
