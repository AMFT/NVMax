//! Hardware `rmapi::channel::Engine` provider for a live GV100 GPU.
//!
//! Connects the verified RM API channel state machine (`nv_rs_core::rmapi::channel`)
//! to real GV100 hardware registers (BAR0 FIFO/CCSR/runlist/preempt/timer/bus flush)
//! and VRAM (instance blocks, USERD clear, runlist buffers, context buffers via the
//! BAR0 PRAMIN window `0x1700` / `0x700000`, saving and restoring `0x1700`).
use crate::irq::{IrqCallbacks, NONE, WAKE_THREAD};
use crate::kernel_vec::KernelVec;
use core::ffi::c_void;
use core::sync::atomic::{AtomicPtr, AtomicU32, AtomicU64, Ordering};
use nv_rs_abi::NvStatus;
use nv_rs_core::gpu::chip_arch::ArchFamily;
use nv_rs_core::gpu::gv100_irq_service::{
    StormGuardedServicer, PMC_BIT_PGRAPH, PMC_INTR_EN_SET_0, XVE_EOI,
};
use nv_rs_core::gpu::legacy_hal::{
    self,
    chip::{ChipId, ChipProfile as LegacyChipProfile},
    fifo as legacy_fifo, mmu_v1, mmu_v2_pascal, MmioOp,
};
use nv_rs_core::gpu::rc_recovery::{
    KernelMigManager, MigComputeInstance, MigGiProfile, MigGpuInstance,
};
use nv_rs_core::gpu::registers::RegisterIo;
use nv_rs_core::gpu::thermal_power::{
    ClockPerfTable, FanPolicyState, NvTemp, PowerPolicyState, ThermalPolicyState,
    ThermalThrottleLevel, NV_THERM_TEMP1_SENSOR_TSENSE_BASE,
};
use nv_rs_core::mmu::ramin::Aperture;
use nv_rs_core::rmapi::channel::{
    ContextBuffer, Engine, GrObject, Instance, KernelIds, Phase, PromoteEntry, RamfcPolicy,
    CONTEXT_BUFFERS, RUNQUEUES,
};
use nv_rs_core::fifo::gm107_residency as residency;
use nv_rs_core::rmapi::status;
use nv_rs_core::uvm::replayable_faults::{
    CoalescedFault, FaultPageMapper, ReplayType, ReplayableFaultRing, ServiceSummary,
};

extern "C" {
    fn nv_rs_pci_bar1_config_address(pci: *mut c_void, address: *mut u64) -> i32;
    fn nv_rs_pci_bar1_map(pci: *mut c_void, offset: u64, bytes: u64) -> i32;
    fn nv_rs_pci_bar1_clear_userd(pci: *mut c_void, bytes: u64) -> i32;
    fn nv_rs_pci_bar1_read32(pci: *mut c_void, offset: u64, value: *mut u32) -> i32;
    fn nv_rs_pci_bar1_unmap(pci: *mut c_void);
    fn nv_rs_pci_read32(pci: *mut c_void, offset: u64, value: *mut u32) -> i32;
    fn nv_rs_pci_write32(pci: *mut c_void, offset: u64, value: u32) -> i32;
    fn nv_rs_bringup_note(pci: *mut c_void, code: u32, value: u32);
    fn nv_rs_os_busy_us(microseconds: u32);
    fn nv_rs_live_pci_irq() -> bool;
    fn nv_rs_irq_bind(irq: *mut c_void, ops: *const IrqCallbacks, context: *mut c_void) -> i32;
    fn nv_rs_irq_arm(irq: *mut c_void) -> i32;
    fn nv_rs_irq_quiesce(irq: *mut c_void) -> i32;
    fn nv_rs_uvm_alloc_fault_ring(
        phys_out: *mut u64,
        cpu_out: *mut *mut c_void,
        entries_out: *mut u32,
    ) -> i32;
    fn nv_rs_uvm_free_fault_ring(cpu_ptr: *mut c_void);
    fn nv_rs_uvm_fault_poll_start();
    fn nv_rs_uvm_fault_poll_stop();
    fn nv_rs_runtime_request_gr_reset(pci: *mut c_void) -> i32;
    fn nv_rs_runtime_request_hshub_update(
        pci: *mut c_void,
        cfg0: u32,
        cfg1: u32,
        cfg2: u32,
        cfg6: u32,
    ) -> i32;
    fn nv_rs_rmapi_os_page_phys(token: u64, page_index: u64, phys: *mut u64) -> u32;
    fn nv_rs_nvlink_link_log(
        gpu_a: u32,
        link_a: u32,
        gpu_b: u32,
        link_b: u32,
        state_a: u32,
        state_b: u32,
    );
    fn nv_rs_nvlink_hshub_log(
        gpu_id: u32,
        peer_id: u32,
        link_mask: u32,
        cfg0: u32,
        cfg1: u32,
        cfg2: u32,
    );
}

static GOLDEN_SCRATCH_INST: AtomicU64 = AtomicU64::new(0);

/// Returns the scratch instance block VRAM physical address and global CB layout
/// used to recreate golden GR state after an RC `NV_PMC_ENABLE` GR reset.
pub(crate) fn golden_reset_params() -> Option<(u64, nv_rs_core::gpu::gr_golden::GlobalCtxBuffers)> {
    let inst = GOLDEN_SCRATCH_INST.load(Ordering::Acquire);
    if inst == 0 {
        return None;
    }
    Some((
        inst,
        nv_rs_core::gpu::gr_golden::GlobalCtxBuffers {
            bundle_cb_va: GOLDEN_BUNDLE_CB_VA,
            bundle_cb_size: GOLDEN_BUNDLE_CB_SIZE,
            pagepool_va: GOLDEN_PAGEPOOL_VA,
            attrib_cb_va: GOLDEN_ATTRIB_CB_VA,
            attrib_cb_size: GOLDEN_ATTRIB_CB_SIZE,
        },
    ))
}

static mut FAULT_BATCH_SCRATCH: [CoalescedFault; 32] = [CoalescedFault::empty(); 32];

static COLD_IRQ_HANDLE: AtomicPtr<c_void> = AtomicPtr::new(core::ptr::null_mut());

pub(crate) fn set_cold_irq_handle(handle: *mut c_void) {
    COLD_IRQ_HANDLE.store(handle, Ordering::Release);
}

unsafe extern "C" fn live_irq_mask(ctx: *mut c_void) -> i32 {
    if ctx.is_null() {
        return -22;
    }
    let eng = &mut *ctx.cast::<LiveEngine>();
    eng.irq_armed = false;
    if !eng.pci.is_null() {
        let _ = StormGuardedServicer::mask_all(eng);
    }
    0
}

unsafe extern "C" fn live_irq_unmask(ctx: *mut c_void) -> i32 {
    if ctx.is_null() {
        return -22;
    }
    let eng = &mut *ctx.cast::<LiveEngine>();
    if eng.pci.is_null() || eng.irq_servicer.active_mask == 0 || eng.irq_servicer.stuck_mask != 0 {
        return -5;
    }
    eng.wr32(u64::from(XVE_EOI), 0);
    eng.wr32(u64::from(PMC_INTR_EN_SET_0), eng.irq_servicer.active_mask);
    eng.irq_armed = true;
    0
}

unsafe extern "C" fn live_irq_top(ctx: *mut c_void, _vector: u32) -> u32 {
    if ctx.is_null() {
        return NONE;
    }
    let eng = &mut *ctx.cast::<LiveEngine>();
    if eng.irq_top_half() {
        WAKE_THREAD
    } else {
        NONE
    }
}

unsafe extern "C" fn live_irq_thread(ctx: *mut c_void, _vector: u32) {
    if ctx.is_null() {
        return;
    }
    let eng = &mut *ctx.cast::<LiveEngine>();
    eng.irq_thread_service();
}

static LIVE_IRQ_OPS: IrqCallbacks = IrqCallbacks {
    mask: live_irq_mask,
    unmask: live_irq_unmask,
    top: live_irq_top,
    thread: live_irq_thread,
};

const NOTE_GOLDEN: u32 = 0x474f_0001;
const NOTE_GOLDEN_STEP: u32 = 0x474f_0002;
const NOTE_GOLDEN_MB0: u32 = 0x474f_0003;
const NOTE_GOLDEN_STAT: u32 = 0x474f_0004;
const NOTE_IRQ_SERVICED: u32 = 0x4952_0001;
const NOTE_IRQ_STORM: u32 = 0x4952_0002;

// --- identity capture (MiniMax.md 4I.0k) -------------------------------------
//
// One prefix that no other emitter in this tree writes: `code` is
// `IDENT_BASE | kind << 8 | field`, `value` is that field's 32-bit payload.
//
// The capture this replaces emitted from `FifoMemory::configure()` and from the
// `uvm_rl_entries` loop. Neither is driven by the RM channel path on GM107, and
// both reused prefixes that pre-existing emitters already write, so the run
// produced no identity record and nothing in the log could say why.
//
// Every note below is a kernel log line: no MMIO, no aperture access, no
// register read, and no change to any hardware sequence.
const IDENT_BASE: u32 = 0x4d57_0000;
const IDENT_MAGIC: u32 = 0x1d0e_0001;

const IDENT_KIND_MARKER: u32 = 0x00;
const IDENT_KIND_INSTANCE: u32 = 0x01;
const IDENT_KIND_RL_BEGIN: u32 = 0x02;
const IDENT_KIND_RL_GROUP: u32 = 0x03;
const IDENT_KIND_RL_CHANNEL: u32 = 0x04;
const IDENT_KIND_RL_SUBMIT: u32 = 0x05;
const IDENT_KIND_USERD: u32 = 0x06;
const IDENT_KIND_RAW_WORD: u32 = 0x07;
const IDENT_KIND_BIND: u32 = 0x08;

// First-call census: one note the first time each instrumented method runs, so
// a run that produced no record still says which path was never reached.
const IDENT_PATH_INSTANCE_ALLOC: u32 = 0;
const IDENT_PATH_INSTANCE_BEGIN: u32 = 1;
const IDENT_PATH_INSTANCE_END: u32 = 2;
const IDENT_PATH_INSTANCE_ZERO: u32 = 3;
const IDENT_PATH_INSTANCE_WRITE: u32 = 4;
const IDENT_PATH_INSTANCE_WRITE64: u32 = 5;
const IDENT_PATH_INSTANCE_MODIFY: u32 = 6;
const IDENT_PATH_BIND: u32 = 7;
const IDENT_PATH_RL_BEGIN: u32 = 8;
const IDENT_PATH_RL_GROUP: u32 = 9;
const IDENT_PATH_RL_CHANNEL: u32 = 10;
const IDENT_PATH_RL_SUBMIT: u32 = 11;
const IDENT_PATH_USERD_APERTURE: u32 = 12;
const IDENT_PATH_USERD_CLEAR: u32 = 13;
const IDENT_PATH_GM107_USERD: u32 = 14;
const IDENT_PATH_CLAIM_USERD: u32 = 15;

// USERD record `source` field.
const IDENT_USERD_APERTURE: u32 = 0;
const IDENT_USERD_CLEAR: u32 = 1;
const IDENT_USERD_GM107: u32 = 2;

// Runlist record `outcome` field.
const IDENT_OUTCOME_WRITTEN: u32 = 0;
const IDENT_OUTCOME_SKIPPED: u32 = 1;
const IDENT_OUTCOME_REJECTED: u32 = 2;
const IDENT_OUTCOME_INVALID_STATE: u32 = 3;
const IDENT_OUTCOME_TIMEOUT: u32 = 4;

const MMU_INVALIDATE_PDB_REG: u64 = 0x10_0cb8;
const MMU_INVALIDATE_REG: u64 = 0x10_0cbc;
const MMU_INVALIDATE_UPPER_REG: u64 = 0x10_0cec;
const GOLDEN_BUNDLE_CB_VA: u64 = 0x1_0000_6000;
const GOLDEN_BUNDLE_CB_SIZE: u32 = 0x3000;
const GOLDEN_PAGEPOOL_VA: u64 = 0x1_0020_0000;
const GOLDEN_PAGEPOOL_SIZE: u64 = 0x2_0000;
const GOLDEN_CTX_VA: u64 = 0x1_0040_0000;
const GOLDEN_ATTRIB_CB_VA: u64 = 0x1_0100_0000;
const GOLDEN_ATTRIB_CB_SIZE: u32 = 0x98_2c00;

const PRAMIN_WIN_REG: u64 = 0x1700;
const PRAMIN_BASE: u64 = 0x70_0000;
const BUS_FLUSH_REG: u64 = 0x7_0000;
const TIMER_LO_REG: u64 = 0x9400;
const TIMER_HI_REG: u64 = 0x9410;
const CCSR_BASE: u64 = 0x80_0000;
const RUNLIST_BASE_REG: u64 = 0x2270;
const RUNLIST_SUBMIT_REG: u64 = 0x2274;
const SCHED_DISABLE_REG: u64 = 0x2630;
/// Phase 1 diagnosis (Claude, 2026-12-04): print 0x4d4a000{0,1,2} breadcrumbs in the
/// interrupt-service path on Maxwell. Logging only; no register access changes.
const GM107_DIAG_SERVICE_BREADCRUMBS: bool = true;
/// Phase 1 diagnosis: `true` applies every stock GM107 FIFO write except the 0x2a04
/// period (single-variable split). Not stock behavior; `false` keeps stock L304950.
const GM107_DIAG_KEEP_FB_TIMEOUT: bool = true;
/// The section 4L baseline is `false`; the floorsweep trial build is `true`.
const GM107_FLOORSWEEP: bool = true;
const TSG_PREEMPT_REG: u64 = 0x2634;
const RUNLIST_PREEMPT_REG: u64 = 0x2638;
const MAX_RUNLISTS: usize = 16;
const RUNLIST_BYTES: u64 = 0x2_0000;

/// Per-TSG runlist tracking entry for clean preemption/teardown without a 64-TSG cap.
#[derive(Clone, Copy)]
pub struct TsgTrack {
    pub tsg_id: u32,
    pub runlist: u8,
}

/// GM107 residency bookkeeping (Claude.md §19). Fixed size: an overflow refuses
/// every directory release until the engine is reset.
#[derive(Clone, Copy)]
struct Gm107Residency {
    resident: [Option<u32>; 16],
    overflow: bool,
    last_group: Option<(u32, u32)>,
}

impl Gm107Residency {
    const EMPTY: Self = Self { resident: [None; 16], overflow: false, last_group: None };
}

/// Iterations of the 1 us residency polls (each also reads the CCSR and PBDMA words).
const GM107_RESIDENCY_POLLS: u32 = 20_000;
/// Bring-up note prefix of the residency checks (0x4d57/0x4d58 are identity notes).
const NOTE_GM107_RESIDENCY: u32 = 0x4d59_0000;

/// Per-TSG copy of the golden GR MAIN context buffer in VRAM (`_nv033210rm`).
#[derive(Clone, Copy)]
pub struct TsgGrCtx {
    pub active: bool,
    pub group_id: u32,
    pub vram: u64,
    allocated_bytes: u64,
    mapped_context: Option<(u64, u64)>,
}

/// One GV100 hardware P2P peer slot (`peer_id` in `0..8`, NVLink HSHUB or PCIe Mailbox).
#[derive(Clone, Copy)]
pub struct P2pPeerSlot {
    pub remote_gpu_id: u32,
    pub remote_peer_id: u8,
    pub refcount: u32,
    pub is_nvlink: bool,
    /// The hardware link (GP100/GV100 PCIe P2P Mailbox, or the GV100 NVLink
    /// HSHUB peer) is programmed. Maxwell and Pascal have neither, so there the
    /// slot only carries the peer aperture id that goes into the page-table
    /// entry and this stays false.
    pub hw_linked: bool,
}

impl P2pPeerSlot {
    pub const fn empty() -> Self {
        Self {
            remote_gpu_id: 0,
            remote_peer_id: 0,
            refcount: 0,
            is_nvlink: false,
            hw_linked: false,
        }
    }
}

/// Active hardware architecture HAL mode for one `LiveEngine` instance.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EngineArchMode {
    Maxwell(ChipId),
    Pascal(ChipId),
    VoltaGv100,
    #[allow(dead_code)]
    GspRm(ArchFamily),
}

impl EngineArchMode {
    pub const fn is_legacy_8b_runlist(self) -> bool {
        matches!(self, Self::Maxwell(_) | Self::Pascal(_))
    }

    pub const fn is_maxwell(self) -> bool {
        matches!(self, Self::Maxwell(_))
    }

    pub const fn is_pascal(self) -> bool {
        matches!(self, Self::Pascal(_))
    }
}

/// What a mapped GPU virtual-address range points at.
///
/// The cases are the MMU V1 page-table apertures plus one semantic case that
/// names the peer-GPU traffic explicitly, because that is where the address
/// semantics differ from ordinary host memory.
///
/// `PeerWindow` is the mechanism the m10dis reference uses for working
/// GM107 <-> GM107 traffic on driver 580.178.04: the entry is built with the
/// system-memory aperture and the address is the switch window that the PEX8747
/// translates to the peer's BAR1. With the PEX8747 ACS redirect bits cleared
/// the switch turns that transaction around locally instead of sending it to
/// the root complex.
/// See `analysis/closed-driver-580/peer-p2p-recovery.md`.
///
/// Defined in `nv_rs_core` so the guest test harness, which compiles the FFI
/// node without this engine, sees the same type.
pub use nv_rs_core::gpu::legacy_hal::MapTarget;

/// Engine-owned copies of the selected firmware records. The decoded catalog
/// belongs to adapter startup; a compute object can outlive its caller.
struct Gm107EngineTables {
    bundle: KernelVec<[u8; 8]>,
    context: KernelVec<[u8; 12]>,
    methods: KernelVec<[u8; 8]>,
}

impl Gm107EngineTables {
    fn copy_from(tables: nv_rs_core::gpu::gr_netlist::Gm107ContextTables<'_>) -> Option<Self> {
        fn append<T: Copy>(storage: &mut KernelVec<T>, records: &[T]) -> Option<()> {
            for record in records {
                storage.push(*record)?;
            }
            Some(())
        }
        let mut owned = Self {
            bundle: KernelVec::new(),
            context: KernelVec::new(),
            methods: KernelVec::new(),
        };
        append(&mut owned.bundle, tables.bundle)?;
        append(&mut owned.context, tables.context)?;
        append(&mut owned.methods, tables.methods)?;
        Some(owned)
    }

    fn view(&self) -> nv_rs_core::gpu::gr_netlist::Gm107ContextTables<'_> {
        nv_rs_core::gpu::gr_netlist::Gm107ContextTables {
            bundle: self.bundle.as_slice(),
            context: self.context.as_slice(),
            methods: self.methods.as_slice(),
        }
    }
}

impl Drop for Gm107EngineTables {
    fn drop(&mut self) {
        self.bundle.clear_and_free();
        self.context.clear_and_free();
        self.methods.clear_and_free();
    }
}

/// Live hardware state of one initialized GPU behind the RM API node.
pub struct LiveEngine {
    pub active: bool,
    pub gpu_id: u32,
    pub pci: *mut c_void,
    pub arch_mode: EngineArchMode,
    pub bar1_identity_base: u64,
    pub num_channels: u32,
    /// Top-down internal VRAM allocator (instance blocks, dummy page, runlists).
    gm107_page_owners: [u64; 256],
    gm107_fifo_settings: Option<nv_rs_core::fifo::gm107::FifoSettings>,
    gm107_floorsweep: nv_rs_core::fifo::gm107::FloorsweepState,
    gm107_owned_ce_bits: u32,
    gm107_userd_binding: Option<nv_rs_core::mmu::gm107_bar1::UserdBinding>,
    gm107_userd_tables: Option<nv_rs_core::gpu::legacy_activation::UserdTables>,
    gm107_context_tables: Option<Gm107EngineTables>,
    gm107_golden_backing: Option<nv_rs_core::gpu::legacy_activation::Gm107GoldenBacking>,
    // Set before the first bind attempt. An interrupted firmware command may
    // still own the allocation even when the caller saw an error.
    gm107_generation_attempted: bool,
    gm107_tlb_observed: u8,
    // Scheduled test channels, identified by hardware channel and runlist.
    gm107_sample_channels: [Option<(u32, u32)>; 16],
    gm107_queue_samples: u8,
    gm107_scratch_may_be_current: bool,
    // Reserved image destination; gr_ctx_vram is published only after a verified save.
    gm107_image_destination: Option<u64>,
    pub vram_cursor: u64,
    pub vram_floor: u64,
    pub dummy_page: u64,
    /// Lazily-allocated GV100 MMU v2 root page directory (`PDE3`) for the RM-managed
    /// default VA space (used by `libnvcuvid.so.1` / `libnvidia-encode.so.1` channels).
    pub rm_default_pdb: u64,
    /// Two alternating runlist VRAM buffers per runlist `[runlist][buf_idx]`.
    pub runlist_bufs: [[u64; 2]; MAX_RUNLISTS],
    pub runlist_flip: [u8; MAX_RUNLISTS],
    pub runlist_active: u32,
    pub runlist_write_pos: u32,
    pub runlist_entries: u32,
    /// Active PRAMIN window saved value during `instance_begin`..`instance_end`.
    pub saved_pramin: u32,
    pub pramin_depth: u32,
    /// FECS-queried context buffer sizes (MAIN, PATCH, PM, etc.).
    pub gr_ctx_sizes: [ContextBuffer; CONTEXT_BUFFERS],
    /// The video region the node carried before this engine's activation
    /// replaced it. The legacy teardown restores it, so that the teardown
    /// removes exactly what the activation published.
    pub previous_video: nv_rs_core::gpu::legacy_activation::VideoPublication,
    pub gr_ctx_count: usize,
    /// Backing VRAM physical address of the immutable FECS-saved golden GR context image.
    pub gr_ctx_vram: u64,
    /// Per-TSG copies of the golden GR MAIN context buffer so concurrent processes/contexts
    /// never clobber each other's PGRAPH context state.
    pub tsg_gr_ctxs: KernelVec<TsgGrCtx>,
    /// Backing VRAM physical addresses of the global GR circular buffers
    /// (`BUNDLE_CB`, `PAGEPOOL`, `ATTRIBUTE_CB`) mapped into every GR channel VA space.
    pub bundle_cb_phys: u64,
    pub pagepool_phys: u64,
    pub attrib_cb_phys: u64,
    /// Tracking state for clean preemption/unbind on `deactivate()` (unbounded TSG/ChIDs).
    pub used_runlists: u32,
    pub tracked_tsgs: KernelVec<TsgTrack>,
    pub tracked_channels: KernelVec<u32>,
    /// GM107 channels `unbind` kept bound because the host still held them, the
    /// channel -> TSG map learned from the graphics runlist, and the group header
    /// of the runlist pass being written (Claude.md §19).
    gm107_residency: Gm107Residency,
    gm107_chan_tsg: KernelVec<(u32, u32)>,
    /// Storm-guarded PGRAPH-only (`0x1000`) IRQ servicer (armed only when `live_pci_irq=1`).
    pub irq_servicer: StormGuardedServicer,
    pub irq_armed: bool,
    pub irq_handle: *mut c_void,
    /// GV100 hardware replayable MMU fault buffer ring (`0x100e38..0x100e48`).
    pub fault_ring: ReplayableFaultRing,
    pub fault_ring_phys: u64,
    pub fault_ring_cpu: *mut c_void,
    pub fault_ring_entries: u32,
    /// Persistent kernel UVM CE channel entries per runlist so RM user runlist
    /// rebuilds (`runlist_begin`) preserve stock `nvidia-uvm.ko`'s paging channels.
    pub uvm_rl_entries: [KernelVec<(u16, u16, u64, u64)>; MAX_RUNLISTS],
    /// GV100 hardware PCIe P2P Mailbox / NVLink HSHUB peer table (`0..8`).
    pub p2p_peers: [P2pPeerSlot; 8],
    /// GV100 NVLink 2.0 MINION ready flag, one-time PHY/PLL init flag, and per-link peer topology.
    pub nvlink_ready: bool,
    pub nvlink_phy_init_done: bool,
    pub nvlink_links: [nv_rs_core::gpu::nvlink::NvlinkLiveLinkInfo; 6],
    /// MIG / SMC partition manager (`KMIGMGR`: disabled on GV100/Maxwell/Pascal, enabled on Ampere+).
    pub mig_mgr: KernelMigManager,
    /// Dynamic PMU clock/P-state, power, thermal, and fan control loop state.
    pub clock_perf: ClockPerfTable,
    pub power_policy: PowerPolicyState,
    pub thermal_policy: ThermalPolicyState,
    pub fan_policy: FanPolicyState,
    pub last_pmu_rpc: [u8; 16],
    pub last_throttle: ThermalThrottleLevel,

    /// Identity-capture state (MiniMax.md 4I.0k). Diagnostics only: read and
    /// written by the note helpers below, and it changes no hardware sequence.
    ident_marker: AtomicU32,
    ident_paths: AtomicU32,
    ident_userd_budget: AtomicU32,
    ident_seq: u32,
    ident_raw_budget: u32,
    ident_outcome: u32,
    ident_depth: u32,
    ident_addr: u64,
    ident_aperture: u32,
    ident_phase: u32,
    ident_digest: u32,
    ident_writes: u32,
    ident_zero_bytes: u32,
}

impl LiveEngine {
    pub const fn new() -> Self {
        Self {
            active: false,
            gpu_id: 0,
            pci: core::ptr::null_mut(),
            arch_mode: EngineArchMode::VoltaGv100,
            bar1_identity_base: 0,
            num_channels: 0x1000,
            gm107_userd_tables: None,
            gm107_context_tables: None,
            gm107_golden_backing: None,
            gm107_image_destination: None,
            gm107_generation_attempted: false,
            gm107_tlb_observed: 0,
            gm107_sample_channels: [None; 16],
            gm107_queue_samples: 0,
            gm107_scratch_may_be_current: false,
            gm107_page_owners: [0; 256],
            gm107_fifo_settings: None,
            gm107_floorsweep: nv_rs_core::fifo::gm107::FloorsweepState::new(),
            gm107_owned_ce_bits: 0,
            gm107_userd_binding: None,
            vram_cursor: 0x7_fd00_0000,
            vram_floor: 0x7_e000_0000,
            dummy_page: 0,
            rm_default_pdb: 0,
            runlist_bufs: [[0; 2]; MAX_RUNLISTS],
            runlist_flip: [0; MAX_RUNLISTS],
            runlist_active: 0,
            runlist_write_pos: 0,
            runlist_entries: 0,
            ident_marker: AtomicU32::new(0),
            ident_paths: AtomicU32::new(0),
            ident_userd_budget: AtomicU32::new(64),
            ident_seq: 0,
            ident_raw_budget: 256,
            ident_outcome: 0,
            ident_depth: 0,
            ident_addr: 0,
            ident_aperture: 0,
            ident_phase: 0,
            ident_digest: 0,
            ident_writes: 0,
            ident_zero_bytes: 0,
            saved_pramin: 0,
            pramin_depth: 0,
            gr_ctx_sizes: [ContextBuffer {
                size: 0,
                alignment: 0,
            }; CONTEXT_BUFFERS],
            gr_ctx_count: 0,
            gr_ctx_vram: 0,
            previous_video: nv_rs_core::gpu::legacy_activation::VideoPublication::new(None),
            tsg_gr_ctxs: KernelVec::new(),
            bundle_cb_phys: 0,
            pagepool_phys: 0,
            attrib_cb_phys: 0,
            used_runlists: 0,
            tracked_tsgs: KernelVec::new(),
            tracked_channels: KernelVec::new(),
            gm107_residency: Gm107Residency::EMPTY,
            gm107_chan_tsg: KernelVec::new(),
            irq_servicer: StormGuardedServicer::new(PMC_BIT_PGRAPH),
            irq_armed: false,
            irq_handle: core::ptr::null_mut(),
            fault_ring: ReplayableFaultRing::new(),
            fault_ring_phys: 0,
            fault_ring_cpu: core::ptr::null_mut(),
            fault_ring_entries: 0,
            uvm_rl_entries: [const { KernelVec::new() }; MAX_RUNLISTS],
            p2p_peers: [P2pPeerSlot::empty(); 8],
            nvlink_ready: false,
            nvlink_phy_init_done: false,
            nvlink_links: [nv_rs_core::gpu::nvlink::NvlinkLiveLinkInfo {
                active: false,
                remote_gpu_id: 0,
                remote_link: 0,
            }; 6],
            mig_mgr: KernelMigManager::gv100_disabled(),
            clock_perf: ClockPerfTable::gv100_default(),
            power_policy: PowerPolicyState::gv100_default(),
            thermal_policy: ThermalPolicyState::gv100_default(),
            fan_policy: FanPolicyState::passive_board(),
            last_pmu_rpc: [0; 16],
            last_throttle: ThermalThrottleLevel::Nominal,
        }
    }

    fn record_channel(&mut self, channel: u32) {
        if !self.tracked_channels.as_slice().contains(&channel) {
            let _ = self.tracked_channels.push(channel);
        }
    }

    fn record_tsg(&mut self, tsg_id: u32, runlist: u8) {
        for slot in self.tracked_tsgs.iter_mut() {
            if slot.tsg_id == tsg_id {
                slot.runlist = runlist;
                return;
            }
        }
        let _ = self.tracked_tsgs.push(TsgTrack { tsg_id, runlist });
    }

    // --- identity capture (MiniMax.md 4I.0k) --------------------------------

    /// One identity note. A kernel log line only: no MMIO, no aperture access.
    #[inline]
    fn ident_note(&self, kind: u32, field: u32, value: u32) {
        if self.pci.is_null() {
            return;
        }
        // The build marker goes out with the first note of the run, so a log
        // that carries records also proves which module produced them.
        if self.ident_marker.load(Ordering::Relaxed) == 0
            && self
                .ident_marker
                .compare_exchange(0, 1, Ordering::Relaxed, Ordering::Relaxed)
                .is_ok()
        {
            unsafe {
                nv_rs_bringup_note(
                    self.pci,
                    IDENT_BASE | (IDENT_KIND_MARKER << 8),
                    IDENT_MAGIC,
                );
            }
        }
        unsafe {
            nv_rs_bringup_note(self.pci, IDENT_BASE | (kind << 8) | field, value);
        }
    }

    /// First-call census for one instrumented method.
    #[inline]
    fn ident_hit(&self, path: u32, arg: u32) {
        let mask = 1u32 << (path & 31);
        if (self.ident_paths.fetch_or(mask, Ordering::Relaxed) & mask) == 0 {
            self.ident_note(IDENT_KIND_MARKER, 0x01 + (path & 31), arg);
        }
    }

    #[inline]
    fn ident_next_seq(&mut self) -> u32 {
        self.ident_seq = self.ident_seq.wrapping_add(1);
        self.ident_seq
    }

    /// FNV-1a over the four bytes of `word`, in order. Scalar only: the module
    /// checker rejects SIMD and x87 registers in this object.
    #[inline]
    fn ident_fnv(hash: u32, word: u32) -> u32 {
        let mut h = hash;
        let mut i = 0;
        while i < 4 {
            h = (h ^ ((word >> (8 * i)) & 0xff)).wrapping_mul(0x0100_0193);
            i += 1;
        }
        h
    }

    #[inline]
    fn ident_aperture_code(aperture: Aperture) -> u32 {
        match aperture {
            Aperture::Video => 0,
            Aperture::SystemCoherent => 2,
            Aperture::SystemNoncoherent => 3,
        }
    }

    #[inline]
    fn ident_phase_code(phase: Phase) -> u32 {
        match phase {
            Phase::Directory => 0,
            Phase::Ramfc => 1,
            Phase::Userd => 2,
        }
    }

    /// The single choke point for runlist-buffer content, on every arch mode.
    /// It emits the word that actually reaches PRAMIN together with its offset
    /// inside the buffer, so the raw runlist words are recorded evidence rather
    /// than a re-derivation from the encoder's inputs.
    #[inline]
    fn runlist_word(&mut self, buf: u64, offset: u32, val: u32) {
        self.pramin_write32(buf + u64::from(offset), val);
        if self.ident_raw_budget == 0 {
            return;
        }
        self.ident_raw_budget -= 1;
        self.ident_note(IDENT_KIND_RAW_WORD, 0x00, offset);
        self.ident_note(IDENT_KIND_RAW_WORD, 0x01, val);
        self.ident_note(IDENT_KIND_RAW_WORD, 0x02, self.runlist_active);
        self.ident_note(IDENT_KIND_RAW_WORD, 0x03, self.runlist_entries);
    }

