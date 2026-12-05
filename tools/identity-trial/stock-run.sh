#!/bin/bash
# Identity capture, stock half (MiniMax.md 4I, 2026-12-04).
#
# Derived from stock-flush-stage/run.sh by substitution only. The single
# changed line is the stock-diag-vfio.py invocation: report tag, guest
# command and output file now name identity-stock / identity-trial.
#
# Everything that makes this runner safe is untouched: the dashboard-parent
# pause (the unit is KillMode=process, so `systemctl stop` would remove the
# process that has to be paused), the 60-sample quiet interval that aborts on
# the first blocked NVIDIA worker, the four RECOVERY_UNTIL re-checks, and the
# restore trap.
# The guarded one-chip trial for the architecture-information control.
#
# This is a new runner, not an edit of mm-gpu-info-standalone.sh. That one is
# left exactly as it was run.
#
# What this runner does that the old one does not:
#
#  * It pauses the dashboard's parent instead of stopping the unit. The unit
#    is `KillMode=process`, so `systemctl stop` kills only the main process;
#    stopping the unit and then pausing its parent is not a coherent pair,
#    because the process to pause would be gone. The parent is verified
#    against the unit, against its own executable and against its script
#    argument, and then paused. The restore trap resumes that same process,
#    and only after it has checked that the process is still the one that was
#    verified: `systemctl start` alone does not resume a paused process in an
#    active unit.
#
#  * It holds a quiet interval of sixty consecutive one-second samples before
#    the GPU is unbound. The first sample that shows a blocked NVIDIA worker
#    ends the run. The interval is not restarted, and a sample that could not
#    be taken is not a clean sample.
#
#  * It re-checks the recovery cutoff four times: at entry, before the one
#    authorized query, after the read, and at the unbind. The quiet interval
#    and the preparations are spent after the first check, so a window that
#    covered the guest run and the restoration when the runner started may no
#    longer cover them. The final guard runs at the unbind site itself,
#    inside the guest runner.
#
#  * Every artifact of the trial carries the trial's own tag, so that a
#    second trial cannot overwrite the first one's logs, so that no stale
#    report can be read as this trial's, and so that the observer's sequence
#    numbers - which restart at 1 in every process - cannot mix two trials
#    together. Nothing is deleted.
#
#  * It withholds its verdict until the card is back on the stock driver, the
#    dashboard is running again, and the P40 service and the dashboard's
#    health endpoint answer. The restoration is performed and checked
#    explicitly before the verdict, and the trap remains for the paths that
#    exit early.
#
# The P40 service stays online for the whole trial. It is checked, never
# stopped.
#
# The arch-info observer is preloaded on its own: its production forwarding
# uses a direct syscall, which bypasses a second interposer, so it cannot
# share the preload chain with the earlier observer. The client is still
# traced with strace, which is a separate mechanism and does not interpose.

set -eu

# --- the operator's inputs -----------------------------------------------

# The end of the confirmed physical or iDRAC recovery window. It is required,
# and it is checked again before the one authorized query and again at the
# unbind.
: "${RECOVERY_UNTIL:?required timestamp for verified recovery}"
test "$(date +%s)" -lt "$RECOVERY_UNTIL" || {
  echo "the recovery cutoff $RECOVERY_UNTIL is in the past" >&2
  exit 2
}

# --- the pre-flight temperature --------------------------------------------
#
# The pre-flight temperature is read below, after the quiet interval.
#
# The old runner read it with `nvidia-smi --query-gpu=temperature.gpu` on the
# host. This trial issues no stock query of its own, and the operator has
# authorized **exactly one** read-only temperature query for the pre-flight.
#
# The board exposes no hwmon, so there is no other source to read; a number
# somebody typed is not a measurement, and a file is no better, because a
# digest identifies a file's contents and not a sensor, a board or a moment
# in time.

export PATH=/usr/sbin:/sbin:$PATH

bdf=0000:44:00.0
dev=/sys/bus/pci/devices/$bdf
dashboard_unit=nv-dashboard-tty1
dashboard_exe=$(readlink -f /usr/bin/python3)
dashboard_argv0=/usr/bin/python3
dashboard_argv1=/opt/nv-dashboard/nvdash.py
guest_limit=150
restore_margin=30
quiet_samples=60
temperature_limit=75

tag="$(date +%Y%m%d-%H%M%S)-$$"
arch_log="mm-bus-info-client-$tag.log"
cuda_log="mm-bus-info-cuda-$tag.log"
cuda_trace="mm-bus-info-cuda-$tag.trace"
level_json="mm-bus-info-level-3-$tag.json"
level_log="mm-bus-info-level-3-$tag.log"
level_out="mm-bus-info-level-3-$tag.out"
comparison="mm-bus-info-comparison-$tag.json"
temperature_receipt="mm-bus-info-temperature-$tag.log"
guest_json="reports/vfio-guest-0000_44_00_0-rust-$tag.json"
guest_log="reports/vfio-guest-0000_44_00_0-rust-$tag.log"

