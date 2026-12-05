//! The legacy runtime's first-open, park and teardown lifecycle, and the
//! balance of the RM API lock around it.
//!
//! Evidence class: **[A]** — this driver's own analysis and implementation.
//! The behaviour it reproduces is this driver's legacy (Maxwell/Pascal
//! pre-GSP) runtime, and the defect it repairs is a **source-level mismatch**
//! recorded against this driver's own tree: the legacy path activated the
//! engine and returned, while the runtime thread's first-open handler treats a
//! return that did not reach the parked state as an error. Nothing here is a
//! claim about the closed 580.178.04 driver.
//!
//! ## The defect
//!
//! The legacy path called `activate_legacy_runtime` and returned `Ok(())`.
//! It never parked, so the runtime never reached the parked state, and the
//! first-open handler that waits for that state reported an error instead of
//! an activated runtime. It also never deactivated the engine, and it never
//! took the global RM API lock that the activation is documented to run
//! under.
//!
//! ## The lock balance
//!
//! The RM API lock is a single global mutex. The rule the runtime follows is:
//!
//! * the opener thread **holds** it across the activation and the teardown;
//! * the **parked** runtime does **not** hold it, so that other GPUs can
//!   initialize and run while this one is idle;
//! * the teardown runs with it held again.
//!
//! That is two acquisitions and two releases, in this order:
//!
//! ```text
//! acquire -> activate -> release -> (wakes) -> acquire -> deactivate -> release
//! ```
//!
//! The release happens **before** the runtime is announced ready, so the
//! thread waiting for the first open resumes with the lock free. A wake that
//! is not a stop does not touch the lock again. The lock is taken back only
//! when the runtime is asked to stop.
//!
//! The mutex is not recursive and a `mutex_unlock` of a mutex this thread does
//! not hold is undefined, so the balance is not a convention here: it is
//! checked. `RecordingLock` refuses a release that does not hold the lock and
//! refuses an acquisition that already holds it, and the tests below drive
//! the whole lifecycle through it.

/// Why an operation on the RM API lock was refused.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LockError {
    /// The lock was released while this owner did not hold it.
    ///
    /// The kernel mutex is not recursive and unlocking a mutex this thread
    /// does not hold is undefined behaviour, so this is refused rather than
    /// performed.
    NotHeld,
    /// The lock was acquired while this owner already held it.
    ///
    /// The kernel mutex does not recurse, so a second acquisition would
    /// deadlock. It is refused rather than attempted.
    AlreadyHeld,
}

/// The global RM API lock.
pub trait ApiLock {
    /// Take the lock.
    fn acquire(&mut self) -> Result<(), LockError>;
    /// Give the lock back.
    fn release(&mut self) -> Result<(), LockError>;
}

/// What woke the parked runtime.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParkEvent {
    /// The runtime is stopping: the teardown follows.
    Stop,
    /// A graphics reset was requested.
    GraphicsReset,
    /// An HSHUB update was requested.
    HshubUpdate,
    /// Nothing was requested; the wait timed out.
    Tick,
}

/// A failure of the runtime itself, as a negative errno.
///
/// The driver reports its failures with the negative errno convention, so the
/// runtime carries the errno its caller should see rather than a private code.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RuntimeError(pub i32);

/// The phase of the lifecycle a failure belongs to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    /// The engine could not be activated.
    Activation,
    /// The wait for the next event failed.
    Wait,
    /// The handling of a wake failed.
    Handle,
    /// The engine could not be deactivated.
    Deactivation,
}

/// Why the lifecycle stopped.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LifecycleError {
    /// The RM API lock refused an operation.
    Lock(LockError),
    /// The runtime failed in the named phase.
    Runtime { phase: Phase, error: RuntimeError },
}

impl LifecycleError {
    fn runtime(phase: Phase, error: RuntimeError) -> Self {
        LifecycleError::Runtime { phase, error }
    }

    /// The errno the caller should report for this failure.
    pub fn errno(&self) -> i32 {
        match self {
            LifecycleError::Lock(_) => -5,
            LifecycleError::Runtime { error, .. } => error.0,
        }
    }
}

/// The runtime the lifecycle drives.
///
/// Every method states whether the RM API lock is held while it runs, because
/// that is the property the balance depends on.
pub trait LegacyRuntime {
    /// Activate the engine.
    ///
    /// Runs with the RM API lock **held**.
    fn activate(&mut self) -> Result<(), RuntimeError>;

