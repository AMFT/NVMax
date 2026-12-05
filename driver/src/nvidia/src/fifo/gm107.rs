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
/// `0x418880` is a mirror, not a constant: stock writes
/// `0xf300187f & read(0x100c80)` (`gr_load_sequence.rs:396-399`). The GM107
/// trace confirms it on this chip, not just on GV100 - R `0x100c80` =
/// `0x208000` at L304071, W `0x418880` = 0 at L304072, and
/// `0xf300187f & 0x208000` is 0.
///
/// This die reads `0x208001` (bit 0 = 64 KiB big pages, matching the client
/// page tables), so the same mirror yields 1. Programming a literal 0 left
/// the GPC MMU claiming 128 KiB while the hub and the page tables said
/// 64 KiB.
const GPC_MMU_CTRL_MIRROR: u32 = 0xf300_187f;
/// The register `0x418880` mirrors. Named for its role here; its hardware
/// name is not established.
const GPC_MMU_CTRL_MIRROR_SRC: u32 = 0x100c80;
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

/// The stock GM107 floorsweep block, trace L304281-304290.
///
/// This is a separate type rather than more fields on `FifoSettings` on
/// purpose: growing `FifoSettings` from 48 to ~244 bytes made `capture`
/// return it by value through a `memcpy` and pulled compiler_builtins' weak
/// `memcpy`/`memset` into the module, which the offline gate rejects for
/// their `R_X86_64_GOTPCREL` relocations. Keeping `FifoSettings` exactly as
/// the section 4L baseline has it also keeps the `Off` path provably
/// unchanged.
pub struct FloorsweepState {
    addresses: [u32; FLOORSWEEP_MAX],
    saved: [u32; FLOORSWEEP_MAX],
    /// Registers written so far; `restore` unwinds exactly this many.
    pub written: usize,
    /// The geometry `apply` computed, so a run can prove the block executed
    /// and record what it read from the die rather than what stock implies.
    pub gpcs: u32,
    pub total: u32,
    pub row_offset: u32,
    pub share: u32,
    /// `tile_map`'s output buffer, held here rather than on `apply`'s stack:
    /// a 256-byte zero-initialised local in the monomorphised `apply_with`
    /// emitted a `memset` whose `R_X86_64_GOTPCREL` the offline gate rejects.
    map: [u8; crate::gpu::gr_init::TILE_CAPACITY],
}

/// Six fixed writes plus three per GPC.
const FLOORSWEEP_MAX: usize = 6 + 3 * crate::gpu::gr_init::MAX_GPCS;

impl FloorsweepState {
    pub const fn new() -> Self {
        Self {
            addresses: [0; FLOORSWEEP_MAX],
            saved: [0; FLOORSWEEP_MAX],
            written: 0,
            gpcs: 0,
            total: 0,
            row_offset: 0,
            share: 0,
            map: [0; crate::gpu::gr_init::TILE_CAPACITY],
        }
    }

    /// Capture, then write. The captured value is what `restore` puts back.
    fn put(&mut self, io: &mut impl RegisterIo, address: u32, value: u32) -> Result<(), NvStatus> {
        let i = self.written;
        self.addresses[i] = address;
        self.saved[i] = io.read32(address)?;
        io.write32(address, value)?;
        self.written = i + 1;
        Ok(())
    }

