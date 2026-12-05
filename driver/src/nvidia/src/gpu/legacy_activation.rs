//! What a legacy engine activation needs: which slot it may take, and the
//! video memory it reserves.
//!
//! Evidence class: **[A]** — this driver's own analysis and implementation.
//! This is the legacy (Maxwell/Pascal pre-GSP) engine's own activation, and
//! it lives here so that the decisions it makes can be exercised by tests:
//! the kernel crate is built by `rustc` against the kernel headers and is
//! not part of the cargo workspace, so anything that lives only there cannot
//! be tested on the host.
//!
//! ## The slot
//!
//! The engine pool holds a fixed number of slots. A slot may be taken only if
//! it is free, and a GPU that is already live must not be activated a second
//! time: activating it again would overwrite a running engine's state. The
//! choice is therefore made before anything is changed, and a refusal
//! changes nothing.
//!
//! ## The memory
//!
//! The activation reserves a dummy page, both buffers of every runlist, and
//! the main graphics context. The reservations are computed with the
//! allocator's **own** arithmetic — a checked subtraction followed by the
//! allocator's rounding down to the alignment — and the floor is checked
//! against each resulting address, not against a linear sum. A linear sum
//! disagrees with the allocator whenever a reservation's address rounds down:
//! the last reservation can land below the floor even though the sum fit.

/// One reservation of the legacy activation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Reservation {
    /// The address the reservation takes.
    pub address: u64,
    /// The cursor left behind by the reservation.
    pub cursor: u64,
}

/// The address a reservation of `bytes` would take, and the cursor it would
/// leave behind.
///
/// This is the allocator's own arithmetic: the subtraction is checked, the
/// result is rounded **down** to the alignment, and the floor is compared
/// against that rounded address. A caller that preflights with anything else
/// can disagree with the allocator and reserve memory that is not there.
pub fn reserve(cursor: u64, floor: u64, bytes: u64, align: u64) -> Option<Reservation> {
    let align = align.max(0x1000);
    let next = cursor.checked_sub(bytes)? & !(align - 1);
    if next < floor {
        return None;
    }
    Some(Reservation {
        address: next,
        cursor: next,
    })
}

/// The two physical PPC membership registers and the independently fused TPC
/// mask must describe the same GM107. Retain the partition order for GR setup.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Gm107Partitions {
    masks: [u32; 2],
}

impl Gm107Partitions {
    pub fn new(active: u32, masks: [u32; 2]) -> Option<Self> {
        (active != 0
            && active & !0x1f == 0
            && masks[0] & masks[1] == 0
            && masks[0] | masks[1] == active)
            .then_some(Self { masks })
    }

    pub fn read(active: u32, mut read: impl FnMut(u64) -> Option<u32>) -> Option<Self> {
        let mut membership = |reg| {
            read(reg)
                .filter(|&value| !super::legacy_hal::pre_gsp_boot::is_unposted_register(value))
                .map(|value| value & 0xff)
        };
        Self::new(active, [membership(0x500c30)?, membership(0x500c34)?])
    }

    pub fn masks(self) -> [u32; 2] {
        self.masks
    }

    pub fn attribute_bytes(self) -> u32 {
        (self.masks[0] | self.masks[1]).count_ones() * 32 * (0xff0 + 0x1800)
    }
}

/// Virtual layout for the private GM107 context-generation address space.
/// Keep the low 4 GiB and one guard page outside the scratch layout.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Gm107ScratchLayout {
    pub image: u64,
    pub bundle: u64,
    pub page_pool: u64,
    pub attributes: u64,
    pub end: u64,
}

impl Gm107ScratchLayout {
    pub fn new(image_bytes: u64, partitions: Gm107Partitions) -> Option<Self> {
        fn next_page(base: u64, bytes: u64) -> Option<u64> {
            Some(base.checked_add(bytes)?.checked_add(0xfff)? & !0xfff)
        }
        if image_bytes == 0 || image_bytes & 3 != 0 {
            return None;
        }
        let image = (1u64 << 32) + 0x1000;
        let bundle = next_page(image, image_bytes)?;
        let page_pool = next_page(bundle, Gm107GoldenBacking::BUNDLE_BYTES)?;
        let attributes = next_page(page_pool, Gm107GoldenBacking::PAGE_POOL_BYTES)?;
        let end = next_page(attributes, u64::from(partitions.attribute_bytes()))?;
        (end <= 1 << 40).then_some(Self {
            image,
            bundle,
            page_pool,
            attributes,
            end,
        })
    }
}

/// Byte offsets inside one channel group's private UVM resource. Its GPU VA
/// is assigned later, when UVM places the resource in the caller's window.
#[derive(Clone, Copy, Debug)]
pub struct Gm107GroupLayout {
    pub patch: u64,
    pub bundle: u64,
    pub page_pool: u64,
    pub attributes: u64,
    pub bytes: u64,
}

