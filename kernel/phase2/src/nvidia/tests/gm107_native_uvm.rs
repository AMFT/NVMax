//! Exercise the production tree with device addresses distinct from CPU pointers.
#![allow(dead_code)]
use nv_rs_core::gpu::legacy_hal::mmu_v1 as gm107;
use nv_rs_core::uvm::{mmu_v1, mmu_v2, status, va_space::Protection};
use std::cell::RefCell;
use std::ffi::c_void;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering::SeqCst};
const PAGE_4K: u64 = 4096;
const PAGE_2M: u64 = 2 << 20;
#[derive(Debug, PartialEq)]
enum HugeMapResult {
    Mapped,
    HasSubtable,
    NoMemory,
}

struct KernelVec<T>(Vec<T>);
impl<T> KernelVec<T> {
    const fn new() -> Self {
        Self(Vec::new())
    }
    fn push(&mut self, v: T) -> Option<usize> {
        self.0.push(v);
        Some(self.0.len() - 1)
    }
    fn as_slice(&self) -> &[T] {
        &self.0
    }
    fn iter(&self) -> std::slice::Iter<'_, T> {
        self.0.iter()
    }
    fn pop(&mut self) -> Option<T> {
        self.0.pop()
    }
    fn clear_and_free(&mut self) {
        self.0.clear()
    }
}
static NEXT: AtomicU64 = AtomicU64::new(0x80000000);
static ALLOCS: AtomicUsize = AtomicUsize::new(0);
static REJECT_ROOT: AtomicBool = AtomicBool::new(true);
static REJECT_LINK: AtomicBool = AtomicBool::new(true);
static RETIRED: AtomicBool = AtomicBool::new(false);
static TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
thread_local! { static WRITES: RefCell<Vec<(usize,u32,u64)>> = const { RefCell::new(Vec::new()) }; }
mod rmapi_node {
    use super::*;
    pub unsafe fn uvm_maxwell_owner(_: u32, _: u64) -> Result<*mut c_void, ()> {
        Ok(ptr::dangling_mut())
    }
    pub unsafe fn gm107_uvm_directory(
        _: u32,
        _: u64,
        _: u64,
        entries: u32,
        revoke: bool,
    ) -> nv_rs_abi::NvStatus {
        if !revoke {
            assert_eq!(entries, 8192);
            return if REJECT_ROOT.swap(false, SeqCst) {
                status::INVALID_STATE
            } else {
                status::OK
            };
        }
        if RETIRED.load(SeqCst) {
            status::OK
        } else {
            status::INVALID_STATE
        }
    }
}
unsafe fn nv_rs_uvm_maxwell_table(_: *mut c_void, bytes: usize, dma: *mut u64) -> *mut c_void {
    assert!(matches!(bytes, 65536 | 262144));
    *dma = NEXT.fetch_add(bytes as u64, SeqCst);
    ALLOCS.fetch_add(1, SeqCst);
    Box::into_raw(vec![0u64; bytes / 8].into_boxed_slice())
        .cast::<u64>()
        .cast()
}
unsafe fn nv_rs_uvm_maxwell_free_table(_: *mut c_void, bytes: usize, cpu: *mut c_void, _: u64) {
    drop(Box::from_raw(ptr::slice_from_raw_parts_mut(
        cpu.cast::<u64>(),
        bytes / 8,
    )));
    ALLOCS.fetch_sub(1, SeqCst);
}
unsafe fn nv_rs_uvm_maxwell_write(cpu: *mut c_void, bytes: usize, i: u32, v: u64) -> bool {
    assert!((i as usize) < bytes / 8);
    if bytes == 65536 && REJECT_LINK.swap(false, SeqCst) {
        return false;
    }
    cpu.cast::<u64>().add(i as usize).write(v);
    WRITES.with(|w| w.borrow_mut().push((bytes, i, v)));
    true
}
unsafe fn nv_rs_uvm_maxwell_map_ram(_: *mut c_void, p: u64, dma: *mut u64) -> bool {
    *dma = p + 0x04000000;
    true
}
unsafe fn nv_rs_uvm_maxwell_stopped(_: *mut c_void) -> bool {
    false
}
unsafe fn nv_rs_uvm_maxwell_close(_: *mut c_void) {
    assert_eq!(ALLOCS.load(SeqCst), 0);
}
unsafe fn nv_rs_uvm_alloc_pt_page(_: *mut u64, _: *mut *mut c_void) -> i32 {
    panic!("Volta allocation")
}
unsafe fn nv_rs_uvm_free_pt_page(_: *mut c_void) {
    panic!("Volta release")
}
unsafe fn nv_rs_uvm_write64(_: *mut c_void, _: u32, _: u64) {
    panic!("Volta encoding")
}

