//! The GM107 native prelude: the three register sequences the stock driver
//! runs between the acknowledged reset and the board's first script.
//!
//! Evidence class: **[T]** for what the stock capture shows, and **[A]** for
//! what the disassembly of the original 580.178.04 object shows. The
//! disassembly claims are re-checked offline against the object by
//! `tools/check_maxwell_mc_native_prelude.py`, which also cross-checks the
//! capture. Nothing here touches hardware.
//!
//! ## What this does not establish
//!
//! This module models the **shape** of three register sequences. It does
//! **not** establish cold framebuffer readiness, and it does **not** qualify
//! this sequence for live use. The live path stays fail-closed: this module
//! is offline, it is not wired into any MMIO path, and no module parameter
//! reaches it.
//!
//! ## Why these three
//!
//! The stock capture holds 23 BAR0 accesses between the acknowledged reset
//! (capture line 78818) and the first board script (capture line 78842).
//! Sixteen of them are accounted for by the original's own routines: five
//! read-modify-write register pairs in `_nv018637rm` (lines 78821-78830),
//! five in `_nv020717rm` (lines 78836-78840) and one in `_nv020720rm`
//! (line 78841). The remaining **seven** are the ones this module models:
//!
//! | capture lines | access | modelled by |
//! |---|---|---|
//! | 78819-78820 | read `0x1100`, write `0x1140` | [`BusInterrupt`] |
//! | 78831-78832 | write `0x9410`, write `0x9400` | [`HostTime`] |
//! | 78833-78835 | read `0x2240c`, read `0x2240c`, write `0x2240c` | [`PartitionBit`] |
//!
//! ## What is derived and what is not
//!
//! Derived, and modelled here:
//!
//! * **the host time source** — the original asks the operating system for
//!   the *system* time, not the monotonic clock, converts it to nanoseconds
//!   since the Unix epoch and writes it as a 64-bit pair, **high word first**;
//! * **the partition-bit selector** — which register and which bit a
//!   selector names, and the read-modify-write the original performs;
//! * **the bus interrupt mask** — the register the mask lives in, and the
//!   fact that the written value does **not** depend on the status read.
//!
//! Not derived, and **not** modelled:
//!
//! * which routine of the original writes the bus mask value `0x8c0001fe`.
//!   The value is not a constant anywhere in the object, which is
//!   **compatible** with the accumulated content of a chip-object field, but
//!   that does not prove that this field produced it, and it does not
//!   identify which of the two helpers ran;
//! * which of the two partition selectors the early capture used — see
//!   [`PartitionBit::selector_is_ambiguous`];
//! * the routine that *invokes* the partition-bit selector. The original
//!   installs it as a method slot, so the call site is an indirect call
//!   whose arguments were not traced. What the relocation-resolved object
//!   does show is **two observed installation sites** for the writer, both
//!   inside `_nv005982rm`, both at slot `+0x610`; and that the displacement
//!   `+0x610` names a different method on each of the many object types
//!   that use it, so the displacement alone does not identify the caller.
//!   Two candidate dispatches do match the capture's shape — selector 2,
//!   an argument of zero, and the slot's own object as the receiver — but
//!   they are candidates, and neither is proved to be the one that ran.
//!
//! ## The order is the original's
//!
//! The original writes the **high** word of the timestamp first and the low
//! word second. A reader that latches on the high word therefore sees a
//! consistent pair only in that order, and this module keeps it.
use core::fmt;

/// The bus interrupt status register, `0x1100`.
///
/// The original reads it for the pending bus interrupts, and one routine of
/// the original writes to it as well — but only on a branch the capture did
/// not take; see [`CAPTURED_ACKNOWLEDGE_WRITE`].
///
/// The capture reads `0x0` after it wrote `0xc`. That the word did not
/// persist is an **observation**. Whether the register is write-one-to-clear
/// is **not established**: the routine that wrote it was not identified, and
/// another agent could have cleared it.
pub const BUS_INTERRUPT_STATUS: u32 = 0x0000_1100;

/// The status the capture read before it acknowledged, at capture lines
/// 80692 and 80693.
pub const CAPTURED_ACKNOWLEDGE_STATUS: u32 = 0x4;

