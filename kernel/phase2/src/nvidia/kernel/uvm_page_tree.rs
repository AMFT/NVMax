#[derive(Clone, Copy)]
struct PtPage {
    phys: u64,
    cpu: *mut c_void,
    /// Parent table index and slot (for quick child lookup without reading back).
    parent: u32,
    slot: u16,
    bytes: usize,
}

/// Native UVM directory and its owned tables. Maxwell uses two levels, Volta five.
struct SysmemPageTree {
    active: bool,
    token: u64,
    gpu_id: u32,
    root_phys: u64,
    maxwell_dma: *mut c_void,
    published: bool,
    pending_release: bool,
    pages: KernelVec<PtPage>,
}

impl SysmemPageTree {
    const fn new() -> Self {
        Self {
            active: false,
            token: 0,
            gpu_id: 0,
            root_phys: 0,
            maxwell_dma: ptr::null_mut(),
            published: false,
            pending_release: false,
            pages: KernelVec::new(),
        }
    }

    fn alloc_page(&mut self, parent: u32, slot: u16, level: u8) -> Option<usize> {
        let mut phys = 0u64;
        let mut cpu: *mut c_void = ptr::null_mut();
        let bytes = if self.maxwell_dma.is_null() {
            if unsafe { nv_rs_uvm_alloc_pt_page(&mut phys, &mut cpu) } != 0 {
                return None;
            }
            PAGE_4K as usize
        } else {
            let levels = gm107::init_levels_gm10x(17).ok()?;
            let bytes = levels[if level == 0 { 0 } else { 2 }].table_bytes() as usize;
            cpu = unsafe { nv_rs_uvm_maxwell_table(self.maxwell_dma, bytes, &mut phys) };
            if cpu.is_null() {
                return None;
            }
            bytes
        };
        let Some(idx) = self.pages.push(PtPage {
            phys,
            cpu,
            parent,
            slot,
            bytes,
        }) else {
            self.free_table(cpu, phys, bytes);
            return None;
        };
        Some(idx)
    }

    fn free_table(&self, cpu: *mut c_void, dma: u64, bytes: usize) {
        unsafe {
            if self.maxwell_dma.is_null() {
                nv_rs_uvm_free_pt_page(cpu);
            } else {
                nv_rs_uvm_maxwell_free_table(self.maxwell_dma, bytes, cpu, dma);
            }
        }
    }

    fn init(&mut self, token: u64, gpu_id: u32) -> bool {
        if self.active && self.token == token {
            return true;
        }
        match unsafe { rmapi_node::uvm_maxwell_owner(gpu_id, token) } {
            Ok(owner) => self.maxwell_dma = owner,
            Err(()) => return false,
        }
        if let Some(root) = self.alloc_page(u32::MAX, 0, 0) {
            self.token = token;
            self.gpu_id = gpu_id;
            self.root_phys = self.pages.as_slice()[root].phys;
            self.active = true;
            true
        } else {
            self.destroy();
            false
        }
    }

    fn publish_maxwell(&mut self) -> nv_rs_abi::NvStatus {
        if self.published {
            return status::OK;
        }
        let entries = (self.pages.as_slice()[0].bytes / 8) as u32;
        let rc = unsafe {
            rmapi_node::gm107_uvm_directory(self.gpu_id, self.token, self.root_phys, entries, false)
        };
        self.published = rc == status::OK;
        rc
    }

    fn destroy(&mut self) -> bool {
        if !self.maxwell_dma.is_null() && self.published {
            let status = unsafe {
                rmapi_node::gm107_uvm_directory(self.gpu_id, self.token, self.root_phys, 0, true)
            };
            if status != status::OK && !unsafe { nv_rs_uvm_maxwell_stopped(self.maxwell_dma) } {
                self.active = false;
                self.pending_release = true;
                return false;
            }
            self.published = false;
        }
        for page in self.pages.iter() {
            if !page.cpu.is_null() {
                self.free_table(page.cpu, page.phys, page.bytes);
            }
        }
        self.pages.clear_and_free();
        self.pending_release = false;
        if !self.maxwell_dma.is_null() {
            unsafe { nv_rs_uvm_maxwell_close(self.maxwell_dma) };
            self.maxwell_dma = ptr::null_mut();
        }
        self.token = 0;
        self.gpu_id = 0;
        self.root_phys = 0;
        self.active = false;
        true
    }

