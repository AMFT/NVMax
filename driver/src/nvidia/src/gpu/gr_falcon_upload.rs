//! The GM107 GR Falcons' firmware upload and CPU start.
//!
//! Evidence class: **[T]** — the register sequence of a stock 580.178.04
//! GM107, observed with Linux mmiotrace inside a disposable one-chip guest
//! while a CUDA client created and destroyed a context
//! (`reports/maxwell-fecs-upload-observation.json`), and **[A]** the
//! disassembly of the original's own routines that produced it
//! (`reports/maxwell-fecs-upload-sequence-2026-12-02.md`).
//!
//! Two engines are involved and they are **not** symmetric:
//!
//! | | GPCCS | FECS |
//! |---|---|---|
//! | register window | `0x41a000` | `0x409000` |
//! | capacity register | `0x502620` (observed) | `0x409620` |
//! | capacity | 14,336 B (`0xc38`) | 24,576 B (`0x1060`) |
//! | pre-start | one write | two writes |
//! | order | first | second |
//!
//! The sequence, per engine, is the one the original's own routines perform:
//!
//! 1. read the capacity register; its low byte is the IMEM capacity in
//!    256-byte units;
//! 2. write the memory-control register `0x01000000` — the auto-increment
//!    bit — and then every data word to the data port;
//! 3. write the memory-control register `0x01000000` again, write the tag
//!    register `0`, and then every code word to the instruction port, writing
//!    the tag `1`, `2`, `3`, ... before every 64th word;
//! 4. zero the instruction memory from the end of the code image up to
//!    `required`, advancing the tag at every 256-byte boundary;
//! 5. the pre-start: the FECS writes `0xffffffff` to `base+0x840` and then
//!    `0` to `base+0x10c`; the GPCCS writes only `0` to `base+0x10c`;
//! 6. write `2` to the CPU control register, which starts the CPU.
//!
//! Steps 2 to 4 are the upload; step 6 is the start. Step 5 sits between
//! them, so a caller that omits it does not reproduce the original's order.
//!
//! ## The capacity bounds only the zero-fill
//!
//! The capacity register is **not** a bound on the number of code words the
//! original writes. It bounds the zero-fill, and the zero-fill's limit is
//! `((code_bytes >> 2) * 4 & ~255) + 512` — the code image rounded **down**
//! to a whole number of words, rounded down again to a 256-byte boundary,
//! plus the margin. A code image larger than the capacity is written in full
//! by the original; this module refuses to start an engine whose capacity
//! does not cover the size the upload needs, which is a **different** and
//! stricter check than the original's.
//!
//! ## The odd byte
//!
//! The GM107's GPCCS instruction region is 9,309 bytes, which is not a whole
//! number of words. The original computes its word count with a right shift,
//! so it transfers whole words only. This module **carries the odd byte** in
//! the last word instead of dropping it, and computes the required size with
//! the original's own rounding. The observed capture cannot tell the two
//! apart: the catalog's final byte is zero, so the last word is zero either
//! way. Carrying the byte is therefore **this implementation's choice**, not
//! an observed fact, and it is what the synthetic test in this module pins.
//!
//! ## The capacity register of the GPCCS
//!
//! The GPCCS's own start routine reaches its registers through register
//! objects: it asks for a descriptor and then passes a register id to that
//! descriptor's accessor. The capture shows the capacity read landing at
//! `0x502620`, in the position the disassembly puts the capacity read. This
//! module uses that observed address and does not reproduce the translation.
//!
//! The translation is resolved as far as the module allows in
//! `reports/maxwell-gpccs-translation.json`: the GPCCS's start routine
//! resolves two register descriptors, using one for the capacity read and
//! the other for the engine's data and code writes. That split comes from a
//! separate static analysis of the routine's call sites; the checker reads
//! the register ids and deliberately does not settle which descriptor
//! supplies the capacity id. Two things stay unresolved there — the
//! accessor's base calculation has not been derived, and the FECS
//! pre-start's receiver is not identified — so the address stays an open
//! hardware prerequisite either way.
//!
//! **An address that is wrong does not necessarily fail safe.** The capacity
//! is the register's low byte, so an unrelated register that reads with a
//! low byte of `0x38` or more looks like a healthy 14,336-byte IMEM and the
//! size check passes. What a wrong address does *not* change is the volume
//! of the upload — the zero-fill runs to the size the image needs, not to the
//! capacity — but it does change the verdict of the pre-check, and in the
//! permissive direction.
//!
//! No software check here can tell a wrong address from a right one: the
//! value the register would have to report is only known from the capture,
//! and a capture of one card does not establish it for every GM107. The
//! address therefore stays an **open prerequisite** — it is verified on the
//! hardware, not in this module — and the live path stays gated until it is.
//!
//! ## The unposted registers
//!
//! On the live card a cold start answers the capacity registers with the
//! poison word of an **unposted** register: `0xbadf1200` at the FECS's
//! capacity register and `0xbadf3000` at the GPCCS's. The upper half of the
//! word is the signature.
//!
//! The poison word is refused before it is masked down to the capacity's
//! low byte — a masked poison word could carry a plausible capacity and
//! pass the size check. The predicate is the driver's own
//! [`legacy_hal::pre_gsp_boot::is_unposted_register`](super::legacy_hal::pre_gsp_boot::is_unposted_register),
//! the same one that keeps a context size from being published as the
//! poison.
//!
//! A scoped pulse of the PMC's bits 8 and 12 posts the FECS's register
//! (`0x409620` then reads `0x1060`); the GPCCS's register stays unposted.
//! Which initialisation posts it is not established here.
//!
//! ## What this module does not do
//!
//! It does not write any register itself. It takes an [`Io`] and drives it.
//! The kernel path that calls it is gated on a source-level switch that is
//! off, because the register prerequisites are still being verified
//! separately.
use super::gr_images::Images;

