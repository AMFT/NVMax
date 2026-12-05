//! The GM107 (Tesla M10) state that the GPU information control `0x20800102` reads.
//!
//! The original's handler `_nv029324rm` (`0x105c79e0`) does not read chip
//! constants. For each requested index it reads GPU-object fields and applies a
//! fixed rule, and the eleven indices the CUDA client asks for are answered
//! from that state.
//!
//! Every field below names the producer that leaves it there.
//!
//! ## Evidence classes
//!
//! * **[E]** — observed by replaying the original 580.178.04's instructions
//!   against the posted M10 fixture (`tools/check_gm107_gpu_info_v2.py`,
//!   `tools/check_gm107_gpu_info_v2_field11.py`, report
//!   `reports/maxwell-gpu-info-v2-field11-0x11.md`). This is an observation of
//!   the original's code, not a measurement of a physical board.
//! * **[T]** — measured on the physical M10: the stock 580.178.04 driver's own
//!   answer to this control, read in the isolated VFIO guest that had
//!   `0000:44:00.0` passed through (report
//!   `reports/maxwell-gpu-info-v2-m10-measured.md`).

use crate::rmapi::gpu::GpuProps;

/// The state of one input the original's rule reads.
///
/// The original reads GPU-object fields, bytes behind GPU-object pointers and
/// registered getters. On the replayed M10 path each of those inputs exists
/// and is clear, so the state of the six flags below is
/// [`Clear`](FlagState::Clear) and the original's rule reaches its "not set"
/// branch there.
///
/// [`Clear`](FlagState::Clear) is the state of an input that exists and is
/// clear — the state the replayed M10 path left the six flags below in, and
/// the state this driver carries for them. It answers the same value as
/// [`Absent`](FlagState::Absent), and the two are told apart because they are
/// different facts: `Clear` says the flag was observed clear, `Absent` says
/// this driver has no such flag at all.
///
/// [`Unknown`](FlagState::Unknown) is the state of an input that exists but
/// whose value is not established. An index whose input is in that state
/// answers **unavailable**, never a value.
///
/// [`Absent`](FlagState::Absent) is the state of an input this driver does
/// not have at all. Where the original's rule reads a field or checks a
/// pointer for null, that state reaches the rule's "not set" branch and the
/// value is 0. Where the original would **call through** or **dereference**
/// the missing object — `0x27`, `0x2d` and `0x3a` — the original has no
/// branch for it, and this driver answers **unavailable** instead of a value.
///
/// For three of the indices the original's rule has **no** defined behaviour
/// with an absent input: `0x27` calls through the pointer in `[GPU+0x438]`,
/// and `0x2d` and `0x3a` dereference an object pointer without a null check.
/// Those three therefore need the input to be *present*: the replayed M10
/// path has all three present and clear, which is the state this driver
/// carries. A board where one of them is missing is a state the original
/// never runs in, and this driver answers *unavailable* for it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FlagState {
    /// The driver has no such input at all.
    Absent,
    /// The driver has the input and it is clear.
    Clear,
    /// The driver has the input and it is set.
    Set,
    /// The driver has the input and its value is not established.
    Unknown,
}

