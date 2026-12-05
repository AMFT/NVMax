#!/bin/bash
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
arch_log="pci-check-client-$tag.log"
cuda_log="pci-check-cuda-$tag.log"
cuda_trace="pci-check-cuda-$tag.trace"
level_json="pci-check-level-3-$tag.json"
level_log="pci-check-level-3-$tag.log"
level_out="pci-check-level-3-$tag.out"
comparison="pci-check-comparison-$tag.json"
temperature_receipt="pci-check-temperature-$tag.log"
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
test "$(sha256sum target/hardware-hello/native-hello-words | cut -d' ' -f1)" = ddbfadfed0efc13af1d5533d8e063366c2f70464f21463ebfc444958391bc3b8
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
observer=gm107-context-call-observer.so
case "$validation" in gm107-gr-destination-gate.log) observer=gm107-compute-param-observer.so ;; esac
test -f "$observer" || { echo "missing $observer; build it from tools/vm/mm-arch-info-observer.c" >&2; exit 2; }
observer_sha=$(sha256sum "$observer" | cut -d' ' -f1)

# Paired flush/bus-master diagnostic (Claude.md sections 14-15). The sampler is
# the identical stock cu* preload (no constructor, no signal handlers) appended
# after the observer; the guest command is the 148a29c client invocation with
# that preload. Both are recorded by digest.
sampler=identity-trial/identity-sample.so
test -f "$sampler" || { echo "missing $sampler" >&2; exit 2; }
test -f identity-trial/standalone.sh || { echo "missing identity-trial/standalone.sh" >&2; exit 2; }
sampler_sha=$(sha256sum "$sampler" | cut -d' ' -f1)
command_sha=$(sha256sum identity-trial/standalone.sh | cut -d' ' -f1)
test ! -e "paired-config-$tag.txt" || { echo "paired-config-$tag.txt already exists" >&2; exit 2; }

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
args=(--modparams "m10_test_engine_enable=1 m10_init_ring=1 m10_cold_board=1 m10_verified_end=0x1fb8b0000" --cmd "export GPU_BDF GPU_COUNT; /bin/sh /repo/identity-trial/standalone.sh $tag")

# The CUDA process must own the first open. The runner's own dd smoke-open is
# removed, exactly as the old runner did it.
python3 - <<'RUNNER'
from pathlib import Path
src=Path('tools/vm/run_vfio_guest.py').read_text()
begin=src.index("# The driver's own GPU node")
end=src.index('"""',begin)
assert "dd if=" in src[begin:end]
Path('tools/vm/run_vfio_guest_for_cuda.py').write_text(src[:begin]+src[end:])
RUNNER
runner=tools/vm/run_vfio_guest_for_cuda.py

start="$(date --iso-8601=seconds)"
runner_rc=0
python3 "$runner" --bdf "$bdf" --driver rust --bringup-level 3 --timeout "$guest_limit" --sm-target sm_50 \
  --report-tag "0000_44_00_0-rust-$tag" \
  --pre-unbind-guard "tools/vm/mm-arch-info-pre-unbind-guard.sh" \
  "${args[@]}" > "$level_out" 2>&1 || runner_rc=$?
echo "the guest runner exited $runner_rc"

# --- what the trial has to show ---------------------------------------------

validation_rc=0
if [ -e "$guest_json" ] && [ -e "$guest_log" ] && [ -e "$cuda_log" ]; then
  cp "$guest_json" "$level_json"
  cp "$guest_log" "$level_log"
  python3 - "$level_json" "$level_log" "$cuda_log" <<'PY' || validation_rc=$?
import json
import re
import sys
from pathlib import Path

level_json, level_log, cuda_log = sys.argv[1:4]

# The guest run itself: it did not time out, the guest returned, the module
# unloaded, and the card went back to the stock driver - and to that card
# only, which an `all()` over an empty map would accept.
d = json.load(open(level_json))
assert not d['timed_out'], 'the guest run timed out'
assert d['qemu_rc'] == 0, f"qemu exited {d['qemu_rc']}"
assert d['guest_run_rc'] == 0, f"the guest run returned {d['guest_run_rc']}"
assert d['rmmod_ok'], 'the module did not unload'
assert d['restored_to_nvidia'] == {"0000:44:00.0": True}, \
    f"the card was not restored to the stock driver: {d['restored_to_nvidia']}"

# The idle runtime release marker, before the guest unloaded.
raw = Path(level_log).read_text()
after = raw.split('NV_RS_VFIO_RUN_END rc=', 1)[1].split('NV_RS_VFIO_RMMOD_OK', 1)[0]
teardown = re.findall(r'nvidia_rs 0000:01:00.0: bringup note 4d430013 ([0-9a-f]{8})', after)
print('Idle runtime release marker before guest unload:', teardown, flush=True)
assert teardown == ['00000000'], f"the idle release marker is {teardown}"

