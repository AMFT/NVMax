//! Execution of `legacy_hal::MmioOp` register traces against a BAR0 window.
//!
//! The Maxwell/Pascal pre-GSP bring-up path emits register traces as
//! `MmioOp` lists and runs them against the GPU's BAR0 register window. The
//! executor lives here, in the testable core crate, so the poll bound, the
//! failure ordering and the refusal code are covered by unit tests instead of
//! only by a hardware run.
//!
//! Evidence class: `[A]`, this driver's own analysis and implementation.
//! The iteration bound and the `-110` refusal are *this* driver's guard:
//! commit `e620559` ("Bound M10 legacy runtime reservations and fail timed out
//! polls") changed a bounded poll that ran out of iterations from falling
//! through to refusing the sequence with `-110`. No claim is made here about
//! what the closed driver returns in this path.

use super::legacy_hal::MmioOp;

/// Maximum number of reads one poll performs before it is refused.
///
/// This is a driver guard, not a hardware limit: it bounds the time a bring-up
/// step can spend waiting for a register that never settles.
pub const DEFAULT_POLL_LIMIT: usize = 10_000;

/// The status this driver reports when a poll does not settle.
///
/// Negative errno convention, as used everywhere else in the driver:
/// `-110` is `ETIMEDOUT`.
pub const POLL_TIMEOUT_ERRNO: i32 = -110;

/// Failure of an MMIO-op sequence.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MmioError<E> {
    /// The register access itself failed. The payload is the backend's own
    /// error, carried unchanged so the caller keeps the exact status it would
    /// have returned from a direct register access.
    Access(E),
    /// The poll did not observe its expected value within the iteration bound.
    PollTimeout,
}

/// Register window an MMIO-op sequence runs against.
///
/// The error type is the backend's own, so a caller that reports Linux errnos
/// keeps them intact. `nv_rs_core::gpu::registers::RegisterIo` is deliberately
/// not used here: its guard implementation collapses every failure into
/// `NvStatus(0xffff)`, which would hide the exact errno the bring-up path
/// needs to report.
pub trait MmioAccess {
    /// The backend's own error type.
    type Error;

    /// Reads one 32-bit register at `offset`.
    fn read32(&mut self, offset: u32) -> Result<u32, Self::Error>;

    /// Writes one 32-bit register at `offset`.
    fn write32(&mut self, offset: u32, value: u32) -> Result<(), Self::Error>;

    /// Busy delay between poll iterations.
    fn delay_us(&mut self, microseconds: u32);
}

/// Maps an MMIO failure to the driver's errno convention.
///
/// A backend error that is already an errno is passed through unchanged, so a
/// register-access failure keeps the exact code the access returned. A poll
/// that did not settle becomes [`POLL_TIMEOUT_ERRNO`].
pub fn errno_of<E: Into<i32>>(error: MmioError<E>) -> i32 {
    match error {
        MmioError::Access(status) => status.into(),
        MmioError::PollTimeout => POLL_TIMEOUT_ERRNO,
    }
}

/// Executes `ops` against `target` with the default poll bound, returning the
/// last value read.
///
/// Execution stops at the first failure: a failed access is returned
/// immediately, and a poll that does not settle refuses the whole sequence
/// without running the operations that follow it.
pub fn exec_mmio_ops<A: MmioAccess>(
    target: &mut A,
    ops: &[MmioOp],
) -> Result<u32, MmioError<A::Error>> {
    exec_mmio_ops_with_limit(target, ops, DEFAULT_POLL_LIMIT)
}

/// Executes `ops` against `target`, allowing at most `poll_limit` reads per
/// poll, and returns the last value read.
///
/// `poll_limit` is the number of reads one poll performs. A poll that matches
/// stops at the first matching read; a poll that never matches performs
/// exactly `poll_limit` reads and then refuses with
/// [`MmioError::PollTimeout`], leaving every later operation unexecuted.
pub fn exec_mmio_ops_with_limit<A: MmioAccess>(
    target: &mut A,
    ops: &[MmioOp],
    poll_limit: usize,
) -> Result<u32, MmioError<A::Error>> {
    let mut last_read = 0u32;
    for &op in ops {
        match op {
            MmioOp::Write32 { reg, val } => {
                target.write32(reg, val).map_err(MmioError::Access)?;
            }
            MmioOp::Read32 { reg } => {
                last_read = target.read32(reg).map_err(MmioError::Access)?;
            }
            MmioOp::Poll32 { reg, mask, expect } => {
                let mut matched = false;
                for _ in 0..poll_limit {
                    let value = target.read32(reg).map_err(MmioError::Access)?;
                    last_read = value;
                    if (value & mask) == expect {
                        matched = true;
                        break;
                    }
                    target.delay_us(1);
                }
                if !matched {
                    return Err(MmioError::PollTimeout);
                }
            }
        }
    }
    Ok(last_read)
}