    /// One USERD record. `aperture` is `None` when this accessor cannot resolve
    /// one; the fields then read `0xffff_ffff` rather than a plausible zero.
    fn ident_userd(&self, source: u32, id: u32, vram: u64, aperture: Option<u64>, bytes: u32) {
        if self
            .ident_userd_budget
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |v| v.checked_sub(1))
            .is_err()
        {
            return;
        }
        let (aperture_lo, aperture_hi) = match aperture {
            Some(value) => (value as u32, (value >> 32) as u32),
            None => (u32::MAX, u32::MAX),
        };
        self.ident_note(IDENT_KIND_USERD, 0x00, id);
        self.ident_note(IDENT_KIND_USERD, 0x01, vram as u32);
        self.ident_note(IDENT_KIND_USERD, 0x02, (vram >> 32) as u32);
        self.ident_note(IDENT_KIND_USERD, 0x03, aperture_lo);
        self.ident_note(IDENT_KIND_USERD, 0x04, aperture_hi);
        self.ident_note(IDENT_KIND_USERD, 0x05, source);
        self.ident_note(IDENT_KIND_USERD, 0x06, bytes);
        self.ident_note(IDENT_KIND_USERD, 0x07, id);
    }

    /// `runlist_group`'s hardware sequence, with the outcome recorded for the
    /// wrapper. Every path sets `ident_outcome` before returning.
    fn runlist_group_inner(&mut self, gpu: u32, header: [u32; 4]) -> NvStatus {
        let tsg_id = header[2] & 0xfff;
        let active_rl = self.runlist_active as u8;
        self.record_tsg(tsg_id, active_rl);
        let rl = self.runlist_active as usize;
        let buf = self.runlist_bufs[rl][usize::from(self.runlist_flip[rl])];
        let pos = self.runlist_write_pos;
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            // GM107 stock emits group headers only on the graphics runlist.
            // Dedicated copy channels still have software group membership.
            let Some(graphics_runlist) = self.engine_runlist(gpu, 1) else {
                self.ident_outcome = IDENT_OUTCOME_INVALID_STATE;
                return status::INVALID_STATE;
            };
            if self.runlist_active != graphics_runlist {
                self.ident_outcome = IDENT_OUTCOME_SKIPPED;
                return status::OK;
            }
            let Some(words) = legacy_fifo::gm107_group_entry(header) else {
                self.ident_outcome = IDENT_OUTCOME_REJECTED;
                return status::INVALID_ARGUMENT;
            };
            self.runlist_word(buf, pos, words[0]);
            self.runlist_word(buf, pos + 4, words[1]);
            self.runlist_write_pos += 8;
            self.runlist_entries += 1;
            self.ident_outcome = IDENT_OUTCOME_WRITTEN;
            self.gm107_residency.last_group = Some((tsg_id, self.runlist_active));
            return status::OK;
        } else if self.arch_mode.is_legacy_8b_runlist() {
            // Maxwell & Pascal (`_nv040406rm`): 8-byte TSG header entry.
            let tsg_len = ((header[0] >> 16) & 0xff) as u8;
            let ts_timeout = ((header[0] >> 8) & 0xf) as u8;
            let ts_scale = ((header[0] >> 12) & 0xf) as u8;
            let v1 = legacy_fifo::encode_runlist_tsg_v1(tsg_id, tsg_len, ts_scale, ts_timeout);
            self.runlist_word(buf, pos, v1[0]);
            self.runlist_word(buf, pos + 4, v1[1]);
            self.runlist_write_pos += 8;
            self.runlist_entries += 1;
            self.ident_outcome = IDENT_OUTCOME_WRITTEN;
            return status::OK;
        }
        for (i, &w) in header.iter().enumerate() {
            self.runlist_word(buf, pos + 4 * (i as u32), w);
        }
        self.runlist_write_pos += 16;
        self.runlist_entries += 1;
        self.ident_outcome = IDENT_OUTCOME_WRITTEN;
        status::OK
    }

    /// `runlist_channel`'s hardware sequence, with the outcome recorded for the
    /// wrapper. Every path sets `ident_outcome` before returning.
    fn runlist_channel_inner(&mut self, entry: [u32; 4]) -> NvStatus {
        let rl = self.runlist_active as usize;
        let buf = self.runlist_bufs[rl][usize::from(self.runlist_flip[rl])];
        let pos = self.runlist_write_pos;
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            let Some(words) = legacy_fifo::gm107_channel_entry(entry) else {
                self.ident_outcome = IDENT_OUTCOME_REJECTED;
                return status::INVALID_ARGUMENT;
            };
            if let Some((tsg, rl)) = self.gm107_residency.last_group {
                if rl == self.runlist_active {
                    self.gm107_map_channel(words[0] & 0xfff, tsg);
                }
            }
            let identity = Some((words[0], self.runlist_active));
            if !self.gm107_sample_channels.contains(&identity) {
                if let Some(slot) = self.gm107_sample_channels.iter_mut().find(|v| v.is_none()) {
                    *slot = identity;
                }
            }
            self.runlist_word(buf, pos, words[0]);
            self.runlist_word(buf, pos + 4, words[1]);
            self.runlist_write_pos += 8;
            self.runlist_entries += 1;
            self.ident_outcome = IDENT_OUTCOME_WRITTEN;
            return status::OK;
        } else if self.arch_mode.is_legacy_8b_runlist() {
            // Maxwell & Pascal (`_nv040406rm`): 8-byte CHID runlist entry.
            let chid = entry[0] & 0x0fff;
            let v1 = legacy_fifo::encode_runlist_channel_v1(chid);
            self.runlist_word(buf, pos, v1[0]);
            self.runlist_word(buf, pos + 4, v1[1]);
            self.runlist_write_pos += 8;
            self.runlist_entries += 1;
            self.ident_outcome = IDENT_OUTCOME_WRITTEN;
            return status::OK;
        }
        for (i, &w) in entry.iter().enumerate() {
            self.runlist_word(buf, pos + 4 * (i as u32), w);
        }
        self.runlist_write_pos += 16;
        self.runlist_entries += 1;
        self.ident_outcome = IDENT_OUTCOME_WRITTEN;
        status::OK
    }

    /// `userd_aperture`'s resolution, so the wrapper can record the result
    /// without changing what the accessor returns.
    fn userd_aperture_inner(&self, gpu: u32, id: u32, owner: u64, vram: u64) -> Option<u64> {
        if self.gpu_id != gpu || !self.active || self.gm107_userd_binding.is_none() || owner == 0
            || self.gm107_page_owners.get((id / 8) as usize) != Some(&owner) { return None }
        let (slot, aperture) = self.gm107_userd_tables?.channel_slot(id)?;
        (slot == vram).then_some(aperture)
    }

    // --- GM107 residency (Claude.md §19) -------------------------------------

    /// Element-wise reset: a whole-struct assignment lowers to a `memset` call
    /// through the GOT, which the kernel module loader rejects (same reason as the
    /// `p2p_peers` reset).
    fn gm107_reset_residency(&mut self) {
        for slot in self.gm107_residency.resident.iter_mut() {
            unsafe { core::ptr::write_volatile(slot, None) };
        }
        self.gm107_residency.overflow = false;
        self.gm107_residency.last_group = None;
    }

    fn gm107_map_channel(&mut self, chid: u32, tsg: u32) {
        if let Some(entry) = self.gm107_chan_tsg.iter_mut().find(|e| e.0 == chid) {
            entry.1 = tsg;
        } else {
            let _ = self.gm107_chan_tsg.push((chid, tsg));
        }
    }

    fn gm107_tsg_of(&self, chid: u32) -> Option<u32> {
        self.gm107_chan_tsg.iter().find(|e| e.0 == chid).map(|e| e.1)
    }

    fn gm107_pbdma_status(&self) -> [u32; residency::PBDMAS] {
        core::array::from_fn(|i| self.rd32(u64::from(residency::PBDMA_STATUS) + 4 * i as u64))
    }

    /// Reads only: CCSR channel word and the PBDMA status words.
    fn gm107_snapshot(&self, chid: u32) -> residency::Snapshot {
        residency::Snapshot {
            ccsr: self.rd32(u64::from(residency::CCSR_CHANNEL + residency::CCSR_STRIDE * chid)),
            pbdma_status: self.gm107_pbdma_status(),
        }
    }

    fn gm107_held(&self, chid: u32) -> bool {
        residency::channel_held(&self.gm107_snapshot(chid), chid, self.gm107_tsg_of(chid))
    }

    /// Polls until the host no longer holds `chid`. Reads only.
    fn gm107_wait_released(&self, chid: u32) -> bool {
        for _ in 0..GM107_RESIDENCY_POLLS {
            if !self.gm107_held(chid) {
                return true;
            }
            unsafe { nv_rs_os_busy_us(1) };
        }
        !self.gm107_held(chid)
    }

    /// One note per register of a held channel. Code `0x4d59_k000 | chid`, where
    /// nibble k is `5 * (event - 1) + register + 1`: event 1 = `channel_idle`,
    /// 2 = `unbind`; register 0 = CCSR channel, 1..=2 = PBDMA 0/1 status,
    /// 3..=4 = PBDMA 0/1 channel. k = 0xf is a refused release (value = root >> 12).
    fn gm107_note_held(&self, event: u32, chid: u32) {
        let s = self.gm107_snapshot(chid);
        let note = |register: u32, value: u32| {
            let kind = 5 * (event - 1) + register + 1;
            unsafe { nv_rs_bringup_note(self.pci, NOTE_GM107_RESIDENCY | kind << 12 | (chid & 0xfff), value) };
        };
        note(0, s.ccsr);
        for i in 0..residency::PBDMAS {
            note(1 + i as u32, s.pbdma_status[i]);
            note(3 + i as u32, self.rd32(u64::from(residency::PBDMA_CHANNEL + residency::PBDMA_STRIDE * i as u32)));
        }
    }

    fn gm107_keep_resident(&mut self, chid: u32) {
        let r = &mut self.gm107_residency;
        if r.resident.contains(&Some(chid)) {
            return;
        }
        match r.resident.iter_mut().find(|slot| slot.is_none()) {
            Some(slot) => *slot = Some(chid),
            None => r.overflow = true,
        }
    }

    /// The refuse-release condition of `gm107_retire_directory` (§19.4 item 5).
    fn gm107_refuse_release(&self) -> bool {
        let r = &self.gm107_residency;
        let resident_held = r.overflow || r.resident.iter().flatten().any(|&c| self.gm107_held(c));
        let pbdma = self.gm107_pbdma_status();
        let mut channels = self.tracked_channels.iter().map(|&ch| {
            (
                ch,
                self.gm107_tsg_of(ch),
                self.rd32(u64::from(residency::CCSR_INSTANCE + residency::CCSR_STRIDE * ch)),
                self.rd32(u64::from(residency::CCSR_CHANNEL + residency::CCSR_STRIDE * ch)),
            )
        });
        residency::refuse_release(resident_held, &pbdma, &mut channels)
    }

    fn tsg_runlist_of(&self, tsg_id: u32) -> Option<u8> {
        self.tracked_tsgs
            .iter()
            .find(|t| t.tsg_id == tsg_id)
            .map(|t| t.runlist)
    }

    pub fn clear_and_free(&mut self) {
        self.tsg_gr_ctxs.clear_and_free();
        self.tracked_tsgs.clear_and_free();
        self.tracked_channels.clear_and_free();
        self.gm107_chan_tsg.clear_and_free();
        self.gm107_reset_residency();
        for rl in self.uvm_rl_entries.iter_mut() {
            rl.clear_and_free();
        }
    }

    /// Allocates a coherent 16 KiB sysmem ring and enables GV100 replayable MMU fault
    /// buffer queue 1 (`0x100e38..0x100e48`).
    #[inline(never)]
    pub fn enable_replayable_fault_buffer(&mut self) {
        if !self.active || self.pci.is_null() || self.fault_ring.enabled {
            return;
        }
        let mut phys = 0u64;
        let mut cpu: *mut c_void = core::ptr::null_mut();
        let mut entries = 0u32;
        if unsafe { nv_rs_uvm_alloc_fault_ring(&mut phys, &mut cpu, &mut entries) } != 0 {
            return;
        }
        let mut ring = self.fault_ring;
        if ring.enable(self, phys, entries, false).is_ok() {
            self.fault_ring = ring;
            self.fault_ring_phys = phys;
            self.fault_ring_cpu = cpu;
            self.fault_ring_entries = entries;
            unsafe { nv_rs_uvm_fault_poll_start() };
        } else {
            unsafe { nv_rs_uvm_free_fault_ring(cpu) };
        }
    }

    /// Disables replayable MMU fault buffer queue 1 and frees the ring backing memory.
    #[inline(never)]
    pub fn disable_replayable_fault_buffer(&mut self) {
        unsafe { nv_rs_uvm_fault_poll_stop() };
        if self.arch_mode.is_pascal() && !self.pci.is_null() {
            if let Ok(op) = mmu_v2_pascal::fault_intr_mmio(
                mmu_v2_pascal::PASCAL_FAULT_QUEUE_REPLAYABLE,
                false,
            ) {
                self.exec_legacy_mmio(op);
            }
            self.fault_ring.enabled = false;
        } else if self.fault_ring.enabled && !self.pci.is_null() {
            let mut ring = self.fault_ring;
            let _ = ring.disable(self);
            self.fault_ring = ring;
        } else {
            self.fault_ring.enabled = false;
        }
        if !self.fault_ring_cpu.is_null() {
            let cpu = self.fault_ring_cpu;
            self.fault_ring_cpu = core::ptr::null_mut();
            self.fault_ring_phys = 0;
            self.fault_ring_entries = 0;
            unsafe { nv_rs_uvm_free_fault_ring(cpu) };
        }
    }

    /// Services pending GV100 replayable MMU faults from the hardware ring.
    /// Caller must serialize with `nv_rs_uvm_lock`.
    #[inline(never)]
    pub fn service_replayable_faults(
        &mut self,
        mapper: &mut impl FaultPageMapper,
    ) -> Option<ServiceSummary> {
        if !self.active
            || self.pci.is_null()
            || !self.fault_ring.enabled
            || self.fault_ring_cpu.is_null()
            || self.fault_ring_entries == 0
        {
            return None;
        }
        let entries = unsafe {
            core::slice::from_raw_parts_mut(
                self.fault_ring_cpu.cast::<[u32; 8]>(),
                self.fault_ring_entries as usize,
            )
        };
        let mut ring = self.fault_ring;
        let pending = matches!(ring.has_pending_faults(self, entries), Ok(true));
        if !pending {
            self.fault_ring = ring;
            return None;
        }
        let scratch = unsafe { &mut *core::ptr::addr_of_mut!(FAULT_BATCH_SCRATCH) };
        let res = ring.service_batch(self, entries, scratch, mapper).ok();
        self.fault_ring = ring;
        res
    }

    /// Arms storm-guarded PGRAPH-only (`0x1000`) PCI interrupts when `live_pci_irq=1`.
    #[inline(never)]
    pub fn arm_pgraph_irq(&mut self) {
        if !self.active || self.pci.is_null() || !unsafe { nv_rs_live_pci_irq() } {
            return;
        }
        self.disarm_pgraph_irq();
        let mut servicer = StormGuardedServicer::new(PMC_BIT_PGRAPH);
        let _ = StormGuardedServicer::mask_all(self);
        let _ = servicer.thread_service(self);
        self.irq_servicer = servicer;
        if self.irq_servicer.active_mask != 0 && self.irq_servicer.stuck_mask == 0 {
            let raw = COLD_IRQ_HANDLE.load(Ordering::Acquire);
            if !raw.is_null() {
                let err = unsafe { nv_rs_irq_bind(raw, &LIVE_IRQ_OPS, (self as *mut Self).cast()) };
                // -EBUSY (-16) means already bound to this LiveEngine.
                if err == 0 || err == -16 {
                    self.irq_handle = raw;
                    let arm_err = unsafe { nv_rs_irq_arm(raw) };
                    if arm_err != 0 {
                        unsafe { nv_rs_bringup_note(self.pci, NOTE_IRQ_STORM, arm_err as u32) };
                        self.disarm_pgraph_irq();
                    }
                } else {
                    unsafe { nv_rs_bringup_note(self.pci, NOTE_IRQ_STORM, err as u32) };
                }
            }
        } else {
            unsafe { nv_rs_bringup_note(self.pci, NOTE_IRQ_STORM, self.irq_servicer.stuck_mask) };
        }
    }

    /// Disarms all PMC interrupts and quiesces the bound Linux IRQ handle before teardown.
    #[inline(never)]
    pub fn disarm_pgraph_irq(&mut self) {
        if !self.irq_handle.is_null() {
            let handle = self.irq_handle;
            self.irq_handle = core::ptr::null_mut();
            unsafe {
                let _ = nv_rs_irq_quiesce(handle);
            }
        }
        if self.irq_armed && !self.pci.is_null() {
            let _ = StormGuardedServicer::mask_all(self);
        }
        self.irq_armed = false;
    }

    /// Hardirq top-half entry for `StormGuardedServicer` (masks `0x1000` in `0x180`).
    #[inline(never)]
    pub fn irq_top_half(&mut self) -> bool {
        if !self.irq_armed || self.pci.is_null() {
            return false;
        }
        let servicer = self.irq_servicer;
        matches!(servicer.top_half(self), Ok(true))
    }

    /// Threaded bottom-half entry for `StormGuardedServicer` with storm-breaker telemetry.
    #[inline(never)]
    pub fn irq_thread_service(&mut self) {
        if !self.irq_armed || self.pci.is_null() {
            return;
        }
        let mut servicer = self.irq_servicer;
        if let Ok(outcome) = servicer.thread_service(self) {
            self.irq_servicer = servicer;
            if outcome.pgraph_serviced != 0 || outcome.sw_methods_serviced != 0 {
                unsafe { nv_rs_bringup_note(self.pci, NOTE_IRQ_SERVICED, outcome.pgraph_serviced) };
            }
            if outcome.stuck_mask != 0 {
                unsafe { nv_rs_bringup_note(self.pci, NOTE_IRQ_STORM, outcome.stuck_mask) };
                if self.irq_servicer.active_mask == 0 {
                    self.irq_armed = false;
                }
            }
        }
    }

    fn rd32(&self, offset: u64) -> u32 {
        let mut val = 0u32;
        if !self.pci.is_null() {
            unsafe {
                let _ = nv_rs_pci_read32(self.pci, offset, &mut val);
            }
        }
        val
    }

    fn wr32(&self, offset: u64, val: u32) {
        if !self.pci.is_null() {
            unsafe {
                let _ = nv_rs_pci_write32(self.pci, offset, val);
            }
        }
    }

    fn alloc_vram(&mut self, bytes: u64, align: u64) -> Option<u64> {
        let align = align.max(0x1000);
        let next = self.vram_cursor.checked_sub(bytes)? & !(align - 1);
        if next < self.vram_floor {
            return None;
        }
        self.vram_cursor = next;
        Some(next)
    }

    fn pramin_write32(&self, phys: u64, val: u32) {
        let saved = self.rd32(PRAMIN_WIN_REG);
        self.wr32(PRAMIN_WIN_REG, (phys >> 16) as u32);
        self.wr32(PRAMIN_BASE + (phys & 0xffff), val);
        self.wr32(PRAMIN_WIN_REG, saved);
    }

    fn pramin_read32(&self, phys: u64) -> u32 {
        let saved = self.rd32(PRAMIN_WIN_REG);
        self.wr32(PRAMIN_WIN_REG, (phys >> 16) as u32);
        let val = self.rd32(PRAMIN_BASE + (phys & 0xffff));
        self.wr32(PRAMIN_WIN_REG, saved);
        val
    }

    // Sample the two adjacent USERD indices in the driver's own verified VRAM
    // slab. The interrupt-service poll provides a bounded observation during
    // the workload even when CUDA never reaches channel destruction.
    #[inline(never)]
    fn observe_gm107_queue_positions(&mut self) {
        let Some(tables) = self.gm107_userd_tables else { return };
        if self.gm107_userd_binding.is_none() || self.gm107_queue_samples >= 32
            || self.gm107_sample_channels.iter().all(Option::is_none) { return }
        self.gm107_queue_samples += 1;
        // Pair the USERD indices with the live scheduler state on the same poll.
        // The two GM107 PBDMA map words select runlist 0 and runlists 1..5.
        unsafe { nv_rs_bringup_note(self.pci, 0x4d53_0000, u32::from(self.gm107_queue_samples)) };
        for (i, register) in [0x200u64, 0x2100, SCHED_DISABLE_REG, 0x2284, 0x22a4,
            0x2390, 0x2394, 0x3080, 0x3084, 0x2640, 0x800004, 0x800044].into_iter().enumerate() {
            let mut value = 0;
            let result = unsafe { nv_rs_pci_read32(self.pci, register, &mut value) };
            let tag = if result == 0 { 0x4d53_0010 } else { 0x4d53_0020 };
            unsafe { nv_rs_bringup_note(self.pci, tag + i as u32, if result == 0 { value } else { result as u32 }) };
        }
        // Read once before interrupt handling. Status and masks are left intact.
        if self.gm107_queue_samples == 1 {
            let mut io = Gm107Bar1Registers(self.pci);
            for address in [0x12d0, 0x2528, 0x2140, 0x26a4, 0x26ac, 0x2a04,
                0x4012c, 0x4212c, 0x40108, 0x42108, 0x40148, 0x42148,
                0x40058, 0x42058, 0x4005c, 0x4205c, 0x4013c, 0x4213c,
                0x4010c, 0x4210c, 0x4014c, 0x4214c] {
                match io.read32(address) {
                    Ok(word) => unsafe { nv_rs_bringup_note(self.pci, 0x6f00_0000 | address, word) },
                    Err(err) => unsafe { nv_rs_bringup_note(self.pci, 0x6e00_0000 | address, err.0) },
                }
            }
        }
        // RM 580.178.04 _nv028075rm and _nv027896rm use the same unit
        // stride. Bracket GP_BASE with CHANNEL to flag a context switch
        // between the reads. Only sample the two PTOP-mapped M10 runqueues.
        if self.gm107_queue_samples <= 6 {
            for unit in 0..2u32 {
                let mut io = Gm107Bar1Registers(self.pci);
                let stride = unit * 0x2000;
                for (i, address) in [0x40120, 0x40048, 0x40120].into_iter().enumerate() {
                    let tag = 0x4d50_0010 + 4 * unit + i as u32;
                    match io.read32(address + stride) {
                        Ok(word) => unsafe { nv_rs_bringup_note(self.pci, tag, word) },
                        Err(err) => unsafe { nv_rs_bringup_note(self.pci, tag + 0x20, err.0) },
                    }
                }
            }
        }
        for &(id, runlist) in self.gm107_sample_channels.iter().flatten() {
            let Some((slot, aperture)) = tables.channel_slot(id) else { continue };
            if self.gm107_page_owners.get((id / 8) as usize).copied().unwrap_or(0) == 0 { continue }
            let mut words = [0; 2];
            let mut index = 0;
            let ok = self.for_each_pramin_word(slot + u64::from(legacy_fifo::USERD_GP_GET_OFFSET), 8, |offset| {
                let rc = unsafe { nv_rs_pci_read32(self.pci, offset, &mut words[index]) };
                index += 1;
                rc == 0
            });
            let tag = (u32::from(self.gm107_queue_samples) << 16) | (runlist << 12) | id;
            unsafe {
                nv_rs_bringup_note(self.pci, 0x4d51_0001, tag);
                if ok && index == 2 {
                    nv_rs_bringup_note(self.pci, 0x4d51_0002, words[0]);
                    nv_rs_bringup_note(self.pci, 0x4d51_0003, words[1]);
                } else {
                    nv_rs_bringup_note(self.pci, 0x4d51_0004, index as u32);
                }
            }
            // Compare the same owned USERD words through the CPU-visible PCI
            // translation. Limit sampling to early polls before client cleanup.
            if matches!(id, 0 | 8) && self.gm107_queue_samples <= 6 && ok
                && index == 2 && words.iter().all(|word| word >> 16 != 0xbad0) {
                let page = aperture & !4095;
                let get = (aperture - page) + u64::from(legacy_fifo::USERD_GP_GET_OFFSET);
                unsafe {
                    let mut rc = nv_rs_pci_bar1_map(self.pci, page, 4096);
                    if rc == 0 {
                        for (i, offset) in [get, get + 4].into_iter().enumerate() {
                            let mut value = 0;
                            rc = nv_rs_pci_bar1_read32(self.pci, offset, &mut value);
                            if rc != 0 { break }
                            nv_rs_bringup_note(self.pci, 0x4d51_0005 + i as u32, value);
                        }
                        nv_rs_pci_bar1_unmap(self.pci);
                    }
                    if rc != 0 { nv_rs_bringup_note(self.pci, 0x4d51_0007, rc as u32); }
                }
            }
        }
    }

    // A failed access must never count as a zero word.
    fn verify_zeroed_vram(&self, base: u64, bytes: u64) -> bool {
        self.for_each_pramin_word(base, bytes, |offset| {
            let mut value = u32::MAX;
            (unsafe { nv_rs_pci_read32(self.pci, offset, &mut value) } == 0) && value == 0
        })
    }

    // Inspect the reported payload separately from the unused end of its last
    // mapped page. Counts are diagnostics; they cannot establish image validity.
    fn inspect_gm107_image(&self, base: u64, payload: u64) -> Option<(u32, u32)> {
        if payload == 0 || payload & 3 != 0 || payload > u64::from(u32::MAX) {
            return None;
        }
        let mut offset = 0u64;
        let mut payload_nonzero = 0;
        let mut padding_nonzero = 0;
        let ok = self.for_each_pramin_word(base, payload.next_multiple_of(4096), |port| {
            let mut value = 0;
            if unsafe { nv_rs_pci_read32(self.pci, port, &mut value) } != 0 {
                return false;
            }
            if value != 0 {
                if offset < payload {
                    payload_nonzero += 1;
                } else {
                    padding_nonzero += 1;
                }
            }
            offset += 4;
            true
        });
        ok.then_some((payload_nonzero, padding_nonzero))
    }

    /// Generate the private image once. A failed bind/program/save is terminal
    /// for this activation because firmware may still hold the instance.
    #[inline(never)]
    fn generate_gm107_private_image(&mut self) -> Result<(), NvStatus> {
        use nv_rs_core::gpu::gr_golden as gr;
        use nv_rs_core::gpu::legacy_activation::Gm107GoldenBacking as Backing;
        if self.gm107_generation_attempted {
            return Err(status::INVALID_STATE);
        }
        let backing = self.gm107_golden_backing.ok_or(status::INVALID_STATE)?;
        let image = self.gm107_image_destination.ok_or(status::INVALID_STATE)?;
        let bytes = self.gr_ctx_sizes[0].size;
        let buffers = gr::GlobalCtxBuffers {
            bundle_cb_va: backing.layout.bundle,
            bundle_cb_size: Backing::BUNDLE_BYTES as u32,
            pagepool_va: backing.layout.page_pool,
            attrib_cb_va: backing.layout.attributes,
            attrib_cb_size: backing.partitions.attribute_bytes(),
        };
        if backing.partitions.masks() != [0x15, 0xa] {
            return Err(status::INVALID_STATE);
        }
        let tables = self.gm107_context_tables.take().ok_or(status::INVALID_STATE)?;
        self.gm107_generation_attempted = true;
        let result = (|| {
            self.gm107_scratch_may_be_current = true;
            gr::gm107_bind_private_instance(self, backing.instance)?;
            unsafe { nv_rs_bringup_note(self.pci, 0x4d47_0020, 1) };
            // The stock header aliases refer to the first page of the image
            // before save. Initialize only the firmware's context control flag.
            if !self.for_each_pramin_word(image + 0x1c, 4, |port| {
                let mut flag = 0;
                unsafe {
                    nv_rs_pci_write32(self.pci, port, 1) == 0
                        && nv_rs_pci_read32(self.pci, port, &mut flag) == 0 && flag == 1
                }
            }) {
                return Err(status::INVALID_DATA);
            }
            self.gm107_flush_private_image()?;
            gr::program_gm107_bound_context(self, backing.instance, backing.partitions, &buffers, &tables.view())?;
            unsafe { nv_rs_bringup_note(self.pci, 0x4d47_0021, 1) };
            gr::gm107_save_and_release_private_instance(self, backing.instance)?;
            self.gm107_scratch_may_be_current = false;
            self.gm107_flush_private_image()?;
            let (body, padding) = self.inspect_gm107_image(image, bytes).ok_or(status::INVALID_STATE)?;
            unsafe {
                nv_rs_bringup_note(self.pci, 0x4d47_0022, body);
                nv_rs_bringup_note(self.pci, 0x4d47_0023, padding);
            }
            if body <= 1 || padding != 0 {
                return Err(status::INVALID_DATA);
            }
            Ok(())
        })();
        self.gm107_context_tables = Some(tables);
        result
    }

    fn gm107_flush_private_image(&self) -> Result<(), NvStatus> {
        let mut io = Gm107Bar1Registers(self.pci);
        io.write32(BUS_FLUSH_REG as u32, 1)?;
        for _ in 0..10_000 {
            let value = io.read32(BUS_FLUSH_REG as u32)?;
            if value == 0 { return Ok(()); }
            if nv_rs_core::gpu::legacy_hal::pre_gsp_boot::is_unposted_register(value) {
                return Err(status::INVALID_STATE);
            }
        }
        Err(nv_rs_core::gpu::gr_golden::TIMEOUT)
    }

    fn clear_owned_vram(&self, base: u64, bytes: u64) -> bool {
        self.for_each_pramin_word(base, bytes, |offset| {
            unsafe { nv_rs_pci_write32(self.pci, offset, 0) == 0 }
        })
    }

    // Always restore the original PRAMIN window, including on access failure.
    fn for_each_pramin_word(&self, base: u64, bytes: u64, mut visit: impl FnMut(u64) -> bool) -> bool {
        if self.pci.is_null() || bytes == 0 || (base | bytes) & 3 != 0 {
            return false;
        }
        let Some(end) = base.checked_add(bytes) else { return false };
        let mut saved = 0;
        unsafe {
            if nv_rs_pci_read32(self.pci, PRAMIN_WIN_REG, &mut saved) != 0 {
                return false;
            }
            let mut address = base;
            let mut selected = None;
            let mut ok = true;
            while address < end {
                let window = (address >> 16) as u32;
                if selected != Some(window) {
                    if nv_rs_pci_write32(self.pci, PRAMIN_WIN_REG, window) != 0 {
                        ok = false;
                        break;
                    }
                    selected = Some(window);
                }
                if !visit(PRAMIN_BASE + (address & 0xffff)) {
                    ok = false;
                    break;
                }
                address += 4;
            }
            nv_rs_pci_write32(self.pci, PRAMIN_WIN_REG, saved) == 0 && ok
        }
    }

    fn pramin_zero(&self, phys: u64, bytes: u64) {
        let saved = self.rd32(PRAMIN_WIN_REG);
        let mut off = 0u64;
        let mut cur_win = u32::MAX;
        while off < bytes {
            let addr = phys + off;
            let win = (addr >> 16) as u32;
            if win != cur_win {
                self.wr32(PRAMIN_WIN_REG, win);
                cur_win = win;
            }
            self.wr32(PRAMIN_BASE + (addr & 0xffff), 0);
            off += 4;
        }
        self.wr32(PRAMIN_WIN_REG, saved);
    }

    fn pramin_write64(&self, phys: u64, val: u64) {
        self.pramin_write32(phys, val as u32);
        self.pramin_write32(phys + 4, (val >> 32) as u32);
    }

    /// Copies `bytes` (4-byte aligned) of VRAM from `src` to `dst` via the BAR0 PRAMIN
    /// window in 256-byte chunks to minimize window switches while keeping stack tiny.
    #[inline(never)]
    /// Copy an engine-owned context image and verify every destination word
    /// before its group can become active.
    fn copy_context_image(&self, dst: u64, src: u64, bytes: u64) -> bool {
        if bytes == 0 || (dst | src | bytes) & 3 != 0
            || dst.checked_add(bytes).is_none() || src.checked_add(bytes).is_none()
            || dst.abs_diff(src) < bytes
        {
            return false;
        }
        let mut buffer = [0u32; 8];
        let mut offset = 0;
        while offset < bytes {
            let count = ((bytes - offset) / 4).min(buffer.len() as u64) as usize;
            let chunk_bytes = count as u64 * 4;
            let mut source = buffer[..count].iter_mut();
            if !self.for_each_pramin_word(src + offset, chunk_bytes, |port| {
                let Some(word) = source.next() else { return false };
                unsafe { nv_rs_pci_read32(self.pci, port, word) == 0 }
            }) {
                return false;
            }
            let mut words = buffer[..count].iter();
            if !self.for_each_pramin_word(dst + offset, chunk_bytes, |port| {
                let Some(&word) = words.next() else { return false };
                let mut observed = 0;
                unsafe {
                    nv_rs_pci_write32(self.pci, port, word) == 0
                        && nv_rs_pci_read32(self.pci, port, &mut observed) == 0
                        && observed == word
                }
            }) {
                return false;
            }
            offset += chunk_bytes;
        }
        // UVM maps whole pages for this group. Initialize and check the
        // user-visible tail even when a previously released slot is reused.
        let Some(mapped_bytes) = bytes.checked_next_multiple_of(0x1000) else { return false };
        let padding = mapped_bytes - bytes;
        padding == 0 || (self.clear_owned_vram(dst + bytes, padding)
            && self.verify_zeroed_vram(dst + bytes, padding))
    }

    /// Maps a contiguous VRAM range `[phys_base, phys_base + bytes)` at `va_base`
    /// (must lie within the single 512 MiB PDE0 window starting at `0x1_0000_0000`)
    /// using 4 KiB V2 PTEs.
    fn map_v2_range_in_pde0(
        &mut self,
        pde0: u64,
        va_base: u64,
        phys_base: u64,
        bytes: u64,
    ) -> Option<()> {
        let total_pages = bytes.div_ceil(0x1000);
        let mut mapped = 0u64;
        while mapped < total_pages {
            let va = va_base + mapped * 0x1000;
            let slot = (va >> 21) & 0xff;
            let pte_start = (va >> 12) & 0x1ff;
            let chunk = (512 - pte_start).min(total_pages - mapped);
            // Reuse existing PTE4K table for this PDE0 slot if already allocated.
            let pde0_entry_addr = pde0 + slot * 16 + 8;
            let existing = u64::from(self.pramin_read32(pde0_entry_addr))
                | (u64::from(self.pramin_read32(pde0_entry_addr + 4)) << 32);
            let pte4k = if (existing & 0x3) == 2 {
                (existing >> 8) << 12
            } else {
                let page = self.alloc_vram(0x1000, 0x1000)?;
                self.pramin_zero(page, 0x1000);
                self.pramin_write64(pde0_entry_addr, ((page >> 12) << 8) | 2);
                page
            };
            for i in 0..chunk {
                let phys = phys_base + (mapped + i) * 0x1000;
                self.pramin_write64(pte4k + (pte_start + i) * 8, ((phys >> 12) << 8) | 1);
            }
            mapped += chunk;
        }
        Some(())
    }

    // The stock-UVM interface currently advertises 64 KiB for its internal
    // space (InterfaceDispatch::address_space_create). Use the same format
    // for root allocation, leaf allocation and the address walk.
    const UVM_MAXWELL_BIG_PAGE_SHIFT: u8 = 16;

    /// Allocates a live page directory in VRAM:
    /// - Maxwell (`GM107`–`GM206`): 2-level MMU v1 PDE table (`mmu_v1`).
    /// - Pascal (`GP100`–`GP108`) & Volta (`GV100`): 5-level MMU v2 page directory.
    #[inline(never)]
    pub fn uvm_create_vas(&mut self) -> Option<(u64, u64)> {
        if !self.active || self.pci.is_null() {
            return None;
        }
        if self.arch_mode.is_maxwell() {
            let [root, _, _] = mmu_v1::init_levels_gm10x(Self::UVM_MAXWELL_BIG_PAGE_SHIFT).ok()?;
            let pde = self.alloc_vram(root.table_bytes(), 0x1000)?;
            self.pramin_zero(pde, root.table_bytes());
            self.flush_bus();
            return Some((pde, pde));
        }
        let pde3 = self.alloc_vram(0x1000, 0x1000)?;
        let pde2 = self.alloc_vram(0x1000, 0x1000)?;
        let pde1 = self.alloc_vram(0x1000, 0x1000)?;
        let pde0 = self.alloc_vram(0x2000, 0x1000)?;
        self.pramin_zero(pde3, 0x1000);
        self.pramin_zero(pde2, 0x1000);
        self.pramin_zero(pde1, 0x1000);
        self.pramin_zero(pde0, 0x2000);
        // VA 0x1_0000_0000: pde3_idx=0, pde2_idx=0, pde1_idx=8.
        self.pramin_write64(pde3, ((pde2 >> 12) << 8) | 2);
        self.pramin_write64(pde2, ((pde1 >> 12) << 8) | 2);
        self.pramin_write64(pde1 + 8 * 8, ((pde0 >> 12) << 8) | 2);
        self.flush_bus();
        Some((pde3, pde0))
    }

    /// Maps a contiguous 4 KiB-aligned range into a UVM VA space (MMU v1 2-level on
    /// Maxwell, MMU v2 5-level on Pascal/Volta) and invalidates the MMU TLB.
    ///
    /// `phys_base` is the physical address the range maps to: local VRAM for
    /// `MapTarget::Video`, host memory for `MapTarget::SysMemCoh`, and the
    /// switch window that carries peer traffic for `MapTarget::PeerWindow`.
    #[inline(never)]
    pub fn uvm_map_range(
        &mut self,
        pde3: u64,
        pde0: u64,
        va_base: u64,
        phys_base: u64,
        bytes: u64,
        target: MapTarget,
    ) -> Option<()> {
        if !self.active || self.pci.is_null() || pde3 == 0 || pde0 == 0 || bytes == 0 {
            return None;
        }
        if self.arch_mode.is_maxwell() {
            let shift = Self::UVM_MAXWELL_BIG_PAGE_SHIFT;
            let [_, _, small] = mmu_v1::init_levels_gm10x(shift).ok()?;
            // Validate the full range before changing any page-table entries.
            if (phys_base | va_base) & 0xfff != 0 {
                return None;
            }
            let last_va = va_base.checked_add(bytes - 1)?;
            mmu_v1::walk_va(last_va, shift).ok()?;
            if !mmu_v1::linear_mapping_fits(target, phys_base, bytes) {
                return None;
            }
            let total_pages = bytes.div_ceil(0x1000);
            for p in 0..total_pages {
                let va = va_base + p * 0x1000;
                let walk = mmu_v1::walk_va(va, shift).ok()?;
                let pde_addr = pde3 + u64::from(walk.pde_index) * 8;
                let raw_pde = u64::from(self.pramin_read32(pde_addr))
                    | (u64::from(self.pramin_read32(pde_addr + 4)) << 32);
                let dec = mmu_v1::decode_pde_multi(raw_pde);
                let pt_small = if dec.aperture_small == mmu_v1::PdeAperture::VideoMemory
                    && dec.addr_small != 0
                {
                    dec.addr_small
                } else {
                    let pt = self.alloc_vram(small.table_bytes(), 0x1000)?;
                    self.pramin_zero(pt, small.table_bytes());
                    let mut next = dec;
                    next.aperture_small = mmu_v1::PdeAperture::VideoMemory;
                    next.addr_small = pt;
                    next.vol_small = false;
                    self.pramin_write64(pde_addr, mmu_v1::encode_pde_multi(next));
                    pt
                };
                let pte = mmu_v1::linear_pte(target, phys_base + p * 0x1000);
                self.pramin_write64(pt_small + u64::from(walk.small_pte_index) * 8, pte);
            }
            self.flush_bus();
            self.flush_tlb(pde3);
            return Some(());
        }
        // PTE flags: VALID=1, VID=0<<1 or SYS_COH=2<<1, VOL=1<<3 for sysmem.
        let pte_flags: u64 = match target {
            MapTarget::Video => 0x01,
            _ => 0x0d,
        };
        let total_pages = bytes.div_ceil(0x1000);
        let mut mapped = 0u64;
        while mapped < total_pages {
            let va = va_base + mapped * 0x1000;
            let slot = (va >> 21) & 0xff;
            let pte_start = (va >> 12) & 0x1ff;
            let chunk = (512 - pte_start).min(total_pages - mapped);
            let pde0_entry_addr = pde0 + slot * 16 + 8;
            let existing = u64::from(self.pramin_read32(pde0_entry_addr))
                | (u64::from(self.pramin_read32(pde0_entry_addr + 4)) << 32);
            let pte4k = if (existing & 0x3) == 2 {
                (existing >> 8) << 12
            } else {
                let page = self.alloc_vram(0x1000, 0x1000)?;
                self.pramin_zero(page, 0x1000);
                self.pramin_write64(pde0_entry_addr, ((page >> 12) << 8) | 2);
                page
            };
            for i in 0..chunk {
                let phys = phys_base + (mapped + i) * 0x1000;
                self.pramin_write64(pte4k + (pte_start + i) * 8, ((phys >> 12) << 8) | pte_flags);
            }
            mapped += chunk;
        }
        self.flush_bus();
        self.flush_tlb(pde3);
        Some(())
    }

    /// Maps an arbitrary list of 4 KiB sysmem physical page addresses (`page_phys`)
    /// into a UVM VA space's `pde0` and invalidates the GV100 MMU TLB for `pde3`.
    #[inline(never)]
    pub fn uvm_map_pages(
        &mut self,
        pde3: u64,
        pde0: u64,
        va_base: u64,
        page_phys: &[u64],
    ) -> Option<()> {
        if !self.active || self.pci.is_null() || pde3 == 0 || pde0 == 0 || page_phys.is_empty() {
            return None;
        }
        // PTE flags: VALID=1 | SYS_COH=2<<1 | VOL=1<<3 = 0x0d.
        let pte_flags: u64 = 0x0d;
        let total_pages = page_phys.len() as u64;
        let mut mapped = 0u64;
        while mapped < total_pages {
            let va = va_base + mapped * 0x1000;
            let slot = (va >> 21) & 0xff;
            let pte_start = (va >> 12) & 0x1ff;
            let chunk = (512 - pte_start).min(total_pages - mapped);
            let pde0_entry_addr = pde0 + slot * 16 + 8;
            let existing = u64::from(self.pramin_read32(pde0_entry_addr))
                | (u64::from(self.pramin_read32(pde0_entry_addr + 4)) << 32);
            let pte4k = if (existing & 0x3) == 2 {
                (existing >> 8) << 12
            } else {
                let page = self.alloc_vram(0x1000, 0x1000)?;
                self.pramin_zero(page, 0x1000);
                self.pramin_write64(pde0_entry_addr, ((page >> 12) << 8) | 2);
                page
            };
            for i in 0..chunk {
                let phys = page_phys[(mapped + i) as usize];
                self.pramin_write64(pte4k + (pte_start + i) * 8, ((phys >> 12) << 8) | pte_flags);
            }
            mapped += chunk;
        }
        self.flush_bus();
        self.flush_tlb(pde3);
        Some(())
    }

    /// Lazily allocates the GV100 MMU v2 `PDE3` root page directory for the RM-managed
    /// default VA space (used by `libnvcuvid.so.1` / `libnvidia-encode.so.1` channels).
    #[inline(never)]
    pub fn ensure_rm_default_pdb(&mut self) -> Option<u64> {
        if !self.active || self.pci.is_null() {
            return None;
        }
        if self.rm_default_pdb == 0 {
            let pde3 = self.alloc_vram(0x1000, 0x1000)?;
            self.pramin_zero(pde3, 0x1000);
            self.flush_bus();
            self.rm_default_pdb = pde3;
        }
        Some(self.rm_default_pdb)
    }

    /// Walks (allocating intermediate tables in VRAM as needed) the 5-level GV100 MMU v2
    /// page table from `pde3` to the 4 KiB PTE table covering `va`.
    #[inline(never)]
    fn walk_or_alloc_v2_pte4k(&mut self, pde3: u64, va: u64) -> Option<u64> {
        let mut read_or_alloc = |entry_addr: u64, bytes: u64| -> Option<u64> {
            let existing = u64::from(self.pramin_read32(entry_addr))
                | (u64::from(self.pramin_read32(entry_addr + 4)) << 32);
            if (existing & 0x3) == 2 {
                Some((existing >> 8) << 12)
            } else {
                let page = self.alloc_vram(bytes, 0x1000)?;
                self.pramin_zero(page, bytes);
                self.pramin_write64(entry_addr, ((page >> 12) << 8) | 2);
                Some(page)
            }
        };
        let i3 = (va >> 47) & 0x3;
        let pde2 = read_or_alloc(pde3 + i3 * 8, 0x1000)?;
        let i2 = (va >> 38) & 0x1ff;
        let pde1 = read_or_alloc(pde2 + i2 * 8, 0x1000)?;
        let i1 = (va >> 29) & 0x1ff;
        let pde0 = read_or_alloc(pde1 + i1 * 8, 0x2000)?;
        let i0 = (va >> 21) & 0xff;
        read_or_alloc(pde0 + i0 * 16 + 8, 0x1000)
    }

    /// Maps `page_count` 4 KiB sysmem pages of `os_token` at `va_base` in the RM-managed
    /// default VA space and invalidates the MMU TLB.
    #[inline(never)]
    pub fn map_rm_default_sysmem(
        &mut self,
        va_base: u64,
        os_token: u64,
        start_page: u64,
        page_count: u64,
    ) -> Option<()> {
        let pde3 = self.ensure_rm_default_pdb()?;
        if page_count == 0 {
            return Some(());
        }
        let mut idx = 0u64;
        while idx < page_count {
            let va = va_base + idx * 0x1000;
            let pte4k = self.walk_or_alloc_v2_pte4k(pde3, va)?;
            let pte_start = (va >> 12) & 0x1ff;
            let chunk = (512 - pte_start).min(page_count - idx);
            for i in 0..chunk {
                let mut phys = 0u64;
                if unsafe { nv_rs_rmapi_os_page_phys(os_token, start_page + idx + i, &mut phys) }
                    != 0
                {
                    return None;
                }
                self.pramin_write64(pte4k + (pte_start + i) * 8, ((phys >> 12) << 8) | 0x0d);
            }
            idx += chunk;
        }
        self.flush_bus();
        self.flush_tlb(pde3);
        Some(())
    }

    /// Maps a contiguous VRAM range `[vram_phys, vram_phys + size)` at `va_base` in the
    /// RM-managed default VA space and invalidates the MMU TLB.
    #[inline(never)]
    pub fn map_rm_default_vram(
        &mut self,
        va_base: u64,
        vram_phys: u64,
        size: u64,
        pte_kind: u8,
    ) -> Option<()> {
        let pde3 = self.ensure_rm_default_pdb()?;
        let page_count = size.div_ceil(0x1000);
        if page_count == 0 {
            return Some(());
        }
        let kind_bits = (u64::from(pte_kind) & 0xff) << 56;
        let mut idx = 0u64;
        while idx < page_count {
            let va = va_base + idx * 0x1000;
            let pte4k = self.walk_or_alloc_v2_pte4k(pde3, va)?;
            let pte_start = (va >> 12) & 0x1ff;
            let chunk = (512 - pte_start).min(page_count - idx);
            for i in 0..chunk {
                let phys = vram_phys + (idx + i) * 0x1000;
                self.pramin_write64(
                    pte4k + (pte_start + i) * 8,
                    kind_bits | ((phys >> 12) << 8) | 0x01,
                );
            }
            idx += chunk;
        }
        self.flush_bus();
        self.flush_tlb(pde3);
        Some(())
    }

    /// Allocates and programs a live GV100 CE GPFIFO channel instance block + CCSR bind/enable.
    #[inline(never)]
    pub fn uvm_bind_ce_channel(
        &mut self,
        hw_chid: u32,
        pde3: u64,
        gpfifo_va: u64,
        gpfifo_entries: u32,
        userd_phys: u64,
    ) -> Option<u64> {
        if !self.active || self.pci.is_null() || pde3 == 0 || !gpfifo_entries.is_power_of_two() {
            return None;
        }
        let inst = self.alloc_vram(0x1000, 0x1000)?;
        let mb = self.alloc_vram(0x1000, 0x1000)?;
        self.pramin_zero(inst, 0x1000);
        self.pramin_zero(mb, 0x1000);

        let pdb_lo = ((pde3 as u32) & !0xfff) | 0xc00;
        let pdb_hi = (pde3 >> 32) as u32;
        self.pramin_write32(inst + 0x200, pdb_lo);
        self.pramin_write32(inst + 0x204, pdb_hi);
        self.pramin_write32(inst + 0x208, 0xffff_ffff);
        self.pramin_write32(inst + 0x20c, 0x0001_ffff);

        // Subcontext 0 valid with PDB.
        self.pramin_write32(inst + 0x298, 0x1);
        self.pramin_write32(inst + 0x29c, 0x0);
        self.pramin_write32(inst + 0x2a0, pdb_lo);
        self.pramin_write32(inst + 0x2a4, pdb_hi);
        for sc in 1..64u64 {
            let off = 0x2a0 + sc * 16;
            self.pramin_write32(inst + off, 1);
            self.pramin_write32(inst + off + 4, 1);
        }

        // RAMFC words matching `fifo::initialize_ramfc` + `fifo::userd_words` bit-for-bit.
        let userd_lo = (userd_phys as u32) | 2; // Aperture::SystemCoherent = 2
        let userd_hi = ((userd_phys >> 32) as u32) & 0xff;
        self.pramin_write32(inst + 0x08, userd_lo);
        self.pramin_write32(inst + 0x0c, userd_hi);
        self.pramin_write32(inst + 0x10, 0xface);
        self.pramin_write32(inst + 0x30, 0x7fff_f902);
        self.pramin_write32(inst + 0x48, gpfifo_va as u32);
        self.pramin_write32(
            inst + 0x4c,
            (((gpfifo_va >> 32) as u32) & 0xff) | (gpfifo_entries.trailing_zeros() << 16),
        );
        self.pramin_write32(inst + 0x84, 0x2040_0000);
        self.pramin_write32(inst + 0x94, 0x3000_0001);
        self.pramin_write32(inst + 0xac, 0x0002_0000);
        // UVM channels are privileged (CE physical vidmem writes + MEM_OP TLB invalidates):
        // RAMFC 0xe4 = 0x20 (HCE_CTRL_PRIV) and 0xf4 = 0x1120 (bit 8 = flag_3f9 / PRIV).
        self.pramin_write32(inst + 0xe4, 0x20);
        self.pramin_write32(inst + 0xe8, hw_chid);
        self.pramin_write32(inst + 0xf4, 0x1120);
        self.pramin_write32(inst + 0xf8, 0x1000_3080);
        self.pramin_write32(inst + 0xfc, 0);
        self.pramin_write32(inst + 0x218, 0);
        self.pramin_write32(inst + 0x220, mb as u32);
        self.pramin_write32(inst + 0x224, (mb >> 32) as u32);
        self.flush_bus();

        let bind_word =
            nv_rs_core::fifo::ccsr_binding(inst, Aperture::Video).ok()?;
        let gpu_id = self.gpu_id;
        let _ = self.bind(gpu_id, hw_chid, bind_word);
        let _ = self.enable(gpu_id, hw_chid);
        Some(inst)
    }

    /// Submits a GV100 CE runlist containing all active UVM channels on `runlist`,
    /// and caches them so subsequent RM user runlist rebuilds preserve them.
    #[inline(never)]
    pub fn uvm_submit_ce_runlist(&mut self, runlist: u32, entries: &[(u16, u16, u64, u64)]) {
        if !self.active || self.pci.is_null() || (runlist as usize) >= MAX_RUNLISTS {
            return;
        }
        let rl = runlist as usize;
        self.uvm_rl_entries[rl].clear_and_free();
        for &src in entries.iter() {
            let _ = self.uvm_rl_entries[rl].push(src);
        }
        let gpu_id = self.gpu_id;
        if self.runlist_begin(gpu_id, runlist) != status::OK {
            return;
        }
        let _ = self.runlist_submit(gpu_id, runlist);
    }

    /// Phase 1 of `_nv028267rm` UVM CE channel teardown: disable channel, preempt TSG, bus flush.
    #[inline(never)]
    pub fn uvm_disable_preempt_ce_channel(&mut self, hw_tsg_id: u32, hw_chid: u32) {
        if !self.active || self.pci.is_null() {
            return;
        }
        let gpu_id = self.gpu_id;
        let _ = self.disable(gpu_id, hw_chid);
        let _ = self.preempt_group(gpu_id, hw_tsg_id, true, None);
        self.flush_bus();
    }

    /// Phase 2 of `_nv028267rm` UVM CE channel teardown (after runlist removal): flush runlist,
    /// snapshot channel status, unbind CCSR, and flush bus.
    #[inline(never)]
    pub fn uvm_finish_unbind_ce_channel(&mut self, hw_chid: u32) {
        if !self.active || self.pci.is_null() {
            return;
        }
        let gpu_id = self.gpu_id;
        self.runlist_flush(gpu_id);
        let _ = self.channel_status(gpu_id, hw_chid);
        let _ = self.unbind(gpu_id, hw_chid);
        self.flush_bus();
    }

    /// Migrates a UVM VA space's top-level PDE3 to UVM's externally allocated page directory
    /// (`nvUvmInterfaceSetPageDirectory`): copies RM's `old_pde3[0]` (`0..128 TB`) into
    /// `new_pde3[0]`, updates the PDB + subcontext 0 in every channel instance block, and
    /// invalidates the GV100 MMU TLB.
    #[inline(never)]
    pub fn uvm_set_page_directory(
        &mut self,
        old_pde3: u64,
        new_pde3: u64,
        vidmem: bool,
        channel_insts: &[u64],
    ) {
        if !self.active || self.pci.is_null() || old_pde3 == 0 || new_pde3 == 0 {
            return;
        }
        if vidmem {
            let rm_pde3_0_lo = self.pramin_read32(old_pde3);
            let rm_pde3_0_hi = self.pramin_read32(old_pde3 + 4);
            self.pramin_write32(new_pde3, rm_pde3_0_lo);
            self.pramin_write32(new_pde3 + 4, rm_pde3_0_hi);
        }
        let aperture_bits: u32 = if vidmem { 0x0 } else { 0x2 };
        let pdb_lo = ((new_pde3 as u32) & !0xfff) | 0xc00 | aperture_bits;
        let pdb_hi = (new_pde3 >> 32) as u32;
        for &inst in channel_insts {
            if inst != 0 {
                self.pramin_write32(inst + 0x200, pdb_lo);
                self.pramin_write32(inst + 0x204, pdb_hi);
                self.pramin_write32(inst + 0x2a0, pdb_lo);
                self.pramin_write32(inst + 0x2a4, pdb_hi);
            }
        }
        self.flush_bus();
        self.flush_tlb(old_pde3);
        if vidmem {
            self.flush_tlb(new_pde3);
        }
    }

    /// Maps the 3 global GR circular buffers (`BUNDLE_CB`, `PAGEPOOL`, `ATTRIBUTE_CB`)
    /// referenced by the saved golden context image into a stock-UVM-owned VRAM V2 page
    /// directory (`pde3`), walking existing PDEs via PRAMIN without clobbering any
    /// UVM-created entries, then flushes the bus and invalidates the GV100 MMU TLB.
    #[inline(never)]
    pub fn uvm_map_global_ctx_in_pde3(&mut self, pde3: u64) {
        use nv_rs_core::uvm::mmu_v2;
        use nv_rs_core::uvm::va_space::Protection;

        if !self.active || self.pci.is_null() || pde3 == 0 {
            return;
        }
        let globals = self.global_ctx_buffers_phys();
        for &(va_base, phys_base, size) in &globals {
            if va_base == 0 || phys_base == 0 || size == 0 {
                continue;
            }
            let pages = size / mmu_v2::PAGE_4K;
            for p in 0..pages {
                let va = va_base + p * mmu_v2::PAGE_4K;
                let phys = phys_base + p * mmu_v2::PAGE_4K;
                let (i3, i2, i1, i0, ip) = mmu_v2::va_indices_4k(va);

                let e3_addr = pde3 + u64::from(i3) * 8;
                let e3 = u64::from(self.pramin_read32(e3_addr))
                    | (u64::from(self.pramin_read32(e3_addr + 4)) << 32);
                let pde2 = if (e3 & 0x6) == 0 {
                    let Some(pg) = self.alloc_vram(0x1000, 0x1000) else {
                        return;
                    };
                    self.pramin_zero(pg, 0x1000);
                    self.pramin_write64(e3_addr, mmu_v2::make_single_pde(pg, true));
                    pg
                } else {
                    ((e3 >> 8) & 0x01ff_ffff) << 12
                };

                let e2_addr = pde2 + u64::from(i2) * 8;
                let e2 = u64::from(self.pramin_read32(e2_addr))
                    | (u64::from(self.pramin_read32(e2_addr + 4)) << 32);
                let pde1 = if (e2 & 0x6) == 0 {
                    let Some(pg) = self.alloc_vram(0x1000, 0x1000) else {
                        return;
                    };
                    self.pramin_zero(pg, 0x1000);
                    self.pramin_write64(e2_addr, mmu_v2::make_single_pde(pg, true));
                    pg
                } else {
                    ((e2 >> 8) & 0x01ff_ffff) << 12
                };

                let e1_addr = pde1 + u64::from(i1) * 8;
                let e1 = u64::from(self.pramin_read32(e1_addr))
                    | (u64::from(self.pramin_read32(e1_addr + 4)) << 32);
                let pde0 = if (e1 & 0x6) == 0 {
                    let Some(pg) = self.alloc_vram(0x1000, 0x1000) else {
                        return;
                    };
                    self.pramin_zero(pg, 0x1000);
                    self.pramin_write64(e1_addr, mmu_v2::make_single_pde(pg, true));
                    pg
                } else {
                    ((e1 >> 8) & 0x01ff_ffff) << 12
                };

                let e0_small_addr = pde0 + u64::from(i0) * 16 + 8;
                let e0 = u64::from(self.pramin_read32(e0_small_addr))
                    | (u64::from(self.pramin_read32(e0_small_addr + 4)) << 32);
                let pt = if (e0 & 0x6) == 0 {
                    let Some(pg) = self.alloc_vram(0x1000, 0x1000) else {
                        return;
                    };
                    self.pramin_zero(pg, 0x1000);
                    self.pramin_write64(e0_small_addr, mmu_v2::make_dual_pde_small(pg, true));
                    pg
                } else {
                    ((e0 >> 8) & 0x01ff_ffff) << 12
                };

                let pte = mmu_v2::make_pte_4k(phys, true, Protection::ReadWriteAtomic, true);
                self.pramin_write64(pt + u64::from(ip) * 8, pte);
            }
        }
        self.flush_bus();
        self.flush_tlb(pde3);
    }

    /// Builds a real 5-level GV100 V2 page directory in VRAM mapping `ctx_vram`
    /// and the global GR circular buffers (`BUNDLE_CB`, `PAGEPOOL`, `ATTRIBUTE_CB`),
    /// commits the PDB + subcontext table + `NV_RAMIN_ENGINE_WFI_PTR` (`MODE_VIRTUAL = 4`)
    /// + `RAMFC + 0xac = 0x3_0000` into `scratch_inst`, and invalidates the MMU TLB.
    fn setup_golden_instance_block(
        &mut self,
        scratch_inst: u64,
        ctx_vram: u64,
        ctx_size: u64,
    ) -> Option<nv_rs_core::gpu::gr_golden::GlobalCtxBuffers> {
        let pde3 = self.alloc_vram(0x1000, 0x1000)?;
        let pde2 = self.alloc_vram(0x1000, 0x1000)?;
        let pde1 = self.alloc_vram(0x1000, 0x1000)?;
        let pde0 = self.alloc_vram(0x2000, 0x1000)?;
        self.pramin_zero(pde3, 0x1000);
        self.pramin_zero(pde2, 0x1000);
        self.pramin_zero(pde1, 0x1000);
        self.pramin_zero(pde0, 0x2000);

        let pde3_idx = (GOLDEN_CTX_VA >> 47) & 0x3;
        let pde2_idx = (GOLDEN_CTX_VA >> 38) & 0x1ff;
        let pde1_idx = (GOLDEN_CTX_VA >> 29) & 0x1ff;

        // V2 PDE entry in VID_MEM: ((child_phys >> 12) << 8) | 2 (matches bar1_setup.rs).
        self.pramin_write64(pde3 + pde3_idx * 8, ((pde2 >> 12) << 8) | 2);
        self.pramin_write64(pde2 + pde2_idx * 8, ((pde1 >> 12) << 8) | 2);
        self.pramin_write64(pde1 + pde1_idx * 8, ((pde0 >> 12) << 8) | 2);

        // Allocate VRAM for BUNDLE_CB (12 KiB), PAGEPOOL (128 KiB), ATTRIBUTE_CB (~9.5 MiB).
        let bundle_phys = self.alloc_vram(u64::from(GOLDEN_BUNDLE_CB_SIZE), 0x1000)?;
        self.pramin_zero(bundle_phys, u64::from(GOLDEN_BUNDLE_CB_SIZE));
        let pagepool_phys = self.alloc_vram(GOLDEN_PAGEPOOL_SIZE, 0x1000)?;
        self.pramin_zero(pagepool_phys, GOLDEN_PAGEPOOL_SIZE);
        let attrib_bytes = u64::from(GOLDEN_ATTRIB_CB_SIZE).div_ceil(0x1000) * 0x1000;
        let attrib_phys = self.alloc_vram(attrib_bytes, 0x1000)?;
        self.bundle_cb_phys = bundle_phys;
        self.pagepool_phys = pagepool_phys;
        self.attrib_cb_phys = attrib_phys;

        self.map_v2_range_in_pde0(pde0, GOLDEN_CTX_VA, ctx_vram, ctx_size)?;
        self.map_v2_range_in_pde0(
            pde0,
            GOLDEN_BUNDLE_CB_VA,
            bundle_phys,
            u64::from(GOLDEN_BUNDLE_CB_SIZE),
        )?;
        self.map_v2_range_in_pde0(pde0, GOLDEN_PAGEPOOL_VA, pagepool_phys, GOLDEN_PAGEPOOL_SIZE)?;
        self.map_v2_range_in_pde0(pde0, GOLDEN_ATTRIB_CB_VA, attrib_phys, attrib_bytes)?;

        // Instance block (`_nv040832rm` + `_nv019334rm` / `_nv027693rm`).
        let pdb_lo = ((pde3 as u32) & !0xfff) | 0xc00;
        let pdb_hi = (pde3 >> 32) as u32;
        self.pramin_write32(scratch_inst + 0x200, pdb_lo);
        self.pramin_write32(scratch_inst + 0x204, pdb_hi);
        self.pramin_write32(scratch_inst + 0x208, 0xffff_ffff);
        self.pramin_write32(scratch_inst + 0x20c, 0x0001_ffff);

        let wfi_lo = ((GOLDEN_CTX_VA as u32) & !0xfff) | 0x4;
        let wfi_hi = ((GOLDEN_CTX_VA >> 32) as u32) & 0xff;
        self.pramin_write32(scratch_inst + 0x210, wfi_lo);
        self.pramin_write32(scratch_inst + 0x214, wfi_hi);

        self.pramin_write32(scratch_inst + 0x298, 0x3);
        self.pramin_write32(scratch_inst + 0x29c, 0);
        for sc in 0..64u64 {
            let off = 0x2a0 + sc * 16;
            if sc < 2 {
                self.pramin_write32(scratch_inst + off, pdb_lo);
                self.pramin_write32(scratch_inst + off + 4, pdb_hi);
            } else {
                self.pramin_write32(scratch_inst + off, 1);
                self.pramin_write32(scratch_inst + off + 4, 1);
            }
        }
        self.pramin_write32(scratch_inst + 0xac, 0x3_0000);
        self.flush_bus();

        // Invalidate MMU TLB for this PDB (`bar1_setup.rs` INVALIDATE_ENTRIES = 0x8000_00c5).
        self.wr32(MMU_INVALIDATE_PDB_REG, ((pde3 >> 12) as u32) << 4);
        self.wr32(MMU_INVALIDATE_UPPER_REG, 0);
        self.wr32(MMU_INVALIDATE_REG, 0x8000_00c5);
        for _ in 0..10_000 {
            if self.rd32(MMU_INVALIDATE_REG) & 0x8000_0000 == 0 {
                break;
            }
        }
        self.flush_bus();
        Some(nv_rs_core::gpu::gr_golden::GlobalCtxBuffers {
            bundle_cb_va: GOLDEN_BUNDLE_CB_VA,
            bundle_cb_size: GOLDEN_BUNDLE_CB_SIZE,
            pagepool_va: GOLDEN_PAGEPOOL_VA,
            attrib_cb_va: GOLDEN_ATTRIB_CB_VA,
            attrib_cb_size: GOLDEN_ATTRIB_CB_SIZE,
        })
    }

    fn flush_bus(&self) {
        self.wr32(BUS_FLUSH_REG, 1);
        for _ in 0..10_000 {
            if self.rd32(BUS_FLUSH_REG) & 1 == 0 {
                break;
            }
        }
    }

    /// W1C-clears any pending PBDMA (`0x40108`/`0x40148`), PFIFO (`0x2100`), and HUB
    /// MMU fault (`0x100e60`/`0x259c`) interrupt bits so subsequent runlists and unload
    /// see a clean PFIFO state.
    #[inline(never)]
    fn clear_pfifo_pbdma_intrs(&self) {
        if self.pci.is_null() {
            return;
        }
        for p in 0..14u64 {
            let i0 = self.rd32(0x4_0108 + p * 0x2000);
            if i0 != 0 {
                self.wr32(0x4_0108 + p * 0x2000, i0);
            }
            let i1 = self.rd32(0x4_0148 + p * 0x2000);
            if i1 != 0 {
                self.wr32(0x4_0148 + p * 0x2000, i1);
            }
        }
        let intr = self.rd32(0x2100);
        if intr != 0 {
            self.wr32(0x2100, intr);
        }
        let fstat = self.rd32(0x10_0e60);
        if fstat != 0 {
            self.wr32(0x10_0e60, 0x8000_0000);
        }
        let fid = self.rd32(0x259c);
        if fid != 0 {
            self.wr32(0x259c, fid);
        }
        self.flush_bus();
    }

    /// Activates the live engine for `gpu_id` with a live PCI lease, FECS context sizes,
    /// and netlist golden-context regions. Populates `gr_ctx_vram` with a FECS-saved
    /// golden GR context image before exposing the GPU to userspace.
    #[inline(never)]
    pub fn activate(
        &mut self,
        gpu_id: u32,
        pci: *mut c_void,
        main_ctx_size: u64,
        bar1_base: u64,
        golden: &nv_rs_core::gpu::gr_golden::GoldenRegions<'_>,
    ) {
        self.gpu_id = gpu_id;
        self.pci = pci;
        self.arch_mode = EngineArchMode::VoltaGv100;
        self.reset_mig_and_pmu_defaults(false);
        self.bar1_identity_base = bar1_base;
        self.vram_cursor = 0x7_fd00_0000;
        self.vram_floor = 0x7_e000_0000;
        self.disarm_pgraph_irq();
        self.used_runlists = 0;
        self.tracked_tsgs.clear_and_free();
        self.tracked_channels.clear_and_free();
        self.gm107_chan_tsg.clear_and_free();
        self.gm107_reset_residency();
        for slot in self.p2p_peers.iter_mut() {
            unsafe { core::ptr::write_volatile(slot, P2pPeerSlot::empty()) };
        }
        let num_ch = self.rd32(0x2008);
        self.num_channels = if num_ch != 0 && num_ch != u32::MAX {
            num_ch
        } else {
            0x1000
        };
        if let Some(dummy) = self.alloc_vram(0x1000, 0x1000) {
            self.pramin_zero(dummy, 0x1000);
            self.dummy_page = dummy;
        }
        for rl in 0..MAX_RUNLISTS {
            for b in 0..2 {
                if let Some(addr) = self.alloc_vram(RUNLIST_BYTES, 0x1000) {
                    self.runlist_bufs[rl][b] = addr;
                }
            }
            self.runlist_flip[rl] = 0;
        }
        let main_sz = if main_ctx_size != 0 {
            main_ctx_size
        } else {
            0x18_0000
        };
        self.gr_ctx_sizes[0] = ContextBuffer {
            size: main_sz,
            alignment: 0x1000,
        };
        self.gr_ctx_sizes[1] = ContextBuffer {
            size: 0x1000,
            alignment: 0x1000,
        };
        self.gr_ctx_count = 2;
        let mut golden_ok = false;
        if let Some(ctx_vram) = self.alloc_vram(main_sz, 0x1000) {
            self.pramin_zero(ctx_vram, main_sz);
            // `_nv033210rm`: golden header word at +0x1c = 1 before FECS method 0x09.
            self.pramin_write32(ctx_vram + 0x1c, 1);
            self.gr_ctx_vram = ctx_vram;
            if let Some(scratch_inst) = self.alloc_vram(0x1000, 0x1000) {
                self.pramin_zero(scratch_inst, 0x1000);
                if let Some(global_cbs) =
                    self.setup_golden_instance_block(scratch_inst, ctx_vram, main_sz)
                {
                    GOLDEN_SCRATCH_INST.store(scratch_inst, Ordering::Release);
                    let out = nv_rs_core::gpu::gr_golden::create_golden_diag(
                        self,
                        scratch_inst,
                        golden,
                        &global_cbs,
                    );
                    unsafe {
                        nv_rs_bringup_note(pci, NOTE_GOLDEN, out.status.0);
                        nv_rs_bringup_note(pci, NOTE_GOLDEN_STEP, out.step);
                        nv_rs_bringup_note(pci, NOTE_GOLDEN_MB0, out.fecs_mailbox0);
                        nv_rs_bringup_note(pci, NOTE_GOLDEN_STAT, out.gr_status);
                    }
                    golden_ok = out.status == NvStatus::OK;
                }
            }
            self.flush_bus();
        }
        // Fail-closed: only expose live channel scheduling if golden context creation succeeded.
        self.active = golden_ok;
        if self.active {
            self.arm_pgraph_irq();
            self.enable_replayable_fault_buffer();
        }
    }

    fn gm107_group_layout(&self) -> Option<nv_rs_core::gpu::legacy_activation::Gm107GroupLayout> {
        nv_rs_core::gpu::legacy_activation::Gm107GroupLayout::new(
            self.gr_ctx_sizes[0].size, self.gm107_golden_backing?.partitions,
        )
    }

    /// Returns a per-TSG GR MAIN context buffer in VRAM, initializing it on first use by
    /// copying the immutable FECS-saved golden context image (`gr_ctx_vram`, `_nv033210rm`).
    #[inline(never)]
    pub fn gr_context_buffer_for_group(&mut self, group_id: u32) -> (u64, u64) {
        let main_sz = self.gr_ctx_sizes[0].size;
        if self.gr_ctx_vram == 0 || main_sz == 0 {
            return (0, 0);
        }
        let Some(image_pages) = main_sz.checked_next_multiple_of(0x1000) else { return (0, 0) };
        let resource_bytes = if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            let Some(layout) = self.gm107_group_layout() else { return (0, 0) };
            layout.bytes
        } else {
            main_sz
        };
        let mapped_bytes = resource_bytes.max(image_pages);
        for slot in self.tsg_gr_ctxs.iter() {
            if slot.active && slot.group_id == group_id {
                return (slot.vram, resource_bytes);
            }
        }
        let cursor = self.vram_cursor;
        let free_slot = self.tsg_gr_ctxs.iter().position(|s| !s.active && s.allocated_bytes == mapped_bytes);
        if free_slot.is_none() && !self.tsg_gr_ctxs.reserve_one() {
            return (0, 0);
        }
        let reusable = free_slot.map_or(0, |pos| self.tsg_gr_ctxs.as_slice()[pos].vram);
        let vram = if reusable != 0 { reusable } else {
            let Some(base) = self.alloc_vram(mapped_bytes, 0x1000) else { return (0, 0) };
            base
        };
        let extra = mapped_bytes - image_pages;
        if !self.copy_context_image(vram, self.gr_ctx_vram, main_sz)
            || (extra != 0 && (!self.clear_owned_vram(vram + image_pages, extra)
                || !self.verify_zeroed_vram(vram + image_pages, extra)))
        {
            self.vram_cursor = cursor;
            return (0, 0);
        }
        self.flush_bus();
        let slot = TsgGrCtx { active: true, group_id, vram, allocated_bytes: mapped_bytes, mapped_context: None };
        if let Some(pos) = free_slot {
            self.tsg_gr_ctxs.as_mut_slice()[pos] = slot;
        } else if self.tsg_gr_ctxs.push(slot).is_none() {
            self.vram_cursor = cursor;
            return (0, 0);
        }
        (vram, resource_bytes)
    }

    pub(crate) fn commit_context_pointer(&mut self, instance: Instance, entries: &[PromoteEntry]) -> NvStatus {
        for entry in entries {
            if entry.buffer_id == 0 && entry.gpu_virt_addr != 0 {
                // Commit NV_RAMIN_ENGINE_WFI_PTR_LO/HI (0x210/0x214): `_nv027693rm`
                // writes `(va & !0xfff) | 4` (VIRTUAL=4, VID_MEM=0) and `(va >> 32) & 0xff`,
                // and `_nv028292rm` sets RAMFC +0xac bit 16 (matching `_nv019334rm`).
                let va = entry.gpu_virt_addr;
                let lo = ((va as u32) & !0xfff) | 0x4;
                let hi = ((va >> 32) as u32) & 0xff;
                self.pramin_write32(instance.address + 0x210, lo);
                self.pramin_write32(instance.address + 0x214, hi);
                let ramfc_ac = self.pramin_read32(instance.address + 0xac);
                self.pramin_write32(instance.address + 0xac, ramfc_ac | 0x1_0000);
                self.flush_bus();
            }
        }
        status::OK
    }

    /// Called only after native UVM mapped the private group resource in the
    /// channel's registered address space. Never modify a published image.
    #[inline(never)]
    pub fn prepare_native_group(&mut self, group: u32, space: u64, va: u64) -> NvStatus {
        let Some(index) = self.tsg_gr_ctxs.iter().position(|s| s.active && s.group_id == group)
            else { return status::INVALID_STATE };
        let slot = self.tsg_gr_ctxs.as_slice()[index];
        if let Some(previous) = slot.mapped_context {
            return if previous == (space, va) { status::OK } else { status::INVALID_STATE };
        }
        let Some(backing) = self.gm107_golden_backing else { return status::INVALID_STATE };
        let result = nv_rs_core::gpu::gr_golden::prepare_gm107_group_image(
            self.gr_ctx_sizes[0].size, slot.allocated_bytes, va, backing.partitions, |offset, value| {
                let addr = slot.vram.checked_add(offset).ok_or(status::INVALID_ADDRESS)?;
                if !self.for_each_pramin_word(addr, 4, |port| {
                    let mut observed = 0;
                    unsafe {
                        nv_rs_pci_write32(self.pci, port, value) == 0
                            && nv_rs_pci_read32(self.pci, port, &mut observed) == 0 && observed == value
                    }
                }) { return Err(status::INVALID_DATA); }
                Ok(())
            },
        ).and_then(|_| self.gm107_flush_private_image());
        if let Err(error) = result { return error; }
        self.tsg_gr_ctxs.as_mut_slice()[index].mapped_context = Some((space, va));
        status::OK
    }

    /// Returns `(va, phys, size)` triples for the 3 global GR circular buffers
    /// (`BUNDLE_CB`, `PAGEPOOL`, `ATTRIBUTE_CB`) referenced by the saved golden context.
    pub fn global_ctx_buffers_phys(&self) -> [(u64, u64, u64); 3] {
        let attrib_bytes = u64::from(GOLDEN_ATTRIB_CB_SIZE).div_ceil(0x1000) * 0x1000;
        [
            (
                GOLDEN_BUNDLE_CB_VA,
                self.bundle_cb_phys,
                u64::from(GOLDEN_BUNDLE_CB_SIZE),
            ),
            (
                GOLDEN_PAGEPOOL_VA,
                self.pagepool_phys,
                GOLDEN_PAGEPOOL_SIZE,
            ),
            (GOLDEN_ATTRIB_CB_VA, self.attrib_cb_phys, attrib_bytes),
        ]
    }

    #[inline(never)]
    pub fn deactivate(&mut self) {
        self.disable_replayable_fault_buffer();
        self.disarm_pgraph_irq();
        if self.active && !self.pci.is_null() {
            // Exact `_nv028267rm` teardown order (0x20 -> 0x10 -> 0x08/0x04 -> 0x01):
            // 1. Disable all channels ever bound/enabled (`0x800004 + 8*ch |= 0x800`).
            for &ch in self.tracked_channels.as_slice() {
                let reg = CCSR_BASE + 4 + 8 * u64::from(ch);
                let cur = self.rd32(reg);
                self.wr32(reg, cur | 0x800);
            }
            // 2. Preempt all TSGs ever scheduled (`_nv040364rm` + `_nv028338rm`:
            //    write `0x2634 = 0x0100_0000 | tsg`, poll `0x2634 & (1 << 20) == 0`).
            for &entry in self.tracked_tsgs.as_slice() {
                if matches!(entry.runlist, 1..=5) {
                    continue;
                }
                self.wr32(TSG_PREEMPT_REG, 0x0100_0000 | (entry.tsg_id & 0xfff));
                for _ in 0..50_000 {
                    if self.rd32(TSG_PREEMPT_REG) & (1 << 20) == 0 {
                        break;
                    }
                    unsafe { nv_rs_os_busy_us(1) };
                }
            }
            // 3. Stop & drain all used runlists (`_nv028277rm` + `_nv028181rm` + `_nv028101rm`):
            //    disable scheduling (`0x2630`), submit empty runlists (`entries = 0`),
            //    runlist preempt (`0x2638 = mask`, poll `0x2638 & mask == 0`), re-enable `0x2630`.
            if self.used_runlists != 0 {
                let sched = self.rd32(SCHED_DISABLE_REG);
                self.wr32(SCHED_DISABLE_REG, sched | self.used_runlists);
                for rl in 0..MAX_RUNLISTS {
                    if (self.used_runlists >> rl) & 1 != 0 {
                        let idx = usize::from(self.runlist_flip[rl]);
                        let buf = self.runlist_bufs[rl][idx];
                        self.flush_bus();
                        self.wr32(RUNLIST_BASE_REG, (buf >> 12) as u32);
                        self.wr32(RUNLIST_SUBMIT_REG, (rl as u32) << 20);
                        self.runlist_flip[rl] ^= 1;
                    }
                }
                self.wr32(RUNLIST_PREEMPT_REG, self.used_runlists);
                for _ in 0..50_000 {
                    if self.rd32(RUNLIST_PREEMPT_REG) & self.used_runlists == 0 {
                        break;
                    }
                    unsafe { nv_rs_os_busy_us(1) };
                }
                let sched = self.rd32(SCHED_DISABLE_REG);
                self.wr32(SCHED_DISABLE_REG, sched & !self.used_runlists);
            }
            // 4. Unbind all channels ever bound (`_nv027719rm`: `0x800000 + 8*ch = 0`).
            for &ch in self.tracked_channels.as_slice() {
                self.wr32(CCSR_BASE + 8 * u64::from(ch), 0);
            }
            // If a replayable MMU fault (NV_PMC_INTR_0 bit 9 = 0x200) is pending, cancel
            // all stalled replayable faults globally (`REPLAY_CANCEL_GLOBAL` = 4 << 3) so
            // PGRAPH can drain and `gr_unload` never times out.
            if (self.rd32(0x100) & 0x200) != 0 {
                for _ in 0..10_000 {
                    if (self.rd32(0x10_0c80) & 0x00ff_0000) != 0 {
                        break;
                    }
                }
                self.wr32(0x10_0cb8, 0);
                self.wr32(0x10_0cec, 0);
                // TRIGGER | ALL_VA | ALL_PDB | REPLAY_CANCEL_GLOBAL (4<<3) | SYS_MEMBAR | ACK_GLOBALLY
                self.wr32(0x10_0cbc, 0x8000_00e3);
                for _ in 0..10_000 {
                    if (self.rd32(0x10_0c80) & 0x8000) != 0 {
                        break;
                    }
                }
            }
            // Acknowledge any pending FIFO runlist/PGRAPH interrupts so PGRAPH can go idle.
            let rl_evt = self.rd32(0x2a00);
            if rl_evt != 0 {
                self.wr32(0x2a00, rl_evt);
            }
            let gr_intr = self.rd32(0x40_0100);
            if gr_intr != 0 {
                self.wr32(0x40_0100, gr_intr);
            }
            let _ = self.rd32(0x2100);
            self.flush_bus();
            let _ = nv_rs_core::gpu::gr_golden::wait_gr_idle(self);
        }
        self.disarm_pgraph_irq();
        if !self.pci.is_null() {
            for peer_id in 0..8usize {
                let slot = self.p2p_peers[peer_id];
                if slot.remote_gpu_id != 0 {
                    if slot.is_nvlink {
                        nv_rs_core::gpu::nvlink_gv100::clear_hshub_peer(self, peer_id as u8);
                    } else {
                        self.destroy_p2p_mailbox_slot(peer_id as u8);
                    }
                }
            }
        }
        for slot in self.p2p_peers.iter_mut() {
            unsafe { core::ptr::write_volatile(slot, P2pPeerSlot::empty()) };
        }
        self.nvlink_ready = false;
        self.nvlink_phy_init_done = false;
        for link in self.nvlink_links.iter_mut() {
            unsafe {
                core::ptr::write_volatile(
                    link,
                    nv_rs_core::gpu::nvlink::NvlinkLiveLinkInfo {
                        active: false,
                        remote_gpu_id: 0,
                        remote_link: 0,
                    },
                );
            }
        }
        self.used_runlists = 0;
        self.clear_and_free();
        self.clear_pfifo_pbdma_intrs();
        self.active = false;
        self.gr_ctx_vram = 0;
        self.bundle_cb_phys = 0;
        self.pagepool_phys = 0;
        self.attrib_cb_phys = 0;
        self.bar1_identity_base = 0;
        self.rm_default_pdb = 0;
        self.gpu_id = 0;
        self.pci = core::ptr::null_mut();
    }

    /// What this engine was doing, for the legacy teardown's precondition.
    pub fn legacy_state(&self) -> nv_rs_core::gpu::legacy_activation::LegacyEngineState {
        use nv_rs_core::gpu::legacy_activation::{LegacyArchitecture, LegacyEngineState};
        LegacyEngineState {
            // Only the GM107 is qualified for the legacy teardown. Every
            // other part, including another Maxwell or Pascal, has a
            // different sequence or is not qualified at all.
            architecture: match self.arch_mode {
                EngineArchMode::Maxwell(nv_rs_core::gpu::legacy_hal::chip::ChipId::Gm107) => {
                    LegacyArchitecture::Gm107
                }
                _ => LegacyArchitecture::Other,
            },
            tracked_channels: self.tracked_channels.len(),
            tracked_tsgs: self.tracked_tsgs.len(),
            used_runlists: self.used_runlists,
            irq_armed: self.irq_armed,
            // The interrupt handle is owned on its own: it is acted on even
            // when the interrupt was never armed.
            irq_handle: !self.irq_handle.is_null(),
            fault_ring: self.fault_ring.enabled || !self.fault_ring_cpu.is_null(),
            // The rest of the engine's tracked state counts as work too: a
            // per-TSG context, a UVM runlist entry, a PRAMIN depth, NVLink
            // and a peer link are all things the engine put to work.
            tsg_contexts: self.tsg_gr_ctxs.len(),
            uvm_runlists: self.uvm_rl_entries.iter().filter(|r| !r.is_empty()).count(),
            pramin_depth: self.pramin_depth,
            nvlink_ready: self.nvlink_ready,
            peer_links: self
                .p2p_peers
                .iter()
                .filter(|p| p.refcount != 0 || p.hw_linked)
                .count(),
        }
    }

    /// The teardown of an idle legacy (Maxwell/Pascal pre-GSP) engine.
    ///
    /// This is not the GV100 teardown. An idle legacy engine never bound a
    /// channel, never scheduled a TSG, never used a runlist and never armed
    /// an interrupt, so there is nothing to write to the hardware. The GV100
    /// sequence would write registers that mean something else on this chip,
    /// among them the fourteen PBDMA interrupt registers.
    ///
    /// It does not stop the UVM fault poller either. That poller is global
    /// and a GM107 never started it, so stopping it here would silence the
    /// fault service of every other GPU in the driver. It is also the one
    /// step of the GV100 teardown that waits for a worker, and that worker
    /// can take the node lock the teardown runs under.
    ///
    /// The steps are the core's, so that the list cannot grow a register step
    /// without the test that watches it failing.
    #[inline(never)]
    pub fn deactivate_legacy(
        &mut self,
    ) -> nv_rs_core::gpu::legacy_activation::LegacyTeardownOutcome {
        use nv_rs_core::gpu::legacy_activation::LegacyTeardownOutcome;
        // The precondition is checked before anything is erased: an engine
        // that did something has hardware state that a teardown writing no
        // register would leave behind, so it is refused and nothing changes.
        if self.gm107_scratch_may_be_current || !self.legacy_state().is_idle() {
            return LegacyTeardownOutcome::NotIdle;
        }
        if !self.release_gm107_userd() {
            return LegacyTeardownOutcome::BindingReleaseFailed;
        }
        self.run_legacy_teardown_steps();
        LegacyTeardownOutcome::TornDown
    }

    /// Undoes a legacy activation that the engine pool cannot discover.
    ///
    /// It runs the same steps as the idle teardown, and it runs them without
    /// the idle precondition. The precondition exists for the teardown of an
    /// engine that may have been put to work; it must not refuse to undo an
    /// activation that was made a moment ago and that did nothing, which is
    /// idle by construction.
    ///
    /// It writes no register either: the steps are the same steps, and the
    /// step list has no register step.
    pub fn undo_legacy_activation(&mut self) {
        if !self.gm107_scratch_may_be_current && self.release_gm107_userd() {
            self.run_legacy_teardown_steps();
        }
    }

    // The physical M10 PTOP and stock trace identify CE0 and CE2. Only
    // claim engines that were disabled when this activation started.
    fn enable_m10_copy_engines(&mut self) -> Result<(), NvStatus> {
        let mut io = Gm107Bar1Registers(self.pci);
        for (bit, control) in [(1 << 6, 0x104f10), (1 << 21, 0x106f10)] {
            let before = io.read32(0x200)?;
            if before & bit != 0 {
                continue;
            }
            io.write32(0x200, before | bit)?;
            self.gm107_owned_ce_bits |= bit;
            let value = io.read32(control)?;
            unsafe { nv_rs_bringup_note(self.pci, control, value) };
            // The stock trace observed zero on this board. The RM routine
            // at 0x1686d0 changes bit 0 according to an object flag. Accept
            // the captured input only until other initial states are verified.
            if value != 0 {
                return Err(status::INVALID_STATE);
            }
            io.write32(control, value)?;
        }
        Ok(())
    }

    fn release_m10_copy_engines(&mut self) -> Result<(), NvStatus> {
        let mut io = Gm107Bar1Registers(self.pci);
        for bit in [1 << 21, 1 << 6] {
            if self.gm107_owned_ce_bits & bit != 0 {
                let before = io.read32(0x200)?;
                io.write32(0x200, before & !bit)?;
                self.gm107_owned_ce_bits &= !bit;
            }
        }
        Ok(())
    }

    fn configure_m10_fifo_settings(&mut self) -> Result<(), NvStatus> {
        let mut io = Gm107Bar1Registers(self.pci);
        let saved = nv_rs_core::fifo::gm107::FifoSettings::capture(&mut io)?;
        let mut base = 0;
        if unsafe { nv_rs_pci_bar1_config_address(self.pci, &mut base) } != 0 {
            return Err(status::INVALID_STATE);
        }
        let fb = if GM107_DIAG_KEEP_FB_TIMEOUT {
            nv_rs_core::fifo::gm107::FbTimeout::KeepCaptured
        } else {
            nv_rs_core::fifo::gm107::FbTimeout::Stock
        };
        let floorsweep = if GM107_FLOORSWEEP {
            Some(&mut self.gm107_floorsweep)
        } else {
            None
        };
        self.gm107_fifo_settings
            .insert(saved)
            .apply_with(&mut io, base, fb, floorsweep)?;
        if GM107_FLOORSWEEP {
            // Proof that the block ran, plus the geometry it computed. Without
            // these a run cannot tell "the block did not help" apart from
            // "the block never executed": the standalone half captures no
            // MMIO, so nothing else in its artifacts can answer that.
            unsafe {
                nv_rs_bringup_note(self.pci, 0x4d56_0001, self.gm107_floorsweep.gpcs);
                nv_rs_bringup_note(self.pci, 0x4d56_0002, self.gm107_floorsweep.total);
                nv_rs_bringup_note(self.pci, 0x4d56_0003, self.gm107_floorsweep.row_offset);
                nv_rs_bringup_note(self.pci, 0x4d56_0004, self.gm107_floorsweep.share);
                nv_rs_bringup_note(self.pci, 0x4d56_0005, self.gm107_floorsweep.written as u32);
            }
        }
        Ok(())
    }

    fn release_gm107_userd(&mut self) -> bool {
        // Runs first, so a refused FifoSettings restore cannot leave the
        // floorsweep registers programmed. A no-op when the block never ran.
        if self
            .gm107_floorsweep
            .restore(&mut Gm107Bar1Registers(self.pci))
            .is_err()
        {
            return false;
        }
        if let Some(settings) = self.gm107_fifo_settings.as_mut() {
            if settings.restore(&mut Gm107Bar1Registers(self.pci)).is_err() { return false }
            self.gm107_fifo_settings = None;
        }
        if self.release_m10_copy_engines().is_err() { return false }
        let Some(binding) = self.gm107_userd_binding.as_ref() else { return true };
        let result = binding.release(&mut Gm107Bar1Registers(self.pci));
        unsafe { nv_rs_bringup_note(self.pci, 0x4d55_000f, result.err().unwrap_or(status::OK).0) };
        if result.is_err() { return false }
        self.gm107_userd_binding = None;
        true
    }

    /// The steps of the idle legacy teardown, run unconditionally.
    ///
    /// This is the only place the steps are run, so that the teardown and
    /// the undo of an activation cannot drift apart, and so that neither can
    /// grow a register write without the test in the core that watches the
    /// step list failing.
    fn run_legacy_teardown_steps(&mut self) {
        use nv_rs_core::gpu::legacy_activation::{LegacyTeardownStep, LEGACY_IDLE_TEARDOWN};
        for step in LEGACY_IDLE_TEARDOWN {
            match step {
                LegacyTeardownStep::ReleaseReservedMemory => {
                    self.used_runlists = 0;
                    self.clear_and_free();
                }
                LegacyTeardownStep::ClearEngineState => {
                    self.active = false;
                    self.gr_ctx_vram = 0;
                    self.gr_ctx_count = 0;
                    self.previous_video =
                        nv_rs_core::gpu::legacy_activation::VideoPublication::new(None);
                    self.gpu_id = 0;
                    self.pci = core::ptr::null_mut();
                    // The reservation's own bookkeeping goes with the engine.
                    // The reserved memory itself was released by the step
                    // above.
                    self.gm107_userd_tables = None;
                    self.gm107_context_tables = None;
                    self.gm107_golden_backing = None;
                    self.gm107_image_destination = None;
                    self.gm107_generation_attempted = false;
                    self.gm107_tlb_observed = 0;
                    self.gm107_sample_channels.fill(None);
                    self.gm107_queue_samples = 0;
                    self.vram_cursor = 0;
                    self.vram_floor = 0;
                    self.dummy_page = 0;
                }
                LegacyTeardownStep::RegisterWrite => {
                    // The idle legacy teardown writes no register. Reaching
                    // this arm means the step list changed, and the legacy
                    // teardown would then have to be qualified again.
                    debug_assert!(false, "the legacy teardown writes no register");
                }
            }
        }
    }

    /// Clears one GV100 hardware PCIe P2P Mailbox peer slot (`_nv018452rm`
    /// `busDestroyMailbox_GP100`/`GV100`).
    #[inline(never)]
    pub fn destroy_p2p_mailbox_slot(&self, peer_id: u8) {
        if self.pci.is_null() || peer_id >= 8 {
            return;
        }
        let off = u64::from(peer_id) * 0x40;
        self.wr32(0x13_9048 + off, 0);
        self.wr32(0x13_904c + off, 0);
        self.wr32(0x13_9050 + off, 0);
        self.wr32(0x13_9054 + off, 0);
        self.wr32(0x13_9058 + off, 0);
        self.wr32(0x13_905c + off, 0);
        self.wr32(0x13_92fc + off, 0);
        self.wr32(0x13_9300 + off, 0);
        self.wr32(0x13_9064 + off, 0x7_ffff);
    }

    /// A detached UVM root may be freed only after the hardware acknowledges
    /// the invalidate and completes the framebuffer flush.
    pub fn gm107_retire_directory(&self, root: u64) -> bool {
        if self.pci.is_null() || !self.active || root == 0 { return false; }
        // Claude.md §19: never free a root while the host may still fetch through
        // it. Refusal leaves the tree pending_release until the engine reports the
        // channels gone or the C side reports MASTER == 0 and TRPND == 0.
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) && self.gm107_refuse_release() {
            unsafe { nv_rs_bringup_note(self.pci, NOTE_GM107_RESIDENCY | 0xf000, (root >> 12) as u32) };
            return false;
        }
        let mut io = Gm107Bar1Registers(self.pci);
        nv_rs_core::mmu::gm107_bar1::invalidate_coherent_root(&mut io, root).is_ok()
    }

    /// Issues an architecture-exact GPU MMU TLB invalidate + FB flush:
    /// - Maxwell (`GM107`–`GM206`): `_nv040940rm` + `_nv040663rm` (`0x100cb8` only, never `0x100cec`).
    /// - Pascal (`GP100`–`GP108`): `_nv040941rm` + `_nv040663rm` (`0x100cb8` + `0x100cec`).
    /// - Volta (`GV100`): existing exact GV100 sequence (unchanged).
    #[inline(never)]
    pub fn flush_tlb(&mut self, pdb_phys: u64) {
        if !self.active || pdb_phys == 0 {
            return;
        }
        match self.arch_mode {
            EngineArchMode::Maxwell(_) => {
                let ops = mmu_v1::encode_tlb_invalidate_mmio(mmu_v1::TlbInvalidateParams {
                    pdb_phys,
                    pdb_is_sysmem: true,
                    all_va: true,
                    all_pdb: true,
                    hubtlb_only: false,
                    sys_membar: true,
                    ack_type: 1,
                });
                for op in ops {
                    let value = self.exec_legacy_mmio(op);
                    if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
                        if let MmioOp::Poll32 { mask, expect, .. } = op {
                            // Reuse the poll's final read. Record the first occurrence
                            // of each outcome without extending the hardware sequence.
                            let outcome = if value == u32::MAX { 4 } else if value & mask == expect { 1 } else { 2 };
                            if self.gm107_tlb_observed & outcome == 0 {
                                self.gm107_tlb_observed |= outcome;
                                unsafe { nv_rs_bringup_note(self.pci, 0x4d54_1000 + u32::from(outcome), value) };
                            }
                        }
                    }
                }
                self.flush_bus();
                return;
            }
            EngineArchMode::Pascal(_) => {
                let ops = mmu_v2_pascal::encode_tlb_invalidate_mmio(
                    mmu_v2_pascal::TlbInvalidateParams {
                        pdb_phys,
                        pdb_is_sysmem: true,
                        all_va: true,
                        all_pdb: true,
                        replay_mode: 0,
                        sys_membar: true,
                        ack_type: 1,
                        cache_level: 0,
                    },
                );
                for op in ops {
                    self.exec_legacy_mmio(op);
                }
                self.flush_bus();
                return;
            }
            EngineArchMode::VoltaGv100 | EngineArchMode::GspRm(_) => {}
        }
        for _ in 0..10_000 {
            if self.rd32(0x10_0c80) & 0x00ff_0000 != 0 {
                break;
            }
        }
        let lo = (((pdb_phys >> 12) as u32) << 4) | 0x2;
        let hi = ((pdb_phys >> 40) & 0xf_ffff) as u32;
        self.wr32(0x10_0cb8, lo);
        self.wr32(0x10_0cec, hi);
        self.wr32(0x10_0cbc, 0x8000_00c3);
        for _ in 0..10_000 {
            if self.rd32(0x10_0c80) & 0x8000 != 0 {
                break;
            }
        }
        self.flush_bus();
    }

    /// Executes one `legacy_hal::MmioOp` against this GPU's BAR0 space.
    #[inline(never)]
    fn exec_legacy_mmio(&self, op: MmioOp) -> u32 {
        match op {
            MmioOp::Write32 { reg, val } => {
                self.wr32(u64::from(reg), val);
                0
            }
            MmioOp::Read32 { reg } => self.rd32(u64::from(reg)),
            MmioOp::Poll32 { reg, mask, expect } => {
                let mut v = 0u32;
                for _ in 0..10_000 {
                    v = self.rd32(u64::from(reg));
                    if (v & mask) == expect {
                        break;
                    }
                }
                v
            }
        }
    }

    /// Byte-wise volatile reset of MIG and PMU loop state (avoids LLVM `memset`/`memcpy` GOT relocs).
    #[inline(never)]
    fn reset_mig_and_pmu_defaults(&mut self, active_fan: bool) {
        self.mig_mgr.hw_supported = false;
        self.mig_mgr.mig_enabled = false;
        self.mig_mgr.static_info_ready = false;
        self.mig_mgr.active_swizzle_mask = 0;
        self.mig_mgr.used_mem_slices = 0;
        self.mig_mgr.instance_count = 0;
        self.mig_mgr.ci_count = 0;
        for inst in self.mig_mgr.instances.iter_mut() {
            unsafe { core::ptr::write_volatile(&mut inst.valid, false) };
        }
        for ci in self.mig_mgr.compute_instances.iter_mut() {
            unsafe { core::ptr::write_volatile(&mut ci.valid, false) };
        }
        self.clock_perf.current_pstate = 0;
        for c in self.clock_perf.perf_counters.iter_mut() {
            unsafe { core::ptr::write_volatile(c, 0) };
        }
        self.power_policy.disabled = false;
        self.power_policy.policy_type = 1;
        self.power_policy.limit_mw = self.power_policy.default_limit_mw;
        self.fan_policy = if active_fan {
            FanPolicyState::active_default()
        } else {
            FanPolicyState::passive_board()
        };
        self.last_throttle = ThermalThrottleLevel::Nominal;
    }

    /// Stage the private GM107 BAR1 hierarchy while the engine is idle.
    /// No BAR1 bind or FIFO enable occurs here.
    #[inline(never)]
    fn prepare_gm107_userd_tables(&self, tables: &nv_rs_core::gpu::legacy_activation::UserdTables) -> bool {
        let Ok([root, _, leaf]) = mmu_v1::init_levels_gm10x(17) else { return false };
        self.pramin_zero(tables.root, root.table_bytes());
        self.pramin_zero(tables.leaf, leaf.table_bytes());
        self.pramin_zero(tables.instance, 4096);
        tables.entries(|address, value| {
            if address == tables.instance + 0x200 {
                self.pramin_write32(address + 4, (value >> 32) as u32);
                self.pramin_write32(address, value as u32);
            } else {
                self.pramin_write64(address, value);
            }
        });
        self.flush_bus();
        let mut checked = 0u32;
        let mut mismatch = false;
        tables.entries(|address, expected| {
            let lo = self.pramin_read32(address);
            let hi = self.pramin_read32(address + 4);
            if (u64::from(hi) << 32 | u64::from(lo)) != expected {
                mismatch = true;
            }
            checked += 1;
        });
        unsafe { nv_rs_bringup_note(self.pci, 0x4d55_0001, if mismatch { u32::MAX } else { checked }) };
        // A cold guest can inherit an enabled BAR1 instance. Record the current
        // owner and FIFO base before attempting to publish a private mapping.
        // A failed MMIO read must remain distinguishable from an idle register.
        for (reg, note) in [
            (nv_rs_core::mmu::bar1_setup::BAR1_BLOCK, 0x4d55_0002),
            (nv_rs_core::mmu::bar1_setup::BIND_STATUS, 0x4d55_0003),
            (0x2254, 0x4d55_0004),
            (0x1714, 0x4d55_000b),
            (0x100c80, 0x4d55_000c),
            (0x17e264, 0x4d55_000d),
        ] {
            let mut value = 0;
            let rc = unsafe { nv_rs_pci_read32(self.pci, u64::from(reg), &mut value) };
            unsafe { nv_rs_bringup_note(self.pci, note, if rc == 0 { value } else { u32::MAX }) };
        }
        !mismatch
    }

    /// Exercise the newly built translation before any channel owns the slab.
    /// A changing word distinguishes this mapping from stale or zero-filled VRAM.
    #[inline(never)]
    fn publish_gm107_userd(
        &mut self,
        tables: &nv_rs_core::gpu::legacy_activation::UserdTables,
        slab: nv_rs_core::gpu::legacy_activation::UserdSlab,
    ) -> bool {
        let saved = self.pramin_read32(slab.base());
        let pci = self.pci;
        let mut reads = 0;
        let result = nv_rs_core::mmu::gm107_bar1::acquire(
            &mut Gm107Bar1Registers(pci), tables.instance, tables.root, tables.va, |_| {
                if unsafe { nv_rs_pci_bar1_map(pci, tables.va, slab.bytes()) } != 0 {
                    return Err(status::INVALID_ADDRESS);
                }
                let mut result = Ok(());
                for marker in [0x6d31_a075, 0x92ce_5f8a] {
                    self.pramin_write32(slab.base(), marker);
                    self.flush_bus();
                    let mut value = 0;
                    let backing = self.pramin_read32(slab.base());
                    let rc = unsafe { nv_rs_pci_bar1_read32(pci, 0, &mut value) };
                    unsafe {
                        nv_rs_bringup_note(pci, 0x4d55_0007, marker);
                        nv_rs_bringup_note(pci, 0x4d55_0008, backing);
                        nv_rs_bringup_note(pci, 0x4d55_0009, rc as u32);
                        if rc == 0 {
                            nv_rs_bringup_note(pci, 0x4d55_000a, value);
                        }
                    }
                    if rc != 0 || value != marker || backing != marker {
                        result = Err(status::INVALID_DATA);
                        break;
                    }
                    reads += 1;
                }
                self.pramin_write32(slab.base(), saved);
                self.flush_bus();
                // The translated slab is private and FIFO snooping is still disabled.
                if result.is_ok() {
                    let rc = unsafe { nv_rs_pci_bar1_clear_userd(pci, slab.bytes()) };
                    unsafe { nv_rs_bringup_note(pci, 0x4d55_0013, if rc == 0 { slab.bytes() as u32 } else { u32::MAX }) };
                    if rc != 0 { result = Err(status::INVALID_DATA); }
                }
                unsafe { nv_rs_pci_bar1_unmap(pci) };
                result
            },
        );
        unsafe {
            nv_rs_bringup_note(pci, 0x4d55_0005, reads);
            nv_rs_bringup_note(pci, 0x4d55_0006, result.as_ref().err().copied().unwrap_or(status::OK).0);
        }
        self.gm107_userd_binding = result.ok();
        if self.gm107_userd_binding.is_some() {
            unsafe { nv_rs_bringup_note(pci, 0x4d55_000e, self.rd32(0x2254)) };
            true
        } else {
            false
        }
    }

    /// Activates the live engine for a Maxwell (`GM107`–`GM206`) or Pascal (`GP100`–`GP108`)
    /// GPU using `nv_rs_core::gpu::legacy_hal`.
    #[inline(never)]
    pub fn activate_legacy(
        &mut self,
        gpu_id: u32,
        pci: *mut c_void,
        profile: &'static LegacyChipProfile,
        main_ctx_size: u64,
        vram_floor: u64,
        vram_cursor: u64,
        previous_video: Option<nv_rs_core::rmapi::memory::VideoRegion>,
        m10_bar1_size: Option<u64>,
    ) -> bool {
        // The main graphics context size is discovered from the FECS. A
        // missing size is refused here rather than replaced: an invented
        // size would mis-size the reservation below and the zeroing that
        // follows it, and the boot entry point refuses the same case
        // before it ever reaches this function.
        if main_ctx_size == 0 {
            return false;
        }
        let main_sz = main_ctx_size;
        // The whole reservation is computed before the engine is changed, with
        // the allocator's own arithmetic, so that an activation that cannot
        // be satisfied leaves the slot exactly as it was: no address reserved,
        // no memory written, no state published.
        let Some(plan) = nv_rs_core::gpu::legacy_activation::vram_plan::<MAX_RUNLISTS>(
            vram_cursor,
            vram_floor,
            main_sz,
            RUNLIST_BYTES,
        ) else {
            return false;
        };
        let userd = if profile.id == ChipId::Gm107 {
            let Some(slab) = nv_rs_core::gpu::legacy_activation::UserdSlab::reserve(
                plan.cursor, vram_floor, profile.max_channels,
            ) else {
                return false;
            };
            Some(slab)
        } else {
            None
        };
        let tables = match (userd, m10_bar1_size) {
            (Some(slab), Some(bytes)) => {
                let Some(tables) = nv_rs_core::gpu::legacy_activation::UserdTables::reserve(
                    slab, vram_floor, bytes,
                ) else {
                    return false;
                };
                // These are unpublished allocations inside the engine's private
                // region. Restore the slot's PCI field even when readback fails.
                let saved = self.pci;
                self.pci = pci;
                let verified = self.configure_m10_fifo_settings().is_ok()
                    && self.prepare_gm107_userd_tables(&tables)
                    && self.publish_gm107_userd(&tables, slab)
                    && self.enable_m10_copy_engines().is_ok();
                if !verified {
                    let released = self.release_gm107_userd();
                    unsafe { nv_rs_bringup_note(pci, 0x4d55_0020, u32::from(released)) };
                }
                self.pci = saved;
                if !verified {
                    return false;
                }
                Some(tables)
            }
            _ => None,
        };
        self.gpu_id = gpu_id;
        self.pci = pci;
        self.arch_mode = if profile.id.is_maxwell() {
            EngineArchMode::Maxwell(profile.id)
        } else {
            EngineArchMode::Pascal(profile.id)
        };
        self.num_channels = profile.max_channels;
        // The video region the node carried before this activation is kept,
        // so that the teardown restores it instead of clearing it.
        self.previous_video = nv_rs_core::gpu::legacy_activation::VideoPublication::new(previous_video);
        for owner in &mut self.gm107_page_owners {
            // Keep reset in the module without a compiler-generated GOT call.
            unsafe { core::ptr::write_volatile(owner, 0) };
        }
        self.gm107_userd_tables = tables;
        self.vram_cursor = tables.map_or_else(
            || userd.map_or(plan.cursor, |slab| slab.base()),
            |tables| tables.instance,
        );
        self.vram_floor = vram_floor;
        self.reset_mig_and_pmu_defaults(true);
        self.used_runlists = 0;
        self.tracked_tsgs.clear_and_free();
        self.tracked_channels.clear_and_free();
        self.gm107_chan_tsg.clear_and_free();
        self.gm107_reset_residency();
        self.pramin_zero(plan.dummy_page.address, 0x1000);
        self.dummy_page = plan.dummy_page.address;
        for (buf, address) in self.runlist_bufs.iter_mut().flatten().zip(plan.runlist_addresses()) {
            *buf = address;
        }
        self.runlist_flip.fill(0);
        self.gr_ctx_sizes[0] = ContextBuffer {
            size: main_sz,
            alignment: 0x1000,
        };
        self.gr_ctx_sizes[1] = ContextBuffer {
            size: 0x1000,
            alignment: 0x1000,
        };
        self.gr_ctx_count = 2;
        // vram_plan reserved full pages below the runlist pool. Clear the
        // final mapped page as well, while keeping the reported payload size.
        self.pramin_zero(plan.context.address, main_sz.next_multiple_of(4096));
        // The GM107 reservation is cleared above. Publish a template only once
        // FECS has saved an initialized context into it.
        self.gm107_image_destination = (profile.id == ChipId::Gm107).then_some(plan.context.address);
        self.gr_ctx_vram = if profile.id == ChipId::Gm107 { 0 } else { plan.context.address };
        self.active = true;
        true
    }

    /// Configures MIG hardware capability based on GPU architecture family:
    /// Ampere (`GA100`+), Hopper (`GH100`), Blackwell (`GB100`+) support MIG;
    /// Volta (`GV100`), Maxwell, Pascal remain hardware-faithfully disabled.
    #[allow(dead_code)]
    pub fn configure_mig_for_arch(&mut self, family: ArchFamily) {
        let supported = matches!(
            family,
            ArchFamily::Ampere
                | ArchFamily::Hopper
                | ArchFamily::Blackwell1
                | ArchFamily::Blackwell2
                | ArchFamily::Rubin
        );
        self.mig_mgr.hw_supported = supported;
        self.mig_mgr.static_info_ready = supported;
    }

    #[allow(dead_code)]
    pub fn mig_set_mode(&mut self, enable: bool) -> NvStatus {
        match self.mig_mgr.set_mig_mode(enable) {
            Ok(()) => NvStatus::OK,
            Err(code) => NvStatus(code),
        }
    }

    #[allow(dead_code)]
    pub fn mig_create_gpu_instance(
        &mut self,
        swizzle_id: u32,
        profile: MigGiProfile,
    ) -> Result<MigGpuInstance, NvStatus> {
        self.mig_mgr
            .create_gpu_instance(swizzle_id, profile)
            .map_err(NvStatus)
    }

    #[allow(dead_code)]
    pub fn mig_create_compute_instance(
        &mut self,
        gi_swizzle_id: u32,
        gpc_count: u8,
    ) -> Result<MigComputeInstance, NvStatus> {
        self.mig_mgr
            .create_compute_instance(gi_swizzle_id, gpc_count)
            .map_err(NvStatus)
    }

    #[allow(dead_code)]
    pub fn mig_get_partition(&self, swizzle_id: u32) -> Result<MigGpuInstance, NvStatus> {
        self.mig_mgr
            .get_partition_by_swizzle_id(swizzle_id)
            .map_err(NvStatus)
    }

    /// Dynamic PMU thermal/fan/power/P-state control loop tick:
    /// reads `NV_THERM_TEMP1_SENSOR_TSENSE(0)` (`0x20460`), evaluates `ThermalPolicyState`,
    /// updates `FanPolicyState` PWM curve, and steps `ClockPerfTable` P-state when throttling.
    #[inline(never)]
    pub fn pmu_control_tick(&mut self) -> (NvTemp, ThermalThrottleLevel, u8) {
        let raw = self.rd32(u64::from(NV_THERM_TEMP1_SENSOR_TSENSE_BASE));
        let temp = if (raw & 0x6000_0000) != 0 {
            NvTemp::from_tsense_raw(raw)
        } else {
            NvTemp::from_celsius(45)
        };
        let level = self.thermal_policy.evaluate(temp);
        self.last_throttle = level;
        let pct = self.fan_policy.curve_pct(
            temp,
            NvTemp::from_celsius(40),
            self.thermal_policy.target_temp,
        );
        self.fan_policy.current_pct = pct;
        let target_pstate = match level {
            ThermalThrottleLevel::Nominal => 0,
            ThermalThrottleLevel::AcousticCap | ThermalThrottleLevel::HardwareSlowdown => 2,
            ThermalThrottleLevel::EmergencyShutdown => 8,
        };
        let _ = self.clock_perf.set_pstate(target_pstate);
        (temp, level, pct)
    }

    /// `_nv058605rm` (`0x20802609`): serialize 0x38-byte power policy status.
    #[inline(never)]
    pub fn pmu_get_power_status(&self, out: &mut [u8; 0x38]) -> NvStatus {
        match self.power_policy.serialize_status_0x38(out) {
            Ok(()) => NvStatus::OK,
            Err(code) => NvStatus(code),
        }
    }

    /// `_nv058606rm` (`0x20802620`): apply 0x38-byte power policy control and latch 16B PMU RPC.
    #[inline(never)]
    pub fn pmu_apply_power_control(&mut self, inp: &[u8; 0x38]) -> NvStatus {
        match self.power_policy.apply_control_0x38(inp) {
            Ok(rpc) => {
                self.last_pmu_rpc = rpc;
                NvStatus::OK
            }
            Err(code) => NvStatus(code),
        }
    }

    /// `_nv058570rm` (`0x20802608`): return fan cooler control mode (`0=Auto, 1=Manual, 2=Unsupported`).
    pub const fn pmu_get_fan_mode(&self) -> u8 {
        self.fan_policy.mode as u8
    }

    /// `_nv058684rm` (`0x20802607`): validate single clock domain bit.
    pub const fn pmu_validate_clock_domain(&self, domain_bit: u32) -> NvStatus {
        match self.clock_perf.validate_single_domain(domain_bit) {
            Ok(()) => NvStatus::OK,
            Err(code) => NvStatus(code),
        }
    }

    /// `_nv058506rm` (`0x20802069`): read perf counter by index (`0..5`).
    #[allow(dead_code)]
    pub const fn pmu_get_perf_counter(&self, index: u32) -> Result<u32, NvStatus> {
        match self.clock_perf.get_perf_counter(index) {
            Ok(v) => Ok(v),
            Err(code) => Err(NvStatus(code)),
        }
    }

    /// Clears GV100 PGRAPH HWW / SM warp+global exception status registers matching
    /// 580.178.04 (`_nv032269rm` + `_nv032291rm`) so `NV_PGRAPH_INTR` bit 21 (`0x200000`)
    /// deasserts and FECS can preempt the faulting TSG cleanly.
    #[inline(never)]
    pub fn rc_clear_pgraph_exceptions(&mut self) {
        if !self.active || self.pci.is_null() {
            return;
        }
        // Clear FE / MEMFMT / SKED HWW ESRs (bit 30 = RESET, `_nv032269rm`).
        for reg in [0x40_4000u64, 0x40_4600, 0x40_4490] {
            let v = self.rd32(reg);
            self.wr32(reg, v | 0x4000_0000);
        }
        // Broadcast TPC (`0x419800`): GV100 SM0/SM1 HWW warp & global ESRs (`_nv032291rm`).
        // SM0/SM1 HWW_WARP_ESR (`+0x730` / `+0x7b0`) = 0;
        // SM0/SM1 HWW_GLOBAL_ESR (`+0x734` / `+0x7b4`) = W1C;
        // TPC SM_HWW_GLOBAL_ESR (`+0x614`) = W1C.
        self.wr32(0x41_9f30, 0);
        self.wr32(0x41_9fb0, 0);
        self.wr32(0x41_9f34, 0xffff_ffff);
        self.wr32(0x41_9fb4, 0xffff_ffff);
        self.wr32(0x41_9e14, 0xffff_ffff);
        // Broadcast GPC HWW ESRs (`_nv032269rm` / `_nv032296rm` / `_nv032287rm`).
        for reg in [0x41_8900u64, 0x41_8824, 0x41_9028] {
            let v = self.rd32(reg);
            self.wr32(reg, v | 0x4000_0000);
        }
        // Acknowledge PGRAPH_INTR and ensure PGRAPH_FIFO is enabled.
        for _ in 0..16 {
            let gr_intr = self.rd32(0x40_0100);
            if gr_intr == 0 {
                break;
            }
            self.wr32(0x40_0100, gr_intr);
            let ctl = self.rd32(0x40_0500);
            if (ctl & 1) == 0 {
                self.wr32(0x40_0500, ctl | 1);
            }
        }
        self.flush_bus();
    }

    /// Clears post-fault HUB/PFIFO/PGRAPH exception interrupts, resets stuck PGRAPH ctxsw
    /// state, preempts `runlist`, and drains PGRAPH back to idle.
    /// Returns `(gr_status_0x400700, fecs_ctx_0x409b00, eng_status_0x2640)`.
    #[inline(never)]
    pub fn rc_clear_engine_faults(&mut self, runlist: u32) -> (u32, u32, u32) {
        if !self.active || self.pci.is_null() {
            return (0, 0, 0);
        }
        let rl_bit = 1u32 << (runlist & 31);
        // 1. Disable scheduling on the faulting runlist (`0x2630`).
        let sched = self.rd32(SCHED_DISABLE_REG);
        self.wr32(SCHED_DISABLE_REG, sched | rl_bit);

        // 2. Cancel any remaining stalled replayable faults if HUB fault bit (bit 9) is asserted,
        //    and clear `NV_PFB_PRI_MMU_FAULT_STATUS` (`0x100e60` bit 31 = VALID_CLEAR).
        if (self.rd32(0x100) & 0x200) != 0 {
            for _ in 0..10_000 {
                if (self.rd32(0x10_0c80) & 0x00ff_0000) != 0 {
                    break;
                }
            }
            self.wr32(0x10_0cb8, 0);
            self.wr32(0x10_0cec, 0);
            // TRIGGER | ALL_VA | ALL_PDB | REPLAY_CANCEL_GLOBAL (4<<3) | SYS_MEMBAR | ACK_GLOBALLY
            self.wr32(0x10_0cbc, 0x8000_00e3);
            for _ in 0..10_000 {
                if (self.rd32(0x10_0c80) & 0x8000) != 0 {
                    break;
                }
            }
        }
        let fstat = self.rd32(0x10_0e60);
        if fstat != 0 {
            self.wr32(0x10_0e60, 0x8000_0000);
        }
        self.rc_clear_pgraph_exceptions();

        // 3. Isolate the faulted engine in PFIFO (`_nv028316rm` -> `_nv028297rm`):
        //    mask `NV_PFIFO_INTR_EN_0` bit 28 (`0x2140`), trigger `0x2a30 + eng*4 = 0x100`,
        //    poll & W1C `0x259c`, then restore `0x2140`.
        let eng_reg = 0x2a30u64 + u64::from(runlist & 31) * 4;
        let saved_intr_en = self.rd32(0x2140);
        self.wr32(0x2140, saved_intr_en & 0xefff_ffff);
        self.wr32(eng_reg, 0x100);
        for _ in 0..10_000 {
            let fault_id = self.rd32(0x259c);
            if fault_id != 0 {
                self.wr32(0x259c, fault_id);
                break;
            }
            unsafe { nv_rs_os_busy_us(1) };
        }
        self.wr32(0x2140, saved_intr_en);

        // 4. Exact 580.178.04 `_nv033167rm` (`grHaltAndReset`): if PGRAPH is still busy
        //    or stuck on a faulted context, reset GR0 via `NV_PMC_ENABLE` bit 12 + re-run
        //    GR StateLoad (`_nv033298rm`) + PMU ACR FECS/GPCCS bootstrap (`_nv033633rm`)
        //    on the live runtime bring-up thread. Fall back to FECS ctxsw pulse if runtime
        //    reset is unavailable.
        if self.rd32(0x40_0700) != 0
            || (self.rd32(0x40_9b00) & 0x8000_0000) != 0
            || (self.rd32(0x2640) & 0x8000_0000) != 0
        {
            let reset_rc = unsafe { nv_rs_runtime_request_gr_reset(self.pci) };
            if reset_rc != 0 {
                for clk_reg in [0x40_988cu64, 0x41_a88c, 0x40_8a14] {
                    let v = self.rd32(clk_reg);
                    self.wr32(clk_reg, v | 0x10);
                    let _ = self.rd32(clk_reg);
                }
                self.wr32(0x40_9614, 0x70);
                unsafe { nv_rs_os_busy_us(10) };
                let _ = self.rd32(0x40_9614);
                self.wr32(0x40_9614, 0x770);
                unsafe { nv_rs_os_busy_us(10) };
                let _ = self.rd32(0x40_9614);
                for clk_reg in [0x40_988cu64, 0x41_a88c, 0x40_8a14] {
                    let v = self.rd32(clk_reg);
                    self.wr32(clk_reg, v & !0x10);
                    let _ = self.rd32(clk_reg);
                }
            }
            let cur_ctx = self.rd32(0x40_9b00);
            self.wr32(0x40_9b00, cur_ctx & 0x7fff_ffff);
            self.rc_clear_pgraph_exceptions();
        }

        // 5. Clear PFIFO engine fault state (`_nv028142rm`: `0x2a30 + eng*4 = 0`;
        //    `_nv028126rm` / `_nv028124rm`: `0x262c = 1 << runlist`), clear
        //    `NV_PFB_PRI_MMU_FAULT_STATUS` (`0x100e60`), and invalidate MMU TLB.
        self.wr32(eng_reg, 0);
        self.wr32(0x262c, rl_bit);
        if self.rd32(0x10_0e60) != 0 {
            self.wr32(0x10_0e60, 0x8000_0000);
        }
        self.wr32(MMU_INVALIDATE_PDB_REG, 0);
        self.wr32(MMU_INVALIDATE_UPPER_REG, 0);
        // Global HUB + GPC TLB invalidate + REPLAY_START_ACK_ALL so replayable faults
        // are un-cancelled and all TLB entries are flushed.
        self.wr32(MMU_INVALIDATE_REG, 0x8000_00d3);
        for _ in 0..10_000 {
            if self.rd32(MMU_INVALIDATE_REG) & 0x8000_0000 == 0 {
                break;
            }
        }
        self.wr32(MMU_INVALIDATE_REG, 0x8000_00c3);
        for _ in 0..10_000 {
            if self.rd32(MMU_INVALIDATE_REG) & 0x8000_0000 == 0 {
                break;
            }
        }
        self.flush_bus();
        self.arm_pgraph_irq();

        // 6. Preempt the runlist (`0x2638`) and re-enable scheduling (`0x2630`).
        self.wr32(RUNLIST_PREEMPT_REG, rl_bit);
        for _ in 0..50_000 {
            if (self.rd32(RUNLIST_PREEMPT_REG) & rl_bit) == 0 {
                break;
            }
            unsafe { nv_rs_os_busy_us(1) };
        }
        let sched = self.rd32(SCHED_DISABLE_REG);
        self.wr32(SCHED_DISABLE_REG, sched & !rl_bit);

        // 5. Acknowledge PFIFO runlist and top-level PFIFO interrupts.
        let rl_evt = self.rd32(0x2a00);
        if rl_evt != 0 {
            self.wr32(0x2a00, rl_evt);
        }
        let fifo = self.rd32(0x2100);
        if (fifo & 1) != 0 {
            let _ = self.rd32(0x252c);
        }
        let fifo_w1c = fifo & !0x4000_0000;
        if fifo_w1c != 0 {
            self.wr32(0x2100, fifo_w1c);
        }
        self.flush_bus();
        let _ = nv_rs_core::gpu::gr_golden::wait_gr_idle(self);
        (self.rd32(0x40_0700), self.rd32(0x40_9b00), self.rd32(0x2640))
    }

    /// Services pending PFIFO runlist events (`0x2a00`, `_nv028258rm`) and PGRAPH
    /// interrupts/SW methods (`0x400100`, `_nv032696rm` -> `_nv031677rm`:
    /// `0x023c` `_nv033593rm`, `0x0238` `_nv033606rm`, `0x0250` `_nv033585rm`).
    /// Brackets the PGRAPH service with RM's FIFO-access clear/re-enable
    /// (`_nv033529rm`, Claude.md §23.4): 0x400500 bits 0/16 are cleared before the
    /// first 0x400100 read and restored only when 0x400100 reads clean at exit.
    #[inline(never)]
    pub fn service_interrupts(&mut self) {
        if !self.active || self.pci.is_null() {
            return;
        }
        // Phase 1 completion-timeout diagnosis: on Maxwell, mark entry, the first BAR0
        // read and loop exit. With the existing 0x4d530000 note in gm107_interrupt_status,
        // the last breadcrumb printed before a stall places it in this path or after it.
        let breadcrumbs = GM107_DIAG_SERVICE_BREADCRUMBS
            && matches!(self.arch_mode, EngineArchMode::Maxwell(_));
        if breadcrumbs {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0000, u32::from(self.gm107_queue_samples)) };
        }
        let fifo = self.rd32(0x2100);
        if breadcrumbs {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0001, fifo) };
        }
        let mut passes = 0u32;
        if (fifo & 0x4000_0000) != 0 {
            let rl_evt = self.rd32(0x2a00);
            if rl_evt != 0 {
                self.wr32(0x2a00, rl_evt);
            }
        }
        if (fifo & !0x4000_0000) != 0 {
            self.clear_pfifo_pbdma_intrs();
        }
        // FIFO-access bracket, RM `_nv033529rm(gpu, gr, 0)` (Claude.md §23.4): clear
        // PGRAPH FIFO access (0x400500 bits 0 and 16) for the whole service so the FE
        // cannot re-latch a trap while it is being acked. Restored after the loop only
        // when 0x400100 reads clean, as RM's exit does.
        let ctl_entry = self.rd32(0x40_0500);
        if breadcrumbs {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0003, ctl_entry) };
        }
        self.wr32(0x40_0500, ctl_entry & !0x0001_0001);
        if breadcrumbs {
            let ctl = self.rd32(0x40_0500);
            unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0004, ctl) };
        }
        for _ in 0..64 {
            passes += 1;
            let mut gr_intr = self.rd32(0x40_0100);
            if gr_intr == 0 {
                // Wait briefly for the next channel in the TSG to hit its SW method trap.
                for _ in 0..50 {
                    unsafe { nv_rs_os_busy_us(10) };
                    gr_intr = self.rd32(0x40_0100);
                    if gr_intr != 0 {
                        break;
                    }
                }
                if gr_intr == 0 {
                    break;
                }
            }
            // Trap context for every interrupt bit, not just bit 4 (RM §23.1):
            // 0x400704/0x400708, the FE object-table word 0x404200 + 4*subch (low
            // 16 bits = class), 0x40070c and 0x400110. Reads only; the values reach
            // the mmiotrace like any other read.
            let trap_addr = self.rd32(0x40_0704);
            let trap_data = self.rd32(0x40_0708);
            let subch = (trap_addr >> 16) & 7;
            let _ = self.rd32(0x40_4200 + 4 * u64::from(subch));
            let _ = self.rd32(0x40_070c);
            let _ = self.rd32(0x40_0110);
            if (gr_intr & 0x10) != 0 {
                let method = trap_addr & 0x3ffc;
                let ctl = self.rd32(0x40_0500);
                self.wr32(0x40_0500, ctl | 0x1_0000);
                match method {
                    // NVC3C0_SET_RESERVED_SW_METHOD07 (`_nv033593rm`, slot +0xb70)
                    0x023c => match trap_data & 3 {
                        1 => {
                            let v = self.rd32(0x40_7024);
                            self.wr32(0x40_7024, v & !0x0200_0000);
                        }
                        2 => {
                            let v = self.rd32(0x40_7024);
                            self.wr32(0x40_7024, v | 0x0200_0000);
                        }
                        _ => {}
                    },
                    // NVC3C0_SET_RESERVED_SW_METHOD06 (`_nv033606rm`, slot +0xb60)
                    0x0238 => {
                        let mut v = self.rd32(0x41_9bf0);
                        if (trap_data & 2) != 0 {
                            v |= 0x20;
                        } else {
                            v &= !0x20;
                        }
                        if (trap_data & 4) != 0 {
                            v |= 0x400;
                        } else {
                            v &= !0x400;
                        }
                        self.wr32(0x41_9bf0, v);
                    }
                    // NVC3C0_SET_RESERVED_SW_METHOD12 (`_nv033585rm`, slot +0xb78)
                    0x0250 => {
                        let v = self.rd32(0x41_9bf0);
                        let next = if (trap_data & 1) != 0 {
                            v | 0x1000_0000
                        } else {
                            v & !0x1000_0000
                        };
                        self.wr32(0x41_9bf0, next);
                    }
                    _ => {}
                }
                self.wr32(0x40_0100, 0x10);
            }
            let other = gr_intr & !0x10;
            if other != 0 {
                self.wr32(0x40_0100, other);
            }
        }
        if breadcrumbs {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0002, passes) };
        }
        // RM exit (0x65c9a0): re-enable FIFO access only when 0x400100 reads clean.
        // If a trap is still pending it stays off until a later call ends clean,
        // exactly as RM's next ISR would.
        if self.rd32(0x40_0100) == 0 {
            let ctl = self.rd32(0x40_0500);
            self.wr32(0x40_0500, ctl | 0x0001_0001);
            if breadcrumbs {
                let ctl = self.rd32(0x40_0500);
                unsafe { nv_rs_bringup_note(self.pci, 0x4d4a_0005, ctl) };
            }
        }
    }
}

