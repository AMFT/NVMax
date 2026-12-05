//! End of the GM107 cold full-reset prefix, before the board firmware script.
//! The caller restores the original PMC word even if this function fails.
use super::legacy_mmio::MmioAccess;
use super::mc_reset::{ENGINE_2_ENABLE, PMC_ENABLE, PMC_INTR_EN_0};

pub fn probe(io: &mut impl MmioAccess<Error = i32>) -> Result<[u32; 3], i32> {
    if io.read32(PMC_ENABLE)? != 0xd001_3120 || io.read32(PMC_INTR_EN_0)? != 0 {
        return Err(-16);
    }
    io.write32(PMC_ENABLE, !ENGINE_2_ENABLE)?;
    let acknowledged = io.read32(PMC_ENABLE)?;
    // Unimplemented bits read back as zero on the measured GM107.
    if acknowledged != 0xbc35_f16d {
        return Err(-5);
    }
    Ok([acknowledged, io.read32(0x11020c)?, io.read32(0x11120c)?])
}

#[cfg(test)]
mod tests {
    use super::*;
    extern crate std;
    use std::vec::Vec;

    #[derive(Default)]
    struct Window {
        state: u32,
        interrupt_enable: u32,
        acknowledgement: u32,
        writes: Vec<(u32, u32)>,
    }
    impl MmioAccess for Window {
        type Error = i32;
        fn read32(&mut self, offset: u32) -> Result<u32, i32> {
            match offset {
                PMC_ENABLE if self.writes.is_empty() => Ok(self.state),
                PMC_ENABLE => Ok(self.acknowledgement),
                PMC_INTR_EN_0 => Ok(self.interrupt_enable),
                0x11020c => Ok(0xbadf1201),
                0x11120c => Ok(0x1000),
                _ => Err(-22),
            }
        }
        fn write32(&mut self, offset: u32, value: u32) -> Result<(), i32> {
            self.writes.push((offset, value));
            Ok(())
        }
        fn delay_us(&mut self, _: u32) {}
    }
    #[test]
    fn follows_original_reset_and_returns_each_partition_verbatim() {
        let mut io = Window {
            state: 0xd0013120,
            acknowledgement: 0xbc35f16d,
            ..Window::default()
        };
        assert_eq!(probe(&mut io), Ok([0xbc35f16d, 0xbadf1201, 0x1000]));
        assert_eq!(io.writes, [(PMC_ENABLE, 0xbfffffff)]);
    }
    #[test]
    fn rejects_unmatched_entry_and_acknowledgement() {
        for (state, intr, ack, error, writes) in [
            (0xd0012020, 0, 0, -16, 0),
            (0xd0013120, 1, 0, -16, 0),
            (0xd0013120, 0, 0xbadf1201, -5, 1),
        ] {
            let mut io = Window {
                state,
                interrupt_enable: intr,
                acknowledgement: ack,
                ..Window::default()
            };
            assert_eq!(probe(&mut io), Err(error));
            assert_eq!(io.writes.len(), writes);
        }
    }
}