    fn find_child(&self, parent: usize, slot: u16) -> Option<usize> {
        let slice = self.pages.as_slice();
        (1..slice.len()).find(|&i| slice[i].parent == parent as u32 && slice[i].slot == slot)
    }

    fn find_or_alloc_child(&mut self, parent: usize, slot: u16, level: u8) -> Option<usize> {
        if let Some(i) = self.find_child(parent, slot) {
            return Some(i);
        }
        let child = self.alloc_page(parent as u32, slot, level)?;
        let slice = self.pages.as_slice();
        let child_phys = slice[child].phys;
        let parent_cpu = slice[parent].cpu;
        if level == 4 {
            // PDE0 entries are 16 bytes: low 8 B has IS_PDE (bit 0 = 0 for PDE),
            // upper 8 B points to the 4K PTE table. Clear low 8 B in case a 2M PTE
            // previously lived in this slot.
            let pde = mmu_v2::make_dual_pde_small(child_phys, false);
            let slot_off = u32::from(slot) * 16;
            unsafe {
                nv_rs_uvm_write64(parent_cpu, slot_off, 0);
                nv_rs_uvm_write64(parent_cpu, slot_off + 8, pde);
            }
        } else {
            let pde = mmu_v2::make_single_pde(child_phys, false);
            unsafe { nv_rs_uvm_write64(parent_cpu, u32::from(slot) * 8, pde) };
        }
        Some(child)
    }

    /// Writes a 2 MiB huge-page PTE directly into PDE0 (depth 3, 16-byte slot:
    /// low 64 bits = PTE with VALID=1/IS_PDE=0, high 64 bits = 0), matching
    /// `uvm_pascal_mmu.c` `page_table_depth_pascal(UVM_PAGE_SIZE_2M) == 3`.
    fn write_pte_2m(&mut self, va: u64, pte: u64) -> HugeMapResult {
        if !self.maxwell_dma.is_null() {
            return HugeMapResult::HasSubtable;
        }
        if !self.active {
            return HugeMapResult::NoMemory;
        }
        let (i3, i2, i1, i0, _) = mmu_v2::va_indices_4k(va);
        let Some(p2) = self.find_or_alloc_child(0, i3, 1) else {
            return HugeMapResult::NoMemory;
        };
        let Some(p1) = self.find_or_alloc_child(p2, i2, 2) else {
            return HugeMapResult::NoMemory;
        };
        let Some(p0) = self.find_or_alloc_child(p1, i1, 3) else {
            return HugeMapResult::NoMemory;
        };
        if self.find_child(p0, i0).is_some() {
            return HugeMapResult::HasSubtable;
        }
        let slot_off = u32::from(i0) * 16;
        let p0_cpu = self.pages.as_slice()[p0].cpu;
        unsafe {
            nv_rs_uvm_write64(p0_cpu, slot_off, pte);
            nv_rs_uvm_write64(p0_cpu, slot_off + 8, 0);
        }
        HugeMapResult::Mapped
    }

    fn write_pte_4k(&mut self, va: u64, pte: u64) -> bool {
        if !self.maxwell_dma.is_null() {
            return false;
        } // This path accepts MMU v2 words only.
        if !self.active {
            return false;
        }
        let (i3, i2, i1, i0, ip) = mmu_v2::va_indices_4k(va);
        let Some(p2) = self.find_or_alloc_child(0, i3, 1) else {
            return false;
        };
        let Some(p1) = self.find_or_alloc_child(p2, i2, 2) else {
            return false;
        };
        let Some(p0) = self.find_or_alloc_child(p1, i1, 3) else {
            return false;
        };
        let Some(pt) = self.find_or_alloc_child(p0, i0, 4) else {
            return false;
        };
        let pt_cpu = self.pages.as_slice()[pt].cpu;
        unsafe { nv_rs_uvm_write64(pt_cpu, u32::from(ip) * 8, pte) };
        true
    }

    // Compare the DMA-backed bytes with the mapping just installed. Use
    // driver-owned allocations even if a PDE contains an unexpected address.
    fn maxwell_mapping_matches(&self, va: u64, expected: u64) -> bool {
        let Ok(walk) = gm107::walk_va(va, 17) else { return false };
        let Some(child) = self.find_child(0, walk.pde_index as u16) else { return false };
        let root = self.pages.as_slice()[0];
        let leaf = self.pages.as_slice()[child];
        let read = |page: PtPage, index: u32| {
            if page.cpu.is_null() || index as usize >= page.bytes / 8 { return None }
            Some(u64::from_le(unsafe { ptr::read_volatile(page.cpu.cast::<u64>().add(index as usize)) }))
        };
        root.phys == self.root_phys
            && read(root, walk.pde_index) == Some(mmu_v1::make_pde(None, Some((leaf.phys, false))))
            && read(leaf, walk.small_pte_index) == Some(expected)
    }

