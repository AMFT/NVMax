#!/usr/bin/env python3
"""Boot a RAM-only T620 guest, or probe one or more explicitly selected, already VFIO-bound M10s."""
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
import tempfile
import time

KERNEL = '7.0.14-26-pve'
HERE = Path(__file__).resolve().parent
PCI = Path('/sys/bus/pci/devices')
QEMU = '/usr/bin/qemu-system-x86_64'


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def cpio_member(out, name, data=b'', mode=0o100644, device=(0, 0)):
    # newc with root ownership, including /dev/console for the kernel's early init.
    name = name.encode() + b'\0'
    fields = (out.tell() + 1, mode, 0, 0, 1, 0, len(data), 0, 0, *device, len(name), 0)
    out.write(b'070701' + b''.join(f'{v:08x}'.encode() for v in fields) + name)
    out.write(b'\0' * (-out.tell() % 4))
    out.write(data)
    out.write(b'\0' * (-out.tell() % 4))


def bar_sizes(lines):
    sizes = {}
    for i, line in enumerate(lines):
        start, end, flags = (int(v,16) for v in line.split())
        if flags & 0x200:
            size = end - start + 1
            require(start and size > 0 and size & (size - 1) == 0, f'invalid memory BAR {i}')
            sizes[str(i)] = size
    require('0' in sizes and '1' in sizes, 'M10 BAR0/BAR1 not assigned')
    return sizes


def validate_devices(bdfs):
    require(len(set(bdfs)) == len(bdfs) <= 8, 'select distinct M10 functions, up to eight')
    records = []
    for bdf in bdfs:
        require(re.fullmatch(r'[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]', bdf), 'select full lower-case PCI BDFs')
        dev = PCI / bdf
        require((dev/'vendor').read_text().strip() == '0x10de' and
                (dev/'device').read_text().strip() == '0x13bd' and
                (dev/'class').read_text().strip() == '0x030000', 'only Tesla M10 VGA functions may be selected')
        require((dev/'driver').resolve(strict=True).name == 'vfio-pci', f'{bdf} is not VFIO-bound')
        group = (dev/'iommu_group').resolve(strict=True)
        require(sorted(p.name for p in (group/'devices').iterdir()) == [bdf], 'expected an isolated IOMMU group per M10 function')
        require(stat.S_ISCHR((Path('/dev/vfio')/group.name).stat().st_mode), 'VFIO group device missing')
        bars = bar_sizes((dev/'resource').read_text().splitlines()[:6])
        records.append({'bdf': bdf, 'iommu_group': int(group.name), 'bars': bars})
    return records


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(args, directory):
    bb = args.busybox.resolve(strict=True)
    require('statically linked' in subprocess.check_output(['/usr/bin/file','-b',bb],text=True), 'static Linux BusyBox required')
    bb_bytes = bb.read_bytes()
    raw = directory/'initrd.cpio'
    with raw.open('wb') as out:
        for d in ('bin', 'proc', 'sys', 'dev', 'etc'):
            cpio_member(out, d, mode=stat.S_IFDIR | 0o755)
        cpio_member(out, 'dev/console', mode=stat.S_IFCHR | 0o600, device=(5, 1))
        cpio_member(out, 'bin/busybox', bb_bytes, 0o100755)
        cpio_member(out, 'init', (HERE/'init').read_bytes(), 0o100755)
        cpio_member(out, 'etc/count', str(len(args.device)).encode())
        cpio_member(out, 'etc/chip', b'1' if args.chip_id else b'0')
        cpio_member(out, 'etc/capacity', b'1' if args.vram_capacity else b'0')
        module_hash = None
        if args.module:
            module = args.module.resolve(strict=True)
            require(module.is_file() and module.stat().st_size < 96*1024**2, 'unexpected module size')
            def field(key):
                return subprocess.check_output(['/sbin/modinfo','-F',key,module],text=True).strip()
            require(field('name') == 'nvidia_rs' and field('vermagic').split()[0] == KERNEL, 'module name or vermagic differs from pinned guest')
            fields = {entry.split(':',1)[0] for entry in field('parm').splitlines()}
            require({'m10_probe_only','m10_read_chip_id','runtime_engines','pci_target'} <= fields,
                    'module lacks required inventory-only guard or guarded chip ID support')
            require(not args.vram_capacity or 'm10_measure_vram' in fields,
                    'module lacks guarded capacity measurement')
            require(not field('depends'), 'probe accepts the self-contained module only')
            data = module.read_bytes()
            module_hash = sha(data)
            cpio_member(out, 'module.ko', data)
        cpio_member(out, 'TRAILER!!!', mode=0)
    image = directory/'initrd.gz'
    with gzip.open(image, 'wb', compresslevel=1) as out:
        out.write(raw.read_bytes())
    raw.unlink()
    return image, {'module_sha256':module_hash, 'busybox_sha256':sha(bb_bytes)}


