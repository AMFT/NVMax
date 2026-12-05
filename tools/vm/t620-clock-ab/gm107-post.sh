# Called by the isolated Nouveau guest with zero or two selected M10 functions.
rust_snapshot() {
    stage=$1
    list=
    for d in /sys/bus/pci/devices/*; do
        [ "$(cat "$d/vendor")/$(cat "$d/device")" = 0x10de/0x13bd ] || continue
        if [ -n "$list" ]; then list="$list,${d##*/}"; else list=${d##*/}; fi
    done
    if [ -z "$list" ]; then echo "NREF|RUST_EMPTY|$stage"; return; fi
    if ! insmod /modules/nvidia_rs.ko "pci_target=$list" m10_probe_only=1 runtime_engines=0 m10_read_chip_id=1 m10_measure_vram=1 m10_measure_clocks=1; then
        echo "NREF|RUST_LOAD_FAILED|$stage"; return
    fi
    for d in /sys/bus/pci/devices/*; do
        [ "$(cat "$d/vendor")/$(cat "$d/device")" = 0x10de/0x13bd ] || continue
        bdf=${d##*/}; owner=$(readlink "$d/driver") || owner=unbound
        echo "NREF|RUST_BIND|$stage|$bdf|${owner##*/}"
        for attribute in m10_chip_id m10_vram_capacity m10_clock_snapshot; do
            if result=$(cat "$d/$attribute" 2>/tmp/gm107-error); then
                echo "NREF|RUST_REG|$stage|$bdf|$attribute|ok|$result"
            else
                echo "NREF|RUST_REG|$stage|$bdf|$attribute|unavailable|$(cat /tmp/gm107-error)"
            fi
        done
    done
    rmmod nvidia_rs || echo "NREF|RUST_RELEASE_FAILED|$stage"
}