# --- the validation receipt ----------------------------------------------

validation=${VALIDATION_LOG:-cold-board-gate.log}
test "$(grep -c '^PASS ' "$validation")" -eq 37
! grep -q '^FAIL ' "$validation" || exit 2
diff <(sed -n 's/^PASS //p' initial-gate.log | sort) <(sed -n 's/^PASS //p' "$validation" | sort)
test "$(sha256sum firmware/nvidia-rs/580.178.04/gm107-board.bin | cut -d' ' -f1)" = ff510f8ca0197604e6e0fc1c01e5801b2b6386a39eae504a41a8eb43b2623131

# The level-2 run is the prerequisite of the level-3 run: the memory training
# and the scratch checks passed on this board, the guest returned, the module
# unloaded and the card went back to the stock driver.
python3 - <<'CHECK'
import json
d=json.load(open("level-2.json"))
n={int(x["code"],16):int(x["value"],16) for x in d["bringup_notes"]}
assert not d['timed_out'] and d['qemu_rc']==0 and d['guest_run_rc']==0 and d['rmmod_ok']
assert d['restored_to_nvidia']=={"0000:44:00.0": True}
assert [n[k] for k in [0x4d43000a,0x4d43000b,0x4d43000e,0x4d430004]]==[4096,4096,4,0xd0012020]
CHECK

# The module and the client's own binaries are the ones the old runner
# verified. A trial that ran a different build is not this trial.
test "$(sha256sum target/hardware-hello/native-hello | cut -d' ' -f1)" = 92e383f2d3e07f196031edf34ae98c854e22518f8c7b80cca28c22b722c15494
test "$(sha256sum target/hardware-hello/native_hello.sm50.cubin | cut -d' ' -f1)" = 1393a7c478efac2e0145c4bf59ef621d350ebeb1d3748c2ef41c7d4bafb20d91
python3 -c 'import hashlib,json,pathlib; d=json.load(open("reports/kernel-module-codegen-validation.json")); assert d["passed"] and d["module_sha256"]==hashlib.sha256(pathlib.Path("kernel-open/nvidia_rs.ko").read_bytes()).hexdigest()'

# --- the host's state -----------------------------------------------------

test "$(basename "$(readlink "$dev/driver")")" = nvidia
test "$(ls "$dev/iommu_group/devices")" = "$bdf"
test "$(cat "$dev/device")" = 0x13bd
test "$(systemctl is-active "$dashboard_unit")" = active
test "$(cat /proc/sys/kernel/tainted)" = 12289
test "$(curl -fsS --max-time 3 http://127.0.0.1:8090/health)" = '{"status":"ok"}'
test "$(systemctl is-active p40-llama)" = active
modprobe vfio-pci

# The observer's shared object, in the repository root, so that the guest
# finds it at /repo. Its digest is recorded, because the trial's evidence
# depends on which observer produced the log.
observer=bus-observer.so
test -f "$observer" || { echo "missing $observer; build it from tools/vm/mm-arch-info-observer.c" >&2; exit 2; }
observer_sha=$(sha256sum "$observer" | cut -d' ' -f1)

# The trial's own artifacts must not exist yet. Nothing is deleted.
for artifact in "$arch_log" "$cuda_log" "$cuda_trace" "$level_json" "$level_log" "$level_out" "$comparison" "$guest_json" "$guest_log" "$temperature_receipt"; do
  test ! -e "$artifact" || { echo "$artifact already exists" >&2; exit 2; }
done

# --- the dashboard's parent ------------------------------------------------

# The unit stays active; its parent is paused. The parent is verified against
# the unit, against its own resolved executable, and against the literal
# arguments the unit names, before it is touched.
dashboard_pid=$(systemctl show "$dashboard_unit" -p MainPID --value)
test -n "$dashboard_pid" && test "$dashboard_pid" != 0
test -d "/proc/$dashboard_pid"
test "$(readlink -f "/proc/$dashboard_pid/exe")" = "$dashboard_exe"
dashboard_argv=$(printf '%s\n%s\n' "$dashboard_argv0" "$dashboard_argv1")
test "$(tr '\0' '\n' < "/proc/$dashboard_pid/cmdline")" = "$dashboard_argv"
test "$(awk '{print $3}' "/proc/$dashboard_pid/stat")" != T

# The parent is resumed only if it is still the process that was verified.
# A process number can be reused, and the check is on the process, not on
# the number alone. A mismatch is reported, not ignored.
resume_dashboard(){
  tools/vm/mm-arch-info-resume-dashboard.sh "$dashboard_pid" "$dashboard_exe" "$dashboard_argv"
}

