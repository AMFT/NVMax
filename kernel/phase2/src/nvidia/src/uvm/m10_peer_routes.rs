//! Phase 3 Tesla M10 (`GM107` MMU v1 + PEX8747) P2P BAR1 / Multicast 4 KiB PTE route
//! lifecycle engine, crash-journal CAS recovery, fd-bound route lease, remote CPU
//! mailbox fast-fail acknowledgments, and Phase 2 PCIe AER/wedge fence coupling.
//!
//! Grounded in `m10dis` (`580.178.04-qwen38-pte-{lifecycle-cleanup,reap-dead,
//! rtx-peer-multiroute,rtx-peer-pte-capacity}.patch`, `resident_cpu_mailbox_abi.cuh`,
//! `qwen38_route_journal.h`, `test_qwen38_daemon_peer_recovery.py`) and GM107 MMU v1
//! hardware limits (`mmu_v1.rs`).
//!
//! Designed with caller-owned slice views (`PeerRouteTableView`) and small `Copy`
//! descriptors (`<= 64` bytes) so `#![no_std]` kernel builds emit zero large
//! struct moves, zero GOT relocations, and conservative `< 1024 B` stack frames.

use super::mmu_v1::{self, PteCasResult};
use super::va_space::Protection;

/// Capacity of the global 4 KiB PTE remap route table (`m10dis`: 512 slots;
/// covers 141-slot mode 1 and 360-slot mode 10 `N=4`).
pub const MAX_PTE_ROUTE_RECORDS: usize = 512;

/// Capacity of the BAR1 owner retention table (`m10dis`: 64 slots; covers 54-slot
/// mode 10 `N=4`).
pub const MAX_BAR1_OWNER_RECORDS: usize = 64;

/// `Q38CpuMailboxSlot` ABI constants (`resident_cpu_mailbox_abi.cuh`).
pub const Q38_CPU_MAILBOX_WORKERS: usize = 24;
pub const Q38_CPU_MAILBOX_HIDDEN: usize = 2560;
pub const Q38_CPU_MAILBOX_SLOT_STRIDE: usize = 16384;
pub const Q38_CPU_MAILBOX_SLOT_BYTES: usize = 16 + Q38_CPU_MAILBOX_HIDDEN * 4 + 4;
pub const Q38_CPU_MAILBOX_FLAG_RTX_BAR1_RETURN: u32 = 1;

/// Pipelined batched MoE slot geometry (`resident_cpu_mailbox_abi.cuh`).
pub const Q38_BATCH_MAX_ROWS: u32 = 64;
pub const Q38_BATCH_PIPE_SLOTS: u32 = 2;
pub const Q38_BATCH_PIPE_ROWS: u32 = Q38_BATCH_MAX_ROWS / Q38_BATCH_PIPE_SLOTS;

/// Sticky coordinator error codes (`m10dis` worker/reducer/fence contract).
pub const STICKY_ERR_WORKER_FAST_FAIL: u32 = 4;
pub const STICKY_ERR_REDUCER_MISMATCH_MODE8_9: u32 = 11;
pub const STICKY_ERR_REDUCER_MISMATCH_MODE10: u32 = 12;
pub const STICKY_ERR_DIE_FENCED: u32 = 13;

/// Observed lifecycle state of an RM/UVM VA space (`P3-AC1`, `P3-AC2`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum VaSpaceState {
    Init = 0,
    Live = 1,
    Dead = 2,
}

/// Target backing class of a 4 KiB peer route (`mmu_v1` checked builders).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RouteTarget {
    /// `NV_MMU_PTE_APERTURE_PEER_MEMORY`: 3-bit `peer_id` (`0..=7`), `< 128 GiB`.
    PeerVram { peer_id: u8, phys_offset: u64 },
    /// `NV_MMU_PTE_APERTURE_SYS_COHERENT`: `< 1 TiB` BAR1 peer window or PEX8747 multicast.
    PeerWindow { bus_addr: u64 },
}

/// Single 4 KiB PTE route record (`72` bytes exact, `Copy`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PteRouteSlot {
    pub record_id: u64,
    pub session_id: u64,
    pub owner_va_space_id: u64,
    pub va: u64,
    pub original_pte: u64,
    pub temporary_pte: u64,
    pub destination_phys: u64,
    pub owner_gpu_id: u32,
    pub target_gpu_id: u32,
    pub in_use: bool,
    pub is_peer_window: bool,
    pub peer_id: u8,
    pub reserved: [u8; 5],
}

impl PteRouteSlot {
    pub const EMPTY: Self = Self {
        record_id: 0,
        session_id: 0,
        owner_va_space_id: 0,
        va: 0,
        original_pte: 0,
        temporary_pte: 0,
        destination_phys: 0,
        owner_gpu_id: 0,
        target_gpu_id: 0,
        in_use: false,
        is_peer_window: false,
        peer_id: 0,
        reserved: [0; 5],
    };
}

/// Retained BAR1 aperture owner record (`40` bytes, `Copy`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Bar1OwnerSlot {
    pub owner_id: u64,
    pub session_id: u64,
    pub owner_va_space_id: u64,
    pub bar1_offset: u64,
    pub target_gpu_id: u32,
    pub ref_count: u16,
    pub in_use: bool,
    pub reserved: u8,
}

impl Bar1OwnerSlot {
    pub const EMPTY: Self = Self {
        owner_id: 0,
        session_id: 0,
        owner_va_space_id: 0,
        bar1_offset: 0,
        target_gpu_id: 0,
        ref_count: 0,
        in_use: false,
        reserved: 0,
    };
}

/// Registration request for a 4 KiB guarded PTE remap.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RouteInstallSpec {
    pub session_id: u64,
    pub owner_gpu_id: u32,
    pub owner_va_space_id: u64,
    pub target_gpu_id: u32,
    pub va: u64,
    pub original_pte: u64,
    pub target: RouteTarget,
    pub prot: Protection,
    pub kind: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RouteError {
    InvalidTargetBounds,
    UnalignedVa,
    VaOutOfRange,
    BigPageRejected,
    PteMismatch { observed: u64 },
    LeafWriteFailed,
    RouteTableFull,
    Bar1OwnerTableFull,
    VaSpaceNotDead,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ReclaimSummary {
    pub pte_slots_reclaimed: u32,
    pub bar1_owners_reclaimed: u32,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RouteListSummary {
    pub checked: u32,
    pub active: u32,
    pub va_space_live: u32,
    pub va_space_dead: u32,
}

/// Daemon / kernel peer-client registration state (`test_qwen38_daemon_peer_recovery.py`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PeerClientState {
    None,
    Registered,
    RecoveryFailed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LastPeerOutcome {
    None,
    Recovered,
    Unregistered,
}

/// Error codes matching `m10dis` daemon control protocol (`P3-AC3`, `P3-AC4`, `P3-AC8`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ControlError {
    PeerClientAlreadyRegistered,
    PeerClientNotRegistered,
    PeerClientRegistered,
    PeerClientNotClosed,
    PeerClientStillRunning,
    ClientsNotQuiesced,
    WorkersNotParked,
    RouteRestoreFailed { pte_failed: u32 },
    FencedDieDmaStillDraining { gpu_id: u32 },
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RecoveryReport {
    pub restored: u32,
    pub already_original: u32,
    pub va_space_gone: u32,
    pub pte_changed_skipped: u32,
    pub mmio_skipped_fenced: u32,
    pub pte_failed: u32,
    pub bar1_owners_released: u32,
}

/// Per-die Phase 2 PCIe AER / single-die wedge fence snapshot (`P3-AC8`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DieFenceSnapshot {
    pub gpu_id: u32,
    pub die_fenced: bool,
    pub bme_cleared: bool,
    pub trpnd_drained: bool,
}

/// Fd/session-bound peer client lease (`P3-AC3`, `P3-AC4`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PeerClientTracker {
    pub state: PeerClientState,
    pub last_outcome: LastPeerOutcome,
    pub active_session_id: u64,
    pub client_pid: u32,
    pub journal_closed: bool,
    pub workers_parked: bool,
    pub cpu_mailbox_loaded: bool,
    pub requester_dma_mapped: bool,
    /// Saved per-worker row-gather bounds (`ple_reserved[1..2]`, `INTERFACE.md:139`).
    pub saved_ple_reserved: [u32; 2],
    pub live_ple_reserved: [u32; 2],
}