/// The state the GM107's GPU information control reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Gm107Info {
    /// The index-group bound, `GPU+0x4dd8`. [E]
    ///
    /// `_nv005825rm` stores 1 here on the GM107 path (`0x10bfc3df`), with the
    /// GPU object as the receiver. The handler compares the 7-bit field of
    /// every index word against this bound and answers `0x1f` when the field
    /// is not below it.
    pub index_groups: u32,

    /// The brand byte, `byte [GPU+0x5420]`: the original's `bIsTesla`.
    ///
    /// The original derives it in `_nv030821rm` from the VBIOS strap that
    /// `_nv031126rm` reads. This driver does not parse the VBIOS strap, so it
    /// carries a **modelled** classification instead: the value below is an
    /// input of the model, not a recovered fact about this board. An earlier
    /// inference that a byte of the VBIOS ROM image proved the flag was
    /// retracted, because the replayed object is not the ROM image.
    ///
    /// **Which** of the three inputs of `index_11_value` produced the stock's
    /// measured answer is not established: the rule also answers 0 when the
    /// GRID state is 2 or 3. The reply is 0 under every reading of the
    /// question, which is what the measurement in
    /// `reports/maxwell-gpu-info-v2-m10-measured.md` shows.
    pub brand_tesla: Option<bool>,

    /// The GRID licence capability byte, `byte [GPU+0x5471]`. [E]
    ///
    /// The getter `_nv030607rm` reads it through the address
    /// `gpu + 0x5470 + 1`, which `_nv033863rm` computes with `lea`. No store
    /// to the field was observed on the GM107 path, and this driver
    /// implements no GRID licensing path, so it is never written.
    pub grid_capability: u8,

    /// The GRID licence state code, `dword [GPU+0x5474]`. [E]
    ///
    /// The getter `_nv030593rm` reads it at `gpu + 0x5470 + 4`. No store to
    /// the field was observed on the GM107 path, and this driver implements
    /// no GRID licensing path, so it is never written.
    pub grid_state: u32,

    /// Whether this driver publishes dma-buf to CUDA: the OS-owned byte the
    /// original reads as `os_dma_buf_enabled`. [D][T]
    ///
    /// The original reads an OS-owned byte that the RM object only
    /// references; it is undefined in the RM object and is a one-byte `.bss`
    /// object in the linked 580.178.04 module, where its initializer is not
    /// established. This driver publishes no dma-buf capability to CUDA: its
    /// BAR1 export helper is a separate ioctl. The stock driver answers
    /// `0x3d = 0` for this board on real hardware.
    pub dma_buf_supported: bool,

    /// The GPU-side dma-buf predicate, `byte [*(GPU+0x23c0) + 0x232]`. [E]
    ///
    /// The original reads it through `_nv030868rm` and only after the OS byte
    /// is set. `GPU+0x23c0` is NULL on the replayed GM107 path, so the
    /// predicate was never reached there; `None` says the same thing.
    pub dma_buf_gpu_predicate: Option<bool>,

    /// The feature byte `byte [GPU+0x91c]` that gates index `0x44`. [E]
    ///
    /// The field is NULL-free and zero on the replayed GM107 path, and no
    /// routine of this driver produces it.
    pub feature_44_enabled: bool,

    /// The byte `byte [GPU+0x92d]` that the producer of the forwarded control
    /// `0x20800a4c` reads.
    ///
    /// `_nv041842rm` (`0x106e0d50`) is that producer's predicate: it returns
    /// this byte and nothing else. `_nv058013rm` (`0x105fd220`) writes 0 when
    /// the byte is **clear** (`0x105fd269`); when the byte is **set** it takes
    /// the deeper path (`0x105fd280`, `_nv034041rm`, `_nv041837rm`), which can
    /// write 4.
    ///
    /// The replay executed the clear branch on the posted GM107 fixture. That
    /// fixture is not the physical board, so the byte's value on the board is
    /// not established; this driver has no runtime producer for the byte and
    /// carries it as clear, which is the branch this driver implements.
    pub byte_92d: bool,

    /// The flag `byte [GPU+0x91a]` behind index `0x22`. [A]
    ///
    /// The original answers 1 when the flag is set (`0x105c89f0`). The
    /// replayed M10 path leaves it clear, so the state is
    /// [`Clear`](FlagState::Clear).
    pub flag_91a: FlagState,

    /// The getter in `[GPU+0x438]` behind index `0x27`. [A]
    ///
    /// The original calls the getter with the GPU pointer and answers 1 when
    /// it returns non-zero (`0x105c7ed0`). On the replayed M10 path the slot
    /// holds `_nv030924rm`, which reads `byte [GPU+0x6d4c]`, and that byte is
    /// clear, so the state is [`Clear`](FlagState::Clear).
    pub getter_6d4c: FlagState,

    /// The byte `byte [*(GPU+0x1f80) + 0xa810]` behind index `0x2d`. [A]
    ///
    /// The original answers 1 when the byte is set (`0x105c8290`) and
    /// dereferences the object pointer without a null check. On the replayed
    /// M10 path the object is present and its byte is clear, so the state is
    /// [`Clear`](FlagState::Clear).
    pub flag_1f80_a810: FlagState,

    /// The gate `byte [GPU+0x1ed0 + 0x43c]` behind index `0x3a`. [A]
    ///
    /// The original answers `2 * dword [GPU+0x1ed0 + 0x440] + 1` when the
    /// gate is set and 0 otherwise (`0x105c8262`); it dereferences the object
    /// pointer without a null check. On the replayed M10 path the object is
    /// present and its gate byte is clear, so the state is
    /// [`Clear`](FlagState::Clear).
    pub gate_1ed0_43c: FlagState,

    /// The count `dword [GPU+0x1ed0 + 0x440]` behind index `0x3a`. [A]
    ///
    /// It is read only when the gate is set.
    pub count_1ed0_440: u32,

    /// The flag `byte [GPU+0x52f0]` behind index `0x3b`. [A]
    ///
    /// The original reads the second flag only when this one is set
    /// (`0x105c8638`). On the replayed M10 path this flag is clear, so the
    /// state is [`Clear`](FlagState::Clear).
    pub flag_52f0: FlagState,

    /// The flag `byte [*(GPU+0x1e90) + 0x330]` behind index `0x3b`. [A]
    ///
    /// Clear on the replayed M10 path, like the flag that gates it.
    pub flag_1e90_330: FlagState,

    /// The byte `byte [*(GPU+0x4358) + 8]` behind index `0x3c`. [A]
    ///
    /// The original checks the object pointer for null and answers 1 when the
    /// byte is set (`0x105c81bc`). On the replayed M10 path the object is
    /// present and its byte is clear, so the state is
    /// [`Clear`](FlagState::Clear).
    pub flag_4358_8: FlagState,
}

