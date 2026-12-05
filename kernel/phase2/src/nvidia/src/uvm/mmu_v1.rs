//! Exact Maxwell (GM10x/GM20x) 2-level 40-bit MMU V1 page-table entry encoders and geometry,
//! matching NVIDIA 580.178.04 `nvidia-uvm/uvm_maxwell_mmu.c` and `hwref/maxwell/gm107/dev_mmu.h`
//! bit-for-bit.
//!
//! Layout (`uvm_maxwell_mmu.c:25-35`):
//! - 64 KiB big page: Depth 0 = PDE (`39:26`, 14 bits), Depth 1 = PTE Big (`25:16`, 10 bits) / PTE 4K (`25:12`, 14 bits)
//! - 128 KiB big page: Depth 0 = PDE (`39:27`, 13 bits), Depth 1 = PTE Big (`26:17`, 10 bits) / PTE 4K (`26:12`, 15 bits)

use super::va_space::Protection;

pub const PAGE_4K: u64 = 1 << 12;
pub const PAGE_64K: u64 = 1 << 16;
pub const PAGE_128K: u64 = 1 << 17;
pub const NUM_VA_BITS: u32 = 40;
/// `NV_MMU_PTE_ADDRESS_VID_PEER` is a 3-bit field (bits `31:29`): peer IDs `0..=7`.
pub const MAX_PEER_ID: u8 = 7;
/// `NV_MMU_PTE_ADDRESS_VID` is 25 bits at shift 12: 128 GiB reach per peer/vid aperture.
pub const PEER_ADDR_LIMIT: u64 = 1u64 << 37;
/// `NV_MMU_PTE_ADDRESS_SYS` is 28 bits at shift 12: 1 TiB reach for system/BAR1 peer window.
pub const SYS_ADDR_LIMIT: u64 = 1u64 << 40;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Aperture {
    Video,
    Peer(u8),
    SystemCoherent,
}

/// Outcome of a 4 KiB-only CAS-guarded PTE replace/restore operation (`P3-AC3`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PteCasResult {
    Restored,
    NotActive,
    PteChanged { observed: u64 },
    BigPageRejected,
    Unmapped,
    WriteFailed,
}

/// `NV_MMU_PDE_*` (64-bit packed dual PDE: low u32 = BIG, high u32 = SMALL).
pub const PDE_APERTURE_BIG_MASK: u64 = 0x3;
pub const PDE_APERTURE_BIG_VIDEO: u64 = 1;
pub const PDE_APERTURE_BIG_SYS_COHERENT: u64 = 2;
pub const PDE_APERTURE_SMALL_MASK: u64 = 0x3 << 32;
pub const PDE_APERTURE_SMALL_VIDEO: u64 = 1 << 32;
pub const PDE_APERTURE_SMALL_SYS_COHERENT: u64 = 2 << 32;
pub const PDE_VOL_SMALL_TRUE: u64 = 1 << 34;
pub const PDE_VOL_BIG_TRUE: u64 = 1 << 35;

/// `NV_MMU_PTE_*` (64-bit Maxwell MMU V1 PTE).
pub const PTE_VALID_TRUE: u64 = 1 << 0;
pub const PTE_PRIVILEGE_TRUE: u64 = 1 << 1;
pub const PTE_READ_ONLY_TRUE: u64 = 1 << 2;
pub const PTE_VOL_TRUE: u64 = 1 << 32;
pub const PTE_APERTURE_MASK: u64 = 0x3 << 33;
pub const PTE_APERTURE_VIDEO: u64 = 0 << 33;
pub const PTE_APERTURE_PEER: u64 = 1 << 33;
pub const PTE_APERTURE_SYS_COHERENT: u64 = 2 << 33;
pub const PTE_KIND_SHIFT: u32 = 36;
pub const PTE_WRITE_DISABLE_TRUE: u64 = 1 << 63;

pub const PTE_KIND_PITCH: u64 = 0x00;
pub const PTE_KIND_SMSKED_MESSAGE: u64 = 0xca;

/// Returns `true` when the packed dual PDE has an active 64 KiB / 128 KiB big-page child table.
#[inline]
pub const fn pde_has_big_page_table(pde: u64) -> bool {
    (pde & PDE_APERTURE_BIG_MASK) != 0
}

/// Returns `true` when the packed dual PDE has an active 4 KiB small-page child table.
#[inline]
pub const fn pde_has_small_page_table(pde: u64) -> bool {
    (pde & PDE_APERTURE_SMALL_MASK) != 0
}

/// Exact `index_bits_maxwell_64` / `index_bits_maxwell_128`.
#[inline]
pub const fn index_bits(depth: u32, page_size: u64, big_128k: bool) -> u32 {
    match (depth, big_128k) {
        (0, false) => 14,
        (0, true) => 13,
        (1, false) => {
            if page_size == PAGE_4K {
                14
            } else {
                10
            }
        }
        (1, true) => {
            if page_size == PAGE_4K {
                15
            } else {
                10
            }
        }
        _ => 0,
    }
}

