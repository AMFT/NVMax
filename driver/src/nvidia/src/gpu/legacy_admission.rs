//! What the legacy runtime's boot entry point decides before it activates the
//! runtime, and what the activation publishes once the engine is live.
//!
//! Evidence class: **[A]** — this driver's own analysis and implementation.
//!
//! ## Why these decisions live here
//!
//! The kernel crate (`src/nvidia/kernel`) is built by `rustc` against the
//! kernel headers and is **not** part of the cargo workspace, so a decision
//! that lived only there could not be tested on the host at all. These
//! decisions therefore live in the core crate, and the two production entry
//! points call them:
//!
//! * `boot_maxwell_pascal_pre_gsp` (`src/nvidia/kernel/adapter_start.rs`)
//!   calls [`legacy_level_reaches`] for the bring-up ladder and
//!   [`legacy_runtime_admission`] for the gate in front of the activation;
//! * `activate_legacy_runtime` (`src/nvidia/kernel/rmapi_node.rs`) calls
//!   [`legacy_video_is_publishable`] before it publishes the video region.
//!
//! A test in this module therefore exercises the same code the production
//! path runs, not a stand-in for it.
//!
//! ## The gate
//!
//! The gate is closed by default and it is closed **before** anything is
//! published: no engine is activated, no video region is published and no
//! stage-3 note is emitted. It answers three questions, in the order the
//! boot entry point asks them:
//!
//! * the main graphics context size must be known. The size is discovered
//!   from the FECS, and an invented size would mis-size the reservation the
//!   runtime makes for it.
//! * the part must show the measured capacity of the common partition. The
//!   runtime reserves its memory out of that partition, so the capacity is a
//!   precondition of the reservation rather than a detail of it.
//! * the part must be one the lifecycle is qualified for. Only the GM107 is:
//!   every other Maxwell and Pascal part has a different bring-up, and the
//!   idle legacy teardown refuses an engine whose architecture it does not
//!   know.

use crate::gpu::legacy_activation::ActivationOutcome;
use crate::gpu::legacy_hal::chip::ChipId;

/// The errno the legacy path reports for a part or a state it is not
/// qualified for.
///
/// `EOPNOTSUPP` is not a Rust constant, so it is spelled out here the way
/// this driver spells its other errnos.
pub const LEGACY_UNQUALIFIED_ERRNO: i32 = -95;

/// The errno the legacy path reports when the device it names is not there.
///
/// `ENODEV` is not a Rust constant either.
pub const LEGACY_NO_DEVICE_ERRNO: i32 = -19;

/// The capacity, in MiB, that the common partition must show before the
/// legacy runtime may reserve its memory.
pub const LEGACY_REQUIRED_CAPACITY_MIB: u32 = 8192;

/// The bring-up level at which the legacy path identifies the chip and
/// enters its first stage.
pub const LEGACY_CHIP_LEVEL: u32 = 1;

/// The bring-up level at which the legacy path may run its ACR step.
pub const LEGACY_ACR_LEVEL: u32 = 2;

/// The bring-up level at which the legacy path discovers the golden context
/// size and may activate the runtime.
///
/// The runtime is only activated from this level on, because the context size
/// it needs is discovered at it.
pub const LEGACY_RUNTIME_LEVEL: u32 = 3;

/// Whether the bring-up level reaches a step of the legacy ladder.
///
/// The ladder is staged: a level that does not reach the step the path is
/// about to run stops the path there, so that a step is never run with the
/// inputs a lower level has not established.
pub const fn legacy_level_reaches(level: u32, minimum: u32) -> bool {
    level >= minimum
}

/// Whether the legacy runtime lifecycle is qualified for this part.
///
/// Only the GM107 is qualified. Every other Maxwell and Pascal part has a
/// different bring-up sequence and a different teardown, and the idle legacy
/// teardown refuses an engine whose architecture it does not know. Such a
/// part is refused at admission, before the activation, so that no engine is
/// left behind that no qualified teardown could remove.
pub const fn legacy_part_is_qualified(chip: ChipId) -> bool {
    matches!(chip, ChipId::Gm107)
}

/// The first gate the legacy boot entry point applies: the main graphics
/// context size must be known.
///
/// The size is discovered from the FECS, and an invented size would mis-size
/// the reservation the runtime makes for the main graphics context. The
/// check is separate from the rest of the gate because it is asked **before**
/// the capacity is measured: a part with no discovered size must not reach
/// the capacity read at all.
pub fn legacy_context_size_admission(main_ctx_size: u64) -> Result<(), i32> {
    if main_ctx_size == 0 {
        return Err(LEGACY_UNQUALIFIED_ERRNO);
    }
    Ok(())
}

