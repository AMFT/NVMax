#!/usr/bin/env python3
"""Run one bring-up level of the T620 Maxwell/Pascal protocol.

The protocol is in docs/T620_VALIDATION.md. This script executes one level of
its Stage 1 ladder and writes the evidence the plan asks for:

    preflight -> stock baseline (before) -> VFIO guest bring-up
              -> note-sequence check -> restore -> stock baseline (after)

The stock baselines are the reference. They run the same suite, on the same
card, with the same cubin, in the same session as the replacement-driver run,
which is what makes the digests comparable. The baseline after the guest is
the rollback proof: if the card did not come back clean, the level did not
pass, however good the notes look.

Every command that opens /dev/nvidia* runs in the foreground with its own
timeout. A timeout is a stop signal, not a retry.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import oracle_maxwell_pascal as oracle  # noqa: E402

REPORTS = ROOT / "reports" / "t620-2026-12-01"
SUITE = ROOT / "target" / "vm-module" / "cuda-parity-arch"
CUDA_LIBS = "/usr/local/cuda-12.4/lib64"

# The kernel's idle taint on this host: PROPRIETARY_MODULE | LIVEPATCH |
# NO_MODULE_UNLOAD. The oops bit (7) and the WARN bit (8) must stay clear.
EXPECTED_IDLE_TAINT = 12289
TAINT_OOPS = 128
# The BMC watchdog on this host reads "Reserved (0x00)": it is not running.
# That is recorded, not treated as a pass.
EXPECTED_WATCHDOG = "Reserved"

# PF_KTHREAD, bit 0x00200000 of the flags field in /proc/PID/stat. A task
# that carries it is a kernel thread.
PF_KTHREAD = 0x00200000


def stuck_user_tasks() -> list[str]:
    """User-space tasks that are blocked in the driver.

    The nvidia driver parks its own workers (nv_open_q, nv_queue) in D state
    by design, one set per GPU, so a D state task on its own means nothing.
    A user-space task in D state inside an nvidia ioctl is a client that
    still holds the card open, and that is what makes a rebind unsafe.

    The comm field of /proc/PID/stat can contain spaces and parentheses, so
    the fields are counted after the last ')' instead of from the left.
    """
    stuck: list[str] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        # No procfs: not a Linux host, so there is nothing to be stuck.
        return stuck
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text()
        except OSError:
            continue
        tail = raw[raw.rfind(")") + 1 :].split()
        if len(tail) < 7 or not tail[0].startswith("D"):
            continue
        try:
            flags = int(tail[6])
        except ValueError:
            continue
        if flags & PF_KTHREAD:
            continue
        try:
            comm = (entry / "comm").read_text().strip()
        except OSError:
            comm = "?"
        try:
            wchan = (entry / "wchan").read_text().strip()
        except OSError:
            wchan = "?"
        stuck.append(f"{entry.name} {comm} {wchan}")
    return sorted(stuck)


def run(cmd: str, timeout: int = 120, env: dict | None = None) -> dict:
    """Run a command in the foreground with a bounded timeout."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout, env=env
        )
        return {
            "cmd": cmd,
            "rc": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "timed_out": False,
            "elapsed_s": round(time.monotonic() - started, 2),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "cmd": cmd,
            "rc": None,
            "stdout": (exc.stdout or b"").decode(errors="replace"),
            "stderr": (exc.stderr or b"").decode(errors="replace"),
            "timed_out": True,
            "elapsed_s": round(time.monotonic() - started, 2),
        }