/// Exact `make_pde_maxwell` (`uvm_maxwell_mmu.c:64-124`).
#[inline]
pub const fn make_pde(big: Option<(u64, bool)>, small: Option<(u64, bool)>) -> u64 {
    let mut pde = 0u64; // SIZE_FULL = 0
    if let Some((phys, is_video)) = big {
        let shifted = phys >> 12;
        pde |= PDE_VOL_BIG_TRUE;
        if is_video {
            pde |= PDE_APERTURE_BIG_VIDEO | ((shifted & 0x01ff_ffff) << 4);
        } else {
            pde |= PDE_APERTURE_BIG_SYS_COHERENT | ((shifted & 0x0fff_ffff) << 4);
        }
    }
    if let Some((phys, is_video)) = small {
        let shifted = phys >> 12;
        pde |= PDE_VOL_SMALL_TRUE;
        if is_video {
            pde |= PDE_APERTURE_SMALL_VIDEO | ((shifted & 0x01ff_ffff) << 36);
        } else {
            pde |= PDE_APERTURE_SMALL_SYS_COHERENT | ((shifted & 0x0fff_ffff) << 36);
        }
    }
    pde
}

/// Exact `make_pte_maxwell` (`uvm_maxwell_mmu.c:213-287`).
#[inline]
pub const fn make_pte(aperture: Aperture, phys: u64, prot: Protection, cached: bool) -> u64 {
    let mut pte = PTE_VALID_TRUE;
    if matches!(prot, Protection::ReadOnly) {
        pte |= PTE_READ_ONLY_TRUE | PTE_WRITE_DISABLE_TRUE;
    }
    let shifted = phys >> 12;
    match aperture {
        Aperture::SystemCoherent => {
            pte |= ((shifted & 0x0fff_ffff) << 4) | PTE_APERTURE_SYS_COHERENT;
        }
        Aperture::Video => {
            pte |= ((shifted & 0x01ff_ffff) << 4) | PTE_APERTURE_VIDEO;
        }
        Aperture::Peer(id) => {
            pte |= ((shifted & 0x01ff_ffff) << 4) | (((id as u64) & 0x7) << 29) | PTE_APERTURE_PEER;
        }
    }
    if !cached {
        pte |= PTE_VOL_TRUE;
    }
    pte | (PTE_KIND_PITCH << 36)
}

/// Channel context pages are writable by firmware and privileged on GM107.
/// Reject physical addresses that would be truncated by the video PTE field.
pub const fn channel_context_pte(phys: u64) -> Option<u64> {
    if phys & (PAGE_4K - 1) != 0 || phys >= PEER_ADDR_LIMIT {
        return None;
    }
    Some(make_pte(Aperture::Video, phys, Protection::ReadWriteAtomic, true) | PTE_PRIVILEGE_TRUE)
}

/// Checked Maxwell MMU v1 4 KiB peer-aperture PTE builder (`NV_MMU_PTE_APERTURE_PEER_MEMORY`).
/// Enforces `peer_id <= 7`, 4 KiB alignment, 37-bit (`< 128 GiB`) peer offset, and 8-bit `kind`.
pub const fn make_peer_pte_4k_checked(
    peer_id: u8,
    phys: u64,
    prot: Protection,
    cached: bool,
    kind: u64,
) -> Option<u64> {
    if peer_id > MAX_PEER_ID
        || (phys & (PAGE_4K - 1)) != 0
        || phys >= PEER_ADDR_LIMIT
        || kind > 0xff
    {
        return None;
    }
    Some(make_pte(Aperture::Peer(peer_id), phys, prot, cached) | (kind << PTE_KIND_SHIFT))
}

/// Checked Maxwell MMU v1 4 KiB `SystemCoherent` peer-window / PEX multicast PTE builder.
/// Enforces 4 KiB alignment, 40-bit (`< 1 TiB`) PCIe bus address reach, and 8-bit `kind`.
pub const fn make_peer_window_pte_4k_checked(
    bus_addr: u64,
    prot: Protection,
    cached: bool,
    kind: u64,
) -> Option<u64> {
    if (bus_addr & (PAGE_4K - 1)) != 0 || bus_addr >= SYS_ADDR_LIMIT || kind > 0xff {
        return None;
    }
    Some(make_pte(Aperture::SystemCoherent, bus_addr, prot, cached) | (kind << PTE_KIND_SHIFT))
}

/// Exact `make_sked_reflected_pte_maxwell` (`uvm_maxwell_mmu.c:289-297`).
#[inline]
pub const fn make_sked_reflected_pte() -> u64 {
    PTE_VALID_TRUE | (PTE_KIND_SMSKED_MESSAGE << 36)
}

