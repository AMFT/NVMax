//! Tests of `gr_falcon_upload`: the register sequence the stock 580.178.04
//! driver performed on a GM107, checked against the sizes of the GM107 GR
//! netlist catalog's own regions.
//!
//! These are model tests derived from the observed stock sequence and from
//! the disassembly of the original's own routines. They show what the
//! modelled sequence does on a recording register file; they are not a
//! comparison against an executed original trace, and they are not evidence
//! that a live transfer is safe.
//!
//! The unposted-register cases come from the live one-chip run: a cold start
//! answers the capacity registers with the poison word `0xbadf1200` (FECS)
//! and `0xbadf3000` (GPCCS), and a scoped pulse of the PMC's bits 8 and 12
//! posts the FECS's register, so that it reads `0x1060`, while the GPCCS's
//! register stays unposted.
extern crate std;
use super::*;
use std::vec::Vec;

/// The GM107 catalog's four region sizes, from `reports/gm107-firmware-pack.json`.
const FECS_CODE: usize = 16_212;
const FECS_DATA: usize = 1_944;
const GPCCS_CODE: usize = 9_309;
const GPCCS_DATA: usize = 2_044;

/// The capacities the stock driver read on that GM107.
const FECS_CAPACITY: u32 = 0x1060;
const GPCCS_CAPACITY: u32 = 0xc38;

/// The poison words an unposted register answers with on the live card.
const UNPOSTED_FECS: u32 = 0xbadf_1200;
const UNPOSTED_GPCCS: u32 = 0xbadf_3000;

/// A register file that records every access in one ordered stream.
#[derive(Default)]
struct Recorder {
    stream: Vec<(u8, u32, u32)>,
    fecs_capacity: u32,
    gpccs_capacity: u32,
}

impl Recorder {
    fn with_capacities(fecs: u32, gpccs: u32) -> Self {
        Recorder {
            stream: Vec::new(),
            fecs_capacity: fecs,
            gpccs_capacity: gpccs,
        }
    }

    fn writes(&self) -> Vec<(u32, u32)> {
        self.stream
            .iter()
            .filter(|entry| entry.0 == b'W')
            .map(|entry| (entry.1, entry.2))
            .collect()
    }

    fn writes_to(&self, offset: u32) -> Vec<u32> {
        self.writes()
            .into_iter()
            .filter(|(at, _)| *at == offset)
            .map(|(_, value)| value)
            .collect()
    }

    /// The position of the first access to an offset, in the whole stream.
    fn position_of(&self, offset: u32) -> Option<usize> {
        self.stream.iter().position(|entry| entry.1 == offset)
    }

    /// The access at a position of the whole stream.
    fn at(&self, position: usize) -> (u8, u32, u32) {
        self.stream[position]
    }
}

impl Io for Recorder {
    fn read32(&mut self, offset: u32) -> Result<u32, i32> {
        self.stream.push((b'R', offset, 0));
        if offset == FECS.capacity_register {
            return Ok(self.fecs_capacity);
        }
        if offset == GPCCS.capacity_register {
            return Ok(self.gpccs_capacity);
        }
        // A read of anything else is a bug in the sequence: the upload reads
        // nothing but the two capacity registers.
        panic!("unexpected read at {offset:#x}");
    }

    fn write32(&mut self, offset: u32, value: u32) -> Result<(), i32> {
        self.stream.push((b'W', offset, value));
        Ok(())
    }
}

fn sized(length: usize, seed: u8) -> Vec<u8> {
    (0..length).map(|index| seed ^ (index as u8)).collect()
}

/// The `index`th little-endian word of a region.
fn data_word(region: &[u8], index: usize) -> u32 {
    u32::from_le_bytes([
        region[index * 4],
        region[index * 4 + 1],
        region[index * 4 + 2],
        region[index * 4 + 3],
    ])
}

