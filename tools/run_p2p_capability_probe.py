#!/usr/bin/env python3
"""Capture the PCIe peer-to-peer capability evidence for the T620 fleet.

This is the measurement half of the question "can the Tesla M10 do peer-to-peer,
and if not, is the blocker the driver or the hardware?". It runs the CUDA
driver API probe in tools/cuda_p2p_capability_probe.c and records, in one
directory, everything needed to interpret the answer later:

  * the driver health checks the protocol requires before any GPU work,
  * the topology evidence (nvidia-smi topo -m and -p2p for every capability),
  * a read-only snapshot of the ACS control register on every PLX/Broadcom
    bridge, which is the switch state that decides whether a peer request
    turns around inside the switch or is redirected up to the CPU,
  * the probe's own JSON result.

Nothing here writes to the host. The ACS snapshot is a read. The one mutating
step this project needs on the T620 - clearing the ACS redirect bits - is a
separate, explicit script (tools/t620_acs_relax.sh) with its own snapshot and
restore, because it needs root on a shared host.

Every command that opens /dev/nvidia* runs in the foreground with its own
timeout. A timeout is a stop signal, not a retry.

usage:
    tools/run_p2p_capability_probe.py --label t620-stock --devices 2,3,4,5
    tools/run_p2p_capability_probe.py --label t620-stock --bdf 0000:44:00.0
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE_SRC = ROOT / "tools" / "cuda_p2p_capability_probe.c"
PROBE_BIN = ROOT / "target" / "hardware-hello" / "cuda-p2p-capability-probe"
SELECTOR = ROOT / "tools" / "cuda_sm_selector.py"

sys.path.insert(0, str(ROOT / "tools"))
import cuda_sm_selector as sel  # noqa: E402

# The T620's idle kernel taint: PROPRIETARY_MODULE | LIVEPATCH |
# NO_MODULE_UNLOAD. The oops bit (7) and the WARN bit (8) must stay clear.
EXPECTED_IDLE_TAINT = 12289
TAINT_OOPS = 128

# PF_KTHREAD, bit 0x00200000 of the flags field in /proc/PID/stat. A task that
# carries it is a kernel thread.
PF_KTHREAD = 0x00200000


def run(cmd: str, timeout: int = 120) -> dict:
    """Run a command in the foreground with a bounded timeout."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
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
            "stdout": (exc.stdout or b"") or "",
            "stderr": (exc.stderr or b"") or "",
            "timed_out": True,
            "elapsed_s": round(time.monotonic() - started, 2),
        }
    except OSError as exc:
        return {
            "cmd": cmd,
            "rc": None,
            "stdout": "",
            "stderr": str(exc),
            "timed_out": False,
            "elapsed_s": round(time.monotonic() - started, 2),
        }


def stuck_user_tasks() -> list[str]:
    """User-space tasks that are blocked in the driver.

    The nvidia driver parks its own workers (nv_open_q, nv_queue) in D state
    by design, one set per GPU, so a D state kernel thread on its own means
    nothing. What matters is a user-space process blocked in an nvidia ioctl:
    that is a client that still holds the card open, and it is what makes a
    rebind unsafe.
    """
    stuck: list[str] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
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
            wchan = (entry / "wchan").read_text().strip()
        except OSError:
            comm, wchan = "?", "?"
        stuck.append(f"{entry.name} {comm} {wchan}")
    return sorted(stuck)