    /// Every value is computed from the die. The per-GPC TPC count and
    /// `word_4` come from BAR0 `0x502608 + 0x8000 * gpc`; the GPC count from
    /// `0x120078`. `total` is the sum of the per-GPC counts - the branch
    /// GV100 is proven to take - and `share` is `ceil(2^23 / total)`.
    /// Nothing here is a trace literal.
    ///
    /// Refuses with `NvStatus(0x40)` rather than writing a register derived
    /// from a geometry it could not read.
    pub fn apply(&mut self, io: &mut impl RegisterIo) -> Result<(), NvStatus> {
        use crate::gpu::gr_init::{tile_map, MAX_GPCS, TILE_CAPACITY};

        const GPC_COUNT: u32 = 0x120078;
        const GPC_UNIT_TPC: u32 = 0x502608;
        const GPC_STRIDE: u32 = 0x8000;
        const GPC_BASE: u32 = 0x500000;
        const TILE_BASE: u32 = 0x418980;
        const UNICAST: u32 = 0x503018;
        const PPC_SHARE: u32 = 0x41bfd4;

        let gpcs = (io.read32(GPC_COUNT)? & 0x1f) as usize;
        if gpcs == 0 || gpcs > MAX_GPCS {
            return Err(NvStatus(0x40));
        }
        let mut counts = [0u32; MAX_GPCS];
        let mut word_4 = [0u32; MAX_GPCS];
        let mut total = 0u32;
        for g in 0..gpcs {
            let word = io.read32(GPC_UNIT_TPC + GPC_STRIDE * g as u32)?;
            counts[g] = word & 0x1f;
            word_4[g] = (word >> 16) & 0x1f;
            total += counts[g];
        }
        if total == 0 || total as usize > TILE_CAPACITY {
            return Err(NvStatus(0x40));
        }
        let share = (1u32 << 23).div_ceil(total) & 0x00ff_ffff;

        // GM107 packs a fixed four words of eight 3-bit fields, LSB first,
        // field i at bits 4i..4i+2. A field is the TPC's index within its
        // GPC: the number of earlier tiles owned by the same GPC. Tiles past
        // `total` stay zero, which is what leaves 0x418984..0x41898c at 0.
        //
        // The borrow of `self.map` ends before the first `put`, so the two
        // mutable borrows of `self` never overlap.
        let mut words = [0u32; 4];
        let row_offset = {
            let map = &mut self.map;
            let row_offset = tile_map(&counts[..gpcs], total, map);
            let mut seen = [0u32; MAX_GPCS];
            for tile in 0..total as usize {
                let owner = map[tile] as usize;
                if owner >= gpcs {
                    return Err(NvStatus(0x40));
                }
                if tile < 32 {
                    words[tile / 8] |= (seen[owner] & 0x7) << (4 * (tile % 8));
                }
                seen[owner] += 1;
            }
            row_offset
        };

        // 0x503018 |= 1, GPC0 unicast only. Stock reads it, sets bit 0, and
        // never writes it again.
        let unicast = io.read32(UNICAST)? | 1;
        self.gpcs = gpcs as u32;
        self.total = total;
        self.row_offset = row_offset;
        self.share = share;
        self.put(io, UNICAST, unicast)?;
        for (w, word) in words.iter().enumerate() {
            self.put(io, TILE_BASE + 4 * w as u32, *word)?;
        }
        for g in 0..gpcs {
            let unit = GPC_BASE + GPC_STRIDE * g as u32;
            self.put(
                io,
                unit + 0x914,
                ((row_offset << 8) & 0xf00) | (counts[g] & 0xf),
            )?;
            self.put(
                io,
                unit + 0x910,
                (total & 0x1ff) | ((word_4[g] & 0xf) << 16),
            )?;
            self.put(io, unit + 0x918, share)?;
        }
        self.put(io, PPC_SHARE, share)?;
        Ok(())
    }

    pub fn restore(&mut self, io: &mut impl RegisterIo) -> Result<(), NvStatus> {
        while self.written > 0 {
            let i = self.written - 1;
            io.write32(self.addresses[i], self.saved[i])?;
            self.written = i;
        }
        Ok(())
    }
}

