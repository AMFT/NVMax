#!/usr/bin/env python3
"""Offline tests for the paired diagnostic (rev 2: identical stock sampler).

Real artifacts: stock run 140210 (client log, mmiotrace writes), the 148a29c
short-timeout runner, console and client strace. Synthetic standalone logs use
the exact stock sampler output format, including lines cut short mid-sample.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
COORD = HERE.parent
sys.path.insert(0, str(HERE))
import prepare  # noqa: E402
import summarize_paired as sp  # noqa: E402

STOCK = COORD / "stock-flush-comparison"
STOCK_CLIENT = STOCK / "flush-stock-20261204-140210-3651745.client"
STOCK_WRITES = STOCK / "flush-stock-20261204-140210-3651745.writes"
SHORTFB = COORD / "phase1-traces/runner-shortfb.sh"
CONSOLE_148 = COORD / "phase1-traces/pci-check-level-3-20261204-130849-3600443.log"
TRACE_148 = COORD / "phase1-traces/pci-check-cuda-20261204-130849-3600443.trace"
CUDA_148 = COORD / "phase1-traces/pci-check-cuda-20261204-130849-3600443.log"

SEQ = [("cuInit", []), ("cuDriverGetVersion", []), ("cuDeviceGetByPCIBusId", []),
       ("cuCtxCreate", ["after_context"]), ("cuModuleLoad", []), ("cuModuleGetFunction", []),
       ("cuMemAlloc", []), ("cuMemsetD8", []),
       ("cuLaunchKernel", ["before_launch", "after_launch"]),
       ("cuCtxSynchronize", ["before_sync", "after_sync"]),
       ("cuMemcpyDtoH", ["after_download"])]


def line(phase, command=0x0507, flush="00048800", u0=("10053005", "00000033", "10053005"),
         u1=("00102010", "00000058", "00102010"), bar=True):
    """Exactly what stock sample.c prints."""
    head = f"STOCK phase={phase} command_ok=1 command={command:04x}"
    if not bar:
        return head + " bar_unavailable"
    return head + f" flush={flush} unit0={'/'.join(u0)} unit1={'/'.join(u1)}"


def standalone(command=0x0002, flush="00000000", cut=None, cut_at=None, **kw):
    """148a29c-shaped client log: cuMemFree entered, never returned.
    cut=phase stops the log inside that phase's sample, after field cut_at."""
    out = []
    for api, phases in SEQ:
        out.append(f"cuda enter {api}")
        for p in phases:
            full = line(p, command, flush, **kw)
            if p == cut:
                keep = {"header": 4, "flush": 5, "unit0": 6, "unit1": 7}[cut_at]  # one fprintf each
                return "\n".join(out) + "\n" + " ".join(full.split(" ")[:keep])
            out.append(full)
        out.append(f"cuda return {api} status=0")
    out.append("cuda enter cuMemFree")
    return "\n".join(out) + "\n"


def trace(markers=6, start=100.0, end=None, signal=None, resource="5", mmap="0x7f0000000000"):
    """A minimal strace -f -yy -ttt for the leader pid 263."""
    t = start
    rows = [f"263   {t:.6f} openat(AT_FDCWD</>, \"/repo/gm107-context-call-observer.so\", "
            "O_RDONLY|O_CLOEXEC) = 3</repo/gm107-context-call-observer.so> <0.000100>"]
    t += 2.0
    if resource.isdigit():
        rows.append(f"263   {t:.6f} openat(AT_FDCWD</>, \"/sys/bus/pci/devices/0000:01:00.0/"
                    f"resource0\", O_RDONLY|O_SYNC) = {resource}</sys/devices/pci0000:00/"
                    "0000:00:02.0/0000:01:00.0/resource0> <0.000050>")
        rows.append(f"263   {t + 0.0001:.6f} mmap(NULL, 1052672, PROT_READ, MAP_SHARED, "
                    f"{resource}</sys/devices/pci0000:00/0000:00:02.0/0000:01:00.0/resource0>, 0)"
                    f" = {mmap} <0.000040>")
    else:
        rows.append(f"263   {t:.6f} openat(AT_FDCWD</>, \"/sys/bus/pci/devices/0000:01:00.0/"
                    f"resource0\", O_RDONLY|O_SYNC) = -1 {resource} (Permission denied) <0.00005>")
    for i in range(markers):
        t += 0.01
        rows.append(f"263   {t:.6f} openat(AT_FDCWD</>, \"/sys/kernel/tracing/trace_marker\", "
                    "O_WRONLY) = -1 ENOENT (No such file or directory) <0.000010>")
    if signal:
        t += 0.001
        rows.append(f"263   {t:.6f} --- {signal} {{si_signo={signal}, si_code=BUS_ADRERR, "
                    "si_addr=0x7f0000100c10} ---")
        rows.append(f"263   {t + 0.001:.6f} +++ killed by {signal} (core dumped) +++")
    elif end:
        rows.append(f"263   {end:.6f} +++ exited with 1 +++")
    return "\n".join(rows) + "\n"