impl PeerClientTracker {
    pub const fn new(saved_ple_reserved: [u32; 2]) -> Self {
        Self {
            state: PeerClientState::None,
            last_outcome: LastPeerOutcome::None,
            active_session_id: 0,
            client_pid: 0,
            journal_closed: false,
            workers_parked: false,
            cpu_mailbox_loaded: false,
            requester_dma_mapped: false,
            saved_ple_reserved,
            live_ple_reserved: saved_ple_reserved,
        }
    }

    pub fn register_client(
        &mut self,
        session_id: u64,
        pid: u32,
        mutated_ple_reserved: [u32; 2],
    ) -> Result<(), ControlError> {
        if self.state != PeerClientState::None {
            return Err(ControlError::PeerClientAlreadyRegistered);
        }
        self.state = PeerClientState::Registered;
        self.active_session_id = session_id;
        self.client_pid = pid;
        self.journal_closed = false;
        self.workers_parked = false;
        self.cpu_mailbox_loaded = true;
        self.requester_dma_mapped = true;
        self.live_ple_reserved = mutated_ple_reserved;
        Ok(())
    }

    pub fn mark_journal_closed(&mut self, session_id: u64) -> Result<(), ControlError> {
        if self.state == PeerClientState::None || self.active_session_id != session_id {
            return Err(ControlError::PeerClientNotRegistered);
        }
        self.journal_closed = true;
        Ok(())
    }

    pub fn unregister_client(&mut self, session_id: u64) -> Result<(), ControlError> {
        if self.state == PeerClientState::None || self.active_session_id != session_id {
            return Err(ControlError::PeerClientNotRegistered);
        }
        if !self.journal_closed {
            return Err(ControlError::PeerClientNotClosed);
        }
        self.state = PeerClientState::None;
        self.last_outcome = LastPeerOutcome::Unregistered;
        self.active_session_id = 0;
        self.client_pid = 0;
        self.cpu_mailbox_loaded = false;
        self.requester_dma_mapped = false;
        self.live_ple_reserved = self.saved_ple_reserved;
        Ok(())
    }

    /// Daemon `STOP` guard (`test_qwen38_daemon_peer_recovery.py:54,70,90`):
    /// refuses `STOP` while a peer client is `Registered` or `RecoveryFailed`.
    pub fn check_stop_allowed(&self) -> Result<(), ControlError> {
        if self.state != PeerClientState::None {
            return Err(ControlError::PeerClientRegistered);
        }
        Ok(())
    }
}

/// Zero-copy `#![no_std]` view over caller-provided PTE route and BAR1 owner slices.
pub struct PeerRouteTableView<'a> {
    pub routes: &'a mut [PteRouteSlot],
    pub bar1_owners: &'a mut [Bar1OwnerSlot],
    pub next_record_id: u64,
    pub next_owner_id: u64,
}

impl<'a> PeerRouteTableView<'a> {
    pub fn new(routes: &'a mut [PteRouteSlot], bar1_owners: &'a mut [Bar1OwnerSlot]) -> Self {
        for slot in routes.iter_mut() {
            *slot = PteRouteSlot::EMPTY;
        }
        for owner in bar1_owners.iter_mut() {
            *owner = Bar1OwnerSlot::EMPTY;
        }
        Self {
            routes,
            bar1_owners,
            next_record_id: 1,
            next_owner_id: 1,
        }
    }

    pub fn active_route_count(&self) -> usize {
        self.routes.iter().filter(|r| r.in_use).count()
    }

    pub fn active_bar1_owner_count(&self) -> usize {
        self.bar1_owners.iter().filter(|o| o.in_use).count()
    }

    /// Retains or increments a BAR1 owner slot for `(session_id, owner_va_space_id, target_gpu_id, bar1_offset)`.
    pub fn retain_bar1_owner(
        &mut self,
        session_id: u64,
        owner_va_space_id: u64,
        target_gpu_id: u32,
        bar1_offset: u64,
    ) -> Result<u64, RouteError> {
        for slot in self.bar1_owners.iter_mut() {
            if slot.in_use
                && slot.session_id == session_id
                && slot.owner_va_space_id == owner_va_space_id
                && slot.target_gpu_id == target_gpu_id
                && slot.bar1_offset == bar1_offset
            {
                slot.ref_count = slot.ref_count.saturating_add(1);
                return Ok(slot.owner_id);
            }
        }
        for slot in self.bar1_owners.iter_mut() {
            if !slot.in_use {
                let id = self.next_owner_id;
                self.next_owner_id = self.next_owner_id.wrapping_add(1);
                *slot = Bar1OwnerSlot {
                    owner_id: id,
                    session_id,
                    owner_va_space_id,
                    bar1_offset,
                    target_gpu_id,
                    ref_count: 1,
                    in_use: true,
                    reserved: 0,
                };
                return Ok(id);
            }
        }
        Err(RouteError::Bar1OwnerTableFull)
    }

    /// Encodes and installs a checked Maxwell MMU v1 4 KiB peer route (`PeerVram` or `< 1 TiB`
    /// `PeerWindow`) via CAS leaf callback `cas_install_4k(owner_gpu_id, owner_va_space_id, va, expected, new_pte)`.
    pub fn install_route_4k<F>(
        &mut self,
        spec: &RouteInstallSpec,
        mut cas_install_4k: F,
    ) -> Result<u64, RouteError>
    where
        F: FnMut(u32, u64, u64, u64, u64) -> PteCasResult,
    {
        if (spec.va & (mmu_v1::PAGE_4K - 1)) != 0 {
            return Err(RouteError::UnalignedVa);
        }
        if spec.va >= mmu_v1::SYS_ADDR_LIMIT {
            return Err(RouteError::VaOutOfRange);
        }
        let prot = match spec.prot {
            Protection::ReadWriteAtomic => Protection::ReadWrite,
            other => other,
        };
        let (temporary_pte, dest_phys, is_window, peer_id) = match spec.target {
            RouteTarget::PeerVram {
                peer_id,
                phys_offset,
            } => {
                let Some(pte) =
                    mmu_v1::make_peer_pte_4k_checked(peer_id, phys_offset, prot, false, spec.kind)
                else {
                    return Err(RouteError::InvalidTargetBounds);
                };
                (pte, phys_offset, false, peer_id)
            }
            RouteTarget::PeerWindow { bus_addr } => {
                let Some(pte) =
                    mmu_v1::make_peer_window_pte_4k_checked(bus_addr, prot, false, spec.kind)
                else {
                    return Err(RouteError::InvalidTargetBounds);
                };
                (pte, bus_addr, true, 0)
            }
        };

        let Some(free_idx) = self.routes.iter().position(|s| !s.in_use) else {
            return Err(RouteError::RouteTableFull);
        };

        match cas_install_4k(
            spec.owner_gpu_id,
            spec.owner_va_space_id,
            spec.va,
            spec.original_pte,
            temporary_pte,
        ) {
            PteCasResult::Restored => {}
            PteCasResult::BigPageRejected => return Err(RouteError::BigPageRejected),
            PteCasResult::PteChanged { observed } => {
                return Err(RouteError::PteMismatch { observed });
            }
            PteCasResult::NotActive | PteCasResult::Unmapped | PteCasResult::WriteFailed => {
                return Err(RouteError::LeafWriteFailed);
            }
        }

        let id = self.next_record_id;
        self.next_record_id = self.next_record_id.wrapping_add(1);
        self.routes[free_idx] = PteRouteSlot {
            record_id: id,
            session_id: spec.session_id,
            owner_va_space_id: spec.owner_va_space_id,
            va: spec.va,
            original_pte: spec.original_pte,
            temporary_pte,
            destination_phys: dest_phys,
            owner_gpu_id: spec.owner_gpu_id,
            target_gpu_id: spec.target_gpu_id,
            in_use: true,
            is_peer_window: is_window,
            peer_id,
            reserved: [0; 5],
        };
        Ok(id)
    }