include!("../kernel/uvm_page_tree.rs");

#[test]
fn maxwell_root_leaf_dma_boundaries_and_revoke() {
    let _guard = TEST_LOCK.lock().unwrap();
    REJECT_ROOT.store(true, SeqCst);
    REJECT_LINK.store(true, SeqCst);
    RETIRED.store(false, SeqCst);
    let mut tree = SysmemPageTree::new();
    assert!(tree.init(0x123400000001, 0));
    assert_eq!(tree.pages.as_slice()[0].bytes, 65536);
    assert_eq!(tree.publish_maxwell(), status::INVALID_STATE);
    assert!(!tree.published);
    assert_eq!(tree.publish_maxwell(), status::OK);
    let va = (1u64 << 40) - 4096;
    assert!(!tree.map_page_4k(va, 0x10000, false, Protection::ReadOnly, false));
    assert_eq!(ALLOCS.load(SeqCst), 1);
    assert!(tree.map_page_4k(va, 0x10000, false, Protection::ReadOnly, false));
    let leaf = tree.pages.as_slice()[1];
    assert_eq!(leaf.slot, 8191);
    assert_eq!(leaf.bytes, 262144);
    let addr = 0x04010000;
    let expected = mmu_v1::make_pte(
        mmu_v1::Aperture::SystemCoherent,
        addr,
        Protection::ReadOnly,
        false,
    );
    unsafe {
        assert_eq!(
            tree.pages.as_slice()[0].cpu.cast::<u64>().add(8191).read(),
            mmu_v1::make_pde(None, Some((leaf.phys, false)))
        );
        assert_eq!(leaf.cpu.cast::<u64>().add(32767).read(), expected);
    }
    assert!(tree.map_sked_reflected_4k(va - 4096));
    assert_eq!(tree.pages.as_slice().len(), 2);
    assert!(!tree.map_sked_reflected_4k(va + 4096));
    assert_eq!(tree.write_pte_2m(0, 1), HugeMapResult::HasSubtable);
    assert!(!tree.write_pte_4k(0, 1));
    tree.unmap_range(va - 4096, 8192);
    unsafe {
        assert_eq!(leaf.cpu.cast::<u64>().add(32767).read(), 0);
    }
    assert!(tree.published);
    assert!(!tree.destroy());
    assert!(tree.pending_release && !tree.active);
    assert!(!tree.map_sked_reflected_4k(va));
    assert_eq!(ALLOCS.load(SeqCst), 2);
    RETIRED.store(true, SeqCst);
    assert!(tree.destroy());
    assert!(!tree.active && !tree.pending_release);
}

