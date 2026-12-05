"""Overlay private local-only diagnostics on the pinned two-chip candidate base (Linux)."""
from pathlib import Path
import argparse
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent/'t620-probe'))
from probe import cpio_member

base_sha = '9840e16a295f607335425a91e684fdc35775b76c3a7838161f3982ea5e42f286'
activation_sha = 'ab410a77ddba5979f4c16d82744b9027c224b17afbabc52e9e35d53c459656a0'
shader_sha = '1e375769badd2fe8ff28a412adbaf98cbc36d1b05de5046d6e83f4f9cc5870f8'
reference_sha = 'b53ab0ab8a69a8efedc0d13c0a800c34c2aef4d533f85ff5bb65ef8c05b29eb2'

def digest(p):
    with p.open('rb') as src:
        return hashlib.file_digest(src,'sha256').hexdigest()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('base','receiver','egl','reference','directory'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--pair', action='store_true')
    a=parser.parse_args()
    if os.getuid()==0 or digest(a.base)!=base_sha or digest(a.reference)!=reference_sha:
        raise ValueError('private account and exact candidate base and activation capture required')
    a.directory.mkdir(mode=0o700)
    image=a.directory/'local.gz'
    with tempfile.TemporaryDirectory(dir=a.directory) as d:
        d=Path(d)
        guard=d/'thermguard'
        subprocess.run(['cc','-Wall','-Wextra','-Werror','-O2',here.parent/'t620-r580'/'thermguard.c','-ldl','-o',guard],check=True)
        assets={'stream':(a.receiver,0o755),'egl-activation':(a.egl,0o755),'init':(here/'init',0o755),
                'reference.bin':(a.reference,0o644),'lib/x86_64-linux-gnu/libcuda.so.1':(Path('/lib/x86_64-linux-gnu/libcuda.so.580.178.04'),0o755),
                'thermguard':(guard,0o755)}
        sums={k:digest(p) for k,(p,_) in assets.items()}
        sums.update({'activation.bin':activation_sha,'stream.spv':shader_sha})
        overlay=io.BytesIO()
        for name,(p,mode) in assets.items():
            cpio_member(overlay,name,p.read_bytes(),mode=0o100000|mode)
        cpio_member(overlay,'ldchecked',b'#!/bin/busybox sh\n/lib64/ld-linux-x86-64.so.2 --list /stream && /lib64/ld-linux-x86-64.so.2 --list /egl-activation\n',mode=0o100755)
        cpio_member(overlay,'etc/local-sha256',''.join(f'{value}  /{key}\n' for key,value in sums.items()).encode())
        if a.pair:
            cpio_member(overlay,'etc/linear-pair',b'1\n')
        cpio_member(overlay,'TRAILER!!!',mode=0)
        with image.open('xb') as out,a.base.open('rb') as base:
            shutil.copyfileobj(base,out)
            out.write(bytes(-out.tell()%4))
            with gzip.GzipFile(fileobj=out,mode='wb',compresslevel=2,mtime=0) as gz:
                gz.write(overlay.getbuffer())
    data={'sha256':digest(image),'base_sha256':base_sha,'assets':sums,'linear_pair':a.pair}
    image.with_suffix('.json').write_text(json.dumps(data,indent=2)+'\n')
    print(json.dumps(data))

if __name__=='__main__':
    main()