/// Complete a GM107 context-size query after its first mailbox sample.
/// A stock startup returned three zeros before the size. Retry only an empty
/// mailbox. Let the caller validate a nonzero reply, including poison values.
pub fn finish_gm107_size_read<A: MmioAccess>(
    target: &mut A,
    mut reply: u32,
) -> Result<u32, MmioError<A::Error>> {
    use super::legacy_hal::pre_gsp_boot::NV_PGRAPH_PRI_FECS_CTXSW_MAILBOX_0;
    for _ in 1..DEFAULT_POLL_LIMIT {
        if reply != 0 {
            return Ok(reply);
        }
        target.delay_us(1);
        reply = target
            .read32(NV_PGRAPH_PRI_FECS_CTXSW_MAILBOX_0)
            .map_err(MmioError::Access)?;
    }
    if reply == 0 {
        Err(MmioError::PollTimeout)
    } else {
        Ok(reply)
    }
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use std::vec::Vec;

    /// A register window that never changes, so a poll only settles when the
    /// expected value already matches what it returns.
    #[derive(Default)]
    struct Mock {
        value: u32,
        read_error: Option<i32>,
        zero_reads: usize,
        write_error: Option<i32>,
        reads: usize,
        writes: usize,
        delays: usize,
        written: Vec<(u32, u32)>,
    }

    impl MmioAccess for Mock {
        type Error = i32;

        fn read32(&mut self, _offset: u32) -> Result<u32, i32> {
            self.reads += 1;
            match self.read_error {
                Some(error) => Err(error),
                None if self.reads <= self.zero_reads => Ok(0),
                None => Ok(self.value),
            }
        }

        fn write32(&mut self, offset: u32, value: u32) -> Result<(), i32> {
            self.writes += 1;
            self.written.push((offset, value));
            match self.write_error {
                Some(error) => Err(error),
                None => Ok(()),
            }
        }

        fn delay_us(&mut self, _microseconds: u32) {
            self.delays += 1;
        }
    }

    #[test]
    fn gm107_size_query_waits_without_resubmitting_the_method() {
        let mut mock = Mock {
            value: 0x1a900,
            zero_reads: 2,
            ..Default::default()
        };
        assert_eq!(finish_gm107_size_read(&mut mock, 0), Ok(0x1a900));
        assert_eq!((mock.reads, mock.delays, mock.writes), (3, 3, 0));
        assert_eq!(
            finish_gm107_size_read(&mut mock, 0xbadf1200),
            Ok(0xbadf1200)
        );
        assert_eq!(mock.reads, 3);
    }

    #[test]
    fn gm107_empty_mailbox_times_out() {
        let mut mock = Mock::default();
        assert_eq!(
            finish_gm107_size_read(&mut mock, 0),
            Err(MmioError::PollTimeout)
        );
        assert_eq!(mock.reads, DEFAULT_POLL_LIMIT - 1);
    }

    const POLL_REG: u32 = 0x0010_0c80;
    const SENTINEL_REG: u32 = 0x0000_dead;

    /// The regression this module exists for: a poll that never matches must
    /// refuse the sequence with the timeout status and must not run the
    /// operation that follows it.
    #[test]
    fn never_matching_poll_refuses_and_skips_later_ops() {
        let mut mock = Mock {
            // Bit 15 never clears, so the busy-clear poll never settles.
            value: 1 << 15,
            ..Default::default()
        };
        let ops = [
            MmioOp::Poll32 {
                reg: POLL_REG,
                mask: 1 << 15,
                expect: 0,
            },
            MmioOp::Write32 {
                reg: SENTINEL_REG,
                val: 0xcafe_f00d,
            },
        ];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(outcome.map_err(errno_of), Err(-110));
        assert_eq!(mock.reads, 10_000, "poll read count");
        assert_eq!(mock.writes, 0, "the write after the poll must not run");
        assert!(mock.written.is_empty());
    }

    /// The same refusal through the errno mapping the kernel path uses.
    #[test]
    fn timed_out_poll_reports_etimedout_through_errno_mapping() {
        let mut mock = Mock {
            value: 1 << 15,
            ..Default::default()
        };
        let ops = [MmioOp::Poll32 {
            reg: POLL_REG,
            mask: 1 << 15,
            expect: 0,
        }];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(
            errno_of(outcome.unwrap_err()),
            POLL_TIMEOUT_ERRNO,
            "the kernel reports this error verbatim"
        );
        assert_eq!(POLL_TIMEOUT_ERRNO, -110);
    }

    /// A poll that matches on the first read stops immediately and the rest of
    /// the sequence runs.
    #[test]
    fn matching_poll_stops_at_the_first_match() {
        let mut mock = Mock {
            value: 0,
            ..Default::default()
        };
        let ops = [
            MmioOp::Poll32 {
                reg: POLL_REG,
                mask: 1 << 15,
                expect: 0,
            },
            MmioOp::Write32 {
                reg: SENTINEL_REG,
                val: 0xcafe_f00d,
            },
        ];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(outcome, Ok(0));
        assert_eq!(mock.reads, 1);
        assert_eq!(mock.writes, 1);
        assert_eq!(mock.written.as_slice(), &[(SENTINEL_REG, 0xcafe_f00d)]);
    }

    /// A register-access failure keeps the backend's exact errno. It is not
    /// collapsed into a generic status and it is not reported as a timeout.
    #[test]
    fn register_errors_are_preserved() {
        let mut mock = Mock {
            read_error: Some(-19),
            ..Default::default()
        };
        let ops = [MmioOp::Read32 { reg: POLL_REG }];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(outcome, Err(MmioError::Access(-19)));
        assert_eq!(errno_of(outcome.unwrap_err()), -19);
        assert_ne!(errno_of(outcome.unwrap_err()), POLL_TIMEOUT_ERRNO);
    }

    /// A failing write reports its own errno and stops the sequence.
    #[test]
    fn write_errors_stop_the_sequence() {
        let mut mock = Mock {
            write_error: Some(-5),
            ..Default::default()
        };
        let ops = [
            MmioOp::Write32 {
                reg: SENTINEL_REG,
                val: 1,
            },
            MmioOp::Read32 { reg: POLL_REG },
        ];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(outcome, Err(MmioError::Access(-5)));
        assert_eq!(errno_of(outcome.unwrap_err()), -5);
        assert_eq!(
            mock.reads, 0,
            "the read after the failed write must not run"
        );
    }

    /// A failing read inside a poll is a register failure, not a timeout.
    #[test]
    fn a_failed_read_inside_a_poll_is_not_a_timeout() {
        let mut mock = Mock {
            read_error: Some(-19),
            ..Default::default()
        };
        let ops = [MmioOp::Poll32 {
            reg: POLL_REG,
            mask: 1 << 15,
            expect: 0,
        }];

        let outcome = exec_mmio_ops(&mut mock, &ops);

        assert_eq!(outcome, Err(MmioError::Access(-19)));
        assert_eq!(mock.reads, 1, "the poll stops at the first failed read");
    }

    /// The bound is the number of reads, so a caller may tighten it.
    #[test]
    fn the_poll_bound_is_configurable() {
        let mut mock = Mock {
            value: 1 << 15,
            ..Default::default()
        };
        let ops = [MmioOp::Poll32 {
            reg: POLL_REG,
            mask: 1 << 15,
            expect: 0,
        }];

        let outcome = exec_mmio_ops_with_limit(&mut mock, &ops, 7);

        assert_eq!(outcome, Err(MmioError::PollTimeout));
        assert_eq!(mock.reads, 7);
    }

    /// The last value read is returned for the whole sequence.
    #[test]
    fn the_last_read_value_is_returned() {
        let mut mock = Mock {
            value: 0x1234_5678,
            ..Default::default()
        };
        let ops = [
            MmioOp::Read32 { reg: POLL_REG },
            MmioOp::Write32 {
                reg: SENTINEL_REG,
                val: 0,
            },
        ];

        assert_eq!(exec_mmio_ops(&mut mock, &ops), Ok(0x1234_5678));
    }
}