impl Gm107GroupLayout {
    pub fn new(image_bytes: u64, partitions: Gm107Partitions) -> Option<Self> {
        if image_bytes == 0 || image_bytes & 3 != 0 {
            return None;
        }
        let patch = image_bytes.checked_next_multiple_of(4096)?;
        let bundle = patch.checked_add(4096)?;
        let page_pool = bundle.checked_add(Gm107GoldenBacking::BUNDLE_BYTES)?;
        let attributes = page_pool.checked_add(Gm107GoldenBacking::PAGE_POOL_BYTES)?;
        let bytes = attributes
            .checked_add(u64::from(partitions.attribute_bytes()))?
            .checked_next_multiple_of(4096)?;
        (bytes < 1 << 40).then_some(Self {
            patch,
            bundle,
            page_pool,
            attributes,
            bytes,
        })
    }
}

/// Engine-private backing for the GM107 graphics-context generator. The main
/// image is separately reserved by VramPlan. No address in this plan is a GPU VA.
/// Sizes follow Nouveau v6.12 ctxgm107.c and gf100_grctx_generate_attrib_cb_size.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Gm107GoldenBacking {
    pub layout: Gm107ScratchLayout,
    pub partitions: Gm107Partitions,
    pub bundle: u64,
    pub page_pool: u64,
    pub attributes: u64,
    pub attribute_bytes: u64,
    pub root: u64,
    pub leaf: u64,
    pub instance: u64,
}

impl Gm107GoldenBacking {
    pub const BUNDLE_BYTES: u64 = 0x3000;
    pub const PAGE_POOL_BYTES: u64 = 0x8000;

    /// Populate only this private leaf and its parent. The image comes from
    /// the engine's prior context reservation above the bundle allocation.
    /// No BAR aperture, instance pointer or active directory is changed here.
    pub fn stage_context_entries(
        &self,
        image: u64,
        mut store: impl FnMut(u64, u64) -> bool,
    ) -> bool {
        use super::legacy_hal::{mmu_v1, MapTarget};
        let layout = self.layout;
        let ranges = [
            (layout.image, image, layout.bundle - layout.image),
            (layout.bundle, self.bundle, Self::BUNDLE_BYTES),
            (layout.page_pool, self.page_pool, Self::PAGE_POOL_BYTES),
            (
                layout.attributes,
                self.attributes,
                layout.end - layout.attributes,
            ),
        ];
        if image < self.bundle + Self::BUNDLE_BYTES
            || ranges
                .iter()
                .any(|&(_, phys, len)| !mmu_v1::linear_mapping_fits(MapTarget::Video, phys, len))
        {
            return false;
        }
        let Ok(first) = mmu_v1::walk_va(layout.image, 17) else {
            return false;
        };
        for (va, phys, len) in ranges {
            let Ok(walk) = mmu_v1::walk_va(va, 17) else {
                return false;
            };
            for page in 0..len / 4096 {
                let slot = self.leaf + 8 * (u64::from(walk.small_pte_index) + page);
                if !store(
                    slot,
                    mmu_v1::linear_pte(MapTarget::Video, phys + 4096 * page),
                ) {
                    return false;
                }
            }
        }
        let entry = mmu_v1::encode_pde_multi(mmu_v1::PdeMultiParams {
            aperture_big: mmu_v1::PdeAperture::Invalid,
            size: mmu_v1::PdeSize::Full,
            addr_big: 0,
            vol_big: false,
            aperture_small: mmu_v1::PdeAperture::VideoMemory,
            vol_small: false,
            addr_small: self.leaf,
        });
        store(self.root + 8 * u64::from(first.pde_index), entry)
    }

    /// Prepare the detached instance only after the private page tables pass
    /// readback. Set its range limit before installing the directory address.
    /// The image pointer is a GPU VA inside this same address space.
    pub fn stage_context_instance(&self, mut store: impl FnMut(u64, u32) -> bool) -> bool {
        use super::legacy_hal::{chip::ChipId, mmu_v1};
        let block = mmu_v1::encode_inst_pdb(
            ChipId::Gm107,
            self.root,
            mmu_v1::PdeAperture::VideoMemory,
            false,
            false,
            0,
            self.layout.end - 1,
        );
        let image = self.layout.image;
        for (offset, value) in [
            (0x208, block.va_limit_208 as u32),
            (0x20c, (block.va_limit_208 >> 32) as u32),
            (0x204, block.word_204),
            (0x200, block.word_200),
            (0x210, image as u32 | 4),
            (0x214, (image >> 32) as u32),
        ] {
            if !store(self.instance + offset, value) {
                return false;
            }
        }
        true
    }

    pub fn reserve(
        cursor: u64,
        floor: u64,
        gpc_mask: u32,
        partitions: Gm107Partitions,
        image_bytes: u64,
    ) -> Option<Self> {
        if gpc_mask != 1 {
            return None;
        }
        let layout = Gm107ScratchLayout::new(image_bytes, partitions)?;
        let attribute_bytes = u64::from(partitions.attribute_bytes());
        let bundle = reserve(cursor, floor, Self::BUNDLE_BYTES, 4096)?.address;
        let page_pool = reserve(bundle, floor, Self::PAGE_POOL_BYTES, 4096)?.address;
        let attributes = reserve(page_pool, floor, layout.end - layout.attributes, 4096)?.address;
        // The isolated M10 uses 128 KiB big-page geometry. All scratch
        // mappings use its 4 KiB leaves and must fit under one root entry.
        use super::legacy_hal::mmu_v1;
        let first = mmu_v1::walk_va(layout.image, 17).ok()?;
        let last = mmu_v1::walk_va(layout.end - 1, 17).ok()?;
        if first.pde_index != last.pde_index {
            return None;
        }
        let [root_format, _, leaf_format] = mmu_v1::init_levels_gm10x(17).ok()?;
        let root = reserve(attributes, floor, root_format.table_bytes(), 4096)?.address;
        let leaf = reserve(root, floor, leaf_format.table_bytes(), 4096)?.address;
        let instance = reserve(leaf, floor, 4096, 4096)?.address;
        Some(Self {
            layout,
            partitions,
            bundle,
            page_pool,
            attributes,
            attribute_bytes,
            root,
            leaf,
            instance,
        })
    }
}

