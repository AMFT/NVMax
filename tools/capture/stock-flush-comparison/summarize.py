"""Summarize the collected data without inferring queue identity across switches."""
import re,sys,json
from pathlib import Path
from collections import defaultdict
log=Path(sys.argv[1]).read_text()
samples=defaultdict(list)
for line in log.splitlines():
    if not line.startswith('STOCK phase='): continue
    print(line)
    for unit,start,idx,end in re.findall(r'unit(\d+)=(\w+)/(\w+)/(\w+)',line):
        status=int(start,16)
        if start==end and status & (1<<13):
            samples[(unit,status&0xfff)].append(int(idx,16))
for k,v in samples.items(): print('unit/channel',k,'GP_GET',v)
report=json.loads(Path(sys.argv[2]).read_text())
print({k:report.get(k) for k in ('insmod_ok','guest_run_rc','rmmod_ok','qemu_rc','timed_out','restored_to_nvidia')})