def run(stock_text, standalone_text, config=None, console=None, trace_text=None):
    stock = sp.side(stock_text, None, STOCK_WRITES.read_text())
    side = sp.side(standalone_text, config, None, console, trace_text)
    return stock, side, sp.pair(stock, side)


class Stock(unittest.TestCase):
    def setUp(self):
        self.s = sp.side(STOCK_CLIENT.read_text(), None, STOCK_WRITES.read_text())

    def test_six_phases_and_api_boundaries(self):
        self.assertEqual(self.s["phases"], sp.PHASES)
        self.assertEqual(self.s["phase_inside_api"], {
            "after_context": "cuCtxCreate", "before_launch": "cuLaunchKernel",
            "after_launch": "cuLaunchKernel", "before_sync": "cuCtxSynchronize",
            "after_sync": "cuCtxSynchronize", "after_download": "cuMemcpyDtoH"})
        self.assertEqual(self.s["unreturned_api"], [])

    def test_bus_master_and_no_failed_reads(self):
        self.assertTrue(all(v["bus_master"] for v in self.s["bus_master"]["per_phase"].values()))
        self.assertEqual(self.s["failed_reads"], [])

    def test_flush_written_but_ownership_unproven(self):
        f = self.s["flush"]
        self.assertEqual((f["value"], f["page_addresses"], f["stable_across_phases"]),
                         ("nonzero", ["0x4880000"], True))
        self.assertEqual(f["ownership"], "unproven")
        self.assertTrue(any("5 write(s)" in e and "not who allocated" in e for e in f["evidence"]))

    def test_gp_get_progress_matches_queue(self):
        g = self.s["pbdma_gp_get"]
        self.assertEqual([x["gp_get"] for x in g["unit0/ch5"]["samples"]],
                         ["0x33", "0x37", "0x38", "0x38", "0x38", "0x38"])
        self.assertTrue(g["unit1/ch16"]["changed"])

    def test_stock_phase_span_from_markers(self):
        marks = [float(m) for m in re.findall(r"MARK ([0-9.]+) STOCK_PHASE_",
                                              STOCK_WRITES.read_text())]
        self.assertEqual(len(marks), 6)
        self.assertLess(marks[-1] - marks[0], 0.05)