/// The value the capture wrote to the status register to acknowledge, at
/// capture line 80694.
///
/// This is an **observation of one capture**, not a rule of the original.
/// The written word is the status that was read with
/// [`CAPTURED_ACKNOWLEDGE_BIT`] added, but the routine that wrote it was
/// not identified: the original's own acknowledge routine is conditional on
/// a bit of an earlier status read, which the capture's status did not
/// carry, and the routines it dispatches to were not traced.
/// **This constant is not a way to acknowledge.**
pub const CAPTURED_ACKNOWLEDGE_WRITE: u32 = 0xc;

/// The difference between the value the capture wrote and the value it read:
/// `0xc - 0x4`.
pub const CAPTURED_ACKNOWLEDGE_BIT: u32 = 8;

/// The bus interrupt mask register, `0x1140`.
pub const BUS_INTERRUPT_MASK: u32 = 0x0000_1140;

/// The offset of the chip-object field that mirrors the bus interrupt mask.
pub const BUS_MASK_FIELD: u32 = 0x668;

/// The register the partition-bit selector reads and writes for selector 0.
pub const PARTITION_BIT_REGISTER_ZERO: u32 = 0x0002_2408;

/// The register the partition-bit selector reads and writes for selectors 1
/// and 2.
pub const PARTITION_BIT_REGISTER: u32 = 0x0002_240c;

/// The host-time register pair. The **low** word is at `0x9400` and the
/// **high** word at `0x9410`.
pub const HOST_TIME_LOW: u32 = 0x0000_9400;
/// The high word of the host-time register pair.
pub const HOST_TIME_HIGH: u32 = 0x0000_9410;

/// The status register the original reads before it programs the host time.
pub const HOST_TIME_STATUS: u32 = 0x0000_9430;

/// The bit of [`HOST_TIME_STATUS`] that asks for the host time.
pub const HOST_TIME_STATUS_BIT: u8 = 4;

/// Why a request was refused.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    /// The selector names no partition bit the original implements.
    UnsupportedSelector(u32),
}

/// The bus interrupt mask and the pending status.
///
/// The original's own model, from `_nv018492rm`: the pending status lives in
/// [`BUS_INTERRUPT_STATUS`] and the enabled mask in [`BUS_INTERRUPT_MASK`],
/// and the interrupts that are both pending and enabled are the two
/// **and**ed together.
///
/// The mask is *accumulated* in the chip object, at [`BUS_MASK_FIELD`], and
/// written back to the register whenever it changes. The original's mask
/// helpers OR a **constant** group of bits into that field
/// (`_nv018466rm` ORs `0xc`, `_nv018468rm` ORs `0xe`), so **the value
/// written to the register does not depend on what the status register
/// reads**. That is a property of the original, and it is what separates
/// "program the mask" from "acknowledge what is pending".
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BusInterrupt {
    /// The mask as the chip object holds it.
    pub mask: u32,
}

impl BusInterrupt {
    /// A mask object with the given accumulated value.
    pub fn new(mask: u32) -> Self {
        Self { mask }
    }

    /// The mask after OR-ing a group of bits into the accumulated field.
    ///
    /// This is what the original's mask helpers do: the value in the field
    /// is OR-ed with a constant and written back to both the field and the
    /// register.
    pub fn after_or(&self, bits: u32) -> Self {
        Self {
            mask: self.mask | bits,
        }
    }

    /// The value the original would write to [`BUS_INTERRUPT_MASK`].
    pub fn register_value(&self) -> u32 {
        self.mask
    }

    /// The pending interrupts that the mask also enables.
    ///
    /// This is `_nv018492rm`: the status read and the mask read are
    /// **and**ed.
    pub fn pending_and_enabled(&self, status: u32) -> u32 {
        status & self.mask
    }

    /// Whether an accumulated value could have produced a captured mask.
    ///
    /// The original's helpers OR a constant group of bits into the
    /// accumulated field and write the result out, so a captured value is
    /// consistent with a helper when some accumulated value OR-ed with the
    /// helper's group gives exactly the captured value.
    ///
    /// This is what the captured value `0x8c0001fe` can and cannot say: it
    /// is consistent with **both** helpers, so it identifies neither.
    pub fn prior_is_consistent(prior: u32, bits: u32, captured: u32) -> bool {
        (prior | bits) == captured
    }

    /// The lowest accumulated value that could have produced a captured mask.
    ///
    /// `None` when the helper's group sets a bit the captured value does
    /// not have, because then no accumulated value could have produced it.
    pub fn minimum_prior(bits: u32, captured: u32) -> Option<u32> {
        if bits & !captured != 0 {
            return None;
        }
        Some(captured & !bits)
    }