    /// `P3-AC1`: Post-retirement VA-space teardown hook.
    /// Runs strictly after page-table + RM VA-space retirement (`VaSpaceState::Dead`),
    /// rejecting `Init` and `Live`. Reclaims all owned PTE route records and BAR1 owners.
    pub fn on_va_space_dead(
        &mut self,
        va_space_id: u64,
        observed_state: VaSpaceState,
    ) -> Result<ReclaimSummary, RouteError> {
        if observed_state != VaSpaceState::Dead {
            return Err(RouteError::VaSpaceNotDead);
        }
        let mut summary = ReclaimSummary::default();
        for slot in self.routes.iter_mut() {
            if slot.in_use && slot.owner_va_space_id == va_space_id {
                *slot = PteRouteSlot::EMPTY;
                summary.pte_slots_reclaimed += 1;
            }
        }
        for owner in self.bar1_owners.iter_mut() {
            if owner.in_use && owner.owner_va_space_id == va_space_id {
                *owner = Bar1OwnerSlot::EMPTY;
                summary.bar1_owners_reclaimed += 1;
            }
        }
        Ok(summary)
    }

    /// `P3-AC2`: Untrusted-input `REAP_DEAD` sweep.
    /// Ignores all caller-supplied addresses/IDs and reclaims **only** records whose
    /// `va_space` state is `VaSpaceState::Dead` (never touching `Live` worker VA spaces
    /// even if a live leaf currently reads `0x0`).
    pub fn reap_dead<F>(
        &mut self,
        _untrusted_caller_va: u64,
        _untrusted_caller_record_id: u64,
        va_state_of: F,
    ) -> ReclaimSummary
    where
        F: Fn(u64) -> VaSpaceState,
    {
        let mut summary = ReclaimSummary::default();
        for slot in self.routes.iter_mut() {
            if slot.in_use && va_state_of(slot.owner_va_space_id) == VaSpaceState::Dead {
                *slot = PteRouteSlot::EMPTY;
                summary.pte_slots_reclaimed += 1;
            }
        }
        for owner in self.bar1_owners.iter_mut() {
            if owner.in_use && va_state_of(owner.owner_va_space_id) == VaSpaceState::Dead {
                *owner = Bar1OwnerSlot::EMPTY;
                summary.bar1_owners_reclaimed += 1;
            }
        }
        summary
    }

    /// `P3-AC4`: Diagnostic scan matching `LIST_ROUTE_RECORDS` (`test_qwen38_daemon_peer_recovery.py:87`).
    pub fn list_route_records<F>(&self, max_id: u64, va_state_of: F) -> RouteListSummary
    where
        F: Fn(u64) -> VaSpaceState,
    {
        let mut out = RouteListSummary::default();
        for slot in self.routes.iter() {
            if max_id != 0 && slot.in_use && slot.record_id > max_id {
                continue;
            }
            out.checked += 1;
            if slot.in_use {
                out.active += 1;
                match va_state_of(slot.owner_va_space_id) {
                    VaSpaceState::Live => out.va_space_live += 1,
                    VaSpaceState::Dead => out.va_space_dead += 1,
                    VaSpaceState::Init => {}
                }
            }
        }
        out
    }

    fn release_session_bar1_owners(&mut self, session_id: u64) -> u32 {
        let mut released = 0u32;
        for owner in self.bar1_owners.iter_mut() {
            if owner.in_use && owner.session_id == session_id {
                *owner = Bar1OwnerSlot::EMPTY;
                released += 1;
            }
        }
        released
    }