class Standalone(unittest.TestCase):
    def test_bus_master_clear_decides(self):
        _, side, paired = run(STOCK_CLIENT.read_text(), standalone(command=0x0002), trace_text=trace())
        self.assertFalse(side["bus_master"]["per_phase"]["after_context"]["bus_master"])
        self.assertIn("bus master clear", paired["decision"])
        self.assertEqual(paired["api_mismatch_phases"], [])
        self.assertEqual(side["unreturned_api"], ["cuMemFree"])
        self.assertTrue(side["samples"]["marker_count_matches"])

    def test_memory_off_reads_are_not_device_values(self):
        # stock sample.c reads BAR0 even with memory decode off; classify outside
        _, side, paired = run(STOCK_CLIENT.read_text(), standalone(command=0x0000, flush="ffffffff"))
        self.assertTrue(all(r["kind"] == "not-device" for r in side["failed_reads"]))
        self.assertEqual(side["flush"]["value"], "unread")
        self.assertEqual(side["pbdma_gp_get"], {})

    def test_master_set_flush_zero(self):
        _, side, paired = run(STOCK_CLIENT.read_text(), standalone(command=0x0507))
        self.assertEqual(side["flush"]["value"], "zero")
        self.assertIn("flush-page trial", paired["decision"])

    def test_nonzero_flush_is_not_ownership(self):
        console = "nvidia_rs 0000:01:00.0: Maxwell UVM table bytes=65536 device_address=0x0000000004880000\n"
        _, side, paired = run(STOCK_CLIENT.read_text(), standalone(command=0x0507, flush="00048800"),
                              console=console)
        f = side["flush"]
        self.assertEqual((f["value"], f["ownership"], f["lifetime"]), ("nonzero", "unproven", "unknown"))
        self.assertTrue(any("Maxwell UVM table" in x for x in f["not_established"]))
        self.assertTrue(any("origin is unknown" in x for x in f["not_established"]))
        self.assertIn("ownership unproven", paired["decision"])

    def test_real_148a29c_console_flags_alias(self):
        _, side, _ = run(STOCK_CLIENT.read_text(), standalone(command=0x0507, flush="00048800"),
                         console=CONSOLE_148.read_text(errors="replace"))
        self.assertTrue(any("0x4880000" in x for x in side["flush"]["not_established"]))

    def test_error_words_listed_and_excluded(self):
        text = standalone(command=0x0507, u0=("10053005", "bad0fb57", "10053005"),
                          u1=("ffffffff", "00000058", "ffffffff"))
        _, side, _ = run(STOCK_CLIENT.read_text(), text)
        kinds = {(r["read"], r["kind"]) for r in side["failed_reads"]}
        self.assertIn(("unit0.gp_get", "pri-error"), kinds)
        self.assertIn(("unit1.status_before", "all-ones"), kinds)
        self.assertEqual(side["pbdma_gp_get"], {})

    def test_bar_unavailable_from_line_and_trace(self):
        text = standalone(command=0x0507, bar=False)
        _, side, paired = run(STOCK_CLIENT.read_text(), text, trace_text=trace(resource="EACCES"))
        self.assertEqual(side["trace"]["resource0"]["errno"], "EACCES")
        self.assertIsNone(side["trace"]["mmap"])
        self.assertEqual(side["flush"]["value"], "unread")
        self.assertIn("incomplete", paired["decision"])

    def test_mmap_result_recorded(self):
        _, side, _ = run(STOCK_CLIENT.read_text(), standalone(), trace_text=trace())
        self.assertEqual(side["trace"]["mmap"]["result"], "0x7f0000000000")


class PartialResults(unittest.TestCase):
    def test_cut_after_header_names_flush_read_fault(self):
        text = standalone(command=0x0507, cut="before_sync", cut_at="header")
        _, side, paired = run(STOCK_CLIENT.read_text(), text,
                              trace_text=trace(markers=3, signal="SIGBUS"))
        st = side["samples"]
        self.assertEqual(st["per_phase"]["before_sync"],
                         {"status": "cut-short", "pending_read": "flush 0x100c10"})
        self.assertEqual(st["per_phase"]["after_download"]["status"], "not-reached")
        self.assertEqual(st["cut_short_cause"], "fault signal during the sampler's BAR read")
        self.assertTrue(st["marker_count_matches"])
        self.assertEqual(paired["standalone_missing_phases"], ["before_sync", "after_sync",
                                                               "after_download"])

    def test_cut_after_unit0_without_signal_is_unreturned_read(self):
        text = standalone(command=0x0507, cut="after_context", cut_at="unit0")
        _, side, _ = run(STOCK_CLIENT.read_text(), text, trace_text=trace(markers=0))
        st = side["samples"]
        self.assertIn("unit1", st["per_phase"]["after_context"]["pending_read"])
        self.assertIn("never returned", st["cut_short_cause"])
        self.assertEqual(st["open_api_at_end"], ["cuCtxCreate"])
        # the partial sample's values are still reported, and only for printed fields
        self.assertEqual(side["flush"]["value"], "zero")

    def test_complete_line_then_more_output_is_not_cut(self):
        _, side, _ = run(STOCK_CLIENT.read_text(), standalone(command=0x0507))
        self.assertTrue(all(v["status"] == "complete" for p, v in
                            side["samples"]["per_phase"].items()))

    def test_marker_times_give_phase_span(self):
        _, side, _ = run(STOCK_CLIENT.read_text(), standalone(), trace_text=trace(markers=6))
        self.assertEqual(side["samples"]["phase_span_s"], 0.05)
        self.assertIsNotNone(side["samples"]["per_phase"]["after_download"]["t"])

    def test_client_rc_from_config(self):
        config = ("PAIRED config phase=before_client command=0002 driver=nvidia_rs uptime=9.1\n"
                  "PAIRED config phase=after_client command=unreadable driver=nvidia_rs uptime=40.0\n"
                  "PAIRED client rc=143 uptime=40.1\n")
        _, side, _ = run(STOCK_CLIENT.read_text(), standalone(), config=config)
        self.assertEqual(side["samples"]["client_rc"], 143)
        snaps = side["bus_master"]["config_snapshots"]
        self.assertFalse(snaps["before_client"]["bus_master"])
        self.assertIsNone(snaps["after_client"]["command"])