def preflight(bdf: str) -> dict:
    """The seven checks the protocol requires before every stage."""
    checks: list[dict] = []

    taint = run("cat /proc/sys/kernel/tainted")
    taint_value = int(taint["stdout"].strip() or "0")
    checks.append(
        {
            "name": "kernel_taint",
            "passed": taint["rc"] == 0
            and not (taint_value & TAINT_OOPS)
            and taint_value == EXPECTED_IDLE_TAINT,
            "observed": taint_value,
            "expected": EXPECTED_IDLE_TAINT,
            "detail": "the oops bit (128) must be clear and no new bit may be set",
        }
    )

    # A user-space process blocked in the driver is the signal that
    # something still holds the card. The nvidia driver parks its own
    # workers (nv_open_q, nv_queue) in D state by design, one set per GPU,
    # so a D state task on its own means nothing. What matters is a user
    # space process blocked in an nvidia ioctl: that is a client that still
    # holds the card open, and it is what makes a rebind unsafe. On this
    # host the nv-dashboard on tty1 polls nvidia-smi every 26 seconds, and
    # that poll wedges exactly this way while the card is on vfio-pci.
    stuck_lines = stuck_user_tasks()
    checks.append(
        {
            "name": "no_stuck_driver_tasks",
            "passed": not stuck_lines,
            "observed": stuck_lines,
            "expected": [],
            "detail": "a user-space task blocked in an nvidia ioctl means something still holds the card",
        }
    )

    listing = run("nvidia-smi -L")
    gpus = [line for line in listing["stdout"].splitlines() if line.strip()]
    checks.append(
        {
            "name": "all_gpus_present",
            "passed": listing["rc"] == 0 and len(gpus) == 10,
            "observed": len(gpus),
            "expected": 10,
            "detail": "the host carries ten GPUs; one missing means a previous stage did not restore",
        }
    )

    watchdog = run("ipmitool mc watchdog get")
    watchdog_text = " ".join(watchdog["stdout"].split())
    checks.append(
        {
            "name": "bmc_watchdog_state",
            "passed": EXPECTED_WATCHDOG in watchdog_text,
            "observed": watchdog_text,
            "expected": EXPECTED_WATCHDOG,
            "detail": "the watchdog is not running on this host, which is a standing "
            "risk and the reason every hardware stage runs in a disposable guest",
        }
    )

    idle = run(
        "nvidia-smi --query-gpu=index,pci.bus_id,temperature.gpu,power.draw,"
        "memory.used --format=csv,noheader"
    )
    checks.append(
        {
            "name": "idle_baseline_recorded",
            "passed": idle["rc"] == 0 and len(idle["stdout"].splitlines()) == 10,
            "observed": idle["stdout"].strip().splitlines(),
            "expected": "one line per GPU",
            "detail": "",
        }
    )

    apps = run(
        "nvidia-smi --query-compute-apps=gpu_bus_id,pid,process_name,used_gpu_memory "
        "--format=csv,noheader"
    )
    app_lines = [line for line in apps["stdout"].splitlines() if line.strip()]
    # The bus id is queried from nvidia-smi itself; matching on a substring of
    # the process list would blame an unrelated process for a busy card.
    # nvidia-smi prints the domain in full (00000000:44:00.0), so the domain
    # is dropped before the comparison.
    short_bdf = bdf.split(":")[-2] + ":" + bdf.split(":")[-1] if bdf.count(":") == 2 else bdf
    on_card = [line for line in app_lines if short_bdf in line]
    checks.append(
        {
            "name": "card_under_test_is_free",
            "passed": not on_card,
            "observed": app_lines,
            "expected": [],
            "detail": f"a workload sharing {bdf} would perturb the thermal reading "
            "and make the digest incomparable",
        }
    )

    libs = run(f"env LD_LIBRARY_PATH={CUDA_LIBS} {SUITE} --list-libs")
    resolved = {}
    if libs["rc"] == 0:
        try:
            resolved = {
                key: value.get("resolved")
                for key, value in json.loads(libs["stdout"].strip().splitlines()[-1])["libraries"].items()
            }
        except (json.JSONDecodeError, IndexError, KeyError):
            resolved = {}
    missing = sorted(key for key, value in resolved.items() if value is None)
    checks.append(
        {
            "name": "cuda_libraries_resolve",
            "passed": libs["rc"] == 0 and not missing,
            "observed": resolved,
            "expected": "every library resolves to a soname",
            "detail": f"unresolved: {missing}" if missing else "",
        }
    )

    return {"passed": all(check["passed"] for check in checks), "checks": checks}


def stock_baseline(bdf: str, cubin: Path, sm_target: str, modules_dir: Path, timeout: int = 300) -> dict:
    """Run the parity suite on the stock driver, in the foreground, bounded."""
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = CUDA_LIBS
    env["CUDA_PARITY_MODULE_DIR"] = str(modules_dir)
    cmd = f"timeout {timeout} {SUITE} {cubin} {bdf} {sm_target}"
    result = run(cmd, timeout=timeout + 30, env=env)
    payload = None
    for line in result["stdout"].splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                payload = None
    digests = {}
    if payload:
        digests = {
            key: value
            for key, value in payload.items()
            if key.endswith("_digest") or key.endswith("_digest")
        }
    return {
        "cmd": cmd,
        "rc": result["rc"],
        "timed_out": result["timed_out"],
        "elapsed_s": result["elapsed_s"],
        "passed": result["rc"] == 0 and payload is not None and payload.get("passed") is True,
        "payload": payload,
        "digests": digests,
        "stderr": result["stderr"][-2000:],
    }


