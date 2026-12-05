#!/usr/bin/env bash
# Build only the offline decoder from a pinned, clean upstream checkout.
# The input checkout must use a case-sensitive filesystem (D.c and d.c differ).
set -euo pipefail
src=$(realpath "${1:?supply an envytools checkout}")
out=$(realpath -m "${2:?supply the output ELF path}")
cd "$src"
revision=f102b82381f3f11cee113d16374c87091db039d9
[[ "$(git rev-parse HEAD)" == "$revision" ]]
git diff --quiet --exit-code "$revision" --
[[ ! nvbios/D.c -ef nvbios/d.c ]]
mkdir -p "$(dirname "$out")"
cc -O1 -ffunction-sections -fdata-sections -Iinclude \
    $(git ls-files 'nvbios/*.c') \
    envydis/{core,core-as,core-dis,ctx,falcon,g80,gf100,gk110,gm107,hwsq,macro,vcomp,vp1,vuc,xtensa}.c \
    easm/{easm,easm_print,easm_xfrm}.c \
    util/{aprintf,astr,colors,file,hash,mask,path,symtab,vardata,varinfo,varselect,yy}.c \
    -Wl,--gc-sections -o "$out"
sha256sum "$out"