class Real148a29c(unittest.TestCase):
    """The archived standalone run: no sampler, so the trace has no markers."""

    def test_inner_timeout_did_not_end_client(self):
        t = sp.parse_trace(TRACE_148.read_text())
        self.assertEqual(t["span_s"], 33.432)
        self.assertIsNone(t["end"]["t"])
        self.assertFalse(t["inner_timeout_ended_client"])
        self.assertEqual((t["markers"], t["signals"], t["resource0"]), ([], [], None))

    def test_client_log_without_sampler(self):
        s = sp.side(CUDA_148.read_text(errors="replace"), trace_text=TRACE_148.read_text())
        self.assertEqual(s["unreturned_api"], ["cuMemFree"])
        self.assertTrue(all(v["status"] == "not-reached" for v in s["samples"]["per_phase"].values()))
        self.assertTrue(s["samples"]["marker_count_matches"])


class Prepare(unittest.TestCase):
    def test_only_expected_lines_change(self):
        src = SHORTFB.read_text()
        out = prepare.derive(src)
        a, b = src.splitlines(), out.splitlines()
        removed = [x for x in a if x not in b]
        self.assertEqual(len(removed), 3)  # guest_limit, guest args, final echo
        self.assertIn("guest_limit=150", b)
        self.assertIn("sampler=stock-flush-sample.so", b)
        self.assertNotIn("PAIRED_SAMPLER", out)
        self.assertTrue(any(x.endswith('/repo/paired-flush-command.sh $tag")') for x in b))
        for kept in ("ddbfadfed0efc13af1d5533d8e063366c2f70464f21463ebfc444958391bc3b8",
                     "kernel-module-codegen-validation.json", "m10_verified_end=0x1fb8b0000",
                     "observer=gm107-context-call-observer.so", "restore\n"):
            self.assertIn(kept, out)

    def test_refuses_another_runner(self):
        with self.assertRaises(SystemExit):
            prepare.derive(SHORTFB.read_text().replace("-ttt -T ", ""))

    def test_derived_runner_parses_and_matches_file(self):
        derived = prepare.derive(SHORTFB.read_text())
        r = subprocess.run(["bash", "-n", "/dev/stdin"], input=derived, text=True,
                           capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(derived, (HERE / "runner-paired.sh").read_text())


class GuestCommand(unittest.TestCase):
    def setUp(self):
        self.cmd = (HERE / "paired-flush-command.sh").read_text()

    def test_parses(self):
        r = subprocess.run(["sh", "-n", str(HERE / "paired-flush-command.sh")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_client_invocation_is_148a29c_plus_sampler_only(self):
        """Render the 148a29c --cmd client command and the new one; the only
        difference is the sampler appended to LD_PRELOAD."""
        src = SHORTFB.read_text()
        old = re.search(r"NV_ARCH_INFO_LOG=.*?8675309", src).group(0)
        old = (old.replace("\\\"", '"').replace("\\$", "$")
               .replace("$arch_log", "pci-check-client-$tag.log")
               .replace("$cuda_trace", "pci-check-cuda-$tag.trace")
               .replace("$observer", "gm107-context-call-observer.so"))
        new = re.search(r"NV_ARCH_INFO_LOG=.*?8675309", self.cmd).group(0)
        expected = old.replace("-E LD_PRELOAD=/repo/gm107-context-call-observer.so",
                               '-E "LD_PRELOAD=/repo/gm107-context-call-observer.so '
                               '/repo/stock-flush-sample.so"')
        self.assertEqual(new, expected)
        self.assertIn("> /repo/pci-check-cuda-$tag.log 2>&1", self.cmd)

    def test_no_pre_cuinit_reads_and_no_handlers(self):
        self.assertNotIn("PAIRED_SAMPLE_START", self.cmd)
        self.assertNotIn("resource0", self.cmd)  # the command itself never touches BAR0
        sample = (STOCK / "sample.c").read_text()
        for absent in ("constructor", "sigaction", "signal(", "init_array"):
            self.assertNotIn(absent, sample)


if __name__ == "__main__":
    unittest.main()
