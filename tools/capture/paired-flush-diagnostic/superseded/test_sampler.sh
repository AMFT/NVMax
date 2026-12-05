#!/bin/sh
# Offline test of sample_guarded.c (and a compile check of the identical stock
# sample.c) with a fake sysfs device directory. Works on macOS and Linux.
# Exercises the constructor path (PAIRED_SAMPLE_START=1); the cu* hooks are the
# stock sampler's, unchanged. Usage: tests/test_sampler.sh
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
case "$(uname -s)" in Darwin) so=dylib; flags="-dynamiclib";; *) so=so; flags="-shared -fPIC";; esac
cc -O2 -Wall -Wextra -Werror $flags -o "$work/sampler.$so" "$here/sample_guarded.c" -ldl 2>/dev/null \
  || cc -O2 -Wall -Wextra -Werror $flags -o "$work/sampler.$so" "$here/sample_guarded.c"
cc -fsyntax-only -Wall "$here/../stock-flush-comparison/sample.c"
cat > "$work/load.c" <<'C'
#include <dlfcn.h>
#include <stdio.h>
int main(int c, char **v) { (void)c; void *h = dlopen(v[1], RTLD_NOW); if (!h) { fprintf(stderr, "dlopen %s\n", dlerror()); return 2; } return 0; }
C
cc -o "$work/load" "$work/load.c"
python3 - "$work" <<'PY'
import os, struct, subprocess, sys
work = sys.argv[1]
so = [f for f in os.listdir(work) if f.startswith("sampler.")][0]
def device(name, command, bar_bytes, words, driver="nvidia_rs", config=True):
    d = os.path.join(work, name); os.makedirs(d)
    if config:
        with open(os.path.join(d, "config"), "wb") as f: f.write(b"\0" * 4 + struct.pack("<H", command) + b"\0" * 58)
    with open(os.path.join(d, "resource0"), "wb") as f: f.truncate(bar_bytes)
    with open(os.path.join(d, "resource0"), "r+b") as f:
        for off, val in words.items():
            if off + 4 <= bar_bytes: f.seek(off); f.write(struct.pack("<I", val))
    os.symlink(f"/sys/bus/pci/drivers/{driver}", os.path.join(d, "driver"))
    return d
def run(d):
    env = dict(os.environ, PAIRED_SAMPLE_START="1", PAIRED_SAMPLE_DEVICE=d)
    r = subprocess.run([os.path.join(work, "load"), os.path.join(work, so)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, (r.returncode, r.stderr)
    return r.stderr.strip()
W = {0x100c10: 0x48800, 0x3080: 0x10053005, 0x3084: 0x00102010, 0x40014: 0x33, 0x42014: 0x58}
checks = []
out = run(device("full", 0x0507, 0x101000, W))
checks.append(("normal read, stock fields first",
  out.startswith("STOCK phase=process_start command_ok=1 command=0507 flush=00048800 unit0=10053005/00000033/10053005 unit1=00102010/00000058/00102010 t_us=")
  and out.endswith("bar=ok faults=0 driver=nvidia_rs"), out))
out = run(device("memoff", 0x0004, 0x101000, W))
checks.append(("memory decode off: no BAR access", "bar_unavailable" in out and "bar=skipped_mem_off" in out and "flush=" not in out, out))
out = run(device("noconfig", 0, 0x101000, W, config=False))
checks.append(("config unreadable: no BAR access", "command_ok=0" in out and "bar=skipped_command_unknown" in out, out))
out = run(device("short", 0x0507, 0x5000, W))
checks.append(("faulting reads are guarded and counted",
  "flush=fault" in out and "unit0=10053005/fault/10053005" in out and "unit1=00102010/fault/00102010" in out and "faults=3" in out, out))
out = run(device("busmaster_off", 0x0002, 0x101000, {**W, 0x100c10: 0}))
checks.append(("bus master clear and zero flush reported raw", "command=0002 flush=00000000" in out, out))
bad = 0
for name, ok, out in checks:
    print(("PASS " if ok else "FAIL ") + name)
    if not ok: print("   ", out); bad += 1
sys.exit(bad)
PY
