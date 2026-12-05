//! GM107 M10 VBIOS subroutine 0x9afc, restricted to the measured cold path.
//! tools/check_gm107_ring_start.py checks both the conditional ROM call and
//! its operations against the original driver's one-chip startup trace.
use super::{legacy_hal::pre_gsp_boot::is_unposted_register, legacy_mmio::MmioAccess};

pub fn start(io: &mut impl MmioAccess<Error = i32>) -> Result<(), i32> {
    let state = io.read32(0x120064)?;
    if is_unposted_register(state) || state != 0x180 {
        return Err(-11);
    }
    io.write32(0x122204, 1)?;
    io.write32(0x120060, 0)?;
    io.write32(0x12004c, 3)?;
    for _ in 0..1000 {
        let reply = io.read32(0x12004c)?;
        if is_unposted_register(reply) {
            return Err(-5);
        }
        if reply & 0x3f == 0 {
            io.write32(0x120048, 0x503b4b49)?;
            io.write32(0x12004c, 1)?;
            return io.write32(0x122204, 2);
        }
        io.delay_us(2);
    }
    Err(-110)
}

#[cfg(test)]
mod tests {
    use super::*;
    extern crate std;
    use std::vec::Vec;

    struct Window {
        state: u32,
        status: u32,
        writes: Vec<(u32, u32)>,
    }

    impl MmioAccess for Window {
        type Error = i32;
        fn read32(&mut self, offset: u32) -> Result<u32, i32> {
            match offset {
                0x120064 => Ok(self.state),
                0x12004c => Ok(self.status),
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
    fn executes_observed_rom_subroutine_in_order() {
        let mut window = Window {
            state: 0x180,
            status: 0,
            writes: Vec::new(),
        };
        start(&mut window).unwrap();
        assert_eq!(
            window.writes,
            [
                (0x122204, 1),
                (0x120060, 0),
                (0x12004c, 3),
                (0x120048, 0x503b4b49),
                (0x12004c, 1),
                (0x122204, 2)
            ]
        );
    }

    #[test]
    fn refuses_before_writing_on_unknown_state_and_stops_on_bad_completion() {
        for (state, status, error, count) in [
            (0x1c0, 0, -11, 0),
            (0xbadf1200, 0, -11, 0),
            (0x180, 3, -110, 3),
            (0x180, 0xbadf3000, -5, 3),
        ] {
            let mut window = Window {
                state,
                status,
                writes: Vec::new(),
            };
            assert_eq!(start(&mut window), Err(error));
            assert_eq!(window.writes.len(), count);
        }
    }
}