#[test]
fn maxwell_4k_peer_mapping_cas_restore_and_big_page_rejection() {
    let _guard = TEST_LOCK.lock().unwrap();
    use nv_rs_core::uvm::m10_peer_routes::{
        Bar1OwnerSlot, PeerClientTracker, PeerRouteTableView, PteRouteSlot, RouteInstallSpec,
        RouteTarget, MAX_BAR1_OWNER_RECORDS, MAX_PTE_ROUTE_RECORDS,
    };

    REJECT_ROOT.store(false, SeqCst);
    REJECT_LINK.store(false, SeqCst);
    RETIRED.store(true, SeqCst);

    let mut tree = SysmemPageTree::new();
    assert!(tree.init(0x123400000002, 0));
    assert_eq!(tree.publish_maxwell(), status::OK);

    let va_a = 0x0040_0000u64;
    let va_b = 0x0040_1000u64;
    assert!(tree.map_page_4k(va_a, 0x20000, false, Protection::ReadWrite, false));
    assert!(tree.map_page_4k(va_b, 0x21000, false, Protection::ReadWrite, false));
    let orig_a = tree.read_pte_4k(va_a).unwrap();
    let orig_b = tree.read_pte_4k(va_b).unwrap();

    // Direct map_page_4k_peer bounds checks: peer_id > 7 and >= 128 GiB fail closed.
    assert!(!tree.map_page_4k_peer(va_a, 8, 0x28000, Protection::ReadWrite, false, 0));
    assert!(!tree.map_page_4k_peer(va_a, 0, 1u64 << 37, Protection::ReadWrite, false, 0));
    assert_eq!(tree.read_pte_4k(va_a).unwrap(), orig_a);

    // PeerWindow >= 1 TiB (e.g. 3.75 TiB unmapped BAR1) fails closed.
    assert!(!tree.map_page_4k_peer_window(va_a, 0x3bff_0000_0000, Protection::ReadWrite, false, 0,));

    // Couple real Maxwell `SysmemPageTree::cas_replace_pte_4k` with `PeerRouteTableView`!
    let mut routes = vec![PteRouteSlot::EMPTY; MAX_PTE_ROUTE_RECORDS];
    let mut owners = vec![Bar1OwnerSlot::EMPTY; MAX_BAR1_OWNER_RECORDS];
    let mut view = PeerRouteTableView::new(&mut routes, &mut owners);
    let mut tracker = PeerClientTracker::new([64, 2560]);
    tracker.register_client(55, 9001, [16, 1280]).unwrap();

    view.install_route_4k(
        &RouteInstallSpec {
            session_id: 55,
            owner_gpu_id: 0,
            owner_va_space_id: 1,
            target_gpu_id: 3,
            va: va_a,
            original_pte: orig_a,
            target: RouteTarget::PeerVram {
                peer_id: 3,
                phys_offset: 0x0_8000_1000,
            },
            prot: Protection::ReadWrite,
            kind: 0,
        },
        |_, _, v, exp, new_pte| tree.cas_replace_pte_4k(v, exp, new_pte),
    )
    .unwrap();

    view.install_route_4k(
        &RouteInstallSpec {
            session_id: 55,
            owner_gpu_id: 0,
            owner_va_space_id: 1,
            target_gpu_id: 1,
            va: va_b,
            original_pte: orig_b,
            target: RouteTarget::PeerWindow {
                bus_addr: 0x0000_00f8_0000_0000,
            },
            prot: Protection::ReadWrite,
            kind: 0,
        },
        |_, _, v, exp, new_pte| tree.cas_replace_pte_4k(v, exp, new_pte),
    )
    .unwrap();

    assert_ne!(tree.read_pte_4k(va_a).unwrap(), orig_a);
    assert_ne!(tree.read_pte_4k(va_b).unwrap(), orig_b);

    // Inject a 64 KiB big-page dual-PDE on a separate PDE slot (`va_big = 0x0800_0000`) and
    // verify `read_pte_4k`, `cas_replace_pte_4k`, and `map_page_4k_peer` all reject big pages!
    let va_big = 0x0800_0000u64;
    let walk_big = gm107::walk_va(va_big, 17).unwrap();
    unsafe {
        let root = tree.pages.as_slice()[0];
        let big_pde = mmu_v1::make_pde(Some((0x0_7ffe_0000, true)), Some((0x1_0000_1000, false)));
        assert!(nv_rs_uvm_maxwell_write(
            root.cpu,
            root.bytes,
            walk_big.pde_index,
            big_pde,
        ));
    }
    assert_eq!(
        tree.read_pte_4k(va_big),
        Err(mmu_v1::PteCasResult::BigPageRejected)
    );
    assert_eq!(
        tree.cas_replace_pte_4k(va_big, 0, 1),
        mmu_v1::PteCasResult::BigPageRejected
    );
    assert!(!tree.map_page_4k_peer(va_big, 0, 0x1000, Protection::ReadWrite, false, 0));

    // Close fd-bound session lease (`P3-AC4`): restores BOTH 4 KiB leaves newest-first!
    let rep = view
        .close_session_lease(
            &mut tracker,
            55,
            &[],
            || true,
            |_, _, v, exp, new_pte| tree.cas_replace_pte_4k(v, exp, new_pte),
        )
        .unwrap();
    assert_eq!(rep.restored, 2);
    assert_eq!(rep.pte_failed, 0);
    assert_eq!(tree.read_pte_4k(va_a).unwrap(), orig_a);
    assert_eq!(tree.read_pte_4k(va_b).unwrap(), orig_b);

    assert!(tree.destroy());
}