    /// How many accumulated values could have produced a captured mask.
    ///
    /// The helper's group pins the bits it sets: those may or may not have
    /// been set already, and each combination is a different accumulated
    /// value. Every other bit of the captured value was already set, so it
    /// is fixed.
    pub fn prior_count(bits: u32, captured: u32) -> Option<u64> {
        if bits & !captured != 0 {
            return None;
        }
        Some(1u64 << (captured & bits).count_ones())
    }
}

/// The host time the original writes into the register pair.
///
/// The original asks the operating system for the **system** time — the
/// wall clock — not the monotonic clock, and converts the (seconds,
/// microseconds) answer to nanoseconds since the Unix epoch. The capture
/// corroborates that: the pair written at capture line 78831-78832 decodes
/// to a wall-clock second inside the minute the capture file was written,
/// while the capture's own monotonic clock reads 7.42 s at that event.
///
/// The two words are written **high first, low second**, and that order is
/// the original's. The instructions establish the *order* of the two writes
/// and nothing more: they do not say how a reader latches the pair.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HostTime {
    /// Nanoseconds since the Unix epoch.
    pub nanoseconds: u64,
}

impl HostTime {
    /// Converts the operating system's (seconds, microseconds) answer into
    /// nanoseconds since the Unix epoch, exactly as the original does:
    /// `(seconds * 1_000_000 + microseconds) * 1_000`.
    ///
    /// The multiplication is done in 64 bits, so a large seconds value
    /// cannot wrap.
    pub fn from_system_time(seconds: u32, microseconds: u32) -> Self {
        let nanoseconds = (u64::from(seconds) * 1_000_000 + u64::from(microseconds)) * 1_000;
        Self { nanoseconds }
    }

    /// The value the original writes to [`HOST_TIME_HIGH`].
    pub fn high_word(&self) -> u32 {
        (self.nanoseconds >> 32) as u32
    }

    /// The value the original writes to [`HOST_TIME_LOW`].
    pub fn low_word(&self) -> u32 {
        self.nanoseconds as u32
    }

    /// The two register writes the original makes, **in order**: the high
    /// word first, then the low word.
    pub fn writes(&self) -> [(u32, u32); 2] {
        [
            (HOST_TIME_HIGH, self.high_word()),
            (HOST_TIME_LOW, self.low_word()),
        ]
    }
}

/// What the original's partition-bit read answers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PartitionRead {
    /// The named bit was read out of the named register.
    Bit {
        /// The register the selector names.
        register: u32,
        /// The value of the named bit.
        bit: u32,
    },
    /// The selector is one the original knows but that names no bit. It
    /// answers zero **without reading the register**.
    NoBit,
}

/// The partition-bit selector.
///
/// The original's selector names a register and a bit inside it:
///
/// | selector | register | bit |
/// |---|---|---|
/// | 0 | [`PARTITION_BIT_REGISTER_ZERO`] | 0 |
/// | 1 | [`PARTITION_BIT_REGISTER`] | 0 |
/// | 2 | [`PARTITION_BIT_REGISTER`] | 1 |
///
/// The **write** path supports exactly those three selectors and refuses
/// every other one, without writing the register. The **read** path accepts
/// the same three and answers zero for the selectors 3 to 9 that it knows
/// about, and refuses anything above that.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PartitionBit;

impl PartitionBit {
    /// The register a selector names.
    pub fn register(selector: u32) -> Result<u32, Error> {
        match selector {
            0 => Ok(PARTITION_BIT_REGISTER_ZERO),
            1 | 2 => Ok(PARTITION_BIT_REGISTER),
            _ => Err(Error::UnsupportedSelector(selector)),
        }
    }

    /// The bit inside that register a selector names, as a mask.
    pub fn mask(selector: u32) -> Result<u32, Error> {
        match selector {
            0 | 1 => Ok(1),
            2 => Ok(2),
            _ => Err(Error::UnsupportedSelector(selector)),
        }
    }

    /// The bit a selector names, read out of a register's value.
    ///
    /// This is the original's read path for the three selectors it
    /// implements. The selectors it knows but that name no bit answer zero
    /// **without reading the register at all**, which
    /// [`PartitionRead::NoBit`] records.
    pub fn read(selector: u32, register_value: u32) -> Result<PartitionRead, Error> {
        if (3..=9).contains(&selector) {
            return Ok(PartitionRead::NoBit);
        }
        let mask = Self::mask(selector)?;
        Ok(PartitionRead::Bit {
            register: Self::register(selector)?,
            bit: (register_value & mask) >> mask.trailing_zeros(),
        })
    }

