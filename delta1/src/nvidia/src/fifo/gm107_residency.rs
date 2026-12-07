//! GM107 channel residency: whether the host still holds a channel after its
//! preempt, read from the CCSR status word and the PBDMA status registers.
//! Pure functions over raw register values; the kernel engine does the reads.
//!
//! Evidence (coordinator `Claude.md` §19):
//! - PBDMA status `0x3080 + 4 i`: ID 11:0, ID_TYPE 12 (1 = TSG), CHAN_STATUS 15:13,
//!   NEXT_ID 27:16, NEXT_TYPE 28. Busy test and next-id rule are the REA predicate
//!   `mmu::gv100_channel::pbdma_references_tsg` (`_nv028339rm`). Stock GM107 reads
//!   `0x3080 = 0x10021002` while idle: status 0 with stale ids, so ids are only
//!   trusted when CHAN_STATUS is non-zero.
//! - CCSR channel `0x800004 + 8 ch`: STATUS 27:24 and BUSY 28 (public dev_fifo
//!   layout; not REA-confirmed). Stock reads 0, 1 or 3 there for idle channels and
//!   Antigravity's stuck CHID 8 read `0x11000000`.
//! - CCSR instance `0x800000 + 8 ch`: BIND bit 31 (`legacy_hal` `ccsr_bind_mmio`).
//! - Stock GM107 preempts only through `0x2634` (bare chid, or `0x01000000 | tsg`)
//!   and polls bit 20; it never touches `0x2638`.

/// `NV_PFIFO_PREEMPT`.
pub const PREEMPT: u32 = 0x2634;
/// Pending bit of `NV_PFIFO_PREEMPT`.
pub const PREEMPT_PENDING: u32 = 1 << 20;
/// `0x01000000 | tsg`: the TSG form of a preempt request.
pub const PREEMPT_TYPE_TSG: u32 = 1 << 24;
/// `NV_PFIFO_PBDMA_STATUS(i)` = `0x3080 + 4 i`.
pub const PBDMA_STATUS: u32 = 0x3080;
/// The PBDMA channel register (`0x40120 + 0x2000 i`); read for notes only.
pub const PBDMA_CHANNEL: u32 = 0x4_0120;
pub const PBDMA_STRIDE: u32 = 0x2000;
/// GM107 host PBDMAs (the brief's `0x3080/0x3084`, `0x40120/0x42120`).
pub const PBDMAS: usize = 2;
pub const CCSR_INSTANCE: u32 = 0x80_0000;
pub const CCSR_CHANNEL: u32 = 0x80_0004;
pub const CCSR_STRIDE: u32 = 8;
const CCSR_BIND: u32 = 1 << 31;
/// A read of a device that has left the bus.
pub const DEAD: u32 = u32::MAX;

/// What a PBDMA status word names: a channel id or a TSG id.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HostId {
    Channel(u32),
    Tsg(u32),
}

/// The ids a busy PBDMA status word refers to (current, and next while a switch is
/// in progress); none when the PBDMA is idle. `DEAD` is not decoded here.
pub fn pbdma_ids(raw: u32) -> [Option<HostId>; 2] {
    if raw & 0xe000 == 0 {
        return [None, None];
    }
    let id = |value: u32, tsg: bool| {
        if tsg {
            HostId::Tsg(value & 0xfff)
        } else {
            HostId::Channel(value & 0xfff)
        }
    };
    let current = Some(id(raw, raw & 0x1000 != 0));
    let next = (raw & 0x8000 != 0).then(|| id(raw >> 16, raw & 0x1000_0000 != 0));
    [current, next]
}

/// CCSR channel word: STATUS or BUSY set.
pub fn ccsr_busy(raw: u32) -> bool {
    raw == DEAD || (raw >> 24) & 0x1f != 0
}

/// CCSR instance word: the channel is bound.
pub fn ccsr_bound(raw: u32) -> bool {
    raw != DEAD && raw & CCSR_BIND != 0
}

/// The registers read for one channel.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Snapshot {
    pub ccsr: u32,
    pub pbdma_status: [u32; PBDMAS],
}

/// Does the host still hold `channel` (member of `tsg`, if any)? A dead read counts
/// as held.
pub fn channel_held(s: &Snapshot, channel: u32, tsg: Option<u32>) -> bool {
    if ccsr_busy(s.ccsr) {
        return true;
    }
    s.pbdma_status.iter().any(|&raw| {
        raw == DEAD
            || pbdma_ids(raw).iter().flatten().any(|id| match *id {
                HostId::Channel(c) => c == channel,
                HostId::Tsg(t) => tsg == Some(t),
            })
    })
}

/// Release decision for a detached UVM root, from a die-wide scan.
///
/// `channels` yields `(chid, tsg, ccsr_instance, ccsr_channel)` for every channel the
/// engine ever bound. A channel is an orphan when it is no longer bound but the host
/// still reports it busy; a PBDMA id is an orphan when no bound channel owns it.
/// `resident_held` is true when a channel kept back by `unbind` is still held.
/// Returns true when release must be refused.
pub fn refuse_release(
    resident_held: bool,
    pbdma_status: &[u32; PBDMAS],
    channels: &mut dyn Iterator<Item = (u32, Option<u32>, u32, u32)>,
) -> bool {
    if resident_held || pbdma_status.contains(&DEAD) {
        return true;
    }
    let mut wanted = [None; PBDMAS * 2];
    for (slot, id) in wanted
        .iter_mut()
        .zip(pbdma_status.iter().flat_map(|&r| pbdma_ids(r)))
    {
        *slot = id;
    }
    let mut owned = [false; PBDMAS * 2];
    for (chid, tsg, instance, channel) in channels {
        if instance == DEAD || channel == DEAD {
            return true;
        }
        let bound = ccsr_bound(instance);
        if !bound && ccsr_busy(channel) {
            return true;
        }
        if bound {
            for (i, id) in wanted.iter().enumerate() {
                match *id {
                    Some(HostId::Channel(c)) if c == chid => owned[i] = true,
                    Some(HostId::Tsg(t)) if tsg == Some(t) => owned[i] = true,
                    _ => {}
                }
            }
        }
    }
    wanted
        .iter()
        .zip(owned)
        .any(|(id, owned)| id.is_some() && !owned)
}

#[cfg(test)]
#[path = "gm107_residency_tests.rs"]
mod tests;
