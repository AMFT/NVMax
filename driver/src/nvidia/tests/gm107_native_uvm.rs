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