    fn write_maxwell_4k(&mut self, va: u64, word: u64) -> bool {
        let Ok(walk) = gm107::walk_va(va, 17) else {
            return false;
        };
        if !self.active || walk.small_page_offset != 0 {
            return false;
        }
        let slot = walk.pde_index as u16;
        if let Some(child) = self.find_child(0, slot) {
            let leaf = self.pages.as_slice()[child];
            return unsafe {
                nv_rs_uvm_maxwell_write(leaf.cpu, leaf.bytes, walk.small_pte_index, word)
            };
        }
        let Some(child) = self.alloc_page(0, slot, 1) else {
            return false;
        };
        let root = self.pages.as_slice()[0];
        let leaf = self.pages.as_slice()[child];
        let directory = mmu_v1::make_pde(None, Some((leaf.phys, false)));
        // Initialize the leaf before making it reachable from the GPU.
        if unsafe {
            nv_rs_uvm_maxwell_write(leaf.cpu, leaf.bytes, walk.small_pte_index, word)
                && nv_rs_uvm_maxwell_write(root.cpu, root.bytes, walk.pde_index, directory)
        } {
            return true;
        }
        self.pages.pop();
        self.free_table(leaf.cpu, leaf.phys, leaf.bytes);
        false
    }

    fn maxwell_read_pde(&self, va: u64) -> Option<u64> {
        if !self.active || self.maxwell_dma.is_null() {
            return None;
        }
        let walk = gm107::walk_va(va, 17).ok()?;
        let root = *self.pages.as_slice().first()?;
        if root.cpu.is_null() || (walk.pde_index as usize) >= root.bytes / 8 {
            return None;
        }
        Some(u64::from_le(unsafe {
            ptr::read_volatile(root.cpu.cast::<u64>().add(walk.pde_index as usize))
        }))
    }

    fn maxwell_has_big_page_pde(&self, va: u64) -> bool {
        self.maxwell_read_pde(va)
            .is_some_and(mmu_v1::pde_has_big_page_table)
    }

    fn map_page_4k_peer(
        &mut self,
        va: u64,
        peer_id: u8,
        phys: u64,
        prot: Protection,
        cached: bool,
        kind: u64,
    ) -> bool {
        if !self.maxwell_dma.is_null() {
            if self.maxwell_has_big_page_pde(va) {
                return false;
            }
            let Some(word) = mmu_v1::make_peer_pte_4k_checked(peer_id, phys, prot, cached, kind)
            else {
                return false;
            };
            return self.write_maxwell_4k(va, word);
        }
        self.write_pte_4k(
            va,
            mmu_v2::make_pte_peer_4k_kind(phys, peer_id, prot, cached, kind),
        )
    }

    #[allow(dead_code)]
    fn map_page_4k_peer_window(
        &mut self,
        va: u64,
        bus_addr: u64,
        prot: Protection,
        cached: bool,
        kind: u64,
    ) -> bool {
        if !self.maxwell_dma.is_null() {
            if self.maxwell_has_big_page_pde(va) {
                return false;
            }
            let Some(word) = mmu_v1::make_peer_window_pte_4k_checked(bus_addr, prot, cached, kind)
            else {
                return false;
            };
            return self.write_maxwell_4k(va, word);
        }
        if (bus_addr & (PAGE_4K - 1)) != 0 {
            return false;
        }
        self.write_pte_4k(
            va,
            mmu_v2::make_pte_4k_kind(bus_addr, false, prot, cached, kind),
        )
    }

