//! Match the two firmware handshakes to the isolated M10's captured bus traffic.
use nv_rs_abi::NvStatus;
use nv_rs_core::gpu::gr_golden::{self, Io};

struct Transcript<'a> {
    lines: std::str::Lines<'a>,
    delays: usize,
}

impl Transcript<'_> {
    fn consume(&mut self, operation: &str, address: u32) -> u32 {
        let mut fields = self
            .lines
            .next()
            .expect("unexpected bus access")
            .split_whitespace();
        assert_eq!(fields.next(), Some(operation));
        assert_eq!(
            u32::from_str_radix(fields.next().unwrap(), 16).unwrap(),
            address
        );
        let value = u32::from_str_radix(fields.next().unwrap(), 16).unwrap();
        assert!(fields.next().is_none());
        value
    }
}

impl Io for Transcript<'_> {
    fn read32(&mut self, address: u32) -> u32 {
        self.consume("R", address)
    }

    fn write32(&mut self, address: u32, value: u32) {
        assert_eq!(self.consume("W", address), value);
    }

    fn delay_us(&mut self, microseconds: u32) {
        assert_eq!(microseconds, 1);
        self.delays += 1;
    }
}

#[test]
fn gm107_bind_and_save_follow_the_recorded_mailbox_transitions() {
    const CAPTURE: &str =
        include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-fecs-bind-save.txt");
    let mut io = Transcript {
        lines: CAPTURE.lines(),
        delays: 0,
    };
    // Captured address belongs only to this archived instance.
    let scratch = 0x1_ff56_0000;
    assert_eq!(gr_golden::fecs_bind(&mut io, scratch), NvStatus::OK);
    assert_eq!(io.delays, 0);
    assert_eq!(gr_golden::fecs_golden_save(&mut io, scratch), NvStatus::OK);
    assert_eq!(io.delays, 4);
    assert!(io.lines.next().is_none());
}

#[test]
fn gm107_global_buffers_match_the_captured_window() {
    let capture =
        include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-global-buffers.txt");
    let mut io = Transcript {
        lines: capture.lines(),
        delays: 0,
    };
    let cb = gr_golden::GlobalCtxBuffers {
        bundle_cb_va: 0x10001d000,
        bundle_cb_size: 0x3000,
        pagepool_va: 0x1000a0000,
        attrib_cb_va: 0x100200000,
        attrib_cb_size: 1635840,
    };
    let partitions =
        nv_rs_core::gpu::legacy_activation::Gm107Partitions::new(31, [21, 10]).unwrap();
    let mut patches = [[0; 2]; 26];
    let count = gr_golden::gm107_channel_buffer_patches(&cb, partitions, &mut patches).unwrap();
    assert_eq!(count, 26);
    let mut patch_capture = Transcript {
        lines: capture.lines(),
        delays: 0,
    };
    for [reg, value] in patches {
        patch_capture.write32(reg, value);
    }
    assert!(patch_capture.lines.next().is_none());
    // Relocating the channel buffers changes only their seven address registers.
    let relocated = gr_golden::GlobalCtxBuffers {
        bundle_cb_va: cb.bundle_cb_va + 0x1000000,
        pagepool_va: cb.pagepool_va + 0x1000000,
        attrib_cb_va: cb.attrib_cb_va + 0x1000000,
        ..cb
    };
    let mut other = [[0; 2]; 26];
    assert_eq!(
        gr_golden::gm107_channel_buffer_patches(&relocated, partitions, &mut other),
        Ok(26)
    );
    let changes: Vec<_> = patches
        .iter()
        .zip(&other)
        .filter_map(|(old, new)| {
            assert_eq!(old[0], new[0]);
            (old[1] != new[1]).then_some(old[0])
        })
        .collect();
    assert_eq!(
        changes,
        [0x40800c, 0x419004, 0x408004, 0x418e24, 0x418810, 0x419848, 0x419c2c]
    );
    // Invalid inputs must be rejected before the first hardware write.
    for address in [
        0,
        0x101,
        cb.bundle_cb_va,
        cb.attrib_cb_va - 4096,
        1 << 40,
        u64::MAX,
    ] {
        assert!(gr_golden::program_m10_global_buffers(
            &mut io,
            &gr_golden::GlobalCtxBuffers {
                pagepool_va: address,
                ..cb
            },
            0x1f,
            [0x15, 0xa]
        )
        .is_err());
    }
    for masks in [[0x15, 0xb], [0x15, 0x2], [0x35, 0xa]] {
        assert!(gr_golden::program_m10_global_buffers(&mut io, &cb, 0x1f, masks).is_err());
    }
    assert!(gr_golden::program_m10_global_buffers(&mut io, &cb, 0x1f, [0x15, 0xa]).is_ok());
    assert!(io.lines.next().is_none());
}