/// Propagate PCI adapter errors during a temporary aperture binding.
struct Gm107Bar1Registers(*mut c_void);
impl RegisterIo for Gm107Bar1Registers {
    fn read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
        let mut value = 0;
        if unsafe { nv_rs_pci_read32(self.0, offset.into(), &mut value) } == 0 {
            Ok(value)
        } else {
            Err(status::INVALID_STATE)
        }
    }
    fn write32(&mut self, offset: u32, value: u32) -> Result<(), NvStatus> {
        if unsafe { nv_rs_pci_write32(self.0, offset.into(), value) } == 0 {
            Ok(())
        } else {
            Err(status::INVALID_STATE)
        }
    }
}

impl nv_rs_core::gpu::gr_golden::Io for LiveEngine {
    fn read32(&mut self, offset: u32) -> u32 {
        self.rd32(u64::from(offset))
    }
    fn write32(&mut self, offset: u32, value: u32) {
        self.wr32(u64::from(offset), value);
    }
    fn checked_read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
        let mut value = 0;
        if unsafe { nv_rs_pci_read32(self.pci, u64::from(offset), &mut value) } == 0 {
            Ok(value)
        } else {
            Err(status::INVALID_STATE)
        }
    }
    fn checked_write32(&mut self, offset: u32, value: u32) -> Result<(), NvStatus> {
        if unsafe { nv_rs_pci_write32(self.pci, u64::from(offset), value) } == 0 {
            Ok(())
        } else {
            Err(status::INVALID_STATE)
        }
    }
    fn delay_us(&mut self, microseconds: u32) {
        unsafe { nv_rs_os_busy_us(microseconds) };
    }
}