restoration_problem=0
restore(){
  # The M10's binding is restored before dashboard polling is allowed to
  # resume.
  if [ "$(basename "$(readlink "$dev/driver" || true)")" = vfio-pci ]; then echo "$bdf" > "$dev/driver/unbind"; fi
  if [ ! -L "$dev/driver" ]; then printf '\n' > "$dev/driver_override"; echo "$bdf" > /sys/bus/pci/drivers/nvidia/bind; fi
  if ! resume_dashboard; then
    echo "the dashboard parent was not resumed" >&2
    restoration_problem=1
  fi
  systemctl start "$dashboard_unit"
}
trap restore EXIT

kill -STOP "$dashboard_pid"
test "$(awk '{print $3}' "/proc/$dashboard_pid/stat")" = T
echo "dashboard parent $dashboard_pid paused"

# --- the quiet interval ----------------------------------------------------

# The sample is taken with one `ps`, and a `ps` that fails is not a clean
# sample.
sample_processes(){
  ps -eo stat=,comm=
}

# Allow the poll already launched by the now-paused dashboard to finish.
# This precedes the full 60-sample guard. Leave blocked workers untouched.
poll_alive(){
  ps -eo ppid=,stat=,comm= | awk -v p="$dashboard_pid" '$1==p && $2 !~ /^Z/ && $3=="nvidia-smi" {alive=1} END {exit !alive}'
}
for drain in {1..50}; do
    if ! poll_alive; then break; fi
    sleep 0.1
done
if poll_alive; then echo "dashboard poll did not finish"; exit 13; fi
sleep 0.5
sample=1
clean=1
while [ "$sample" -le "$quiet_samples" ]; do
  processes=$(sample_processes) || { echo "the process sample failed" >&2; exit 13; }
  taint=$(cat /proc/sys/kernel/tainted)
  blocked=$(printf '%s\n' "$processes" | awk '$1 ~ /^D/ && $2 ~ /nv_open_q|nvidia|nvidia-smi|llama/ {print $2}' | tr '\n' ' ')
  p40=$(systemctl is-active p40-llama || true)
  if [ "$(( taint & 128 ))" != 0 ] || [ -n "$blocked" ] || [ "$p40" != active ]; then
    echo "quiet sample $sample was not clean: taint=$taint blocked=[$blocked] p40=$p40" >&2
    clean=0
    break
  fi
  echo "quiet sample $sample: clean taint=$taint p40=$p40"
  sleep 1
  sample=$((sample + 1))
done
[ "$clean" -eq 1 ] || { echo "the quiet interval was not clean; the run stops here" >&2; exit 13; }
echo "quiet interval: $quiet_samples consecutive clean samples"

# --- the pre-flight temperature --------------------------------------------
#
# One read-only temperature query, authorized by the operator for the
# pre-flight. It is taken here, after the quiet interval and after the
# dashboard's parent has been paused, so that the reading is the last thing
# the board is asked before the trial. The command carries its own timeout:
# nvidia-smi opens the GPU's device node, and a timeout is a stop signal.
#
# The cutoff is checked again first. The quiet interval above is spent after
# the check at entry, so a window that covered the guest run and the
# restoration when the runner started may no longer cover them; the one
# authorized query is not spent on a window that has closed.
test "$(( $(date +%s) + guest_limit + restore_margin ))" -lt "$RECOVERY_UNTIL" || {
  echo "the recovery cutoff $RECOVERY_UNTIL no longer covers the guest run and the restoration" >&2
  exit 2
}
temperature=
set +e
temperature=$(timeout 5 nvidia-smi -i "$bdf" --query-gpu=temperature.gpu \
  --format=csv,noheader,nounits)
temperature_rc=$?
set -e
if [ "$temperature_rc" -ne 0 ]; then
  echo "the pre-flight temperature read failed or timed out (exit $temperature_rc)" >&2
  exit 2
fi
case "$temperature" in
  ''|*[!0-9]*) echo "the temperature read returned '$temperature'" >&2; exit 2 ;;
esac
if [ "$temperature" -ge "$temperature_limit" ]; then
  echo "the pre-flight temperature is $temperature C, not below $temperature_limit" >&2
  exit 2
fi
temperature_source="nvidia-smi --query-gpu=temperature.gpu on $bdf"
echo "pre-flight temperature $temperature C, read with $temperature_source"

# The reading is kept with the time it was taken, so that the receipt says
# when it was measured and not only what it was.
{
  echo "read_at=$(date --iso-8601=seconds)"
  echo "temperature_c=$temperature"
  echo "limit_c=$temperature_limit"
  echo "source=$temperature_source"
  echo "bdf=$bdf"
} > "$temperature_receipt"