    /// The value the register holds after the original's write.
    ///
    /// The original reads the register, clears the selected bit, and sets it
    /// from the **low bit of the argument**:
    ///
    /// ```text
    /// new = (old & !mask) | ((argument & 1) * mask)
    /// ```
    ///
    /// Only the argument's low bit is used. The argument is not a count and
    /// not a value: the original reduces it to one bit before it uses it.
    pub fn write(selector: u32, old: u32, argument: u32) -> Result<u32, Error> {
        let mask = Self::mask(selector)?;
        Ok((old & !mask) | ((argument & 1) * mask))
    }

    /// Whether a capture can tell two selectors apart.
    ///
    /// The early capture writes `0x0` to [`PARTITION_BIT_REGISTER`], and
    /// both selector 1 and selector 2 write `0x0` there when the register
    /// already reads `0x0` and the argument's low bit is clear. The capture
    /// therefore **cannot** say which of the two it used.
    pub fn selector_is_ambiguous(selector: u32) -> bool {
        selector == 1 || selector == 2
    }
}

/// The state the original's status register carries for the host time.
///
/// The original reads [`HOST_TIME_STATUS`] and only programs the host time
/// when bit [`HOST_TIME_STATUS_BIT`] is set. The stock capture contains no
/// access to that register at all, which **favours** the unconditional
/// writer over the conditional one; it does not prove which of the two ran,
/// because the dispatch is through a method slot that was not traced.
pub fn host_time_requested(status: u32) -> bool {
    status & (1 << HOST_TIME_STATUS_BIT) != 0
}

/// A small description of a sequence, used by the reports.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    /// A read of a register.
    Read(u32),
    /// A write of a register.
    Write(u32, u32),
}