impl RegisterIo for LiveEngine {
    fn read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
        Ok(self.rd32(u64::from(offset)))
    }
    fn write32(&mut self, offset: u32, value: u32) -> Result<(), NvStatus> {
        self.wr32(u64::from(offset), value);
        Ok(())
    }
}

impl Engine for LiveEngine {
    fn gm107_interrupt_status(&mut self, gpu: u32) -> Option<[u32; 2]> {
        if !self.active || self.gpu_id != gpu || self.pci.is_null()
            || self.arch_mode != EngineArchMode::Maxwell(ChipId::Gm107)
        {
            return None;
        }
        self.observe_gm107_queue_positions();
        let mut pending = [0u32; 2];
        for (index, value) in pending.iter_mut().enumerate() {
            // GM107 uses the two interrupt leaves of the GK20A MC.
            if unsafe { nv_rs_pci_read32(self.pci, 0x100 + 4 * index as u64, value) } != 0 {
                return None;
            }
            unsafe { nv_rs_bringup_note(self.pci, 0x4d49_0010 + index as u32, *value) };
        }
        if pending == [0x1000_0000, 0] {
            // The original M10 trace records a PRIVRING fault from a write to
            // 0x10eb14. Preserve the latch for any unrecognized transaction.
            let mut fault = [0u32; 3];
            for (index, offset) in [0x1100, 0x1140, 0x9084].into_iter().enumerate() {
                if unsafe { nv_rs_pci_read32(self.pci, offset, &mut fault[index]) } != 0 {
                    return None;
                }
                unsafe { nv_rs_bringup_note(self.pci, 0x4d49_0020 + index as u32, fault[index]) };
            }
            if fault[0] == 4 && fault[1] & 4 != 0 && fault[2] == 0x8010_eb17 {
                // Preserve the failed transaction's payload in the diagnostic.
                // Clearing the bus fault acknowledges this source and address;
                // it never issues the failed transaction or writes its data back.
                let mut data = 0;
                if unsafe { nv_rs_pci_read32(self.pci, 0x9088, &mut data) } != 0 {
                    return None;
                }
                unsafe { nv_rs_bringup_note(self.pci, 0x4d49_0023, data) };
                // The measured event reasserts after acknowledgement. Keep the
                // first transaction latched until its producer has been identified.
            }
        }
        Some(pending)
    }