    /// Reads the live 4 KiB PTE leaf for `va`, explicitly rejecting 64 KiB / 128 KiB
    /// Maxwell big-page tables and 2 MiB Volta huge-page leaves (`LESSONS.md:14`, `P3-AC3`).
    #[allow(dead_code)]
    fn read_pte_4k(&self, va: u64) -> Result<u64, mmu_v1::PteCasResult> {
        use mmu_v1::PteCasResult;
        if !self.active {
            return Err(PteCasResult::NotActive);
        }
        if (va & (PAGE_4K - 1)) != 0 {
            return Err(PteCasResult::Unmapped);
        }
        if !self.maxwell_dma.is_null() {
            let Ok(walk) = gm107::walk_va(va, 17) else {
                return Err(PteCasResult::Unmapped);
            };
            let Some(pde) = self.maxwell_read_pde(va) else {
                return Err(PteCasResult::Unmapped);
            };
            if mmu_v1::pde_has_big_page_table(pde) {
                return Err(PteCasResult::BigPageRejected);
            }
            if !mmu_v1::pde_has_small_page_table(pde) {
                return Err(PteCasResult::Unmapped);
            }
            let Some(child) = self.find_child(0, walk.pde_index as u16) else {
                return Err(PteCasResult::Unmapped);
            };
            let leaf = self.pages.as_slice()[child];
            if leaf.cpu.is_null() || (walk.small_pte_index as usize) >= leaf.bytes / 8 {
                return Err(PteCasResult::Unmapped);
            }
            let word = u64::from_le(unsafe {
                ptr::read_volatile(leaf.cpu.cast::<u64>().add(walk.small_pte_index as usize))
            });
            return Ok(word);
        }
        let (i3, i2, i1, i0, ip) = mmu_v2::va_indices_4k(va);
        let Some(p2) = self.find_child(0, i3) else {
            return Err(PteCasResult::Unmapped);
        };
        let Some(p1) = self.find_child(p2, i2) else {
            return Err(PteCasResult::Unmapped);
        };
        let Some(p0) = self.find_child(p1, i1) else {
            return Err(PteCasResult::Unmapped);
        };
        if let Some(pt) = self.find_child(p0, i0) {
            let leaf = self.pages.as_slice()[pt];
            if leaf.cpu.is_null() || usize::from(ip) >= leaf.bytes / 8 {
                return Err(PteCasResult::Unmapped);
            }
            let word = u64::from_le(unsafe {
                ptr::read_volatile(leaf.cpu.cast::<u64>().add(usize::from(ip)))
            });
            return Ok(word);
        }
        let p0_page = self.pages.as_slice()[p0];
        if !p0_page.cpu.is_null() && usize::from(i0) * 2 < p0_page.bytes / 8 {
            let low = u64::from_le(unsafe {
                ptr::read_volatile(p0_page.cpu.cast::<u64>().add(usize::from(i0) * 2))
            });
            if (low & mmu_v2::PTE_VALID_TRUE) != 0 {
                return Err(PteCasResult::BigPageRejected);
            }
        }
        Err(PteCasResult::Unmapped)
    }

    /// CAS-guarded 4 KiB leaf replace/restore (`P3-AC3`): writes `new_pte` strictly iff
    /// the live 4 KiB leaf equals `expected_pte` and no big/huge page occupies the slot.
    #[allow(dead_code)]
    fn cas_replace_pte_4k(
        &self,
        va: u64,
        expected_pte: u64,
        new_pte: u64,
    ) -> mmu_v1::PteCasResult {
        use mmu_v1::PteCasResult;
        let observed = match self.read_pte_4k(va) {
            Ok(word) => word,
            Err(err) => return err,
        };
        if observed != expected_pte {
            return PteCasResult::PteChanged { observed };
        }
        if !self.maxwell_dma.is_null() {
            let Ok(walk) = gm107::walk_va(va, 17) else {
                return PteCasResult::Unmapped;
            };
            let Some(child) = self.find_child(0, walk.pde_index as u16) else {
                return PteCasResult::Unmapped;
            };
            let leaf = self.pages.as_slice()[child];
            return if unsafe {
                nv_rs_uvm_maxwell_write(leaf.cpu, leaf.bytes, walk.small_pte_index, new_pte)
            } {
                PteCasResult::Restored
            } else {
                PteCasResult::WriteFailed
            };
        }
        let (i3, i2, i1, i0, ip) = mmu_v2::va_indices_4k(va);
        let Some(p2) = self.find_child(0, i3) else {
            return PteCasResult::Unmapped;
        };
        let Some(p1) = self.find_child(p2, i2) else {
            return PteCasResult::Unmapped;
        };
        let Some(p0) = self.find_child(p1, i1) else {
            return PteCasResult::Unmapped;
        };
        let Some(pt) = self.find_child(p0, i0) else {
            return PteCasResult::Unmapped;
        };
        let pt_cpu = self.pages.as_slice()[pt].cpu;
        unsafe { nv_rs_uvm_write64(pt_cpu, u32::from(ip) * 8, new_pte) };
        PteCasResult::Restored
    }

