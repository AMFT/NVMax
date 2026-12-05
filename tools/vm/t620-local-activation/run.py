#!/usr/bin/env python3
"""Launch the pinned single-chip candidate control after the host has isolated its M10."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 't620-probe'))
from probe import KERNEL, QEMU, validate_devices


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--sha256',required=True)
    p.add_argument('--device',action='append',default=[])
    p.add_argument('--direction',choices=('forward','reverse'))
    args=p.parse_args()
    os.umask(0o077)
    if os.getuid()==0 or os.uname().release!=KERNEL or args.device not in ([],['0000:4c:00.0'],['0000:4c:00.0','0000:4d:00.0']):
        raise SystemExit('research user, matching kernel and zero GPUs or the selected physical M10 required')
    image=(args.directory/'local.gz').resolve(strict=True)
    manifest=json.loads(image.with_suffix('.json').read_text())
    checksum=hashlib.sha256(image.read_bytes()).hexdigest()
    if checksum!=manifest["sha256"] or checksum!=args.sha256:
        raise SystemExit('unverified guest image hash')
    pair=manifest.get("linear_pair",False)
    if args.device and (len(args.device)!=(2 if pair else 1) or bool(args.direction)!=pair):
        raise SystemExit("image, physical set and direction must match")
    records=validate_devices(args.device)
    run=Path(tempfile.mkdtemp(prefix='local-',dir=image.parent))
    user=pwd.getpwuid(os.getuid()).pw_name
    cmd=['/usr/bin/sudo','-n','/usr/bin/timeout','--kill-after=5s','150s',
         '/usr/bin/prlimit','--memlock=unlimited:unlimited','--','/usr/bin/setpriv','--no-new-privs','--',
         QEMU,'-name','r580-m10-control','-machine','q35,accel=kvm,usb=off','-cpu','host,host-phys-bits=off,phys-bits=39',
         '-m','4096M','-smp','2','-nodefaults','-no-user-config','-display','none','-serial','stdio',
         '-monitor','none','-parallel','none','-nic','none','-no-reboot','-kernel','/boot/vmlinuz-'+KERNEL,
         '-initrd',str(image),'-append','console=ttyS0 rootfstype=ramfs rdinit=/init panic=1 loglevel=4 m10count='+str(len(records))+(' linear_order='+args.direction if args.direction else ''),
         '-sandbox','on,obsolete=deny,elevateprivileges=allow,spawn=deny,resourcecontrol=deny']
    for index,bdf in enumerate(args.device,1):
        cmd+=['-device',f'pcie-root-port,id=rp{index},chassis={index},slot={index},addr={index+3:x}',
              '-device',f'vfio-pci,host={bdf},bus=rp{index},addr=0,rombar=0']
    cmd+=['-run-with','user='+user+',exit-with-parent=on']
    if validate_devices(args.device)!=records:
        raise SystemExit("device state changed during preflight")
    print('CONSOLE '+str(run/'console.log'),flush=True)
    start=time.monotonic()
    with (run/'console.log').open('wb') as console:
        code=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=console,stderr=subprocess.STDOUT).returncode
    log=(run/'console.log').read_text(errors='replace')
    terminal=('linear_pair_recorded' if pair else 'local_checks_recorded') if records else 'userspace_control_passed'
    ok=code==0 and 'NVR|END|'+terminal in log and 'NVR|FAIL|' not in log and 'NVR|PROVIDER|nvidia_rs|helper-only' in log
    ok=ok and not re.search(r'Kernel panic|Oops:|BUG:|WARNING: CPU:|NVRM: Xid|AER:.*(Uncorrected|Fatal)',log)
    if records and pair:
        expected=['0000:01:00.0','0000:02:00.0']
        if args.direction=='reverse': expected.reverse()
        direction='owner='+expected[0]+' reader='+expected[1]
        ok=ok and all('NVR|LOCAL_CASE|'+s+'|0' in log for s in ['donor-local','recipient-local','cpu-peer','gpu-peer'])
        ok=ok and all(any(line.startswith('PASS EGL_LINEAR_'+origin+'_PEER '+direction) and
                          'guard_words=24 exact_words=16384' in line for line in log.splitlines()) for origin in ['CPU','GPU'])
    if records and not pair:
        ok=ok and all(key in log for key in ('NVR|LOCAL_ID|0000:01:00.0|GPU-a88b69a2-31a9-0f98-ac83-3531befff761',
                       'NVR|LOCAL_CASE|receiver|0','PASS local_reuse trials=14','NVR|LOCAL_CASE|linear-read|0',
                       'PASS EGL_LINEAR_LOCAL','checked_bytes=65536','NVR|SENSOR|before','NVR|SENSOR|after'))
        ok=ok and (('PASS EGL_LINEAR_GPU_LOCAL' in log and 'NVR|LOCAL_PRODUCER|verified' in log)
                   or ('SKIP EGL_LINEAR_GPU_LOCAL' in log and 'NVR|LOCAL_PRODUCER|unavailable' in log))
    report=dict(completed=ok,returncode=code,image_sha256=checksum,host_devices=records,console=str(run/'console.log'),elapsed=round(time.monotonic()-start,2))
    (run/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))
    return 0 if ok else 1

if __name__=='__main__':
    raise SystemExit(main())