    fn present(&self, gpu: u32) -> bool {
        self.active && self.gpu_id == gpu
    }

    fn userd_block_available(&self, gpu: u32, id: u32, owner: u64) -> bool {
        if self.gm107_userd_binding.is_none() { return true }
        self.gpu_id == gpu && owner != 0 && self.gm107_page_owners.get((id / 8) as usize)
            .is_some_and(|held| *held == 0 || *held == owner)
    }
    fn claim_userd_block(&mut self, gpu: u32, id: u32, owner: u64) -> NvStatus {
        self.ident_hit(IDENT_PATH_CLAIM_USERD, id);
        if !self.userd_block_available(gpu, id, owner) { return status::IN_USE }
        let Some(held) = self.gm107_page_owners.get_mut((id / 8) as usize) else { return status::INVALID_ARGUMENT };
        *held = owner;
        status::OK
    }
    fn userd_aperture(&self, gpu: u32, id: u32, owner: u64, vram: u64) -> Option<u64> {
        let result = self.userd_aperture_inner(gpu, id, owner, vram);
        self.ident_hit(IDENT_PATH_USERD_APERTURE, id);
        self.ident_userd(IDENT_USERD_APERTURE, id, vram, result, 0);
        result
    }

    fn gm107_userd(&self, gpu: u32, id: u32) -> Option<u64> {
        let result = if gpu != self.gpu_id || !self.active || self.gm107_userd_binding.is_none() {
            None
        } else {
            self.gm107_userd_tables
                .and_then(|tables| tables.channel_slot(id).map(|(vram, _)| vram))
        };
        self.ident_hit(IDENT_PATH_GM107_USERD, id);
        self.ident_userd(IDENT_USERD_GM107, id, result.unwrap_or(u64::MAX), None, 0);
        result
    }

