#!/usr/bin/env python3
"""Show that the GM107 legacy teardown touches no register, and that the legacy path
never reaches the GV100 teardown.

Evidence class: **[A]** — this tool reads this driver's own source. It establishes what
the source says, not what the hardware did.

What it checks:

* `LiveEngine::deactivate_legacy`, the step helper it shares with the undo of an
  activation, and `clear_and_free` — the helper the teardown calls — write **no
  register**: no `wr32`, no `exec_legacy_mmio`, no `flush_bus`, no PRAMIN zeroing, no
  interrupt acknowledge and no PBDMA clear.
* The GV100 teardown (`LiveEngine::deactivate`) is the one that does write those
  registers. The tool lists them, so that the contrast is visible rather than asserted.
* The legacy node entry (`deactivate_legacy_runtime`) reaches the legacy pool teardown
  (`deactivate_legacy_gpu`) and **not** the GV100 one (`deactivate_gpu`).
* The legacy branch of `nv_rs_gpu_first_open` **returns** from
  `boot_maxwell_pascal_pre_gsp`, so the GV100 path below it is not reached, and the
  adapter never calls the GV100 teardown entry.
* The core's step list has no register step.

**What this is.** A direct-call text scan over the named functions and the helpers they
call by name. It does not follow the whole call graph: a register write reached through
a helper this scan does not name would not be seen. The functions it does scan are the
whole of the legacy teardown, and the check is re-run by the validation battery.

Usage:

    python3 tools/check_legacy_teardown_registers.py
    python3 tools/check_legacy_teardown_registers.py --self-test
"""
from __future__ import annotations

import argparse
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ENGINE_RS = "src/nvidia/kernel/rmapi_engine.rs"
NODE_RS = "src/nvidia/kernel/rmapi_node.rs"
ADAPTER_RS = "src/nvidia/kernel/adapter_start.rs"
BAR1_RS = "src/nvidia/kernel/bar1_bringup.rs"
ACTIVATION_RS = "src/nvidia/src/gpu/legacy_activation.rs"

# The calls that reach the hardware register window.
REGISTER_CALLS = (
    "wr32(",
    "exec_legacy_mmio(",
    "flush_bus(",
    "pramin_zero(",
    "disarm_pgraph_irq(",
    "clear_pfifo_pbdma_intrs(",
    "destroy_p2p_mailbox_slot(",
    "flush_tlb(",
    "wait_gr_idle(",
    "enable_ioctrl_pll_clk(",
    "clear_hshub_peer(",
    "nvlink_gv100::",
    "send_dlcmd(",
)


def read(relative: str) -> str:
    path = ROOT / relative
    if not path.is_file():
        raise SystemExit(f"missing source: {relative}")
    return path.read_text()


def function_body(source: str, signature: str) -> str:
    """The body of the function whose definition starts with `signature`.

    The body is taken by brace matching from the opening brace of the definition, so
    that a call in a *different* function is not attributed to this one.
    """
    index = source.find(signature)
    if index < 0:
        raise SystemExit(f"cannot find {signature!r}")
    start = source.find("{", index)
    if start < 0:
        raise SystemExit(f"cannot find the body of {signature!r}")
    depth = 0
    for position in range(start, len(source)):
        char = source[position]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
    raise SystemExit(f"unbalanced braces after {signature!r}")


def const_body(source: str, name: str) -> str:
    """The text of a constant's definition, from its name to the terminating `;`.

    The scan tracks the bracket depth, so that the `;` inside a type such as
    `[LegacyTeardownStep; 2]` is not mistaken for the end of the definition, and the
    initializer that follows it is part of the text that is returned.
    """
    index = source.find(name)
    if index < 0:
        raise SystemExit(f"cannot find {name!r}")
    depth = 0
    for position in range(index, len(source)):
        char = source[position]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            return source[index : position + 1]
    raise SystemExit(f"cannot find the end of {name!r}")


def register_calls(body: str) -> list[str]:
    """The register-writing calls in a body, in the order they appear."""
    found: list[str] = []
    for name in REGISTER_CALLS:
        for match in re.finditer(re.escape(name), body):
            found.append((match.start(), name))
    found.sort()
    return [name for _, name in found]


def legacy_teardown_bodies() -> dict[str, str]:
    """The legacy teardown and the helpers it calls by name."""
    engine = read(ENGINE_RS)
    return {
        "deactivate_legacy": function_body(engine, "pub fn deactivate_legacy("),
        "run_legacy_teardown_steps": function_body(
            engine, "fn run_legacy_teardown_steps("
        ),
        "clear_and_free": function_body(engine, "pub fn clear_and_free(&mut self) {"),
    }


def gv100_teardown_body() -> str:
    engine = read(ENGINE_RS)
    return function_body(engine, "pub fn deactivate(&mut self)")