#[cfg(test)]
#[test]
fn gm107_golden_backing_uses_active_tpcs_and_respects_floor() {
    let partitions = Gm107Partitions::read(0x1f, |reg| match reg {
        0x500c30 => Some(0x15),
        0x500c34 => Some(0x0a),
        _ => None,
    })
    .unwrap();
    assert_eq!(partitions.masks(), [0x15, 0xa]);
    let p = Gm107GoldenBacking::reserve(0x2000000, 0, 1, partitions, 108800).unwrap();
    assert_eq!(p.layout.image, 0x1_0000_1000);
    assert_eq!(p.layout.bundle, 0x1_0001_c000);
    assert_eq!(p.layout.page_pool, 0x1_0001_f000);
    assert_eq!(p.layout.attributes, 0x1_0002_7000);
    let image_span = p.layout.bundle - p.layout.image;
    let attribute_span = p.layout.end - p.layout.attributes;
    assert_eq!(image_span - 108800, 1792);
    assert_eq!(attribute_span - p.attribute_bytes, 2560);
    assert_eq!(p.attributes + attribute_span, p.page_pool);
    let plan = vram_plan::<1>(0x2000000, 0, 108800, 4096).unwrap();
    assert_eq!(
        plan.context.address + image_span,
        plan.dummy_page.address - 2 * plan.runlist_stride
    );
    let image = 0x2100000;
    extern crate std;
    let mut writes = std::vec::Vec::new();
    assert!(!p.stage_context_entries(p.instance, |_, _| panic!("overlap accepted")));
    assert!(p.stage_context_entries(image, |slot, entry| {
        writes.push((slot, entry));
        true
    }));
    assert_eq!(writes.len(), 439);
    let mut pages = writes[..438].iter();
    for (base, count) in [
        (image, 27),
        (p.bundle, 3),
        (p.page_pool, 8),
        (p.attributes, 400),
    ] {
        for index in 0..count {
            let &(slot, entry) = pages.next().unwrap();
            assert!((p.leaf..p.root).contains(&slot));
            assert_eq!(
                entry,
                super::legacy_hal::mmu_v1::linear_pte(
                    super::legacy_hal::MapTarget::Video,
                    base + index * 4096
                )
            );
        }
    }
    assert!(writes[..438]
        .windows(2)
        .all(|pair| pair[1].0 == pair[0].0 + 8));
    assert!((p.root..p.attributes).contains(&writes[438].0));
    let mut attempts = 0;
    assert!(!p.stage_context_entries(image, |_, _| {
        attempts += 1;
        attempts < 4
    }));
    assert_eq!(attempts, 4);
    let mut words = std::vec::Vec::new();
    assert!(p.stage_context_instance(|slot, word| {
        words.push((slot - p.instance, word));
        true
    }));
    let limit = p.layout.end - 1;
    assert_eq!(
        words.as_slice(),
        &[
            (0x208, limit as u32),
            (0x20c, (limit >> 32) as u32),
            (0x204, (p.root >> 32) as u32),
            (0x200, p.root as u32),
            (0x210, 0x1004),
            (0x214, 1),
        ]
    );
    for invalid in [0, 3, 1 << 40, u64::MAX - 3] {
        assert!(Gm107ScratchLayout::new(invalid, partitions).is_none());
    }
    assert_eq!(p.attribute_bytes, 0x20 * (0xff0 + 0x1800) * 5);
    assert_eq!(p.instance + 4096, p.leaf);
    assert_eq!(p.leaf + 256 * 1024, p.root);
    assert_eq!(p.root + 64 * 1024, p.attributes);
    assert!(Gm107GoldenBacking::reserve(1 << 30, 0, 1, partitions, 128 << 20).is_none());
    assert!(p.attributes + p.attribute_bytes <= p.page_pool);
    assert!(p.page_pool + Gm107GoldenBacking::PAGE_POOL_BYTES <= p.bundle);
    assert_eq!(p.bundle + Gm107GoldenBacking::BUNDLE_BYTES, 0x2000000);
    assert!(
        Gm107GoldenBacking::reserve(0x2000000, p.instance + 1, 1, partitions, 108800).is_none()
    );
    assert!(Gm107GoldenBacking::reserve(0x2000000, p.instance, 1, partitions, 108800).is_some());
    assert!(Gm107GoldenBacking::reserve(0x2000000, 0, 2, partitions, 108800).is_none());
    assert!(Gm107Partitions::read(0x1f, |_| None).is_none());
    assert!(Gm107Partitions::read(0x1f, |_| Some(u32::MAX)).is_none());
    assert!(Gm107Partitions::read(0x1f, |reg| {
        Some(if reg == 0x500c30 { 0x1f } else { 0xbadf3000 })
    })
    .is_none());
    for masks in [[0x15, 0xb], [0x15, 2], [0x35, 0xa]] {
        assert!(Gm107Partitions::new(0x1f, masks).is_none());
    }
}