    /// Core newest-first CAS-guarded route replay shared by `recover_peer_client` (`P3-AC3`),
    /// `close_session_lease` (`P3-AC4`), and `P3-AC8` fence-coupled recovery.
    fn replay_session_routes_newest_first<F>(
        &mut self,
        session_id: u64,
        fences: &[DieFenceSnapshot],
        mut cas_restore_4k: F,
    ) -> Result<RecoveryReport, ControlError>
    where
        F: FnMut(u32, u64, u64, u64, u64) -> PteCasResult,
    {
        let mut report = RecoveryReport::default();

        // Collect next highest `record_id` iteratively in O(N^2) over <= 512 slots with
        // zero heap allocation and < 128 B stack footprint.
        loop {
            let mut best_idx: Option<usize> = None;
            let mut best_id: u64 = 0;
            for (idx, slot) in self.routes.iter().enumerate() {
                if slot.in_use
                    && slot.session_id == session_id
                    && (best_idx.is_none() || slot.record_id > best_id)
                {
                    best_idx = Some(idx);
                    best_id = slot.record_id;
                }
            }
            let Some(idx) = best_idx else {
                break;
            };
            let slot = self.routes[idx];

            // `P3-AC8`: Check if the GPU owning this MMU page table is itself PCIe-fenced.
            if let Some(fence) = fences
                .iter()
                .find(|f| f.gpu_id == slot.owner_gpu_id && f.die_fenced)
            {
                if !fence.bme_cleared || !fence.trpnd_drained {
                    return Err(ControlError::FencedDieDmaStillDraining {
                        gpu_id: fence.gpu_id,
                    });
                }
                // Fenced die has BME==0 && TRPND==0: skip MMIO/table touch on the dead die
                // and reclaim the software route slot cleanly.
                self.routes[idx] = PteRouteSlot::EMPTY;
                report.mmio_skipped_fenced += 1;
                continue;
            }

            // Healthy die (including surviving dies 1..3 whose route targeted a fenced die's BAR1):
            // perform 4 KiB-only CAS restore (`expected = temporary_pte`, `new = original_pte`).
            match cas_restore_4k(
                slot.owner_gpu_id,
                slot.owner_va_space_id,
                slot.va,
                slot.temporary_pte,
                slot.original_pte,
            ) {
                PteCasResult::Restored => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.restored += 1;
                }
                PteCasResult::NotActive => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.va_space_gone += 1;
                }
                PteCasResult::PteChanged { observed } if observed == slot.original_pte => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.already_original += 1;
                }
                PteCasResult::PteChanged { .. } | PteCasResult::Unmapped => {
                    // CAS guard prevented overwriting a modified/unmapped PTE (`P3-AC3`).
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.pte_changed_skipped += 1;
                }
                PteCasResult::BigPageRejected | PteCasResult::WriteFailed => {
                    // Keep failed route record active (`in_use = true`) and latch failure!
                    // Temporarily zero `session_id`? No — advance cursor by upper-bounding `best_id`.
                    report.pte_failed += 1;
                    return self.finish_replay_after_failure(
                        session_id,
                        best_id,
                        fences,
                        report,
                        &mut cas_restore_4k,
                    );
                }
            }
        }

        if report.pte_failed == 0 {
            report.bar1_owners_released = self.release_session_bar1_owners(session_id);
        }
        Ok(report)
    }

    fn finish_replay_after_failure<F>(
        &mut self,
        session_id: u64,
        failed_ceiling_id: u64,
        fences: &[DieFenceSnapshot],
        mut report: RecoveryReport,
        cas_restore_4k: &mut F,
    ) -> Result<RecoveryReport, ControlError>
    where
        F: FnMut(u32, u64, u64, u64, u64) -> PteCasResult,
    {
        let mut ceiling = failed_ceiling_id;
        loop {
            let mut best_idx: Option<usize> = None;
            let mut best_id: u64 = 0;
            for (idx, slot) in self.routes.iter().enumerate() {
                if slot.in_use
                    && slot.session_id == session_id
                    && slot.record_id < ceiling
                    && (best_idx.is_none() || slot.record_id > best_id)
                {
                    best_idx = Some(idx);
                    best_id = slot.record_id;
                }
            }
            let Some(idx) = best_idx else {
                break;
            };
            ceiling = best_id;
            let slot = self.routes[idx];

            if let Some(fence) = fences
                .iter()
                .find(|f| f.gpu_id == slot.owner_gpu_id && f.die_fenced)
            {
                if !fence.bme_cleared || !fence.trpnd_drained {
                    return Err(ControlError::FencedDieDmaStillDraining {
                        gpu_id: fence.gpu_id,
                    });
                }
                self.routes[idx] = PteRouteSlot::EMPTY;
                report.mmio_skipped_fenced += 1;
                continue;
            }

            match cas_restore_4k(
                slot.owner_gpu_id,
                slot.owner_va_space_id,
                slot.va,
                slot.temporary_pte,
                slot.original_pte,
            ) {
                PteCasResult::Restored => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.restored += 1;
                }
                PteCasResult::NotActive => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.va_space_gone += 1;
                }
                PteCasResult::PteChanged { observed } if observed == slot.original_pte => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.already_original += 1;
                }
                PteCasResult::PteChanged { .. } | PteCasResult::Unmapped => {
                    self.routes[idx] = PteRouteSlot::EMPTY;
                    report.pte_changed_skipped += 1;
                }
                PteCasResult::BigPageRejected | PteCasResult::WriteFailed => {
                    report.pte_failed += 1;
                }
            }
        }
        Ok(report)
    }

    /// `P3-AC3` & `P3-AC8`: Surviving-peer crash recovery (`RECOVER_PEER_CLIENT`).
    /// 1. Refuses if `!clients_quiesced` or `client_pid_alive`.
    /// 2. Parks resident workers via `park_workers()` **before** restoring any PTE.
    /// 3. Replays routes **newest-first** with 4 KiB CAS guard and Phase 2 fence awareness.
    /// 4. Unmaps requester DMA, releases BAR1 owners, unloads CPU mailbox, and restores
    ///    `ple_reserved[1..2]` **iff `pte_failed == 0`**; otherwise latches `RecoveryFailed`.
    pub fn recover_peer_client<P, F>(
        &mut self,
        tracker: &mut PeerClientTracker,
        clients_quiesced: bool,
        client_pid_alive: bool,
        fences: &[DieFenceSnapshot],
        mut park_workers: P,
        cas_restore_4k: F,
    ) -> Result<RecoveryReport, ControlError>
    where
        P: FnMut() -> bool,
        F: FnMut(u32, u64, u64, u64, u64) -> PteCasResult,
    {
        if tracker.state == PeerClientState::None {
            return Err(ControlError::PeerClientNotRegistered);
        }
        if !clients_quiesced {
            return Err(ControlError::ClientsNotQuiesced);
        }
        if client_pid_alive {
            return Err(ControlError::PeerClientStillRunning);
        }
        if !park_workers() {
            return Err(ControlError::WorkersNotParked);
        }
        tracker.workers_parked = true;

        let report = self.replay_session_routes_newest_first(
            tracker.active_session_id,
            fences,
            cas_restore_4k,
        )?;
        if report.pte_failed != 0 {
            tracker.state = PeerClientState::RecoveryFailed;
            return Err(ControlError::RouteRestoreFailed {
                pte_failed: report.pte_failed,
            });
        }

        tracker.requester_dma_mapped = false;
        tracker.cpu_mailbox_loaded = false;
        tracker.live_ple_reserved = tracker.saved_ple_reserved;
        tracker.state = PeerClientState::None;
        tracker.last_outcome = LastPeerOutcome::Recovered;
        tracker.active_session_id = 0;
        tracker.client_pid = 0;
        Ok(report)
    }

    /// `P3-AC4`: Native kernel fd-close lease teardown (`release` callback of route lease fd).
    /// Automatically parks dependent workers, restores active 4 KiB PTEs newest-first, and
    /// releases BAR1 aperture owners before target BAR1/host apertures unmap.
    pub fn close_session_lease<P, F>(
        &mut self,
        tracker: &mut PeerClientTracker,
        session_id: u64,
        fences: &[DieFenceSnapshot],
        mut park_workers: P,
        cas_restore_4k: F,
    ) -> Result<RecoveryReport, ControlError>
    where
        P: FnMut() -> bool,
        F: FnMut(u32, u64, u64, u64, u64) -> PteCasResult,
    {
        if !park_workers() {
            return Err(ControlError::WorkersNotParked);
        }
        tracker.workers_parked = true;
        let report = self.replay_session_routes_newest_first(session_id, fences, cas_restore_4k)?;
        if report.pte_failed != 0 {
            if tracker.active_session_id == session_id {
                tracker.state = PeerClientState::RecoveryFailed;
            }
            return Err(ControlError::RouteRestoreFailed {
                pte_failed: report.pte_failed,
            });
        }
        if tracker.active_session_id == session_id && tracker.state != PeerClientState::None {
            tracker.journal_closed = true;
            tracker.requester_dma_mapped = false;
            tracker.cpu_mailbox_loaded = false;
            tracker.live_ple_reserved = tracker.saved_ple_reserved;
            tracker.state = PeerClientState::None;
            tracker.last_outcome = LastPeerOutcome::Recovered;
            tracker.active_session_id = 0;
            tracker.client_pid = 0;
        }
        Ok(report)
    }
}

/// Header-only representation of `Q38CpuMailboxSlot` (`resident_cpu_mailbox_abi.cuh:67`)
/// plus write-order trace counter proving fence discipline (`P3-AC5`, `P3-AC6`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CpuMailboxSlotHeader {
    pub seq: u32,
    pub status: u32,
    pub worker: u32,
    pub layer: u32,
    pub status_write_step: u32,
    pub worker_write_step: u32,
    pub fence_step: u32,
    pub seq_write_step: u32,
}

impl CpuMailboxSlotHeader {
    /// `P3-AC5`: Fast-fail worker bounds/header error publish to remote `Q38CpuMailboxSlot`.
    /// Writes `status = 1`, `worker = exit_bits`, system fence, and `seq` **strictly last**
    /// when `Q38_CPU_MAILBOX_FLAG_RTX_BAR1_RETURN` is active.
    pub fn worker_publish_error_ack(
        &mut self,
        mailbox_flags: u32,
        seq: u32,
        layer: u32,
        exit_bits: u32,
        step_counter: &mut u32,
    ) -> bool {
        if (mailbox_flags & Q38_CPU_MAILBOX_FLAG_RTX_BAR1_RETURN) == 0 || exit_bits == 0 {
            return false;
        }
        *step_counter = step_counter.wrapping_add(1);
        self.status = 1;
        self.status_write_step = *step_counter;

        *step_counter = step_counter.wrapping_add(1);
        self.worker = exit_bits;
        self.worker_write_step = *step_counter;
        self.layer = layer;

        // Represents `__threadfence_system()` / `Ordering::Release` before publishing `seq`.
        *step_counter = step_counter.wrapping_add(1);
        self.fence_step = *step_counter;

        *step_counter = step_counter.wrapping_add(1);
        self.seq = seq;
        self.seq_write_step = *step_counter;
        true
    }
}