impl Gm107Info {
    /// The inputs the standalone driver uses for this board.
    ///
    /// These are **model inputs**, not recovered stock state. The replay of the
    /// original's instructions established the *rule* of index `0x11` [E], and
    /// the measurement on the physical M10 established that the reply there is
    /// 0 [T]. Which of the rule's three inputs produced that 0 is not
    /// established: the rule also answers 0 when the GRID state is 2 or 3.
    ///
    /// The GRID licence fields are 0 because this driver implements no GRID
    /// licensing path and writes neither field. The brand byte is carried as
    /// the modelled classification (false), which is consistent with the
    /// measured answer of 0 but is not established on its own. The reply is 0
    /// under every one of those readings, which is what the measurement in
    /// `reports/maxwell-gpu-info-v2-m10-measured.md` shows.
    ///
    /// The six inputs behind `0x22`, `0x27`, `0x2d`, `0x3a`, `0x3b` and
    /// `0x3c` are [`Clear`](FlagState::Clear): on the replayed M10 fixture the
    /// original's own GM107 path leaves each of them **present and clear**,
    /// so the original's rule takes its "not set" branch there — the branch
    /// the original itself takes on this path, not one it never takes.
    ///
    /// The fixture's values, read from the posted M10 object **[E]**:
    /// `byte [GPU+0x91a]` is 0; the getter in `[GPU+0x438]` is
    /// `_nv030924rm`, which reads `byte [GPU+0x6d4c]`, and that byte is 0;
    /// the objects at `GPU+0x1f80`, `GPU+0x1ed0` and `GPU+0x4358` are
    /// present, and their bytes (`+0xa810`, `+0x43c`, `+8`) are 0;
    /// `byte [GPU+0x52f0]` is 0 and so is `byte [*(GPU+0x1e90) + 0x330]`.
    ///
    /// The **live** board's values are **not** measured: the stock driver was
    /// queried here only for `0x11` and `0x3d`. The values this driver
    /// reports for the other nine indices are the original's rules applied to
    /// these inputs, not observations of the running card — the same evidence
    /// class every other modelled value in this driver rests on.
    ///
    /// A board where one of these inputs is **missing** is a state the
    /// original never runs in, and the three rules that would call through
    /// or dereference it answer *unavailable* for it.
    pub const fn gm107() -> Self {
        Self {
            index_groups: 1,
            brand_tesla: Some(false),
            grid_capability: 0,
            grid_state: 0,
            dma_buf_supported: false,
            dma_buf_gpu_predicate: None,
            feature_44_enabled: false,
            byte_92d: false,
            flag_91a: FlagState::Clear,
            getter_6d4c: FlagState::Clear,
            flag_1f80_a810: FlagState::Clear,
            gate_1ed0_43c: FlagState::Clear,
            count_1ed0_440: 0,
            flag_52f0: FlagState::Clear,
            flag_1e90_330: FlagState::Clear,
            flag_4358_8: FlagState::Clear,
        }
    }

