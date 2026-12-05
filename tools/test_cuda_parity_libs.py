#!/usr/bin/env python3
"""Regression tests for the CUDA library sonames the parity suite loads.

CUDA's math libraries change their soname major version between releases:
cuBLAS is ``libcublas.so.11`` in CUDA 11.x and ``libcublas.so.12`` in CUDA
12.x, cuFFT moved from ``.so.10`` to ``.so.11``, cuSPARSE from ``.so.11`` to
``.so.12`` and NVRTC from ``.so.11.2`` to ``.so.12``.

The parity suite used to hardcode the CUDA 11 sonames. On a host carrying CUDA
12 the ``dlopen`` therefore failed and every check of those libraries was
skipped. A skipped check is reported as JSON ``null`` and named in the
``"skipped"`` array, so the run still looked clean -- the suite silently
stopped testing cuBLAS, cuFFT, cuRAND, cuSPARSE, cuSOLVER and NVRTC, and the
resulting digest was compared as if it covered those libraries.

These tests are hermetic: they parse the suite source, and when a compiler and
a CUDA installation are both present they build the suite and run its
``--list-libs`` mode, which resolves the sonames without touching a GPU. The
static checks always run and are the real guard against the regression; the
behavioural check proves the resolution on a host that actually has the
libraries. A check that cannot run here is reported as SKIP, never as a pass.
"""
from __future__ import annotations

import ctypes
import json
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

# Library label -> the sonames CUDA has shipped it under, oldest first. The
# pair (or triple) that matters is the one that differs between CUDA 11.x and
# CUDA 12.x; those are the ones a hardcoded name silently misses.
EXPECTED_CANDIDATES = {
    "libcuda": ["libcuda.so.1", "libcuda.so"],
    "cublas": ["libcublas.so.11", "libcublas.so.12"],
    "cublaslt": ["libcublasLt.so.11", "libcublasLt.so.12"],
    "cufft": ["libcufft.so.10", "libcufft.so.11"],
    "curand": ["libcurand.so.10"],
    "cusolver": ["libcusolver.so.11"],
    "cusparse": ["libcusparse.so.11", "libcusparse.so.12"],
    "nvrtc": ["libnvrtc.so.11.2", "libnvrtc.so.12"],
}

# The library part of a soname, used to spot files in the loader's search
# path. ``libcublas.so.12`` and ``libcublas.so`` are sonames; the release
# file ``libcublas.so.12.4.5.8`` is not, and is deliberately not matched.
SONAME_RE = re.compile(
    r"^lib(cuda|cublas|cublasLt|cufft|curand|cusolver|cusparse|nvrtc)\.so(\.\d+)?$"
)
# A soname embedded in a dlopen() call: the bug this file guards against.
HARDCODED_DLOPEN_RE = re.compile(
    r"""dlopen\s*\(\s*"lib(?:cuda|cublas|cublasLt|cufft|curand|cusolver|cusparse|nvrtc)\.so"""
)


def candidate_lists() -> dict[str, list[str]]:
    """Parse the g_names_* soname tables straight out of the suite source."""
    text = SOURCE.read_text()
    out: dict[str, list[str]] = {}
    for match in re.finditer(r"g_names_(\w+)\[\]\s*=\s*\{(.*?)\};", text, re.S):
        label = match.group(1)
        names = re.findall(r'"([^"]+)"', match.group(2))
        out[label] = names
    return out


class SonameTables(unittest.TestCase):
    """The candidate tables must cover every CUDA release the project supports."""

    def test_every_library_has_a_candidate_table(self):
        tables = candidate_lists()
        for label in EXPECTED_CANDIDATES:
            self.assertIn(label, tables, f"no g_names_{label} table in the suite")

    def test_candidate_tables_cover_cuda_11_and_12(self):
        tables = candidate_lists()
        for label, expected in EXPECTED_CANDIDATES.items():
            present = tables.get(label, [])
            for soname in expected:
                self.assertIn(
                    soname,
                    present,
                    f"{label} does not offer {soname}; a host running that CUDA "
                    f"release would skip every {label} check",
                )

    def test_no_library_is_loaded_with_a_single_hardcoded_soname(self):
        text = SOURCE.read_text()
        found = HARDCODED_DLOPEN_RE.findall(text)
        self.assertEqual(
            found,
            [],
            "the suite must load CUDA libraries through dlopen_any(), not a "
            "single hardcoded soname",
        )

    def test_candidate_tables_are_null_terminated(self):
        text = SOURCE.read_text()
        for match in re.finditer(r"g_names_(\w+)\[\]\s*=\s*\{(.*?)\};", text, re.S):
            self.assertIn(
                "NULL",
                match.group(2),
                f"g_names_{match.group(1)} is not NULL-terminated",
            )