def check_inventory(events, selected, chip, capacity=False):
    # Match via the explicit emulated root port. Physical and guest BDFs can differ.
    gpus = [r for r in events if r[0]=='GPU']
    require(len(gpus) == len(selected), 'unexpected guest M10 count')
    endpoints = []
    for idx, host in enumerate(selected,1):
        port = f'0000:00:{idx+3:02x}.0'
        match = [r for r in gpus if len(r)==5 and r[2:]==['0x13bd','0x030000',port]]
        require(len(match)==1, 'unknown guest-to-host PCI mapping')
        bdf = match[0][1]
        def rows(kind):
            return [r[2:] for r in events if len(r)>=2 and r[:2]==[kind,bdf]]
        def attributes(kind):
            found = rows(kind)
            require(len(found)==1 and len(found[0])==1, 'missing or duplicate '+kind)
            return dict(kv.split('=',1) for kv in found[0][0].split())
        bars = rows('BAR')
        require([r[0] for r in bars]==list('012345'), 'incomplete BAR inventory')
        sizes = bar_sizes([' '.join(r[1:]) for r in bars])
        require(sizes == host['bars'], 'host and guest BAR sizes differ')
        require(rows('BOUND') == [['nvidia_rs']] and rows('RELEASED') == [[]],
                'driver attachment or release unproven')
        marker = attributes('MARKER')
        require(marker.get('mode')=='inventory-only' and marker.get('vendor')=='10de' and
                marker.get('device')=='13bd' and int(marker['bar0_bytes'])==sizes['0'] and
                int(marker['bar1_bytes'])==sizes['1'] and int(marker['bar3_bytes'])==sizes.get('3',0),
                'invalid inventory-only driver marker')
        caps = attributes('CAPS')
        cap_fields = ['link_speed_code','link_width','max_link_speed_code','max_link_width','flr_cap','bar1_rebar_sizes']
        for key in cap_fields:
            require(int(caps[key],0)>=0, 'invalid PCIe capability field')
        result = dict(host_bdf=host['bdf'], guest_bdf=bdf, assigned_bytes=sizes, driver=marker, guest_pcie=caps)
        if chip:
            boot = attributes('CHIP')
            require(boot.get('model')=='GM107' and int(boot['chipset'],0)==0x117 and
                    0<int(boot['boot0'],0)<0xffffffff and 0<=int(boot['revision'],0)<=255, 'unverified GM107 chip ID')
            result['chip'] = boot
        else:
            require(not rows('CHIP'), 'unexpected chip read')
        if capacity:
            vram = {k:int(v, 0) for k,v in attributes('VRAM').items()}
            require(chip and 1 <= vram['active_fbps'] <= vram['fbps'] <= vram['fbpas'] <= 32 and
                    vram['fbpas'] % vram['fbps'] == 0 and 0 <= vram['disabled'] <= 0xffffffff,
                    'invalid partition geometry')
            mask = (1 << vram['fbpas']) - 1
            require(vram['active_fbpas'] == (mask & ~vram['disabled']).bit_count() and
                    0 < vram['active_fbps'] <= vram['active_fbpas'] and
                    0 < vram['common_mib'] <= vram['physical_mib'] and
                    vram['common_mib'] + vram['mixed_mib'] == vram['physical_mib'],
                    'inconsistent partition capacity')
            require(vram['physical_mib'] == 8192, 'capacity differs from stock M10 8192 MiB')
            result['vram_capacity'] = vram
        else:
            require(not rows('VRAM'), 'unexpected capacity read')
        endpoints.append(result)
    return endpoints


