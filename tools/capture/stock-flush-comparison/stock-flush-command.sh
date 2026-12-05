set -eu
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
NV_RS_TRACE_CUDA_CALLS=1 LD_PRELOAD=/repo/stock-flush-sample.so /repo/target/hardware-hello/native-hello-words /repo/target/hardware-hello/native_hello.sm50.cubin "$GPU_BDF" 8675309 > "/repo/flush-stock-$tag.client" 2>&1 || rc=$?
echo 0 > /sys/kernel/tracing/tracing_on
awk -v a="$addr1" -v b="$addr2" '/entries-in-buffer|STOCK_PHASE/ || ($1=="W" && ($5==a || $5==b))' /sys/kernel/tracing/trace > "/repo/flush-stock-$tag.writes"
echo nop > /sys/kernel/tracing/current_tracer
cat "/repo/flush-stock-$tag.client"
exit "$rc"
