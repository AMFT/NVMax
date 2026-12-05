from pathlib import Path
s=Path('base.py').read_text()
i=s.index('insmod "$STOCK_DIR/nvidia.ko"')
s=s[:i]+'''mkdir -p /sys/kernel/tracing
mount -t tracefs tracefs /sys/kernel/tracing || poweroff -f
echo 98304 > /sys/kernel/tracing/buffer_size_kb || poweroff -f
echo mmiotrace > /sys/kernel/tracing/current_tracer || poweroff -f
'''+s[i:]
Path('stock-diag-vfio.py').write_text(s)
s=Path('base.sh').read_text().replace('guest_limit=45','guest_limit=150')
a=s.index('python3 tools/vm/run_vfio_guest.py --driver stock'); b=s.index('\n',a)
s=s[:a]+'''python3 tools/vm/stock-diag-vfio.py --driver stock --bdf "$bdf" --sm-target sm_50 --timeout "$guest_limit" --report-tag "flush-stock-$tag" --pre-unbind-guard tools/vm/mm-arch-info-pre-unbind-guard.sh --cmd "/bin/sh /repo/stock-flush-command.sh $tag" > "flush-stock-$tag.out" 2>&1 || runner_rc=$?'''+s[b:]
Path('run.sh').write_text(s)