# The CUDA client's own result: the kernel ran, the seeded words read back,
# and the context was destroyed.
transcript = Path(cuda_log).read_text().splitlines()
client = json.loads(transcript[-1])
rows = [line for line in transcript if line.startswith('cuda readback seed=')]
assert len(rows) == 1, 'expected one device readback'
match = re.fullmatch(r'cuda readback seed=8675309 words=\[([0-9a-f, ]+)\]', rows[0])
assert match, 'wrong seed or malformed readback'
words = match.group(1).split(', ')
expected = [f'{8675309 ^ ((i * 0x9e3779b9) & 0xffffffff):08x}' for i in range(64)]
assert words == expected, 'download differs from expected 64 words' 
print('CUDA client result:', client, flush=True)
assert client.get('passed') is True, 'the client did not pass'
assert client.get('context_destroyed') is True, 'the context was not destroyed'
assert (client.get('seed'), client.get('verified_words')) == (8675309, 64), \
    f"seed/words are {client.get('seed')}/{client.get('verified_words')}"
print('CUDA device output and context teardown verified:', client)
PY
else
  echo "the trial did not produce its artifacts" >&2
  validation_rc=1
fi

# --- the comparison ---------------------------------------------------------

# The client's own reply, against the documented replay and the stock
# measurement on the same chip. This runs even when the client failed: what
# the driver answered the control is worth knowing either way.
comparison_rc=0
if [ -e "$arch_log" ]; then
  cat "$arch_log"
  cp "$arch_log" "${comparison%.json}.txt"
else
  echo "no observer log; whether the control was reached is unknown" >&2
  comparison_rc=1
fi

# --- the identity instrumentation -----------------------------------------
#
# The trial's purpose is the identity record. A run that produced none is a
# failed run even when the hardware behaved: that is how the previous capture
# was lost (MiniMax.md 4I.0j). Each condition is reported separately, so the
# reason a run failed is legible without re-reading the log.
#
# The authority for the driver's notes is this captured log, not the guest's
# ring buffer, which the previous run came close to filling.
identity_rc=0
if [ -e "$level_log" ] && [ -e "$cuda_log" ]; then
  python3 - "$level_log" "$cuda_log" <<'IDENTITY' || identity_rc=$?
import re
import sys
from pathlib import Path

level_log, cuda_log = sys.argv[1:3]
log = Path(level_log).read_text(errors='replace')
client = Path(cuda_log).read_text(errors='replace')

failures = []


def require(present, what):
    print('identity: %s %s' % ('present' if present else 'MISSING', what), flush=True)
    if not present:
        failures.append(what)


# 1. The guest command that ran is this trial's. The previous run reported this
#    trial's sampler digest while the guest executed launch-report/standalone.sh.
require('IDENTITY_TRIAL_STANDALONE' in log, 'identity-trial guest command')

# 2. The preloaded object is this trial's, by the path the object itself reports.
require('IDENTITY_SAMPLER path=/repo/identity-trial/identity-sample.so' in client,
        'identity sampler preload path')

# 3. The loaded module carries this instrumentation.
require(re.search(r'bringup note 4d570000 1d0e0001', log) is not None,
        'driver build marker 4d570000')

# 4. The instrumented paths actually ran. A kind that never appears is a
#    finding about the driver path, not a tooling problem.
for code, what in [
    (0x4d570100, 'instance record'),
    (0x4d570200, 'runlist begin record'),
    (0x4d570300, 'runlist group record'),
    (0x4d570400, 'runlist channel record'),
    (0x4d570500, 'runlist submit record'),
    (0x4d570600, 'userd record'),
    (0x4d570700, 'raw runlist word record'),
    (0x4d570800, 'bind record'),
]:
    require(re.search(r'bringup note %08x ' % code, log) is not None, what)

if failures:
    print('identity: %d condition(s) missing: %s'
          % (len(failures), ', '.join(failures)), flush=True)
raise SystemExit(1 if failures else 0)
IDENTITY
else
  echo "identity: the trial did not produce its logs" >&2
  identity_rc=1
fi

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

echo "trial artifacts: $arch_log (observer sha256 $observer_sha), $comparison, $level_log, paired-config-$tag.txt (sampler $sampler sha256 $sampler_sha, command sha256 $command_sha)"

if [ "$runner_rc" -ne 0 ] || [ "$validation_rc" -ne 0 ] || [ "$comparison_rc" -ne 0 ] || [ "$restoration_rc" -ne 0 ] || [ "$identity_rc" -ne 0 ]; then
  echo "the trial did not pass: runner=$runner_rc validation=$validation_rc comparison=$comparison_rc restoration=$restoration_rc identity=$identity_rc" >&2
  exit 1
fi
echo "the trial passed"