/// The FECS Falcon's register window, as a BAR0 offset.
pub const FECS_BASE: u32 = 0x0040_9000;
/// The GPCCS Falcon's register window, as a BAR0 offset.
pub const GPCCS_BASE: u32 = 0x0041_a000;

/// The CPU control register, relative to a Falcon's base.
pub const CPUCTL: u32 = 0x100;
/// The register the pre-start zeroes, relative to a Falcon's base.
pub const PRESTART_ZERO: u32 = 0x10c;
/// The register the FECS pre-start writes the mask to.
pub const PRESTART_MASK: u32 = 0x840;
/// The instruction-memory control register, relative to a Falcon's base.
pub const IMEMC: u32 = 0x180;
/// The instruction-memory data port, relative to a Falcon's base.
pub const IMEMD: u32 = 0x184;
/// The instruction-memory tag register, relative to a Falcon's base.
pub const IMEMT: u32 = 0x188;
/// The data-memory control register, relative to a Falcon's base.
pub const DMEMC: u32 = 0x1c0;
/// The data-memory data port, relative to a Falcon's base.
pub const DMEMD: u32 = 0x1c4;

/// The address-increments bit of a memory control register.
pub const MEMC_AINCW: u32 = 0x0100_0000;
/// The value the CPU control register takes to start the CPU.
pub const CPUCTL_START: u32 = 2;
/// The IMEM tag advances every 64 words, that is every 256 bytes.
pub const TAG_WORDS: u32 = 64;
/// The zero-fill of the IMEM stops this many bytes above the code image.
pub const ZERO_FILL_MARGIN: u32 = 512;
/// The value the FECS pre-start writes to the mask register.
pub const PRESTART_MASK_VALUE: u32 = 0xffff_ffff;

