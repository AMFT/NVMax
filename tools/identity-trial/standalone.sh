# Guest command for the identity capture (MiniMax.md 4I, 2026-12-04).
# Identical to launch-report/standalone.sh except the sampler preload is
# /repo/identity-trial/identity-sample.so, which adds a bounded
# /dev/nvidiactl mapping enumeration (MAP/MAPW lines). Client invocation,
# timeout, strace filter, observer, binary, cubin and seed are unchanged.
# Guest command for the paired standalone flush/bus-master diagnostic (Claude, 2026-12-04, rev 2).
# Run inside the guest as: /bin/sh /repo/paired-flush-command.sh TAG
#
# The client invocation is the 148a29c short-timeout one, byte for byte
# (timeout 25, strace filter and flags, observer, NV_RS_TRACE_CUDA_CALLS,
# binary, cubin, seed), except that the identical stock sampler
# /repo/identity-trial/identity-sample.so is appended to LD_PRELOAD. It hooks
# only cu* entry points, reads BAR0 only at the six stock API boundaries and
# installs no signal handler, so nothing is read before cuInit. It does carry
# one constructor, added for the identity capture: that constructor prints this
# object's own loaded path and reads nothing but /proc/self/maps.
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

( echo "IDENTITY_TRIAL_STANDALONE tag=$tag"
  test "$(readlink -f /sys/bus/pci/devices/$GPU_BDF/driver)" = /sys/bus/pci/drivers/nvidia_rs || exit 3
  test "$GPU_BDF" = 0000:01:00.0 || exit 3  # sample.c hard-codes this device
  test -f /repo/identity-trial/identity-sample.so || exit 5
  /bin/sh /repo/bars-sysfs.sh "$GPU_BDF" > /repo/pci-check-sysfs-$tag.txt || exit 4
  snapshot before_client > "$config_log"
  NV_ARCH_INFO_LOG=/repo/pci-check-client-$tag.log timeout 25 /usr/bin/strace -ttt -T -f -yy -s 96 -e trace=openat,ioctl,mmap,munmap,close -o /repo/pci-check-cuda-$tag.trace -E NV_RS_TRACE_CUDA_CALLS=1 -E "LD_PRELOAD=/repo/gm107-context-call-observer.so /repo/identity-trial/identity-sample.so" /repo/target/hardware-hello/native-hello-words /repo/target/hardware-hello/native_hello.sm50.cubin "$GPU_BDF" 8675309 > /repo/pci-check-cuda-$tag.log 2>&1; rc=$?
  snapshot after_client >> "$config_log"
  /repo/corrected-gr/retirement > /repo/retired-$tag.log
  echo "PAIRED client rc=$rc uptime=$(cut -d' ' -f1 /proc/uptime)" >> "$config_log"
  cat /repo/pci-check-cuda-$tag.log
  cat "$config_log"
  # --- identity assertions (MiniMax.md 4I.0k) ------------------------------
  #
  # The sampler check is fatal: it reads a file, so it cannot be evicted. The
  # driver-marker check reads the guest ring buffer, which the previous run came
  # close to filling (2282 notes, roughly the default 256 KiB ring), so it is
  # recorded and reported here and decided on the host against the captured
  # serial log, which is complete. Pure shell pattern matching: no dependency on
  # any applet being present in the guest.
  banner=no
  while IFS= read -r line; do
    case "$line" in
      *"IDENTITY_SAMPLER path=/repo/identity-trial/identity-sample.so"*) banner=yes; break ;;
    esac
  done < /repo/pci-check-cuda-$tag.log
  if [ "$banner" != yes ]; then
    echo "IDENTITY_ASSERT FAIL sampler banner absent or names another object" >&2
    exit 6
  fi
  echo "IDENTITY_ASSERT ok sampler banner"
  if command -v dmesg >/dev/null 2>&1; then
    dmesg > /repo/identity-dmesg-$tag.txt 2>/dev/null || true
    marker=no
    while IFS= read -r line; do
      case "$line" in
        *"bringup note 4d570000 1d0e0001"*) marker=yes; break ;;
      esac
    done < /repo/identity-dmesg-$tag.txt
    echo "IDENTITY_ASSERT driver marker in guest ring: $marker"
  else
    echo "IDENTITY_ASSERT driver marker: dmesg unavailable, host check decides"
  fi
  exit "$rc" )
