//! Board firmware operations recovered from the measured GM107 VBIOS.
//! The caller authenticates the image and checks the board and cold entry state.
use super::legacy_mmio::MmioAccess;

pub const IMAGE_BYTES: usize = 984 * 32;
pub const EXTENDED_IMAGE_BYTES: usize = 1191 * 32;

fn word(record: &[u8], slot: usize) -> u32 {
    let start = slot * 4;
    u32::from_le_bytes([
        record[start],
        record[start + 1],
        record[start + 2],
        record[start + 3],
    ])
}

fn read(io: &mut impl MmioAccess<Error = i32>, reg: u32) -> Result<u32, i32> {
    if reg & 3 != 0 || reg >= 0x1000000 {
        return Err(-22);
    }
    let value = io.read32(reg)?;
    if value == u32::MAX || value >> 16 == 0xbadf {
        return Err(-5);
    }
    Ok(value)
}

fn write(io: &mut impl MmioAccess<Error = i32>, reg: u32, data: u32) -> Result<(), i32> {
    if reg & 3 != 0 || reg >= 0x1000000 {
        return Err(-22);
    }
    io.write32(reg, data)
}

/// Native setup between the full-reset acknowledgement and BIOS entry 0x9360.
/// Restrict the partition and clock branches to the cold path in the capture.
pub fn prepare(
    io: &mut impl MmioAccess<Error = i32>,
    time_ns: u64,
    position: &mut u32,
) -> Result<(), i32> {
    use super::bus_stage::{INTERRUPT_MASK_AT_CONSTRUCT, INTERRUPT_MASK_AT_LOAD};
    *position = 0x1100;
    // The capture read exactly 4, but this die also carries an extra pending
    // bit 1 that predates driver observation. note_m10_bus_stage gates on the
    // same bit, so accept any status with bit 2 set and let the capture's
    // read() still reject poison values.
    if read(io, 0x1100)? & 4 == 0 {
        return Err(-19);
    }
    write(
        io,
        0x1140,
        INTERRUPT_MASK_AT_CONSTRUCT | INTERRUPT_MASK_AT_LOAD,
    )?;
    for (reg, field) in [
        (0x122318, 0x1000),
        (0x122310, 0x800),
        (0x1223b0, 0xfff),
        (0x122348, 0x200),
        (0x122358, 0x2880),
    ] {
        *position = reg;
        let old = read(io, reg)?;
        write(io, reg, (old & 0xfffc0000) | field)?;
    }
    *position = 0x9410;
    write(io, 0x9410, (time_ns >> 32) as u32)?;
    write(io, 0x9400, time_ns as u32)?;
    *position = 0x2240c;
    // The capture cannot distinguish which zero bit the selector cleared.
    // Refuse a nonzero entry before the write, including a changed second read.
    if read(io, 0x2240c)? != 0 || read(io, 0x2240c)? != 0 {
        return Err(-19);
    }
    write(io, 0x2240c, 0)?;
    *position = 0x1373f0;
    write(io, 0x1373f0, 1)?;
    write(io, 0x137380, 0)?;
    write(io, 0x137360, 3)?;
    *position = 0x137310;
    let clock = read(io, 0x137310)?;
    if clock & 0x08000000 != 0 {
        return Err(-19);
    }
    write(io, 0x137310, (clock & 0xffffc0c0) | 0x606)?;
    write(io, 0xe9f8, 3)
}