impl fmt::Display for Step {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Read(register) => write!(formatter, "R {register:#07x}"),
            Self::Write(register, value) => write!(formatter, "W {register:#07x} {value:#010x}"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_partition_selector_names_its_register_and_bit() {
        assert_eq!(PartitionBit::register(0), Ok(PARTITION_BIT_REGISTER_ZERO));
        assert_eq!(PartitionBit::register(1), Ok(PARTITION_BIT_REGISTER));
        assert_eq!(PartitionBit::register(2), Ok(PARTITION_BIT_REGISTER));
        assert_eq!(PartitionBit::mask(0), Ok(1));
        assert_eq!(PartitionBit::mask(1), Ok(1));
        assert_eq!(PartitionBit::mask(2), Ok(2));
    }

    #[test]
    fn the_partition_write_refuses_a_selector_it_does_not_implement() {
        for selector in [3u32, 4, 9, 0x10, u32::MAX] {
            assert_eq!(
                PartitionBit::register(selector),
                Err(Error::UnsupportedSelector(selector))
            );
            assert_eq!(
                PartitionBit::mask(selector),
                Err(Error::UnsupportedSelector(selector))
            );
            assert_eq!(
                PartitionBit::write(selector, 0xffff_ffff, 1),
                Err(Error::UnsupportedSelector(selector))
            );
        }
    }

    #[test]
    fn the_partition_write_replaces_only_its_own_bit() {
        // selector 1 owns bit 0 of 0x2240c
        assert_eq!(PartitionBit::write(1, 0b1010, 1), Ok(0b1011));
        assert_eq!(PartitionBit::write(1, 0b1010, 0), Ok(0b1010));
        // selector 2 owns bit 1 of the same register
        assert_eq!(PartitionBit::write(2, 0b0000, 1), Ok(0b0010));
        assert_eq!(PartitionBit::write(2, 0b0000, 0), Ok(0b0000));
        // selector 0 owns bit 0 of the other register
        assert_eq!(PartitionBit::write(0, 0b1100, 1), Ok(0b1101));
    }

    #[test]
    fn the_partition_write_uses_only_the_low_bit_of_its_argument() {
        // every argument with the same low bit produces the same value
        for argument in [0u32, 2, 4, 0xffff_fffe] {
            assert_eq!(
                PartitionBit::write(1, 0b0100, argument),
                PartitionBit::write(1, 0b0100, argument & 1)
            );
        }
        assert_eq!(PartitionBit::write(1, 0b0100, 2), Ok(0b0100));
        assert_eq!(PartitionBit::write(1, 0b0100, 3), Ok(0b0101));
    }

    #[test]
    fn the_partition_read_extracts_the_named_bit() {
        assert_eq!(
            PartitionBit::read(1, 0b0101),
            Ok(PartitionRead::Bit {
                register: PARTITION_BIT_REGISTER,
                bit: 1
            })
        );
        assert_eq!(
            PartitionBit::read(1, 0b0100),
            Ok(PartitionRead::Bit {
                register: PARTITION_BIT_REGISTER,
                bit: 0
            })
        );
        assert_eq!(
            PartitionBit::read(2, 0b0110),
            Ok(PartitionRead::Bit {
                register: PARTITION_BIT_REGISTER,
                bit: 1
            })
        );
        assert_eq!(
            PartitionBit::read(2, 0b0101),
            Ok(PartitionRead::Bit {
                register: PARTITION_BIT_REGISTER,
                bit: 0
            })
        );
        assert_eq!(
            PartitionBit::read(0, 0b0001),
            Ok(PartitionRead::Bit {
                register: PARTITION_BIT_REGISTER_ZERO,
                bit: 1
            })
        );
    }

    #[test]
    fn the_partition_read_answers_zero_without_a_register_access() {
        // the selectors the original knows but that name no bit
        for selector in [3u32, 4, 5, 6, 7, 8, 9] {
            assert_eq!(
                PartitionBit::read(selector, 0xffff_ffff),
                Ok(PartitionRead::NoBit)
            );
        }
        // the original refuses anything above that
        for selector in [10u32, 11, 0x100, u32::MAX] {
            assert_eq!(
                PartitionBit::read(selector, 0),
                Err(Error::UnsupportedSelector(selector))
            );
        }
        // and the write path implements only the three selectors
        for selector in [3u32, 9, 10] {
            assert_eq!(
                PartitionBit::write(selector, 0, 1),
                Err(Error::UnsupportedSelector(selector))
            );
        }
    }

    #[test]
    fn the_early_capture_cannot_separate_selectors_one_and_two() {
        // both selectors write zero to 0x2240c when the register reads zero
        assert_eq!(PartitionBit::write(1, 0, 0), Ok(0));
        assert_eq!(PartitionBit::write(2, 0, 0), Ok(0));
        assert!(PartitionBit::selector_is_ambiguous(1));
        assert!(PartitionBit::selector_is_ambiguous(2));
        // selector 0 is separated by the register it names
        assert!(!PartitionBit::selector_is_ambiguous(0));
        assert_eq!(PartitionBit::register(0), Ok(PARTITION_BIT_REGISTER_ZERO));
        assert_ne!(
            PartitionBit::register(0),
            PartitionBit::register(1),
            "selector 0 is the only one that reaches the other register"
        );
    }

    #[test]
    fn the_host_time_is_nanoseconds_since_the_epoch() {
        let time = HostTime::from_system_time(1_796_246_197, 471_871);
        assert_eq!(time.nanoseconds, 1_796_246_197_471_871_000);
        assert_eq!(time.high_word(), 0x18ed_8c66);
        assert_eq!(time.low_word(), 0x5175_0018);
    }

    #[test]
    fn the_host_time_writes_the_high_word_first() {
        let time = HostTime::from_system_time(1_796_246_197, 471_871);
        let writes = time.writes();
        assert_eq!(writes[0], (HOST_TIME_HIGH, 0x18ed_8c66));
        assert_eq!(writes[1], (HOST_TIME_LOW, 0x5175_0018));
    }

    #[test]
    fn the_host_time_conversion_does_not_wrap() {
        // the largest seconds value the operating system may report, with
        // the largest microsecond value
        let time = HostTime::from_system_time(u32::MAX, 999_999);
        assert_eq!(
            time.nanoseconds,
            (u64::from(u32::MAX) * 1_000_000 + 999_999) * 1_000
        );
        assert!(time.nanoseconds > u64::from(u32::MAX));
        // and the round trip through the two words is lossless
        let rebuilt = (u64::from(time.high_word()) << 32) | u64::from(time.low_word());
        assert_eq!(rebuilt, time.nanoseconds);
    }

    #[test]
    fn the_host_time_handles_the_smallest_answers() {
        let time = HostTime::from_system_time(0, 0);
        assert_eq!(time.nanoseconds, 0);
        assert_eq!(time.high_word(), 0);
        assert_eq!(time.low_word(), 0);
        let time = HostTime::from_system_time(0, 1);
        assert_eq!(time.nanoseconds, 1_000);
    }

    #[test]
    fn the_bus_mask_does_not_depend_on_the_status_read() {
        // the original's mask helpers OR a constant into the accumulated
        // field and write that back, so the value written to the mask
        // register is the same whatever the status register reads
        for status in [0u32, 0x4, 0xffff_ffff, 0x8000_0000] {
            let bus = BusInterrupt::new(0x8c00_01f0).after_or(0xe);
            assert_eq!(bus.register_value(), 0x8c00_01fe, "status {status:#x}");
            // the status only reaches the pending query
            assert_eq!(bus.pending_and_enabled(status), status & 0x8c00_01fe);
        }
    }

    #[test]
    fn the_captured_mask_value_identifies_neither_helper() {
        // the value the capture wrote to the mask register
        let captured = 0x8c00_01fe;
        // the two helpers' constant groups: 0xc and 0xe
        for bits in [0xcu32, 0xe] {
            // the value is consistent with a helper: an accumulated value
            // OR-ed with the group gives exactly the captured value
            let minimum = BusInterrupt::minimum_prior(bits, captured).unwrap();
            assert_eq!(minimum, captured & !bits);
            assert!(
                BusInterrupt::prior_is_consistent(minimum, bits, captured),
                "the helper that ORs {bits:#x} must be consistent with the captured value"
            );
            // and how many accumulated values could have produced it
            assert_eq!(
                BusInterrupt::prior_count(bits, captured),
                Some(1u64 << (captured & bits).count_ones())
            );
        }
        // both helpers are consistent, so the captured value identifies
        // neither of them -- and the accumulated value each of them needs is
        // different
        assert_eq!(
            BusInterrupt::minimum_prior(0xc, captured),
            Some(0x8c00_01f2)
        );
        assert_eq!(
            BusInterrupt::minimum_prior(0xe, captured),
            Some(0x8c00_01f0)
        );
        // a helper that sets a bit the captured value does not have cannot
        // have run: bit 0 of the captured value is clear
        assert_eq!(BusInterrupt::minimum_prior(0x1, captured), None);
        assert_eq!(BusInterrupt::prior_count(0x1, captured), None);
        assert!(!BusInterrupt::prior_is_consistent(
            0x8c00_01f0,
            0x1,
            captured
        ));
        // and an accumulated value with a bit outside the captured value
        // cannot have produced it
        assert!(!BusInterrupt::prior_is_consistent(
            captured | 0x1,
            0xe,
            captured
        ));
    }

    #[test]
    fn the_captured_acknowledge_is_described_but_not_offered_as_a_rule() {
        // what the capture shows: the status it read, with one bit added
        assert_eq!(
            CAPTURED_ACKNOWLEDGE_STATUS | CAPTURED_ACKNOWLEDGE_BIT,
            CAPTURED_ACKNOWLEDGE_WRITE
        );
        // and the two constants are what the capture holds
        assert_eq!(CAPTURED_ACKNOWLEDGE_STATUS, 0x4);
        assert_eq!(CAPTURED_ACKNOWLEDGE_WRITE, 0xc);
    }

    #[test]
    fn the_bus_mask_accumulates_bits_and_keeps_the_rest() {
        let bus = BusInterrupt::new(0x8c00_01fe).after_or(0xc);
        assert_eq!(bus.register_value(), 0x8c00_01fe);
        let bus = BusInterrupt::new(0x8c00_01f0).after_or(0xe);
        assert_eq!(bus.register_value(), 0x8c00_01fe);
        // a bit already present is not counted twice
        let bus = BusInterrupt::new(0x8c00_01fe).after_or(0xe);
        assert_eq!(bus.register_value(), 0x8c00_01fe);
    }

    #[test]
    fn the_pending_interrupts_are_the_status_anded_with_the_mask() {
        let bus = BusInterrupt::new(0x8c00_01fe);
        assert_eq!(bus.pending_and_enabled(0x4), 0x4);
        assert_eq!(bus.pending_and_enabled(0x8), 0x8);
        assert_eq!(bus.pending_and_enabled(0x0), 0x0);
        // a pending bit the mask does not enable is not reported
        assert_eq!(bus.pending_and_enabled(0x4000_0000), 0);
    }

    #[test]
    fn the_host_time_is_requested_by_one_status_bit() {
        assert!(host_time_requested(0x10));
        assert!(!host_time_requested(0x0));
        assert!(!host_time_requested(0x20));
        assert!(!host_time_requested(!0x10));
    }
}
