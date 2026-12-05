# Guest command for the paired standalone flush/bus-master diagnostic (Claude, 2026-12-04, rev 2).
# Run inside the guest as: /bin/sh /repo/paired-flush-command.sh TAG
#
# The client invocation is the 148a29c short-timeout one, byte for byte
# (timeout 25, strace filter and flags, observer, NV_RS_TRACE_CUDA_CALLS,
# binary, cubin, seed), except that the identical stock sampler
# /repo/stock-flush-sample.so (built from stock-flush-comparison/sample.c) is
# appended to LD_PRELOAD. That sampler hooks only cu* entry points, reads BAR0
# only at the six stock API boundaries, installs no signal handler and has no
# constructor, so nothing is read before cuInit.
#
# Outside the client, only PCI config space is read (command register, via
# sysfs config, before and after the client). No BAR access here.
# Partial results are classified afterwards from the logs (summarize_paired.py).
tag=$1
dev=/sys/bus/pci/devices/$GPU_BDF
config_log=/repo/paired-config-$tag.txt

snapshot() {
  word=$(od -An -tx2 -j4 -N2 "$dev/config" 2>/dev/null | tr -d ' \n')
  printf 'PAIRED config phase=%s command=%s driver=%s uptime=%s\n' "$1" "${word:-unreadable}" \
    "$(basename "$(readlink -f "$dev/driver")")" "$(cut -d' ' -f1 /proc/uptime)"
}

( test "$(readlink -f /sys/bus/pci/devices/$GPU_BDF/driver)" = /sys/bus/pci/drivers/nvidia_rs || exit 3
  test "$GPU_BDF" = 0000:01:00.0 || exit 3  # sample.c hard-codes this device
  test -f /repo/stock-flush-sample.so || exit 5
  /bin/sh /repo/bars-sysfs.sh "$GPU_BDF" > /repo/pci-check-sysfs-$tag.txt || exit 4
  snapshot before_client > "$config_log"
  NV_ARCH_INFO_LOG=/repo/pci-check-client-$tag.log timeout 25 /usr/bin/strace -ttt -T -f -yy -s 96 -e trace=openat,ioctl,mmap,munmap,close -o /repo/pci-check-cuda-$tag.trace -E NV_RS_TRACE_CUDA_CALLS=1 -E "LD_PRELOAD=/repo/gm107-context-call-observer.so /repo/stock-flush-sample.so" /repo/target/hardware-hello/native-hello-words /repo/target/hardware-hello/native_hello.sm50.cubin "$GPU_BDF" 8675309 > /repo/pci-check-cuda-$tag.log 2>&1; rc=$?
  snapshot after_client >> "$config_log"
  echo "PAIRED client rc=$rc uptime=$(cut -d' ' -f1 /proc/uptime)" >> "$config_log"
  cat /repo/pci-check-cuda-$tag.log
  cat "$config_log"
  exit "$rc" )
