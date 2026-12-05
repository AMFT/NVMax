#!/bin/bash
# Resume the dashboard's parent, if it is still the process that was verified.
#
#   mm-arch-info-resume-dashboard.sh <pid> <expected-exe> <expected-argv> [proc-root]
#
# The expected executable is compared after symlink resolution. The expected
# command line is compared as the NUL-delimited argv, one argument per line,
# because the unit names its arguments literally and the paths it names need
# not be the ones the process resolves them to.
#
# A process number can be reused, so the check is on the process and not on
# the number alone. Every mismatch is reported and exits nonzero; nothing is
# reported as resumed that was not.
#
# The signal is delivered strictly: a delivery that fails is a failure, not
# a success. The delivery is then confirmed by the process's own state, so
# that a signal the process ignored is not taken for a resume.

set -eu

pid="${1:?the process number}"
expected_exe="${2:?the verified executable}"
expected_argv="${3:?the verified command line, one argument per line}"

if [ ! -d "/proc/$pid" ]; then
  echo "the dashboard parent $pid is gone" >&2
  exit 1
fi

actual_exe=$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)
if [ "$actual_exe" != "$expected_exe" ]; then
  echo "the dashboard parent $pid is not the verified process (executable $actual_exe)" >&2
  exit 1
fi

actual_argv=$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null || true)
if [ "$actual_argv" != "$expected_argv" ]; then
  echo "the dashboard parent $pid does not run the verified command" >&2
  exit 1
fi

if ! kill -CONT "$pid"; then
  echo "the dashboard parent $pid could not be resumed" >&2
  exit 1
fi

# The signal was delivered; the process must now be running. It is given a
# moment to leave the stopped state, because the state is updated by the
# kernel and not by the sender.
attempt=0
state=""
while [ "$attempt" -lt 40 ]; do
  state=$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || true)
  case "$state" in
    ''|T|Z) attempt=$(( attempt + 1 )) ;;
    *) break ;;
  esac
  sleep 0.05
done
case "$state" in
  ''|T|Z) echo "the dashboard parent $pid is still not running (state '$state')" >&2; exit 1 ;;
esac
