//! A bounded, read-only readiness criterion for the GM107 memory controller.
//!
//! Evidence class: **[T]** — the register sequence of a stock 580.178.04
//! GM107, observed with Linux mmiotrace inside a disposable one-chip guest
//! (`reports/maxwell-memory-controller-startup.json`,
//! `reports/maxwell-fecs-upload-observation.json`), and **[D]** the board
//! ROM's decoded controller-enable script segment, decoded offline from the
//! measured M10 ROM image
//! (`tools/check_maxwell_memory_controller_startup.py`).
//!
//! ## The scope of this module
//!
//! Everything here comes from **one measured M10** on the T620. The register
//! addresses, the number of enabled partitions and the recorded capacity are
//! that board's, and one board is not an invariant for every GM107. The
//! probe is therefore a **diagnostic for the measured board**, not a
//! GM107-wide readiness contract, and it is not wired into the live path:
//! the live path on this branch has no board-identity check to scope it with.
//!
//! ## What the stock does
//!
//! In the stock capture the memory-controller setup runs well before the
//! Falcons' firmware handoff — the segment below runs about 1.4 s before the
//! GPCCS's capacity read. Earlier PMC and clock accesses precede it as well;
//! the segment is **not** the first act of the memory initialisation.
//!
//! The first command of the matched segment is a **masked write** to the
//! controller-enable register `0x200`: the value the register holds before
//! the write is read, and the write applies a keep mask and a set mask to
//! that value. On the stock card the register held `0x12125` beforehand and
//! the write produced `0xa011212d` — an **exact** match, with no residual
//! difference. A later write in the same capture changes one more bit of
//! the register, so the register's word is not stable across the startup.
//!
//! The masked write is therefore **prestate-dependent**, and it is not a
//! readiness test. It is also not a usable gate: the bits its set mask
//! establishes are already present in the capture *before* the write, so
//! their presence proves nothing about how far the startup got. The
//! controller-enable register is used here only as a phase-specific trace
//! check, never as a readiness condition.
//!
//! ## The criterion
//!
//! The stock driver reads the two framebuffer partition size registers
//! exactly **once each**, after the setup, and both answer the board's
//! recorded capacity. That is the only capacity signal the capture contains,
//! and it is a read, so it can be reproduced without writing anything.
//!
//! The criterion is deliberately bounded:
//!
//! * **at most one read per register**, 32 bits wide; the probe stops at the
//!   first failed access or the first poison word, so the second register
//!   may not be read at all;
//! * a failed access is an error, not a capacity;
//! * a read that answers the poison word of an unposted register is
//!   **refused before it is decoded**, using the driver's own shared
//!   predicate ([`is_unposted_register`]), because a poison word masked
//!   down could carry a plausible capacity;
//! * the two answers are compared with the capacity this board recorded.
//!
//! ## What a match does not mean
//!
//! A capacity that matches proves that the partition size registers are
//! posted and that the card reports the recorded capacity. It does **not**
//! prove that the DRAM is trained for allocation.
//!
//! No GM107-specific training-completion predicate has been established
//! here. The transition at `0x2240c` in the capture is a **write**, not a
//! poll, so it is not a completion test; and the completion predicate this
//! repository does have ([`vbios_devinit`](super::vbios_devinit)) is a
//! **GV100 Devinit** predicate, not a DRAM-training predicate, so it does
//! not transfer to this part.
//!
//! The poison word that the live guest reads back at these registers
//! establishes that the capacity register was **unreadable** at that
//! moment. It does not establish *why*, and in particular it does not
//! identify which earlier operation was missing.
//!
//! So the probe reports what it saw and stops there.
//! [`may_publish_capacity`] is the policy in one place: it is constant
//! `false`, and a caller that published a capacity on the strength of this
//! probe alone would be wrong. The helper is a statement of policy, not
//! enforcement — the allocation path's refusal is a separate decision that
//! lives elsewhere — and it is here so that the reason is written down
//! next to the probe.
//!
//! ## The tests
//!
//! The expectations in the tests come from the recorded stock capture and
//! from the driver's shared poison predicate. They are model tests over a
//! fake register backend: they are **not** a comparison against an executed
//! original trace, and they do not run on hardware.
use super::legacy_hal::pre_gsp_boot::is_unposted_register;
use super::registers::RegisterIo;
use nv_rs_abi::NvStatus;