def preflight() -> dict:
    """The health checks required before any command that opens /dev/nvidia*."""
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

    stuck = stuck_user_tasks()
    checks.append(
        {
            "name": "no_stuck_driver_tasks",
            "passed": not stuck,
            "observed": stuck,
            "expected": [],
            "detail": "a user-space task blocked in an nvidia ioctl means something "
            "still holds the card open",
        }
    )

    listing = run("nvidia-smi -L")
    gpus = [line for line in listing["stdout"].splitlines() if line.strip()]
    checks.append(
        {
            "name": "gpus_present",
            "passed": listing["rc"] == 0 and len(gpus) > 0,
            "observed": len(gpus),
            "expected": "> 0",
            "detail": "the visible device count; a guest sees only the passed "
            "through GPUs, which is expected",
        }
    )

    idle = run(
        "nvidia-smi --query-gpu=index,pci.bus_id,temperature.gpu,power.draw "
        "--format=csv,noheader"
    )
    checks.append(
        {
            "name": "idle_state_recorded",
            "passed": idle["rc"] == 0 and len(idle["stdout"].splitlines()) > 0,
            "observed": idle["stdout"].strip().splitlines(),
            "expected": "one line per visible GPU",
            "detail": "recorded so the temperature after the probe can be compared "
            "against it",
        }
    )

    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def capture_topology() -> dict:
    """The topology evidence: how the driver sees the peer paths."""
    captured: dict = {}
    captured["nvidia_smi"] = run("nvidia-smi")
    captured["topo_m"] = run("nvidia-smi topo -m")
    for capability, meaning in (
        ("r", "p2p read"),
        ("w", "p2p write"),
        ("p", "p2p pcie"),
        ("a", "p2p atomics"),
    ):
        captured[f"topo_p2p_{capability}"] = run(f"nvidia-smi topo -p2p {capability}")
        captured[f"topo_p2p_{capability}"]["meaning"] = meaning
    captured["lspci_tree"] = run("lspci -tv")
    captured["lspci_broadcom"] = run("lspci -d 10b5:")
    captured["lspci_m10"] = run("lspci -d 10de:13bd:")
    captured["iommu_groups"] = run(
        "ls /sys/kernel/debug/iommu/default_groups 2>/dev/null | wc -l"
    )
    return captured


def acs_snapshot() -> dict:
    """Read the ACS control register on every PLX/Broadcom bridge.

    Read only. The ACS capability is the extended capability with id 0x000d
    (b701 in the low word). setpci's ECAP_ACS+2.w returns that capability
    header and ECAP_ACS+6.w the control register, whose low bits are:

      0x001  request redirect
      0x002  completion redirect
      0x004  P2P request redirect
      0x008  P2P completion redirect

    A bridge that redirects a peer request sends it up to the host root
    complex instead of letting the switch turn it around locally. That is the
    difference between a peer path and a path that stages through the CPU.

    The mask 0x000c (P2P request redirect + P2P completion redirect) is the
    one the m10dis reference clears, and it is the one this project clears.
    """
    result = {"read_only": True, "bridges": [], "setpci_available": bool(shutil.which("setpci"))}
    listing = run("lspci -d 10b5: -n")
    if listing["rc"] != 0:
        result["error"] = "lspci could not list Broadcom/PLX bridges"
        result["listing"] = listing
        return result

    for line in listing["stdout"].splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        bdf = parts[0]
        entry = {
            "bdf": bdf,
            "vendor": "",
            "device": "",
            "class": "",
            "acs_capability": "",
            "acs_control": "",
            "acs_control_raw": "",
        }
        dev = Path("/sys/bus/pci/devices") / bdf
        for attr, key in (("vendor", "vendor"), ("device", "device"), ("class", "class")):
            try:
                entry[key] = (dev / attr).read_text().strip()
            except OSError:
                entry[key] = ""
        if result["setpci_available"]:
            cap = run(f"setpci -s {bdf} ECAP_ACS+2.w")
            ctl = run(f"setpci -s {bdf} ECAP_ACS+6.w")
            entry["acs_capability"] = cap["stdout"].strip()
            entry["acs_control_raw"] = ctl["stdout"].strip()
            entry["acs_control"] = ctl["stdout"].strip().split()[0] if ctl["stdout"].strip() else ""
            entry["acs_capability_present"] = entry["acs_capability"].lower().startswith("b701")
            entry["p2p_redirect_cleared"] = None
            if entry["acs_capability_present"] and entry["acs_control"]:
                try:
                    value = int(entry["acs_control"], 16)
                    entry["acs_control_value"] = value
                    # 0x000c = P2P request redirect + P2P completion redirect.
                    entry["p2p_redirect_cleared"] = (value & 0x000C) == 0
                except ValueError:
                    pass
        result["bridges"].append(entry)

    return result


