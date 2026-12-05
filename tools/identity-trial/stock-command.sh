set -eu
# Guest command for the stock half of the identity capture (MiniMax.md 4I).
#
# Same client, cubin, seed and device checks as stock-flush-command.sh, with two
# changes required by the identity check:
#   1. LD_PRELOAD is /repo/identity-trial/identity-sample.so, which adds a bounded
#      /dev/nvidiactl mapping enumeration (MAP/MAPW lines) to the existing
#      gr*/SEM/PB fields.
#   2. The FULL mmiotrace buffer is retained, not just the 0x100c10/0x2a04
#      writes. Reconstructing the stock instance block and runlist submits needs
#      the BAR3->BAR1 instance window and the runlist register writes, which the
#      two-address filter would discard.
tag=$1
dev=/sys/bus/pci/devices/$GPU_BDF
test "$GPU_COUNT" = 1
test "$GPU_BDF" = 0000:01:00.0
test "$(readlink -f "$dev/driver")" = /sys/bus/pci/drivers/nvidia
cat /proc/driver/nvidia/version
read start rest < "$dev/resource"
addr1=$(printf '0x%x' "$((start+0x100c10))")
addr2=$(printf '0x%x' "$((start+0x2a04))")
rc=0
NV_RS_TRACE_CUDA_CALLS=1 LD_PRELOAD=/repo/identity-trial/identity-sample.so /repo/target/hardware-hello/native-hello-words /repo/target/hardware-hello/native_hello.sm50.cubin "$GPU_BDF" 8675309 > "/repo/identity-stock-$tag.client" 2>&1 || rc=$?
echo 0 > /sys/kernel/tracing/tracing_on
# Full buffer, for instance/runlist reconstruction.
cat /sys/kernel/tracing/trace > "/repo/identity-stock-$tag.trace"
# The two-address subset the paired flush comparison still uses.
awk -v a="$addr1" -v b="$addr2" '/entries-in-buffer|STOCK_PHASE/ || ($1=="W" && ($5==a || $5==b))' /sys/kernel/tracing/trace > "/repo/identity-stock-$tag.writes"
echo nop > /sys/kernel/tracing/current_tracer
cat "/repo/identity-stock-$tag.client"
exit "$rc"