    fn gm107_observe_channel_close(&self, gpu: u32, id: u32, finished: bool) {
        use nv_rs_core::gpu::legacy_hal::fifo as gm;
        if self.gpu_id != gpu || self.gm107_userd_binding.is_none() || id >= self.num_channels {
            return;
        }
        let index = id * gm::NV_PCCSR_CHANNEL_STRIDE;
        let note = if finished { 0x4d55_0017 } else { 0x4d55_0014 };
        unsafe { nv_rs_bringup_note(self.pci, note, id) };
        for (delta, reg) in [(1, gm::NV_PCCSR_CHANNEL_BASE), (2, gm::NV_PCCSR_CHANNEL_INST_BASE)] {
            let mut value = 0;
            let rc = unsafe { nv_rs_pci_read32(self.pci, u64::from(reg + index), &mut value) };
            unsafe { nv_rs_bringup_note(self.pci, note + delta, if rc == 0 { value } else { u32::MAX }) };
        }
    }

    fn gm107_channel_directory(&self, gpu: u32, directory: Option<nv_rs_core::rmapi::channel::PageDir>) {
        if gpu == self.gpu_id && self.gm107_userd_binding.is_some() {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d55_0010, directory.map_or(0, |dir| dir.entries)); }
        }
    }

    fn kernel_ids(&mut self, _gpu: u32) -> KernelIds {
        KernelIds {
            channel_blocks: 0,
            groups: 0,
            channels: self.num_channels,
        }
    }

    fn engine_runlist(&mut self, _gpu: u32, engine: u32) -> Option<u32> {
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            return legacy_fifo::gm107_compute_runlist(engine, |offset| {
                let mut word = 0;
                (unsafe { nv_rs_pci_read32(self.pci, u64::from(offset), &mut word) } == 0).then_some(word)
            });
        }
        // GV100 PTOP device-info table (BAR0 0x22700, verified on physical 0000:b3:00.0):
        // - Runlist 0: GR0 (0x01), CE0 (0x09), CE1 (0x0a)
        // - Runlist 1: NVDEC0 (0x13)
        // - Runlist 2: NVENC0 (0x1b)
        // - Runlist 3: SEC2 (0x26)
        // - Runlist 4: NVENC1 (0x1c)
        // - Runlist 5: NVENC2 (0x1d)
        // - Runlists 6..=12: CE2..CE8 (0x0b..=0x11)
        match engine {
            1 | 9 | 10 => Some(0),
            11..=17 => Some(engine - 5),
            0x13 => Some(1),
            0x1b => Some(2),
            0x26 => Some(3),
            0x1c => Some(4),
            0x1d => Some(5),
            _ => None,
        }
    }

    fn ramfc_policy(&mut self, _gpu: u32) -> RamfcPolicy {
        RamfcPolicy {
            flag_3f9: false,
            engine_mode_84c: Some(2),
            subdevice: 0,
        }
    }

    fn timestamp(&mut self, _gpu: u32) -> [u32; 2] {
        for _ in 0..8 {
            let hi1 = self.rd32(TIMER_HI_REG);
            let lo = self.rd32(TIMER_LO_REG);
            let hi2 = self.rd32(TIMER_HI_REG);
            if hi1 == hi2 {
                return [hi1, lo];
            }
        }
        [self.rd32(TIMER_HI_REG), self.rd32(TIMER_LO_REG)]
    }

    fn dummy_page(&mut self, _gpu: u32) -> Option<u64> {
        (self.dummy_page != 0).then_some(self.dummy_page)
    }

    fn default_page_dir(&mut self, _gpu: u32) -> Option<u64> {
        self.ensure_rm_default_pdb()
    }

    fn map_default_sysmem(
        &mut self,
        _gpu: u32,
        va: u64,
        os_token: u64,
        start_page: u64,
        page_count: u64,
    ) -> NvStatus {
        if self
            .map_rm_default_sysmem(va, os_token, start_page, page_count)
            .is_some()
        {
            status::OK
        } else {
            status::NO_MEMORY
        }
    }

    fn map_default_vram(
        &mut self,
        _gpu: u32,
        va: u64,
        vram_phys: u64,
        size: u64,
        pte_kind: u8,
    ) -> NvStatus {
        if self
            .map_rm_default_vram(va, vram_phys, size, pte_kind)
            .is_some()
        {
            status::OK
        } else {
            status::NO_MEMORY
        }
    }

    fn method_buffers_alloc(&mut self, _gpu: u32, _group: u32) -> Result<[u64; RUNQUEUES], NvStatus> {
        // GM107 binds group method-buffer allocation and mapping to the
        // success-only HAL entries _nv039849rm and _nv039867rm.
        if matches!(
            self.arch_mode,
            EngineArchMode::Maxwell(nv_rs_core::gpu::legacy_hal::chip::ChipId::Gm107)
        ) {
            return Ok([0; RUNQUEUES]);
        }
        let b0 = self.alloc_vram(0x1000, 0x1000).ok_or(status::NO_MEMORY)?;
        let b1 = self.alloc_vram(0x1000, 0x1000).ok_or(status::NO_MEMORY)?;
        self.pramin_zero(b0, 0x1000);
        self.pramin_zero(b1, 0x1000);
        Ok([b0, b1])
    }

    fn method_buffers_free(&mut self, _gpu: u32, group: u32) {
        for slot in self.tsg_gr_ctxs.iter_mut() {
            if slot.active && slot.group_id == group {
                slot.active = false;
            }
        }
    }

    fn instance_alloc(&mut self, _gpu: u32, channel: u32) -> Result<Instance, NvStatus> {
        let addr = self.alloc_vram(0x1000, 0x1000).ok_or(status::NO_MEMORY)?;
        self.pramin_zero(addr, 0x1000);
        self.flush_bus();
        let seq = self.ident_next_seq();
        self.ident_hit(IDENT_PATH_INSTANCE_ALLOC, channel);
        self.ident_note(IDENT_KIND_INSTANCE, 0x00, seq);
        self.ident_note(IDENT_KIND_INSTANCE, 0x01, 0);
        self.ident_note(IDENT_KIND_INSTANCE, 0x02, addr as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x03, (addr >> 32) as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x04, Self::ident_aperture_code(Aperture::Video));
        self.ident_note(IDENT_KIND_INSTANCE, 0x05, u32::MAX);
        self.ident_note(IDENT_KIND_INSTANCE, 0x0a, seq);
        Ok(Instance {
            address: addr,
            aperture: Aperture::Video,
        })
    }

    fn instance_free(&mut self, _gpu: u32, _channel: u32, _instance: Instance) {}

    fn instance_begin(&mut self, _gpu: u32, instance: Instance, phase: Phase) -> NvStatus {
        if self.pramin_depth == 0 {
            self.saved_pramin = self.rd32(PRAMIN_WIN_REG);
        }
        self.pramin_depth += 1;
        // The RM channel path uses three sequential, non-nested begin/end pairs
        // (`Phase::Directory`, `Phase::Ramfc`, `Phase::Userd`; channel.rs:1892,
        // 1945, 1965), so one frame is the whole state. A begin inside a begin
        // would discard the outer digest, so it is recorded as such.
        let addr = instance.address;
        let aperture = Self::ident_aperture_code(instance.aperture);
        let nested = self.ident_depth != 0;
        self.ident_depth = self.ident_depth.saturating_add(1);
        self.ident_addr = addr;
        self.ident_aperture = aperture;
        self.ident_phase = Self::ident_phase_code(phase);
        self.ident_digest = 0;
        self.ident_writes = 0;
        self.ident_zero_bytes = 0;
        let seq = self.ident_next_seq();
        self.ident_hit(IDENT_PATH_INSTANCE_BEGIN, self.ident_phase);
        self.ident_note(IDENT_KIND_INSTANCE, 0x00, seq);
        self.ident_note(IDENT_KIND_INSTANCE, 0x01, 1);
        self.ident_note(IDENT_KIND_INSTANCE, 0x02, addr as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x03, (addr >> 32) as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x04, aperture);
        self.ident_note(IDENT_KIND_INSTANCE, 0x05, self.ident_phase);
        self.ident_note(
            IDENT_KIND_INSTANCE,
            0x09,
            self.ident_depth | (u32::from(nested) << 16),
        );
        self.ident_note(IDENT_KIND_INSTANCE, 0x0a, seq);
        status::OK
    }

    fn instance_end(&mut self, _gpu: u32, instance: Instance, phase: Phase) {
        self.flush_bus();
        self.pramin_depth = self.pramin_depth.saturating_sub(1);
        if self.pramin_depth == 0 {
            self.wr32(PRAMIN_WIN_REG, self.saved_pramin);
        }
        let addr = instance.address;
        let aperture = Self::ident_aperture_code(instance.aperture);
        let phase_code = Self::ident_phase_code(phase);
        let seq = self.ident_next_seq();
        self.ident_hit(IDENT_PATH_INSTANCE_END, phase_code);
        self.ident_note(IDENT_KIND_INSTANCE, 0x00, seq);
        self.ident_note(IDENT_KIND_INSTANCE, 0x01, 2);
        self.ident_note(IDENT_KIND_INSTANCE, 0x02, addr as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x03, (addr >> 32) as u32);
        self.ident_note(IDENT_KIND_INSTANCE, 0x04, aperture);
        self.ident_note(IDENT_KIND_INSTANCE, 0x05, phase_code);
        self.ident_note(IDENT_KIND_INSTANCE, 0x06, self.ident_digest);
        self.ident_note(IDENT_KIND_INSTANCE, 0x07, self.ident_writes);
        self.ident_note(IDENT_KIND_INSTANCE, 0x08, self.ident_zero_bytes);
        self.ident_note(IDENT_KIND_INSTANCE, 0x09, self.ident_depth);
        self.ident_note(IDENT_KIND_INSTANCE, 0x0a, seq);
        self.ident_depth = self.ident_depth.saturating_sub(1);
    }

    fn instance_zero(&mut self, _gpu: u32, instance: Instance, offset: u32, bytes: u32) -> NvStatus {
        self.pramin_zero(instance.address + u64::from(offset), u64::from(bytes));
        self.ident_hit(IDENT_PATH_INSTANCE_ZERO, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, bytes);
        self.ident_zero_bytes = self.ident_zero_bytes.saturating_add(bytes);
        status::OK
    }

    fn instance_write(&mut self, _gpu: u32, instance: Instance, words: &[(u32, u32)]) -> NvStatus {
        for &(offset, val) in words {
            self.pramin_write32(instance.address + u64::from(offset), val);
        }
        // Identity: digest every programmed word here, before any readback below
        // can return early, so the digest covers the whole call.
        self.ident_hit(IDENT_PATH_INSTANCE_WRITE, words.len() as u32);
        for &(offset, val) in words {
            self.ident_digest = Self::ident_fnv(self.ident_digest, offset);
            self.ident_digest = Self::ident_fnv(self.ident_digest, val);
        }
        self.ident_writes = self.ident_writes.saturating_add(words.len() as u32);
        // Read the queue's two pointers back from its private instance before
        // binding it. The USERD observation addresses alone do not establish
        // which backing address was programmed into the channel.
        if self.gm107_userd_binding.is_some() {
            for &(offset, expected) in words {
                if matches!(offset, 0x08 | 0x0c | 0x48 | 0x4c) {
                    let valid = self.for_each_pramin_word(instance.address + u64::from(offset), 4, |port| {
                        let mut actual = 0;
                        let rc = unsafe { nv_rs_pci_read32(self.pci, port, &mut actual) };
                        if rc != 0 { return false }
                        unsafe { nv_rs_bringup_note(self.pci, 0x4d52_0000 + offset, actual) };
                        actual == expected
                    });
                    if !valid { return status::INVALID_STATE }
                }
            }
        }
        if let [(0x204, high), (0x200, low)] = words {
            if self.gm107_userd_binding.is_some() {
                let mut io = Gm107Bar1Registers(self.pci);
                let window = PRAMIN_WIN_REG as u32;
                let Ok(saved) = io.read32(window) else { return status::INVALID_STATE };
                let address = instance.address + 0x200;
                let offset = (PRAMIN_BASE + (address & 0xffff)) as u32;
                let observed = (|| {
                    io.write32(window, (address >> 16) as u32)?;
                    Ok::<_, NvStatus>((io.read32(offset)?, io.read32(offset + 4)?))
                })();
                if io.write32(window, saved).is_err() { return status::INVALID_STATE; }
                let Ok((lo, hi)) = observed else { return status::INVALID_STATE };
                unsafe {
                    nv_rs_bringup_note(self.pci, 0x4d55_0011, lo);
                    nv_rs_bringup_note(self.pci, 0x4d55_0012, hi);
                }
                if (lo, hi) != (*low, *high) { return status::INVALID_STATE; }
            }
        }
        status::OK
    }

    fn instance_write64(
        &mut self,
        _gpu: u32,
        instance: Instance,
        offset: u32,
        value: u64,
    ) -> NvStatus {
        let base = instance.address + u64::from(offset);
        self.pramin_write32(base, value as u32);
        self.pramin_write32(base + 4, (value >> 32) as u32);
        self.ident_hit(IDENT_PATH_INSTANCE_WRITE64, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, value as u32);
        self.ident_digest = Self::ident_fnv(self.ident_digest, (value >> 32) as u32);
        self.ident_writes = self.ident_writes.saturating_add(2);
        status::OK
    }

    fn instance_flush(&mut self, _gpu: u32, _instance: Instance) {
        self.flush_bus();
    }

    fn instance_modify(
        &mut self,
        _gpu: u32,
        instance: Instance,
        offset: u32,
        clear: u32,
        set: u32,
    ) -> NvStatus {
        let addr = instance.address + u64::from(offset);
        let cur = self.pramin_read32(addr);
        let updated = (cur & !clear) | set;
        self.pramin_write32(addr, updated);
        self.ident_hit(IDENT_PATH_INSTANCE_MODIFY, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, offset);
        self.ident_digest = Self::ident_fnv(self.ident_digest, updated);
        self.ident_writes = self.ident_writes.saturating_add(1);
        status::OK
    }

    fn userd_clear(&mut self, _gpu: u32, address: u64, bytes: u32) -> NvStatus {
        self.pramin_zero(address, u64::from(bytes));
        self.flush_bus();
        // Identity: this call carries no channel id, so the record is keyed by
        // the USERD address itself; the channel comes from the `userd_aperture`
        // or `gm107_userd` record that carries the same address.
        self.ident_hit(IDENT_PATH_USERD_CLEAR, bytes);
        self.ident_userd(IDENT_USERD_CLEAR, u32::MAX, address, None, bytes);
        status::OK
    }

    fn bind(&mut self, _gpu: u32, channel: u32, word: u32) -> NvStatus {
        self.record_channel(channel);
        self.wr32(CCSR_BASE + 8 * u64::from(channel), word);
        let seq = self.ident_next_seq();
        self.ident_hit(IDENT_PATH_BIND, channel);
        self.ident_note(IDENT_KIND_BIND, 0x00, seq);
        self.ident_note(IDENT_KIND_BIND, 0x01, channel);
        self.ident_note(IDENT_KIND_BIND, 0x02, word);
        self.ident_note(IDENT_KIND_BIND, 0x03, seq);
        status::OK
    }

    fn enable(&mut self, _gpu: u32, channel: u32) -> NvStatus {
        self.record_channel(channel);
        let reg = CCSR_BASE + 4 + 8 * u64::from(channel);
        let cur = self.rd32(reg);
        if self.arch_mode.is_legacy_8b_runlist()
            && self.arch_mode != EngineArchMode::Maxwell(ChipId::Gm107)
        {
            self.exec_legacy_mmio(legacy_fifo::ccsr_enable_mmio(channel, cur));
        } else {
            // The GM107 stock capture sets bit 10 on every channel enable.
            self.wr32(reg, cur | 0x400);
        }
        let readback = self.rd32(reg);
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            unsafe { nv_rs_bringup_note(self.pci, 0x4d45_0000 + channel, readback) };
        }
        status::OK
    }

    fn disable(&mut self, _gpu: u32, channel: u32) -> NvStatus {
        let reg = CCSR_BASE + 4 + 8 * u64::from(channel);
        let cur = self.rd32(reg);
        if self.arch_mode.is_legacy_8b_runlist() {
            self.exec_legacy_mmio(legacy_fifo::ccsr_disable_mmio(channel, cur));
        } else {
            self.wr32(reg, cur | 0x800);
        }
        status::OK
    }

    /// GM107: the idle-channels wait of `chandesIsolateOnDestruct`, bounded and
    /// read-only. Other architectures keep the empty step.
    fn channel_idle(&mut self, _gpu: u32, channel: u32) {
        if self.arch_mode != EngineArchMode::Maxwell(ChipId::Gm107) || self.pci.is_null() || !self.active {
            return;
        }
        if !self.gm107_wait_released(channel) {
            self.gm107_note_held(1, channel);
        }
    }

    fn unbind(&mut self, _gpu: u32, channel: u32) -> NvStatus {
        // GM107 (Claude.md §19): the caller's group preempt may have timed out (its
        // status is discarded), so check the host let go before clearing the instance
        // pointer. If it still holds the channel, preempt once in the stock form
        // (`0x2634 = 0x01000000 | tsg` for a member of a known group, else `= chid`;
        // poll bit 20); if it still holds it, keep the binding and record the channel
        // so directory release is refused.
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107)
            && !self.pci.is_null()
            && self.active
            && self.gm107_held(channel)
        {
            let request = match self.gm107_tsg_of(channel) {
                Some(tsg) => residency::PREEMPT_TYPE_TSG | (tsg & 0xfff),
                None => channel & 0xfff,
            };
            self.wr32(u64::from(residency::PREEMPT), request);
            for _ in 0..GM107_RESIDENCY_POLLS {
                if self.rd32(u64::from(residency::PREEMPT)) & residency::PREEMPT_PENDING == 0 {
                    break;
                }
                unsafe { nv_rs_os_busy_us(1) };
            }
            self.flush_bus();
            if !self.gm107_wait_released(channel) {
                self.gm107_note_held(2, channel);
                self.gm107_keep_resident(channel);
                return nv_rs_core::gpu::gr_golden::TIMEOUT;
            }
        }
        for slot in &mut self.gm107_sample_channels {
            if slot.is_some_and(|(id, _)| id == channel) { *slot = None; }
        }
        if self.arch_mode.is_legacy_8b_runlist() {
            self.exec_legacy_mmio(legacy_fifo::ccsr_unbind_mmio(channel));
        } else {
            self.wr32(CCSR_BASE + 8 * u64::from(channel), 0);
        }
        if self.rd32(0x2100) != 0 {
            self.clear_pfifo_pbdma_intrs();
        }
        status::OK
    }

    fn channel_status(&mut self, _gpu: u32, channel: u32) -> u32 {
        self.rd32(CCSR_BASE + 4 + 8 * u64::from(channel))
    }

    fn bus_flush(&mut self, _gpu: u32) {
        self.flush_bus();
    }

    fn runlist_flush(&mut self, _gpu: u32) {
        let _ = self.rd32(0x2100);
    }

    fn runlist_begin(&mut self, gpu: u32, runlist: u32) -> NvStatus {
        if (runlist as usize) >= MAX_RUNLISTS {
            return status::INVALID_ARGUMENT;
        }
        self.runlist_active = runlist;
        self.runlist_write_pos = 0;
        self.runlist_entries = 0;
        self.gm107_residency.last_group = None;
        let rl = runlist as usize;
        let n = self.uvm_rl_entries[rl].len();
        // Identity: emitted unconditionally, before the `uvm_rl_entries` loop.
        // The capture this replaces emitted from inside that loop, which is
        // empty on GM107 (`uvm_submit_ce_runlist` is its only populator and it
        // is a GV100 CE path), so the record could never appear on this chip.
        let seq = self.ident_next_seq();
        let flip = usize::from(self.runlist_flip[rl]) & 1;
        let buf = self.runlist_bufs[rl][flip];
        self.ident_hit(IDENT_PATH_RL_BEGIN, runlist);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x00, seq);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x01, runlist);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x02, buf as u32);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x03, (buf >> 32) as u32);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x04, flip as u32);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x05, n as u32);
        self.ident_note(IDENT_KIND_RL_BEGIN, 0x06, seq);
        for i in 0..n {
            let (tsg, ch, inst, userd) = self.uvm_rl_entries[rl].as_slice()[i];
            if let Ok(words) = nv_rs_core::fifo::single_channel_runlist(
                nv_rs_core::fifo::RunlistChannel {
                    tsg,
                    channel: ch,
                    runqueue: 0,
                    instance_address: inst,
                    instance_aperture: Aperture::Video,
                    userd_address: userd,
                    userd_aperture: Aperture::SystemCoherent,
                    timeslice_scale: 3,
                    timeslice_timeout: 0x80,
                },
            ) {
                let _ = self.runlist_group(gpu, [words[0], words[1], words[2], words[3]]);
                let _ = self.runlist_channel(gpu, [words[4], words[5], words[6], words[7]]);
            }
        }
        status::OK
    }

    fn runlist_group(&mut self, gpu: u32, header: [u32; 4]) -> NvStatus {
        // Identity: the wrapper records the generic header and the outcome on
        // every path, including the two that write nothing, so a skipped GM107
        // group header is a recorded decision rather than an absent record.
        let seq = self.ident_next_seq();
        let runlist = self.runlist_active;
        let pos_before = self.runlist_write_pos;
        let tsg_id = header[2] & 0xfff;
        self.ident_hit(IDENT_PATH_RL_GROUP, runlist);
        self.ident_outcome = IDENT_OUTCOME_INVALID_STATE;
        let result = self.runlist_group_inner(gpu, header);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x00, seq);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x01, runlist);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x02, tsg_id);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x03, pos_before);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x04, header[0]);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x05, header[1]);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x06, header[2]);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x07, header[3]);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x08, self.ident_outcome);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x09, self.runlist_write_pos);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x0a, self.runlist_entries);
        self.ident_note(IDENT_KIND_RL_GROUP, 0x0b, seq);
        result
    }

    fn runlist_channel(&mut self, _gpu: u32, entry: [u32; 4]) -> NvStatus {
        // Identity: both channel decodes are recorded. `entry[2] & 0xfff` is the
        // trait's channel field and is what `gm107_channel_entry` returns as its
        // first word; `entry[0] & 0x0fff` is what the Maxwell/Pascal 8-byte
        // branch reads. They are different sources, so neither is assumed.
        let seq = self.ident_next_seq();
        let runlist = self.runlist_active;
        let pos_before = self.runlist_write_pos;
        self.ident_hit(IDENT_PATH_RL_CHANNEL, runlist);
        self.ident_outcome = IDENT_OUTCOME_INVALID_STATE;
        let result = self.runlist_channel_inner(entry);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x00, seq);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x01, runlist);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x02, entry[2] & 0xfff);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x03, entry[0] & 0x0fff);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x04, pos_before);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x05, entry[0]);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x06, entry[1]);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x07, entry[2]);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x08, entry[3]);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x09, self.ident_outcome);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x0a, self.runlist_write_pos);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x0b, self.runlist_entries);
        self.ident_note(IDENT_KIND_RL_CHANNEL, 0x0c, seq);
        result
    }

    fn runlist_submit(&mut self, _gpu: u32, runlist: u32) -> NvStatus {
        let rl = runlist as usize;
        if rl >= MAX_RUNLISTS {
            return status::INVALID_ARGUMENT;
        }
        self.used_runlists |= 1u32 << rl;
        let idx = usize::from(self.runlist_flip[rl]);
        let buf = self.runlist_bufs[rl][idx];
        let base_reg = (buf >> 12) as u32;
        let submit_reg = (runlist << 20) | self.runlist_entries;
        let entries = self.runlist_entries;
        let seq = self.ident_next_seq();
        self.ident_hit(IDENT_PATH_RL_SUBMIT, runlist);
        self.flush_bus();
        self.wr32(RUNLIST_BASE_REG, base_reg);
        self.wr32(RUNLIST_SUBMIT_REG, submit_reg);
        // `_nv028101rm` (slot +0x1e0): wait for NV_PFIFO_ENG_RUNLIST(rl) PENDING (bit 20) to
        // clear before returning, so subsequent CCSR unbind (`0x800000 + 8*ch = 0`) never races
        // with PFIFO runlist parsing and raises NV_PFIFO_INTR_0_BIND_ERROR (0x2100 bit 0).
        let eng_rl_reg = 0x2284u64 + 8 * u64::from(runlist);
        let mut outcome = IDENT_OUTCOME_TIMEOUT;
        for _ in 0..50_000 {
            if self.rd32(eng_rl_reg) & (1 << 20) == 0 {
                self.runlist_flip[rl] ^= 1;
                outcome = IDENT_OUTCOME_WRITTEN;
                break;
            }
            unsafe { nv_rs_os_busy_us(1) };
        }
        let result = if outcome == IDENT_OUTCOME_WRITTEN {
            status::OK
        } else if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            nv_rs_core::gpu::gr_golden::TIMEOUT
        } else {
            self.runlist_flip[rl] ^= 1;
            status::OK
        };
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x00, seq);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x01, runlist);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x02, buf as u32);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x03, (buf >> 32) as u32);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x04, base_reg);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x05, submit_reg);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x06, entries);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x07, outcome);
        self.ident_note(IDENT_KIND_RL_SUBMIT, 0x08, seq);
        result
    }

    fn timeslice_fields(&mut self, _gpu: u32, _microseconds: u64) -> Result<(u8, u8), NvStatus> {
        Ok((0x80, 3))
    }

    fn set_timeslice(
        &mut self,
        _gpu: u32,
        _runlist: Option<u32>,
        _group: u32,
        _microseconds: u64,
    ) -> NvStatus {
        status::OK
    }

    fn preempt_group(
        &mut self,
        _gpu: u32,
        group: u32,
        wait: bool,
        _timeout_us: Option<u32>,
    ) -> NvStatus {
        // Video-engine runlists (NVDEC/NVENC/SEC2, runlists 1..=5) do not support hardware
        // TSG_PREEMPT (0x2634) without running decode/encode falcon firmware; writing
        // 0x2634 would leave bit 20 PENDING stuck and stall host PFIFO. Caller's empty
        // runlist submit and CCSR unbind cleanly retire the channel.
        // Note: GR0 (runlist 0) and LCEs CE2..CE8 (runlists 6..=12) MUST use real hardware
        // TSG_PREEMPT (0x2634).
        if let Some(rl_u8) = self.tsg_runlist_of(group) {
            if self.arch_mode == EngineArchMode::VoltaGv100 && matches!(rl_u8, 1..=5) {
                let rl = rl_u8 as u32;
                let rl_bit = 1u32 << (rl & 31);
                let sched = self.rd32(SCHED_DISABLE_REG);
                self.wr32(SCHED_DISABLE_REG, sched | rl_bit);
                self.clear_pfifo_pbdma_intrs();
                self.wr32(SCHED_DISABLE_REG, sched & !rl_bit);
                self.flush_bus();
                return status::OK;
            }
        }
        self.wr32(TSG_PREEMPT_REG, 0x0100_0000 | (group & 0xfff));
        if wait {
            for _ in 0..50_000 {
                if self.rd32(TSG_PREEMPT_REG) & (1 << 20) == 0 {
                    self.flush_bus();
                    return status::OK;
                }
                unsafe { nv_rs_os_busy_us(1) };
            }
            self.flush_bus();
            if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
                return nv_rs_core::gpu::gr_golden::TIMEOUT;
            }
        }
        status::OK
    }

    fn video_notify_begin(&mut self, _gpu: u32, _address: u64, _size: u64) -> NvStatus {
        status::OK
    }

    fn video_notify_write(
        &mut self,
        _gpu: u32,
        address: u64,
        offset: u64,
        bytes: &[u8],
    ) -> NvStatus {
        let mut i = 0usize;
        while i + 4 <= bytes.len() {
            let w = u32::from_le_bytes([bytes[i], bytes[i + 1], bytes[i + 2], bytes[i + 3]]);
            self.pramin_write32(address + offset + (i as u64), w);
            i += 4;
        }
        self.flush_bus();
        status::OK
    }

    fn video_notify_end(&mut self, _gpu: u32, _address: u64) {}

    fn video_object_alloc(
        &mut self,
        _gpu: u32,
        channel: u32,
        runlist: u32,
        instance: Instance,
        _class: u32,
    ) -> NvStatus {
        if !self.active || self.pci.is_null() {
            return status::OK;
        }
        // `_nv028382rm` -> `_nv019334rm` -> `_nv028292rm`:
        // 1. Allocate 4 KiB zeroed Falcon engine context buffer in VRAM and map into the
        //    channel's VA space (`PDE3` at instance + 0x200).
        let Some(ctx_phys) = self.alloc_vram(0x1000, 0x1000) else {
            return status::NO_MEMORY;
        };
        self.pramin_zero(ctx_phys, 0x1000);
        let pdb_lo = self.pramin_read32(instance.address + 0x200);
        let pdb_hi = self.pramin_read32(instance.address + 0x204);
        let pde3 = u64::from(pdb_lo & !0xfff) | (u64::from(pdb_hi & 0xff) << 32);
        let (wfi_lo, wfi_hi) = if pde3 != 0 && (pdb_lo & 0x3) == 0 {
            let va = 0x7f_fff0_0000u64 + u64::from(channel & 0xfff) * 0x1000;
            if let Some(pte4k) = self.walk_or_alloc_v2_pte4k(pde3, va) {
                let pte_idx = (va >> 12) & 0x1ff;
                self.pramin_write64(pte4k + pte_idx * 8, ((ctx_phys >> 12) << 8) | 0x01);
                self.flush_bus();
                self.flush_tlb(pde3);
                (((va as u32) & !0xfff) | 0x4, ((va >> 32) as u32) & 0xff)
            } else {
                ((ctx_phys as u32) & !0xfff, ((ctx_phys >> 32) as u32) & 0xff)
            }
        } else {
            ((ctx_phys as u32) & !0xfff, ((ctx_phys >> 32) as u32) & 0xff)
        };
        // 2. `_nv028292rm`: disable & preempt the channel's runlist before updating
        //    `NV_RAMIN_ENGINE_WFI_PTR_LO/HI` (0x210/0x214) and `NV_RAMFC_TARGET` (0xac |= 0x1_0000)
        //    so PBDMA reloads the updated RAMFC with `ENG_CTX_VALID = 1`.
        let rl_bit = 1u32 << (runlist & 31);
        let sched = self.rd32(SCHED_DISABLE_REG);
        self.wr32(SCHED_DISABLE_REG, sched | rl_bit);
        self.wr32(RUNLIST_PREEMPT_REG, rl_bit);
        for _ in 0..50_000 {
            if (self.rd32(RUNLIST_PREEMPT_REG) & rl_bit) == 0 {
                break;
            }
            unsafe { nv_rs_os_busy_us(1) };
        }
        self.pramin_write32(instance.address + 0x210, wfi_lo);
        self.pramin_write32(instance.address + 0x214, wfi_hi);
        let ramfc_ac = self.pramin_read32(instance.address + 0xac);
        self.pramin_write32(instance.address + 0xac, ramfc_ac | 0x1_0000);
        self.flush_bus();
        self.wr32(SCHED_DISABLE_REG, sched & !rl_bit);
        self.flush_bus();
        status::OK
    }

    fn gr_object_alloc(&mut self, _gpu: u32, object: &GrObject) -> NvStatus {
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            // Reserve once per engine, below the live allocator cursor. These
            // allocations stay private until the firmware has initialized them.
            if self.gm107_golden_backing.is_none() {
                let Some(tables) = self.gm107_context_tables.as_ref() else {
                    return status::INVALID_STATE;
                };
                let tables = tables.view();
                unsafe {
                    nv_rs_bringup_note(self.pci, 0x4d47_0004, tables.bundle.len() as u32);
                    nv_rs_bringup_note(self.pci, 0x4d47_0005, tables.context.len() as u32);
                    nv_rs_bringup_note(self.pci, 0x4d47_0007, tables.methods.len() as u32);
                }
                let Some((gpcs, tpcs)) = nv_rs_core::rmapi::gpu::gm107_gr_masks(|reg| {
                    let mut value = 0;
                    (unsafe { nv_rs_pci_read32(self.pci, reg, &mut value) } == 0).then_some(value)
                }) else {
                    return status::INVALID_STATE;
                };
                let Some(partitions) = nv_rs_core::gpu::legacy_activation::Gm107Partitions::read(tpcs, |reg| {
                    let mut value = 0;
                    (unsafe { nv_rs_pci_read32(self.pci, reg, &mut value) } == 0).then_some(value)
                }) else {
                    return status::INVALID_STATE;
                };
                let Some(backing) = nv_rs_core::gpu::legacy_activation::Gm107GoldenBacking::reserve(
                    self.vram_cursor, self.vram_floor, gpcs, partitions, self.gr_ctx_sizes[0].size,
                ) else {
                    return status::INSUFFICIENT_RESOURCES;
                };
                // This private scratch instance has no hardware binding. Verify
                // both ends before relying on zero reads from a new allocation.
                let first = backing.instance;
                let last = first + 4092;
                self.pramin_write32(first, 0x4d47_10a5);
                self.pramin_write32(last, 0x4d47_5a01);
                self.flush_bus();
                let matched = self.pramin_read32(first) == 0x4d47_10a5
                    && self.pramin_read32(last) == 0x4d47_5a01;
                self.pramin_zero(first, 4096);
                self.flush_bus();
                let Some(image) = self.gm107_image_destination else { return status::INVALID_STATE };
                let image_bytes = self.gr_ctx_sizes[0].size;
                if !matched || !self.verify_zeroed_vram(first, 4096) {
                    return status::INVALID_DATA;
                }
                let Some((body, padding)) = self.inspect_gm107_image(image, image_bytes) else {
                    return status::INVALID_STATE;
                };
                unsafe {
                    nv_rs_bringup_note(self.pci, 0x4d47_0014, body);
                    nv_rs_bringup_note(self.pci, 0x4d47_0015, padding);
                }
                if body != 0 || padding != 0 {
                    return status::INVALID_DATA;
                }
                // These ranges have just been reserved below the private cursor.
                // Initialize them before retaining them for context generation.
                for (base, bytes) in [
                    (backing.bundle, nv_rs_core::gpu::legacy_activation::Gm107GoldenBacking::BUNDLE_BYTES),
                    (backing.page_pool, nv_rs_core::gpu::legacy_activation::Gm107GoldenBacking::PAGE_POOL_BYTES),
                    (backing.attributes, backing.layout.end - backing.layout.attributes),
                    (backing.root, backing.attributes - backing.root),
                    (backing.leaf, backing.root - backing.leaf),
                ] {
                    if !self.clear_owned_vram(base, bytes) {
                        return status::INVALID_STATE;
                    }
                }
                self.flush_bus();
                // Tables remain detached. Check each write and its readback
                // through the same restored PRAMIN window before retaining it.
                if !backing.stage_context_entries(image, |slot, entry| {
                    let mut word = 0;
                    self.for_each_pramin_word(slot, 8, |offset| {
                        let expected = (entry >> (32 * word)) as u32;
                        word += 1;
                        let mut observed = 0;
                        unsafe {
                            nv_rs_pci_write32(self.pci, offset, expected) == 0
                                && nv_rs_pci_read32(self.pci, offset, &mut observed) == 0
                                && observed == expected
                        }
                    })
                }) {
                    return status::INVALID_DATA;
                }
                if !backing.stage_context_instance(|slot, expected| {
                    self.for_each_pramin_word(slot, 4, |offset| {
                        let mut observed = 0;
                        unsafe {
                            nv_rs_pci_write32(self.pci, offset, expected) == 0
                                && nv_rs_pci_read32(self.pci, offset, &mut observed) == 0
                                && observed == expected
                        }
                    })
                }) {
                    return status::INVALID_DATA;
                }
                self.vram_cursor = backing.instance;
                unsafe {
                    nv_rs_bringup_note(self.pci, 0x4d47_0012, 1024);
                    nv_rs_bringup_note(self.pci, 0x4d47_0013, (image_bytes / 4) as u32);
                    nv_rs_bringup_note(self.pci, 0x4d47_0010, tpcs);
                    nv_rs_bringup_note(self.pci, 0x4d47_0011, backing.attribute_bytes as u32);
                }
                self.gm107_golden_backing = Some(backing);
            }
            if self.gr_ctx_vram == 0 {
                if let Err(error) = self.generate_gm107_private_image() {
                    unsafe { nv_rs_bringup_note(self.pci, 0x4d47_0024, error.0) };
                    return error;
                }
                let Some(image) = self.gm107_image_destination else { return status::INVALID_STATE };
                self.gr_ctx_vram = image;
            }
            let (address, size) = self.gr_context_buffer_for_group(object.group);
            if address == 0 || size == 0 || address == self.gr_ctx_vram {
                return status::INVALID_STATE;
            }
        }
        status::OK
    }

    fn gr_object_free(&mut self, _gpu: u32, _object: &GrObject) {}

    fn gr_context_buffers(
        &mut self,
        _gpu: u32,
        _group: u32,
        buffers: &mut [ContextBuffer; CONTEXT_BUFFERS],
    ) -> Result<usize, NvStatus> {
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            // Report the same packed resource that native UVM will retain and map.
            let layout = self.gm107_group_layout().ok_or(status::INVALID_STATE)?;
            buffers[0] = ContextBuffer { size: layout.bytes, alignment: 4096 };
            return Ok(1);
        }
        let count = self.gr_ctx_count.min(CONTEXT_BUFFERS);
        for (dst, src) in buffers.iter_mut().zip(self.gr_ctx_sizes.iter()).take(count) {
            *dst = *src;
        }
        Ok(count)
    }

    fn promote_ctx(
        &mut self,
        _gpu: u32,
        _group: u32,
        _channel: u32,
        instance: Instance,
        entries: &[PromoteEntry],
    ) -> NvStatus {
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) {
            return status::INVALID_STATE;
        }
        self.commit_context_pointer(instance, entries)
    }

    fn evict_ctx(&mut self, gpu: u32, group: u32, channel: u32, instance: Instance) -> NvStatus {
        // Disable channel and preempt its TSG BEFORE clearing NV_RAMIN_ENGINE_WFI_PTR
        // (instance + 0x210/0x214), so FECS cleanly saves/unloads any resident GR context
        // instead of faulting with NV_PGRAPH_INTR_FECS_ERROR (0x80000) on later preemption.
        let _ = self.disable(gpu, channel);
        let preempted = self.preempt_group(gpu, group, true, None);
        if self.arch_mode == EngineArchMode::Maxwell(ChipId::Gm107) && preempted != status::OK {
            return preempted;
        }
        self.flush_bus();
        self.pramin_write32(instance.address + 0x210, 0x4);
        self.pramin_write32(instance.address + 0x214, 0);
        self.flush_bus();
        status::OK
    }
}

