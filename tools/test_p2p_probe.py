#!/usr/bin/env python3
"""Tests for the peer-to-peer probe's guest plumbing.

These are hermetic: they never touch a GPU, never run qemu, and never read the
real /sys tree. They cover the two pieces of logic that are easy to get
subtly wrong and expensive to debug on the machine: the path translation from
the host's repository into the guest's 9p mount, and pulling a JSON document
out of the guest's serial console.

The guest shares the host's repository at /repo, so a binary built on the host
is visible inside the guest under the same relative path. The guest's /tmp is
a tmpfs and does not come back, so the probe's JSON is printed between two
markers and recovered here.
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import run_p2p_capability_probe as runner  # noqa: E402


class TestBuildGuestCommand(unittest.TestCase):
    def test_repo_paths_are_translated_to_the_guest_mount(self):
        cmd = runner.build_guest_command(
            [
                str(ROOT / "target" / "hardware-hello" / "cuda-p2p-capability-probe"),
                "--cubin",
                str(ROOT / "target" / "hardware-hello" / "p2p-probe-sm50" / "c.cubin"),
            ]
        )
        self.assertIn("/repo/target/hardware-hello/cuda-p2p-capability-probe", cmd)
        self.assertIn("/repo/target/hardware-hello/p2p-probe-sm50/c.cubin", cmd)

    def test_the_host_path_is_not_left_in_the_command(self):
        cmd = runner.build_guest_command([str(ROOT / "target" / "x")])
        self.assertNotIn(str(ROOT), cmd)

    def test_paths_outside_the_repo_are_left_alone(self):
        cmd = runner.build_guest_command(["/usr/local/cuda-12.4/bin/ptxas"])
        self.assertIn("/usr/local/cuda-12.4/bin/ptxas", cmd)

    def test_the_json_is_written_to_the_guest_tmp_and_printed_between_markers(self):
        cmd = runner.build_guest_command([str(ROOT / "target" / "x")])
        self.assertIn("--out /tmp/p2p-probe.json", cmd)
        self.assertIn("NV_RS_P2P_JSON_BEGIN", cmd)
        self.assertIn("NV_RS_P2P_JSON_END", cmd)
        self.assertIn("cat /tmp/p2p-probe.json", cmd)

    def test_the_marker_block_comes_after_the_probe(self):
        cmd = runner.build_guest_command(
            [str(ROOT / "target" / "hardware-hello" / "cuda-p2p-capability-probe")]
        )
        self.assertLess(cmd.index("cuda-p2p"), cmd.index("NV_RS_P2P_JSON_BEGIN"))


class TestExtractMarkedJson(unittest.TestCase):
    def test_a_plain_document_is_recovered(self):
        payload = {"summary": {"ordered_pairs_tested": 2}}
        text = "noise\nNV_RS_P2P_JSON_BEGIN\n" + json.dumps(payload) + "\nNV_RS_P2P_JSON_END\nmore"
        self.assertEqual(runner.extract_marked_json(text, "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END"), payload)

    def test_a_pretty_printed_document_is_recovered(self):
        payload = {"summary": {"ordered_pairs_tested": 2}, "devices": [{"name": "Tesla M10"}]}
        text = "NV_RS_P2P_JSON_BEGIN\n" + json.dumps(payload, indent=2) + "\nNV_RS_P2P_JSON_END"
        self.assertEqual(runner.extract_marked_json(text, "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END"), payload)

    def test_braces_inside_strings_do_not_end_the_document(self):
        payload = {"note": "a } brace and a { brace", "n": 1}
        text = "NV_RS_P2P_JSON_BEGIN\n" + json.dumps(payload) + "\nNV_RS_P2P_JSON_END"
        self.assertEqual(runner.extract_marked_json(text, "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END"), payload)

    def test_an_escaped_quote_inside_a_string_does_not_end_the_document(self):
        payload = {"note": 'a "quoted" word', "n": 2}
        text = "NV_RS_P2P_JSON_BEGIN\n" + json.dumps(payload) + "\nNV_RS_P2P_JSON_END"
        self.assertEqual(runner.extract_marked_json(text, "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END"), payload)

    def test_no_marker_means_no_document(self):
        self.assertIsNone(
            runner.extract_marked_json("nothing here", "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END")
        )

    def test_a_truncated_document_is_not_returned(self):
        text = 'NV_RS_P2P_JSON_BEGIN\n{"summary": {"ordered_pairs_tested": 2'
        self.assertIsNone(
            runner.extract_marked_json(text, "NV_RS_P2P_JSON_BEGIN", "NV_RS_P2P_JSON_END")
        )


class TestGuestArgumentValidation(unittest.TestCase):
    def run_runner(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_p2p_capability_probe.py"), *args],
            capture_output=True,
            text=True,
        )

    def test_one_guest_gpu_is_refused(self):
        """One GPU cannot peer with itself, so the run would measure nothing."""
        proc = self.run_runner("--guest", "--guest-bdf", "0000:44:00.0")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("at least two GPUs", proc.stderr)

    def test_guest_mode_without_any_bdf_is_refused(self):
        proc = self.run_runner("--guest")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("at least two GPUs", proc.stderr)


class TestCubinBuildScript(unittest.TestCase):
    def test_the_script_finds_ptxas_outside_path(self):
        """ptxas is usually not on PATH; without it the proof stage is skipped."""
        script = (ROOT / "tools" / "build_p2p_probe_cubin.sh").read_text()
        self.assertIn("/usr/local/cuda", script)
        self.assertIn("ptxas", script)


if __name__ == "__main__":
    unittest.main()
