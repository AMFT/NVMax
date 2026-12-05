//! Independently constructed selected GpuArch metadata/factors, original006506,
//! 005738/005685/005882/003322/031300. Parent/cache ownership is represented by
//! the Rust registry; numeric metadata is never a native C++ callable object.
use crate::gpu::pf_construct::ChipArchitecture;
use core::num::NonZeroU64;
use nv_rs_abi::NvStatus;
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Key {
    pub architecture: u32,
    pub implementation: u32,
    pub hidrev: u32,
    pub tegra_type: u32,
}
pub struct Architecture {
    base: NonZeroU64,
    key: Key,
    bytes: [u8; 0x98],
}
/// Validated scalar constructor inputs. Emit the complete original image into
/// its final storage without moving a bulk Architecture value or its padding.
pub struct ImageInitializer {
    base: NonZeroU64,
    key: Key,
    chip_hal_index: u32,
    index_routines: [u64; 4],
}
impl ImageInitializer {
    pub fn write(self, mut store: impl FnMut(usize, [u8; 8])) {
        let base = self.base.get();
        for (index, word) in [
            0x05ec6ee0,
            0x05ec6ef8,
            base + 8,
            0,
            0,
            0,
            0,
            0x05ec6f10,
            base + 0x38,
            u64::from(self.chip_hal_index),
            base + 8,
            base + 0x38,
            base,
            self.index_routines[0],
            self.index_routines[1],
            self.index_routines[2],
            self.index_routines[3],
            u64::from(self.key.architecture) | (u64::from(self.key.implementation) << 32),
            u64::from(self.key.hidrev) | (u64::from(self.key.tegra_type) << 32),
        ]
        .into_iter()
        .enumerate()
        {
            store(index * 8, word.to_le_bytes());
        }
    }
}
impl Architecture {
    /// The chip's own selected image. The chip HAL index and the four index
    /// routines come from the original's GpuArch root construction for that
    /// chip, so a chip without a recovered construction is refused.
    pub fn prepare_image(base: NonZeroU64, key: Key) -> Result<ImageInitializer, NvStatus> {
        let chip = ChipArchitecture::find(key.architecture, key.implementation)
            .ok_or(NvStatus::NOT_SUPPORTED)?;
        base.get().checked_add(0x98).ok_or(NvStatus(0x40))?;
        Ok(ImageInitializer {
            base,
            key,
            chip_hal_index: chip.chip_hal_index,
            index_routines: chip.index_routines,
        })
    }
    pub fn construct(base: NonZeroU64, key: Key) -> Result<Self, NvStatus> {
        let initializer = Self::prepare_image(base, key)?;
        let mut result = Self {
            base,
            key,
            bytes: [0; 0x98],
        };
        initializer.write(|offset, bytes| {
            result.bytes[offset..offset + 8].copy_from_slice(&bytes);
        });
        Ok(result)
    }
    /// Exact four selected005882 callbacks. These execute original constant
    /// bodies031306/031301/031308/031310; unknown methods remain unavailable.
    pub fn method_value(&self, offset: u16) -> Result<u64, NvStatus> {
        Self::selected_method_value(offset)
    }
    /// Same immutable callbacks for a validated selected in-place image owner.
    pub fn selected_method_value(offset: u16) -> Result<u64, NvStatus> {
        match offset {
            0x68 => Ok(0x2f),
            0x70 | 0x78 | 0x80 => Ok(0),
            _ => Err(NvStatus::NOT_SUPPORTED),
        }
    }
    pub fn key(&self) -> Key {
        self.key
    }
    pub fn logical_base(&self) -> NonZeroU64 {
        self.base
    }
    pub fn image(&self) -> &[u8; 0x98] {
        &self.bytes
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    include!("gpu_arch_original.rs");
    #[test]
    fn selected_architecture_matches_complete_original_root_constructor() {
        let key = Key {
            architecture: 0x14,
            implementation: 0,
            hidrev: 0,
            tegra_type: 0,
        };
        let arch = Architecture::construct(NonZeroU64::new(0x24030000).unwrap(), key).unwrap();
        assert_eq!(arch.image(), &ORIGINAL_ARCHITECTURE);
        // Final-storage emitter overwrites every word, including original gaps.
        let mut in_place = [0xa5; 0x98];
        let mut visited = [false; 19];
        Architecture::prepare_image(NonZeroU64::new(0x24030000).unwrap(), key)
            .unwrap()
            .write(|offset, word| {
                assert_eq!(offset % 8, 0);
                assert!(!visited[offset / 8]);
                visited[offset / 8] = true;
                in_place[offset..offset + 8].copy_from_slice(&word);
            });
        assert!(visited.into_iter().all(|written| written));
        assert_eq!(&in_place, &ORIGINAL_ARCHITECTURE);
        assert_eq!(arch.key(), key);
        for (offset, value) in [(0x68, 0x2f), (0x70, 0), (0x78, 0), (0x80, 0)] {
            assert_eq!(arch.method_value(offset), Ok(value));
        }
        assert_eq!(arch.method_value(0x90), Err(NvStatus::NOT_SUPPORTED));
    }
    #[test]
    fn unknown_architecture_and_overflow_are_unavailable() {
        let key = Key {
            architecture: 0x14,
            implementation: 0,
            hidrev: 0,
            tegra_type: 0,
        };
        assert!(matches!(
            Architecture::construct(NonZeroU64::new(u64::MAX - 8).unwrap(), key),
            Err(NvStatus(0x40))
        ));
        assert!(matches!(
            Architecture::construct(
                NonZeroU64::new(1).unwrap(),
                Key {
                    architecture: 0x16,
                    ..key
                }
            ),
            Err(NvStatus::NOT_SUPPORTED)
        ));
    }
}
