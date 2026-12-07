use super::*;
extern crate std;
use std::vec::Vec;

/// Antigravity's stuck CHID 8 after cuCtxDestroy (coordinator brief §6).
const STUCK_CCSR: u32 = 0x1100_0000;
const STUCK_PBDMA1: u32 = 0x0008_2008;
/// Stock GM107 idle PBDMA 0 (stock trace, 17 reads).
const STOCK_IDLE: u32 = 0x1002_1002;

fn scan(resident: bool, pbdma: [u32; PBDMAS], channels: &[(u32, Option<u32>, u32, u32)]) -> bool {
    let list: Vec<_> = channels.to_vec();
    refuse_release(resident, &pbdma, &mut list.into_iter())
}

#[test]
fn idle_status_names_nothing_even_with_stale_ids() {
    assert_eq!(pbdma_ids(STOCK_IDLE), [None, None]);
    assert_eq!(pbdma_ids(0), [None, None]);
}

#[test]
fn stuck_chid8_decodes_as_channel_without_next() {
    assert_eq!(pbdma_ids(STUCK_PBDMA1), [Some(HostId::Channel(8)), None]);
}

#[test]
fn tsg_and_switch_next_ids_decode() {
    // status 5 (bit 15 set), current TSG 2, next TSG 3.
    let raw = 0x1000_0000 | 3 << 16 | 0xa000 | 0x1000 | 2;
    assert_eq!(pbdma_ids(raw), [Some(HostId::Tsg(2)), Some(HostId::Tsg(3))]);
}

#[test]
fn stuck_chid8_is_held() {
    let s = Snapshot {
        ccsr: STUCK_CCSR,
        pbdma_status: [0, STUCK_PBDMA1],
    };
    assert!(channel_held(&s, 8, None));
    // PBDMA alone is enough.
    let s = Snapshot {
        ccsr: 0,
        pbdma_status: [0, STUCK_PBDMA1],
    };
    assert!(channel_held(&s, 8, None));
    // CCSR alone is enough.
    let s = Snapshot {
        ccsr: STUCK_CCSR,
        pbdma_status: [STOCK_IDLE, 0],
    };
    assert!(channel_held(&s, 8, None));
}

#[test]
fn stock_teardown_values_are_clear() {
    for ccsr in [0, 1, 3, 0x801] {
        let s = Snapshot {
            ccsr,
            pbdma_status: [STOCK_IDLE, 0],
        };
        assert!(!channel_held(&s, 8, Some(2)));
    }
}

#[test]
fn other_channels_do_not_hold_this_one() {
    let s = Snapshot {
        ccsr: 0,
        pbdma_status: [0, STUCK_PBDMA1],
    };
    assert!(!channel_held(&s, 9, None));
}

#[test]
fn tsg_typed_pbdma_matches_by_group_only() {
    let busy_tsg2 = 0x2000 | 0x1000 | 2;
    let s = Snapshot {
        ccsr: 0,
        pbdma_status: [busy_tsg2, 0],
    };
    assert!(channel_held(&s, 8, Some(2)));
    assert!(!channel_held(&s, 2, None), "a TSG id is not a channel id");
    assert!(!channel_held(&s, 8, Some(3)));
}

#[test]
fn dead_reads_count_as_held() {
    assert!(channel_held(
        &Snapshot {
            ccsr: DEAD,
            pbdma_status: [0, 0]
        },
        0,
        None
    ));
    assert!(channel_held(
        &Snapshot {
            ccsr: 0,
            pbdma_status: [0, DEAD]
        },
        0,
        None
    ));
}

#[test]
fn release_refused_for_antigravity_orphan() {
    // CHID 8 unbound (instance 0) but CCSR busy and PBDMA 1 holds it.
    assert!(scan(
        false,
        [STOCK_IDLE, STUCK_PBDMA1],
        &[(8, None, 0, STUCK_CCSR)]
    ));
    // Even if CCSR looked idle, an unowned PBDMA id refuses.
    assert!(scan(false, [STOCK_IDLE, STUCK_PBDMA1], &[(8, None, 0, 0)]));
    // And with no tracked channels at all.
    assert!(scan(false, [0, STUCK_PBDMA1], &[]));
}

#[test]
fn release_allowed_after_clean_teardown() {
    assert!(!scan(
        false,
        [STOCK_IDLE, 0],
        &[(8, None, 0, 0), (2, Some(2), 0, 0)]
    ));
    assert!(!scan(false, [0, 0], &[]));
}

#[test]
fn live_bound_channels_of_other_clients_do_not_block_release() {
    let bound = 0x8000_0000 | 0x1fb393;
    // Channel 9 is bound, running on PBDMA 1, CCSR busy: someone else's live work.
    let busy9 = 0x4000 | 9; // status 2, channel 9
    assert!(!scan(false, [0, busy9], &[(9, None, bound, 0x1500_0001)]));
    // A TSG-typed PBDMA entry owned by a bound member.
    let busy_tsg2 = 0x2000 | 0x1000 | 2;
    assert!(!scan(
        false,
        [busy_tsg2, 0],
        &[(3, Some(2), bound, 0x1500_0001)]
    ));
    // The same TSG with no bound member is an orphan.
    assert!(scan(false, [busy_tsg2, 0], &[(3, Some(2), 0, 0)]));
}

#[test]
fn resident_or_dead_always_refuses() {
    assert!(scan(true, [0, 0], &[]));
    assert!(scan(false, [DEAD, 0], &[]));
    assert!(scan(false, [0, 0], &[(8, None, DEAD, 0)]));
    assert!(scan(false, [0, 0], &[(8, None, 0, DEAD)]));
}

#[test]
fn ccsr_bind_bit() {
    assert!(ccsr_bound(0x8000_0000));
    assert!(!ccsr_bound(0));
    assert!(!ccsr_bound(DEAD));
}
