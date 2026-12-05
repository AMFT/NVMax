use nv_rs_core::gpu::{gm107_board, legacy_mmio::MmioAccess};
use std::collections::VecDeque;

type Event = (u8, u32, u32);
struct Oracle(VecDeque<Event>);

impl MmioAccess for Oracle {
    type Error = i32;
    fn read32(&mut self, reg: u32) -> Result<u32, i32> {
        let (kind, addr, value) = self.0.pop_front().expect("unexpected read at end");
        assert_eq!((kind, addr), (b'R', reg));
        Ok(value)
    }
    fn write32(&mut self, reg: u32, value: u32) -> Result<(), i32> {
        assert_eq!(self.0.pop_front(), Some((b'W', reg, value)));
        Ok(())
    }
    fn delay_us(&mut self, _: u32) {
        while matches!(self.0.front(), Some((b'R', 0x9410 | 0x9400, _))) {
            self.0.pop_front();
        }
    }
}

#[test]
#[ignore = "requires the private board image and captured MMIO"]
fn board_routines_follow_capture() {
    let image = std::fs::read(std::env::var("M10_BOARD_PROGRAM").unwrap()).unwrap();
    let trace = std::fs::read_to_string(std::env::var("M10_STOCK_TRACE").unwrap()).unwrap();
    let mut events = VecDeque::new();
    let count = match image.len() {
        gm107_board::IMAGE_BYTES => 1555,
        gm107_board::EXTENDED_IMAGE_BYTES => 1787,
        size => panic!("unexpected GM107 image size {size}"),
    };
    for line in trace.lines().skip(78818).take(count) {
        let f: Vec<_> = line.split_whitespace().collect();
        let hex = |s: &str| u32::from_str_radix(s.trim_start_matches("0x"), 16).unwrap();
        assert_eq!(f[1], "4");
        events.push_back((f[0].as_bytes()[0], hex(f[4]) - 0xfd000000, hex(f[5])));
    }
    assert_eq!(events.len(), count);
    let mut io = Oracle(events);
    let mut pc = 0;
    gm107_board::prepare(&mut io, 0x18ed8c6651750018, &mut pc).unwrap();
    let result = gm107_board::run(&mut io, &image, &mut pc);
    assert_eq!(result, Ok(()), "ROM offset {pc:#x}");
    assert!(io.0.is_empty());
}

fn failing(op: u32, input: impl IntoIterator<Item = u32>, expected: i32) {
    let mut image = vec![0; gm107_board::IMAGE_BYTES];
    for (slot, value) in [0x9360u32, op, 0x100, 1, 1].iter().enumerate() {
        image[slot * 4..slot * 4 + 4].copy_from_slice(&value.to_le_bytes());
    }
    let mut io = Oracle(
        input
            .into_iter()
            .map(|value| (b'R', 0x100, value))
            .collect(),
    );
    let mut pc = 0;
    assert_eq!(gm107_board::run(&mut io, &image, &mut pc), Err(expected));
    assert_eq!(pc, 0x9360);
    assert!(io.0.is_empty());
}
#[test]
fn divergence_poison_and_timeout_stop_before_next_write() {
    failing(6, [0], -19);
    failing(7, [1], -19);
    failing(7, [0xbadf3000], -5);
    failing(8, [u32::MAX], -5);
    failing(8, [0; 1000], -110);
}

#[test]
fn scratch_restores_both_words_and_window_even_when_readback_fails() {
    use std::collections::BTreeMap;
    struct Scratch {
        mem: BTreeMap<u32, u32>,
        reads_left: usize,
    }
    impl MmioAccess for Scratch {
        type Error = i32;
        fn read32(&mut self, addr: u32) -> Result<u32, i32> {
            if self.reads_left == 0 {
                self.reads_left = usize::MAX;
                return Err(-5);
            }
            self.reads_left -= 1;
            self.mem.get(&addr).copied().ok_or(-22)
        }
        fn write32(&mut self, addr: u32, val: u32) -> Result<(), i32> {
            *self.mem.get_mut(&addr).ok_or(-22)? = val;
            Ok(())
        }
        fn delay_us(&mut self, _: u32) {}
    }
    let address = 0x700000 + (gm107_board::SCRATCH_PAGE as u32 & 0xffff);
    let initial = BTreeMap::from([
        (0x1700, 7),
        (address, 0xdeadbeef),
        (address + 0xffc, 0x11234567),
    ]);
    for fail in [usize::MAX, 4, 5, 6, 7] {
        let mut io = Scratch {
            mem: initial.clone(),
            reads_left: fail,
        };
        assert_eq!(
            gm107_board::verify_scratch(&mut io),
            if fail == usize::MAX { Ok(()) } else { Err(-5) }
        );
        assert_eq!(io.mem, initial);
    }
}

#[test]
fn posts_the_stock_pre_gr_enable_bits_after_training() {
    let entry = [
        (b'R', 0x22700, 0x8006183e),
        (b'R', 0x22704, 0x80000003),
        (b'R', 0x22708, 0x400005),
    ];
    for (before, ack, expected) in [
        (0xa011212d, 0xb811312d, Ok(0xb811312d)),
        (0xa011212d, 0xa011212d, Err(-5)),
        (0xd0012020, 0, Err(-16)),
    ] {
        let mut events = VecDeque::from(entry);
        events.push_back((b'R', 0x200, before));
        if before == 0xa011212d {
            events.push_back((b'W', 0x200, 0xb811312d));
            events.push_back((b'R', 0x200, ack));
        }
        let mut io = Oracle(events);
        assert_eq!(gm107_board::enable_trained_gr(&mut io), expected);
        assert!(io.0.is_empty());
    }
}