/// Maximum number of concurrently active live GPUs supported by `LiveEnginePool`.
pub const MAX_LIVE_GPUS: usize = 8;

/// Multi-GPU dispatcher routing `rmapi::channel::Engine` calls by `gpu_id` to per-GPU
/// `LiveEngine` instances.
pub struct LiveEnginePool {
    engines: [LiveEngine; MAX_LIVE_GPUS],
}

impl LiveEnginePool {
    pub const fn new() -> Self {
        Self {
            engines: [const { LiveEngine::new() }; MAX_LIVE_GPUS],
        }
    }

    /// Deactivates the idle legacy engine of `gpu_id`, if it has one.
    ///
    /// The legacy teardown is the architecture-correct one: it writes no
    /// register and waits for no worker.
    pub fn deactivate_legacy_gpu(
        &mut self,
        gpu_id: u32,
    ) -> nv_rs_core::gpu::legacy_activation::LegacyTeardownOutcome {
        use nv_rs_core::gpu::legacy_activation::LegacyTeardownOutcome;
        let Some(index) = self.engines.iter().position(|e| e.active && e.gpu_id == gpu_id) else {
            return LegacyTeardownOutcome::NotFound;
        };
        self.engines[index].deactivate_legacy()
    }

    /// The video region the node carried before this GPU's legacy
    /// activation replaced it.
    pub fn legacy_video_before(
        &self,
        gpu_id: u32,
    ) -> Option<nv_rs_core::rmapi::memory::VideoRegion> {
        self.engines
            .iter()
            .find(|e| e.active && e.gpu_id == gpu_id)
            .and_then(|e| e.previous_video.restore())
    }

    pub fn by_gpu(&self, gpu_id: u32) -> Option<&LiveEngine> {
        self.engines.iter().find(|e| e.active && e.gpu_id == gpu_id)
    }

    pub fn by_gpu_mut(&mut self, gpu_id: u32) -> Option<&mut LiveEngine> {
        self.engines
            .iter_mut()
            .find(|e| e.active && e.gpu_id == gpu_id)
    }

    pub fn any_fault_buffer_enabled(&self) -> bool {
        self.engines
            .iter()
            .any(|e| e.active && e.fault_ring.enabled)
    }

    pub fn service_all_replayable_faults(
        &mut self,
        mapper: &mut impl FaultPageMapper,
    ) -> Option<(ServiceSummary, u32)> {
        let mut total = ServiceSummary {
            raw_fetched: 0,
            coalesced_count: 0,
            pages_mapped: 0,
            already_mapped: 0,
            cancelled: 0,
            replay_issued: ReplayType::None,
            first_cancelled: None,
        };
        let mut cancelled_gpu_id = 0u32;
        let mut any = false;
        for eng in self.engines.iter_mut() {
            if eng.active && eng.fault_ring.enabled {
                if let Some(s) = eng.service_replayable_faults(mapper) {
                    any = true;
                    total.raw_fetched = total.raw_fetched.saturating_add(s.raw_fetched);
                    total.coalesced_count = total.coalesced_count.saturating_add(s.coalesced_count);
                    total.pages_mapped = total.pages_mapped.saturating_add(s.pages_mapped);
                    total.already_mapped = total.already_mapped.saturating_add(s.already_mapped);
                    total.cancelled = total.cancelled.saturating_add(s.cancelled);
                    if s.replay_issued != ReplayType::None {
                        total.replay_issued = s.replay_issued;
                    }
                    if total.first_cancelled.is_none() && s.first_cancelled.is_some() {
                        total.first_cancelled = s.first_cancelled;
                        cancelled_gpu_id = eng.gpu_id;
                    }
                }
            }
        }
        any.then_some((total, cancelled_gpu_id))
    }