def build_probe() -> dict:
    """Build the probe binary. It is plain C plus dlopen, no CUDA toolkit."""
    PROBE_BIN.parent.mkdir(parents=True, exist_ok=True)
    cc = os.environ.get("CC", "cc")
    res = run(f"{cc} -O2 -Wall -Wextra {PROBE_SRC} -ldl -o {PROBE_BIN}")
    return {
        "built": res["rc"] == 0 and PROBE_BIN.exists(),
        "log": res,
        "binary": str(PROBE_BIN),
    }


def select_arch(bdf: str | None) -> dict:
    """Pick the PTX target for the card under test."""
    if not bdf:
        return {"resolved": False, "reason": "no --bdf given"}
    res = run(f"python3 {SELECTOR} --bdf {bdf}")
    target = res["stdout"].strip()
    return {
        "resolved": res["rc"] == 0 and target.startswith("sm_"),
        "bdf": bdf,
        "target": target,
        "log": res,
    }


def visible_capabilities() -> list[str]:
    """The distinct compute capabilities among the visible GPUs.

    The T620 mixes architectures: the Tesla P40s are sm_61 and the Tesla M10
    dies are sm_50. A cubin is built for one capability, so a run that covers
    the whole fleet needs one cubin per capability present, and the probe
    takes the first one each device accepts.
    """
    res = run(
        "nvidia-smi --query-gpu=compute_cap --format=csv,noheader,nounits"
    )
    caps: list[str] = []
    for line in res["stdout"].splitlines():
        cap = line.strip()
        if cap and cap not in caps:
            caps.append(cap)
    return caps


def build_cubins(targets: list[str]) -> dict:
    """Build the peer kernel cubin for each target architecture."""
    built: list[str] = []
    errors: list[dict] = []
    for target in targets:
        slug = target.replace("sm_", "sm")
        outdir = ROOT / "target" / "hardware-hello" / f"p2p-probe-{slug}"
        res = run(f"sh {ROOT}/tools/build_p2p_probe_cubin.sh {target} {outdir}")
        cubin = outdir / "cuda_p2p_peer_probe.cubin"
        if res["rc"] == 0 and cubin.exists():
            built.append(str(cubin))
        else:
            errors.append({"target": target, "log": res})
    return {"built": built, "errors": errors, "targets": targets}


def build_guest_command(probe_cmd: list[str]) -> str:
    """The probe command as the guest sees it.

    The guest shares the host's repository over 9p at /repo, so a binary built
    on the host is visible inside the guest under the same relative path. The
    guest's /tmp is a tmpfs and does not come back to the host, so the JSON is
    printed between two markers and picked out of the serial console here.
    """
    parts: list[str] = []
    for arg in probe_cmd:
        if arg.startswith(str(ROOT) + "/"):
            arg = "/repo/" + str(Path(arg).relative_to(ROOT))
        parts.append(shlex.quote(arg))
    parts += ["--out", "/tmp/p2p-probe.json"]
    inner = " ".join(parts)
    return (
        f"{inner}; echo NV_RS_P2P_JSON_BEGIN; cat /tmp/p2p-probe.json 2>/dev/null; "
        f"echo NV_RS_P2P_JSON_END"
    )


def run_guest(cmd: str, bdfs: list[str], timeout: int) -> dict:
    """Run a command inside a disposable VFIO guest with the replacement driver.

    The guest shares the host's repository over 9p at /repo, so a binary built
    on the host is visible inside it under the same relative path. The guest's
    serial console reaches this runner's stdout, so the command's output comes
    back here.
    """
    guest_runner = ROOT / "tools" / "vm" / "run_vfio_guest.py"
    argv = [sys.executable, str(guest_runner)]
    for bdf in bdfs:
        argv += ["--bdf", bdf]
    argv += [
        "--driver",
        "rust",
        "--bringup-level",
        "3",
        "--cmd",
        cmd,
        "--timeout",
        str(timeout),
    ]
    return run(" ".join(shlex.quote(a) for a in argv), timeout=timeout + 120)


