"""Offline GM107 adaptation of the RM channel oracle. No hardware access."""
import os
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import check_rmapi_channel_binary as C  # noqa: E402
import check_rmapi_memory_binary as M  # noqa: E402
import check_rmapi_binary as R  # noqa: E402
from unicorn.x86_const import UC_X86_REG_RSP  # noqa: E402
from check_gm107_class_db import load_registers  # noqa: E402

E = M.E

M10_EVIDENCE = Path(os.environ["M10_MMIO_DIR"])
M10_PCI_HEADER = Path(os.environ["M10_PCI_HEADER"])

M10_REGISTERS = None
M10_BARS = None
GM107_PCI = None


def load_m10():
    """The M10's own BAR0 reads and PCI apertures (check_gm107_class_db.load_registers)."""
    global M10_REGISTERS, M10_BARS, GM107_PCI
    if M10_REGISTERS is None:
        M10_REGISTERS, M10_BARS = load_registers(
            M10_EVIDENCE / "stock-guest-mmio.trace",
            M10_EVIDENCE / "guest-pci-resources", M10_PCI_HEADER)
        GM107_PCI = dict(domain=0, bus=1, slot=0, function=0, vendor=0x10DE, device=0x13BD,
                         subsystem_vendor=0x10DE, subsystem=0x1160, irq=0, bars=M10_BARS)
    return M10_REGISTERS, M10_BARS


def patch_defaults():
    """Make GpuSequence's `pci` default the M10's (the upstream default is the V100).

    Also points the upstream `first_reads()` at the copy of the GV100 transcript that is
    present in this workspace (the upstream path nvdriver/target/trace/b3-bar0.txt is a
    build-output path that does not exist here).  The M10's own captured registers always
    take precedence over the transcript: `register_read` only consults the source when
    the offset is not in `gpu_state["registers"]`, and the sweep installs the M10's
    registers there.
    """
    registers, _ = load_m10()
    R.GpuSequence.__init__.__defaults__ = (None, GM107_PCI)
    transcript = TOOLS.parent / "reports/original-mmiotrace-b3-first/b3-bar0.txt"
    if transcript.exists():
        R.TRANSCRIPT = transcript
    _install_register_reader()
    E.trace_calls()
    return registers


UNKNOWN_READS = []


def _install_register_reader():
    """Wrap the upstream BAR0-read fixture.

    The upstream fixture asserts that every register a stage reads has a value in the
    case.  On the GM107 fixture some registers exist that neither the M10's own capture
    nor the GV100 transcript carries (the first is 0x619f04, a device-information
    register the GM107's MemorySystem PreInit reads and the GV100 never does).

    This wrapper answers those registers with 0 and records every one of them in
    UNKNOWN_READS, so that the fixture decision is visible in the report instead of
    being hidden inside the emulator.
    """
    if getattr(R, "_gm107_reader_wrapped", False):
        return
    upstream = R.register_read

    def reader(arguments):
        offset = arguments[2] & 0xffffffff
        source = R.gpu_state.get("source")
        known = offset in R.gpu_state["registers"] or (
            source is not None and offset in source)
        if not known:
            stack = E.cpu.reg_read(UC_X86_REG_RSP)
            caller = E.q(stack)
            record = {"offset": offset, "caller": E.function_at(caller),
                      "caller_address": caller}
            if record not in UNKNOWN_READS:
                UNKNOWN_READS.append(record)
            R.gpu_state["registers"][offset] = 0
            R.gpu_state["read"].append(offset)
            return 0
        return upstream(arguments)

    R.GPU_FIXTURES["_nv049612rm"] = reader
    R._gm107_reader_wrapped = True


class Gm107ChannelSequence(C.ChannelSequence):
    """The upstream ChannelSequence on the M10's fixture."""

    def __init__(self, name, registers=None):
        self.registers = registers if registers is not None else patch_defaults()
        super().__init__(name, self.registers)

    def sweep(self, *, run_engine_preinit=False, captured=None):
        if captured is None:
            captured = self.registers
        return R.GpuSequence.sweep(self, run_engine_preinit=run_engine_preinit,
                                   captured=captured)

    def stage(self, name, registers=None):
        if registers is None:
            registers = self.registers
        return R.GpuSequence.stage(self, name, registers)

    def dummy_page(self):
        """The upstream body asserts the GV100 value of KernelFifo+0x44e (1).  On GM107
        that byte is 0 (no zombie-subcontext workaround), so the page is not made."""
        if E.b(self.kfifo + 0x44e) == 0:
            self.fixture(f"dummy-page skipped: KernelFifo+0x44e == 0 on this chip"
                         f" (GM107 has no zombie-subcontext workaround);"
                         f" KernelFifo+0x470 = {E.q(self.kfifo + 0x470):x}")
            return
        super().dummy_page()


def m10_case(name="gm107-channel"):
    """A GM107 channel world: the GPU, the memory state, the FIFO state."""
    registers = patch_defaults()
    case = Gm107ChannelSequence(name, registers)
    return case