    #[inline(never)]
    pub fn activate(
        &mut self,
        gpu_id: u32,
        pci: *mut c_void,
        main_ctx_size: u64,
        bar1_base: u64,
        golden: &nv_rs_core::gpu::gr_golden::GoldenRegions<'_>,
    ) {
        let slot = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_id)
            .or_else(|| self.engines.iter().position(|e| !e.active));
        if let Some(idx) = slot {
            self.engines[idx].activate(gpu_id, pci, main_ctx_size, bar1_base, golden);
        }
    }

    #[inline(never)]
    pub fn activate_legacy(
        &mut self,
        gpu_id: u32,
        pci: *mut c_void,
        profile: &'static LegacyChipProfile,
        main_ctx_size: u64,
        vram_floor: u64,
        vram_cursor: u64,
        previous_video: Option<nv_rs_core::rmapi::memory::VideoRegion>,
        m10_bar1_size: Option<u64>,
        tables: nv_rs_core::gpu::gr_netlist::Gm107ContextTables<'_>,
    ) -> nv_rs_core::gpu::legacy_activation::ActivationOutcome {
        use nv_rs_core::gpu::legacy_activation::{choose_slot, ActivationOutcome, SlotChoice};
        // The slot is chosen before anything is changed. A GPU that is already
        // live is not activated a second time: the activation would overwrite
        // a running engine's state, so it is refused instead.
        let choice = choose_slot(
            self.engines.len(),
            |index| (self.engines[index].active, self.engines[index].gpu_id),
            gpu_id,
        );
        let index = match choice {
            SlotChoice::Activate(index) => index,
            SlotChoice::AlreadyActive => return ActivationOutcome::AlreadyActive,
            SlotChoice::NoSlot => return ActivationOutcome::NoSlot,
        };
        let Some(owned) = Gm107EngineTables::copy_from(tables) else {
            return ActivationOutcome::NoMemory;
        };
        if self.engines[index].activate_legacy(
            gpu_id,
            pci,
            profile,
            main_ctx_size,
            vram_floor,
            vram_cursor,
            previous_video,
            m10_bar1_size,
        ) {
            // The engine is live only if the pool's own lookup finds it, and
            // the lookup must find the slot this activation took. That
            // lookup is how the rest of the driver discovers a live engine,
            // so it is the postcondition the activation is reported
            // against: the flag the engine set for itself is not evidence.
            let discovered = self.by_gpu(gpu_id);
            let live = match discovered {
                Some(engine) => core::ptr::eq(engine, &self.engines[index]),
                None => false,
            };
            if live {
                self.engines[index].gm107_context_tables = Some(owned);
                ActivationOutcome::Activated
            } else {
                // The activation changed the slot but the pool cannot find
                // it. The slot is undone here, because the lifecycle does
                // not tear an activation down when the activation itself
                // failed: leaving it behind would strand a live engine that
                // no teardown would ever look for.
                self.engines[index].undo_legacy_activation();
                ActivationOutcome::NotLive
            }
        } else {
            ActivationOutcome::NoMemory
        }
    }

    /// Runs one dynamic PMU thermal/fan/power/P-state control tick across all active GPUs.
    #[allow(dead_code)]
    #[inline(never)]
    pub fn pmu_control_tick_all(&mut self) {
        for eng in self.engines.iter_mut() {
            if eng.active && !eng.pci.is_null() {
                let _ = eng.pmu_control_tick();
            }
        }
    }

    /// Handles live PMU & MIG subdevice controls (`0x20802609`, `0x20802620`, `0x20802608`,
    /// `0x20802607`, `0x20803801`) on an active `LiveEngine`.
    /// Returns `Some(NvStatus)` if handled by the live engine, or `None` to fall through.
    #[inline(never)]
    pub fn handle_pmu_mig_control(
        &mut self,
        gpu_id: u32,
        cmd: u32,
        params: &mut [u8],
    ) -> Option<NvStatus> {
        let eng = if gpu_id != 0 {
            self.by_gpu_mut(gpu_id)?
        } else {
            self.engines.iter_mut().find(|e| e.active)?
        };
        let _ = legacy_hal::chip::profile_for_chip; // keep legacy_hal import cleanly used
        match cmd {
            // NV2080_CTRL_CMD_PMGR_PWR_POLICY_GET_STATUS (`_nv058605rm`, 0x38 bytes)
            0x2080_2609 if params.len() >= 0x38 => {
                let _ = eng.pmu_control_tick();
                let mut buf = [0u8; 0x38];
                let st = eng.pmu_get_power_status(&mut buf);
                if st == NvStatus::OK {
                    for (i, &b) in buf.iter().enumerate() {
                        params[i] = core::hint::black_box(b);
                    }
                }
                Some(st)
            }
            // NV2080_CTRL_CMD_PMGR_PWR_POLICY_SET_CONTROL (`_nv058606rm`, 0x38 bytes)
            0x2080_2620 if params.len() >= 0x38 => {
                let mut buf = [0u8; 0x38];
                for (i, slot) in buf.iter_mut().enumerate() {
                    *slot = core::hint::black_box(params[i]);
                }
                Some(eng.pmu_apply_power_control(&buf))
            }
            // NV2080_CTRL_CMD_THERMAL_COOLER_GET_MODE (`_nv058570rm`)
            0x2080_2608 if !params.is_empty() => {
                let _ = eng.pmu_control_tick();
                params[0] = eng.pmu_get_fan_mode();
                Some(NvStatus::OK)
            }
            // NV2080_CTRL_CMD_CLK_VALIDATE_DOMAIN (`_nv058684rm`)
            0x2080_2607 if params.len() >= 4 => {
                let dom = u32::from_le_bytes([params[0], params[1], params[2], params[3]]);
                Some(eng.pmu_validate_clock_domain(dom))
            }
            // NV2080_CTRL_CMD_GPU_GET_MIG_MODE / KMIGMGR active query (`_nv041838rm`)
            0x2080_3801 if params.len() >= 4 => {
                let flags = u32::from(eng.mig_mgr.is_mig_active())
                    | (u32::from(eng.mig_mgr.hw_supported) << 1);
                let b = flags.to_le_bytes();
                params[0] = b[0];
                params[1] = b[1];
                params[2] = b[2];
                params[3] = b[3];
                Some(NvStatus::OK)
            }
            _ => None,
        }
    }

    #[inline(never)]
    pub fn deactivate_gpu(&mut self, gpu_id: u32) {
        for eng in self.engines.iter_mut() {
            if eng.active && eng.gpu_id != gpu_id {
                for link in eng.nvlink_links.iter_mut() {
                    if link.remote_gpu_id == gpu_id {
                        link.active = false;
                        link.remote_gpu_id = 0;
                        link.remote_link = 0;
                    }
                }
            }
        }
        for eng in self.engines.iter_mut() {
            if eng.gpu_id == gpu_id && (eng.active || !eng.pci.is_null()) {
                if eng.gm107_userd_binding.is_some() || eng.gm107_generation_attempted {
                    let _ = eng.deactivate_legacy();
                } else {
                    eng.deactivate();
                }
            }
        }
    }

    /// Marks `gpu_id` as MINION-ready and automatically discovers & trains all GV100
    /// NVLink 2.0 peer links across all currently active `nvlink_ready` GPUs.
    #[inline(never)]
    pub fn set_nvlink_ready_and_train(&mut self, gpu_id: u32) {
        use nv_rs_core::gpu::nvlink_gv100 as nvl;
        if let Some(eng) = self.by_gpu_mut(gpu_id) {
            eng.nvlink_ready = true;
        } else {
            return;
        }
        let ready_count = self
            .engines
            .iter()
            .filter(|e| e.active && e.nvlink_ready)
            .count();
        if ready_count < 2 {
            return;
        }

        // 1a. Exact GV100 `_nv038279rm` (`ioctrlSetupLinkPlls_GV100`) + `nvlink_initialize.c` order —
        //     run ONCE per GPU (`!eng.nvlink_phy_init_done`) so probing later GPUs never re-sends
        //     INITPLL/INITPHY to already-initialized PLL pairs or links waiting in HWCFG/ACTIVE:
        //     - Step 0: INITRXTERM (0x05) on links in INIT (enables RX termination for peer RX_DET).
        //     - Step 1 (`_nv047367rm`): INITPLL (0x20, 25.78125 Gbps) ONLY on PLL master links (0, 2, 4)
        //       when neither master nor slave is already in SWCFG/ACTIVE.
        //     - Step 2 (`_nv037939rm`): IOCTRL+0x800 |= 0x40.
        //     - Step 3 (`_nv038543rm` -> `_nv021147rm`): GV100 TX clock switch to PLL via
        //       `0x132410 |= 0x1000`, `0x22424 = (rd & 0xffffc3f8) | 0x1c17`,
        //       `0x132420 + link*0x10 &= !1`, poll `(0x132424 + link*0x10) & 0x20 == 0`.
        //     - Step 4: INITPHY (1) on links still in INIT (0).
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready && !eng.nvlink_phy_init_done) {
                continue;
            }
            for link in 0..6u8 {
                if nvl::link_state(eng, link) == nvl::LINK_STATE_INIT {
                    let _ = nvl::send_dlcmd(eng, link, nvl::DLCMD_INITRXTERM, |us| unsafe {
                        nv_rs_os_busy_us(us);
                    });
                }
            }
            for &master in &nvl::GV100_PLL_MASTER_LINKS {
                let slave = master + 1;
                let st_m = nvl::link_state(eng, master);
                let st_s = nvl::link_state(eng, slave);
                let pll_in_use = st_m == nvl::LINK_STATE_SWCFG
                    || st_m == nvl::LINK_STATE_ACTIVE
                    || st_s == nvl::LINK_STATE_SWCFG
                    || st_s == nvl::LINK_STATE_ACTIVE;
                if !pll_in_use {
                    let _ = nvl::send_dlcmd(eng, master, nvl::DLCMD_INITPLL, |us| unsafe {
                        nv_rs_os_busy_us(us);
                    });
                }
            }
            // `_nv037939rm`: IOCTRL+0x800 |= 0x40 between INITPLL and clk switch.
            nvl::enable_ioctrl_pll_clk(eng);
            // `_nv038543rm` -> `_nv021147rm`: GV100 NVLink TX clock switch to PLL.
            nvl::enable_nvlink_refclk(eng, |us| unsafe {
                nv_rs_os_busy_us(us);
            });
        }
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready && !eng.nvlink_phy_init_done) {
                continue;
            }
            for link in 0..6u8 {
                if nvl::link_state(eng, link) == nvl::LINK_STATE_INIT {
                    let _ = nvl::send_dlcmd(eng, link, nvl::DLCMD_INITPHY, |us| unsafe {
                        nv_rs_os_busy_us(us);
                    });
                }
            }
        }
        // 1b. RXCAL (`_nv038447rm`): enable RXCAL on newly-initialized links not yet in SWCFG/ACTIVE,
        //     wait 200 us, poll done.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready && !eng.nvlink_phy_init_done) {
                continue;
            }
            for link in 0..6u8 {
                let st = nvl::link_state(eng, link);
                if st != nvl::LINK_STATE_SWCFG && st != nvl::LINK_STATE_ACTIVE {
                    nvl::start_rxcal(eng, link);
                }
            }
        }
        unsafe { nv_rs_os_busy_us(200) };
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready && !eng.nvlink_phy_init_done) {
                continue;
            }
            for link in 0..6u8 {
                let st = nvl::link_state(eng, link);
                if st != nvl::LINK_STATE_SWCFG && st != nvl::LINK_STATE_ACTIVE {
                    let _ = nvl::wait_rxcal_done(eng, link, 20, |us| unsafe {
                        nv_rs_os_busy_us(us);
                    });
                }
            }
        }
        // 1c. TX_DATA_READY (`_nv037898rm`): INITLANEENABLE (3) -> INITDLPL (4) on newly-initialized
        //     links not yet in SWCFG/ACTIVE (covers both fresh-boot INIT and reload-stale HWCFG).
        for &cmd in &[nvl::DLCMD_INITLANEENABLE, nvl::DLCMD_INITDLPL] {
            for eng in self.engines.iter_mut() {
                if !(eng.active && eng.nvlink_ready && !eng.nvlink_phy_init_done) {
                    continue;
                }
                for link in 0..6u8 {
                    let st = nvl::link_state(eng, link);
                    if st != nvl::LINK_STATE_SWCFG && st != nvl::LINK_STATE_ACTIVE {
                        let _ = nvl::send_dlcmd(eng, link, cmd, |us| unsafe {
                            nv_rs_os_busy_us(us);
                        });
                    }
                }
            }
        }
        // 1d. Init NVLTLC (`_nv038166rm`) + per-link NVLMIF (`_nv038151rm`) on newly-initialized
        //     GPUs, then request SWCFG/SAFE (0xf0014 / 0xf0024). Also nudge any non-active link
        //     on previously-initialized GPUs that dropped back to INIT (0) without touching PLL/PHY.
        //     Per `nvlink_initialize.c`, do NOT write TX_SAFE (0x64) before SWCFG.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            if !eng.nvlink_phy_init_done {
                for link in 0..6u8 {
                    let st = nvl::link_state(eng, link);
                    nvl::init_tlc(eng, link);
                    nvl::init_mif(eng, link);
                    if st == nvl::LINK_STATE_ACTIVE {
                        nvl::request_active_to_safe(eng, link);
                    } else if st != nvl::LINK_STATE_SWCFG {
                        nvl::request_safe_state(eng, link);
                    }
                }
                eng.nvlink_phy_init_done = true;
            } else {
                for link in 0..6u8 {
                    if !eng.nvlink_links[link as usize].active
                        && nvl::link_state(eng, link) == nvl::LINK_STATE_INIT
                    {
                        nvl::request_safe_state(eng, link);
                    }
                }
            }
        }
        // Wait 100 ms for newly paired physical links to complete HWCFG -> SAFE (SWCFG == 2).
        for _ in 0..100u32 {
            unsafe { nv_rs_os_busy_us(1000) };
        }

        // 2. Write unique AN0 discovery tokens on every SAFE non-ACTIVE link.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            let gid = eng.gpu_id;
            for link in 0..6u8 {
                if !eng.nvlink_links[link as usize].active
                    && nvl::link_state(eng, link) == nvl::LINK_STATE_SWCFG
                {
                    let tok = nvl::make_discovery_token(gid, link);
                    let _ = nvl::write_discovery_token(eng, link, tok, |us| unsafe {
                        nv_rs_os_busy_us(us);
                    });
                }
            }
        }
        for _ in 0..20u32 {
            unsafe { nv_rs_os_busy_us(1000) };
        }

        // 3. Read AN0 discovery tokens and record newly discovered remote peers.
        let mut newly_discovered = false;
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            let gid = eng.gpu_id;
            for link in 0..6u8 {
                if !eng.nvlink_links[link as usize].active
                    && nvl::link_state(eng, link) == nvl::LINK_STATE_SWCFG
                {
                    if let Some(tok) =
                        nvl::read_discovery_token(eng, link, |us| unsafe { nv_rs_os_busy_us(us) })
                    {
                        if let Some((rem_gpu, rem_link)) = nvl::parse_discovery_token(tok) {
                            if rem_gpu != gid {
                                eng.nvlink_links[link as usize].remote_gpu_id = rem_gpu;
                                eng.nvlink_links[link as usize].remote_link = rem_link;
                                newly_discovered = true;
                            }
                        }
                    }
                }
            }
        }
        if !newly_discovered {
            return;
        }

        // 3b. Run GV100 MINION link negotiation & equalization (`_nv038499rm` modes
        //     0x13/0x14/0x16 -> DLCMD 0x0d INITNEGOTIATE, 0x0e INITOPTIMIZE, 0x0f POST_INITOPTIMIZE)
        //     simultaneously across both ends of all newly discovered links before SAFE -> HS.
        for &dlcmd in &[
            nvl::DLCMD_INITNEGOTIATE,
            nvl::DLCMD_INITOPTIMIZE,
            nvl::DLCMD_POST_INITOPTIMIZE,
        ] {
            for eng in self.engines.iter_mut() {
                if !(eng.active && eng.nvlink_ready) {
                    continue;
                }
                for link in 0..6u8 {
                    let info = eng.nvlink_links[link as usize];
                    if !info.active && info.remote_gpu_id != 0 {
                        nvl::start_dlcmd(eng, link, dlcmd);
                    }
                }
            }
            for _ in 0..500u32 {
                let mut all_ready = true;
                for eng in self.engines.iter_mut() {
                    if !(eng.active && eng.nvlink_ready) {
                        continue;
                    }
                    for link in 0..6u8 {
                        let info = eng.nvlink_links[link as usize];
                        if !info.active && info.remote_gpu_id != 0 {
                            if !nvl::dlcmd_is_ready(eng, link) {
                                all_ready = false;
                            }
                        }
                    }
                }
                if all_ready {
                    break;
                }
                unsafe { nv_rs_os_busy_us(1000) };
            }
        }

        // 4a. Issue NON-BLOCKING sublink SAFE -> HS (0x04) simultaneously on all discovered links.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            for link in 0..6u8 {
                let info = eng.nvlink_links[link as usize];
                if !info.active && info.remote_gpu_id != 0 {
                    nvl::start_sublink_hs(eng, link);
                }
            }
        }
        // Poll SUBLINK_CHANGE status (bits 1:0 == 0 -> DONE, 1 -> BUSY, 2 -> FAULT, `_nv038539rm`)
        // up to 500 ms before SAFE -> ACTIVE.
        for _ in 0..500u32 {
            let mut all_hs = true;
            for eng in self.engines.iter_mut() {
                if !(eng.active && eng.nvlink_ready) {
                    continue;
                }
                for link in 0..6u8 {
                    let info = eng.nvlink_links[link as usize];
                    if !info.active && info.remote_gpu_id != 0 {
                        if (nvl::sublink_change_status(eng, link) & 0x3) == 1 {
                            all_hs = false;
                        }
                    }
                }
            }
            if all_hs {
                break;
            }
            unsafe { nv_rs_os_busy_us(1000) };
        }
        // 4b. Issue NON-BLOCKING link SAFE -> ACTIVE (0xf0034) simultaneously on all discovered links.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            for link in 0..6u8 {
                let info = eng.nvlink_links[link as usize];
                if !info.active && info.remote_gpu_id != 0 {
                    nvl::request_active_state(eng, link);
                }
            }
        }

        // 5. Poll up to 500 ms until discovered links reach ACTIVE (state == 3).
        for _ in 0..500u32 {
            let mut all_up = true;
            for eng in self.engines.iter_mut() {
                if !(eng.active && eng.nvlink_ready) {
                    continue;
                }
                for link in 0..6u8 {
                    let info = eng.nvlink_links[link as usize];
                    if !info.active && info.remote_gpu_id != 0 {
                        if nvl::link_state(eng, link) != nvl::LINK_STATE_ACTIVE {
                            all_up = false;
                        }
                    }
                }
            }
            if all_up {
                break;
            }
            unsafe { nv_rs_os_busy_us(1000) };
        }

        // 6. Finalize active flags and log every newly trained link.
        for eng in self.engines.iter_mut() {
            if !(eng.active && eng.nvlink_ready) {
                continue;
            }
            let gid = eng.gpu_id;
            for link in 0..6u8 {
                let info = eng.nvlink_links[link as usize];
                if !info.active && info.remote_gpu_id != 0 {
                    let st = nvl::link_state(eng, link);
                    if st == nvl::LINK_STATE_ACTIVE {
                        eng.nvlink_links[link as usize].active = true;
                    } else {
                        eng.nvlink_links[link as usize].remote_gpu_id = 0;
                        eng.nvlink_links[link as usize].remote_link = 0;
                    }
                    unsafe {
                        nv_rs_nvlink_link_log(
                            gid,
                            u32::from(link),
                            info.remote_gpu_id,
                            u32::from(info.remote_link),
                            u32::from(st),
                            u32::from(nvl::LINK_STATE_ACTIVE),
                        );
                    }
                }
            }
        }
    }

    /// Returns the 6-bit mask of ACTIVE NVLinks from `local_gpu` to `remote_gpu`.
    pub fn nvlink_mask_between(&self, local_gpu: u32, remote_gpu: u32) -> u8 {
        let Some(eng) = self.by_gpu(local_gpu) else {
            return 0;
        };
        let mut mask = 0u8;
        for (idx, link) in eng.nvlink_links.iter().enumerate() {
            if link.active && link.remote_gpu_id == remote_gpu {
                mask |= 1u8 << idx;
            }
        }
        mask
    }

    /// Iterates over all active engines with their `(gpu_id, active_mask, links)`.
    pub fn for_each_nvlink_state(
        &self,
        mut f: impl FnMut(u32, u32, [nv_rs_core::gpu::nvlink::NvlinkLiveLinkInfo; 6]),
    ) {
        for eng in self.engines.iter() {
            if !eng.active {
                continue;
            }
            let mut mask = 0u32;
            for (idx, link) in eng.nvlink_links.iter().enumerate() {
                if link.active {
                    mask |= 1u32 << idx;
                }
            }
            f(eng.gpu_id, mask, eng.nvlink_links);
        }
    }

    #[inline(never)]
    pub fn service_all_interrupts(&mut self) {
        for eng in self.engines.iter_mut() {
            if eng.active {
                eng.service_interrupts();
            }
        }
    }

    /// Programs one direction of the GV100 hardware PCIe P2P Mailbox (`_nv039581rm` ->
    /// `_nv018646rm` on `local`, `_nv018649rm` + `_nv039666rm` on `remote`).
    #[inline(never)]
    fn program_p2p_mailbox_one_way(
        local: &LiveEngine,
        bar0_l: u64,
        peer_l: u8,
        remote: &LiveEngine,
        bar0_r: u64,
        bar1_r: u64,
        peer_r: u8,
    ) {
        let local_to_remote = bar0_l.wrapping_add(0x13_9000);
        let remote_to_local = bar0_r.wrapping_add(0x13_9000);
        let remote_bar1_off = u64::from(peer_r) * 0x1_0000;
        let wmbox_addr = bar1_r.wrapping_add(remote_bar1_off);
        let off_l = u64::from(peer_l) * 0x40;
        let off_r = u64::from(peer_r) * 0x40;

        // 1. `0x20800a71` -> `_nv018646rm` (`busSetupMailboxLocal_GP100`/`GV100`) on `local`:
        let rreqmb = remote_to_local.wrapping_add(off_r).wrapping_add(0x68);
        let wreqmb = remote_to_local.wrapping_add(off_r).wrapping_add(0x70);
        local.wr32(0x13_9048 + off_l, rreqmb as u32);
        local.wr32(0x13_904c + off_l, (rreqmb >> 32) as u32);
        local.wr32(0x13_9050 + off_l, wmbox_addr as u32);
        local.wr32(0x13_9054 + off_l, (wmbox_addr >> 32) as u32);
        local.wr32(0x13_9058 + off_l, wreqmb as u32);
        local.wr32(0x13_905c + off_l, (wreqmb >> 32) as u32);
        let local_wmbox_lo = local.rd32(0x13_9040 + off_l);
        let local_wmbox_hi = local.rd32(0x13_9044 + off_l);
        let local_wmbox = (u64::from(local_wmbox_hi) << 32) | u64::from(local_wmbox_lo);

        // 2. `0x20800a72` -> `_nv018649rm` (`busSetupMailboxRemote_GP100`/`GV100`) on `remote`:
        let bar1_slot_cfg = (((remote_bar1_off >> 16) as u32) * 2) & 0x7_fffe;
        let rresp = local_to_remote
            .wrapping_add(0x1000)
            .wrapping_add(u64::from(peer_l) * 0x100);
        remote.wr32(0x13_9064 + off_r, bar1_slot_cfg);
        remote.wr32(0x13_92fc + off_r, rresp as u32);
        remote.wr32(0x13_9300 + off_r, (rresp >> 32) as u32);

        // 3. `_nv039666rm` (`kbusWriteP2PMailbox_GP100`/`GV100`) on `remote`:
        let _ = remote.rd32(0x13_9068 + off_r);
        remote.wr32(0x13_9068 + off_r, local_wmbox as u32);
        remote.wr32(0x13_906c + off_r, (local_wmbox >> 32) as u32);
    }

    /// Returns the assigned peer aperture ID (`0..7`) on `local_gpu` targeting
    /// `remote_gpu`, if the pair has one.
    ///
    /// The id exists as soon as the pair is known - it is allocated when the
    /// pair's capabilities are first queried, not when a P2P object is created -
    /// because the capability answer carries it. It is the same id the original
    /// driver hands out from its runtime peer table.
    pub fn peer_id_for(&self, local_gpu: u32, remote_gpu: u32) -> Option<u8> {
        if remote_gpu == 0 {
            return None;
        }
        let eng = self.by_gpu(local_gpu)?;
        eng.p2p_peers
            .iter()
            .position(|s| s.remote_gpu_id == remote_gpu)
            .map(|idx| idx as u8)
    }

    /// Finds or allocates the peer aperture ids for a GPU pair, without touching
    /// any hardware and without changing the link's refcount.
    ///
    /// The ids are 3-bit values that appear in the pair's page-table entries
    /// (PTE bits `31:29`). The original driver never programs them into a GPU
    /// register either: they live in a runtime table in `g_uvm_global` and reach
    /// the hardware only inside the page-table entry.
    pub fn alloc_peer_ids(&mut self, gpu_a: u32, gpu_b: u32) -> Option<(u8, u8)> {
        if gpu_a == 0 || gpu_b == 0 || gpu_a == gpu_b {
            return None;
        }
        let idx_a = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_a)?;
        let idx_b = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_b)?;
        if idx_a == idx_b {
            return None;
        }
        if let Some(peer_a) = self.engines[idx_a]
            .p2p_peers
            .iter()
            .position(|s| s.remote_gpu_id == gpu_b)
        {
            let peer_b = self.engines[idx_a].p2p_peers[peer_a].remote_peer_id as usize;
            if peer_b < 8 && self.engines[idx_b].p2p_peers[peer_b].remote_gpu_id == gpu_a {
                return Some((peer_a as u8, peer_b as u8));
            }
        }
        let peer_a = self.engines[idx_a]
            .p2p_peers
            .iter()
            .position(|s| s.remote_gpu_id == 0)?;
        let peer_b = self.engines[idx_b]
            .p2p_peers
            .iter()
            .position(|s| s.remote_gpu_id == 0)?;
        self.engines[idx_a].p2p_peers[peer_a] = P2pPeerSlot {
            remote_gpu_id: gpu_b,
            remote_peer_id: peer_b as u8,
            refcount: 0,
            is_nvlink: false,
            hw_linked: false,
        };
        self.engines[idx_b].p2p_peers[peer_b] = P2pPeerSlot {
            remote_gpu_id: gpu_a,
            remote_peer_id: peer_a as u8,
            refcount: 0,
            is_nvlink: false,
            hw_linked: false,
        };
        Some((peer_a as u8, peer_b as u8))
    }

    /// Allocates peer IDs and programs the bidirectional GV100 hardware PCIe P2P Mailbox
    /// (`_nv039348rm` -> `_nv039581rm` in both directions) between `gpu_a` and `gpu_b`.
    ///
    /// The peer ids may already have been allocated by an earlier capability query;
    /// in that case the hardware link is programmed here for the first time.
    #[inline(never)]
    pub fn setup_p2p_mailbox(
        &mut self,
        gpu_a: u32,
        bar0_a: u64,
        bar1_a: u64,
        gpu_b: u32,
        bar0_b: u64,
        bar1_b: u64,
    ) -> Option<(u8, u8)> {
        if gpu_a == 0 || gpu_b == 0 || gpu_a == gpu_b {
            return None;
        }
        let idx_a = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_a)?;
        let idx_b = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_b)?;
        if idx_a == idx_b {
            return None;
        }
        let (peer_a, peer_b) = self.alloc_peer_ids(gpu_a, gpu_b)?;
        let peer_a = peer_a as usize;
        let peer_b = peer_b as usize;

        let mask_a = self.nvlink_mask_between(gpu_a, gpu_b);
        let mask_b = self.nvlink_mask_between(gpu_b, gpu_a);
        let use_nvlink = mask_a != 0 && mask_b != 0;

        // The PCIe P2P Mailbox is GP100/GV100 hardware. Maxwell and Pascal do not
        // have that register block: `busSetupMailboxLocal_GP100` and
        // `kbusWriteP2PMailbox_GP100` address unrelated registers there, so
        // programming them on a GM107 would corrupt unrelated state. Those
        // architectures carry peer traffic in the MMU peer aperture instead
        // (`PTE_APERTURE_PEER`), which needs no mailbox at all - only the
        // aperture id that goes into the page-table entry.
        let mailbox_hw = !self.engines[idx_a].arch_mode.is_maxwell()
            && !self.engines[idx_b].arch_mode.is_maxwell()
            && !self.engines[idx_a].arch_mode.is_pascal()
            && !self.engines[idx_b].arch_mode.is_pascal();
        let already_linked = self.engines[idx_a].p2p_peers[peer_a].hw_linked
            && self.engines[idx_b].p2p_peers[peer_b].hw_linked;

        if !already_linked && use_nvlink {
            let apply_hshub = |eng: &mut LiveEngine, peer_id: u8, link_mask: u8| -> (u32, u32, u32) {
                use nv_rs_core::gpu::nvlink_gv100 as nvl;
                let mask = u32::from(link_mask & nvl::GV100_LINK_MASK);
                let mut c0 = eng.rd32(u64::from(nvl::HSHUB_CONFIG0));
                let mut c1 = eng.rd32(u64::from(nvl::HSHUB_CONFIG1));
                let mut c2 = eng.rd32(u64::from(nvl::HSHUB_CONFIG2));
                let c6 = eng.rd32(0x001f_bc18);
                c0 &= !(1u32 << (16 + u32::from(peer_id)));
                if peer_id < 4 {
                    let shift = u32::from(peer_id) * 8;
                    c1 = (c1 & !(0xffu32 << shift)) | (mask << shift);
                } else {
                    let shift = u32::from(peer_id - 4) * 8;
                    c2 = (c2 & !(0xffu32 << shift)) | (mask << shift);
                }
                let rc = unsafe { nv_rs_runtime_request_hshub_update(eng.pci, c0, c1, c2, c6) };
                if rc != 0 {
                    // Fallback direct write when PMU is not booted/enforcing priv level.
                    let _ = nvl::program_hshub_peer(eng, peer_id, link_mask);
                }
                let _ = nvl::set_use_nvlink_peer(eng, peer_id, true);
                (
                    eng.rd32(u64::from(nvl::HSHUB_CONFIG0)),
                    eng.rd32(u64::from(nvl::HSHUB_CONFIG1)),
                    eng.rd32(u64::from(nvl::HSHUB_NUM_ACTIVE_LTCS)),
                )
            };
            let (c0a, c1a, c2a) = apply_hshub(&mut self.engines[idx_a], peer_a as u8, mask_a);
            let (c0b, c1b, c2b) = apply_hshub(&mut self.engines[idx_b], peer_b as u8, mask_b);
            unsafe {
                nv_rs_nvlink_hshub_log(gpu_a, peer_a as u32, u32::from(mask_a), c0a, c1a, c2a);
                nv_rs_nvlink_hshub_log(gpu_b, peer_b as u32, u32::from(mask_b), c0b, c1b, c2b);
            }
        } else if mailbox_hw && !already_linked {
            Self::program_p2p_mailbox_one_way(
                &self.engines[idx_a],
                bar0_a,
                peer_a as u8,
                &self.engines[idx_b],
                bar0_b,
                bar1_b,
                peer_b as u8,
            );
            Self::program_p2p_mailbox_one_way(
                &self.engines[idx_b],
                bar0_b,
                peer_b as u8,
                &self.engines[idx_a],
                bar0_a,
                bar1_a,
                peer_a as u8,
            );
        }

        let hw_linked = already_linked || use_nvlink || mailbox_hw;
        self.engines[idx_a].p2p_peers[peer_a].refcount = self.engines[idx_a].p2p_peers[peer_a]
            .refcount
            .saturating_add(1);
        self.engines[idx_b].p2p_peers[peer_b].refcount = self.engines[idx_b].p2p_peers[peer_b]
            .refcount
            .saturating_add(1);
        self.engines[idx_a].p2p_peers[peer_a].is_nvlink = use_nvlink;
        self.engines[idx_b].p2p_peers[peer_b].is_nvlink = use_nvlink;
        self.engines[idx_a].p2p_peers[peer_a].hw_linked = hw_linked;
        self.engines[idx_b].p2p_peers[peer_b].hw_linked = hw_linked;
        Some((peer_a as u8, peer_b as u8))
    }

    /// Decrements the refcount on the P2P Mailbox link between `gpu_a` and `gpu_b` and
    /// tears down both hardware slots (`_nv018452rm`) when the refcount reaches 0.
    #[inline(never)]
    pub fn teardown_p2p_mailbox(&mut self, gpu_a: u32, gpu_b: u32) {
        if gpu_a == 0 || gpu_b == 0 || gpu_a == gpu_b {
            return;
        }
        let Some(idx_a) = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_a)
        else {
            return;
        };
        let Some(idx_b) = self
            .engines
            .iter()
            .position(|e| e.active && e.gpu_id == gpu_b)
        else {
            return;
        };
        if let Some(peer_a) = self.engines[idx_a]
            .p2p_peers
            .iter()
            .position(|s| s.remote_gpu_id == gpu_b && s.refcount > 0)
        {
            let peer_b = self.engines[idx_a].p2p_peers[peer_a].remote_peer_id as usize;
            let new_rc = self.engines[idx_a].p2p_peers[peer_a]
                .refcount
                .saturating_sub(1);
            self.engines[idx_a].p2p_peers[peer_a].refcount = new_rc;
            if peer_b < 8 && self.engines[idx_b].p2p_peers[peer_b].remote_gpu_id == gpu_a {
                self.engines[idx_b].p2p_peers[peer_b].refcount = new_rc;
            }
            if new_rc == 0 {
                let clear_hshub = |eng: &mut LiveEngine, peer_id: u8| {
                    use nv_rs_core::gpu::nvlink_gv100 as nvl;
                    if peer_id >= 8 {
                        return;
                    }
                    let mut c0 = eng.rd32(u64::from(nvl::HSHUB_CONFIG0));
                    let mut c1 = eng.rd32(u64::from(nvl::HSHUB_CONFIG1));
                    let mut c2 = eng.rd32(u64::from(nvl::HSHUB_CONFIG2));
                    let c6 = eng.rd32(u64::from(nvl::HSHUB_CONFIG6));
                    c0 |= 1u32 << (16 + u32::from(peer_id));
                    if peer_id < 4 {
                        c1 &= !(0xffu32 << (u32::from(peer_id) * 8));
                    } else {
                        c2 &= !(0xffu32 << (u32::from(peer_id - 4) * 8));
                    }
                    let rc = unsafe { nv_rs_runtime_request_hshub_update(eng.pci, c0, c1, c2, c6) };
                    if rc != 0 {
                        nvl::clear_hshub_peer(eng, peer_id);
                    }
                };
                if self.engines[idx_a].p2p_peers[peer_a].hw_linked {
                    if self.engines[idx_a].p2p_peers[peer_a].is_nvlink {
                        clear_hshub(&mut self.engines[idx_a], peer_a as u8);
                    } else {
                        self.engines[idx_a].destroy_p2p_mailbox_slot(peer_a as u8);
                    }
                }
                self.engines[idx_a].p2p_peers[peer_a] = P2pPeerSlot::empty();
                if peer_b < 8 && self.engines[idx_b].p2p_peers[peer_b].remote_gpu_id == gpu_a {
                    if self.engines[idx_b].p2p_peers[peer_b].hw_linked {
                        if self.engines[idx_b].p2p_peers[peer_b].is_nvlink {
                            clear_hshub(&mut self.engines[idx_b], peer_b as u8);
                        } else {
                            self.engines[idx_b].destroy_p2p_mailbox_slot(peer_b as u8);
                        }
                    }
                    self.engines[idx_b].p2p_peers[peer_b] = P2pPeerSlot::empty();
                }
            }
        }
    }

    #[inline(never)]
    pub fn clear_and_free(&mut self) {
        for eng in self.engines.iter_mut() {
            eng.clear_and_free();
        }
    }

    #[inline(never)]
    pub fn flush_gpu_tlb(&mut self, gpu_id: u32, pdb_phys: u64) {
        if pdb_phys == 0 {
            return;
        }
        if gpu_id != 0 {
            if let Some(eng) = self.by_gpu_mut(gpu_id) {
                eng.flush_tlb(pdb_phys);
            }
        } else {
            for eng in self.engines.iter_mut() {
                if eng.active {
                    eng.flush_tlb(pdb_phys);
                }
            }
        }
    }
}

impl Engine for LiveEnginePool {
    fn gm107_interrupt_status(&mut self, gpu: u32) -> Option<[u32; 2]> {
        self.by_gpu_mut(gpu)?.gm107_interrupt_status(gpu)
    }

    fn present(&self, gpu: u32) -> bool {
        self.by_gpu(gpu).is_some()
    }

    fn userd_block_available(&self, gpu: u32, id: u32, owner: u64) -> bool {
        self.by_gpu(gpu).is_some_and(|e| e.userd_block_available(gpu, id, owner))
    }
    fn claim_userd_block(&mut self, gpu: u32, id: u32, owner: u64) -> NvStatus {
        self.by_gpu_mut(gpu).map_or(status::INVALID_STATE, |e| e.claim_userd_block(gpu, id, owner))
    }
    fn userd_aperture(&self, gpu: u32, id: u32, owner: u64, vram: u64) -> Option<u64> {
        self.by_gpu(gpu)?.userd_aperture(gpu, id, owner, vram)
    }

    fn gm107_userd(&self, gpu: u32, id: u32) -> Option<u64> {
        self.by_gpu(gpu)?.gm107_userd(gpu, id)
    }

    fn gm107_observe_channel_close(&self, gpu: u32, id: u32, finished: bool) {
        if let Some(engine) = self.by_gpu(gpu) { engine.gm107_observe_channel_close(gpu, id, finished); }
    }

    fn gm107_channel_directory(&self, gpu: u32, directory: Option<nv_rs_core::rmapi::channel::PageDir>) {
        if let Some(engine) = self.by_gpu(gpu) { engine.gm107_channel_directory(gpu, directory); }
    }

    fn kernel_ids(&mut self, gpu: u32) -> KernelIds {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.kernel_ids(gpu),
            None => KernelIds {
                channel_blocks: 0,
                groups: 0,
                channels: 0,
            },
        }
    }

    fn engine_runlist(&mut self, gpu: u32, engine: u32) -> Option<u32> {
        self.by_gpu_mut(gpu)?.engine_runlist(gpu, engine)
    }

    fn ramfc_policy(&mut self, gpu: u32) -> RamfcPolicy {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.ramfc_policy(gpu),
            None => RamfcPolicy {
                flag_3f9: false,
                engine_mode_84c: Some(2),
                subdevice: 0,
            },
        }
    }

    fn timestamp(&mut self, gpu: u32) -> [u32; 2] {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.timestamp(gpu),
            None => [0, 0],
        }
    }

    fn dummy_page(&mut self, gpu: u32) -> Option<u64> {
        self.by_gpu_mut(gpu)?.dummy_page(gpu)
    }

    fn method_buffers_alloc(&mut self, gpu: u32, group: u32) -> Result<[u64; RUNQUEUES], NvStatus> {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.method_buffers_alloc(gpu, group),
            None => Err(status::INVALID_STATE),
        }
    }

    fn method_buffers_free(&mut self, gpu: u32, group: u32) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.method_buffers_free(gpu, group);
        }
    }

    fn instance_alloc(&mut self, gpu: u32, channel: u32) -> Result<Instance, NvStatus> {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_alloc(gpu, channel),
            None => Err(status::INVALID_STATE),
        }
    }

    fn instance_free(&mut self, gpu: u32, channel: u32, instance: Instance) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.instance_free(gpu, channel, instance);
        }
    }

    fn instance_begin(&mut self, gpu: u32, instance: Instance, phase: Phase) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_begin(gpu, instance, phase),
            None => status::INVALID_STATE,
        }
    }

    fn instance_end(&mut self, gpu: u32, instance: Instance, phase: Phase) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.instance_end(gpu, instance, phase);
        }
    }

    fn instance_zero(&mut self, gpu: u32, instance: Instance, offset: u32, bytes: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_zero(gpu, instance, offset, bytes),
            None => status::INVALID_STATE,
        }
    }

    fn instance_write(&mut self, gpu: u32, instance: Instance, words: &[(u32, u32)]) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_write(gpu, instance, words),
            None => status::INVALID_STATE,
        }
    }

    fn instance_write64(
        &mut self,
        gpu: u32,
        instance: Instance,
        offset: u32,
        value: u64,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_write64(gpu, instance, offset, value),
            None => status::INVALID_STATE,
        }
    }

    fn instance_flush(&mut self, gpu: u32, instance: Instance) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.instance_flush(gpu, instance);
        }
    }

    fn instance_modify(
        &mut self,
        gpu: u32,
        instance: Instance,
        offset: u32,
        clear: u32,
        set: u32,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.instance_modify(gpu, instance, offset, clear, set),
            None => status::INVALID_STATE,
        }
    }

    fn userd_clear(&mut self, gpu: u32, address: u64, bytes: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.userd_clear(gpu, address, bytes),
            None => status::INVALID_STATE,
        }
    }

    fn bind(&mut self, gpu: u32, channel: u32, word: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.bind(gpu, channel, word),
            None => status::INVALID_STATE,
        }
    }

    fn enable(&mut self, gpu: u32, channel: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.enable(gpu, channel),
            None => status::INVALID_STATE,
        }
    }

    fn disable(&mut self, gpu: u32, channel: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.disable(gpu, channel),
            None => status::INVALID_STATE,
        }
    }

    fn channel_idle(&mut self, gpu: u32, channel: u32) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.channel_idle(gpu, channel);
        }
    }

    fn unbind(&mut self, gpu: u32, channel: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.unbind(gpu, channel),
            None => status::INVALID_STATE,
        }
    }

    fn channel_status(&mut self, gpu: u32, channel: u32) -> u32 {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.channel_status(gpu, channel),
            None => 0,
        }
    }

    fn bus_flush(&mut self, gpu: u32) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.bus_flush(gpu);
        }
    }

    fn runlist_flush(&mut self, gpu: u32) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.runlist_flush(gpu);
        }
    }

    fn runlist_begin(&mut self, gpu: u32, runlist: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.runlist_begin(gpu, runlist),
            None => status::INVALID_STATE,
        }
    }

    fn runlist_group(&mut self, gpu: u32, header: [u32; 4]) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.runlist_group(gpu, header),
            None => status::INVALID_STATE,
        }
    }

    fn runlist_channel(&mut self, gpu: u32, entry: [u32; 4]) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.runlist_channel(gpu, entry),
            None => status::INVALID_STATE,
        }
    }

    fn runlist_submit(&mut self, gpu: u32, runlist: u32) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.runlist_submit(gpu, runlist),
            None => status::INVALID_STATE,
        }
    }

    fn timeslice_fields(&mut self, gpu: u32, microseconds: u64) -> Result<(u8, u8), NvStatus> {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.timeslice_fields(gpu, microseconds),
            None => Err(status::INVALID_STATE),
        }
    }

    fn set_timeslice(
        &mut self,
        gpu: u32,
        runlist: Option<u32>,
        group: u32,
        microseconds: u64,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.set_timeslice(gpu, runlist, group, microseconds),
            None => status::INVALID_STATE,
        }
    }

    fn preempt_group(
        &mut self,
        gpu: u32,
        group: u32,
        wait: bool,
        timeout_us: Option<u32>,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.preempt_group(gpu, group, wait, timeout_us),
            None => status::INVALID_STATE,
        }
    }

    fn video_notify_begin(&mut self, gpu: u32, address: u64, size: u64) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.video_notify_begin(gpu, address, size),
            None => status::INVALID_STATE,
        }
    }

    fn video_notify_write(
        &mut self,
        gpu: u32,
        address: u64,
        offset: u64,
        bytes: &[u8],
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.video_notify_write(gpu, address, offset, bytes),
            None => status::INVALID_STATE,
        }
    }

    fn video_notify_end(&mut self, gpu: u32, address: u64) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.video_notify_end(gpu, address);
        }
    }

    fn video_object_alloc(
        &mut self,
        gpu: u32,
        channel: u32,
        runlist: u32,
        instance: Instance,
        class: u32,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.video_object_alloc(gpu, channel, runlist, instance, class),
            None => status::OK,
        }
    }
    fn gr_object_alloc(&mut self, gpu: u32, object: &GrObject) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.gr_object_alloc(gpu, object),
            None => status::INVALID_STATE,
        }
    }

    fn gr_object_free(&mut self, gpu: u32, object: &GrObject) {
        if let Some(e) = self.by_gpu_mut(gpu) {
            e.gr_object_free(gpu, object);
        }
    }

    fn gr_context_buffers(
        &mut self,
        gpu: u32,
        group: u32,
        buffers: &mut [ContextBuffer; CONTEXT_BUFFERS],
    ) -> Result<usize, NvStatus> {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.gr_context_buffers(gpu, group, buffers),
            None => Err(status::INVALID_STATE),
        }
    }

    fn promote_ctx(
        &mut self,
        gpu: u32,
        group: u32,
        channel: u32,
        instance: Instance,
        entries: &[PromoteEntry],
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.promote_ctx(gpu, group, channel, instance, entries),
            None => status::INVALID_STATE,
        }
    }

    fn evict_ctx(&mut self, gpu: u32, group: u32, channel: u32, instance: Instance) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.evict_ctx(gpu, group, channel, instance),
            None => status::INVALID_STATE,
        }
    }

    fn p2p_mailbox_setup(
        &mut self,
        gpu_a: u32,
        bar0_a: u64,
        bar1_a: u64,
        gpu_b: u32,
        bar0_b: u64,
        bar1_b: u64,
    ) -> Option<(u8, u8)> {
        self.setup_p2p_mailbox(gpu_a, bar0_a, bar1_a, gpu_b, bar0_b, bar1_b)
    }

    fn p2p_mailbox_teardown(&mut self, gpu_a: u32, gpu_b: u32) {
        self.teardown_p2p_mailbox(gpu_a, gpu_b);
    }

    fn default_page_dir(&mut self, gpu: u32) -> Option<u64> {
        self.by_gpu_mut(gpu).and_then(|e| e.default_page_dir(gpu))
    }

    fn map_default_sysmem(
        &mut self,
        gpu: u32,
        va: u64,
        os_token: u64,
        start_page: u64,
        page_count: u64,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.map_default_sysmem(gpu, va, os_token, start_page, page_count),
            None => status::OK,
        }
    }

    fn map_default_vram(
        &mut self,
        gpu: u32,
        va: u64,
        vram_phys: u64,
        size: u64,
        pte_kind: u8,
    ) -> NvStatus {
        match self.by_gpu_mut(gpu) {
            Some(e) => e.map_default_vram(gpu, va, vram_phys, size, pte_kind),
            None => status::OK,
        }
    }
}
