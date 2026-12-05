//! Cold GM107 BAR1 instance binding for the driver-owned USERD page tables.
use super::bar1_setup::{bind_word, BAR1_BLOCK, BIND_STATUS};
use crate::fifo::load::BAR1_USERD_BASE;
use crate::gpu::legacy_hal::{mmu_v1, MmioOp};
use crate::gpu::registers::RegisterIo;
use crate::rmapi::status;
use nv_rs_abi::NvStatus;

const FLUSH: u32 = 0x70000;
const PARTITION_CONFIG: u32 = 0x17e264;
const BAR2_BLOCK: u32 = 0x1714;
const MMU_CTRL: u32 = 0x100c80;

fn wait(io: &mut impl RegisterIo, reg: u32, ready: impl Fn(u32) -> bool) -> Result<(), NvStatus> {
    for _ in 0..10_000 {
        if ready(io.read32(reg)?) {
            return Ok(());
        }
    }
    Err(NvStatus(0x65))
}

/// Owned by one cold GM107 engine until its last channel is idle.
pub struct UserdBinding {
    block: u32,
    userd: u32,
    original_mmu: u32,
    original_partition: u32,
}

impl UserdBinding {
    /// Disable FIFO snooping before unbinding BAR1 or changing global geometry.
    /// May be retried after a partial release. Never clear another owner's binding.
    pub fn release(&self, io: &mut impl RegisterIo) -> Result<(), NvStatus> {
        let block = io.read32(BAR1_BLOCK)?;
        let userd = io.read32(BAR1_USERD_BASE)?;
        if (block != 0 && block != self.block) || (userd != 0 && userd != self.userd) {
            return Err(status::IN_USE);
        }
        if userd != 0 {
            crate::fifo::load::set_bar1_userd_base(io, 0, 0)?;
            if io.read32(BAR1_USERD_BASE)? != 0 {
                return Err(status::INVALID_STATE);
            }
        }
        if block != 0 {
            io.write32(BAR1_BLOCK, 0)?;
        }
        wait(io, BIND_STATUS, |v| v & 3 == 0)?;
        if io.read32(BAR1_BLOCK)? != 0 {
            return Err(status::INVALID_STATE);
        }
        let mmu = update_bits(io, MMU_CTRL, 1, self.original_mmu);
        let partition = update_bits(io, PARTITION_CONFIG, 2, self.original_partition);
        mmu?;
        partition
    }
}

/// Verify the translated backing before publishing the FIFO control address.
/// The caller retains all three page tables and the USERD slab until release.
pub fn acquire<I: RegisterIo>(
    io: &mut I,
    instance: u64,
    root: u64,
    va: u64,
    use_aperture: impl FnOnce(&mut I) -> Result<(), NvStatus>,
) -> Result<UserdBinding, NvStatus> {
    if va == 0 || va & 0xfff != 0 || va >> 40 != 0 {
        return Err(status::INVALID_ADDRESS);
    }
    if instance == 0 || root == 0 || (instance | root) & 0xfff != 0 || (instance | root) >> 40 != 0
    {
        return Err(status::INVALID_ADDRESS);
    }
    if io.read32(BAR1_BLOCK)? != 0
        || io.read32(BIND_STATUS)? & 3 != 0
        || io.read32(BAR1_USERD_BASE)? != 0
    {
        return Err(status::IN_USE);
    }
    // Page geometry is global on GM107. Only change it during cold activation,
    // before any other BAR instance can depend on the inherited settings.
    // Stock teardown clears bit 31 and preserves the address and mode bits.
    if io.read32(BAR2_BLOCK)? & (1 << 31) != 0 {
        return Err(status::IN_USE);
    }
    let binding = UserdBinding {
        block: bind_word(instance),
        userd: (1 << 28) | (va >> 12) as u32,
        original_mmu: io.read32(MMU_CTRL)? & 1,
        original_partition: io.read32(PARTITION_CONFIG)? & 2,
    };
    let result = (|| {
        update_bits(io, MMU_CTRL, 1, 0)?;
        update_bits(io, PARTITION_CONFIG, 2, 2)?;
        bind_and_probe(io, instance, root, use_aperture)?;
        crate::fifo::load::set_bar1_userd_base(io, 1, va)?;
        if io.read32(BAR1_USERD_BASE)? != binding.userd {
            return Err(status::INVALID_STATE);
        }
        Ok(())
    })();
    if let Err(error) = result {
        binding.release(io)?;
        return Err(error);
    }
    Ok(binding)
}

fn update_bits(io: &mut impl RegisterIo, reg: u32, mask: u32, bits: u32) -> Result<(), NvStatus> {
    let value = io.read32(reg)?;
    io.write32(reg, (value & !mask) | bits)?;
    if io.read32(reg)? & mask != bits {
        return Err(status::INVALID_STATE);
    }
    Ok(())
}

fn bind_and_probe<I: RegisterIo>(
    io: &mut I,
    instance: u64,
    root: u64,
    use_aperture: impl FnOnce(&mut I) -> Result<(), NvStatus>,
) -> Result<(), NvStatus> {
    for _ in 0..2 {
        io.write32(FLUSH, 1)?;
        wait(io, FLUSH, |v| v & 3 == 0)?;
    }
    let word = bind_word(instance);
    io.write32(BAR1_BLOCK, word)?;
    wait(io, BIND_STATUS, |v| v & 3 == 0)?;
    if io.read32(BAR1_BLOCK)? != word {
        return Err(status::INVALID_STATE);
    }
    invalidate(
        io,
        mmu_v1::TlbInvalidateParams {
            pdb_phys: root,
            pdb_is_sysmem: false,
            all_va: true,
            all_pdb: false,
            hubtlb_only: true,
            sys_membar: false,
            ack_type: 0,
        },
    )?;
    use_aperture(io)
}