/// The GM107 FIFO owns one contiguous control area with one USERD per channel.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct UserdSlab {
    base: u64,
    channels: u32,
}

impl UserdSlab {
    pub fn reserve(cursor: u64, floor: u64, channels: u32) -> Option<Self> {
        if channels == 0 {
            return None;
        }
        let bytes = u64::from(channels) * crate::fifo::USERD_BYTES as u64;
        let reservation = reserve(cursor, floor, bytes, 4096)?;
        if !super::legacy_hal::mmu_v1::linear_mapping_fits(
            super::legacy_hal::MapTarget::Video,
            reservation.address,
            bytes,
        ) {
            return None;
        }
        Some(Self {
            base: reservation.address,
            channels,
        })
    }

    pub fn base(self) -> u64 {
        self.base
    }

    pub fn bytes(self) -> u64 {
        u64::from(self.channels) * crate::fifo::USERD_BYTES as u64
    }

    pub fn channel_address(self, channel: u32) -> Option<u64> {
        (channel < self.channels)
            .then(|| self.base + u64::from(channel) * crate::fifo::USERD_BYTES as u64)
    }
}

/// Private BAR1 page tables for the preallocated GM107 USERD. Preparing these
/// pages does not change the active BAR1 translation or expose the slab.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct UserdTables {
    pub root: u64,
    pub leaf: u64,
    pub instance: u64,
    pub va: u64,
    slab: UserdSlab,
    walk: super::legacy_hal::mmu_v1::VaWalkV1,
    aperture: u64,
}

impl UserdTables {
    pub fn reserve(slab: UserdSlab, floor: u64, aperture: u64) -> Option<Self> {
        use super::legacy_hal::mmu_v1;
        let bytes = slab.bytes();
        if !aperture.is_power_of_two() || aperture > 1 << 40 || !bytes.is_multiple_of(4096) {
            return None;
        }
        // Downward allocation in this private address space, leaving the final
        // guard page. GM107 uses 128 KiB allocation groups.
        let va = aperture.checked_sub(4096)?.checked_sub(bytes)? & !(0x20000 - 1);
        let start = mmu_v1::walk_va(va, 17).ok()?;
        let end = mmu_v1::walk_va(va + bytes - 1, 17).ok()?;
        if va == 0 || start.pde_index != end.pde_index {
            return None;
        }
        let [root_format, _, leaf_format] = mmu_v1::init_levels_gm10x(17).ok()?;
        let root = reserve(slab.base, floor, root_format.table_bytes(), 4096)?.address;
        let leaf = reserve(root, floor, leaf_format.table_bytes(), 4096)?.address;
        let instance = reserve(leaf, floor, 4096, 4096)?.address;
        Some(Self {
            root,
            leaf,
            instance,
            va,
            slab,
            walk: start,
            aperture,
        })
    }

    /// Return the slot's VRAM address and the offset into this BAR1 translation.
    /// Both name the same 512 bytes. Neither address comes from the caller.
    pub fn channel_slot(&self, id: u32) -> Option<(u64, u64)> {
        let vram = self.slab.channel_address(id)?;
        let offset = self.va.checked_add(vram.checked_sub(self.slab.base())?)?;
        let end = offset.checked_add(crate::fifo::USERD_BYTES as u64)?;
        (end <= self.aperture).then_some((vram, offset))
    }

    /// Emit entries in child-before-parent order. The caller zeroes the three
    /// private allocations before writing and flushes before checking them.
    pub fn entries(&self, mut store: impl FnMut(u64, u64)) {
        use super::legacy_hal::{chip::ChipId, mmu_v1, MapTarget};
        let walk = self.walk;
        let pages = self.slab.bytes() / 4096;
        for page in 0..pages {
            let address = self.leaf + (u64::from(walk.small_pte_index) + page) * 8;
            store(
                address,
                mmu_v1::linear_pte(MapTarget::Video, self.slab.base + page * 4096),
            );
        }
        let pde = mmu_v1::encode_pde_multi(mmu_v1::PdeMultiParams {
            aperture_big: mmu_v1::PdeAperture::Invalid,
            size: mmu_v1::PdeSize::Full,
            addr_big: 0,
            vol_big: false,
            aperture_small: mmu_v1::PdeAperture::VideoMemory,
            vol_small: false,
            addr_small: self.leaf,
        });
        store(self.root + u64::from(walk.pde_index) * 8, pde);
        let block = mmu_v1::encode_inst_pdb(
            ChipId::Gm107,
            self.root,
            mmu_v1::PdeAperture::VideoMemory,
            false,
            false,
            0,
            self.aperture - 1,
        );
        store(self.instance + 0x208, block.va_limit_208);
        store(
            self.instance + 0x200,
            u64::from(block.word_204) << 32 | u64::from(block.word_200),
        );
    }
}