    /// The value of index `0x11`, by the original's rule.
    ///
    /// The rule is the original's, at `0x105c7c73` and `0x105c8b0e`:
    ///
    /// ```text
    /// value = byte [GPU+0x5420]
    /// if byte [GPU+0x5471] != 0       -> 1
    /// else if dword [GPU+0x5474] == 4 -> 1
    /// else if dword [GPU+0x5474] == 2 -> 0
    /// else if dword [GPU+0x5474] == 3 -> 0
    /// else                            -> byte [GPU+0x5420]
    /// ```
    ///
    /// The two getters read `byte [gpu+0x5470+1]` and `dword [gpu+0x5470+4]`;
    /// `_nv033863rm` computes that address with `lea` and does not load a
    /// pointer from it.
    ///
    /// `None` means the answer depends on an input that is not established:
    /// the rule consults the brand byte only when the two GRID branches do
    /// not apply, and an unknown brand byte then leaves the answer unknown.
    pub const fn index_11_value(&self) -> Option<u32> {
        if self.grid_capability != 0 || self.grid_state == 4 {
            Some(1)
        } else if self.grid_state == 2 || self.grid_state == 3 {
            Some(0)
        } else {
            match self.brand_tesla {
                Some(true) => Some(1),
                Some(false) => Some(0),
                None => None,
            }
        }
    }

    /// The value of index `0x22`, by the original's rule.
    ///
    /// The original answers 1 when `byte [GPU+0x91a]` is set (`0x105c89f0`).
    /// An [`Absent`](FlagState::Absent) input reaches the "not set" branch.
    pub const fn index_22_value(&self) -> Option<u32> {
        match self.flag_91a {
            FlagState::Absent | FlagState::Clear => Some(0),
            FlagState::Set => Some(1),
            FlagState::Unknown => None,
        }
    }

    /// The value of index `0x27`, by the original's rule.
    ///
    /// The original calls the getter in `[GPU+0x438]` with the GPU pointer
    /// and answers 1 when it returns non-zero (`0x105c7ed0`). On the replayed
    /// M10 path the slot holds `_nv030924rm`, which reads
    /// `byte [GPU+0x6d4c]`, and that byte is clear, so the state is
    /// [`Clear`](FlagState::Clear).
    ///
    /// The original has no branch for a **missing** getter: it calls through
    /// the pointer whatever it holds. That is a state the original never runs
    /// in, and this driver answers *unavailable* for it rather than a value.
    pub const fn index_27_value(&self) -> Option<u32> {
        match self.getter_6d4c {
            FlagState::Clear => Some(0),
            FlagState::Set => Some(1),
            FlagState::Absent | FlagState::Unknown => None,
        }
    }

    /// The value of index `0x2d`, by the original's rule.
    ///
    /// The original answers 1 when `byte [*(GPU+0x1f80) + 0xa810]` is set
    /// (`0x105c8290`). On the replayed M10 path the object is present and
    /// its byte is clear, so the state is [`Clear`](FlagState::Clear).
    ///
    /// The original dereferences the object pointer without a null check, so
    /// a **missing** object is a state it never runs in, and this driver
    /// answers *unavailable* for it.
    pub const fn index_2d_value(&self) -> Option<u32> {
        match self.flag_1f80_a810 {
            FlagState::Clear => Some(0),
            FlagState::Set => Some(1),
            FlagState::Absent | FlagState::Unknown => None,
        }
    }