/// One GR Falcon of a GM107.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Falcon {
    /// The engine's name, for the notes.
    pub name: &'static str,
    /// The engine's register window, as a BAR0 offset.
    pub base: u32,
    /// The BAR0 offset of the register that reports the IMEM capacity.
    ///
    /// The GPCCS's address is **observed**, not derived: the original
    /// reaches its registers through register objects and register ids, and
    /// that translation is not reproduced here.
    pub capacity_register: u32,
    /// Whether the pre-start writes the mask register before the zero write.
    pub prestart_mask: bool,
}

/// The FECS of a GM107.
pub const FECS: Falcon = Falcon {
    name: "fecs",
    base: FECS_BASE,
    capacity_register: 0x0040_9620,
    prestart_mask: true,
};

/// The GPCCS of a GM107.
///
/// Its capacity register reads the poison word of an unposted register on a
/// cold start, and stays unreadable after the pulse that posts the FECS's
/// register, so the handoff refuses it.
pub const GPCCS: Falcon = Falcon {
    name: "gpccs",
    base: GPCCS_BASE,
    capacity_register: 0x0050_2620,
    prestart_mask: false,
};

/// Why an upload did not happen.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    /// The caller's buffer is shorter than the region.
    Bounds,
    /// A register access failed; the errno is the access's.
    Register(i32),
    /// The engine's IMEM is too small for the image this module would write.
    CapacityTooSmall {
        /// The engine that refused.
        engine: &'static str,
        /// The capacity the register reported, in bytes.
        capacity: u32,
        /// The size the upload needs, in bytes.
        required: u32,
    },
    /// The capacity register could not be read.
    ///
    /// The driver reads `0xffffffff` from a register it cannot read. Masked
    /// down to the capacity's low byte that would look like a large, healthy
    /// IMEM, so the sentinel is rejected before it is used.
    CapacityUnavailable {
        /// The engine whose register did not read.
        engine: &'static str,
    },
    /// The capacity register read the poison word of an unposted register.
    ///
    /// The register is not readable yet: it answers with the poison word
    /// instead of a capacity. This is refused **before** the value is masked
    /// down to the capacity's low byte, because a poison word's low byte
    /// can be a plausible capacity.
    CapacityUnposted {
        /// The engine whose register is not posted.
        engine: &'static str,
        /// The raw value the register read.
        raw: u32,
    },
    /// The size arithmetic overflowed.
    Arithmetic,
}

/// When the two engines' capacity registers are read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CapacityOrder {
    /// Each engine's capacity is read at its own position in the observed
    /// sequence: the GPCCS's before the GPCCS upload, the FECS's after the
    /// GPCCS has started.
    ///
    /// This is the order the stock driver was observed to use. Its
    /// consequence is that a FECS whose capacity register is not ready is
    /// discovered **after** the GPCCS has been started.
    Observed,
    /// Both capacities are read and checked before the first register write,
    /// so an engine that cannot hold its image — or whose capacity register
    /// is not posted — stops the handoff before anything has been started.
    ///
    /// The FECS's capacity register is then read earlier than the original
    /// reads it. That is a deliberate fail-closed choice: on the live card
    /// the GPCCS's capacity register is not posted during a cold start, and
    /// the handoff must not leave one engine running and the other refused.
    BeforeAnyWrite,
}

/// The register access the upload needs. The offsets are BAR0 offsets.
pub trait Io {
    fn read32(&mut self, offset: u32) -> Result<u32, i32>;
    fn write32(&mut self, offset: u32, value: u32) -> Result<(), i32>;
}

/// What one engine's upload did.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct Outcome {
    /// The capacity the register reported, in bytes.
    pub capacity_bytes: u32,
    /// The size the upload needed, in bytes.
    pub required_bytes: u32,
    /// The data words written to the DMEM.
    pub dmem_words: u32,
    /// The code words written to the IMEM, including the zero-fill.
    pub imem_words: u32,
    /// The IMEM tags written, counting the zero written before the code.
    pub imem_tags: u32,
    /// The zero bytes written after the code image.
    pub zero_fill_bytes: u32,
    /// The sum of the code words, as the original accumulates it.
    pub code_checksum: u32,
    /// The sum of the data words, as the original accumulates it.
    pub data_checksum: u32,
}