/// The reservations a legacy activation makes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VramPlan<const RUNLISTS: usize> {
    /// The dummy page.
    pub dummy_page: Reservation,
    /// The distance between two runlist buffers.
    ///
    /// The buffers are contiguous and evenly spaced, so the plan carries the
    /// distance instead of the addresses. The addresses are produced by
    /// `runlist_addresses`, which walks them one at a time: a plan that
    /// carried them all would be a large by-value value, and passing it
    /// across the kernel boundary would copy it.
    runlist_stride: u64,
    /// The main graphics context.
    pub context: Reservation,
    /// The cursor after the last reservation.
    pub cursor: u64,
}

impl<const RUNLISTS: usize> VramPlan<RUNLISTS> {
    /// The Dma buffer addresses in allocation order. Construction checked the
    /// full pool size and both ends before this iterator can be used.
    pub fn runlist_addresses(&self) -> impl Iterator<Item = u64> + '_ {
        (1..=(RUNLISTS as u64) * 2).map(|i| self.dummy_page.address - i * self.runlist_stride)
    }
}

/// The whole reservation plan, or `None` when any reservation would fall
/// below the floor.
///
/// The plan is computed before the engine is changed, so that an activation
/// that cannot be satisfied leaves the slot exactly as it was, with no
/// address reserved and no memory written.
pub fn vram_plan<const RUNLISTS: usize>(
    cursor: u64,
    floor: u64,
    main_ctx_size: u64,
    runlist_bytes: u64,
) -> Option<VramPlan<RUNLISTS>> {
    // A main graphics context of no size is not a plan: the reservation
    // would be an empty one, and the caller that has no discovered size must
    // be refused rather than given a plan that reserves nothing for it.
    if main_ctx_size == 0 {
        return None;
    }
    let dummy_page = reserve(cursor, floor, 0x1000, 0x1000)?;
    // The runlist pool is contiguous and evenly spaced: every buffer is one
    // stride below the previous one, and the last one is the lowest. The
    // context reservation lies below the pool's low end, so the context is
    // the lowest address of the plan and its own floor check is the stricter
    // of the two: it refuses a plan whose pool would reach below the floor.
    let runlist_stride = runlist_bytes.checked_next_multiple_of(0x1000)?;
    let buffer_count = (RUNLISTS as u64).checked_mul(2)?;
    let pool_bytes = runlist_stride.checked_mul(buffer_count)?;
    let pool_low = dummy_page.cursor.checked_sub(pool_bytes)?;
    let context = reserve(
        pool_low,
        floor,
        main_ctx_size.checked_next_multiple_of(0x1000)?,
        0x1000,
    )?;
    Some(VramPlan {
        dummy_page,
        runlist_stride,
        context,
        cursor: context.cursor,
    })
}

/// What an activation should do with the engine slots.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SlotChoice {
    /// Activate this slot.
    Activate(usize),
    /// The GPU is already live. The activation is refused and nothing is
    /// changed.
    AlreadyActive,
    /// No slot is free.
    NoSlot,
}

/// The slot an activation may take.
///
/// `count` is the number of slots the pool holds, and `slot` reports, for
/// each of them, whether it is in use and which GPU it belongs to. A slot
/// that is in use for the same GPU is not reused: the activation would
/// overwrite a live engine's state, so it is refused instead.
pub fn choose_slot<F>(count: usize, slot: F, gpu_id: u32) -> SlotChoice
where
    F: FnMut(usize) -> (bool, u32),
{
    let mut slot = slot;
    let mut free = None;
    for index in 0..count {
        let (in_use, owner) = slot(index);
        if in_use {
            if owner == gpu_id {
                return SlotChoice::AlreadyActive;
            }
        } else if free.is_none() {
            free = Some(index);
        }
    }
    match free {
        Some(index) => SlotChoice::Activate(index),
        None => SlotChoice::NoSlot,
    }
}

/// The video region a legacy activation published, and the one it replaced.
///
/// The teardown restores the replaced region rather than clearing the field,
/// so an activation that found a region already there does not lose it, and
/// an activation that found none leaves the field empty again.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VideoPublication {
    replaced: Option<crate::rmapi::memory::VideoRegion>,
}

impl VideoPublication {
    /// The publication that replaced `replaced`.
    pub const fn new(replaced: Option<crate::rmapi::memory::VideoRegion>) -> Self {
        VideoPublication { replaced }
    }

    /// The region the teardown restores.
    pub const fn restore(&self) -> Option<crate::rmapi::memory::VideoRegion> {
        self.replaced
    }
}

/// One step of an idle legacy engine's teardown.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LegacyTeardownStep {
    /// Release the memory the activation reserved.
    ReleaseReservedMemory,
    /// Clear the engine's own bookkeeping, so that the slot is free again.
    ClearEngineState,
    /// A write to the hardware. The idle legacy teardown has none: this
    /// variant exists so that adding one is a change the test above sees.
    RegisterWrite,
}