/// The two framebuffer partition size registers, as BAR0 offsets.
///
/// These are the registers the stock driver reads once each after the
/// memory-controller setup, one per enabled partition of the measured board.
pub const PARTITION_SIZE_REGISTERS: [u32; 2] = [0x0011_020c, 0x0011_120c];

/// The capacity the measured M10 reported for each enabled partition, in MiB.
///
/// The stock capture answers `0x1000` (4,096 MiB) at both registers, which is
/// 8 GiB across the two partitions. One board's value is not an invariant
/// for every GM107, so it is compared and reported, never assumed.
pub const RECORDED_PARTITION_MIB: u32 = 0x1000;

/// The controller-enable register the board ROM's masked write targets.
///
/// It is named here so that a reader can connect this module to the decoded
/// script segment. It is **not** read by the probe: the register's word is
/// not stable across the startup and its set bits are present before the
/// write that sets them, so it cannot carry a readiness verdict.
pub const CONTROLLER_ENABLE_REGISTER: u32 = 0x0000_0200;

/// What the bounded probe observed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// A partition size register answered the poison word of an unposted
    /// register: the memory controller has not posted that partition.
    Unposted {
        /// The register that answered with the poison word.
        register: u32,
    },
    /// Both registers answered, and both answered the recorded capacity.
    CapacityMatches {
        /// The capacity both registers reported, in MiB.
        mib: u32,
    },
    /// Both registers answered, but not with the recorded capacity.
    CapacityDiffers {
        /// The capacity the first register reported, in MiB.
        first_mib: u32,
        /// The capacity the second register reported, in MiB.
        second_mib: u32,
    },
}

/// Why the probe could not reach a verdict.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    /// A partition size register could not be read. The access failed, so
    /// there is no value to decode and no capacity to compare.
    Unreadable {
        /// The register that could not be read.
        register: u32,
        /// The status the access failed with.
        status: NvStatus,
    },
}

/// Reads each partition size register once and reports what the card said.
///
/// The probe is **read-only**: it writes nothing. Each register is read at
/// most once — a failed access or a poison word ends the probe — a failed
/// access is reported as an error rather than as a capacity, and the poison
/// word is refused before any decoding.
///
/// The outcome is an observation about the registers. It is not a statement
/// that the memory is trained for allocation; see [`may_publish_capacity`].
pub fn probe<I: RegisterIo>(io: &mut I) -> Result<Outcome, Error> {
    let mut sizes = [0u32; 2];
    for (index, register) in PARTITION_SIZE_REGISTERS.iter().enumerate() {
        let value = io.read32(*register).map_err(|status| Error::Unreadable {
            register: *register,
            status,
        })?;
        if is_unposted_register(value) {
            return Ok(Outcome::Unposted {
                register: *register,
            });
        }
        sizes[index] = value;
    }
    if sizes[0] == RECORDED_PARTITION_MIB && sizes[1] == RECORDED_PARTITION_MIB {
        Ok(Outcome::CapacityMatches { mib: sizes[0] })
    } else {
        Ok(Outcome::CapacityDiffers {
            first_mib: sizes[0],
            second_mib: sizes[1],
        })
    }
}