/// The stock sequence, as the capture recorded it.
#[test]
fn the_gpccs_upload_matches_the_observed_sequence() {
    let mut io = Recorder::with_capacities(FECS_CAPACITY, GPCCS_CAPACITY);
    let outcome = upload_sequence(
        &mut io,
        &GPCCS,
        &sized(GPCCS_CODE, 0x5a),
        &sized(GPCCS_DATA, 0x3c),
    )
    .expect("the GPCCS upload");

    // The data region goes to the data memory, then the code region to the
    // instruction memory, then the zero-fill, then the pre-start, then the
    // start.
    let writes = io.writes();
    assert_eq!(writes[0], (GPCCS_BASE + DMEMC, MEMC_AINCW));
    assert_eq!(
        writes[1],
        (GPCCS_BASE + DMEMD, data_word(&sized(GPCCS_DATA, 0x3c), 0))
    );
    assert!(writes.iter().any(|(at, _)| *at == GPCCS_BASE + IMEMC));
    assert!(writes.iter().any(|(at, _)| *at == GPCCS_BASE + IMEMT));

    // The observed counts: 511 data words, 2,432 instruction words and 38
    // tags.
    assert_eq!(outcome.dmem_words, 511);
    assert_eq!(outcome.imem_words, 2_432);
    assert_eq!(outcome.imem_tags, 38);
    assert_eq!(outcome.zero_fill_bytes, 9_728 - 9_312);
    assert_eq!(outcome.capacity_bytes, 14_336);
    assert_eq!(outcome.required_bytes, 9_728);

    // The tags are 0, 1, 2, ... with no gap.
    let tags = io.writes_to(GPCCS_BASE + IMEMT);
    assert_eq!(tags, (0..38).collect::<Vec<u32>>());

    // The pre-start of the GPCCS is one write, and the start is the last.
    let pre_start = io
        .position_of(GPCCS_BASE + PRESTART_ZERO)
        .expect("the pre-start");
    let start = io.position_of(GPCCS_BASE + CPUCTL).expect("the start");
    assert_eq!(io.at(start), (b'W', GPCCS_BASE + CPUCTL, CPUCTL_START));
    assert!(pre_start < start);
    // The GPCCS pre-start does not write the mask register.
    assert!(io.position_of(GPCCS_BASE + PRESTART_MASK).is_none());
}

#[test]
fn the_fecs_upload_matches_the_observed_sequence() {
    let mut io = Recorder::with_capacities(FECS_CAPACITY, GPCCS_CAPACITY);
    let outcome = upload_sequence(
        &mut io,
        &FECS,
        &sized(FECS_CODE, 0x5a),
        &sized(FECS_DATA, 0x3c),
    )
    .expect("the FECS upload");

    // The observed counts: 486 data words, 4,160 instruction words and 65
    // tags.
    assert_eq!(outcome.dmem_words, 486);
    assert_eq!(outcome.imem_words, 4_160);
    assert_eq!(outcome.imem_tags, 65);
    assert_eq!(outcome.zero_fill_bytes, 16_640 - 16_212);
    assert_eq!(outcome.capacity_bytes, 24_576);
    assert_eq!(outcome.required_bytes, 16_640);

    let tags = io.writes_to(FECS_BASE + IMEMT);
    assert_eq!(tags, (0..65).collect::<Vec<u32>>());

    // The FECS pre-start writes the mask register and then the zero
    // register, and the start follows them.
    let mask = io
        .position_of(FECS_BASE + PRESTART_MASK)
        .expect("the mask write");
    let zero = io
        .position_of(FECS_BASE + PRESTART_ZERO)
        .expect("the zero write");
    let start = io.position_of(FECS_BASE + CPUCTL).expect("the start");
    assert!(mask < zero && zero < start);
    assert_eq!(
        io.at(mask),
        (b'W', FECS_BASE + PRESTART_MASK, PRESTART_MASK_VALUE)
    );
    assert_eq!(io.at(zero), (b'W', FECS_BASE + PRESTART_ZERO, 0));
    assert_eq!(io.at(start), (b'W', FECS_BASE + CPUCTL, CPUCTL_START));
}