/// The teardown of an idle legacy engine, in order.
///
/// There is **no register step**. An idle legacy engine never bound a
/// channel, never scheduled a TSG, never used a runlist and never armed an
/// interrupt, so there is nothing to write to the hardware. The GV100
/// teardown's sequence — the channel disable, the TSG preempt, the runlist
/// drain, the interrupt acknowledge and the fourteen PBDMA clears — belongs
/// to the GV100 and is not part of a legacy teardown.
///
/// The teardown also does not stop the UVM fault poller. That poller is
/// global and one GPU's teardown must not silence it for the others.
pub const LEGACY_IDLE_TEARDOWN: [LegacyTeardownStep; 2] = [
    LegacyTeardownStep::ReleaseReservedMemory,
    LegacyTeardownStep::ClearEngineState,
];

/// What the legacy engine was doing when the teardown was asked for.
///
/// The register-free teardown may only run on an engine that never did
/// anything. An engine with a bound channel, a scheduled TSG, a used runlist,
/// an armed interrupt or an owned fault ring has hardware state that a
/// teardown that writes no register would leave behind.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum LegacyArchitecture {
    /// A GM107 engine. This is the only chip this path is qualified for.
    #[default]
    Gm107,
    /// Any other engine: a Maxwell or Pascal part other than the GM107, or a
    /// Volta. The legacy teardown is not qualified for it.
    Other,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct LegacyEngineState {
    /// The architecture the engine was activated for.
    pub architecture: LegacyArchitecture,
    /// The channels the engine ever bound or enabled.
    pub tracked_channels: usize,
    /// The TSGs the engine ever scheduled.
    pub tracked_tsgs: usize,
    /// The runlists the engine ever used.
    pub used_runlists: u32,
    /// Whether the engine armed the PGRAPH interrupt.
    pub irq_armed: bool,
    /// Whether the engine still holds an interrupt handle. The handle is
    /// owned on its own: `disarm_pgraph_irq` acts on it even when the
    /// interrupt was never armed.
    pub irq_handle: bool,
    /// Whether the engine owns a replayable fault ring.
    pub fault_ring: bool,
    /// The per-TSG copies of the golden GR context.
    pub tsg_contexts: usize,
    /// The UVM runlist entries in use.
    pub uvm_runlists: usize,
    /// The PRAMIN depth the engine reached.
    pub pramin_depth: u32,
    /// Whether the engine brought NVLink up.
    pub nvlink_ready: bool,
    /// The peers that hold a reference or a programmed hardware link.
    pub peer_links: usize,
}

impl LegacyEngineState {
    /// Whether the engine is idle: nothing of it was ever put to work.
    pub fn is_idle(&self) -> bool {
        self.architecture == LegacyArchitecture::Gm107
            && self.tracked_channels == 0
            && self.tracked_tsgs == 0
            && self.used_runlists == 0
            && !self.irq_armed
            && !self.irq_handle
            && !self.fault_ring
            && self.tsg_contexts == 0
            && self.uvm_runlists == 0
            && self.pramin_depth == 0
            && !self.nvlink_ready
            && self.peer_links == 0
    }
}

/// The outcome of a legacy teardown.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LegacyTeardownOutcome {
    /// The engine was idle and has been torn down.
    TornDown,
    /// The engine was not idle, so nothing was changed.
    NotIdle,
    /// Could not release the owned BAR1 translation; keep its reservations.
    BindingReleaseFailed,
    /// No engine belongs to that GPU.
    NotFound,
}

/// The outcome of a legacy activation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ActivationOutcome {
    /// The engine was activated by this call, and the engine pool has
    /// confirmed that it is discoverable through the pool's own lookup.
    Activated,
    /// The GPU was already live. Nothing was changed.
    AlreadyActive,
    /// No engine slot was free.
    NoSlot,
    /// The video memory the activation needs could not be reserved.
    NoMemory,
    /// The engine was activated but the engine pool cannot find it.
    ///
    /// This is an internal inconsistency rather than a hardware state: the
    /// activation changed a slot, and the pool's own lookup — the way the
    /// rest of the driver discovers a live engine — does not return it. The
    /// slot is undone before this outcome is reported, so that no live
    /// engine is left behind that no teardown would find.
    NotLive,
}

#[cfg(test)]
mod tests {
    #[test]
    fn group_resource_reserves_distinct_pages_for_the_image_patch_list_and_buffers() {
        let partitions = super::Gm107Partitions::new(31, [21, 10]).unwrap();
        let layout = super::Gm107GroupLayout::new(108800, partitions).unwrap();
        assert_eq!(layout.patch, 27 * 4096);
        assert_eq!(layout.bundle, layout.patch + 4096);
        assert_eq!(layout.page_pool, layout.bundle + 0x3000);
        assert_eq!(layout.attributes, layout.page_pool + 0x8000);
        assert_eq!(
            layout.bytes,
            (layout.attributes + 1635840).next_multiple_of(4096)
        );
        for bytes in [0, 1, u64::MAX - 3] {
            assert!(super::Gm107GroupLayout::new(bytes, partitions).is_none());
        }
    }

    extern crate std;
    use super::*;

