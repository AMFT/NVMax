//! Producers of the state the information controls read.
//!
//! Each module reproduces what one original routine leaves in an object, from registers the
//! driver reads and from tables of the original, so that a control handler in
//! `rmapi::gpu` formats values this driver produced itself.
//!
//! | module | original producer | consumed by |
//! |---|---|---|
//! | `class_db` | `gpuConstructEngineTable`, `gpuBuildClassDB` `_nv030181rm`, the missing-engine sweep of `gpuStatePreInit` `_nv031220rm` | 0x800292 |
//! | `kernel_bus` | `kbusGetDeviceCaps` `_nv039407rm` | 0x801402 |
//! | `bif` | the OBJBIF capability words at +0xbf0 | 0x2080182a |
//! | `kernel_rc` | `krcWatchdogChangeState` `_nv042163rm` | 0x2080220c, 0x20802210 |
//! | `kernel_ce` | the copy-engine class update `_nv019120rm` of KernelCE StateLoad, `gpuUpdateEngineTable` `_nv031235rm` | 0x20800170 |
//! | `gm107_info` | the GPU-object fields the GM107's GPU information control reads: the index-group bound `GPU+0x4dd8`, the three fields of index `0x11`, the six flags behind `0x22`, `0x27`, `0x2d`, `0x3a`, `0x3b` and `0x3c`, the dma-buf capability, and the predicate byte `GPU+0x92d` of the forwarded control `0x20800a4c` | 0x20800102 |
pub mod bif;
pub mod class_db;
pub mod class_db_gm107;
pub mod class_db_gv100;
pub mod gm107_info;
pub mod kernel_bus;
pub mod kernel_ce;
pub mod kernel_rc;