/// What the two-engine handoff did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Handoff {
    /// The GPCCS, which goes first.
    pub gpccs: Outcome,
    /// The FECS, which goes second.
    pub fecs: Outcome,
}

/// The size the upload needs for a code image of `code_bytes` bytes.
///
/// This is the original's own arithmetic: the code image rounded **down** to
/// a whole number of words, rounded down again to a 256-byte boundary, plus
/// the margin. The rounding down is why the result for 255 bytes is 512 and
/// not 768.
pub fn required_bytes(code_bytes: u32) -> Result<u32, Error> {
    let words = code_bytes >> 2;
    let written = words.checked_mul(4).ok_or(Error::Arithmetic)?;
    let aligned = written & !255;
    aligned
        .checked_add(ZERO_FILL_MARGIN)
        .ok_or(Error::Arithmetic)
}

/// The words of a region, little-endian, with a partial last word carried.
///
/// A region whose length is not a multiple of four keeps its last bytes: the
/// word is the region's remaining bytes followed by zeros.
///
/// The bytes are assembled one at a time on purpose. A slice copy can lower
/// to `memcpy`, and the kernel module must not carry a `memcpy` relocation.
fn words(bytes: &[u8]) -> impl Iterator<Item = u32> + '_ {
    bytes.chunks(4).map(|chunk| {
        // Small explicit loads also keep a dynamic memcpy out of the kernel object.
        u32::from_le_bytes([
            chunk[0],
            chunk.get(1).copied().unwrap_or(0),
            chunk.get(2).copied().unwrap_or(0),
            chunk.get(3).copied().unwrap_or(0),
        ])
    })
}

/// Read an engine's capacity register and return it in bytes.
///
/// Two reads are refused before the value is used:
///
/// * the poison word of an **unposted** register, which is checked first and
///   on the whole upper half — masked down to the capacity's low byte it
///   could carry a plausible capacity and pass the size check;
/// * the driver's `0xffffffff` sentinel, which masked down would look like
///   a large, healthy IMEM.
///
/// The poison word is the driver's own
/// [`legacy_hal::pre_gsp_boot::is_unposted_register`](super::legacy_hal::pre_gsp_boot::is_unposted_register),
/// so this module and the rest of the driver agree on what "not a value"
/// means.
fn read_capacity<S: Io>(io: &mut S, falcon: &Falcon) -> Result<u32, Error> {
    let raw = io
        .read32(falcon.capacity_register)
        .map_err(Error::Register)?;
    if raw == u32::MAX {
        return Err(Error::CapacityUnavailable {
            engine: falcon.name,
        });
    }
    if super::legacy_hal::pre_gsp_boot::is_unposted_register(raw) {
        return Err(Error::CapacityUnposted {
            engine: falcon.name,
            raw,
        });
    }
    Ok((raw & 0xff) << 8)
}