    /// Wait for the next event.
    ///
    /// Runs with the RM API lock **not** held. The first wait is also where
    /// the runtime announces itself ready, which must happen after the lock
    /// has been handed over.
    fn wait(&mut self) -> Result<ParkEvent, RuntimeError>;

    /// Handle a wake that is not a stop.
    ///
    /// Runs with the RM API lock **not** held: a wake does not touch the lock.
    fn handle(&mut self, event: ParkEvent) -> Result<(), RuntimeError>;

    /// Deactivate the engine.
    ///
    /// Runs with the RM API lock **held**.
    fn deactivate(&mut self) -> Result<(), RuntimeError>;
}

/// Run the legacy runtime's whole lifecycle: activate, park, tear down.
///
/// The lock is taken here and not by the caller, so that the balance is the
/// only way this function can be written.
///
/// A failure to activate returns without parking: the runtime never announced
/// itself ready and never reached the parked state, which is what the
/// first-open handler needs to see. A failure **after** the activation still
/// tears the engine down, so that an activation is never left without its
/// teardown.
pub fn run<L, R>(lock: &mut L, runtime: &mut R) -> Result<(), LifecycleError>
where
    L: ApiLock,
    R: LegacyRuntime,
{
    lock.acquire().map_err(LifecycleError::Lock)?;
    if let Err(error) = runtime.activate() {
        // The engine never became live. It never parks and never reports
        // itself ready, so the lock goes straight back to its owner.
        let _ = lock.release();
        return Err(LifecycleError::runtime(Phase::Activation, error));
    }
    // Hand the lock over. The parked runtime must not hold the global RM API
    // lock, so that other GPUs can initialize and run while this one is idle.
    // The runtime is announced ready only after this release.
    lock.release().map_err(LifecycleError::Lock)?;
    let parked = park(runtime);
    // Take the lock back for the teardown, whether the park ended normally
    // or not, and give it up again afterwards.
    lock.acquire().map_err(LifecycleError::Lock)?;
    let teardown = runtime
        .deactivate()
        .map_err(|error| LifecycleError::runtime(Phase::Deactivation, error));
    lock.release().map_err(LifecycleError::Lock)?;
    match parked {
        Err(error) => Err(error),
        Ok(()) => teardown,
    }
}

/// The parked part of the lifecycle: wait, and handle every wake that is not a
/// stop.
fn park<R: LegacyRuntime>(runtime: &mut R) -> Result<(), LifecycleError> {
    loop {
        let event = runtime
            .wait()
            .map_err(|error| LifecycleError::runtime(Phase::Wait, error))?;
        match event {
            ParkEvent::Stop => return Ok(()),
            other => runtime
                .handle(other)
                .map_err(|error| LifecycleError::runtime(Phase::Handle, error))?,
        }
    }
}

#[cfg(test)]
mod tests {
    extern crate std;
    use super::*;
    use crate::gpu::legacy_activation::{
        choose_slot, vram_plan, ActivationOutcome, LegacyTeardownStep, SlotChoice,
        VideoPublication, VramPlan, LEGACY_IDLE_TEARDOWN,
    };
    use crate::gpu::legacy_admission;
    use crate::gpu::legacy_hal::chip::ChipId;
    use std::cell::Cell;
    use std::rc::Rc;
    use std::vec;
    use std::vec::Vec;

    /// The published state of the lock, so that the runtime fixture can see
    /// whether the lock was held when it was called.
    #[derive(Clone)]
    struct Published(Rc<Cell<bool>>);

    /// A lock that records what was done to it and refuses the two operations
    /// the kernel mutex does not allow: a release without the lock, and a
    /// second acquisition while the lock is already held.
    struct RecordingLock {
        published: Published,
        held: bool,
        acquires: usize,
        releases: usize,
        /// The order of the operations, for the sequence assertions.
        log: Vec<&'static str>,
    }

    impl RecordingLock {
        fn new() -> Self {
            RecordingLock {
                published: Published(Rc::new(Cell::new(false))),
                held: false,
                acquires: 0,
                releases: 0,
                log: Vec::new(),
            }
        }

        fn is_held(&self) -> bool {
            self.held
        }
    }