/// The second gate the legacy boot entry point applies: the measured capacity
/// of the common partition, and the part itself.
///
/// It is asked after the capacity has been measured, so the capacity it is
/// given is the measured one. The order of its two checks is the order the
/// boot entry point asks them in, so that the errno a part is refused with
/// does not change when the checks are moved into this function.
pub fn legacy_runtime_admission(chip: ChipId, capacity_mib: u32) -> Result<(), i32> {
    // The measured capacity of the common partition is a precondition of the
    // reservation, not a detail of it.
    if capacity_mib != LEGACY_REQUIRED_CAPACITY_MIB {
        return Err(LEGACY_NO_DEVICE_ERRNO);
    }
    if !legacy_part_is_qualified(chip) {
        return Err(LEGACY_UNQUALIFIED_ERRNO);
    }
    Ok(())
}
/// Whether the video region may be published for a legacy activation.
///
/// The region is published only for an activation that was **verified**: the
/// engine pool confirms that the engine it activated is discoverable through
/// the pool's own lookup before it reports `Activated`, and that lookup is
/// how the rest of the driver finds a live engine. `Activated` is therefore
/// a postcondition of the activation and not a request for one.
pub const fn legacy_video_is_publishable(outcome: ActivationOutcome) -> bool {
    matches!(outcome, ActivationOutcome::Activated)
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use crate::gpu::legacy_hal::chip::ChipId;

    /// Every Maxwell and Pascal part the driver knows, so that the qualified
    /// set is checked against the whole list and not against one part.
    const ALL_PARTS: [ChipId; 11] = [
        ChipId::Gm107,
        ChipId::Gm108,
        ChipId::Gm200,
        ChipId::Gm204,
        ChipId::Gm206,
        ChipId::Gp100,
        ChipId::Gp102,
        ChipId::Gp104,
        ChipId::Gp106,
        ChipId::Gp107,
        ChipId::Gp108,
    ];

    #[test]
    fn the_gm107_is_the_only_qualified_part() {
        for part in ALL_PARTS {
            let qualified = legacy_part_is_qualified(part);
            assert_eq!(qualified, part == ChipId::Gm107, "{part:?}");
        }
    }

    #[test]
    fn the_measured_m10_is_admitted() {
        assert_eq!(
            legacy_context_size_admission(0x18_0000),
            Ok(()),
            "the discovered size"
        );
        assert_eq!(
            legacy_runtime_admission(ChipId::Gm107, LEGACY_REQUIRED_CAPACITY_MIB),
            Ok(())
        );
    }

    #[test]
    fn a_missing_context_size_is_refused_before_the_capacity_is_measured() {
        // The size is discovered from the FECS. Without it the reservation
        // would be made with an invented size, so the part is refused. This
        // gate is asked on its own, before the capacity is read, so that a
        // part with no discovered size never reaches the capacity read.
        assert_eq!(
            legacy_context_size_admission(0),
            Err(LEGACY_UNQUALIFIED_ERRNO)
        );
    }

    #[test]
    fn a_capacity_that_is_not_the_measured_one_is_refused() {
        for capacity in [0u32, 4096, 8191, 8193, 16384] {
            assert_eq!(
                legacy_runtime_admission(ChipId::Gm107, capacity),
                Err(LEGACY_NO_DEVICE_ERRNO),
                "capacity {capacity}"
            );
        }
    }

    #[test]
    fn an_unqualified_part_is_refused() {
        for part in ALL_PARTS {
            if part == ChipId::Gm107 {
                continue;
            }
            assert_eq!(
                legacy_runtime_admission(part, LEGACY_REQUIRED_CAPACITY_MIB),
                Err(LEGACY_UNQUALIFIED_ERRNO),
                "{part:?}"
            );
        }
    }

    #[test]
    fn the_refusal_order_is_the_order_the_boot_entry_point_asks_in() {
        // A part that fails more than one check is refused with the errno of
        // the first check that fails. The errno a part is refused with must
        // not change because the checks moved into this function.
        assert_eq!(
            legacy_context_size_admission(0),
            Err(LEGACY_UNQUALIFIED_ERRNO)
        );
        assert_eq!(
            legacy_runtime_admission(ChipId::Gm107, 0),
            Err(LEGACY_NO_DEVICE_ERRNO)
        );
        assert_eq!(
            legacy_runtime_admission(ChipId::Gp100, 0),
            Err(LEGACY_NO_DEVICE_ERRNO)
        );
    }

    #[test]
    fn the_ladder_is_staged() {
        // The chip is identified at level 1, the ACR step runs at level 2 and
        // the runtime is only activated from level 3 on, because the context
        // size it needs is discovered at that level.
        assert!(legacy_level_reaches(1, LEGACY_CHIP_LEVEL));
        assert!(!legacy_level_reaches(0, LEGACY_CHIP_LEVEL));
        assert!(legacy_level_reaches(2, LEGACY_ACR_LEVEL));
        assert!(!legacy_level_reaches(1, LEGACY_ACR_LEVEL));
        assert!(legacy_level_reaches(3, LEGACY_RUNTIME_LEVEL));
        assert!(!legacy_level_reaches(2, LEGACY_RUNTIME_LEVEL));
    }

    #[test]
    fn only_a_verified_activation_publishes_the_video_region() {
        assert!(legacy_video_is_publishable(ActivationOutcome::Activated));
        assert!(!legacy_video_is_publishable(
            ActivationOutcome::AlreadyActive
        ));
        assert!(!legacy_video_is_publishable(ActivationOutcome::NoSlot));
        assert!(!legacy_video_is_publishable(ActivationOutcome::NoMemory));
        assert!(!legacy_video_is_publishable(ActivationOutcome::NotLive));
    }
}
