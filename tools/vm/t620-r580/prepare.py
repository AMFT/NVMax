#!/usr/bin/env python3
"""Build a private disposable image from the exact installed NVIDIA R580 modules."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile

HERE=Path(__file__).resolve().parent
KERNEL='7.0.14-26-pve'
VERSION='580.178.04'
LIBS=('libGLX_nvidia','libnvidia-glcore','libnvidia-glsi','libnvidia-tls',
      'libnvidia-glvkspirv','libnvidia-gpucomp','libnvidia-allocator',
      'libnvidia-present','libnvidia-cfg','libnvidia-ml','libnvidia-rtcore',
      'libnvidia-eglcore','libEGL_nvidia','libEGL','libnvidia-sandboxutils')


def output(*args,**kwargs):
    return subprocess.check_output(args,text=True,**kwargs)


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def dependencies(binary, lib, lookup):
    lines=output('ldd',binary,env=dict(os.environ,LD_LIBRARY_PATH=str(lookup)))
    if 'not found' in lines:
        raise ValueError(f'missing dependencies for {binary}: {lines}')
    for line in lines.splitlines():
        match=re.search(r'=> (/\S+)',line)
        if match:
            source=Path(match.group(1))
            target=lib/source.name
            if not target.exists(): shutil.copy(source,target)


def build(a):
    if os.uname().release!=KERNEL or os.getuid()==0: raise ValueError('expected research account and pinned kernel')
    os.umask(0o077)
    output_dir=a.directory.resolve()
    output_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    image=output_dir/('r580-'+a.variant+'.gz')
    if bool(a.matrix)!=bool(a.matrix_shader):
        raise ValueError('matrix executable and shader must be paired')
    if a.weights and (not a.matrix or a.weights.stat().st_size!=512):
        raise ValueError('model fixture must be two 8x8 int32 matrices')
    if bool(a.stream)!=bool(a.stream_shader):
        raise ValueError('stream executable and shader must be paired')
    if a.stream_mode!='bandwidth' and not a.stream:
        raise ValueError('selected stream mode requires stream assets')
    if a.stream_mode == 'activation':
        if not a.activation_fixture or not a.consume_shader:
            raise ValueError('activation mode requires a fixture and consumer shader')
        # Eight captured records with a 2,048-wide activation and expert weight row each.
        if a.activation_fixture.stat().st_size != 131248:
            raise ValueError('unexpected activation fixture size')
        with a.activation_fixture.open('rb') as fixture:
            if fixture.read(16) != struct.pack('<4sIII', b'A80P', 1, 2048, 8):
                raise ValueError('unexpected activation fixture header')
    elif a.activation_fixture or a.consume_shader:
        raise ValueError('activation assets require activation mode')
    if a.egl_activation and a.stream_mode != 'activation':
        raise ValueError('EGL activation check requires activation mode')
    if a.activation_timing and a.stream_mode != 'activation':
        raise ValueError('activation timestamps require activation mode')
    if a.stream and not a.peer_module:
        raise ValueError('streaming test requires the experimental peer provider')
    if (a.matrix or a.stream) and image.exists():
        raise ValueError('use a fresh image directory for matrix runs')
    manifest=dict(variant=a.variant,kernel=KERNEL,driver=VERSION,modules={},libraries={})
    if a.variant=='candidate' and not a.candidate_module: raise ValueError('candidate module required')
    if a.variant=='stock' and a.candidate_module: raise ValueError('stock variant requires installed modules')
    if a.peer_module and (a.variant!='candidate' or not (a.matrix or a.stream)):
        raise ValueError('separate peer module requires candidate matrix mode')
    with tempfile.TemporaryDirectory(dir=output_dir) as temp:
        dest=Path(temp)
        for name in ('dev','proc','sys','tmp','bin','modules','etc','lib64','lib/x86_64-linux-gnu'):
            (dest/name).mkdir(parents=True,exist_ok=True)
        lib=dest/'lib/x86_64-linux-gnu'
        if 'statically linked' not in output('file','-b',a.busybox): raise ValueError('static BusyBox required')
        shutil.copy(a.busybox,dest/'bin/busybox')
        shutil.copy(HERE/'init',dest/'init')
        output('cc','-Wall','-Wextra','-Werror','-O2',HERE/'helper.c','-ldl','-o',dest/'helper')
        shutil.copy('/usr/bin/strace',dest/'strace')
        shutil.copy(a.tester,dest/'tester')
        shutil.copy(a.shader,dest/'read.spv')
        for f in ('tester','read.spv','helper','init'):
            manifest[f]=digest(dest/f)
        if a.matrix:
            for source,name in [(a.matrix,'matrix'),(a.matrix_shader,'matvec.spv')]:
                shutil.copy(source,dest/name)
                manifest[name]=digest(dest/name)
        if a.stream:
            manifest['stream_mode']=a.stream_mode
            (dest/'etc/stream-mode').write_text(a.stream_mode+'\n')
            for source,name in [(a.stream,'stream'),(a.stream_shader,'stream.spv')]:
                shutil.copy(source,dest/name)
                manifest[name]=digest(dest/name)
            output('cc','-Wall','-Wextra','-Werror','-O2',HERE/'thermguard.c','-ldl','-o',dest/'thermguard')
            manifest['thermguard']=digest(dest/'thermguard')
        if a.stream_mode == 'activation':
            for source, name in [(a.activation_fixture, 'activation.bin'), (a.consume_shader, 'activation-consume.spv')]:
                shutil.copy(source, dest/name)
                manifest[name] = digest(dest/name)
            if a.activation_timing:
                (dest/'etc/activation-timing').write_text('1\n')
                manifest['activation_timing'] = True
            if a.egl_activation:
                shutil.copy(a.egl_activation, dest/'egl-activation')
                manifest['egl-activation'] = digest(dest/'egl-activation')
        if a.weights:
            shutil.copy(a.weights,dest/'weights.bin')
            manifest['weights.bin']=digest(dest/'weights.bin')
        (dest/'etc/variant').write_text(a.variant+'\n')
        vendor=a.vendor.resolve(strict=True)
        shutil.copy(vendor/'nvidia_icd.json',dest/'etc/nvidia_icd.json')
        manifests=dest/'usr/share/glvnd/egl_vendor.d'
        manifests.mkdir(parents=True)
        shutil.copy(vendor/'10_nvidia.json',manifests/'10_nvidia.json')
        libraries = LIBS + (('libGLESv2_nvidia',) if a.egl_activation else ())
        for name in libraries:
            binary=vendor/(name+'.so.'+VERSION)
            manifest['libraries'][binary.name]=digest(binary)
            shutil.copy(binary,lib/binary.name)
            soname=re.search(r'\(SONAME\).*?\[([^\]]+)\]',output('readelf','-d',binary))
            if soname and soname[1]!=binary.name:
                (lib/soname[1]).symlink_to(binary.name)
        # R580 dlopens GLdispatch before returning its vkCreateInstance pointer.
        # The others are runtime dependencies observed in a successful GM107 dispatch.
        runtime=[vendor/'libGLdispatch.so.0']+[Path('/lib/x86_64-linux-gnu')/name for name in
                 ('libdrm.so.2','libdbus-1.so.3','libsystemd.so.0','libcap.so.2','libX11-xcb.so.1')]
        for binary in runtime:
            shutil.copy(binary,lib/binary.name)
            manifest['libraries'][binary.name]=digest(binary)
        for binary in runtime+[dest/'strace']+[vendor/(n+'.so.'+VERSION) for n in LIBS]+[lib/'libGLX_nvidia.so.0',dest/'helper',dest/'tester']:
            dependencies(binary,lib,lib)
        if a.matrix:
            dependencies(dest/'matrix',lib,lib)
        if a.stream:
            dependencies(dest/'stream',lib,lib)
            dependencies(dest/'thermguard',lib,lib)
        if a.egl_activation:
            dependencies(dest/'egl-activation',lib,lib)
        shutil.copy('/lib64/ld-linux-x86-64.so.2',dest/'lib64/ld-linux-x86-64.so.2')
        modules={}
        # Resolve dependencies on host, but never load a host module.
        for mod in ('nvidia_uvm','nvidia_drm'):
            for row in output('/usr/sbin/modprobe','--show-depends','--ignore-install',mod).splitlines():
                if row.startswith('insmod '):
                    path=Path(row.split()[1])
                    modules[path.name]=path
        if a.candidate_module:
            if a.peer_module:
                modules.pop('nvidia-drm.ko')
                modules['nvidia_rs.ko']=a.peer_module.resolve(strict=True)
            modules['nvidia-drm.ko']=a.candidate_module.resolve(strict=True)
        for name,path in modules.items():
            if path.suffix!='.ko' or output('/usr/sbin/modinfo','-F','vermagic',path).split()[0]!=KERNEL:
                raise ValueError('incompatible module '+name)
            if name.startswith('nvidia') and name!='nvidia_rs.ko' and output('/usr/sbin/modinfo','-F','version',path).strip()!=VERSION:
                raise ValueError('wrong NVIDIA version '+name)
            if name=='nvidia_rs.ko':
                if output('/usr/sbin/modinfo','-F','name',path).strip()!='nvidia_rs' or 'm10_peer_helper_only:' not in output('/usr/sbin/modinfo','-F','parm',path):
                    raise ValueError('expected a helper-only capable nvidia_rs module')
            if name=='nvidia-drm.ko':
                depends=output('/usr/sbin/modinfo','-F','depends',path).strip().replace('-','_').split(',')
                if ('nvidia_rs' in depends)!=bool(a.peer_module):
                    raise ValueError('unexpected nvidia_rs provider dependency')
                params=output('/usr/sbin/modinfo','-F','parm',path)
                if ('m10_peer_dmabuf:' in params)!=(a.variant=='candidate'):
                    raise ValueError('candidate/stock module identity mismatch')
            manifest['modules'][name]=digest(path)
            shutil.copy(path,dest/'modules'/name)
        (dest/'etc/modules').write_text(''.join(n+'\n' for n in modules))
        # Preserve read and traversal permission for the unprivileged guest tester.
        for path in [dest,*dest.rglob('*')]:
            if path.is_symlink(): continue
            if path.is_dir(): path.chmod(0o755)
            elif path.name in ('init','helper','tester','matrix','thermguard','stream','egl-activation','busybox','strace','ld-linux-x86-64.so.2'): path.chmod(0o755)
            else: path.chmod(0o644)
        entries=['.']+[str(p.relative_to(dest)) for p in sorted(dest.rglob('*'))]
        # Stream the module and userspace archives without keeping a second copy in Python memory.
        with tempfile.TemporaryFile() as names, image.open('wb') as compressed:
            names.write(('\0'.join(entries)+'\0').encode()); names.seek(0)
            with subprocess.Popen(['cpio','-o','--format=newc','--owner=0:0','--null'],cwd=dest,
                                  stdin=names,stdout=subprocess.PIPE) as cpio:
                subprocess.run(['gzip','-1c'],stdin=cpio.stdout,stdout=compressed,check=True)
                if cpio.wait(): raise RuntimeError('initrd packing failed')
    manifest['sha256']=digest(image)
    manifest['image']=str(image)
    image.with_suffix('.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print(manifest['sha256'], image)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for arg in ('vendor','tester','shader','busybox','directory'): parser.add_argument('--'+arg,type=Path,required=True)
    parser.add_argument('--candidate-module',type=Path)
    parser.add_argument('--matrix',type=Path)
    parser.add_argument('--matrix-shader',type=Path)
    parser.add_argument('--weights',type=Path)
    parser.add_argument('--peer-module',type=Path)
    parser.add_argument('--stream',type=Path)
    parser.add_argument('--stream-shader',type=Path)
    parser.add_argument('--stream-mode',choices=('bandwidth','peer-write','activation'),default='bandwidth')
    parser.add_argument('--activation-fixture',type=Path)
    parser.add_argument('--consume-shader',type=Path)
    parser.add_argument('--egl-activation',type=Path)
    parser.add_argument('--activation-timing',action='store_true')
    parser.add_argument('--variant',choices=('stock','candidate'),required=True)
    build(parser.parse_args())