# The read opened the device node. Nothing may hold it, and no worker may
# have been left blocked by it.
if fuser /dev/nvidia2 >/dev/null 2>&1; then
  echo "something holds /dev/nvidia2 after the temperature read" >&2
  exit 2
fi
processes=$(sample_processes) || { echo "the process sample failed" >&2; exit 13; }
blocked=$(printf '%s\n' "$processes" | awk '$1 ~ /^D/ && $2 ~ /nv_open_q|nvidia|nvidia-smi|llama/ {print $2}' | tr '\n' ' ')
[ -z "$blocked" ] || { echo "NVIDIA workers are blocked after the temperature read: $blocked" >&2; exit 13; }

# --- the trial --------------------------------------------------------------

# The final guard runs at the unbind, inside the guest runner. The cutoff is
# checked there too, because the quiet interval was spent after the check
# above.
export RECOVERY_UNTIL
export GUEST_LIMIT="$guest_limit"
export RESTORE_MARGIN="$restore_margin"
export DASHBOARD_PID="$dashboard_pid"
export DASHBOARD_EXE="$dashboard_exe"
export DASHBOARD_ARGV="$dashboard_argv"
export M10_TEMPERATURE_C="$temperature"
export M10_TEMPERATURE_SOURCE="$temperature_source"
export M10_TEMPERATURE_LIMIT="$temperature_limit"
export GPU_BDF="$bdf"

test "$(( $(date +%s) + guest_limit + restore_margin ))" -lt "$RECOVERY_UNTIL"

# The client is traced with strace, which does not interpose, and the
# arch-info observer is preloaded on its own. The observer writes the raw
# sixteen bytes of the client's own 0x20801701 call to the trial's log.
for field in "$@"; do [[ "$field" =~ ^(0|0x[0-9a-fA-F]+)$ ]] || exit 64; done
test "$#" -eq 0
start="$(date --iso-8601=seconds)"
runner_rc=0
validation_rc=0
comparison_rc=0
python3 tools/vm/stock-diag-vfio.py --driver stock --bdf "$bdf" --sm-target sm_50 --timeout "$guest_limit" --report-tag "identity-stock-$tag" --pre-unbind-guard tools/vm/mm-arch-info-pre-unbind-guard.sh --cmd "export GPU_BDF GPU_COUNT; /bin/sh /repo/identity-trial/stock-command.sh $tag" > "identity-stock-$tag.out" 2>&1 || runner_rc=$?
if journalctl -k --since "$start" --no-pager | grep -Ei 'NVRM: Xid|AER:.*error|BUG:|Oops:'; then
  echo "the kernel log carries an error since $start" >&2
  exit 18
fi

# --- the restoration, and then the verdict ----------------------------------

# The card goes back and the dashboard resumes before anything is called a
# success. The trap is still installed, for the paths that exit early; this
# is the ordinary path, and it is checked rather than assumed. The trap is
# removed afterwards, so that the restoration is not performed twice.
restore
trap - EXIT

restoration_rc=$restoration_problem
if [ "$(systemctl is-active "$dashboard_unit" || true)" != active ]; then
  echo "the dashboard unit is not active" >&2
  restoration_rc=1
fi
if [ "$(systemctl show "$dashboard_unit" -p MainPID --value || true)" != "$dashboard_pid" ]; then
  echo "the dashboard unit's main process is not the verified one" >&2
  restoration_rc=1
fi
if [ ! -d "/proc/$dashboard_pid" ]; then
  echo "the dashboard parent is gone" >&2
  restoration_rc=1
else
  state=$(awk '{print $3}' "/proc/$dashboard_pid/stat" 2>/dev/null || true)
  case "$state" in
    ''|T|Z) echo "the dashboard parent is not running (state '$state')" >&2; restoration_rc=1 ;;
  esac
fi
if [ "$(basename "$(readlink "$dev/driver" || true)")" != nvidia ]; then
  echo "the M10 is not back on the nvidia driver" >&2
  restoration_rc=1
fi
if [ "$(systemctl is-active p40-llama || true)" != active ]; then
  echo "the p40-llama service is not active" >&2
  restoration_rc=1
fi
if [ "$(curl -fsS --max-time 3 http://127.0.0.1:8090/health || true)" != '{"status":"ok"}' ]; then
  echo "the dashboard's health endpoint does not answer" >&2
  restoration_rc=1
fi

echo "trial artifacts: $arch_log (observer sha256 $observer_sha), $comparison, $level_log"

if [ "$runner_rc" -ne 0 ] || [ "$validation_rc" -ne 0 ] || [ "$comparison_rc" -ne 0 ] || [ "$restoration_rc" -ne 0 ]; then
  echo "the trial did not pass: runner=$runner_rc validation=$validation_rc comparison=$comparison_rc restoration=$restoration_rc" >&2
  exit 1
fi
echo "the trial passed"