    #[test]
    fn m10_userd_reserves_one_page_aligned_slab_and_bounds_every_channel() {
        let floor = 0x12345000;
        let ceiling = floor + 0x100000;
        let slab = UserdSlab::reserve(ceiling, floor, 2048).unwrap();
        assert_eq!(slab.base(), floor);
        for channel in 0..2048 {
            assert_eq!(
                slab.channel_address(channel),
                Some(floor + u64::from(channel) * 512)
            );
        }
        assert_eq!(slab.channel_address(2048), None);
        assert_eq!(UserdSlab::reserve(ceiling - 1, floor, 2048), None);
        assert_eq!(UserdSlab::reserve(ceiling, floor, 0), None);
        assert_eq!(UserdSlab::reserve(1 << 40, 0, 2048), None);
    }

    #[test]
    fn m10_bar1_private_tables_cover_the_whole_slab_with_relocated_addresses() {
        let slab = UserdSlab::reserve(0x1_aa00_0000, 0x1000, 2048).unwrap();
        let plan = UserdTables::reserve(slab, 0x1000, 0x1000_0000).unwrap();
        assert_eq!(plan.va, 0xfee0000);
        for id in 0..2048 {
            let (vram, offset) = plan.channel_slot(id).unwrap();
            assert_eq!(vram, slab.base() + u64::from(id) * 512);
            assert_eq!(offset, plan.va + u64::from(id) * 512);
        }
        assert!(plan.channel_slot(2048).is_none());
        assert!(plan.channel_slot(u32::MAX).is_none());
        assert!(UserdTables::reserve(slab, plan.instance + 1, 0x1000_0000).is_none());
        assert!(UserdTables::reserve(slab, 0x1000, 0x10_0000).is_none());
        let mut image = std::collections::BTreeMap::new();
        plan.entries(|address, word| assert_eq!(image.insert(address, word), None));
        assert_eq!(image.len(), 259);
        for index in 0..256 {
            let pte = image[&(plan.leaf + (32480 + index) * 8)];
            assert_eq!(pte, ((slab.base() / 4096 + index) << 4) | 1);
        }
        assert_eq!(
            image[&(plan.root + 8)],
            ((plan.leaf >> 12) << 36) | (1 << 32)
        );
        assert_eq!(image[&(plan.instance + 0x208)], 0xfffffff);
        assert_eq!(image[&(plan.instance + 0x200)], plan.root);
    }

    /// The allocator the engine actually uses, copied so that the plan and
    /// the allocator can be compared against each other.
    fn allocator(cursor: &mut u64, floor: u64, bytes: u64, align: u64) -> Option<u64> {
        let align = align.max(0x1000);
        let next = cursor.checked_sub(bytes)? & !(align - 1);
        if next < floor {
            return None;
        }
        *cursor = next;
        Some(next)
    }

    #[test]
    fn the_plan_matches_the_allocator_reservation_for_reservation() {
        let floor = 0x1000_0000;
        let cursor = 0x8000_0000;
        let mut allocated = cursor;
        let dummy = allocator(&mut allocated, floor, 0x1000, 0x1000).unwrap();
        let mut runlists = [[0u64; 2]; 16];
        for rl in runlists.iter_mut() {
            for buffer in rl.iter_mut() {
                *buffer = allocator(&mut allocated, floor, 0x2_0000, 0x1000).unwrap();
            }
        }
        let context = allocator(&mut allocated, floor, 0x18_0000, 0x1000).unwrap();

        let plan = vram_plan::<16>(cursor, floor, 0x18_0000, 0x2_0000).expect("the plan fits");
        assert_eq!(plan.dummy_page.address, dummy);
        // The whole sequence is compared, so that the iterator is also shown
        // to emit no address beyond the plan's own runlists.
        assert!(plan.runlist_addresses().eq(runlists.into_iter().flatten()));
        assert_eq!(plan.context.address, context);
        assert_eq!(plan.cursor, allocated);
    }

    #[test]
    fn a_reservation_that_rounds_down_below_the_floor_is_refused() {
        // The linear sum of this activation is 0x2000, and the cursor is one
        // byte above it, so a preflight that subtracts the sum would fit. The
        // allocator rounds the last reservation down to a page, which lands
        // it at zero, below the floor of one.
        let plan = vram_plan::<0>(0x2001, 1, 0x1000, 0x2_0000);
        assert!(plan.is_none());
    }

    #[test]
    fn the_boundary_that_a_linear_sum_gets_wrong_is_refused_by_the_plan() {
        // With one runlist the linear sum is 0x1000 + 2 * 0x2000 + 0x1000.
        // The allocator rounds each reservation down to a page, so a cursor
        // one page below the sum still leaves the last reservation at zero,
        // below the floor of one, even though the sum itself would fit.
        let floor = 1;
        let sum = 0x1000 + 2 * 0x2_0000 + 0x1000;
        assert!(vram_plan::<1>(sum + 0xfff, floor, 0x1000, 0x2_0000).is_none());
        // One page higher and the whole plan fits.
        assert!(vram_plan::<1>(sum + 0x1000, floor, 0x1000, 0x2_0000).is_some());
    }