/// The upload of one engine, with the capacity already read.
fn upload_with_capacity<S: Io>(
    io: &mut S,
    falcon: &Falcon,
    code: &[u8],
    data: &[u8],
    capacity_bytes: u32,
) -> Result<Outcome, Error> {
    let required = required_bytes(code.len() as u32)?;
    if capacity_bytes < required {
        return Err(Error::CapacityTooSmall {
            engine: falcon.name,
            capacity: capacity_bytes,
            required,
        });
    }
    let mut outcome = Outcome {
        capacity_bytes,
        required_bytes: required,
        ..Outcome::default()
    };

    // The data image goes to the data memory first.
    io.write32(falcon.base + DMEMC, MEMC_AINCW)
        .map_err(Error::Register)?;
    for word in words(data) {
        io.write32(falcon.base + DMEMD, word)
            .map_err(Error::Register)?;
        outcome.data_checksum = outcome.data_checksum.wrapping_add(word);
        outcome.dmem_words += 1;
    }

    // The code image goes to the instruction memory, with a tag before every
    // 64th word. The word index is the count of the words already written,
    // so the tag is written before the word whose index is a multiple of 64.
    io.write32(falcon.base + IMEMC, MEMC_AINCW)
        .map_err(Error::Register)?;
    let mut tag = 0u32;
    io.write32(falcon.base + IMEMT, tag)
        .map_err(Error::Register)?;
    outcome.imem_tags = 1;
    let mut written = 0u32;
    for word in words(code) {
        if outcome.imem_words != 0 && outcome.imem_words.is_multiple_of(TAG_WORDS) {
            tag += 1;
            io.write32(falcon.base + IMEMT, tag)
                .map_err(Error::Register)?;
            outcome.imem_tags += 1;
        }
        io.write32(falcon.base + IMEMD, word)
            .map_err(Error::Register)?;
        outcome.code_checksum = outcome.code_checksum.wrapping_add(word);
        outcome.imem_words += 1;
        written += 4;
    }

    // The zero-fill of the instruction memory up to the required size.
    while written < required {
        if written != 0 && written.is_multiple_of(256) {
            tag += 1;
            io.write32(falcon.base + IMEMT, tag)
                .map_err(Error::Register)?;
            outcome.imem_tags += 1;
        }
        io.write32(falcon.base + IMEMD, 0)
            .map_err(Error::Register)?;
        written += 4;
        outcome.imem_words += 1;
        outcome.zero_fill_bytes += 4;
    }

    // The pre-start, then the start.
    if falcon.prestart_mask {
        io.write32(falcon.base + PRESTART_MASK, PRESTART_MASK_VALUE)
            .map_err(Error::Register)?;
    }
    io.write32(falcon.base + PRESTART_ZERO, 0)
        .map_err(Error::Register)?;
    io.write32(falcon.base + CPUCTL, CPUCTL_START)
        .map_err(Error::Register)?;
    Ok(outcome)
}

/// The upload of one engine: read its capacity, then upload.
pub fn upload_sequence<S: Io>(
    io: &mut S,
    falcon: &Falcon,
    code: &[u8],
    data: &[u8],
) -> Result<Outcome, Error> {
    let capacity = read_capacity(io, falcon)?;
    upload_with_capacity(io, falcon, code, data, capacity)
}

/// The two-engine handoff: the GPCCS first, then the FECS.
///
/// The capacity registers are read in the order [`CapacityOrder`] selects. In
/// the observed order the FECS's capacity is read after the GPCCS has
/// started, which is what the stock driver does; the alternative reads both
/// capacities first so that an engine which cannot hold its image stops the
/// handoff before anything has been started.
pub fn handoff<S: Io>(
    io: &mut S,
    order: CapacityOrder,
    fecs_code: &[u8],
    fecs_data: &[u8],
    gpccs_code: &[u8],
    gpccs_data: &[u8],
) -> Result<Handoff, Error> {
    match order {
        CapacityOrder::BeforeAnyWrite => {
            let gpccs_capacity = read_capacity(io, &GPCCS)?;
            let fecs_capacity = read_capacity(io, &FECS)?;
            let gpccs_required = required_bytes(gpccs_code.len() as u32)?;
            let fecs_required = required_bytes(fecs_code.len() as u32)?;
            if gpccs_capacity < gpccs_required {
                return Err(Error::CapacityTooSmall {
                    engine: GPCCS.name,
                    capacity: gpccs_capacity,
                    required: gpccs_required,
                });
            }
            if fecs_capacity < fecs_required {
                return Err(Error::CapacityTooSmall {
                    engine: FECS.name,
                    capacity: fecs_capacity,
                    required: fecs_required,
                });
            }
            let gpccs = upload_with_capacity(io, &GPCCS, gpccs_code, gpccs_data, gpccs_capacity)?;
            let fecs = upload_with_capacity(io, &FECS, fecs_code, fecs_data, fecs_capacity)?;
            Ok(Handoff { gpccs, fecs })
        }
        CapacityOrder::Observed => {
            let gpccs_capacity = read_capacity(io, &GPCCS)?;
            let gpccs = upload_with_capacity(io, &GPCCS, gpccs_code, gpccs_data, gpccs_capacity)?;
            let fecs_capacity = read_capacity(io, &FECS)?;
            let fecs = upload_with_capacity(io, &FECS, fecs_code, fecs_data, fecs_capacity)?;
            Ok(Handoff { gpccs, fecs })
        }
    }
}