/// Host-side return control block paired with direct/remapped `Q38CpuMailboxSlot` (`P3-AC6`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct HostWorkerControl {
    pub ready_seq: u32,
    pub status: u32,
    pub exit_reason: u32,
    pub clear_step: u32,
    pub ready_publish_step: u32,
}

/// `P3-AC6`: Dual-slot `status`/`exit_reason` reset before publishing `ready` on `WAKE_WORKERS`.
/// Zeroes `status` and `exit_reason` (`worker`) in **both** host return memory and the
/// direct/remapped `Q38CpuMailboxSlot` strictly before publishing `ready_seq`.
pub fn wake_workers_dual_clear(
    host: &mut HostWorkerControl,
    remote_slot: &mut CpuMailboxSlotHeader,
    next_ready_seq: u32,
    step_counter: &mut u32,
) {
    *step_counter = step_counter.wrapping_add(1);
    host.status = 0;
    host.exit_reason = 0;
    host.clear_step = *step_counter;

    *step_counter = step_counter.wrapping_add(1);
    remote_slot.status = 0;
    remote_slot.worker = 0;
    remote_slot.status_write_step = *step_counter;
    remote_slot.worker_write_step = *step_counter;

    *step_counter = step_counter.wrapping_add(1);
    remote_slot.fence_step = *step_counter;

    *step_counter = step_counter.wrapping_add(1);
    host.ready_seq = next_ready_seq;
    host.ready_publish_step = *step_counter;
}

/// Coordinator poll outcome over remote return slots + Phase 2 die fence snapshots (`P3-AC5`, `P3-AC8`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CoordinatorPollOutcome {
    Pending,
    Completed {
        seq: u32,
    },
    FastFailWorkerError {
        sticky_error: u32,
        exit_bits: u32,
    },
    AbortedDieFenced {
        sticky_error: u32,
        fenced_gpu_id: u32,
    },
}

/// Polls worker `Q38CpuMailboxSlot` headers while checking participating dies for Phase 2
/// single-die or card-wide AER fences (`P3-AC5` + `P3-AC8`, zero 2 s timeout).
pub fn coordinator_poll_step(
    expected_seq: u32,
    slots: &[CpuMailboxSlotHeader],
    fences: &[DieFenceSnapshot],
) -> CoordinatorPollOutcome {
    for fence in fences {
        if fence.die_fenced {
            return CoordinatorPollOutcome::AbortedDieFenced {
                sticky_error: STICKY_ERR_DIE_FENCED,
                fenced_gpu_id: fence.gpu_id,
            };
        }
    }
    let mut all_done = !slots.is_empty();
    for slot in slots {
        if slot.seq == expected_seq {
            if slot.status != 0 {
                return CoordinatorPollOutcome::FastFailWorkerError {
                    sticky_error: STICKY_ERR_WORKER_FAST_FAIL,
                    exit_bits: slot.worker,
                };
            }
        } else {
            all_done = false;
        }
    }
    if all_done {
        CoordinatorPollOutcome::Completed { seq: expected_seq }
    } else {
        CoordinatorPollOutcome::Pending
    }
}

/// `P3-AC7`: Wrap-safe monotonic sequence consumption (`incoming == last.wrapping_add(1)`).
#[inline]
pub const fn worker_should_consume_seq(last_seq: u32, incoming_seq: u32) -> bool {
    incoming_seq == last_seq.wrapping_add(1)
}

/// `P3-AC7`: Pipelined mode-9 2-slot index derived strictly from `seq & 1`.
#[inline]
pub const fn pipeline_slot_index(seq: u32) -> usize {
    (seq & 1) as usize
}

/// `P3-AC7`: Deterministic card-leader credit token `token(seq, rows)` proving slot `seq & 1`
/// has finished combining all `rows` and is free for reuse by `seq + 2`.
#[inline]
pub const fn credit_token(seq: u32, rows: u32) -> u32 {
    if rows == 0 || rows > Q38_BATCH_PIPE_ROWS {
        return 0;
    }
    (seq.wrapping_mul(0x9e37_79b1) ^ (rows << 24)) | 1
}

/// `P3-AC7`: Verifies whether pipelined slot `next_seq & 1` may be reused for `next_seq`.
#[inline]
pub const fn can_reuse_pipeline_slot(
    next_seq: u32,
    observed_credit: u32,
    prior_slot_rows: u32,
) -> bool {
    if prior_slot_rows == 0 || prior_slot_rows > Q38_BATCH_PIPE_ROWS {
        return false;
    }
    if next_seq <= 2 {
        return true;
    }
    let prev_seq = next_seq.wrapping_sub(2);
    let expected = credit_token(prev_seq, prior_slot_rows);
    expected != 0 && observed_credit == expected
}

/// Observed reducer batch header + flag-page sequence (`resident_cpu_mailbox_abi.cuh:43`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReducerBatchObservation {
    pub flag_seq: u32,
    pub hdr_seq: u32,
    pub rows: u32,
    pub layer: u32,
    pub fmt: u32,
}

