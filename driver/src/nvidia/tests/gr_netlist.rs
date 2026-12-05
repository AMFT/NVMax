use nv_rs_core::gpu::{
    firmware_unpack::{self, Header, Limits as DecodeLimits, Workspace},
    gr_images::{Architecture, Images},
    gr_netlist::{Error, Limits, Netlist},
};
include!("data/gr_netlist_vectors.rs");
fn artifact(name: &str) -> Vec<u8> {
    std::fs::read(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../analysis/gr-580")
            .join(name),
    )
    .unwrap()
}
fn limits() -> Limits {
    Limits {
        max_bytes: 128 * 1024,
        max_regions: 64,
    }
}
#[test]
fn first_match_catalog_agrees_with_original_lookup_including_duplicates() {
    assert_eq!(ORIGINAL_LOOKUPS.len(), 248);
    for &(variant, id, offset, size, status) in ORIGINAL_LOOKUPS {
        let mut bytes = artifact("gv100-netlist.bin");
        match variant {
            0 => (),
            1 => bytes[4..8].copy_from_slice(&0u32.to_le_bytes()),
            2 => {
                let first: [u8; 4] = bytes[8..12].try_into().unwrap();
                bytes[20..24].copy_from_slice(&first);
            }
            3 => bytes[..4].copy_from_slice(&0xdead_beefu32.to_le_bytes()),
            _ => unreachable!(),
        }
        let catalog = Netlist::parse(&bytes, limits()).unwrap();
        match catalog.get(id) {
            Some(region) => {
                assert_eq!(status, 0);
                assert_eq!(u64::from(region.offset), offset);
                assert_eq!(region.bytes.len(), size as usize);
                assert_eq!(region.id, id);
                assert!(std::ptr::eq(
                    region.bytes.as_ptr(),
                    bytes[offset as usize..].as_ptr()
                ));
            }
            None => assert_eq!(status, 0xffff),
        }
    }
}
#[test]
fn production_decoder_feeds_actual_selected_catalog() {
    let packed = artifact("gv100-netlist.packed");
    let expected = artifact("gv100-netlist.bin");
    let mut actual = vec![0xa5; expected.len()];
    let mut workspace = Box::new(Workspace::new());
    let decoded = firmware_unpack::unpack(
        Header {
            decoded_size: 126472,
            flags: 11,
        },
        &packed,
        &mut actual,
        &mut workspace,
        DecodeLimits {
            max_output: 128 * 1024,
            max_blocks: 65536,
            max_symbols: 2_000_000,
        },
    )
    .unwrap();
    assert_eq!(decoded.bytes(), expected.len());
    assert_eq!(actual, expected); // independent zlib extraction, not Rust replay
    let catalog = Netlist::parse(&actual, limits()).unwrap();
    assert_eq!(catalog.header_word0(), 0);
    assert_eq!(catalog.region_count(), 38);
    assert_eq!(catalog.get(4).unwrap().bytes.len(), 7664);
    assert_eq!(catalog.get(7).unwrap().bytes.len(), 12296);
    let images =
        Images::from_selected(&catalog, 3, Architecture::from_field_650(1).unwrap()).unwrap();
    assert_eq!(images.netlist_slot, 3);
    assert_eq!(images.fecs.instructions.region.bytes.len(), 29251);
    assert_eq!(images.fecs.instructions.rounded_bytes, 29252);
    assert_eq!(images.fecs.data.region.bytes.len(), 4940);
    assert_eq!(images.gpccs.instructions.region.bytes.len(), 14592);
    assert_eq!(images.gpccs.data.region.bytes.len(), 2372);
    assert_eq!(images.fecs.instructions.region.offset, 464);
    assert_eq!(images.fecs.data.region.offset, 29720);
    assert_eq!(images.gpccs.instructions.region.offset, 34664);
    assert_eq!(images.gpccs.data.region.offset, 49256);
    // A wrong ISA cannot fall back to the available Falcon images.
    assert!(matches!(
        Images::from_selected(&catalog, 3, Architecture::RiscV),
        Err(nv_rs_core::gpu::gr_images::Error::MissingRegion(0x3e))
    ));
    assert!(matches!(
        Images::from_selected(&catalog, 6, Architecture::Falcon),
        Err(nv_rs_core::gpu::gr_images::Error::Slot)
    ));
    assert!(Architecture::from_field_650(0).is_err());
}
#[test]
fn malformed_inputs_and_resource_budgets_are_bounded() {
    let bytes = artifact("gv100-netlist.bin");
    let required = Netlist::parse(&bytes, limits())
        .unwrap()
        .regions()
        .map(|r| r.offset as usize + r.bytes.len())
        .max()
        .unwrap();
    for length in [0, 1, 7, 8, 463, required - 1] {
        assert!(Netlist::parse(&bytes[..length], limits()).is_err());
    }
    // Unreferenced trailing alignment padding is not required by032983.
    assert!(Netlist::parse(&bytes[..required], limits()).is_ok());
    assert!(matches!(
        Netlist::parse(
            &bytes,
            Limits {
                max_bytes: bytes.len() - 1,
                max_regions: 64
            }
        ),
        Err(Error::Budget)
    ));
    assert!(matches!(
        Netlist::parse(
            &bytes,
            Limits {
                max_bytes: bytes.len(),
                max_regions: 37
            }
        ),
        Err(Error::Budget)
    ));
    for (offset, value) in [(4, u32::MAX), (12, u32::MAX), (16, u32::MAX)] {
        let mut invalid = bytes.clone();
        invalid[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
        assert!(Netlist::parse(&invalid, limits()).is_err());
    }
    let empty = [0; 8];
    let catalog = Netlist::parse(&empty, limits()).unwrap();
    assert_eq!(catalog.region_count(), 0);
    assert!(catalog.get(0).is_none());
}

#[test]
fn gm107_context_tables_require_complete_nonempty_records() {
    use nv_rs_core::gpu::gr_netlist::Gm107ContextTables;
    fn catalog(regions: &[(u32, u32)]) -> Vec<u8> {
        let header = 8 + regions.len() * 12;
        let mut bytes = vec![0; header];
        bytes[4..8].copy_from_slice(&(regions.len() as u32).to_le_bytes());
        for (i, &(id, size)) in regions.iter().enumerate() {
            let start = 8 + i * 12;
            let offset = bytes.len() as u32;
            for (field, value) in [id, size, offset].into_iter().enumerate() {
                let at = start + field * 4;
                bytes[at..at + 4].copy_from_slice(&value.to_le_bytes());
            }
            bytes.resize(bytes.len() + size as usize, 0);
        }
        bytes
    }
    for (input, valid) in [
        (vec![(4, 8), (5, 12), (7, 8)], true),
        (vec![(4, 8), (5, 12)], false),
        (vec![(4, 0), (5, 12), (7, 8)], false),
        (vec![(4, 8), (5, 13), (7, 8)], false),
        (vec![(4, 8), (5, 12), (7, 7)], false),
    ] {
        let bytes = catalog(&input);
        let parsed = Netlist::parse(&bytes, limits()).unwrap();
        assert_eq!(Gm107ContextTables::from_catalog(&parsed).is_some(), valid);
    }
}
