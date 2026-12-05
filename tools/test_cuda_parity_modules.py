#!/usr/bin/env python3
"""Regression tests for the parity suite's own kernels.

The suite hands its kernels to the driver as PTX and lets the driver compile
them when the module is loaded. That needs a runtime compiler, which the T620
does not have: its stock driver returns CUDA_ERROR_INVALID_PTX (218) for every
target and libnvidia-ptxjitcompiler.so segfaults, and the replacement driver
has no PTX compiler at all. The suite therefore loads cubins that were
compiled ahead of time, and skips - honestly - the one kernel that cannot be
compiled ahead of time.

These tests are hermetic: they build the suite, run its --emit-ptx mode and,
where ptxas is installed, compile the cubins. They never touch a GPU. A check
that cannot run here is reported as SKIP, never as a pass.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tools" / "cuda_parity_arch.c"

# The kernels the suite loads for itself, in the order --emit-ptx writes them.
MODULES = ("shmem_atomic", "fp64_3d", "wmma_shfl", "global_and_tex")
# The wmma instructions are Volta-only, so that kernel is not loadable below
# sm_70 and the suite reports it as skipped there.
VOLTA_ONLY = ("wmma_shfl",)


class SuiteSource(unittest.TestCase):
    """The suite must keep the cubin path and the honest skip.

    These are source-level assertions because the behaviour they guard needs
    a GPU to observe: what they protect is that a future change cannot quietly
    take the cubin path away, which would leave the suite aborting at its
    first kernel load, or turn a missing compiler into a failure.
    """

    def setUp(self):
        self.source = SOURCE.read_text()

    def test_the_suite_loads_a_cubin_when_one_is_available(self):
        self.assertIn("CUDA_PARITY_MODULE_DIR", self.source)
        self.assertIn("load_suite_module", self.source)
        self.assertRegex(self.source, r'g_cuModuleLoad\(mod, path\)')

    def test_a_missing_compiler_is_a_skip_and_not_a_failure(self):
        self.assertIn("#define CUDA_ERROR_INVALID_PTX_LOCAL 218", self.source)
        # The load helper marks the check as skipped ...
        self.assertRegex(self.source, r"rc == CUDA_ERROR_INVALID_PTX_LOCAL")
        self.assertRegex(self.source, r"\*skipped = 1;")
        # ... and the pass criteria accept a skipped check.
        for flag in (
            "shmem_atomic_skipped",
            "fp64_skipped",
            "wmma_skipped",
            "uvm_managed_skipped",
            "global_tex_skipped",
            "nvrtc_skipped",
        ):
            self.assertIn(flag, self.source, f"{flag} is not tracked")
        self.assertIn("skip_add(", self.source)

    def test_the_suite_does_not_hand_its_own_kernels_to_the_driver_directly(self):
        """Every one of the suite's own kernels goes through the helper.

        A direct cuModuleLoadData of one of them would put the run back at
        the mercy of a runtime compiler, which is exactly what this path
        exists to avoid.
        """
        direct = re.findall(r"cuModuleLoadData\(&\w+, (PTX_\w+)\)", self.source)
        self.assertEqual(
            direct,
            [],
            "the suite's own kernels must be loaded through load_suite_module",
        )


class EmittedModules(unittest.TestCase):
    """--emit-ptx must produce the modules the cubin build consumes."""

    def setUp(self):
        self.compiler = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
        if not self.compiler:
            self.skipTest("no C compiler available to build the parity suite")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        binary = self.out / "cuda-parity-arch"
        res = subprocess.run(
            [self.compiler, "-O1", "-Wall", "-Wextra", str(SOURCE), "-o", str(binary)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if res.returncode != 0:
            self.skipTest(f"the parity suite did not build here: {res.stderr.strip()[:400]}")
        self.binary = binary

    def emit(self, sm_target: str) -> None:
        res = subprocess.run(
            [str(self.binary), "--emit-ptx", str(self.out), sm_target],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            self.fail(f"--emit-ptx {sm_target} failed: {res.stderr.strip()[:400]}")

    def test_emit_writes_every_module_for_the_requested_target(self):
        self.emit("sm_50")
        for name in MODULES:
            ptx = self.out / f"{name}.ptx"
            self.assertTrue(ptx.exists(), f"{name}.ptx was not written")
            text = ptx.read_text()
            self.assertIn(".target sm_50", text, f"{name}.ptx is not targeted at sm_50")

    def test_the_cubins_compile_for_the_target(self):
        ptxas = shutil.which("ptxas")
        if not ptxas:
            self.skipTest("ptxas is not installed here")
        self.emit("sm_50")
        built = []
        for name in MODULES:
            if name in VOLTA_ONLY:
                continue
            cubin = self.out / f"{name}.cubin"
            res = subprocess.run(
                [ptxas, "-arch=sm_50", "-o", str(cubin), str(self.out / f"{name}.ptx")],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                res.returncode, 0, f"ptxas failed for {name}: {res.stderr.strip()[:400]}"
            )
            self.assertTrue(cubin.exists(), f"{name}.cubin was not written")
            with cubin.open("rb") as handle:
                self.assertEqual(handle.read(4), b"\x7fELF", f"{name}.cubin is not an ELF image")
            built.append(name)
        self.assertEqual(
            built,
            [name for name in MODULES if name not in VOLTA_ONLY],
            "every module that sm_50 can run must have a cubin",
        )

    def test_the_volta_only_kernel_is_rejected_below_sm_70(self):
        ptxas = shutil.which("ptxas")
        if not ptxas:
            self.skipTest("ptxas is not installed here")
        self.emit("sm_50")
        res = subprocess.run(
            [
                ptxas,
                "-arch=sm_50",
                "-o",
                str(self.out / "wmma_shfl.cubin"),
                str(self.out / "wmma_shfl.ptx"),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(
            res.returncode,
            0,
            "the wmma kernel must not compile for sm_50; the suite skips it there",
        )


def main() -> int:
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    skipped = len(result.skipped)
    print(
        f"{result.testsRun - skipped} passed, {skipped} skipped, "
        f"{len(result.failures) + len(result.errors)} failed"
    )
    for case, reason in result.skipped:
        print(f"SKIP {case} ({reason})")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