def launch(args):
    os.umask(0o077)
    require(os.geteuid() != 0, 'run under the unprivileged research user, not a root shell')
    require(os.uname().release == KERNEL, 'host kernel differs from pinned research kernel')
    require(not (args.vfio_smoke and args.device), '--vfio-smoke is an empty-device control')
    require(not args.device or args.module, 'a staged probe module is required with attached devices')
    user = pwd.getpwuid(os.getuid()).pw_name
    require(not args.chip_id or args.device, '--chip-id requires a selected M10 guest endpoint')
    require(not args.vram_capacity or args.chip_id, '--vram-capacity requires --chip-id')
    records = validate_devices(args.device)
    runs = HERE/'runs'
    runs.mkdir(mode=0o700, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='probe-', dir=runs))
    image, report = build(args, directory)
    cmd = [QEMU, '-name', 'nv-m10-research', '-machine', 'q35,accel=kvm,usb=off',
           '-nodefaults', '-no-user-config', '-cpu', 'host', '-smp', '1', '-m', '768M',
           '-display', 'none', '-serial', 'stdio', '-monitor', 'none', '-parallel', 'none',
           '-nic', 'none', '-no-reboot', '-kernel', '/boot/vmlinuz-'+KERNEL,
           '-initrd', str(image), '-append', 'console=ttyS0,115200 rdinit=/init panic=1 loglevel=3',
           '-sandbox', 'on,obsolete=deny,elevateprivileges=allow,spawn=deny,resourcecontrol=deny']
    # Explicit device assignment only. Never issue host driver, power or reset commands.
    for i, bdf in enumerate(args.device, 1):
        cmd += ['-device', f'pcie-root-port,id=rp{i},chassis={i},slot={i},addr={i+3:x}',
                '-device', f'vfio-pci,host={bdf},bus=rp{i},addr=0,rombar=0']
    if records or args.vfio_smoke:
        # VFIO group fds and the locked-memory limit are acquired before QEMU's configured UID drop.
        cmd += ['-run-with', 'user='+user+',exit-with-parent=on']
        cmd = ['/usr/bin/prlimit', '--memlock=unlimited:unlimited', '--',
               '/usr/bin/setpriv', '--no-new-privs', '--'] + cmd
        prefix = ['/usr/bin/sudo', '-n']
    else:
        cmd += ['-run-with', 'exit-with-parent=on']
        prefix = ['/usr/bin/sudo', '-n', '-u', user, '-g', 'kvm', '/usr/bin/setpriv', '--no-new-privs', '--']
    report.update(kernel=KERNEL, host_devices=records, console=str(directory/'console.log'))
    with (directory/'console.log').open('wb') as console:
        require(validate_devices(args.device) == records, 'selected host group or driver changed')
        start = time.monotonic()
        result = subprocess.run(prefix+['/usr/bin/timeout','--kill-after=5s','95s']+cmd,
                                stdin=subprocess.DEVNULL,stdout=console,stderr=subprocess.STDOUT)
        report['elapsed_seconds'] = round(time.monotonic()-start,2)
    log = (directory/'console.log').read_text(errors='replace')
    events = [l.rstrip('\r').split('|')[1:] for l in log.splitlines() if l.startswith('NVG1|')]
    require_end = 'probe_passed' if args.device else 'no_device_module_control' if args.module else 'boot_only'
    try:
        endpoints = check_inventory(events, records, args.chip_id, args.vram_capacity)
        verification = 'verified'
    except (ValueError, KeyError, IndexError) as exc:
        endpoints, verification = [], str(exc)
    passed = (result.returncode==0 and ['BOOT',KERNEL] in events and
              events[-1:] == [['END',require_end]] and verification == 'verified' and
              (not args.module or (['MODULE','loaded'] in events and ['MODULE','unloaded'] in events)) and
              not re.search(r'Kernel panic|Oops:|BUG:|WARNING: CPU:',log))
    report.update(endpoints=endpoints, inventory_verification=verification)
    report.update(exit=result.returncode, result=require_end if passed else 'failed', events=events)
    (directory/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))
    return 0 if passed else 1


if __name__ == '__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--device',action='append',default=[],metavar='HOST_BDF')
    ap.add_argument('--chip-id',action='store_true',help='opt in to the single driver-guarded GM107 ID read inside the guest')
    ap.add_argument('--vram-capacity',action='store_true',help='measure physical GM107 memory with the inventory-only driver')
    ap.add_argument('--vfio-smoke',action='store_true',help='exercise the VFIO QEMU privilege-drop launch without a physical device')
    ap.add_argument('--module',type=Path,help='trusted staged nvidia_rs.ko')
    ap.add_argument('--busybox',type=Path,default=HERE/'assets/busybox-root/usr/bin/busybox')
    try:
        raise SystemExit(launch(ap.parse_args()))
    except (ValueError,OSError,subprocess.CalledProcessError) as exc:
        print(json.dumps({'result':'setup_failed','error':str(exc)}))
        raise SystemExit(2)