#[test]
fn m10_sm_ids_follow_the_measured_five_tpc_order() {
    let lines = include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-sm-id-writes.txt");
    let mut io = Transcript {
        lines: lines.lines(),
        delays: 0,
    };
    let partitions =
        nv_rs_core::gpu::legacy_activation::Gm107Partitions::new(0x1f, [0x15, 0xa]).unwrap();
    gr_golden::program_m10_sm_ids(&mut io, partitions).unwrap();
    assert!(io.lines.next().is_none());
}

#[test]
fn fecs_bind_stops_at_each_failed_access_even_with_an_old_success_reply() {
    struct FailedAccess {
        count: usize,
        fail_at: usize,
    }
    impl Io for FailedAccess {
        fn read32(&mut self, _: u32) -> u32 {
            panic!("unchecked read")
        }
        fn write32(&mut self, _: u32, _: u32) {
            panic!("unchecked write")
        }
        fn delay_us(&mut self, _: u32) {
            panic!("unexpected retry")
        }
        fn checked_write32(&mut self, _: u32, _: u32) -> Result<(), NvStatus> {
            self.count += 1;
            if self.count == self.fail_at {
                Err(NvStatus(0x40))
            } else {
                Ok(())
            }
        }
        fn checked_read32(&mut self, _: u32) -> Result<u32, NvStatus> {
            self.count += 1;
            if self.count == self.fail_at {
                Err(NvStatus(0x40))
            } else {
                Ok(0x10)
            }
        }
    }
    for fail_at in 1..=4 {
        let mut io = FailedAccess { count: 0, fail_at };
        assert_eq!(gr_golden::fecs_bind(&mut io, 0x1000), NvStatus(0x40));
        assert_eq!(io.count, fail_at);
    }
}

#[test]
fn gm107_reset_uses_only_the_recorded_control_registers() {
    struct ResetTranscript<'a>(Transcript<'a>);
    impl Io for ResetTranscript<'_> {
        fn write32(&mut self, port: u32, value: u32) {
            self.0.write32(port, value);
        }
        fn read32(&mut self, port: u32) -> u32 {
            self.0.read32(port)
        }
        fn delay_us(&mut self, us: u32) {
            assert_eq!(us, 3);
            self.0.delays += 1;
        }
    }
    let trace = include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-fecs-reset.txt");
    for (input, expected) in [
        (trace.to_owned(), Ok(())),
        (
            trace.replace("R 00409614 00000070", "R 00409614 badf3000"),
            Err(gr_golden::GENERIC),
        ),
    ] {
        let mut io = ResetTranscript(Transcript {
            lines: input.lines(),
            delays: 0,
        });
        assert_eq!(gr_golden::gm107_reset_before_bind(&mut io), expected);
        assert!(io.0.lines.next().is_none());
        assert_eq!(io.0.delays, 2);
    }
}