pub fn run(
    io: &mut impl MmioAccess<Error = i32>,
    image: &[u8],
    rom_pc: &mut u32,
) -> Result<(), i32> {
    if !matches!(image.len(), IMAGE_BYTES | EXTENDED_IMAGE_BYTES) {
        return Err(-74);
    }
    for record in image.as_chunks::<32>().0 {
        *rom_pc = word(record, 0);
        let op = word(record, 1);
        let a = word(record, 2);
        let b = word(record, 3);
        let c = word(record, 4);
        match op {
            1 => write(io, a, b)?,
            2 => {
                let old = if b == 0 { 0 } else { read(io, a)? };
                write(io, a, (old & b) | c)?;
            }
            3 => {
                let add = read(io, a)?.wrapping_add(c) & !b;
                let preserve = read(io, a)? & b;
                write(io, a, preserve | add)?;
            }
            4 => {
                let value = read(io, a)?;
                write(io, b, value)?;
            }
            5 => {
                let dst = word(record, 6);
                let value = read(io, a)?;
                let shifted = match b {
                    0..=31 => value >> b,
                    225..=255 => value << (256 - b),
                    _ => return Err(-22),
                };
                let field = ((shifted & c) ^ word(record, 5)) | (read(io, dst)? & word(record, 7));
                write(io, dst, field)?;
            }
            6 | 7 => {
                if (read(io, a)? & b == c) != (op == 6) {
                    return Err(-19);
                }
            }
            8 => {
                let mut tries = 0;
                while read(io, a)? & b != c {
                    tries += 1;
                    if tries == 1000 {
                        return Err(-110);
                    }
                    io.delay_us(2);
                }
            }
            9 if a <= 1000 => io.delay_us(a),
            10 => {
                read(io, a)?;
            }
            _ => return Err(-22),
        }
    }
    Ok(())
}

/// The one-chip diagnostic reserves the last page of the measured engine heap.
/// The BAR window is serialized by the caller and restored on every exit after selection.
pub const SCRATCH_PAGE: u64 = crate::rmapi::memory::M10_VIDEO_END - 0x1000;

pub fn verify_scratch(io: &mut impl MmioAccess<Error = i32>) -> Result<(), i32> {
    const WINDOW: u32 = 0x1700;
    let selector = (SCRATCH_PAGE >> 16) as u32;
    let first = 0x700000 + (SCRATCH_PAGE as u32 & 0xffff);
    let second = first + 0xffc;
    let saved = read(io, WINDOW)?;
    let result = (|| {
        write(io, WINDOW, selector)?;
        if read(io, WINDOW)? != selector {
            return Err(-5);
        }
        let orig_a = io.read32(first)?;
        let orig_b = io.read32(second)?;
        let check = (|| {
            for (a, b) in [(0x5965c31a, 0xa7120de4), (0xa69a3ce5, 0x58edf21b)] {
                write(io, first, a)?;
                write(io, second, b)?;
                if io.read32(second)? != b || io.read32(first)? != a {
                    return Err(-5);
                }
            }
            Ok(())
        })();
        let restore_a = write(io, first, orig_a);
        let restore_b = write(io, second, orig_b);
        restore_a?;
        restore_b?;
        if io.read32(first)? != orig_a || io.read32(second)? != orig_b {
            return Err(-5);
        }
        check
    })();
    write(io, WINDOW, saved)?;
    if read(io, WINDOW)? != saved {
        return Err(-5);
    }
    result
}

/// The board script changes PMC_ENABLE after the initial full reset. Resolve
/// the graphics reset line from this M10's TOP descriptor before posting FECS.
/// The same board's stock pre-GR transition (trace line 270334) raises
/// PMC bits 27 and 28 alongside GR. Preserve every other trained bit.
pub fn enable_trained_gr(io: &mut impl MmioAccess<Error = i32>) -> Result<u32, i32> {
    use super::mc_reset::PMC_ENABLE;
    let descriptor = read(io, 0x22700)?;
    let engine_type = read(io, 0x22704)?;
    let address = read(io, 0x22708)?;
    // The observed linked ENUM/ENGINE_TYPE/DATA record selects GR instance 0.
    if descriptor != 0x8006183e || engine_type != 0x80000003 || address != 0x400005 {
        return Err(-19);
    }
    let mask = 1u32 << ((descriptor >> 9) & 31);
    let before = read(io, PMC_ENABLE)?;
    if before != 0xa011212d {
        return Err(-16);
    }
    let enabled = before | mask | (1 << 27) | (1 << 28);
    write(io, PMC_ENABLE, enabled)?;
    if read(io, PMC_ENABLE)? != enabled {
        return Err(-5);
    }
    io.delay_us(2);
    Ok(enabled)
}