    fn map_page_4k_kind(
        &mut self,
        va: u64,
        phys: u64,
        is_video: bool,
        prot: Protection,
        cached: bool,
        kind: u64,
    ) -> bool {
        if !self.maxwell_dma.is_null() {
            if phys & (PAGE_4K - 1) != 0 || kind > 255 {
                return false;
            }
            let mut address = phys;
            let aperture = if is_video {
                if phys >> 37 != 0 {
                    return false;
                }
                mmu_v1::Aperture::Video
            } else {
                if !unsafe { nv_rs_uvm_maxwell_map_ram(self.maxwell_dma, phys, &mut address) } {
                    return false;
                }
                mmu_v1::Aperture::SystemCoherent
            };
            return self.write_maxwell_4k(
                va,
                mmu_v1::make_pte(aperture, address, prot, cached) | kind << 36,
            );
        }
        self.write_pte_4k(
            va,
            mmu_v2::make_pte_4k_kind(phys, is_video, prot, cached, kind),
        )
    }

    fn map_page_4k(
        &mut self,
        va: u64,
        phys: u64,
        is_video: bool,
        prot: Protection,
        cached: bool,
    ) -> bool {
        self.map_page_4k_kind(va, phys, is_video, prot, cached, mmu_v2::PTE_KIND_PITCH)
    }

    fn map_sked_reflected_4k(&mut self, va: u64) -> bool {
        if !self.maxwell_dma.is_null() {
            return self.write_maxwell_4k(va, mmu_v1::make_sked_reflected_pte());
        }
        self.write_pte_4k(va, mmu_v2::make_sked_reflected_pte())
    }

    fn unmap_page_4k(&self, va: u64) {
        if !self.active {
            return;
        }
        if !self.maxwell_dma.is_null() {
            if let Ok(walk) = gm107::walk_va(va, 17) {
                if let Some(child) = self.find_child(0, walk.pde_index as u16) {
                    let leaf = self.pages.as_slice()[child];
                    unsafe {
                        nv_rs_uvm_maxwell_write(leaf.cpu, leaf.bytes, walk.small_pte_index, 0);
                    }
                }
            }
            return;
        }
        let (i3, i2, i1, i0, ip) = mmu_v2::va_indices_4k(va);
        if let Some(p2) = self.find_child(0, i3) {
            if let Some(p1) = self.find_child(p2, i2) {
                if let Some(p0) = self.find_child(p1, i1) {
                    if let Some(pt) = self.find_child(p0, i0) {
                        let pt_cpu = self.pages.as_slice()[pt].cpu;
                        unsafe { nv_rs_uvm_write64(pt_cpu, u32::from(ip) * 8, 0) };
                    }
                }
            }
        }
    }

    fn unmap_range(&self, base: u64, length: u64) {
        if !self.active {
            return;
        }
        let slice = self.pages.as_slice();
        let mut cur = 0u64;
        while cur < length {
            let va = base + cur;
            if self.maxwell_dma.is_null() && (va & (PAGE_2M - 1)) == 0 && (length - cur) >= PAGE_2M
            {
                let (i3, i2, i1, i0, _) = mmu_v2::va_indices_4k(va);
                if let Some(p2) = self.find_child(0, i3) {
                    if let Some(p1) = self.find_child(p2, i2) {
                        if let Some(p0) = self.find_child(p1, i1) {
                            if let Some(pt) = self.find_child(p0, i0) {
                                let pt_cpu = slice[pt].cpu;
                                for ip in 0..512u32 {
                                    unsafe { nv_rs_uvm_write64(pt_cpu, ip * 8, 0) };
                                }
                            } else {
                                let slot_off = u32::from(i0) * 16;
                                let p0_cpu = slice[p0].cpu;
                                unsafe {
                                    nv_rs_uvm_write64(p0_cpu, slot_off, 0);
                                    nv_rs_uvm_write64(p0_cpu, slot_off + 8, 0);
                                }
                            }
                        }
                    }
                }
                cur += PAGE_2M;
            } else {
                self.unmap_page_4k(va);
                cur += PAGE_4K;
            }
        }
    }
}
