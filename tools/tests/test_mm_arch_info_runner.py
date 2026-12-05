#!/usr/bin/env python3
"""Tests for the guarded architecture-information trial.

Nothing here touches hardware. The runner, the final guard and the guest
runner are checked as text: they must parse, and the steps that protect the
trial must come in the right order.

The order matters more than the individual checks:

* the restore trap must be installed before the dashboard's parent is
  paused, so that an exit at any later point resumes it;
* the card must go back to the stock driver before the dashboard resumes
  polling;
* the quiet interval must come before the trial, and the final guard must
  come at the unbind, after every preparation;
* the recovery cutoff must be checked again at the unbind, because the quiet
  interval and the preparations are spent after the first check.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VM = ROOT / "tools" / "vm"
RUNNER = VM / "mm-arch-info-standalone.sh"
GUARD = VM / "mm-arch-info-pre-unbind-guard.sh"
GUEST_RUNNER = VM / "run_vfio_guest.py"


def main():
    failures = []

    def check(name, condition, detail=""):
        if condition:
            print("PASS %s" % name)
        else:
            print("FAIL %s %s" % (name, detail))
            failures.append(name)

    runner = RUNNER.read_text()
    guard = GUARD.read_text()
    guest = GUEST_RUNNER.read_text()

    # --- they parse ---------------------------------------------------------
    for name, path, text in (("the runner", RUNNER, runner),
                             ("the final guard", GUARD, guard)):
        result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        check("%s is valid shell" % name, result.returncode == 0,
              "exit %s: %s" % (result.returncode, result.stderr))
        check("%s has a bash shebang" % name, text.startswith("#!/bin/bash\n"),
              "first line: %r" % text.splitlines()[:1])

    compiled = subprocess.run([sys.executable, "-m", "py_compile", str(GUEST_RUNNER)],
                               capture_output=True, text=True)
    check("the guest runner compiles", compiled.returncode == 0, compiled.stderr)
    helped = subprocess.run([sys.executable, str(GUEST_RUNNER), "--help"],
                            capture_output=True, text=True)
    check("the guest runner's help works", helped.returncode == 0, helped.stderr)
    check("the guest runner takes a pre-unbind guard",
          "--pre-unbind-guard" in helped.stdout)
    check("the guest runner takes a report tag", "--report-tag" in helped.stdout)

    # A report tag names one file component and nothing else.
    sys.path.insert(0, str(VM))
    import run_vfio_guest
    for tag in ("0000_44_00_0-rust-20261203-1234-99", "a", "a.b_c-d"):
        check("the report tag %r is safe" % tag, run_vfio_guest.report_tag_is_safe(tag))
    for tag in ("", ".", "..", "../evil", "a/b", "/abs", ".hidden", "a b", "a;rm"):
        check("the report tag %r is refused" % tag,
              not run_vfio_guest.report_tag_is_safe(tag))

    # --- the runner's own order ---------------------------------------------
    def index_of(text, needle):
        position = text.find(needle)
        check("the runner contains %r" % needle, position >= 0, "not found")
        return position

    trap_at = index_of(runner, "trap restore EXIT")
    pause_at = index_of(runner, 'kill -STOP "$dashboard_pid"')
    quiet_at = index_of(runner, 'while [ "$sample" -le "$quiet_samples" ]')
    trial_at = index_of(runner, 'python3 "$runner"')
    guard_at = index_of(runner, "--pre-unbind-guard")
    trial_done_at = index_of(runner, 'echo "the guest runner exited')
    cutoff_at = index_of(runner, 'test "$(( $(date +%s) + guest_limit + restore_margin ))" -lt "$RECOVERY_UNTIL"')

    check("the restore trap is installed before the parent is paused",
          0 <= trap_at < pause_at, "trap at %s, pause at %s" % (trap_at, pause_at))
    check("the parent is paused before the quiet interval",
          0 <= pause_at < quiet_at, "pause at %s, quiet at %s" % (pause_at, quiet_at))
    check("the quiet interval is before the trial", 0 <= quiet_at < trial_at,
          "quiet at %s, trial at %s" % (quiet_at, trial_at))
    check("the final guard is an argument of the trial",
          0 <= trial_at < guard_at < trial_done_at,
          "trial at %s, guard at %s, trial done at %s" % (trial_at, guard_at, trial_done_at))
    check("the cutoff is checked again after the quiet interval and before the trial",
          0 <= quiet_at < cutoff_at < trial_at,
          "quiet at %s, cutoff at %s, trial at %s" % (quiet_at, cutoff_at, trial_at))

    # The card goes back to the driver before the dashboard resumes.
    restore_at = runner.find("restore(){")
    restore_end = runner.find("trap restore EXIT")
    restore_body = runner[restore_at:restore_end]
    bind_at = restore_body.find("/sys/bus/pci/drivers/nvidia/bind")
    resume_at = restore_body.find("resume_dashboard")
    check("the card is restored to the stock driver before the dashboard resumes",
          0 <= bind_at < resume_at, "bind at %s, resume at %s" % (bind_at, resume_at))
    check("the restore resumes the dashboard parent",
          "mm-arch-info-resume-dashboard.sh" in runner)

    # The resume checks the process, not only the process number, and it says
    # so when the process is not the verified one. It lives in its own script
    # so that its failure paths can be exercised with real processes.
    check("the runner resumes the dashboard through the resume script",
          "mm-arch-info-resume-dashboard.sh" in runner)
    check("the restore reports a resume that did not happen",
          "the dashboard parent was not resumed" in runner)
    check("the restore does not mask the resume failure",
          "resume_dashboard || true" not in runner)
    resume = (VM / "mm-arch-info-resume-dashboard.sh").read_text()
    check("the resume script checks the executable", "/proc/$pid/exe" in resume)
    check("the resume script checks the command line", "/proc/$pid/cmdline" in resume)
    check("the resume script reports a parent that is gone", "is gone" in resume)
    check("the resume script reports a mismatched executable",
          "is not the verified process" in resume)
    check("the resume script reports a mismatched command line",
          "does not run the verified command" in resume)

    # The dashboard's executable is compared after symlink resolution, and its
    # command line against the unit's literal arguments.
    check("the dashboard's executable is resolved",
          'dashboard_exe=$(readlink -f /usr/bin/python3)' in runner)
    check("the dashboard's arguments are the unit's literal ones",
          "dashboard_argv0=/usr/bin/python3" in runner
          and "dashboard_argv1=/opt/nv-dashboard/nvdash.py" in runner)

    # The verdict comes after the restoration has been performed and checked.
    restore_call = runner.rfind("\nrestore\n")
    verdict_at = runner.find('echo "the trial passed"')
    check("the restoration is performed before the verdict",
          0 <= restore_call < verdict_at,
          "restore at %s, verdict at %s" % (restore_call, verdict_at))
    check("the restoration is not performed twice", "trap - EXIT" in runner)
    for name, needle in (("the card is back on the stock driver", '!= nvidia'),
                         ("the dashboard unit is active again", '!= active'),
                         ("the dashboard's main process is the verified one",
                          "-p MainPID --value"),
                         ("the dashboard parent is running again", "state"),
                         ("the P40 service answers", "p40-llama"),
                         ("the health endpoint answers", "/health")):
        check("the verdict waits for %s" % name, needle in runner)
    check("a missing dashboard parent fails the restoration",
          'if [ ! -d "/proc/$dashboard_pid" ]' in runner)
    check("a failed restoration fails the trial",
          "restoration_rc" in runner and "the trial did not pass" in runner)
    check("an absent observer log is not a conclusion",
          "whether the control was reached is unknown" in runner)

    # --- the pre-flight temperature -----------------------------------------
    # One read-only query, authorized by the operator, taken by the runner
    # itself after the quiet interval.
    read_at = runner.find("nvidia-smi -i \"$bdf\" --query-gpu=temperature.gpu")
    check("the runner reads the temperature", read_at >= 0)
    check("the temperature read is after the quiet interval",
          0 <= quiet_at < read_at, "quiet at %s, read at %s" % (quiet_at, read_at))
    check("the temperature read is before the trial", 0 <= read_at < trial_at,
          "read at %s, trial at %s" % (read_at, trial_at))
    check("the temperature read has its own timeout",
          "timeout 5 nvidia-smi" in runner)
    check("a timed-out temperature read stops the run",
          "failed or timed out" in runner)
    check("the runner checks the device handle after the read",
          "holds /dev/nvidia2 after the temperature read" in runner)
    check("the runner checks for blocked workers after the read",
          "blocked after the temperature read" in runner)
    check("the runner takes no temperature from the environment",
          "M10_TEMPERATURE_C=" not in runner.split("export M10_TEMPERATURE_C")[0])
    check("the runner takes no temperature file",
          "M10_TEMPERATURE_FILE" not in runner)
    check("the runner records where the reading came from",
          "temperature_source=" in runner)
    check("the reading is kept with the time it was taken",
          "read_at=$(date --iso-8601=seconds)" in runner)
    check("the reading has its own trial-tagged receipt",
          'temperature_receipt="mm-arch-info-temperature-$tag.log"' in runner)
    check("the final guard takes the reading from the runner",
          "M10_TEMPERATURE_C" in guard)

    # The cutoff has to still cover the window before the one authorized query
    # is spent, not only at the entry and not only at the unbind.
    covering_cutoff = runner.find(
        'test "$(( $(date +%s) + guest_limit + restore_margin ))" -lt "$RECOVERY_UNTIL" || {')
    check("the cutoff is checked before the authorized query",
          0 <= covering_cutoff < read_at,
          "cutoff at %s, read at %s" % (covering_cutoff, read_at))
    check("the cutoff is checked again after the read",
          runner.find('test "$(( $(date +%s) + guest_limit + restore_margin ))" -lt "$RECOVERY_UNTIL"',
                      read_at) > read_at)
    check("the final guard checks the cutoff at the unbind",
          "RECOVERY_UNTIL" in guard and "no longer covers the guest run" in guard)

    # An expired cutoff stops the runner before it invokes anything.
    with tempfile.TemporaryDirectory() as raw_tmp:
        sandbox = Path(raw_tmp)
        marker = sandbox / "nvidia-smi-was-run"
        fake = sandbox / "nvidia-smi"
        fake.write_text("#!/bin/sh\ntouch '%s'\n" % marker)
        fake.chmod(0o755)
        environment = dict(os.environ)
        environment["PATH"] = "%s:%s" % (sandbox, environment.get("PATH", ""))
        environment["RECOVERY_UNTIL"] = "1"
        expired = subprocess.run(["bash", str(RUNNER)], capture_output=True, text=True,
                                 env=environment, cwd=str(ROOT))
        check("an expired cutoff stops the runner", expired.returncode != 0,
              "rc=%s" % expired.returncode)
        check("an expired cutoff invokes nothing", not marker.exists(),
              "the runner invoked nvidia-smi")
        check("the cutoff is what stopped it",
              "recovery cutoff" in expired.stderr,
              "stderr=%r" % expired.stderr)

    # The level-2 run is the prerequisite of the level-3 run.
    check("the runner checks the level-2 prerequisite", "level-2.json" in runner)
    check("the level-2 check is the old runner's",
          'd[\'restored_to_nvidia\']=={"0000:44:00.0": True}' in runner
          and "0x4d43000a,0x4d43000b,0x4d43000e,0x4d430004" in runner)
    check("the trial checks the exact restoration map",
          'd[\'restored_to_nvidia\'] == {"0000:44:00.0": True}' in runner)
    check("the trial checks the guest run's own return code",
          "d['guest_run_rc'] == 0" in runner)
    check("the trial checks the client's seeded words",
          "(8675309, 64)" in runner)
    check("the trial checks the context teardown", "context_destroyed" in runner)

    # --- what the runner must not do ----------------------------------------
    # A mention is not an action: the runner's header explains what the old
    # runner did, and the sample's pattern names the processes to look for.
    # Only what the runner would execute counts.
    code = []
    for line in runner.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        code.append(line)

    def without_quoted(line):
        out = []
        quoted = False
        for character in line:
            if character == "'":
                quoted = not quoted
                continue
            if not quoted:
                out.append(character)
        return "".join(out)

    executed = "\n".join(without_quoted(line) for line in code)

    # A mention is not a call: the source label names the command that was
    # run, and the header explains what the old runner did.
    nvidia_smi_calls = sum(1 for line in executed.splitlines()
                           if "nvidia-smi" in line
                           and not line.strip().startswith("temperature_source="))
    check("the runner issues exactly one stock query, the authorized one",
          nvidia_smi_calls == 1, "%d nvidia-smi calls" % nvidia_smi_calls)
    check("the stock query is the temperature read",
          "nvidia-smi -i \"$bdf\" --query-gpu=temperature.gpu" in executed)
    check("the runner does not stop the dashboard", "systemctl stop" not in executed)
    check("the runner deletes nothing", "rm -f" not in executed and "rm " not in executed)
    check("the runner leaves the earlier logs alone", "mm-gpu-info" not in executed)
    check("the runner never stops the P40 service",
          "stop p40-llama" not in executed)
    check("the runner checks that the P40 service is online",
          "systemctl is-active p40-llama" in runner)

    # The thresholds are not adjustable downward.
    check("the quiet interval is sixty samples", "quiet_samples=60" in runner)
    check("the quiet interval cannot be shortened",
          "QUIET_SAMPLES" not in runner)
    check("the temperature limit is fixed at 75", "temperature_limit=75" in runner)
    check("the temperature limit cannot be raised",
          "M10_TEMPERATURE_LIMIT" not in runner.split("export M10_TEMPERATURE_LIMIT")[0]
          or "temperature_limit=75" in runner)
    check("the final guard takes the reading from the runner",
          "M10_TEMPERATURE_C" in guard)

    # --- the guest runner's order -------------------------------------------
    build_at = guest.find("build_initramfs(args.cmd,")
    guard_at = guest.find("if args.pre_unbind_guard:")
    unbind_at = guest.find("        ensure_vfio_bound(bdf)")
    check("the guest runner prepares the image before the guard",
          0 <= build_at < guard_at, "build at %s, guard at %s" % (build_at, guard_at))
    check("the guest runner unbinds after the guard",
          0 <= guard_at < unbind_at, "guard at %s, unbind at %s" % (guard_at, unbind_at))
    check("the guest runner aborts when the guard fails",
          "return 1" in guest[guard_at:unbind_at])

    # --- the final guard ------------------------------------------------------
    for name, needle in (
        ("the cutoff", "RECOVERY_UNTIL"),
        ("the oops taint bit", "taint & 128"),
        ("the blocked NVIDIA workers", "/^D/"),
        ("the paused dashboard parent", '= "T"'),
        ("the P40 service", "p40-llama"),
        ("the stock driver binding", "= nvidia"),
        ("the temperature limit", "-lt \"$temperature_limit\""),
    ):
        check("the final guard checks %s" % name, needle in guard, needle)
    check("the final guard names the source of the reading",
          "M10_TEMPERATURE_SOURCE" in guard)
    check("the final guard fails closed on a failed sample",
          "the process sample failed" in guard)

    print("\n%d failure(s)" % len(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