/// Complete outstanding translations before releasing UVM's coherent pages.
pub fn invalidate_coherent_root(io: &mut impl RegisterIo, root: u64) -> Result<(), NvStatus> {
    invalidate(
        io,
        mmu_v1::TlbInvalidateParams {
            pdb_phys: root,
            pdb_is_sysmem: true,
            all_va: true,
            all_pdb: true,
            hubtlb_only: false,
            sys_membar: true,
            ack_type: 1,
        },
    )?;
    io.write32(FLUSH, 1)?;
    wait(io, FLUSH, |v| v & 3 == 0)
}

fn invalidate(
    io: &mut impl RegisterIo,
    params: mmu_v1::TlbInvalidateParams,
) -> Result<(), NvStatus> {
    wait(io, MMU_CTRL, |v| v & 0xff0000 != 0)?;
    for op in mmu_v1::encode_tlb_invalidate_mmio(params) {
        match op {
            MmioOp::Write32 { reg, val } => io.write32(reg, val)?,
            MmioOp::Poll32 { reg, mask, expect } => wait(io, reg, |v| v & mask == expect)?,
            MmioOp::Read32 { reg } => {
                io.read32(reg)?;
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use std::vec::Vec;
    struct Bus {
        block: u32,
        bar2: u32,
        userd: u32,
        ack: bool,
        mmu_bit: u32,
        partition: u32,
        writes: Vec<(u32, u32)>,
    }
    impl RegisterIo for Bus {
        fn read32(&mut self, reg: u32) -> Result<u32, NvStatus> {
            Ok(match reg {
                BAR1_BLOCK => self.block,
                BAR2_BLOCK => self.bar2,
                BAR1_USERD_BASE => self.userd,
                PARTITION_CONFIG => self.partition,
                MMU_CTRL => {
                    self.mmu_bit | {
                        if self.ack {
                            0x208000
                        } else {
                            0x200000
                        }
                    }
                }
                _ => 0,
            })
        }
        fn write32(&mut self, reg: u32, val: u32) -> Result<(), NvStatus> {
            self.writes.push((reg, val));
            if reg == BAR1_USERD_BASE {
                self.userd = val;
            }
            if reg == MMU_CTRL {
                self.mmu_bit = val & 1;
            }
            if reg == PARTITION_CONFIG {
                self.partition = val;
            }
            if reg == BAR1_BLOCK {
                self.block = val;
            }
            Ok(())
        }
    }
    fn with_cold_binding(
        io: &mut Bus,
        instance: u64,
        root: u64,
        probe: impl FnOnce(&mut Bus) -> Result<(), NvStatus>,
    ) -> Result<(), NvStatus> {
        let binding = acquire(io, instance, root, 0xfee0000, probe)?;
        assert_eq!(io.userd, 0x1000fee0);
        assert_eq!(io.block, bind_word(instance));
        binding.release(io)
    }
    #[test]
    fn original_sequence_and_unwind() {
        let mut bus = Bus {
            block: 0,
            bar2: 0x401fffe1,
            userd: 0,
            ack: true,
            mmu_bit: 1,
            partition: 0x3f800ff3,
            writes: Vec::new(),
        };
        assert_eq!(
            with_cold_binding(&mut bus, 0x1fffe0000, 0x1ff6a0000, |_| Ok(())),
            Ok(())
        );
        assert_eq!(
            bus.writes,
            [
                (MMU_CTRL, 0x208000),
                (PARTITION_CONFIG, 0x3f800ff3),
                (FLUSH, 1),
                (FLUSH, 1),
                (BAR1_BLOCK, 0x801fffe0),
                (0x100cb8, 0x1ff6a00),
                (0x100cbc, 0x80000005),
                (BAR1_USERD_BASE, 0x1000fee0),
                (BAR1_USERD_BASE, 0),
                (BAR1_BLOCK, 0),
                (MMU_CTRL, 0x208001),
                (PARTITION_CONFIG, 0x3f800ff3)
            ]
        );
        bus.ack = false;
        assert_eq!(
            with_cold_binding(&mut bus, 4096, 8192, |_| panic!()),
            Err(NvStatus(0x65))
        );
        assert_eq!((bus.block, bus.mmu_bit, bus.partition), (0, 1, 0x3f800ff3));
        bus.ack = true;
        assert_eq!(
            with_cold_binding(&mut bus, 4096, 8192, |_| Err(status::INVALID_STATE)),
            Err(status::INVALID_STATE)
        );
        assert_eq!((bus.block, bus.mmu_bit, bus.partition), (0, 1, 0x3f800ff3));
        bus.partition &= !2;
        let inherited = bus.partition;
        assert_eq!(
            with_cold_binding(&mut bus, 4096, 8192, |bus| {
                assert_eq!((bus.mmu_bit, bus.partition), (0, inherited | 2));
                Err(status::INVALID_DATA)
            }),
            Err(status::INVALID_DATA)
        );
        assert_eq!((bus.block, bus.mmu_bit, bus.partition), (0, 1, inherited));
        bus.writes.clear();
        bus.block = 0x80000001;
        assert_eq!(
            with_cold_binding(&mut bus, 4096, 8192, |_| panic!()),
            Err(status::IN_USE)
        );
        assert!(bus.writes.is_empty());
        bus.block = 0;
        bus.bar2 |= 1 << 31;
        assert_eq!(
            with_cold_binding(&mut bus, 4096, 8192, |_| panic!()),
            Err(status::IN_USE)
        );
        assert!(bus.writes.is_empty());
    }
}