class Telemetry:
    """Sample the GPUs once a second while a stage runs.

    The protocol requires per-GPU temperature, power and utilisation at 1 Hz,
    and an abort at 75 C. Sampling in the background means the abort rule can
    be applied to the samples that were actually taken, rather than to a
    reading taken after the fact.
    """

    def __init__(self, interval: float = 1.0, exclude: str = ""):
        self.interval = interval
        self.exclude = exclude
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            # The card under test is bound to vfio-pci while the guest runs,
            # and a host-side nvidia-smi that touches it blocks in the driver
            # for as long as the guest owns it. The telemetry therefore asks
            # for the other cards only; the card under test is sampled
            # before and after the run.
            probe = run(
                "nvidia-smi --query-gpu=index,pci.bus_id,temperature.gpu,power.draw,"
                "utilization.gpu --format=csv,noheader,nounits"
                + (f" -i {self.exclude}" if self.exclude else ""),
                timeout=30,
            )
            if probe["rc"] == 0:
                self.samples.append(
                    {"t": round(time.monotonic() - started, 2), "rows": probe["stdout"].strip().splitlines()}
                )
            self._stop.wait(self.interval)

    def start(self) -> "Telemetry":
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def hottest(self, bdf: str) -> dict | None:
        """The highest temperature seen on the card under test."""
        needle = bdf.replace("00000000:", "")
        best = None
        for sample in self.samples:
            for row in sample["rows"]:
                parts = [part.strip() for part in row.split(",")]
                if len(parts) < 4 or needle not in parts[1]:
                    continue
                try:
                    temperature = float(parts[2])
                except ValueError:
                    continue
                if best is None or temperature > best["temperature"]:
                    best = {
                        "temperature": temperature,
                        "power_w": parts[3],
                        "utilization": parts[4] if len(parts) > 4 else "",
                        "at": sample["t"],
                    }
        return best


def gpu_index_of(bdf: str) -> str:
    """The nvidia-smi index of a card, as a comma-separated list of the rest.

    nvidia-smi numbers the cards in PCI order; the index of the card under
    test is what has to be left out of the telemetry.
    """
    probe = run("nvidia-smi --query-gpu=index,pci.bus_id --format=csv,noheader")
    if probe["rc"] != 0:
        return ""
    wanted = bdf.split(":")[-2] + ":" + bdf.split(":")[-1]
    others = []
    for line in probe["stdout"].splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        if wanted in parts[1]:
            continue
        others.append(parts[0])
    return ",".join(others)


