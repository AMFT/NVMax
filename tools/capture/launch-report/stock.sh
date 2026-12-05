set -eu
tag=$1
dev=/sys/bus/pci/devices/$GPU_BDF
test "$GPU_COUNT" = 1
test "$GPU_BDF" = 0000:01:00.0
test "$(readlink -f "$dev/driver")" = /sys/bus/pci/drivers/nvidia
cat /proc/driver/nvidia/version
rc=0
NV_RS_TRACE_CUDA_CALLS=1 LD_PRELOAD=/repo/launch-report/queue-sample.so /repo/target/hardware-hello/native-hello-words /repo/target/hardware-hello/native_hello.sm50.cubin "$GPU_BDF" 8675309 > "/repo/report-stock-$tag.client" 2>&1 || rc=$?
cat "/repo/report-stock-$tag.client"
exit "$rc"