def check() -> list[str]:
    """Returns the failures. An empty list means every check passed."""
    failures: list[str] = []
    engine = read(ENGINE_RS)
    node = read(NODE_RS)
    adapter = read(ADAPTER_RS)
    bar1 = read(BAR1_RS)
    activation = read(ACTIVATION_RS)

    # 1. The legacy teardown writes no register.
    for name, body in legacy_teardown_bodies().items():
        calls = register_calls(body)
        if calls:
            failures.append(
                f"the legacy teardown {name} reaches the register window: {sorted(set(calls))}"
            )

    # 2. The GV100 teardown is the one that writes them: the contrast must be real.
    gv100 = register_calls(gv100_teardown_body())
    if not gv100:
        failures.append(
            "the GV100 teardown reaches no register either, so the contrast the legacy "
            "teardown is checked against is not established"
        )

    # 3. The legacy node entry reaches the legacy pool teardown, not the GV100 one.
    legacy_node = function_body(node, "pub(crate) unsafe fn deactivate_legacy_runtime(")
    if "deactivate_legacy_gpu" not in legacy_node:
        failures.append("the legacy node entry does not reach the legacy pool teardown")
    if "deactivate_gpu(" in legacy_node:
        failures.append("the legacy node entry reaches the GV100 pool teardown")

    # 4. The legacy first-open branch returns from the legacy boot entry point, so
    #    the GV100 path below it is not reached, and the adapter never calls the
    #    GV100 teardown entry.
    first_open = function_body(
        adapter, "pub unsafe extern \"C\" fn nv_rs_gpu_first_open("
    )
    if "return boot_maxwell_pascal_pre_gsp(" not in first_open:
        failures.append(
            "the legacy branch of the first open does not return from the legacy boot "
            "entry point, so the GV100 path below it may be reached"
        )
    if "deactivate_runtime(" in adapter:
        failures.append(
            "the GV100 teardown entry is called from the adapter; it writes the GV100 "
            "registers"
        )
    if "deactivate_runtime(" not in bar1:
        failures.append(
            "the GV100 teardown entry is not called from the BAR1 bring-up, which is the "
            "only caller the GV100 path has"
        )

    # 5. The core's step list has no register step.
    steps = const_body(activation, "LEGACY_IDLE_TEARDOWN")
    if "RegisterWrite" in steps:
        failures.append("the core's idle teardown step list carries a register step")

    return failures


def self_test(directory: str) -> None:
    """Runs the checks against a synthetic tree that holds deliberate defects."""
    root = Path(directory)
    engine = (
        "pub fn deactivate_legacy(&mut self) -> u32 {\n"
        "    self.run_legacy_teardown_steps();\n"
        "    0\n"
        "}\n"
        "fn run_legacy_teardown_steps(&mut self) {\n"
        "    self.wr32(0x100, 1);\n"
        "}\n"
        "pub fn deactivate(&mut self) {\n"
        "    self.wr32(0x200, 2);\n"
        "}\n"
        "pub fn clear_and_free(&mut self) {\n"
        "    self.tracked_tsgs.clear_and_free();\n"
        "}\n"
    )
    node = (
        "pub(crate) unsafe fn deactivate_legacy_runtime() -> u32 {\n"
        "    deactivate_gpu(1);\n"
        "    0\n"
        "}\n"
    )
    adapter = (
        "pub unsafe extern \"C\" fn nv_rs_gpu_first_open() -> i32 {\n"
        "    if legacy {\n"
        "        boot_maxwell_pascal_pre_gsp();\n"
        "    }\n"
        "    0\n"
        "}\n"
    )
    bar1 = "fn run() {\n    deactivate_runtime(pci);\n}\n"
    activation = (
        "pub const LEGACY_IDLE_TEARDOWN: [LegacyTeardownStep; 3] = [\n"
        "    LegacyTeardownStep::ReleaseReservedMemory,\n"
        "    LegacyTeardownStep::ClearEngineState,\n"
        "    LegacyTeardownStep::RegisterWrite,\n"
        "];\n"
    )
    for relative, text in (
        (ENGINE_RS, engine),
        (NODE_RS, node),
        (ADAPTER_RS, adapter),
        (BAR1_RS, bar1),
        (ACTIVATION_RS, activation),
    ):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    global ROOT
    original = ROOT
    ROOT = root
    try:
        failures = check()
    finally:
        ROOT = original
    if not failures:
        raise SystemExit("self-test: the deliberate defects were not detected")
    joined = " ".join(failures)
    for expected in (
        "register window",
        "GV100 pool teardown",
        "does not return from the legacy boot",
        "register step",
    ):
        if expected not in joined:
            raise SystemExit(f"self-test: {expected!r} was not reported")

    print("self-test: ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run the checks against a synthetic tree that holds deliberate defects",
    )
    args = parser.parse_args()

    if args.self_test:
        with tempfile.TemporaryDirectory() as directory:
            self_test(directory)
        return 0

    failures = check()
    gv100 = sorted(set(register_calls(gv100_teardown_body())))
    print("legacy teardown          no register call")
    print(f"GV100 teardown reaches    {gv100}")
    print("legacy node entry        deactivate_legacy_gpu")
    print("legacy first-open branch returns from the legacy boot entry point")
    if failures:
        print()
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1
    print()
    print("ok: no listed register-writing call in the scanned legacy functions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