    impl ApiLock for RecordingLock {
        fn acquire(&mut self) -> Result<(), LockError> {
            if self.held {
                return Err(LockError::AlreadyHeld);
            }
            self.held = true;
            self.acquires += 1;
            self.log.push("acquire");
            self.published.0.set(true);
            Ok(())
        }

        fn release(&mut self) -> Result<(), LockError> {
            if !self.held {
                return Err(LockError::NotHeld);
            }
            self.held = false;
            self.releases += 1;
            self.log.push("release");
            self.published.0.set(false);
            Ok(())
        }
    }

    /// A runtime that records the order of its calls, the lock state at each
    /// of them, and answers with a scripted sequence of wakes.
    struct ScriptedRuntime {
        published: Published,
        events: Vec<ParkEvent>,
        next: usize,
        activation_error: Option<RuntimeError>,
        wait_error: Option<RuntimeError>,
        /// The recorded order of the runtime's own calls.
        log: Vec<&'static str>,
        /// Whether the lock was held when each call was made.
        lock_held_at: Vec<(&'static str, bool)>,
    }

    impl ScriptedRuntime {
        fn new(published: Published, events: Vec<ParkEvent>) -> Self {
            ScriptedRuntime {
                published,
                events,
                next: 0,
                activation_error: None,
                wait_error: None,
                log: Vec::new(),
                lock_held_at: Vec::new(),
            }
        }

        fn failing_activation(published: Published, error: i32) -> Self {
            let mut runtime = ScriptedRuntime::new(published, Vec::new());
            runtime.activation_error = Some(RuntimeError(error));
            runtime
        }

        fn failing_wait(published: Published, error: i32) -> Self {
            let mut runtime = ScriptedRuntime::new(published, Vec::new());
            runtime.wait_error = Some(RuntimeError(error));
            runtime
        }

        fn record(&mut self, name: &'static str) {
            self.log.push(name);
            self.lock_held_at.push((name, self.published.0.get()));
        }

        fn held_at(&self, name: &str) -> Option<bool> {
            self.lock_held_at
                .iter()
                .find(|(recorded, _)| *recorded == name)
                .map(|(_, held)| *held)
        }
    }

    impl LegacyRuntime for ScriptedRuntime {
        fn activate(&mut self) -> Result<(), RuntimeError> {
            self.record("activate");
            match self.activation_error {
                Some(error) => Err(error),
                None => Ok(()),
            }
        }

        fn wait(&mut self) -> Result<ParkEvent, RuntimeError> {
            if let Some(error) = self.wait_error {
                // The wait failed before the runtime could park, so it never
                // announces itself ready.
                return Err(error);
            }
            if self.next == 0 {
                // The first wait is where the runtime announces itself ready.
                self.record("ready");
            }
            let event = self
                .events
                .get(self.next)
                .copied()
                .unwrap_or(ParkEvent::Stop);
            self.next += 1;
            Ok(event)
        }

        fn handle(&mut self, event: ParkEvent) -> Result<(), RuntimeError> {
            self.log.push(match event {
                ParkEvent::GraphicsReset => "handle-reset",
                ParkEvent::HshubUpdate => "handle-hshub",
                ParkEvent::Tick => "handle-tick",
                ParkEvent::Stop => "handle-stop",
            });
            Ok(())
        }

        fn deactivate(&mut self) -> Result<(), RuntimeError> {
            self.record("deactivate");
            Ok(())
        }
    }

    #[test]
    fn the_activation_runs_with_the_api_lock_held() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::new(published, vec![ParkEvent::Stop]);
        let result = run(&mut lock, &mut runtime);
        assert!(result.is_ok());
        assert_eq!(runtime.held_at("activate"), Some(true));
    }

