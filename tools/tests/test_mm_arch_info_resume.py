#!/usr/bin/env python3
"""Tests for tools/vm/mm-arch-info-resume-dashboard.sh.

The script resumes the dashboard's parent, and only if it is still the
process that was verified. These cases exercise the failure paths with real
processes, because the whole point of the check is that a process number can
belong to something else by the time it is used.

Every case acts on a process this test started. Nothing else on the host is
signalled.

The two delivery failures are exercised by running the script inside a Bash
subprocess in which one command is replaced by a function: the identity
checks still read the real /proc of the test's own process, and only the
delivery or the state reading is replaced.

The test needs /proc, so it runs on the host that runs the trial. Elsewhere
it reports that it was skipped rather than passing silently.
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESUME = ROOT / "tools" / "vm" / "mm-arch-info-resume-dashboard.sh"


def state_of(pid):
    """The process state letter from /proc, or None when it cannot be read."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split(" ")[0]
    except (OSError, IndexError):
        return None


def argv_of(pid):
    """The NUL-delimited argv of the process, one argument per line."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.decode().rstrip("\0").replace("\0", "\n")


def executable_of(pid):
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return ""


def run(pid, expected_exe, expected_argv):
    return subprocess.run(["bash", str(RESUME), str(pid), expected_exe, expected_argv],
                          capture_output=True, text=True)


def run_with(pid, expected_exe, expected_argv, replacement):
    """Run the script in a shell where one command is replaced.

    The replacement is a Bash function definition, and the script is sourced
    in that same shell, so the function shadows the command it replaces. The
    arguments are passed through the environment, because the command line
    holds a newline.
    """
    command = (
        f"{replacement}\n"
        'set -- "$TARGET_PID" "$TARGET_EXE" "$TARGET_ARGV"\n'
        'source "$SCRIPT"\n'
    )
    environment = dict(os.environ)
    environment.update({
        "TARGET_PID": str(pid),
        "TARGET_EXE": expected_exe,
        "TARGET_ARGV": expected_argv,
        "SCRIPT": str(RESUME),
    })
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                          env=environment)


def main():
    failures = []

    def check(name, condition, detail=""):
        if condition:
            print("PASS %s" % name)
        else:
            print("FAIL %s %s" % (name, detail))
            failures.append(name)

    if not Path("/proc/self/stat").exists():
        print("SKIP the resume script needs /proc; this host does not have it")
        return 0

    # A process number that belongs to nothing.
    result = run(999999, "/bin/true", "true\n")
    check("a process number that is gone is refused",
          result.returncode != 0 and "is gone" in result.stderr,
          "rc=%s stderr=%r" % (result.returncode, result.stderr))

    # A live process, checked three ways.
    sleeper = subprocess.Popen(["sleep", "300"])
    try:
        pid = sleeper.pid
        real_exe = executable_of(pid)
        real_argv = argv_of(pid)
        check("the test process is running", state_of(pid) is not None)

        # The wrong executable.
        result = run(pid, "/bin/sh", real_argv)
        check("a process with the wrong executable is refused",
              result.returncode != 0 and "is not the verified process" in result.stderr,
              "rc=%s stderr=%r" % (result.returncode, result.stderr))

        # The right executable, the wrong command line.
        result = run(pid, real_exe, "sleep 999\n")
        check("a process with the wrong command line is refused",
              result.returncode != 0 and "does not run the verified command" in result.stderr,
              "rc=%s stderr=%r" % (result.returncode, result.stderr))

        # The right process: it is paused, and the script resumes it.
        os.kill(pid, signal.SIGSTOP)
        for _ in range(50):
            if state_of(pid) == "T":
                break
            time.sleep(0.05)
        check("the test process is paused", state_of(pid) == "T", state_of(pid))

        result = run(pid, real_exe, real_argv)
        check("the verified process is resumed", result.returncode == 0,
              "rc=%s stderr=%r" % (result.returncode, result.stderr))
        for _ in range(50):
            if state_of(pid) not in ("T", None):
                break
            time.sleep(0.05)
        check("the resumed process is running again", state_of(pid) not in ("T", None),
              state_of(pid))

        # The delivery fails. The identity checks still read the real /proc of
        # this test's own process; only the signal is replaced.
        result = run_with(pid, real_exe, real_argv, "kill() { return 1; }")
        check("a delivery that fails is refused",
              result.returncode != 0 and "could not be resumed" in result.stderr,
              "rc=%s stderr=%r" % (result.returncode, result.stderr))

        # The delivery succeeds but the process does not leave the stopped
        # state. Only the state reading is replaced.
        result = run_with(pid, real_exe, real_argv,
                          "awk() { echo T; }")
        check("a process that does not leave the stopped state is refused",
              result.returncode != 0 and "is still not running" in result.stderr,
              "rc=%s stderr=%r" % (result.returncode, result.stderr))
    finally:
        try:
            os.kill(sleeper.pid, signal.SIGCONT)
        except OSError:
            pass
        sleeper.terminate()
        try:
            sleeper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sleeper.kill()

    print("\n%d failure(s)" % len(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
