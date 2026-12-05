//! Owner of the packed firmware container loaded through the Linux firmware
//! loader. The container replaces the read-only data the original driver
//! carries: tools/extract_gv100_firmware.py copies the stored descriptor bytes
//! out of the user's own 580.178.04 driver. Loading proves only that the file
//! is present and well formed; the payloads remain packed and untrusted.
use core::{ffi::c_void, ptr::NonNull};
use nv_rs_core::gpu::firmware_pack::{self, GrNetlistContainer, Pack};

extern "C" {
    fn nv_rs_firmware_request(
        pci: *mut c_void,
        name: *const u8,
        data: *mut *const u8,
        size: *mut usize,
        handle: *mut *mut c_void,
    ) -> i32;
    fn nv_rs_firmware_release(handle: *mut c_void);
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    /// The Linux firmware loader's errno; -2 when the file is not installed.
    Request(i32),
    Format(firmware_pack::Error),
}

pub struct LoadedPack {
    handle: NonNull<c_void>,
    data: NonNull<u8>,
    size: usize,
}

impl LoadedPack {
    /// Load and validate the GV100 container for this PCI function.
    /// # Safety
    /// `pci` is the live adapter token of the calling owner and the caller is
    /// in sleepable process context without spinlocks held.
    pub unsafe fn request_gv100(pci: *mut c_void) -> Result<Self, Error> {
        Self::request(pci, &firmware_pack::GV100_GR_NETLIST)
    }

    /// Load and validate the GM107 container for this PCI function.
    ///
    /// The container carries the GR netlist catalog the 580.178.04 module
    /// holds in its own read-only data for GM107. Loading proves only that the
    /// file is present and well formed; the payload stays packed and
    /// unauthenticated.
    /// # Safety
    /// `pci` is the live adapter token of the calling owner and the caller is
    /// in sleepable process context without spinlocks held.
    pub unsafe fn request_gm107(pci: *mut c_void) -> Result<Self, Error> {
        Self::request(pci, &firmware_pack::GM107_GR_NETLIST)
    }

    /// Load and validate the container of a chip, if it has one.
    /// # Safety
    /// `pci` is the live adapter token of the calling owner and the caller is
    /// in sleepable process context without spinlocks held.
    pub unsafe fn request_container(
        pci: *mut c_void,
        container: &GrNetlistContainer,
    ) -> Result<Self, Error> {
        Self::request(pci, container)
    }

    /// # Safety
    /// `pci` is the live adapter token of the calling owner and the caller is
    /// in sleepable process context without spinlocks held.
    unsafe fn request(pci: *mut c_void, container: &GrNetlistContainer) -> Result<Self, Error> {
        let Some(file) = container.c_string() else {
            return Err(Error::Format(firmware_pack::Error::Magic));
        };
        let mut data = core::ptr::null();
        let mut size = 0;
        let mut handle = core::ptr::null_mut();
        let error = nv_rs_firmware_request(pci, file.as_ptr(), &mut data, &mut size, &mut handle);
        if error != 0 {
            return Err(Error::Request(error));
        }
        let (Some(handle), Some(data)) = (NonNull::new(handle), NonNull::new(data.cast_mut()))
        else {
            if !handle.is_null() {
                nv_rs_firmware_release(handle);
            }
            return Err(Error::Request(-5));
        };
        let loaded = Self { handle, data, size };
        // Validate once here; `pack` relies on it.
        Pack::parse(loaded.bytes()).map_err(Error::Format)?;
        Ok(loaded)
    }

    /// The container's bytes, unchanged. The loader keeps the buffer alive
    /// and unchanged until release.
    pub fn bytes(&self) -> &[u8] {
        unsafe { core::slice::from_raw_parts(self.data.as_ptr(), self.size) }
    }

    pub fn size(&self) -> usize {
        self.size
    }

    pub fn pack(&self) -> Result<Pack<'_>, Error> {
        Pack::parse(self.bytes()).map_err(Error::Format)
    }
}

impl Drop for LoadedPack {
    fn drop(&mut self) {
        unsafe { nv_rs_firmware_release(self.handle.as_ptr()) };
    }
}

/// The kernel validates the board image length and digest before returning it.
#[cfg(not(nv_rs_edu_guest))]
pub struct M10Board {
    handle: *mut c_void,
    data: *const u8,
    size: usize,
}
#[cfg(not(nv_rs_edu_guest))]
impl M10Board {
    pub unsafe fn request(pci: *mut c_void) -> Result<Self, i32> {
        extern "C" { fn nv_rs_m10_board_load(pci: *mut c_void, data: *mut *const u8, handle: *mut *mut c_void, size: *mut usize) -> i32; }
        let mut board = Self { size: 0, data: core::ptr::null(), handle: core::ptr::null_mut() };
        let rc = unsafe { nv_rs_m10_board_load(pci, &mut board.data, &mut board.handle, &mut board.size) };
        if rc != 0 { return Err(rc); }
        Ok(board)
    }
    pub fn bytes(&self) -> &[u8] {
        unsafe { core::slice::from_raw_parts(self.data, self.size) }
    }
}
#[cfg(not(nv_rs_edu_guest))]
impl Drop for M10Board {
    fn drop(&mut self) {
        if !self.handle.is_null() { unsafe { nv_rs_firmware_release(self.handle) } }
    }
}
