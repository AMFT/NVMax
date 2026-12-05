//! Persistent FIFO clock-gating and timeout settings from the physical M10 load.
//! The stock M10 opens the GR FIFO at L304296, before PFIFO setup at L304932–304953.
use crate::gpu::registers::RegisterIo;
use nv_rs_abi::NvStatus;

const GR_FIFO: u32 = 0x400500;
const GR_FIFO_ENABLE: u32 = 0x0001_0001;
const ACTIVE_FBPS: u32 = 0x120074;
// Stock GM107 lines 304291–304296: publish the active framebuffer geometry
// to GPC/LTC and both ROP blocks before allowing graphics methods.
// GM107 StateLoad L304072 initializes the graphics address-translation control.
const GPC_MMU_CTRL: u32 = 0x418880;
const REGISTERS: [u32; 11] = [
    GPC_MMU_CTRL,
    0x4188ac,
    0x408850,
    0x408958,
    GR_FIFO,
    0x12d0,
    0x26a4,
    0x26ac,
    0x2a04,
    0x4012c,
    0x4212c,
];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum FbTimeout {
    /// Stock L304950: keep bits 31:30, set the period to its maximum.
    Stock,
    /// Diagnostic only: leave the captured period in place.
    KeepCaptured,
}

pub struct FifoSettings {
    saved: [u32; REGISTERS.len()],
    written: usize,
}

impl FifoSettings {
    pub fn capture(io: &mut impl RegisterIo) -> Result<Self, NvStatus> {
        let mut saved = [0; REGISTERS.len()];
        for (value, address) in saved.iter_mut().zip(REGISTERS) {
            *value = io.read32(address)?;
            if matches!(*value >> 16, 0xbad0 | 0xbadf) {
                return Err(NvStatus(0x40));
            }
        }
        Ok(Self { saved, written: 0 })
    }

    pub fn apply(&mut self, io: &mut impl RegisterIo, bar1: u64) -> Result<(), NvStatus> {
        self.apply_with(io, bar1, FbTimeout::Stock)
    }

    /// `FbTimeout::KeepCaptured` is a diagnostic single-variable split, not stock
    /// behavior: every other traced write is applied, while 0x2a04 is rewritten
    /// with its captured value so the restore sequence is unchanged.
    pub fn apply_with(
        &mut self,
        io: &mut impl RegisterIo,
        bar1: u64,
        fb: FbTimeout,
    ) -> Result<(), NvStatus> {
        let partitions = io.read32(ACTIVE_FBPS)?;
        if !(1..=0xf).contains(&partitions) {
            return Err(NvStatus(0x40));
        }
        let fb_timeout = match fb {
            FbTimeout::Stock => (self.saved[8] & 0xc000_0000) | 0x3fff_ffff,
            FbTimeout::KeepCaptured => self.saved[8],
        };
        let bif_base = ((bar1 >> 26) & 0x3fff) as u32;
        let values = [
            0,
            partitions,
            (self.saved[2] & !0xf) | partitions,
            (self.saved[3] & !0xf) | partitions,
            GR_FIFO_ENABLE,
            bif_base,
            0xc242,
            0x100,
            fb_timeout,
            0xffff,
            0xffff,
        ];
        for (i, (reg, value)) in REGISTERS.into_iter().zip(values).enumerate() {
            io.write32(reg, value)?;
            self.written = i + 1;
        }
        Ok(())
    }

    pub fn restore(&mut self, io: &mut impl RegisterIo) -> Result<(), NvStatus> {
        while self.written > 0 {
            let i = self.written - 1;
            io.write32(REGISTERS[i], self.saved[i])?;
            self.written = i;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use std::vec::Vec;

    struct Io {
        writes: Vec<(u32, u32)>,
        fail: Option<usize>,
    }

    impl RegisterIo for Io {
        fn read32(&mut self, address: u32) -> Result<u32, NvStatus> {
            Ok(match address {
                ACTIVE_FBPS => 2,
                GPC_MMU_CTRL => 1,
                0x408850 => 4,
                0x408958 => 0x34,
                0x2a04 => 0x8000_03ff,
                _ => 0,
            })
        }

        fn write32(&mut self, address: u32, value: u32) -> Result<(), NvStatus> {
            if self.fail == Some(self.writes.len()) {
                self.fail = None;
                return Err(NvStatus(0x40));
            }
            self.writes.push((address, value));
            Ok(())
        }
    }

    #[test]
    fn stock_load_and_partial_failure_restore() {
        let writes = [
            (GPC_MMU_CTRL, 0),
            (0x4188ac, 2),
            (0x408850, 2),
            (0x408958, 0x32),
            (GR_FIFO, GR_FIFO_ENABLE),
            (0x12d0, 0x40),
            (0x26a4, 0xc242),
            (0x26ac, 0x100),
            (0x2a04, 0xbfff_ffff),
            (0x4012c, 0xffff),
            (0x4212c, 0xffff),
        ];
        for count in 0..=writes.len() {
            let mut io = Io {
                writes: Vec::new(),
                fail: (count < writes.len()).then_some(count),
            };
            let mut config = FifoSettings::capture(&mut io).unwrap();
            assert_eq!(
                config.apply(&mut io, 0x1_0000_0000).is_ok(),
                count == writes.len()
            );
            assert_eq!(io.writes, writes[..count]);
            config.restore(&mut io).unwrap();
            for (&(address, restored), &(original, _)) in
                io.writes[count..].iter().zip(writes[..count].iter().rev())
            {
                assert_eq!(address, original);
                assert_eq!(
                    restored,
                    match address {
                        GPC_MMU_CTRL => 1,
                        0x408850 => 4,
                        0x408958 => 0x34,
                        0x2a04 => 0x8000_03ff,
                        _ => 0,
                    }
                );
            }
            assert_eq!(io.writes.len(), 2 * count);
        }
    }

    #[test]
    fn diagnostic_split_keeps_captured_fb_timeout_only() {
        let mut io = Io {
            writes: Vec::new(),
            fail: None,
        };
        let mut config = FifoSettings::capture(&mut io).unwrap();
        config
            .apply_with(&mut io, 0xe00_0000_0000, FbTimeout::KeepCaptured)
            .unwrap();
        // Stock guest BAR1 0xe0000000000 yields the stock L304932 value 0.
        assert_eq!(
            io.writes,
            [
                (GPC_MMU_CTRL, 0),
                (0x4188ac, 2),
                (0x408850, 2),
                (0x408958, 0x32),
                (GR_FIFO, GR_FIFO_ENABLE),
                (0x12d0, 0),
                (0x26a4, 0xc242),
                (0x26ac, 0x100),
                (0x2a04, 0x8000_03ff),
                (0x4012c, 0xffff),
                (0x4212c, 0xffff),
            ]
        );
        config.restore(&mut io).unwrap();
        assert_eq!(io.writes.len(), 22);
        assert_eq!(io.writes[13], (0x2a04, 0x8000_03ff));
    }
}