/// Whether the observed capacity may be published as the framebuffer size.
///
/// It may not, and this is a constant rather than a runtime decision: the
/// probe observes that the partition size registers are posted, and no
/// GM107-specific evidence has established that the DRAM is trained for
/// allocation.
///
/// This is a **statement of policy, not enforcement**. A caller that ignored
/// it and published a capacity would be wrong; the allocation path's refusal
/// is a separate decision that lives elsewhere. The helper exists so that
/// the reason is written down next to the probe, and so that the day a
/// GM107 training predicate does exist, the one line that has to change is
/// here.
pub const fn may_publish_capacity(_outcome: Outcome) -> bool {
    false
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use std::{vec, vec::Vec};

    /// The poison word the live M10 answered with at both partition size
    /// registers, from the recorded guest run.
    const UNPOSTED: u32 = 0xbadf_1201;

    struct Backend {
        answers: Vec<(u32, Result<u32, NvStatus>)>,
        reads: Vec<u32>,
        writes: Vec<u32>,
    }

    impl Backend {
        fn new(answers: Vec<(u32, Result<u32, NvStatus>)>) -> Self {
            Backend {
                answers,
                reads: Vec::new(),
                writes: Vec::new(),
            }
        }
    }

    impl RegisterIo for Backend {
        fn read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
            self.reads.push(offset);
            for (register, answer) in &self.answers {
                if *register == offset {
                    return *answer;
                }
            }
            Ok(0)
        }

        fn write32(&mut self, offset: u32, _value: u32) -> Result<(), NvStatus> {
            self.writes.push(offset);
            Ok(())
        }
    }

    #[test]
    fn reads_each_partition_register_once_and_writes_nothing() {
        let mut backend = Backend::new(vec![
            (PARTITION_SIZE_REGISTERS[0], Ok(RECORDED_PARTITION_MIB)),
            (PARTITION_SIZE_REGISTERS[1], Ok(RECORDED_PARTITION_MIB)),
        ]);
        let outcome = probe(&mut backend).unwrap();
        assert_eq!(
            outcome,
            Outcome::CapacityMatches {
                mib: RECORDED_PARTITION_MIB
            }
        );
        assert_eq!(
            backend.reads,
            vec![PARTITION_SIZE_REGISTERS[0], PARTITION_SIZE_REGISTERS[1]]
        );
        assert!(backend.writes.is_empty());
    }

    #[test]
    fn refuses_the_poison_word_before_decoding_it() {
        let mut backend = Backend::new(vec![
            (PARTITION_SIZE_REGISTERS[0], Ok(UNPOSTED)),
            (PARTITION_SIZE_REGISTERS[1], Ok(RECORDED_PARTITION_MIB)),
        ]);
        let outcome = probe(&mut backend).unwrap();
        assert_eq!(
            outcome,
            Outcome::Unposted {
                register: PARTITION_SIZE_REGISTERS[0]
            }
        );
        // The probe stopped at the poison word, so the second register was
        // never read.
        assert_eq!(backend.reads, vec![PARTITION_SIZE_REGISTERS[0]]);
    }

    #[test]
    fn reports_a_capacity_that_differs_from_the_recorded_one() {
        let mut backend = Backend::new(vec![
            (PARTITION_SIZE_REGISTERS[0], Ok(0x200)),
            (PARTITION_SIZE_REGISTERS[1], Ok(0x200)),
        ]);
        let outcome = probe(&mut backend).unwrap();
        assert_eq!(
            outcome,
            Outcome::CapacityDiffers {
                first_mib: 0x200,
                second_mib: 0x200
            }
        );
    }

    #[test]
    fn reports_a_read_that_failed_without_reading_the_second_register() {
        let mut backend = Backend::new(vec![(PARTITION_SIZE_REGISTERS[0], Err(NvStatus(0x2f)))]);
        let error = probe(&mut backend).unwrap_err();
        assert_eq!(
            error,
            Error::Unreadable {
                register: PARTITION_SIZE_REGISTERS[0],
                status: NvStatus(0x2f),
            }
        );
        assert_eq!(backend.reads, vec![PARTITION_SIZE_REGISTERS[0]]);
    }

    #[test]
    fn a_matching_capacity_still_refuses_publication() {
        assert!(!may_publish_capacity(Outcome::CapacityMatches {
            mib: RECORDED_PARTITION_MIB,
        }));
        assert!(!may_publish_capacity(Outcome::Unposted {
            register: PARTITION_SIZE_REGISTERS[0],
        }));
    }
}