    #[test]
    fn a_plan_whose_lowest_reservation_reaches_below_the_floor_is_refused() {
        // The floor is a hard bound on every address the plan hands out. The
        // context reservation lies below the pool's low end, so the context
        // is the lowest address of the plan and its own floor check is the
        // one that refuses.
        let floor = 0x1_0000;
        // One runlist, two buffers of 0x2000 each, a dummy page and a
        // context of 0x1000.
        // At floor + 0x4000 the pool's low end is a page below the floor.
        assert!(vram_plan::<1>(floor + 0x4000, floor, 0x1000, 0x2000).is_none());
        // At floor + 0x5000 the pool's low end is exactly at the floor, and
        // it is the context that falls below it.
        assert!(vram_plan::<1>(floor + 0x5000, floor, 0x1000, 0x2000).is_none());
        // At floor + 0x6000 the whole plan fits exactly: the context lands
        // on the floor.
        assert!(vram_plan::<1>(floor + 0x6000, floor, 0x1000, 0x2000).is_some());
    }

    #[test]
    fn a_reservation_that_does_not_fit_anywhere_is_refused() {
        assert!(vram_plan::<16>(0x1000, 0x1000, 0x18_0000, 0x2_0000).is_none());
        // A cursor that cannot even hold the dummy page.
        assert!(vram_plan::<16>(0x800, 0, 0x1000, 0x2_0000).is_none());
    }

    #[test]
    fn a_main_context_of_no_size_is_refused() {
        // The size is discovered from the FECS. A caller with no discovered
        // size must be refused, and not given a plan that reserves nothing
        // for the main graphics context.
        assert!(vram_plan::<16>(0x8000_0000, 0x1000_0000, 0, 0x2_0000).is_none());
    }

    #[test]
    fn the_teardown_restores_the_region_the_activation_replaced() {
        let before = crate::rmapi::memory::VideoRegion {
            base: 0x1000,
            last: 0x2000,
        };
        let publication = VideoPublication::new(Some(before));
        assert_eq!(publication.restore(), Some(before));
    }

    #[test]
    fn the_teardown_leaves_the_region_empty_when_there_was_none() {
        let publication = VideoPublication::new(None);
        assert_eq!(publication.restore(), None);
    }

    #[test]
    fn the_idle_legacy_teardown_writes_no_register() {
        // The whole teardown is the two steps below. There is no register
        // step in it, and no step that can wait on a worker.
        assert_eq!(
            LEGACY_IDLE_TEARDOWN,
            [
                LegacyTeardownStep::ReleaseReservedMemory,
                LegacyTeardownStep::ClearEngineState,
            ]
        );
        for step in LEGACY_IDLE_TEARDOWN {
            assert!(!matches!(step, LegacyTeardownStep::RegisterWrite));
        }
    }

    #[test]
    fn an_engine_that_did_nothing_is_idle() {
        assert!(LegacyEngineState {
            architecture: LegacyArchitecture::Gm107,
            ..Default::default()
        }
        .is_idle());
    }

    #[test]
    fn an_engine_of_the_wrong_architecture_is_not_idle() {
        assert!(!LegacyEngineState {
            architecture: LegacyArchitecture::Other,
            ..Default::default()
        }
        .is_idle());
    }

    #[test]
    fn an_engine_that_still_holds_an_interrupt_handle_is_not_idle() {
        assert!(!LegacyEngineState {
            architecture: LegacyArchitecture::Gm107,
            irq_handle: true,
            ..Default::default()
        }
        .is_idle());
    }

    #[test]
    fn an_engine_with_hardware_state_is_not_idle() {
        // Each case names the architecture explicitly. A case that relied on
        // the default would still be refused if the default were ever
        // changed to another architecture, and it would then pass for the
        // wrong reason: the architecture check would mask the check under
        // test.
        let busy = [
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                tracked_channels: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                tracked_tsgs: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                used_runlists: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                irq_armed: true,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                irq_handle: true,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                fault_ring: true,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                tsg_contexts: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                uvm_runlists: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                pramin_depth: 1,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                nvlink_ready: true,
                ..Default::default()
            },
            LegacyEngineState {
                architecture: LegacyArchitecture::Gm107,
                peer_links: 1,
                ..Default::default()
            },
        ];
        for state in busy {
            assert!(!state.is_idle());
        }
    }

    #[test]
    fn a_free_slot_is_chosen() {
        let slots = [(false, 7u32), (false, 9), (false, 11)];
        assert_eq!(
            choose_slot(slots.len(), |index| slots[index], 7),
            SlotChoice::Activate(0)
        );
    }

    #[test]
    fn a_gpu_that_is_already_live_is_refused_without_choosing_a_slot() {
        let slots = [(true, 7u32), (false, 9)];
        assert_eq!(
            choose_slot(slots.len(), |index| slots[index], 7),
            SlotChoice::AlreadyActive
        );
    }

    #[test]
    fn no_free_slot_is_reported() {
        let slots = [(true, 7u32), (true, 9)];
        // A GPU that is not live cannot take an already live slot, and no
        // slot is free for it either.
        assert_eq!(
            choose_slot(slots.len(), |index| slots[index], 11),
            SlotChoice::NoSlot
        );
    }

    #[test]
    fn a_slot_in_use_for_another_gpu_is_skipped() {
        let slots = [(true, 3u32), (false, 9), (false, 11)];
        assert_eq!(
            choose_slot(slots.len(), |index| slots[index], 7),
            SlotChoice::Activate(1)
        );
    }
}
