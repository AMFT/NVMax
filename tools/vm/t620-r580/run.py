#!/usr/bin/env python3
"""Run only a prebuilt R580 test image and two explicitly VFIO-bound M10 GPUs."""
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
    p.add_argument('--variant',choices=('stock','candidate'),required=True)
    p.add_argument('--device',action='append',default=[])
    args=p.parse_args()
    os.umask(0o077)
    if os.getuid()==0 or os.uname().release!=KERNEL or len(args.device) not in (0,2):
        raise SystemExit('research user, matching kernel and zero or two selected GPUs required')
    image=(args.directory/('r580-'+args.variant+'.gz')).resolve(strict=True)
    manifest=json.loads(image.with_suffix('.json').read_text())
    checksum=hashlib.sha256(image.read_bytes()).hexdigest()
    if checksum!=manifest["sha256"] or manifest["variant"]!=args.variant:
        raise SystemExit('unverified guest image hash')
    records=validate_devices(args.device)
    run=Path(tempfile.mkdtemp(prefix='r580-'+args.variant+'-',dir=image.parent))
    user=pwd.getpwuid(os.getuid()).pw_name
    cmd=['/usr/bin/sudo','-n','/usr/bin/timeout','--kill-after=5s','150s',
         '/usr/bin/prlimit','--memlock=unlimited:unlimited','--','/usr/bin/setpriv','--no-new-privs','--',
         QEMU,'-name','r580-m10-control','-machine','q35,accel=kvm,usb=off','-cpu','host,host-phys-bits=off,phys-bits=39',
         '-m','4096M','-smp','2','-nodefaults','-no-user-config','-display','none','-serial','stdio',
         '-monitor','none','-parallel','none','-nic','none','-no-reboot','-kernel','/boot/vmlinuz-'+KERNEL,
         '-initrd',str(image),'-append','console=ttyS0 rootfstype=ramfs rdinit=/init panic=1 loglevel=4 m10count='+str(len(records)),
         '-sandbox','on,obsolete=deny,elevateprivileges=allow,spawn=deny,resourcecontrol=deny']
    for index,bdf in enumerate(args.device,1):
        cmd+=['-device',f'pcie-root-port,id=rp{index},chassis={index},slot={index},addr={index+3:x}',
              '-device',f'vfio-pci,host={bdf},bus=rp{index},addr=0,rombar=0']
    cmd+=['-run-with','user='+user+',exit-with-parent=on']
    if validate_devices(args.device)!=records:
        raise SystemExit("device state changed during preflight")
    start=time.monotonic()
    with (run/'console.log').open('wb') as console:
        code=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=console,stderr=subprocess.STDOUT).returncode
    log=(run/'console.log').read_text(errors='replace')
    events=[line.strip().split('|')[1:] for line in log.splitlines() if line.startswith('NVR|')]
    cases={ev[1]:int(ev[2]) for ev in events if len(ev)==3 and ev[0]=='CASE'}
    required={'native-a','native-b','dmabuf-aa','dmabuf-bb','dmabuf-ab','dmabuf-ba'}
    terminal='cases_recorded' if records else 'userspace_control_passed'
    ok=(code==0 and ['VARIANT',args.variant] in events and ['ICD','loader-and-NVIDIA-entrypoints'] in events
        and (not records or (set(cases)==required and cases['native-a']==cases['native-b']==0))
        and events[-1:]==[['END',terminal]]
        and not re.search(r'Kernel panic|Oops:|BUG:|WARNING: CPU:',log))
    if 'nvidia_rs.ko' in manifest['modules']:
        ok = ok and ['PROVIDER','nvidia_rs','helper-only'] in events
        if records:
            ok = ok and ['HOLDER','nvidia_rs','nvidia_drm'] in events
    if records and 'matrix' in manifest:
        matrix_pairs = [(e[1],e[2]) for e in events if len(e)==4 and e[0]=='MATVEC' and e[3]=='0']
        expected = [('0000:01:00.0','0000:02:00.0'),('0000:02:00.0','0000:01:00.0')]
        ok = ok and matrix_pairs == expected
    if records and 'stream' in manifest:
        event={'bandwidth':'BANDWIDTH','peer-write':'PEERWRITE','activation':'ACTIVATION'}[manifest.get('stream_mode','bandwidth')]
        bandwidth = [(e[1],e[2]) for e in events if len(e)==4 and e[0]==event and e[3]=='0']
        if event in ('PEERWRITE','ACTIVATION'):
            ok=ok and all(cases.get(name)==0 for name in required)
        expected = [('0000:01:00.0','0000:02:00.0'),('0000:02:00.0','0000:01:00.0')]
        samples={(e[1],e[3]) for e in events if len(e)==5 and e[0]=='SENSOR'}
        ok = ok and bandwidth==expected and samples=={(p,b) for p in ('before','during','after') for b in expected[0]}
    if records and 'egl-activation' in manifest:
        egl = [tuple(e[1:4]) for e in events if len(e) == 5 and e[0] == 'EGL_ACTIVATION']
        first, second = expected[0]
        egl_cases = [(mode, src, dst) for mode in ('mailbox', 'export')
                     for src, dst in ((first, first), (first, second), (second, first))]
        ok = ok and egl == egl_cases
    if records and manifest.get('activation_timing'):
        lines = [line for line in log.splitlines() if line.startswith('activation_pull_clock ')]
        clocks = [dict(field.split('=', 1) for field in line.split()[1:]) for line in lines]
        first, second = expected[0]
        order = [(second, second), (first, second), (first, first), (second, first)]
        ok = ok and [(c['source'], c['reader']) for c in clocks] == order
        ok = ok and all(float(c['delta_ns']) > 0 and int(c['payload_bytes']) == 65536 and
                        int(c['consumer_excluded']) == 1 for c in clocks)
    report=dict(completed=bool(ok),driver='NVIDIA '+manifest['driver'],kernel=KERNEL,variant=args.variant,image_sha256=checksum,
                host_devices=records,events=events,case_status=cases,
                console=str(run/'console.log'),result_dir=str(run),returncode=code,
                elapsed_seconds=round(time.monotonic()-start,2))
    (run/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))
    return 0 if ok else 1


if __name__=='__main__':
    raise SystemExit(main())