#[test]
fn gm107_private_bind_requires_exclusive_ownership_and_the_matching_current_instance() {
    struct BindIo<'a>(Transcript<'a>);
    impl Io for BindIo<'_> {
        fn write32(&mut self, port: u32, value: u32) {
            self.0.write32(port, value);
        }
        fn read32(&mut self, port: u32) -> u32 {
            self.0.read32(port)
        }
        fn delay_us(&mut self, us: u32) {
            assert!(us == 3 || us == 1);
        }
    }
    let reset = include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-fecs-reset.txt");
    let bind = include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-fecs-bind-save.txt")
        .lines()
        .take(4)
        .collect::<Vec<_>>()
        .join("\n");
    let prefix = format!("R 00409b00 00000000\n{reset}{bind}\n");
    for (input, expected) in [
        (format!("{prefix}R 00409b00 801ff560"), Ok(())),
        (
            format!("{prefix}R 00409b00 801ff561"),
            Err(gr_golden::GENERIC),
        ),
        ("R 00409b00 801ff561".into(), Err(gr_golden::GENERIC)),
        ("R 00409b00 badf3000".into(), Err(gr_golden::GENERIC)),
    ] {
        let mut io = BindIo(Transcript {
            lines: input.lines(),
            delays: 0,
        });
        assert_eq!(
            gr_golden::gm107_bind_private_instance(&mut io, 0x1_ff56_0000),
            expected
        );
        assert!(io.0.lines.next().is_none());
    }
}

#[test]
fn gm107_releases_only_its_saved_instance() {
    let save = include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-fecs-bind-save.txt")
        .lines()
        .skip(4)
        .collect::<Vec<_>>()
        .join("\n");
    let start = format!("R 00409b00 801ff560\n{save}\n");
    let clear = "R 00409b00 801ff560\nW 00409b00 001ff560\n";
    for (input, expected) in [
        (format!("{start}{clear}R 00409b00 001ff560"), Ok(())),
        (format!("{start}R 00409b00 001ff560"), Ok(())),
        (
            format!("{start}{clear}R 00409b00 801ff560"),
            Err(gr_golden::GENERIC),
        ),
        (
            format!("{start}R 00409b00 801ff561"),
            Err(gr_golden::GENERIC),
        ),
        (
            format!("{start}R 00409b00 badf3000"),
            Err(gr_golden::GENERIC),
        ),
        (
            start.replace("R 00409800 00000001", "R 00409800 00000002"),
            Err(gr_golden::GENERIC),
        ),
        ("R 00409b00 801ff561".into(), Err(gr_golden::GENERIC)),
    ] {
        let mut io = Transcript {
            lines: input.lines(),
            delays: 0,
        };
        assert_eq!(
            gr_golden::gm107_save_and_release_private_instance(&mut io, 0x1_ff56_0000),
            expected
        );
        assert!(io.lines.next().is_none());
    }
}

#[test]
fn gm107_rop_mapping_matches_the_five_tpc_capture() {
    use nv_rs_core::gpu::legacy_activation::Gm107Partitions;
    let mut io = Transcript {
        lines: include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-rop-map.txt").lines(),
        delays: 0,
    };
    let partial = Gm107Partitions::new(0xf, [5, 10]).unwrap();
    assert!(gr_golden::program_m10_rop_mapping(&mut io, partial).is_err());
    let full = Gm107Partitions::new(0x1f, [0x15, 10]).unwrap();
    gr_golden::program_m10_rop_mapping(&mut io, full).unwrap();
    assert!(io.lines.next().is_none());
}

#[test]
fn gm107_complete_topology_matches_the_contiguous_stock_window() {
    use nv_rs_core::gpu::legacy_activation::Gm107Partitions;
    let lines = concat!(
        include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-sm-id-writes.txt"),
        include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-rop-map.txt"),
        include_str!("../../../evidence/2026-12-03-m10-gpfifo/original-alpha-beta-dist.txt"),
    );
    let mut io = Transcript {
        lines: lines.lines(),
        delays: 0,
    };
    let swapped = Gm107Partitions::new(0x1f, [10, 0x15]).unwrap();
    assert!(gr_golden::program_m10_context_topology(&mut io, swapped).is_err());
    let actual = Gm107Partitions::new(0x1f, [0x15, 10]).unwrap();
    gr_golden::program_m10_context_topology(&mut io, actual).unwrap();
    assert!(io.lines.next().is_none());
}