/// Exact `unmapped_pte_maxwell` (`uvm_maxwell_mmu.c:198-211`).
#[inline]
pub const fn unmapped_pte(page_size: u64) -> u64 {
    if page_size == PAGE_4K {
        0
    } else {
        PTE_PRIVILEGE_TRUE
    }
}

/// Exact `poisoned_pte_maxwell` (`uvm_maxwell_mmu.c:299-315`).
#[inline]
pub const fn poisoned_pte() -> u64 {
    const POISON_ADDR: u64 = 0x1bad000000;
    make_pte(Aperture::Video, POISON_ADDR, Protection::ReadOnly, false) | PTE_PRIVILEGE_TRUE
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_maxwell_mmu_v1_encodings() {
        assert_eq!(make_sked_reflected_pte(), 0x0000_0ca0_0000_0001);
        assert_eq!(unmapped_pte(PAGE_4K), 0);
        assert_eq!(unmapped_pte(PAGE_64K), 0x2);
        assert_eq!(poisoned_pte(), 0x8000_0001_1bad_0007);

        let sys = make_pte(
            Aperture::SystemCoherent,
            0x1_2345_6000,
            Protection::ReadWriteAtomic,
            false,
        );
        assert_eq!(sys, 0x0000_0005_0123_4561);

        let vid_ro = make_pte(Aperture::Video, 0x0_7fdf_0000, Protection::ReadOnly, true);
        assert_eq!(vid_ro, 0x8000_0000_007f_df05);

        let peer = make_pte(
            Aperture::Peer(3),
            0x0_8000_1000,
            Protection::ReadWrite,
            true,
        );
        assert_eq!(peer, 0x0000_0002_6080_0011);

        let pde = make_pde(Some((0x0_7ffe_0000, true)), Some((0x1_0000_1000, false)));
        assert_eq!(pde, 0x0100_001e_007f_fe01);
        assert!(pde_has_big_page_table(pde));
        assert!(pde_has_small_page_table(pde));

        let small_only = make_pde(None, Some((0x1_0000_1000, false)));
        assert!(!pde_has_big_page_table(small_only));
        assert!(pde_has_small_page_table(small_only));
    }

    #[test]
    fn checked_peer_and_peer_window_bounds_enforce_maxwell_limits() {
        // Peer aperture: peer_id 0..=7 and < 128 GiB (37-bit), 4 KiB aligned.
        assert_eq!(
            make_peer_pte_4k_checked(
                3,
                0x0_8000_1000,
                Protection::ReadWrite,
                true,
                PTE_KIND_PITCH
            ),
            Some(0x0000_0002_6080_0011)
        );
        assert_eq!(
            make_peer_pte_4k_checked(
                7,
                PEER_ADDR_LIMIT - PAGE_4K,
                Protection::ReadWrite,
                false,
                0
            ),
            Some(make_pte(
                Aperture::Peer(7),
                PEER_ADDR_LIMIT - PAGE_4K,
                Protection::ReadWrite,
                false
            ))
        );
        // Out-of-range peer ID (> 7), >= 128 GiB offset, unaligned offset, bad kind -> None.
        assert_eq!(
            make_peer_pte_4k_checked(8, 0x1000, Protection::ReadWrite, false, 0),
            None
        );
        assert_eq!(
            make_peer_pte_4k_checked(0, PEER_ADDR_LIMIT, Protection::ReadWrite, false, 0),
            None
        );
        assert_eq!(
            make_peer_pte_4k_checked(0, 0x1001, Protection::ReadWrite, false, 0),
            None
        );
        assert_eq!(
            make_peer_pte_4k_checked(0, 0x1000, Protection::ReadWrite, false, 0x100),
            None
        );

        // PeerWindow (SystemCoherent): < 1 TiB (40-bit), 4 KiB aligned.
        assert!(make_peer_window_pte_4k_checked(
            SYS_ADDR_LIMIT - PAGE_4K,
            Protection::ReadWrite,
            false,
            PTE_KIND_PITCH,
        )
        .is_some());
        // Reject >= 1 TiB (e.g. 3.75 TiB unmapped BAR1 0x3bff_0000_0000).
        assert_eq!(
            make_peer_window_pte_4k_checked(SYS_ADDR_LIMIT, Protection::ReadWrite, false, 0),
            None
        );
        assert_eq!(
            make_peer_window_pte_4k_checked(0x3bff_0000_0000, Protection::ReadWrite, false, 0),
            None
        );
        assert_eq!(
            make_peer_window_pte_4k_checked(0x1234, Protection::ReadWrite, false, 0),
            None
        );
    }
}

#[cfg(test)]
mod channel_context_tests {
    use super::*;

    #[test]
    fn gm107_channel_context_pages_match_the_stock_privileged_mapping() {
        assert_eq!(channel_context_pte(0x1_ff05_5000), Some(0x1ff0553));
        assert_eq!(channel_context_pte(0x1_ff05_5001), None);
        assert_eq!(channel_context_pte(1 << 37), None);
    }
}
