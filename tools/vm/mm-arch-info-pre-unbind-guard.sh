#!/bin/bash
# The final guard for the one-chip architecture-information trial.
#
# It runs on the host at the moment the M10 is about to be taken away from its
# driver, and it is the last thing that runs before that happens. Everything
# it checks has to hold *now*:
#
#  * the recovery cutoff still covers the guest run and the restoration that
#    follows it. The cutoff was checked when the runner started; the quiet
#    interval and the preparations are spent after that check, so it is
#    checked again here, at the unbind.
#  * the host kernel carries no oops taint bit, and no NVIDIA worker is
#    blocked in D state.
#  * the dashboard's parent is still the process that was verified - the
#    same executable and the same command line - and it is still paused.
#  * the P40 service is still online. This trial never stops it.
#  * the M10 is still on the stock nvidia driver, and nothing holds its
#    device node.
#  * the pre-flight temperature is still below the limit.
#
# It exits nonzero on the first thing that does not hold, and that aborts the
# run before the device is unbound.
#
# The environment it reads:
#   RECOVERY_UNTIL        the operator-confirmed cutoff, epoch seconds
#   GUEST_LIMIT           the wall-clock limit of the guest run, seconds
#   RESTORE_MARGIN        the time the restoration is allowed to take, seconds
#   DASHBOARD_PID         the dashboard parent that was paused
#   DASHBOARD_EXE         its resolved executable
#   DASHBOARD_ARGV        its command line, one argument per line
#   M10_TEMPERATURE_C     the pre-flight temperature, in degrees Celsius
#   M10_TEMPERATURE_LIMIT the limit the temperature must be below
#   M10_TEMPERATURE_SOURCE where the reading came from
#   GPU_BDF               the bus id of the M10

set -eu

fail(){
  echo "PRE-UNBIND GUARD FAILED: $*" >&2
  exit 1
}

require_value(){
  name="$1"
  value="${2:-}"
  [ -n "$value" ] || fail "$name is not set"
}

require_value RECOVERY_UNTIL "${RECOVERY_UNTIL:-}"
require_value GUEST_LIMIT "${GUEST_LIMIT:-}"
require_value DASHBOARD_PID "${DASHBOARD_PID:-}"
require_value DASHBOARD_EXE "${DASHBOARD_EXE:-}"
require_value DASHBOARD_ARGV "${DASHBOARD_ARGV:-}"
require_value M10_TEMPERATURE_C "${M10_TEMPERATURE_C:-}"
require_value M10_TEMPERATURE_SOURCE "${M10_TEMPERATURE_SOURCE:-}"
require_value GPU_BDF "${GPU_BDF:-}"

restore_margin=${RESTORE_MARGIN:-30}
temperature_limit=${M10_TEMPERATURE_LIMIT:-75}

now=$(date +%s)

# The cutoff has to cover the guest run and the restoration that follows it.
# It was checked when the runner started; this is the check at the unbind.
covered=$(( now + GUEST_LIMIT + restore_margin ))
[ "$covered" -lt "$RECOVERY_UNTIL" ] || fail \
  "the recovery cutoff $RECOVERY_UNTIL no longer covers the guest run and the restoration (needed $covered)"

# The host kernel's oops bit must be clear, and no NVIDIA worker may be
# blocked. Both were checked before the quiet interval; they are checked
# again because the interval is spent after that check. A `ps` that fails is
# not a clean reading.
taint=$(cat /proc/sys/kernel/tainted)
[ "$(( taint & 128 ))" -eq 0 ] || fail "the host kernel has the oops taint bit set (taint $taint)"

processes=$(ps -eo stat=,comm=) || fail "the process sample failed"
blocked=$(printf '%s\n' "$processes" | awk '$1 ~ /^D/ && $2 ~ /nv_open_q|nvidia|nvidia-smi|llama/ {print $2}' | tr '\n' ' ')
[ -z "$blocked" ] || fail "NVIDIA workers are blocked in D state: $blocked"

# The dashboard's parent must still be the process that was verified, and it
# must still be paused.
[ -d "/proc/$DASHBOARD_PID" ] || fail "the dashboard parent $DASHBOARD_PID is gone"
[ "$(readlink -f "/proc/$DASHBOARD_PID/exe" 2>/dev/null || true)" = "$DASHBOARD_EXE" ] || fail \
  "the dashboard parent $DASHBOARD_PID does not run the verified executable"
[ "$(tr '\0' '\n' < "/proc/$DASHBOARD_PID/cmdline" 2>/dev/null || true)" = "$DASHBOARD_ARGV" ] || fail \
  "the dashboard parent $DASHBOARD_PID does not run the verified command line"
state=$(awk '{print $3}' "/proc/$DASHBOARD_PID/stat")
[ "$state" = "T" ] || fail "the dashboard parent $DASHBOARD_PID is not paused (state $state)"

# The P40 service stays online for the whole trial.
[ "$(systemctl is-active p40-llama)" = active ] || fail "the p40-llama service is not active"

# The M10 must still be on the stock driver, and nothing may hold its node.
dev=/sys/bus/pci/devices/$GPU_BDF
[ "$(basename "$(readlink "$dev/driver")")" = nvidia ] || fail \
  "the M10 is no longer on the nvidia driver"
if fuser /dev/nvidia2 >/dev/null 2>&1; then
  fail "something holds /dev/nvidia2"
fi

# The pre-flight temperature must be below the limit.
[ "$M10_TEMPERATURE_C" -lt "$temperature_limit" ] || fail \
  "the pre-flight temperature is $M10_TEMPERATURE_C C, not below $temperature_limit"

echo "PRE-UNBIND GUARD PASSED: cutoff=$RECOVERY_UNTIL now=$now needed=$covered taint=$taint dashboard=$DASHBOARD_PID temperature=${M10_TEMPERATURE_C}C source=$M10_TEMPERATURE_SOURCE"