impl Default for FloorsweepState {
    fn default() -> Self {
        Self::new()
    }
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
        self.apply_with(io, bar1, FbTimeout::Stock, None)
    }

    /// `FbTimeout::KeepCaptured` is a diagnostic single-variable split, not stock
    /// behavior: every other traced write is applied, while 0x2a04 is rewritten
    /// with its captured value so the restore sequence is unchanged.
    pub fn apply_with(
        &mut self,
        io: &mut impl RegisterIo,
        bar1: u64,
        fb: FbTimeout,
        floorsweep: Option<&mut FloorsweepState>,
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
        // Read immediately before the index-0 write, with no intervening
        // write, which is where the stock trace puts it (L304071-304072).
        let gpc_mmu_ctrl = GPC_MMU_CTRL_MIRROR & io.read32(GPC_MMU_CTRL_MIRROR_SRC)?;
        let values = [
            gpc_mmu_ctrl,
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
        let mut floorsweep = floorsweep;
        for (i, (reg, value)) in REGISTERS.into_iter().zip(values).enumerate() {
            io.write32(reg, value)?;
            self.written = i + 1;
            // Stock GM107 L304281-304290 sits between the 0x418880 mirror
            // (L304072) and the partition writes (L304291-304295).
            if i == 0 {
                if let Some(state) = floorsweep.take() {
                    state.apply(io)?;
                }
            }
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
        hub_page_size: u32,
    }

    impl RegisterIo for Io {
        fn read32(&mut self, address: u32) -> Result<u32, NvStatus> {
            Ok(match address {
                ACTIVE_FBPS => 2,
                GPC_MMU_CTRL => 1,
                0x408850 => 4,
                0x408958 => 0x34,
                0x2a04 => 0x8000_03ff,
                // A GM107-shaped die: 1 GPC, 5 TPCs, word_4 = 4.
                0x120078 => 1,
                0x502608 => 0x0004_0005,
                // Stock's own default list writes these before the block.
                0x418980 => 0x7777_7770,
                0x41bfd4 => 0x0080_0000,
                GPC_MMU_CTRL_MIRROR_SRC => self.hub_page_size,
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
            (GPC_MMU_CTRL, 1),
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
                hub_page_size: 0x0020_8001,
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
            hub_page_size: 0x0020_8001,
        };
        let mut config = FifoSettings::capture(&mut io).unwrap();
        config
            .apply_with(&mut io, 0xe00_0000_0000, FbTimeout::KeepCaptured, None)
            .unwrap();
        // Stock guest BAR1 0xe0000000000 yields the stock L304932 value 0.
        assert_eq!(
            io.writes,
            [
                (GPC_MMU_CTRL, 1),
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

    #[test]
    fn floorsweep_stock_matches_the_gm107_trace() {
        let mut io = Io {
            writes: Vec::new(),
            fail: None,
            hub_page_size: 0x0020_8001,
        };
        let mut config = FifoSettings::capture(&mut io).unwrap();
        let mut state = FloorsweepState::new();
        config
            .apply_with(&mut io, 0x1_0000_0000, FbTimeout::Stock, Some(&mut state))
            .unwrap();
        // The block sits between the 0x418880 mirror and the partition writes.
        assert_eq!(io.writes[0], (GPC_MMU_CTRL, 1));
        assert_eq!(
            io.writes[1..10],
            [
                (0x503018, 1),
                (0x418980, 0x43210),
                (0x418984, 0),
                (0x418988, 0),
                (0x41898c, 0),
                (0x500914, 0x105),
                (0x500910, 0x40005),
                (0x500918, 0x19999a),
                (0x41bfd4, 0x19999a),
            ]
        );
        assert_eq!(io.writes[10], (0x4188ac, 2));
        assert_eq!(io.writes.len(), 20);
        // The geometry the block read from the die, not a trace literal.
        assert_eq!(state.gpcs, 1);
        assert_eq!(state.total, 5);
        assert_eq!(state.row_offset, 1);
        assert_eq!(state.share, 0x19999a);
        assert_eq!(state.written, 9);
    }

    #[test]
    fn floorsweep_restore_returns_the_captured_values() {
        let mut io = Io {
            writes: Vec::new(),
            fail: None,
            hub_page_size: 0x0020_8001,
        };
        let mut config = FifoSettings::capture(&mut io).unwrap();
        let mut state = FloorsweepState::new();
        config
            .apply_with(&mut io, 0x1_0000_0000, FbTimeout::Stock, Some(&mut state))
            .unwrap();
        let applied = io.writes.len();
        state.restore(&mut io).unwrap();
        config.restore(&mut io).unwrap();
        // Undone in reverse, floorsweep group first.
        assert_eq!(io.writes[applied], (0x41bfd4, 0x0080_0000));
        assert_eq!(io.writes[applied + 1], (0x500918, 0));
        assert_eq!(io.writes[applied + 2], (0x500910, 0));
        assert_eq!(io.writes[applied + 3], (0x500914, 0));
        assert_eq!(io.writes[applied + 4], (0x41898c, 0));
        assert_eq!(io.writes[applied + 5], (0x418988, 0));
        assert_eq!(io.writes[applied + 6], (0x418984, 0));
        assert_eq!(io.writes[applied + 7], (0x418980, 0x7777_7770));
        assert_eq!(io.writes[applied + 8], (0x503018, 0));
        assert_eq!(io.writes.len(), 2 * applied);
    }

    #[test]
    fn floorsweep_off_leaves_the_baseline_sequence_untouched() {
        let mut io = Io {
            writes: Vec::new(),
            fail: None,
            hub_page_size: 0x0020_8001,
        };
        let mut config = FifoSettings::capture(&mut io).unwrap();
        let mut state = FloorsweepState::new();
        config
            .apply_with(&mut io, 0x1_0000_0000, FbTimeout::Stock, None)
            .unwrap();
        // No floorsweep register is read or written, and restore is a no-op.
        assert_eq!(io.writes.len(), 11);
        assert_eq!(io.writes[0], (GPC_MMU_CTRL, 1));
        assert_eq!(io.writes[1], (0x4188ac, 2));
        state.restore(&mut io).unwrap();
        assert_eq!(io.writes.len(), 11);
    }

    #[test]
    fn gpc_mmu_ctrl_is_the_computed_mirror() {
        // Stock GM107 reads 0x100c80 = 0x208000 and writes 0x418880 = 0.
        // This die reads 0x208001, so the same mirror yields 1. A constant
        // would satisfy one of these and fail the other, so running both
        // proves the value follows the read.
        for (hub, expected) in [(0x0020_8000u32, 0u32), (0x0020_8001u32, 1u32)] {
            let mut io = Io {
                writes: Vec::new(),
                fail: None,
                hub_page_size: hub,
            };
            let mut config = FifoSettings::capture(&mut io).unwrap();
            config.apply(&mut io, 0x1_0000_0000).unwrap();
            assert_eq!(io.writes[0], (GPC_MMU_CTRL, expected));
        }
    }
}
