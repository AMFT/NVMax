//! GM107 M10 constructor descriptors from the original RM instruction replay.
//! The ordered stock reply is used only for testing.
use super::class_db::{self, ENGINE_INVALID, ENGINE_KERNEL_DISPLAY};
use nv_rs_abi::NvStatus;

#[rustfmt::skip]
static DESCRIPTORS: &[(u32, u32)] = &[
    (0xf, 0x7ef3cb00),
    (0x906f, 0x7ef3cb00),
    (0x90cc, 0x7ef3cb00),
    (0x93, 0x7ef3cb00),
    (0x83de, 0x7ef3cb00),
    (0x90, 0x7ef3cb00),
    (0x100, 0x7ef3cb00),
    (0x101, 0x7ef3cb00),
    (0xb1cc, 0x7ef3cb00),
    (0xb2cc, 0x7ef3cb00),
    (0x900e, 0x7ef3cb00),
    (0x20, 0x7ef3cb00),
    (0x92, 0x7ef3cb00),
    (0x2, 0x7ef3cb00),
    (0x80, 0x7ef3cb00),
    (0x5, 0x7ef3cb00),
    (0x78, 0x7ef3cb00),
    (0x7e, 0x7ef3cb00),
    (0x79, 0x7ef3cb00),
    (0x90ce, 0x7ef3cb00),
    (0x76, 0x7ef3cb00),
    (0xb1, 0x7ef3cb00),
    (0x82, 0x7ef3cb00),
    (0x83, 0x7ef3cb00),
    (0x81, 0x7ef3cb00),
    (0xc2, 0x7ef3cb00),
    (0x3f, 0x7ef3cb00),
    (0x3e, 0x7ef3cb00),
    (0x71, 0x7ef3cb00),
    (0x0, 0x7ef3cb00),
    (0x41, 0x7ef3cb00),
    (0x1, 0x7ef3cb00),
    (0x4, 0x7ef3cb00),
    (0x2081, 0x7ef3cb00),
    (0x2082, 0x7ef3cb00),
    (0x2080, 0x7ef3cb00),
    (0x208f, 0x7ef3cb00),
    (0x30f1, 0x7ef3cb00),
    (0xdb, 0x7ef3cb00),
    (0x402c, 0x7ef3cb00),
    (0x9010, 0x7ef3cb00),
    (0xa0bc, 0x7ef3cb00),
    (0xa0bd, 0x7ef3cb00),
    (0x50, 0x7ef3cb00),
    (0x90cd, 0x7ef3cb00),
    (0xc1, 0x7ef3cb00),
    (0xe0, 0x7ef3cb00),
    (0xfe, 0x7ef3cb00),
    (0x90e8, 0x7ef3cb00),
    (0xda, 0x7ef3cb00),
    (0xb297, 0x7ef3cb00),
    (0x91, 0x7ef3cb00),
    (0x83df, 0x7ef3cb00),
    (0xc574, 0x7ef3cb00),
    (0x90e0, 0x7ef3cb00),
    (0x9067, 0xf3e15500),
    (0x902d, 0xd334df00),
    (0x90f1, 0x899e4800),
    (0x844c, 0xcc4c3100),
    (0x9072, 0x95a6f500),
    (0x90ec, 0xa576e200),
    (0x907f, 0xcc4c3100),
    (0x90e1, 0x7faff100),
    (0x90e7, 0x7ef3cb00),
    (0x90e6, 0x7ef3cb00),
    (0x9074, 0x95a6f500),
    (0x9096, 0x7faff100),
    (0x85b6, 0xf3d72200),
    (0xf2, 0xb33b1500),
    (0xa06f, 0xf3e15500),
    (0xa16f, 0xf3e15500),
    (0xa06c, 0xf3e15500),
    (0xa080, 0x7ef3cb00),
    (0xa140, 0xd334df00),
    (0xb097, 0xd334df00),
    (0xb0c0, 0xd334df00),
    (0xb0b5, 0x793ceb00),
    (0xb0b5, 0x793ceb01),
    (0xb0b5, 0x793ceb02),
    (0xb0cc, 0xb33b1500),
    (0x60, 0x7ef3cb00),
    (0x40, 0x95a6f500),
    (0x70, 0x899e4800),
    (0x73, 0x55952e00),
    (0x7d, 0x95a6f500),
    (0x506f, 0xb33b1500),
    (0x5080, 0x95a6f500),
    (0x50a0, 0x899e4800),
    (0x917a, 0x55952e00),
    (0x917b, 0x55952e00),
    (0x917e, 0x55952e00),
    (0x927c, 0x55952e00),
    (0x9470, 0x55952e00),
    (0x9471, 0x55952e00),
    (0x947d, 0x55952e00),
    (0x95a1, 0x28c40800),
    (0xa081, 0x7ef3cb00),
    (0xa082, 0x7ef3cb00),
    (0xa083, 0x7ef3cb00),
    (0xa084, 0x7ef3cb00),
    (0xa0b0, 0x8f99e100),
    (0xc0b7, 0xe97b6c00),
    (0xc572, 0xb0236500),
    (0xde, 0x7ef3cb00),
];

/// The posted M10 has no display engine and its PreInit removes the CE1
/// descriptor. CE0 and CE2 both retain class B0B5.
pub(crate) fn posted_records() -> impl Iterator<Item = (u32, u32)> {
    DESCRIPTORS.iter().copied().filter(|&(class, engine)| {
        class != u32::MAX && !matches!(engine, ENGINE_INVALID | ENGINE_KERNEL_DISPLAY | 0x793ceb01)
    })
}

pub fn posted_displayless_engines(params: &mut [u8]) -> NvStatus {
    super::kernel_ce::engines_with_classes(params, |descriptor| {
        posted_records().any(|(_, engine)| engine == descriptor)
    })
}

pub fn posted_displayless_list(list: &mut [u8]) -> Result<u32, NvStatus> {
    let rows = posted_records();
    class_db::write_list(rows, class_db::CLASS_LIST_CAPACITY, list)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn posted_m10_matches_physical_capture_in_order() {
        let capture = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../evidence/2026-12-02-m10-trained-gr/stock-classlist-comparison.json"
        ));
        let (_, values) = capture.split_once("\"classes\": [").unwrap();
        let (values, _) = values.split_once(']').unwrap();
        let mut encoded = [0xa5; 800];
        let count = posted_displayless_list(&mut encoded).unwrap() as usize;
        let mut expected = values.split(',').map(|s| {
            u32::from_str_radix(s.trim().trim_matches('"').strip_prefix("0x").unwrap(), 16).unwrap()
        });
        assert_eq!(count, 91);
        for chunk in encoded[..count * 4].as_chunks::<4>().0 {
            assert_eq!(Some(u32::from_le_bytes(*chunk)), expected.next());
        }
        assert_eq!(expected.next(), None);
        assert!(encoded[count * 4..].iter().all(|&byte| byte == 0xa5));
    }
}