#[test]
fn gm107_bundle_preserves_each_io_failure_and_closes_an_open_window() {
    struct Fault {
        writes: Vec<(u32, u32)>,
        step: usize,
        fail: usize,
    }
    impl Fault {
        fn access(&mut self) -> Result<(), NvStatus> {
            self.step += 1;
            if self.step == self.fail {
                Err(NvStatus(0x42))
            } else {
                Ok(())
            }
        }
    }
    impl Io for Fault {
        fn read32(&mut self, _: u32) -> u32 {
            panic!("unchecked read")
        }
        fn write32(&mut self, _: u32, _: u32) {
            panic!("unchecked write")
        }
        fn delay_us(&mut self, _: u32) {
            panic!("unexpected poll")
        }
        fn checked_write32(&mut self, address: u32, data: u32) -> Result<(), NvStatus> {
            self.writes.push((address, data));
            self.access()
        }
        fn checked_read32(&mut self, _: u32) -> Result<u32, NvStatus> {
            self.access()?;
            Ok(0)
        }
    }
    let tables = nv_rs_core::gpu::gr_netlist::Gm107ContextTables {
        context: &[],
        methods: &[],
        bundle: &[[0; 8]],
    };
    // Open, data, address, ready, close, and the three idle reads.
    for fail in 1..=8 {
        let mut io = Fault {
            writes: Vec::new(),
            step: 0,
            fail,
        };
        assert_eq!(
            gr_golden::replay_gm107_bundle(&mut io, &tables),
            NvStatus(0x42)
        );
        let close_count = io
            .writes
            .iter()
            .filter(|&&(r, v)| r == 0x400208 && v == 0)
            .count();
        assert_eq!(close_count, usize::from(fail > 1));
        assert_eq!(io.step, fail + usize::from((2..=4).contains(&fail)));
    }
}

#[test]
fn group_image_uses_registered_va_and_publishes_count_after_list() {
    use nv_rs_core::gpu::legacy_activation::{Gm107GroupLayout, Gm107Partitions};
    let parts = Gm107Partitions::new(31, [21, 10]).unwrap();
    let image = 108800;
    let layout = Gm107GroupLayout::new(image, parts).unwrap();
    let va = 0x2_0560_0000;
    let mut writes = Vec::new();
    gr_golden::prepare_gm107_group_image(image, layout.bytes, va, parts, |off, val| {
        writes.push((off, val));
        Ok(())
    })
    .unwrap();
    assert_eq!(writes.len(), 52 + 9);
    for (i, &(off, _)) in writes[..52].iter().enumerate() {
        assert_eq!(off, layout.patch + 4 * i as u64);
    }
    assert_eq!(writes[1].1, ((va + layout.page_pool) >> 8) as u32);
    assert_eq!(
        &writes[52..],
        &[
            (0xf4, 0),
            (0xf8, 0),
            (0x14, (va + layout.patch) as u32),
            (0x18, 2),
            (0x1c, 1),
            (0x20, 0),
            (0x28, 0),
            (0x2c, 0),
            (0x10, 26)
        ]
    );
    for (base, bytes) in [
        (va, layout.bytes - 4096),
        (va + 1, layout.bytes),
        (u64::MAX - 4095, layout.bytes),
        (1 << 40, layout.bytes),
    ] {
        assert!(
            gr_golden::prepare_gm107_group_image(image, bytes, base, parts, |_, _| {
                panic!("invalid group layout reached writer")
            })
            .is_err()
        );
    }
    let mut offsets = Vec::new();
    assert!(
        gr_golden::prepare_gm107_group_image(image, layout.bytes, va, parts, |off, _| {
            offsets.push(off);
            if off == layout.patch + 8 {
                Err(nv_rs_abi::NvStatus(1))
            } else {
                Ok(())
            }
        })
        .is_err()
    );
    assert_eq!(offsets, [layout.patch, layout.patch + 4, layout.patch + 8]);
}