#[test]
fn the_handoff_starts_the_gpccs_before_the_fecs() {
    let mut io = Recorder::with_capacities(FECS_CAPACITY, GPCCS_CAPACITY);
    handoff(
        &mut io,
        CapacityOrder::Observed,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect("the handoff");

    let gpccs_start = io
        .position_of(GPCCS_BASE + CPUCTL)
        .expect("the GPCCS start");
    let fecs_start = io.position_of(FECS_BASE + CPUCTL).expect("the FECS start");
    assert!(gpccs_start < fecs_start);
}

#[test]
fn the_odd_byte_is_carried_in_the_last_word() {
    // The GPCCS instruction region of the GM107 is 9,309 bytes. The capture
    // cannot tell a carried byte from a dropped one, because the catalog's
    // last byte is zero. This module carries it, and this test pins that.
    let mut io = Recorder::with_capacities(FECS_CAPACITY, GPCCS_CAPACITY);
    let mut code = sized(GPCCS_CODE, 0x5a);
    let last = code.len() - 1;
    code[last] = 0x7e;
    upload_sequence(&mut io, &GPCCS, &code, &sized(GPCCS_DATA, 0x3c)).expect("the upload");

    let words = io.writes_to(GPCCS_BASE + IMEMD);
    // The word that carries the region's final byte is the one that holds
    // the last three bytes of the region and the carried byte.
    let carried = words[GPCCS_CODE / 4];
    assert_eq!(carried & 0xff, 0x7e);
    // The bytes above it in that word are zero.
    assert_eq!(carried >> 8, 0);
}

/// The required size uses the original's own rounding: the code image is
/// rounded **down** to whole words, and that is rounded down again to a
/// 256-byte boundary. For 255 bytes the two roundings give 252 and 256, and
/// only the first is the original's.
#[test]
fn the_required_size_rounds_the_code_image_down() {
    assert_eq!(required_bytes(255), Ok(512));
    assert_eq!(required_bytes(256), Ok(768));
    assert_eq!(required_bytes(0), Ok(512));
    // The GM107's own sizes.
    assert_eq!(required_bytes(FECS_CODE as u32), Ok(16_640));
    assert_eq!(required_bytes(GPCCS_CODE as u32), Ok(9_728));
    // The arithmetic cannot overflow.
    assert_eq!(required_bytes(u32::MAX), Err(Error::Arithmetic));
}

#[test]
fn a_capacity_that_cannot_hold_the_image_stops_the_handoff_before_any_write() {
    // The GPCCS can hold its image; the FECS cannot hold its own. With the
    // capacities read before any write, the GPCCS must not be started.
    // The raw register value 0x10 is a capacity of 16 * 256 = 4,096 bytes.
    let mut io = Recorder::with_capacities(0x10, GPCCS_CAPACITY);
    let error = handoff(
        &mut io,
        CapacityOrder::BeforeAnyWrite,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect_err("the FECS capacity is too small");
    assert_eq!(
        error,
        Error::CapacityTooSmall {
            engine: "fecs",
            capacity: 4_096,
            required: 16_640,
        }
    );
    // Nothing was written: the check comes before the first write.
    assert!(io.writes().is_empty());
}

#[test]
fn an_absent_capacity_stops_the_handoff_before_any_write() {
    let mut io = Recorder::with_capacities(0, 0);
    let error = handoff(
        &mut io,
        CapacityOrder::BeforeAnyWrite,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect_err("the GPCCS capacity is absent");
    assert_eq!(
        error,
        Error::CapacityTooSmall {
            engine: "gpccs",
            capacity: 0,
            required: 9_728,
        }
    );
    assert!(io.writes().is_empty());
}

/// A capacity register that reads as the driver's error sentinel is not a
/// capacity. Masked down to its low byte it would look like a healthy IMEM.
#[test]
fn a_capacity_that_could_not_be_read_is_refused() {
    let mut io = Recorder::with_capacities(FECS_CAPACITY, GPCCS_CAPACITY);
    io.gpccs_capacity = u32::MAX;
    let error = upload_sequence(
        &mut io,
        &GPCCS,
        &sized(GPCCS_CODE, 0x5a),
        &sized(GPCCS_DATA, 0x3c),
    )
    .expect_err("the capacity register did not read");
    assert_eq!(error, Error::CapacityUnavailable { engine: "gpccs" });
    assert!(io.writes().is_empty());
}

/// The poison words of the unposted registers are the driver's own.
///
/// The predicate is shared with the rest of the driver, so "not a value"
/// means the same thing here as it does where a context size is read.
#[test]
fn the_poison_words_are_the_drivers_own_poison() {
    assert!(super::super::legacy_hal::pre_gsp_boot::is_unposted_register(UNPOSTED_FECS));
    assert!(super::super::legacy_hal::pre_gsp_boot::is_unposted_register(UNPOSTED_GPCCS));
    assert!(!super::super::legacy_hal::pre_gsp_boot::is_unposted_register(FECS_CAPACITY));
    assert!(!super::super::legacy_hal::pre_gsp_boot::is_unposted_register(GPCCS_CAPACITY));
}

/// An unposted capacity register is refused, and nothing is written.
///
/// The live card answers a cold start with the poison word: `0xbadf1200` at
/// the FECS's capacity register and `0xbadf3000` at the GPCCS's. The check
/// is on the word itself, before it is masked down to the capacity's low
/// byte — a poison word with a different low half would otherwise look like
/// a healthy IMEM.
#[test]
fn an_unposted_capacity_register_is_refused_before_any_write() {
    // The GPCCS is unposted and the FECS is healthy.
    let mut io = Recorder::with_capacities(FECS_CAPACITY, UNPOSTED_GPCCS);
    let error = handoff(
        &mut io,
        CapacityOrder::BeforeAnyWrite,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect_err("the GPCCS capacity register is not posted");
    assert_eq!(
        error,
        Error::CapacityUnposted {
            engine: "gpccs",
            raw: UNPOSTED_GPCCS,
        }
    );
    assert!(io.writes().is_empty());

    // The FECS is unposted and the GPCCS is healthy.
    let mut io = Recorder::with_capacities(UNPOSTED_FECS, GPCCS_CAPACITY);
    let error = handoff(
        &mut io,
        CapacityOrder::BeforeAnyWrite,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect_err("the FECS capacity register is not posted");
    assert_eq!(
        error,
        Error::CapacityUnposted {
            engine: "fecs",
            raw: UNPOSTED_FECS,
        }
    );
    // Neither engine was started: the capacities are read before the first
    // write, so a poisoned one stops the handoff while the card is idle.
    assert!(io.writes().is_empty());
}

/// The reason the live path reads both capacities first.
///
/// With the observed order — the order the stock driver uses — a poisoned
/// FECS is discovered only after the GPCCS has been started, and the card
/// is left with one engine running and the other refused.
#[test]
fn the_observed_order_starts_one_engine_before_the_other_is_refused() {
    let mut io = Recorder::with_capacities(UNPOSTED_FECS, GPCCS_CAPACITY);
    let error = handoff(
        &mut io,
        CapacityOrder::Observed,
        &sized(FECS_CODE, 0x11),
        &sized(FECS_DATA, 0x22),
        &sized(GPCCS_CODE, 0x33),
        &sized(GPCCS_DATA, 0x44),
    )
    .expect_err("the FECS capacity register is not posted");
    assert_eq!(
        error,
        Error::CapacityUnposted {
            engine: "fecs",
            raw: UNPOSTED_FECS,
        }
    );
    // The GPCCS has been started already.
    assert!(io.position_of(GPCCS_BASE + CPUCTL).is_some());
    assert!(io.position_of(FECS_BASE + CPUCTL).is_none());
}

#[test]
fn a_failed_register_access_keeps_its_errno() {
    struct Failing;
    impl Io for Failing {
        fn read32(&mut self, _offset: u32) -> Result<u32, i32> {
            Err(-5)
        }
        fn write32(&mut self, _offset: u32, _value: u32) -> Result<(), i32> {
            Ok(())
        }
    }
    let error =
        upload_sequence(&mut Failing, &FECS, &[0; 4], &[0; 4]).expect_err("the read failed");
    assert_eq!(error, Error::Register(-5));
}