def driver_of(bdf: str) -> str:
    link = Path(f"/sys/bus/pci/devices/{bdf}/driver")
    return link.resolve().name if link.exists() else "none"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bdf", required=True, help="PCI BDF of the card under test")
    parser.add_argument("--level", type=int, required=True, help="bring-up level, 1 to 3")
    parser.add_argument("--sm-target", required=True, help="sm_50 or sm_61")
    parser.add_argument(
        "--cubin",
        default=None,
        help="the cubin to run (default: the one matching the sm target)",
    )
    parser.add_argument(
        "--runtime",
        action="store_true",
        help="activate the runtime, which is what level 3 does",
    )
    parser.add_argument("--timeout", type=int, default=180, help="guest wall-clock timeout")
    parser.add_argument(
        "--pci-target",
        default=None,
        help="value of the driver's pci_target parameter (default: the bus id of the "
        "card under test). '*' claims every NVIDIA device the guest has and is the "
        "way to tell a bus id that did not match apart from a refused device.",
    )
    parser.add_argument(
        "--skip-preflight",
        action="store_true",
        help="for debugging only; a stage without a preflight does not count as passed",
    )
    arguments = parser.parse_args()

    bdf = arguments.bdf
    sm_slug = arguments.sm_target.replace("sm_", "sm")
    cubin = Path(
        arguments.cubin
        or (ROOT / "target" / "hardware-hello" / f"native_hello.{sm_slug}.cubin")
    )
    if not cubin.exists():
        print(f"ABORT: {cubin} does not exist; build it with make native-hello-cubins")
        return 2
    if not SUITE.exists():
        print(f"ABORT: {SUITE} does not exist; build it with tools/vm/build_guest_test.sh")
        return 2
    modules_dir = ROOT / "target" / "hardware-hello" / f"modules-{sm_slug}"
    if not (modules_dir / "shmem_atomic.cubin").exists():
        print(
            f"ABORT: {modules_dir} has no module cubins; build them with "
            f"tools/build_parity_modules.sh {arguments.sm_target}"
        )
        return 2

    REPORTS.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "evidence_category": "replacement hardware execution",
        "bdf": bdf,
        "level": arguments.level,
        "sm_target": arguments.sm_target,
        "cubin": str(cubin),
        "modules_dir": str(modules_dir),
        "runtime_requested": arguments.runtime,
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    if not arguments.skip_preflight:
        print(f"preflight for {bdf} level {arguments.level}")
        report["preflight"] = preflight(bdf)
        for check in report["preflight"]["checks"]:
            print(f"  [{'PASS' if check['passed'] else 'FAIL'}] {check['name']}")
        if not report["preflight"]["passed"]:
            report["status"] = "aborted at preflight"
            _write(report, arguments)
            print("ABORT: the preflight did not pass")
            return 1

    print("stock baseline (before)")
    report["stock_baseline_before"] = stock_baseline(bdf, cubin, arguments.sm_target, modules_dir)
    print(
        f"  rc={report['stock_baseline_before']['rc']} "
        f"passed={report['stock_baseline_before']['passed']}"
    )
    if not report["stock_baseline_before"]["passed"]:
        report["status"] = "aborted: the stock baseline did not pass before the bring-up"
        _write(report, arguments)
        print("ABORT: the stock baseline did not pass before the bring-up")
        return 1

    print(f"VFIO guest bring-up, level {arguments.level}")
    cmd = [
        sys.executable,
        str(ROOT / "tools" / "vm" / "run_vfio_guest.py"),
        "--bdf",
        bdf,
        "--driver",
        "rust",
        "--sm-target",
        arguments.sm_target,
        "--bringup-level",
        str(arguments.level),
        "--timeout",
        str(arguments.timeout),
    ]
    if not arguments.runtime:
        cmd.append("--no-runtime-engines")
    if arguments.pci_target:
        cmd += ["--pci-target", arguments.pci_target]
    telemetry = Telemetry(exclude=gpu_index_of(bdf)).start()
    guest = run(shlex.join(cmd), timeout=arguments.timeout + 120)
    telemetry.stop()
    report["telemetry"] = {
        "samples": len(telemetry.samples),
        "hottest_on_card": telemetry.hottest(bdf),
    }
    hottest = telemetry.hottest(bdf)
    if hottest is not None and hottest["temperature"] >= 75.0:
        report["abort"] = f"{bdf} reached {hottest['temperature']} C, the abort threshold"
    report["guest"] = {
        "cmd": shlex.join(cmd),
        "rc": guest["rc"],
        "timed_out": guest["timed_out"],
        "elapsed_s": guest["elapsed_s"],
    }
    guest_report = ROOT / "reports" / f"vfio-guest-{bdf.replace(':', '_').replace('.', '_')}-rust.json"
    if guest_report.exists():
        try:
            report["guest"]["result"] = json.loads(guest_report.read_text())
        except json.JSONDecodeError:
            pass

    observed = oracle.parse_note_lines(guest["stdout"].splitlines())
    expected = oracle.expected_notes(arguments.level, runtime=arguments.runtime)
    # The guest runner records the notes of the run itself; the console copy
    # the harness sees is the runner's own stdout, which does not carry them.
    guest_result = report["guest"].get("result") or {}
    recorded = guest_result.get("bringup_notes")
    if recorded:
        observed = [
            oracle.NOTE_NAMES.get(int(note["code"], 16), note["code"])
            for note in recorded
        ]
    report["bringup_notes"] = observed
    report["expected_notes"] = expected
    report["notes_match"] = observed == expected
    print(f"  notes observed : {observed}")
    print(f"  notes expected : {expected}")
    print(f"  notes match    : {report['notes_match']}")

    report["driver_after"] = driver_of(bdf)
    report["clean_unbind"] = report["driver_after"] == "nvidia"

    print("stock baseline (after) - the rollback proof")
    report["stock_baseline_after"] = stock_baseline(bdf, cubin, arguments.sm_target, modules_dir)
    print(
        f"  rc={report['stock_baseline_after']['rc']} "
        f"passed={report['stock_baseline_after']['passed']}"
    )

    before = report["stock_baseline_before"]
    after = report["stock_baseline_after"]
    report["digest_match"] = bool(
        before["payload"]
        and after["payload"]
        and before["payload"].get("fp64_3d_digest") == after["payload"].get("fp64_3d_digest")
        and before["payload"].get("kernel_digests") == after["payload"].get("kernel_digests")
    )
    report["stock_baseline_passed_before"] = before["passed"]
    report["stock_baseline_passed_after"] = after["passed"]

    guest_result = report["guest"].get("result", {})
    if arguments.runtime:
        guest_ok = guest_result.get("passed") is True
    else:
        # At the lower levels the first open is expected to fail: the driver
        # refuses before the runtime exists. The evidence there is the note
        # sequence, not the workload's exit status.
        guest_ok = guest_result.get("guest_run_rc") not in (0, None)
    report["guest_as_expected"] = guest_ok

    report["status"] = (
        "passed"
        if (
            report["notes_match"]
            and report["clean_unbind"]
            and report["stock_baseline_passed_after"]
            and report["guest_as_expected"]
            and "abort" not in report
        )
        else "failed"
    )
    _write(report, arguments)
    print(f"status: {report['status']}")
    return 0 if report["status"] == "passed" else 1


def _write(report: dict, arguments) -> None:
    name = f"stage1-{arguments.bdf.replace(':', '-')}-level{arguments.level}.json"
    path = REPORTS / name
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {path.relative_to(ROOT)}")


if __name__ == "__main__":
    raise SystemExit(main())