/// `P3-AC7`: Validates reducer flag/header agreement and returns sticky error `11` (mode 8/9)
/// or `12` (mode 10) on any sequence, row-count, format, or layer mismatch.
pub const fn validate_reducer_batch_header(
    worker_mode: u8,
    expected_seq: u32,
    expected_rows: u32,
    expected_layer: u32,
    observed: &ReducerBatchObservation,
) -> Result<(), u32> {
    let sticky = if worker_mode == 10 {
        STICKY_ERR_REDUCER_MISMATCH_MODE10
    } else {
        STICKY_ERR_REDUCER_MISMATCH_MODE8_9
    };
    if observed.fmt > 1
        || expected_rows == 0
        || expected_rows > Q38_BATCH_MAX_ROWS
        || observed.flag_seq != expected_seq
        || observed.hdr_seq != expected_seq
        || observed.rows != expected_rows
        || observed.layer != expected_layer
    {
        return Err(sticky);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    extern crate std;

    use super::*;
    use std::collections::HashMap;
    use std::vec;
    use std::vec::Vec;

    struct MockMmuLeaf {
        pte: u64,
        is_big_page: bool,
        fail_writes: bool,
    }

    struct MockMmuCluster {
        va_states: HashMap<u64, VaSpaceState>,
        leaves: HashMap<(u32, u64, u64), MockMmuLeaf>,
        mmio_touches_by_gpu: HashMap<u32, u32>,
        restore_order: Vec<u64>,
    }

    impl MockMmuCluster {
        fn new() -> Self {
            Self {
                va_states: HashMap::new(),
                leaves: HashMap::new(),
                mmio_touches_by_gpu: HashMap::new(),
                restore_order: Vec::new(),
            }
        }

        fn set_va_state(&mut self, va_space_id: u64, state: VaSpaceState) {
            self.va_states.insert(va_space_id, state);
        }

        fn map_4k(&mut self, gpu_id: u32, va_space_id: u64, va: u64, pte: u64) {
            self.leaves.insert(
                (gpu_id, va_space_id, va),
                MockMmuLeaf {
                    pte,
                    is_big_page: false,
                    fail_writes: false,
                },
            );
        }

        fn cas_op(
            &mut self,
            gpu_id: u32,
            va_space_id: u64,
            va: u64,
            expected: u64,
            new_pte: u64,
        ) -> PteCasResult {
            *self.mmio_touches_by_gpu.entry(gpu_id).or_insert(0) += 1;
            self.restore_order.push(va);
            match self.va_states.get(&va_space_id).copied() {
                Some(VaSpaceState::Live) => {}
                _ => return PteCasResult::NotActive,
            }
            let Some(leaf) = self.leaves.get_mut(&(gpu_id, va_space_id, va)) else {
                return PteCasResult::Unmapped;
            };
            if leaf.is_big_page {
                return PteCasResult::BigPageRejected;
            }
            if leaf.pte != expected {
                return PteCasResult::PteChanged { observed: leaf.pte };
            }
            if leaf.fail_writes {
                return PteCasResult::WriteFailed;
            }
            leaf.pte = new_pte;
            PteCasResult::Restored
        }
    }

    #[test]
    fn p3_ac1_post_retirement_dead_va_cleanup_zero_leaks_across_mode1_and_mode10_loops() {
        assert_eq!(core::mem::size_of::<PteRouteSlot>(), 72);
        assert_eq!(Q38_CPU_MAILBOX_SLOT_BYTES, 10260);

        let mut routes = vec![PteRouteSlot::EMPTY; MAX_PTE_ROUTE_RECORDS];
        let mut owners = vec![Bar1OwnerSlot::EMPTY; MAX_BAR1_OWNER_RECORDS];
        let mut view = PeerRouteTableView::new(&mut routes, &mut owners);
        let mut cluster = MockMmuCluster::new();

        // Repeated crash loops: mode 1 (141 PTE slots) and mode 10 N=4 (360 PTE slots + 54 BAR1 owners).
        for iter in 0..4u64 {
            let va_id = 100 + iter;
            cluster.set_va_state(va_id, VaSpaceState::Live);
            let route_count = if iter % 2 == 0 { 141usize } else { 360usize };
            let owner_count = if iter % 2 == 0 { 12usize } else { 54usize };

            for o in 0..owner_count {
                view.retain_bar1_owner(iter + 1, va_id, (o % 4) as u32, (o as u64) * 0x1000)
                    .unwrap();
            }
            for i in 0..route_count {
                let va = 0x1000_0000 + (i as u64) * 0x1000;
                let orig = 0x0000_0005_0010_0001 + (i as u64) * 0x10;
                cluster.map_4k(0, va_id, va, orig);
                let spec = RouteInstallSpec {
                    session_id: iter + 1,
                    owner_gpu_id: 0,
                    owner_va_space_id: va_id,
                    target_gpu_id: ((i % 7) + 1) as u32,
                    va,
                    original_pte: orig,
                    target: RouteTarget::PeerVram {
                        peer_id: (i % 8) as u8,
                        phys_offset: ((i as u64) * 0x1000) & ((1u64 << 37) - 1),
                    },
                    prot: Protection::ReadWriteAtomic,
                    kind: mmu_v1::PTE_KIND_PITCH,
                };
                view.install_route_4k(&spec, |g, vs, v, exp, new_pte| {
                    cluster.cas_op(g, vs, v, exp, new_pte)
                })
                .unwrap();
            }
            assert_eq!(view.active_route_count(), route_count);
            assert_eq!(view.active_bar1_owner_count(), owner_count);

            // Rejects INIT and LIVE before VA-space retirement!
            assert_eq!(
                view.on_va_space_dead(va_id, VaSpaceState::Init),
                Err(RouteError::VaSpaceNotDead)
            );
            assert_eq!(
                view.on_va_space_dead(va_id, VaSpaceState::Live),
                Err(RouteError::VaSpaceNotDead)
            );
            assert_eq!(view.active_route_count(), route_count);

            // Once retired (`Dead`), reclaims every PTE slot and BAR1 owner with 0 leaks.
            cluster.set_va_state(va_id, VaSpaceState::Dead);
            let summary = view.on_va_space_dead(va_id, VaSpaceState::Dead).unwrap();
            assert_eq!(summary.pte_slots_reclaimed, route_count as u32);
            assert_eq!(summary.bar1_owners_reclaimed, owner_count as u32);
            assert_eq!(view.active_route_count(), 0);
            assert_eq!(view.active_bar1_owner_count(), 0);
        }
    }

    #[test]
    fn p3_ac2_reap_dead_ignores_untrusted_inputs_and_preserves_live_zero_pte_workers() {
        let mut routes = vec![PteRouteSlot::EMPTY; MAX_PTE_ROUTE_RECORDS];
        let mut owners = vec![Bar1OwnerSlot::EMPTY; MAX_BAR1_OWNER_RECORDS];
        let mut view = PeerRouteTableView::new(&mut routes, &mut owners);
        let mut cluster = MockMmuCluster::new();

        let live_worker_va = 11u64;
        let dead_client_va = 22u64;
        cluster.set_va_state(live_worker_va, VaSpaceState::Live);
        cluster.set_va_state(dead_client_va, VaSpaceState::Live);

        // Live worker route whose original PTE word was 0x0 (unmapped/zero) before remap,
        // and even after simulated zeroing stays in a LIVE VA space.
        cluster.map_4k(1, live_worker_va, 0x2000_0000, 0x0);
        let live_id = view
            .install_route_4k(
                &RouteInstallSpec {
                    session_id: 1,
                    owner_gpu_id: 1,
                    owner_va_space_id: live_worker_va,
                    target_gpu_id: 0,
                    va: 0x2000_0000,
                    original_pte: 0x0,
                    target: RouteTarget::PeerWindow {
                        bus_addr: 0x8000_0000,
                    },
                    prot: Protection::ReadWrite,
                    kind: 0,
                },
                |g, vs, v, exp, new_pte| cluster.cas_op(g, vs, v, exp, new_pte),
            )
            .unwrap();
        // Force live worker leaf PTE word to 0x0 while VA space remains LIVE.
        cluster.map_4k(1, live_worker_va, 0x2000_0000, 0x0);

        // Client route whose VA space subsequently dies.
        cluster.map_4k(0, dead_client_va, 0x3000_0000, 0x1111);
        view.install_route_4k(
            &RouteInstallSpec {
                session_id: 2,
                owner_gpu_id: 0,
                owner_va_space_id: dead_client_va,
                target_gpu_id: 1,
                va: 0x3000_0000,
                original_pte: 0x1111,
                target: RouteTarget::PeerVram {
                    peer_id: 1,
                    phys_offset: 0x28000,
                },
                prot: Protection::ReadWrite,
                kind: 0,
            },
            |g, vs, v, exp, new_pte| cluster.cas_op(g, vs, v, exp, new_pte),
        )
        .unwrap();
        view.retain_bar1_owner(1, live_worker_va, 0, 0x0).unwrap();
        view.retain_bar1_owner(2, dead_client_va, 1, 0x28000)
            .unwrap();

        cluster.set_va_state(dead_client_va, VaSpaceState::Dead);

        // Untrusted caller explicitly passes the LIVE worker's VA and record ID!
        let reaped = view.reap_dead(0x2000_0000, live_id, |vs| {
            cluster
                .va_states
                .get(&vs)
                .copied()
                .unwrap_or(VaSpaceState::Init)
        });
        assert_eq!(reaped.pte_slots_reclaimed, 1);
        assert_eq!(reaped.bar1_owners_reclaimed, 1);
        assert_eq!(view.active_route_count(), 1);
        assert_eq!(view.active_bar1_owner_count(), 1);
        assert_eq!(view.routes[0].record_id, live_id);
        assert!(view.routes[0].in_use);
    }

    #[test]
    fn p3_ac3_and_ac4_guarded_newest_first_recovery_bigpage_fail_and_fd_lease() {
        let mut routes = vec![PteRouteSlot::EMPTY; MAX_PTE_ROUTE_RECORDS];
        let mut owners = vec![Bar1OwnerSlot::EMPTY; MAX_BAR1_OWNER_RECORDS];
        let mut view = PeerRouteTableView::new(&mut routes, &mut owners);
        let mut cluster = MockMmuCluster::new();
        let mut tracker = PeerClientTracker::new([64, 2560]);

        cluster.set_va_state(1, VaSpaceState::Live);
        for i in 0..3u64 {
            cluster.map_4k(1, 1, 0x4000_0000 + i * 0x1000, 0xabc0 + i);
        }

        tracker.register_client(77, 4242, [16, 1280]).unwrap();
        assert_eq!(
            tracker.register_client(78, 4243, [16, 1280]),
            Err(ControlError::PeerClientAlreadyRegistered)
        );
        assert_eq!(
            tracker.check_stop_allowed(),
            Err(ControlError::PeerClientRegistered)
        );
        assert_eq!(
            tracker.unregister_client(77),
            Err(ControlError::PeerClientNotClosed)
        );

        view.retain_bar1_owner(77, 1, 0, 0x28000).unwrap();
        for i in 0..3u64 {
            let va = 0x4000_0000 + i * 0x1000;
            view.install_route_4k(
                &RouteInstallSpec {
                    session_id: 77,
                    owner_gpu_id: 1,
                    owner_va_space_id: 1,
                    target_gpu_id: 0,
                    va,
                    original_pte: 0xabc0 + i,
                    target: RouteTarget::PeerVram {
                        peer_id: 0,
                        phys_offset: 0x28000 + i * 0x1000,
                    },
                    prot: Protection::ReadWrite,
                    kind: 0,
                },
                |g, vs, v, exp, new_pte| cluster.cas_op(g, vs, v, exp, new_pte),
            )
            .unwrap();
        }

        // 1. Refuses without clients_quiesced and refuses while PID is still alive.
        assert_eq!(
            view.recover_peer_client(
                &mut tracker,
                false,
                false,
                &[],
                || true,
                |_, _, _, _, _| { unreachable!() }
            ),
            Err(ControlError::ClientsNotQuiesced)
        );
        assert_eq!(
            view.recover_peer_client(
                &mut tracker,
                true,
                true,
                &[],
                || true,
                |_, _, _, _, _| { unreachable!() }
            ),
            Err(ControlError::PeerClientStillRunning)
        );
        assert_eq!(
            view.recover_peer_client(
                &mut tracker,
                true,
                false,
                &[],
                || false,
                |_, _, _, _, _| { unreachable!() }
            ),
            Err(ControlError::WorkersNotParked)
        );

        // 2. Inject a 64 KiB big-page PDE violation on middle route (0x4000_1000):
        // recovery MUST park workers first, replay newest-first, fail closed on big-page,
        // keep BAR1 owners + CPU mailbox loaded + mutated ple_reserved, and block STOP!
        cluster
            .leaves
            .get_mut(&(1, 1, 0x4000_1000))
            .unwrap()
            .is_big_page = true;
        cluster.restore_order.clear();
        let mut parked_before_first_cas = false;
        let park_called = core::cell::Cell::new(false);
        let err = view
            .recover_peer_client(
                &mut tracker,
                true,
                false,
                &[],
                || {
                    park_called.set(true);
                    true
                },
                |g, vs, v, exp, new_pte| {
                    if cluster.restore_order.is_empty() {
                        parked_before_first_cas = park_called.get();
                    }
                    cluster.cas_op(g, vs, v, exp, new_pte)
                },
            )
            .unwrap_err();
        assert!(parked_before_first_cas);
        assert_eq!(err, ControlError::RouteRestoreFailed { pte_failed: 1 });
        // Verified newest-first replay order: 0x4000_2000 -> 0x4000_1000 -> 0x4000_0000!
        assert_eq!(
            cluster.restore_order,
            vec![0x4000_2000, 0x4000_1000, 0x4000_0000]
        );
        assert_eq!(tracker.state, PeerClientState::RecoveryFailed);
        assert!(tracker.cpu_mailbox_loaded);
        assert!(tracker.requester_dma_mapped);
        assert_eq!(tracker.live_ple_reserved, [16, 1280]);
        assert_eq!(view.active_bar1_owner_count(), 1);
        assert_eq!(
            tracker.check_stop_allowed(),
            Err(ControlError::PeerClientRegistered)
        );

        // 3. Clear the big-page fault and verify retry succeeds, releases BAR1 owners,
        // unloads mailbox, restores ple_reserved[1..2], and unlocks STOP.
        cluster
            .leaves
            .get_mut(&(1, 1, 0x4000_1000))
            .unwrap()
            .is_big_page = false;
        let ok_report = view
            .recover_peer_client(
                &mut tracker,
                true,
                false,
                &[],
                || true,
                |g, vs, v, exp, n| cluster.cas_op(g, vs, v, exp, n),
            )
            .unwrap();
        assert_eq!(ok_report.restored, 1);
        assert_eq!(ok_report.pte_failed, 0);
        assert_eq!(ok_report.bar1_owners_released, 1);
        assert_eq!(view.active_route_count(), 0);
        assert_eq!(view.active_bar1_owner_count(), 0);
        assert_eq!(tracker.state, PeerClientState::None);
        assert_eq!(tracker.last_outcome, LastPeerOutcome::Recovered);
        assert!(!tracker.cpu_mailbox_loaded);
        assert!(!tracker.requester_dma_mapped);
        assert_eq!(tracker.live_ple_reserved, [64, 2560]);
        assert_eq!(tracker.check_stop_allowed(), Ok(()));

        // 4. `P3-AC4`: Fd-bound session lease close + CAS skip when PTE changed externally.
        tracker.register_client(88, 5150, [8, 640]).unwrap();
        cluster.map_4k(1, 1, 0x5000_0000, 0x2222);
        cluster.map_4k(1, 1, 0x5000_1000, 0x3333);
        view.retain_bar1_owner(88, 1, 0, 0x30000).unwrap();
        for (i, orig) in [(0u64, 0x2222u64), (1u64, 0x3333u64)] {
            view.install_route_4k(
                &RouteInstallSpec {
                    session_id: 88,
                    owner_gpu_id: 1,
                    owner_va_space_id: 1,
                    target_gpu_id: 0,
                    va: 0x5000_0000 + i * 0x1000,
                    original_pte: orig,
                    target: RouteTarget::PeerWindow {
                        bus_addr: 0x9000_0000 + i * 0x1000,
                    },
                    prot: Protection::ReadWrite,
                    kind: 0,
                },
                |g, vs, v, exp, new_pte| cluster.cas_op(g, vs, v, exp, new_pte),
            )
            .unwrap();
        }
        // Simulate external reallocation of 0x5000_0000 to 0x9999 -> CAS must NOT clobber 0x9999!
        cluster.map_4k(1, 1, 0x5000_0000, 0x9999);
        let list_before = view.list_route_records(100, |_| VaSpaceState::Live);
        assert_eq!(list_before.active, 2);
        assert_eq!(list_before.va_space_live, 2);

        let lease_rep = view
            .close_session_lease(
                &mut tracker,
                88,
                &[],
                || true,
                |g, vs, v, exp, n| cluster.cas_op(g, vs, v, exp, n),
            )
            .unwrap();
        assert_eq!(lease_rep.restored, 1);
        assert_eq!(lease_rep.pte_changed_skipped, 1);
        assert_eq!(cluster.leaves[&(1, 1, 0x5000_0000)].pte, 0x9999);
        assert_eq!(cluster.leaves[&(1, 1, 0x5000_1000)].pte, 0x3333);
        assert_eq!(tracker.state, PeerClientState::None);
        assert_eq!(tracker.live_ple_reserved, [64, 2560]);
    }

    #[test]
    fn p3_ac5_ac6_ac7_mailbox_fast_fail_dual_clear_and_pipeline_credit_proofs() {
        // `P3-AC5`: Fast-fail worker error ack writes status=1, worker=exit_bits, fence, seq LAST.
        let mut step = 0u32;
        let mut slots = [CpuMailboxSlotHeader::default(); 4];
        assert!(slots[2].worker_publish_error_ack(
            Q38_CPU_MAILBOX_FLAG_RTX_BAR1_RETURN,
            42,
            17,
            2048,
            &mut step,
        ));
        assert!(slots[2].status_write_step < slots[2].worker_write_step);
        assert!(slots[2].worker_write_step < slots[2].fence_step);
        assert!(slots[2].fence_step < slots[2].seq_write_step);

        // Coordinator detects sticky error 4 + exact exit_bits immediately on poll #1!
        assert_eq!(
            coordinator_poll_step(42, &slots, &[]),
            CoordinatorPollOutcome::FastFailWorkerError {
                sticky_error: STICKY_ERR_WORKER_FAST_FAIL,
                exit_bits: 2048,
            }
        );

        // `P3-AC6`: WAKE_WORKERS zeroes BOTH host and remote slot status/exit_reason before ready!
        let mut host = HostWorkerControl {
            ready_seq: 42,
            status: 1,
            exit_reason: 2048,
            clear_step: 0,
            ready_publish_step: 0,
        };
        wake_workers_dual_clear(&mut host, &mut slots[2], 43, &mut step);
        assert_eq!(host.status, 0);
        assert_eq!(host.exit_reason, 0);
        assert_eq!(slots[2].status, 0);
        assert_eq!(slots[2].worker, 0);
        assert!(host.clear_step < host.ready_publish_step);
        assert!(slots[2].status_write_step < slots[2].fence_step);
        assert!(slots[2].fence_step < host.ready_publish_step);

        // `P3-AC7`: Wrap-safe seq consumption, `seq & 1` slot index, credit token, sticky 11/12.
        assert!(worker_should_consume_seq(0, 1));
        assert!(worker_should_consume_seq(u32::MAX, 0));
        assert!(!worker_should_consume_seq(10, 10));
        assert!(!worker_should_consume_seq(10, 12));
        assert_eq!(pipeline_slot_index(10), 0);
        assert_eq!(pipeline_slot_index(11), 1);

        let tok_s1 = credit_token(1, 32);
        assert!(!can_reuse_pipeline_slot(3, 0, 32));
        assert!(!can_reuse_pipeline_slot(3, credit_token(1, 16), 32));
        assert!(can_reuse_pipeline_slot(3, tok_s1, 32));

        assert_eq!(
            validate_reducer_batch_header(
                9,
                5,
                32,
                7,
                &ReducerBatchObservation {
                    flag_seq: 5,
                    hdr_seq: 5,
                    rows: 32,
                    layer: 7,
                    fmt: 1,
                },
            ),
            Ok(())
        );
        assert_eq!(
            validate_reducer_batch_header(
                9,
                5,
                32,
                7,
                &ReducerBatchObservation {
                    flag_seq: 4,
                    hdr_seq: 5,
                    rows: 32,
                    layer: 7,
                    fmt: 1,
                },
            ),
            Err(STICKY_ERR_REDUCER_MISMATCH_MODE8_9)
        );
        assert_eq!(
            validate_reducer_batch_header(
                10,
                5,
                32,
                7,
                &ReducerBatchObservation {
                    flag_seq: 5,
                    hdr_seq: 5,
                    rows: 16,
                    layer: 7,
                    fmt: 0,
                },
            ),
            Err(STICKY_ERR_REDUCER_MISMATCH_MODE10)
        );
    }

    #[test]
    fn p3_ac8_phase2_die_fence_aborts_poll_and_skips_fenced_mmu_until_bme_and_trpnd_clear() {
        let mut routes = vec![PteRouteSlot::EMPTY; MAX_PTE_ROUTE_RECORDS];
        let mut owners = vec![Bar1OwnerSlot::EMPTY; MAX_BAR1_OWNER_RECORDS];
        let mut view = PeerRouteTableView::new(&mut routes, &mut owners);
        let mut cluster = MockMmuCluster::new();
        let mut tracker = PeerClientTracker::new([64, 2560]);

        for gpu in 0..4u32 {
            cluster.set_va_state(u64::from(gpu + 1), VaSpaceState::Live);
            cluster.map_4k(
                gpu,
                u64::from(gpu + 1),
                0x6000_0000,
                0x5000 + u64::from(gpu),
            );
        }
        tracker.register_client(99, 7000, [32, 1280]).unwrap();
        view.retain_bar1_owner(99, 1, 0, 0x28000).unwrap();

        // Die 0 owns a local route (inside Die 0's MMU), AND surviving Dies 1..3 own routes
        // pointing into Die 0's BAR1 (`target_gpu_id = 0`).
        for gpu in 0..4u32 {
            view.install_route_4k(
                &RouteInstallSpec {
                    session_id: 99,
                    owner_gpu_id: gpu,
                    owner_va_space_id: u64::from(gpu + 1),
                    target_gpu_id: 0,
                    va: 0x6000_0000,
                    original_pte: 0x5000 + u64::from(gpu),
                    target: RouteTarget::PeerVram {
                        peer_id: 0,
                        phys_offset: 0x28000,
                    },
                    prot: Protection::ReadWrite,
                    kind: 0,
                },
                |g, vs, v, exp, n| cluster.cas_op(g, vs, v, exp, n),
            )
            .unwrap();
        }
        cluster.mmio_touches_by_gpu.clear();

        // 1. Die 0 wedges: coordinator poll immediately aborts with STICKY_ERR_DIE_FENCED!
        let slots = [CpuMailboxSlotHeader::default(); 4];
        let draining_fence = [DieFenceSnapshot {
            gpu_id: 0,
            die_fenced: true,
            bme_cleared: true,
            trpnd_drained: false,
        }];
        assert_eq!(
            coordinator_poll_step(1, &slots, &draining_fence),
            CoordinatorPollOutcome::AbortedDieFenced {
                sticky_error: STICKY_ERR_DIE_FENCED,
                fenced_gpu_id: 0,
            }
        );

        // 2. While Die 0 still has TRPND != 0, recovery refuses premature Die 0 slot reclamation
        // after restoring healthy surviving Dies 3, 2, 1 (newest-first) and performs 0 MMIO on Die 0!
        assert_eq!(
            view.recover_peer_client(
                &mut tracker,
                true,
                false,
                &draining_fence,
                || true,
                |g, vs, v, exp, n| cluster.cas_op(g, vs, v, exp, n),
            ),
            Err(ControlError::FencedDieDmaStillDraining { gpu_id: 0 })
        );
        assert_eq!(cluster.mmio_touches_by_gpu.get(&0).copied().unwrap_or(0), 0);
        assert_eq!(cluster.mmio_touches_by_gpu.get(&1).copied(), Some(1));
        assert_eq!(cluster.mmio_touches_by_gpu.get(&2).copied(), Some(1));
        assert_eq!(cluster.mmio_touches_by_gpu.get(&3).copied(), Some(1));
        assert_eq!(view.active_route_count(), 1); // Die 0's own route still retained until TRPND==0

        // 3. Once Die 0 reaches BME==0 && TRPND==0 (`nv_rs_uvm_maxwell_stopped`), software slot
        // reclaims cleanly with 0 MMIO touches to fenced Die 0!
        let quiesced_fence = [DieFenceSnapshot {
            gpu_id: 0,
            die_fenced: true,
            bme_cleared: true,
            trpnd_drained: true,
        }];
        let rep = view
            .recover_peer_client(
                &mut tracker,
                true,
                false,
                &quiesced_fence,
                || true,
                |g, vs, v, exp, n| cluster.cas_op(g, vs, v, exp, n),
            )
            .unwrap();
        assert_eq!(rep.mmio_skipped_fenced, 1);
        assert_eq!(rep.pte_failed, 0);
        assert_eq!(rep.bar1_owners_released, 1);
        assert_eq!(cluster.mmio_touches_by_gpu.get(&0).copied().unwrap_or(0), 0);
        assert_eq!(view.active_route_count(), 0);
        assert_eq!(view.active_bar1_owner_count(), 0);
        assert_eq!(tracker.state, PeerClientState::None);
    }
}
