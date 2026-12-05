#!/usr/bin/env python3
"""Read GM107 ROM and performance tables in a disposable Nouveau guest, after VFIO handoff."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 't620-probe'))
from probe import KERNEL, QEMU, cpio_member, require, validate_devices

CHIPS = ['0000:44:00.0', '0000:4c:00.0']


def prepare(directory, paired_module=None):
    deps = subprocess.check_output(['/sbin/modprobe', '--show-depends', 'nouveau'], text=True)
    files = {'/bin/busybox': Path('/bin/busybox'), '/init': HERE / 'nouveau-init.sh'}
    loader = subprocess.check_output(['ldd', '/bin/busybox'], text=True)
    for lib in re.findall(r'(/[^\s()]+)', loader):
        files[lib] = Path(lib)
    if paired_module is not None:
        pinned = 'f87332ad6b666962918ec1eeccbc41e26e77d90324bc63943a1d21a2030c3dc5'
        require(hashlib.sha256(paired_module.read_bytes()).hexdigest() == pinned, 'unexpected GM107 clock module')
        files['/modules/nvidia_rs.ko'] = paired_module
        files['/etc/gm107-post.sh'] = HERE/'gm107-post.sh'
    order = []
    for line in deps.splitlines():
        if line.startswith('insmod '):
            mod = Path(line.split()[1]); require(mod.suffix == '.ko', f'expected uncompressed module at {mod}')
            name = '/modules/' + mod.name
            files[name] = mod
            order.append(name)
    require(order and order[-1] == '/modules/nouveau.ko', 'missing final nouveau module')
    raw = directory / 'image.cpio'
    with raw.open('wb') as out:
        dirs = {'bin', 'proc', 'sys', 'dev', 'etc', 'modules', 'tmp'}
        for name in files:
            dirs.update(str(p).lstrip('/') for p in Path(name).parents if str(p) != '/')
        for name in sorted(dirs):
            cpio_member(out, name, mode=stat.S_IFDIR | 0o755)
        cpio_member(out, 'dev/console', mode=stat.S_IFCHR | 0o600, device=(5, 1))
        for name, source in files.items():
            cpio_member(out, name.lstrip('/'), source.read_bytes(), 0o100755)
        cpio_member(out, 'etc/modules', ('\n'.join(order) + '\n').encode())
        cpio_member(out, 'TRAILER!!!', mode=0)
    (directory / 'initrd.gz').write_bytes(gzip.compress(raw.read_bytes(), compresslevel=1, mtime=0))
    raw.unlink()


def run(directory, physical, compare_post=False):
    selected = validate_devices(CHIPS if physical else [])
    image = directory / 'initrd.gz'
    require(os.geteuid() != 0 and os.uname().release == KERNEL, 'use the pinned T620 as its research user')
    out = Path(tempfile.mkdtemp(prefix='physical-' if physical else 'empty-', dir=directory))
    user = pwd.getpwuid(os.getuid()).pw_name
    cmd = [QEMU, '-machine', 'q35,accel=kvm,usb=off', '-nodefaults', '-no-user-config', '-cpu', 'host', '-smp', '1', '-m', '1G',
           '-display', 'none', '-serial', 'stdio', '-monitor', 'none', '-parallel', 'none', '-nic', 'none', '-no-reboot',
           '-kernel', '/boot/vmlinuz-' + KERNEL, '-initrd', str(image), '-append', 'console=ttyS0,115200 rdinit=/init panic=1 loglevel=3',
           '-sandbox', 'on,obsolete=deny,elevateprivileges=allow,spawn=deny,resourcecontrol=deny', '-device', 'virtio-serial-pci,id=fwbus,addr=8']
    for i in range(2):
        rom = out / f'board{i}.rom'; rom.touch(mode=0o600)
        cmd += ['-chardev', f'file,id=r{i},path={rom}', '-device', f'virtserialport,bus=fwbus.0,name=jnissi.rom{i},chardev=r{i}']
    for i, dev in enumerate(selected, 1):
        cmd += ['-device', f'pcie-root-port,id=rp{i},chassis={i},slot={i},addr={i+3:x}',
                '-device', f"vfio-pci,host={dev['bdf']},bus=rp{i},addr=0,rombar=0"]
    prefix = ['/usr/bin/sudo', '-n']
    if physical:
        cmd += ['-run-with', f'user={user},exit-with-parent=on']
        prefix += ['/usr/bin/timeout', '-k', '4', '80', '/usr/bin/prlimit', '--memlock=unlimited:unlimited', '--']
    else:
        cmd += ['-run-with', 'exit-with-parent=on']
        prefix += ['-u', user, '-g', 'kvm', '/usr/bin/timeout', '-k', '4', '35']
    with (out / 'console.log').open('wb') as console:
        rc = subprocess.run(prefix + ['/usr/bin/setpriv', '--no-new-privs', '--'] + cmd,
                            stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT).returncode
    log = (out / 'console.log').read_text(errors='replace')
    events = [s.split('|')[1:] for s in log.splitlines() if s.startswith('NREF|')]
    healthy = rc == 0 and events[-1:] == [['END', str(len(selected))]] and not re.search('Kernel panic|Oops:|BUG:|WARNING: CPU:', log)
    observations = []
    for i in range(2):
        data = (out / f'board{i}.rom').read_bytes()
        if not physical:
            healthy &= data == f'ROMCHECK{i}'.encode(); continue
        gpus = [e for e in events if len(e) == 4 and e[0] == 'GPU' and e[2] == f'0000:00:{i+4:02x}.0']
        healthy &= len(gpus) == 1
        if len(gpus) != 1:
            continue
        _, bdf, _, driver = gpus[0]
        signature = hashlib.sha256(data).hexdigest()
        offset = int.from_bytes(data[24:26], 'little')
        pcirom = data.startswith(b'\x55\xaa') and data[offset:offset + 4] == b'PCIR'
        valid = pcirom and ['ROM', bdf, str(len(data)), signature] in events
        observations.append(dict(host=CHIPS[i], guest=bdf, driver=driver, rom_bytes=len(data), rom_sha256=signature if valid else None,
                                 pstate=[e[2] for e in events if e[:2] == ['PSTATE', bdf]], validated_rom=valid))
    report = dict(transport_passed=bool(healthy), qemu_exit=rc, physical=physical, directory=str(out), observations=observations,
                  module_errors=[e for e in events if e[0] == 'MODULE_ERROR'], image_sha256=hashlib.sha256(image.read_bytes()).hexdigest())
    if compare_post:
        if physical:
            snapshots = [e[1:] for e in events if e[0]=='RUST_REG']
            bindings = [e[1:] for e in events if e[0]=='RUST_BIND']
            wanted = {(when, obs['guest'], attr) for when in ('before','after') for obs in observations
                      for attr in ('m10_chip_id','m10_vram_capacity','m10_clock_snapshot')}
            observed = {tuple(row[:3]) for row in snapshots}
            owners_ok = ({tuple(b) for b in bindings} == {(when,obs['guest'],'nvidia_rs') for obs in observations for when in ('before','after')})
            healthy &= bool(len(observations)==len(CHIPS) and owners_ok and wanted==observed and len(snapshots)==len(wanted))
            report.update(rust_bindings=bindings, rust_snapshots=snapshots)
        else:
            healthy &= ['RUST_EMPTY','before'] in events and ['RUST_EMPTY','after'] in events
        if any('FAILED' in e[0] for e in events):
            healthy=False
        report['transport_passed']=bool(healthy)
    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n'); print(json.dumps(report))
    return 0 if healthy else 1


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action', choices=['prepare', 'run']); ap.add_argument('directory', type=Path); ap.add_argument('--hardware', action='store_true')
    ap.add_argument('--paired-module',type=Path,help='include the identified Rust clock-reader module for before and after Nouveau snapshots')
    ap.add_argument('--compare-post',action='store_true',help='require both snapshots in the completed guest')
    args = ap.parse_args(); os.umask(0o077)
    if args.action == 'prepare':
        args.directory.mkdir(mode=0o700, exist_ok=True); prepare(args.directory, args.paired_module)
    else:
        raise SystemExit(run(args.directory.resolve(), args.hardware, args.compare_post))