    /// The value of index `0x3a`, by the original's rule.
    ///
    /// The original answers `2 * dword [GPU+0x1ed0 + 0x440] + 1` when the
    /// gate `byte [GPU+0x1ed0 + 0x43c]` is set, and 0 otherwise
    /// (`0x105c8262`). On the replayed M10 path the object is present and
    /// its gate byte is clear, so the state is [`Clear`](FlagState::Clear).
    ///
    /// The original dereferences the object pointer without a null check, so
    /// a **missing** object is a state it never runs in, and this driver
    /// answers *unavailable* for it.
    pub const fn index_3a_value(&self) -> Option<u32> {
        match self.gate_1ed0_43c {
            FlagState::Clear => Some(0),
            FlagState::Set => Some(self.count_1ed0_440.wrapping_mul(2).wrapping_add(1)),
            FlagState::Absent | FlagState::Unknown => None,
        }
    }

    /// The value of index `0x3b`, by the original's rule.
    ///
    /// The original answers 1 only when `byte [GPU+0x52f0]` **and**
    /// `byte [*(GPU+0x1e90) + 0x330]` are set (`0x105c8638`); the second byte
    /// is read only when the first is set, so a known-clear first flag
    /// answers 0 whatever the second one is.
    pub const fn index_3b_value(&self) -> Option<u32> {
        match self.flag_52f0 {
            // The first flag is clear: the second one is never read.
            FlagState::Absent | FlagState::Clear => Some(0),
            FlagState::Unknown => None,
            FlagState::Set => match self.flag_1e90_330 {
                FlagState::Set => Some(1),
                FlagState::Absent | FlagState::Clear => Some(0),
                FlagState::Unknown => None,
            },
        }
    }

    /// The value of index `0x3c`, by the original's rule.
    ///
    /// The original checks the object pointer for null and answers 1 when
    /// `byte [*(GPU+0x4358) + 8]` is set (`0x105c81bc`). An
    /// [`Absent`](FlagState::Absent) input reaches the "not set" branch.
    pub const fn index_3c_value(&self) -> Option<u32> {
        match self.flag_4358_8 {
            FlagState::Absent | FlagState::Clear => Some(0),
            FlagState::Set => Some(1),
            FlagState::Unknown => None,
        }
    }

    /// The value of index `0x3d`, the dma-buf capability.
    ///
    /// The original answers 1 only when the OS byte is set **and** the GPU-side
    /// predicate at `byte [*(GPU+0x23c0) + 0x232]` is clear (`0x105c8210`).
    /// The OS byte is tested first, so a driver that publishes no dma-buf
    /// never consults the predicate.
    pub const fn index_3d_value(&self) -> Option<u32> {
        if !self.dma_buf_supported {
            Some(0)
        } else {
            match self.dma_buf_gpu_predicate {
                // The predicate is set: the capability is not available.
                Some(true) => Some(0),
                // The predicate is clear: the capability is available.
                Some(false) => Some(1),
                None => None,
            }
        }
    }

    /// The value of index `0x44`.
    ///
    /// The original tests `byte [GPU+0x91c]` (`0x105c7ccf`) and, when it is
    /// set, calls `0x10d63540(GPU+0x9d8)` and answers 1 or 2 from its result
    /// (`0x105c7cf1`). The field is 0 on the replayed GM107 path and no
    /// routine of this driver produces it, so the call is not made.
    pub const fn index_44_value(&self) -> Option<u32> {
        if self.feature_44_enabled {
            // The call at `0x10d63540` is not implemented by this driver, so
            // the value it would produce is not established.
            None
        } else {
            Some(0)
        }
    }
}

/// The value of index `0x37`, the debugging capability.
///
/// The assigned, non-vGPU path writes the **literal 1** (`0x105c891e`); the
/// mode-2 path asks `_nv030741rm(GPU)` for the per-instance object instead.
pub const fn index_37_value(props: &GpuProps) -> u32 {
    if props.is_virtual {
        0
    } else {
        1
    }
}