def extract_marked_json(text: str, begin: str, end: str) -> dict | None:
    """Pull the JSON the guest printed between two markers."""
    start = text.find(begin)
    if start < 0:
        return None
    start = text.find("{", start)
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : index + 1])
                except json.JSONDecodeError:
                    return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Capture peer-to-peer capability evidence.",
    )
    parser.add_argument("--label", default="p2p-probe")
    parser.add_argument(
        "--bdf",
        default=None,
        help="a GPU on the card under test; selects the PTX target for the "
        "kernel stage through tools/cuda_sm_selector.py",
    )
    parser.add_argument(
        "--devices",
        default=None,
        help="comma separated CUDA device indices to test (default: all visible)",
    )
    parser.add_argument(
        "--words",
        type=int,
        default=1024 * 1024,
        help="u32 words per transfer buffer (default 1048576 = 4 MiB)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="per-command timeout in seconds (default 180)",
    )
    parser.add_argument(
        "--outdir",
        default=None,
        help="evidence directory (default reports/p2p-<label>-<timestamp>)",
    )
    parser.add_argument(
        "--no-kernel",
        action="store_true",
        help="skip the kernel stage; the copy stages still run",
    )
    parser.add_argument(
        "--guest",
        action="store_true",
        help="run the probe inside a disposable VFIO guest with the replacement "
        "driver, instead of on the host with the stock driver",
    )
    parser.add_argument(
        "--guest-bdf",
        action="append",
        default=[],
        help="PCI BDF to pass into the guest; repeatable. At least two are "
        "needed: one GPU cannot peer with itself, and the M10's four dies are "
        "separate PCI functions that must be passed in together to measure the "
        "on-card peer path.",
    )
    args = parser.parse_args()

    if args.guest and len(args.guest_bdf) < 2:
        print(
            "a peer-to-peer measurement needs at least two GPUs: one GPU cannot "
            "peer with itself. Pass two or more --guest-bdf.",
            file=sys.stderr,
        )
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    outdir = Path(args.outdir) if args.outdir else ROOT / "reports" / f"p2p-{args.label}-{stamp}"
    outdir.mkdir(parents=True, exist_ok=True)

    report: dict = {
        "label": args.label,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "host": platform.node(),
        "outdir": str(outdir),
    }

    # 1. Health. A failed check stops the run before anything opens a GPU.
    health = preflight()
    report["preflight"] = health
    (outdir / "preflight.json").write_text(json.dumps(health, indent=2))
    if not health["passed"]:
        report["result"] = "stopped: preflight failed"
        (outdir / "report.json").write_text(json.dumps(report, indent=2))
        print(f"preflight failed; nothing was opened. See {outdir}/preflight.json")
        for check in health["checks"]:
            if not check["passed"]:
                print(f"  FAIL {check['name']}: observed {check['observed']!r}")
        return 1

    # 2. Build the probe and, when the architecture is known, the cubin.
    build = build_probe()
    report["build_probe"] = build
    if not build["built"]:
        report["result"] = "stopped: the probe did not build"
        (outdir / "report.json").write_text(json.dumps(report, indent=2))
        print(f"probe build failed; see {outdir}/report.json")
        return 1

    arch = select_arch(args.bdf)
    report["arch_selection"] = arch

    cubin = {"built": [], "errors": [], "targets": []}
    if not args.no_kernel:
        # One cubin per compute capability present, so a mixed fleet is
        # covered in a single run. The capability map is the single place
        # that decides the target; it never falls back to a default.
        targets: list[str] = []
        for cap in visible_capabilities():
            try:
                target = sel.capability_to_target(cap)
            except KeyError as exc:
                report.setdefault("cubin_errors", []).append(str(exc))
                continue
            if target not in targets:
                targets.append(target)
        if arch.get("resolved") and arch["target"] not in targets:
            targets.insert(0, arch["target"])
        cubin = build_cubins(targets)
    report["build_cubin"] = cubin

    # 3. Topology and switch state, before the probe runs.
    report["topology"] = capture_topology()
    report["acs_snapshot"] = acs_snapshot()
    for name, entry in report["topology"].items():
        if isinstance(entry, dict) and "stdout" in entry:
            (outdir / f"{name}.txt").write_text(entry["stdout"])
    (outdir / "acs_snapshot.json").write_text(json.dumps(report["acs_snapshot"], indent=2))

    # 4. The probe.
    #
    #    The stock baseline runs first, on the host with the stock driver,
    #    because that is the reference the guest run is compared against and
    #    the guest takes the card away when it starts.
    probe_cmd = [str(PROBE_BIN), "--words", str(args.words), "--label", args.label]
    if args.devices:
        probe_cmd += ["--devices", args.devices]
    for path in cubin.get("built", []):
        probe_cmd += ["--cubin", path]

    stock_cmd = probe_cmd + ["--out", str(outdir / "probe-stock.json")]
    probe = run(" ".join(shlex.quote(a) for a in stock_cmd), timeout=args.timeout)
    report["probe_stock"] = probe
    (outdir / "probe-stock.stderr.txt").write_text(probe["stderr"])

    probe_json: dict = {}
    stock_file = outdir / "probe-stock.json"
    if stock_file.exists():
        try:
            probe_json = json.loads(stock_file.read_text())
        except json.JSONDecodeError:
            probe_json = {"parse_error": True}
    report["probe_result"] = probe_json

    # 4b. The same probe with the replacement driver, inside a disposable
    #     guest. At least two GPUs are passed in: one GPU cannot peer with
    #     itself, and the M10's four dies are separate PCI functions.
    if args.guest:
        guest_cmd = build_guest_command(probe_cmd)
        report["guest_cmd"] = guest_cmd
        guest = run_guest(guest_cmd, args.guest_bdf, args.timeout)
        report["guest"] = guest
        (outdir / "guest-console.log").write_text(guest["stdout"])
        guest_json = extract_marked_json(
            guest["stdout"], "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END"
        )
        if guest_json is not None:
            (outdir / "probe-guest.json").write_text(json.dumps(guest_json, indent=2))
        report["probe_guest_result"] = guest_json or {}
        if guest["timed_out"]:
            print("  THE GUEST RUN TIMED OUT. Treat that as a stop signal, not a retry.")

    # 5. The temperature after the probe, so the thermal cost is on record.
    report["post_state"] = run(
        "nvidia-smi --query-gpu=index,pci.bus_id,temperature.gpu,power.draw "
        "--format=csv,noheader"
    )
    (outdir / "post_state.txt").write_text(report["post_state"]["stdout"])

    report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    report["result"] = "ok" if probe["rc"] == 0 else f"probe rc={probe['rc']}"
    (outdir / "report.json").write_text(json.dumps(report, indent=2))

    print(f"evidence written to {outdir}")
    if probe_json.get("summary"):
        summary = probe_json["summary"]
        print("  stock driver (host)")
        print(
            "    pairs tested                    : {ordered_pairs_tested}".format(**summary)
        )
        print(
            "    cuDeviceCanAccessPeer says yes  : {pairs_reporting_can_access_peer}".format(
                **summary
            )
        )
        print(
            "    cuCtxEnablePeerAccess succeeded : {pairs_where_peer_access_was_enabled}".format(
                **summary
            )
        )
        print(
            "    peer copy content verified      : {pairs_with_verified_peer_copy}".format(
                **summary
            )
        )
        if probe_json.get("devices_with_a_usable_cubin", 0) > 0:
            print(
                "    kernel peer access verified     : {pairs_with_verified_kernel_peer_access} "
                "of {pairs_with_kernel_peer_test_run}".format(**summary)
            )
        else:
            print("    kernel stage                    : not measured "
                  f"(cubins built: {len(cubin.get('built', []))})")
    guest_json = report.get("probe_guest_result") or {}
    if guest_json.get("summary"):
        gs = guest_json["summary"]
        print("  replacement driver (guest)")
        print("    pairs tested                    : {ordered_pairs_tested}".format(**gs))
        print(
            "    cuDeviceCanAccessPeer says yes  : {pairs_reporting_can_access_peer}".format(
                **gs
            )
        )
        print(
            "    cuCtxEnablePeerAccess succeeded : {pairs_where_peer_access_was_enabled}".format(
                **gs
            )
        )
        print(
            "    peer copy content verified      : {pairs_with_verified_peer_copy}".format(
                **gs
            )
        )
        print(
            "    kernel peer access verified     : {pairs_with_verified_kernel_peer_access} "
            "of {pairs_with_kernel_peer_test_run}".format(**gs)
        )
    if probe["timed_out"]:
        print("  THE PROBE TIMED OUT. Treat that as a stop signal, not a retry.")
    return 0 if probe["rc"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
