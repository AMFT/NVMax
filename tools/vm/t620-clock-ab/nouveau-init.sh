#!/bin/busybox sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t debugfs debugfs /sys/kernel/debug
if [ -f /etc/gm107-post.sh ]; then
    . /etc/gm107-post.sh
    rust_snapshot before
fi
while read -r mod; do
    case "$mod" in
        */nouveau.ko) insmod "$mod" modeset=1 noaccel=1 runpm=0 ;;
        *) insmod "$mod" ;;
    esac || echo "NREF|MODULE_ERROR|$mod"
done < /etc/modules
port() {
    for p in /sys/class/virtio-ports/*; do
        [ "$(cat "$p/name" 2>/dev/null)" = "jnissi.rom$1" ] && { echo "/dev/${p##*/}"; return 0; }
    done
    return 1
}
n=0
for d in /sys/bus/pci/devices/*; do
    [ "$(cat "$d/vendor")/$(cat "$d/device")" = '0x10de/0x13bd' ] || continue
    bdf=${d##*/}
    parent=$(basename "$(dirname "$(readlink -f "$d")")")
    link=$(readlink "$d/driver") || link=unbound
    owner=${link##*/}
    echo "NREF|GPU|$bdf|$parent|$owner"
    for info in /sys/kernel/debug/dri/*/name; do
        grep -Fq "$bdf" "$info" 2>/dev/null || continue
        base=${info%/name}
        if [ -r "$base/pstate" ]; then
            while IFS= read -r line; do echo "NREF|PSTATE|$bdf|$line"; done < "$base/pstate"
        fi
        if [ -r "$base/vbios.rom" ] && head -c 2097152 "$base/vbios.rom" > /tmp/vbios; then
            len=$(wc -c < /tmp/vbios)
            dest=$(port "$n")
            if [ "$len" -gt 0 ] && [ "$len" -lt 2097152 ] && [ -c "$dest" ] && cat /tmp/vbios > "$dest"; then
                sum=$(sha256sum /tmp/vbios); echo "NREF|ROM|$bdf|$len|${sum%% *}"
                break
            fi
        fi
    done
    n=$((n+1))
done
if [ "$n" -eq 0 ]; then
    for i in 0 1; do
        dest=$(port "$i"); [ -c "$dest" ] && printf 'ROMCHECK%s' "$i" > "$dest"
    done
fi
if [ -f /etc/gm107-post.sh ]; then
    for d in /sys/bus/pci/devices/*; do
        [ "$(cat "$d/vendor")/$(cat "$d/device")" = 0x10de/0x13bd ] || continue
        link=$(readlink "$d/driver") || link=unbound
        if [ "${link##*/}" = nouveau ]; then
            echo "${d##*/}" > "$d/driver/unbind" || echo "NREF|NOUVEAU_RELEASE_FAILED|${d##*/}"
        fi
    done
    rust_snapshot after
fi
dmesg | grep -iE 'nouveau|firmware|GDDR|VRAM' | tail -100
sync
echo "NREF|END|$n"
poweroff -f