/// A pair of byte buffers one region's image is copied into.
///
/// The core does not allocate, so the owner is whatever the caller owns: the
/// kernel's allocation or a test's buffers.
pub trait ByteOwner {
    /// The FECS instruction region.
    fn fecs_code(&mut self) -> &mut [u8];
    /// The FECS data region.
    fn fecs_data(&mut self) -> &mut [u8];
    /// The GPCCS instruction region.
    fn gpccs_code(&mut self) -> &mut [u8];
    /// The GPCCS data region.
    fn gpccs_data(&mut self) -> &mut [u8];
}

/// The sizes of the four regions of a staged image.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Sizes {
    pub fecs_code: usize,
    pub fecs_data: usize,
    pub gpccs_code: usize,
    pub gpccs_data: usize,
}

/// The staged GR image: the owner of the buffers and their validated
/// lengths.
///
/// The owner is held by value, so the upload stage can keep the staged
/// bytes: they are copied out of the decoded catalog, which is alive only
/// while the preparation runs, and they do not borrow it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Staged<O> {
    /// The owner's buffers.
    pub owner: O,
    /// The sizes of the four regions.
    pub sizes: Sizes,
}

fn copy(destination: &mut [u8], source: &[u8]) {
    for (target, value) in destination.iter_mut().zip(source) {
        *target = core::hint::black_box(*value);
    }
}

/// Copy the four GR regions into the owner's buffers.
///
/// The regions are copied exactly. A region whose length is not a multiple
/// of four keeps its last bytes: the upload carries them in the last word.
pub fn stage<O: ByteOwner>(images: &Images<'_>, mut owner: O) -> Result<Staged<O>, Error> {
    let sizes = Sizes {
        fecs_code: images.fecs.instructions.region.bytes.len(),
        fecs_data: images.fecs.data.region.bytes.len(),
        gpccs_code: images.gpccs.instructions.region.bytes.len(),
        gpccs_data: images.gpccs.data.region.bytes.len(),
    };
    // The four buffers are copied one after the other: the owner lends them
    // out one at a time.
    {
        let buffer = owner
            .fecs_code()
            .get_mut(..sizes.fecs_code)
            .ok_or(Error::Bounds)?;
        copy(buffer, images.fecs.instructions.region.bytes);
    }
    {
        let buffer = owner
            .fecs_data()
            .get_mut(..sizes.fecs_data)
            .ok_or(Error::Bounds)?;
        copy(buffer, images.fecs.data.region.bytes);
    }
    {
        let buffer = owner
            .gpccs_code()
            .get_mut(..sizes.gpccs_code)
            .ok_or(Error::Bounds)?;
        copy(buffer, images.gpccs.instructions.region.bytes);
    }
    {
        let buffer = owner
            .gpccs_data()
            .get_mut(..sizes.gpccs_data)
            .ok_or(Error::Bounds)?;
        copy(buffer, images.gpccs.data.region.bytes);
    }
    Ok(Staged { owner, sizes })
}

#[cfg(test)]
#[path = "gr_falcon_upload_tests.rs"]
mod tests;