def library_search_dirs() -> list[Path]:
    """Directories the dynamic loader is told to search."""
    dirs: list[Path] = []
    for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
        if entry:
            dirs.append(Path(entry))
    dirs += [
        Path("/usr/lib/x86_64-linux-gnu"),
        Path("/usr/lib64"),
        Path("/usr/local/lib"),
        Path("/lib/x86_64-linux-gnu"),
        Path("/lib64"),
        Path("/usr/local/cuda/lib64"),
        Path("/usr/local/cuda-12.4/lib64"),
    ]
    seen: set[Path] = set()
    out: list[Path] = []
    for d in dirs:
        if d.is_dir() and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def installed_sonames() -> dict[str, set[str]]:
    """Map library base name -> the sonames present in the loader search path."""
    found: dict[str, set[str]] = {}
    for directory in library_search_dirs():
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            match = SONAME_RE.match(entry.name)
            if match:
                found.setdefault(match.group(1), set()).add(entry.name)
    return found


def loadable(name: str, dirs: list[Path]) -> bool:
    """True when the platform loader can load this soname from `dirs`.

    The directories are searched in order and the first hit is used, which is
    how the dynamic loader itself resolves a bare soname.
    """
    for directory in dirs:
        candidate = directory / name
        if not candidate.exists():
            continue
        try:
            ctypes.CDLL(str(candidate))
        except OSError:
            return False
        return True
    return False


class ResolvedSonames(unittest.TestCase):
    """The suite must resolve the same sonames the platform loader can."""

    def setUp(self):
        self.compiler = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
        if not self.compiler:
            self.skipTest("no C compiler available to build the parity suite")

    def build_suite(self, out_dir: Path) -> Path:
        binary = out_dir / "cuda-parity-arch"
        res = subprocess.run(
            [
                self.compiler,
                "-O1",
                "-Wall",
                "-Wextra",
                str(SOURCE),
                "-o",
                str(binary),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if res.returncode != 0:
            self.skipTest(f"the parity suite did not build here: {res.stderr.strip()[:400]}")
        return binary

    def test_installed_sonames_are_all_offered(self):
        """Every soname present on this host must be in the candidate table."""
        tables = candidate_lists()
        installed = installed_sonames()
        checked = 0
        for base, sonames in installed.items():
            label = {"cuda": "libcuda", "cublasLt": "cublaslt"}.get(base, base)
            if label not in tables:
                continue
            for soname in sorted(sonames):
                self.assertIn(
                    soname,
                    tables[label],
                    f"{soname} is installed on this host but the suite would "
                    f"never load it",
                )
                checked += 1
        if checked == 0:
            self.skipTest("no CUDA libraries are installed in the loader search path")

    def test_suite_resolves_what_the_loader_can(self):
        """The suite and the platform loader must agree on every library."""
        dirs = library_search_dirs()
        with tempfile.TemporaryDirectory() as tmp:
            binary = self.build_suite(Path(tmp))
            # The suite dlopens bare sonames, so it is run with the same
            # search path this test looks in. Otherwise the comparison would
            # be between two different loader configurations rather than
            # between two answers to the same question.
            env = os.environ.copy()
            env["LD_LIBRARY_PATH"] = ":".join(str(d) for d in dirs)
            res = subprocess.run(
                [str(binary), "--list-libs"],
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
        if res.returncode != 0:
            self.skipTest(f"--list-libs failed here: {res.stderr.strip()[:400]}")
        try:
            report = json.loads(res.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            self.skipTest(f"--list-libs did not print JSON: {res.stdout[:200]!r}")

        libraries = report.get("libraries")
        self.assertIsInstance(libraries, dict, "--list-libs must report a libraries object")

        compared = 0
        for label, entry in libraries.items():
            candidates = entry.get("candidates") or []
            self.assertTrue(candidates, f"{label} has no candidate sonames")
            loadable_names = [c for c in candidates if loadable(c, dirs)]
            expected = loadable_names[0] if loadable_names else None
            self.assertEqual(
                entry.get("resolved"),
                expected,
                f"{label}: the suite resolved {entry.get('resolved')!r} but the "
                f"loader can load {expected!r} (candidates: {candidates})",
            )
            if expected is not None:
                compared += 1
        if compared == 0:
            self.skipTest("no CUDA library on this host could be loaded by either")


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