    #[test]
    fn the_lock_is_handed_over_before_the_runtime_is_announced_ready() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::new(published, vec![ParkEvent::Stop]);
        let result = run(&mut lock, &mut runtime);
        assert!(result.is_ok());
        // The lock was already given up when the runtime announced itself.
        assert_eq!(runtime.held_at("ready"), Some(false));
    }

    #[test]
    fn the_wakes_between_the_handover_and_the_stop_do_not_touch_the_lock() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::new(
            published,
            vec![
                ParkEvent::Tick,
                ParkEvent::GraphicsReset,
                ParkEvent::Tick,
                ParkEvent::HshubUpdate,
                ParkEvent::Stop,
            ],
        );
        let result = run(&mut lock, &mut runtime);
        assert!(result.is_ok());
        // Two acquisitions and two releases: the handover and the take-back.
        assert_eq!(lock.acquires, 2);
        assert_eq!(lock.releases, 2);
        assert_eq!(lock.log, vec!["acquire", "release", "acquire", "release"]);
        // The activation came first, then the ready announcement, then every
        // wake was handled.
        assert_eq!(
            runtime.log,
            vec![
                "activate",
                "ready",
                "handle-tick",
                "handle-reset",
                "handle-tick",
                "handle-hshub",
                "deactivate"
            ]
        );
        // The activation ran with the lock and the wakes ran without it.
        assert_eq!(runtime.held_at("activate"), Some(true));
        assert_eq!(runtime.held_at("ready"), Some(false));
    }

    #[test]
    fn the_teardown_runs_once_with_the_api_lock_held() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::new(published, vec![ParkEvent::Stop]);
        let result = run(&mut lock, &mut runtime);
        assert!(result.is_ok());
        assert_eq!(
            runtime
                .log
                .iter()
                .filter(|name| **name == "deactivate")
                .count(),
            1
        );
        assert_eq!(runtime.held_at("deactivate"), Some(true));
        assert!(!lock.is_held());
    }

    #[test]
    fn a_failed_activation_does_not_park_and_does_not_announce_ready() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::failing_activation(published, -5);
        let result = run(&mut lock, &mut runtime);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Activation,
                error: RuntimeError(-5)
            })
        );
        // The runtime never waited, so it never announced itself ready and
        // never reached the parked state.
        assert!(!runtime.log.contains(&"ready"));
        assert!(!runtime.log.contains(&"deactivate"));
        // The lock is back with its owner: one acquisition, one release.
        assert_eq!(lock.acquires, 1);
        assert_eq!(lock.releases, 1);
        assert!(!lock.is_held());
    }

    #[test]
    fn a_failed_wait_still_tears_the_engine_down_and_balances_the_lock() {
        let mut lock = RecordingLock::new();
        let published = lock.published.clone();
        let mut runtime = ScriptedRuntime::failing_wait(published, -110);
        let result = run(&mut lock, &mut runtime);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Wait,
                error: RuntimeError(-110)
            })
        );
        // The runtime never announced itself ready: a wait that fails before
        // the park is not a runtime that reached the parked state.
        assert!(!runtime.log.contains(&"ready"));
        // The engine was activated, so it is torn down even though the wait
        // failed, and the teardown runs with the lock held.
        assert_eq!(
            runtime
                .log
                .iter()
                .filter(|name| **name == "deactivate")
                .count(),
            1
        );
        assert_eq!(runtime.held_at("deactivate"), Some(true));
        // The lock was taken back and given up again.
        assert_eq!(lock.acquires, 2);
        assert_eq!(lock.releases, 2);
        assert!(!lock.is_held());
    }

    /// The adapter the kernel implements, as a host fixture.
    ///
    /// It stands in for the kernel's legacy runtime adapter: it publishes the
    /// video region when the engine is activated, parks until it is told to
    /// stop, and restores the region it replaced when the engine is torn
    /// down. A sibling GPU's published region is kept beside it, so that the
    /// fixture can show that the teardown leaves the sibling alone.
    ///
    /// The C bookkeeping that answers the waits — the owner table and the
    /// completion — is not exercised here; this is the contract the kernel
    /// adapters have to meet.
    struct Adapter {
        /// The region the node carries now.
        published: Option<crate::rmapi::memory::VideoRegion>,
        /// The region the activation replaced.
        replaced: crate::gpu::legacy_activation::VideoPublication,
        /// A sibling GPU's published region.
        sibling: Option<crate::rmapi::memory::VideoRegion>,
        /// Whether the runtime's owner is still there to park in.
        owner_present: bool,
        /// The wakes the owner hands out.
        events: Vec<ParkEvent>,
        next: usize,
        /// How often the engine was deactivated.
        deactivations: usize,
        /// The published lock state.
        lock: Rc<Cell<bool>>,
        /// Whether the runtime announced itself ready.
        announced_ready: bool,
        /// Whether the readiness announcement happened with the lock free.
        ready_without_the_lock: bool,
    }

    impl Adapter {
        fn new(
            published: Option<crate::rmapi::memory::VideoRegion>,
            sibling: Option<crate::rmapi::memory::VideoRegion>,
            lock: Rc<Cell<bool>>,
        ) -> Self {
            Adapter {
                published,
                replaced: crate::gpu::legacy_activation::VideoPublication::new(None),
                sibling,
                owner_present: true,
                events: Vec::new(),
                next: 0,
                deactivations: 0,
                lock,
                announced_ready: false,
                ready_without_the_lock: false,
            }
        }
    }

    impl LegacyRuntime for Adapter {
        fn activate(&mut self) -> Result<(), RuntimeError> {
            // The activation replaces the node's region and keeps the one it
            // replaced.
            self.replaced = crate::gpu::legacy_activation::VideoPublication::new(self.published);
            self.published = Some(crate::rmapi::memory::VideoRegion {
                base: 0x1_0000,
                last: 0x2_0000,
            });
            Ok(())
        }

        fn wait(&mut self) -> Result<ParkEvent, RuntimeError> {
            if !self.owner_present {
                // The owner is gone: the wait fails before the runtime can
                // park, so it never announces itself ready.
                return Err(RuntimeError(-19));
            }
            if self.next == 0 {
                self.announced_ready = true;
                self.ready_without_the_lock = !self.lock.get();
            }
            let event = self
                .events
                .get(self.next)
                .copied()
                .unwrap_or(ParkEvent::Stop);
            self.next += 1;
            Ok(event)
        }

        fn handle(&mut self, _event: ParkEvent) -> Result<(), RuntimeError> {
            Ok(())
        }

        fn deactivate(&mut self) -> Result<(), RuntimeError> {
            self.deactivations += 1;
            // The teardown restores the region the activation replaced.
            self.published = self.replaced.restore();
            Ok(())
        }
    }

    #[test]
    fn the_adapter_restores_the_region_it_replaced_and_leaves_a_sibling_alone() {
        let before = crate::rmapi::memory::VideoRegion {
            base: 0x100,
            last: 0x200,
        };
        let sibling = crate::rmapi::memory::VideoRegion {
            base: 0x300,
            last: 0x400,
        };
        let lock = Rc::new(Cell::new(false));
        let mut adapter = Adapter::new(Some(before), Some(sibling), lock.clone());
        let mut recorder = RecordingLock::new();
        // The fixture publishes the state the lock carries.
        struct Publisher {
            inner: RecordingLock,
            published: Rc<Cell<bool>>,
        }
        impl ApiLock for Publisher {
            fn acquire(&mut self) -> Result<(), LockError> {
                self.inner.acquire()?;
                self.published.set(self.inner.is_held());
                Ok(())
            }
            fn release(&mut self) -> Result<(), LockError> {
                self.inner.release()?;
                self.published.set(self.inner.is_held());
                Ok(())
            }
        }
        let mut publisher = Publisher {
            inner: RecordingLock::new(),
            published: lock,
        };
        adapter.lock = publisher.published.clone();
        let result = run(&mut publisher, &mut adapter);
        assert!(result.is_ok());
        // The region the activation replaced is restored, not cleared.
        assert_eq!(adapter.published, Some(before));
        // The sibling GPU's region is untouched.
        assert_eq!(adapter.sibling, Some(sibling));
        // The engine was deactivated exactly once.
        assert_eq!(adapter.deactivations, 1);
        // The runtime announced itself ready only after the lock was handed
        // over.
        assert!(adapter.announced_ready);
        assert!(adapter.ready_without_the_lock);
        // The lock is balanced.
        assert_eq!(publisher.inner.acquires, 2);
        assert_eq!(publisher.inner.releases, 2);
        let _ = &mut recorder;
    }

    #[test]
    fn an_owner_that_is_gone_is_refused_without_a_ready_announcement() {
        let lock = Rc::new(Cell::new(false));
        let mut adapter = Adapter::new(None, None, lock.clone());
        adapter.owner_present = false;
        struct Publisher {
            inner: RecordingLock,
            published: Rc<Cell<bool>>,
        }
        impl ApiLock for Publisher {
            fn acquire(&mut self) -> Result<(), LockError> {
                self.inner.acquire()?;
                self.published.set(self.inner.is_held());
                Ok(())
            }
            fn release(&mut self) -> Result<(), LockError> {
                self.inner.release()?;
                self.published.set(self.inner.is_held());
                Ok(())
            }
        }
        let mut publisher = Publisher {
            inner: RecordingLock::new(),
            published: lock,
        };
        adapter.lock = publisher.published.clone();
        let result = run(&mut publisher, &mut adapter);
        // The wait failed, so the first open reports the failure.
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Wait,
                error: RuntimeError(-19)
            })
        );
        // The runtime never announced itself ready.
        assert!(!adapter.announced_ready);
        // The engine was still torn down.
        assert_eq!(adapter.deactivations, 1);
        // The lock is balanced.
        assert_eq!(publisher.inner.acquires, 2);
        assert_eq!(publisher.inner.releases, 2);
    }

    #[test]
    fn a_release_without_the_lock_is_refused() {
        let mut lock = RecordingLock::new();
        assert_eq!(lock.release(), Err(LockError::NotHeld));
        // The refusal changed nothing.
        assert!(!lock.is_held());
        assert_eq!(lock.releases, 0);
    }

    #[test]
    fn a_second_acquisition_while_the_lock_is_held_is_refused() {
        let mut lock = RecordingLock::new();
        assert_eq!(lock.acquire(), Ok(()));
        assert_eq!(lock.acquire(), Err(LockError::AlreadyHeld));
        assert_eq!(lock.acquires, 1);
        assert!(lock.is_held());
    }

    #[test]
    fn the_lifecycle_reports_a_lock_refusal_rather_than_continuing() {
        // A lock that hands the lock away behind the lifecycle's back: the
        // take-back is then a release of a lock this owner does not hold, and
        // the lifecycle must report it instead of continuing.
        struct Stealing {
            inner: RecordingLock,
            steals: bool,
        }
        impl ApiLock for Stealing {
            fn acquire(&mut self) -> Result<(), LockError> {
                if self.steals {
                    // Drop the lock the lifecycle believes it holds.
                    self.inner.release()?;
                }
                self.inner.acquire()
            }
            fn release(&mut self) -> Result<(), LockError> {
                self.inner.release()
            }
        }
        let mut lock = Stealing {
            inner: RecordingLock::new(),
            steals: true,
        };
        let published = lock.inner.published.clone();
        let mut runtime = ScriptedRuntime::new(published, vec![ParkEvent::Stop]);
        let result = run(&mut lock, &mut runtime);
        assert_eq!(result, Err(LifecycleError::Lock(LockError::NotHeld)));
    }

    /// The GPU the composition below activates.
    /// The GPU the composition below activates: the M10's bus and slot.
    const GPU_ID: u32 = 0x0000_4500;
    /// The runlist buffer size the engine reserves.
    const RUNLIST_BYTES: u64 = 0x2_0000;
    /// The cursor and floor of the common partition in the model.
    const VRAM_CURSOR: u64 = 0x8000_0000;
    const VRAM_FLOOR: u64 = 0x1000_0000;

    /// The core decisions the production path makes, in the production order.
    ///
    /// This is **not** the kernel adapter. The hardware boundary — the park,
    /// the capacity read, the MMIO — is a stand-in, and the slots are a
    /// stand-in for `LiveEnginePool`'s. What the fixture exercises is the
    /// code the production path calls in the core crate: the admission gate,
    /// the slot choice, the reservation plan, the publication rule and the
    /// idle teardown's step list.
    ///
    /// It therefore establishes the **decisions**. It does **not** establish
    /// that a production engine slot activated: that is a postcondition of
    /// `LiveEnginePool::activate_legacy`, which lives in the kernel crate and
    /// is checked when the module runs on Linux.
    struct CoreComposition {
        chip: ChipId,
        main_ctx_size: u64,
        /// The capacity the board reports.
        capacity_mib: u32,
        /// How often the capacity was read. The boot entry point reads it
        /// only after the context size has passed its gate.
        capacity_reads: usize,
        /// The engine slots: `None` is a free slot.
        slots: Vec<Option<u32>>,
        /// The slot the activation took.
        taken: Option<usize>,
        /// The reservation the activation made.
        plan: Option<VramPlan<16>>,
        /// The video region the node carries.
        published: Option<crate::rmapi::memory::VideoRegion>,
        /// The region the activation replaced.
        replaced: VideoPublication,
        /// The outcome of the activation.
        outcome: Option<ActivationOutcome>,
        /// The teardown steps that ran.
        teardown: Vec<LegacyTeardownStep>,
        /// Whether the video region was published while the runtime was
        /// parked. The teardown restores it afterwards, so the region is
        /// only published during the park.
        published_while_parked: Option<bool>,
        /// Makes the pool's lookup miss the engine it activated.
        hide_the_engine: bool,
        /// The RM API lock's balance, recorded by the boot helper.
        lock_balance: (usize, usize),
    }

    impl CoreComposition {
        fn new(chip: ChipId, main_ctx_size: u64, capacity_mib: u32) -> Self {
            CoreComposition {
                chip,
                main_ctx_size,
                capacity_mib,
                capacity_reads: 0,
                slots: vec![None, None],
                taken: None,
                plan: None,
                published: None,
                replaced: VideoPublication::new(None),
                outcome: None,
                teardown: Vec::new(),
                published_while_parked: None,
                hide_the_engine: false,
                lock_balance: (0, 0),
            }
        }

        /// The pool's own lookup: the first slot that is active for this GPU.
        fn by_gpu(&self) -> Option<usize> {
            self.slots
                .iter()
                .position(|slot| *slot == Some(GPU_ID))
                .filter(|_| !self.hide_the_engine)
        }
    }

    impl LegacyRuntime for CoreComposition {
        fn activate(&mut self) -> Result<(), RuntimeError> {
            // The engine pool's slot choice, made before anything is changed.
            let choice = choose_slot(
                self.slots.len(),
                |index| match self.slots[index] {
                    Some(owner) => (true, owner),
                    None => (false, 0),
                },
                GPU_ID,
            );
            let index = match choice {
                SlotChoice::Activate(index) => index,
                SlotChoice::AlreadyActive => {
                    self.outcome = Some(ActivationOutcome::AlreadyActive);
                    return Err(RuntimeError(-16));
                }
                SlotChoice::NoSlot => {
                    self.outcome = Some(ActivationOutcome::NoSlot);
                    return Err(RuntimeError(-12));
                }
            };
            // The reservation, computed before the engine is changed.
            let Some(plan) =
                vram_plan::<16>(VRAM_CURSOR, VRAM_FLOOR, self.main_ctx_size, RUNLIST_BYTES)
            else {
                self.outcome = Some(ActivationOutcome::NoMemory);
                return Err(RuntimeError(-12));
            };
            self.slots[index] = Some(GPU_ID);
            self.taken = Some(index);
            self.plan = Some(plan);
            self.replaced = VideoPublication::new(self.published);
            // The pool confirms the engine through its own lookup, and the
            // node publishes only for a verified activation.
            if self.by_gpu() == Some(index) {
                self.published = Some(crate::rmapi::memory::VideoRegion {
                    base: 0x1_0000,
                    last: 0x2_0000,
                });
                self.outcome = Some(ActivationOutcome::Activated);
                Ok(())
            } else {
                // The activation changed the slot but the pool cannot find
                // it. The slot is undone here, because the lifecycle does
                // not tear an activation down when the activation itself
                // failed.
                self.slots[index] = None;
                self.taken = None;
                self.outcome = Some(ActivationOutcome::NotLive);
                Err(RuntimeError(-5))
            }
        }

        fn wait(&mut self) -> Result<ParkEvent, RuntimeError> {
            // The runtime is live while it is parked, so this is where the
            // publication is observed.
            self.published_while_parked = Some(self.published.is_some());
            Ok(ParkEvent::Stop)
        }

        fn handle(&mut self, _event: ParkEvent) -> Result<(), RuntimeError> {
            Ok(())
        }

        fn deactivate(&mut self) -> Result<(), RuntimeError> {
            for step in LEGACY_IDLE_TEARDOWN {
                self.teardown.push(step);
                match step {
                    LegacyTeardownStep::ReleaseReservedMemory => {}
                    LegacyTeardownStep::ClearEngineState => {
                        self.published = self.replaced.restore();
                        if let Some(index) = self.taken.take() {
                            self.slots[index] = None;
                        }
                    }
                    LegacyTeardownStep::RegisterWrite => {
                        panic!("the legacy teardown writes no register");
                    }
                }
            }
            Ok(())
        }
    }

    /// The boot entry point's order: the admission gate first, and the
    /// lifecycle only after the gate passed.
    ///
    /// `boot_maxwell_pascal_pre_gsp` asks the gate **before** it builds the
    /// runtime, so a refusal happens before the RM API lock is taken at all.
    /// The capacity is read between the two gates, which is where the boot
    /// entry point reads it.
    fn boot(composition: &mut CoreComposition) -> Result<(), LifecycleError> {
        let refused = |errno: i32| LifecycleError::Runtime {
            phase: Phase::Activation,
            error: RuntimeError(errno),
        };
        legacy_admission::legacy_context_size_admission(composition.main_ctx_size)
            .map_err(refused)?;
        composition.capacity_reads += 1;
        legacy_admission::legacy_runtime_admission(composition.chip, composition.capacity_mib)
            .map_err(refused)?;
        let mut lock = RecordingLock::new();
        let result = run(&mut lock, composition);
        composition.lock_balance = (lock.acquires, lock.releases);
        result
    }

    #[test]
    fn the_core_decisions_activate_publish_and_tear_down() {
        let mut composition = CoreComposition::new(ChipId::Gm107, 0x18_0000, 8192);
        let result = boot(&mut composition);
        assert!(result.is_ok());
        // The activation was verified and the video region was published
        // while the runtime was parked.
        assert_eq!(composition.outcome, Some(ActivationOutcome::Activated));
        assert_eq!(composition.published_while_parked, Some(true));
        // The reservation was made.
        assert!(composition.plan.is_some());
        // The capacity was read exactly once, after the size passed its gate.
        assert_eq!(composition.capacity_reads, 1);
        // The teardown ran the two register-free steps, and the region it
        // replaced was restored.
        assert_eq!(
            composition.teardown,
            vec![
                LegacyTeardownStep::ReleaseReservedMemory,
                LegacyTeardownStep::ClearEngineState,
            ]
        );
        assert!(composition.published.is_none());
        // The slot is free again.
        assert!(composition.slots.iter().all(|slot| slot.is_none()));
        // The RM API lock was taken and handed over, and taken back.
        assert_eq!(composition.lock_balance, (2, 2));
    }

    #[test]
    fn a_missing_context_size_never_reaches_the_capacity_read() {
        let mut composition = CoreComposition::new(ChipId::Gm107, 0, 8192);
        let result = boot(&mut composition);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Activation,
                error: RuntimeError(-95)
            })
        );
        // The capacity was never read: the size gate comes first.
        assert_eq!(composition.capacity_reads, 0);
        // The refusal happened before the RM API lock was taken.
        assert_eq!(composition.lock_balance, (0, 0));
        // Nothing was published and no teardown ran.
        assert!(composition.published.is_none());
        assert!(composition.teardown.is_empty());
    }

    #[test]
    fn a_capacity_that_is_not_the_measured_one_is_refused_after_the_read() {
        let mut composition = CoreComposition::new(ChipId::Gm107, 0x18_0000, 4096);
        let result = boot(&mut composition);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Activation,
                error: RuntimeError(-19)
            })
        );
        // The capacity was read, and the note would have been emitted with it.
        assert_eq!(composition.capacity_reads, 1);
        // The refusal happened before the RM API lock was taken.
        assert_eq!(composition.lock_balance, (0, 0));
        assert!(composition.published.is_none());
        assert!(composition.teardown.is_empty());
    }

    #[test]
    fn an_unqualified_part_is_refused_and_publishes_nothing() {
        let mut composition = CoreComposition::new(ChipId::Gp100, 0x18_0000, 8192);
        let result = boot(&mut composition);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Activation,
                error: RuntimeError(-95)
            })
        );
        assert_eq!(composition.lock_balance, (0, 0));
        assert!(composition.published.is_none());
        assert!(composition.teardown.is_empty());
        assert!(composition.slots.iter().all(|slot| slot.is_none()));
    }

    #[test]
    fn an_activation_the_pool_cannot_find_leaves_no_slot_behind() {
        let mut composition = CoreComposition::new(ChipId::Gm107, 0x18_0000, 8192);
        composition.hide_the_engine = true;
        let result = boot(&mut composition);
        assert_eq!(
            result,
            Err(LifecycleError::Runtime {
                phase: Phase::Activation,
                error: RuntimeError(-5)
            })
        );
        // The activation was not published.
        assert_eq!(composition.outcome, Some(ActivationOutcome::NotLive));
        assert!(composition.published.is_none());
        // The lifecycle does not tear a failed activation down, so the slot
        // must have been undone by the pool itself: no live engine is left
        // behind that no teardown would find.
        assert!(composition.slots.iter().all(|slot| slot.is_none()));
        assert!(composition.taken.is_none());
    }
}
