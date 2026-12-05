//! The GM107 GR netlist catalog travels from the closed driver's read-only
//! data to this driver as one packed container record. These tests exercise
//! the production path end to end offline: container -> pack parser ->
//! raw-deflate unpacker -> catalog parser -> FECS/GPCCS image assignment.
//!
//! Nothing here selects a catalog for a chip, authenticates a payload or
//! touches hardware. The container's own descriptor key is not used for the
//! lookup: the GM107 container carries exactly one record, so it is read by
//! index until its descriptor address in the analysis database is resolved.

use nv_rs_core::gpu::{
    firmware_pack::{
        GrNetlistContainer, Pack, Record, GM107_GR_NETLIST, GV100_GR_NETLIST, MAGIC, VERSION,
    },
    firmware_unpack::Workspace,
    gr_falcon_upload::{ByteOwner, Sizes, Staged},
    gr_images::{Architecture, Images},
    gr_netlist::{self, CatalogConsumer, ContainerLoader, DecodeError, Limits, LoadError},
    legacy_hal::chip::ChipId,
};

/// Raw-deflate stream of stored (uncompressed) blocks. `BTYPE=00` is a
/// legal deflate block, so this needs no compressor and exercises the
/// production unpacker's stored-block path.
fn stored_deflate(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    for (index, chunk) in data.chunks(0xffff).enumerate() {
        let final_block = (index + 1) * 0xffff >= data.len();
        out.push(u8::from(final_block));
        out.extend_from_slice(&(chunk.len() as u16).to_le_bytes());
        out.extend_from_slice(&(!(chunk.len() as u16)).to_le_bytes());
        out.extend_from_slice(chunk);
    }
    out
}

/// One container record: descriptor, bundle, tag, sizes, flags, payload.
struct Row {
    descriptor: u32,
    decoded_size: u32,
    flags: u32,
    stored: Vec<u8>,
}

fn build_pack(rows: &[Row]) -> Vec<u8> {
    let table_end = 48 + 64 * rows.len();
    let mut bytes = Vec::new();
    bytes.extend_from_slice(&MAGIC);
    bytes.extend_from_slice(&VERSION.to_le_bytes());
    bytes.extend_from_slice(&(rows.len() as u32).to_le_bytes());
    bytes.extend_from_slice(&[0x5a; 32]);
    let mut payload = Vec::new();
    for row in rows {
        let offset = (table_end + payload.len()) as u32;
        for value in [
            row.descriptor,
            0,
            0,
            row.decoded_size,
            row.stored.len() as u32,
            row.flags,
            offset,
            0,
        ] {
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        bytes.extend_from_slice(&[0xa5; 32]);
        payload.extend_from_slice(&row.stored);
    }
    bytes.extend_from_slice(&payload);
    bytes
}

/// A catalog with the four region ids `gr_images` assigns for a Falcon:
/// FECS instructions 1, FECS data 0, GPCCS instructions 3, GPCCS data 2.
fn falcon_catalog() -> Vec<u8> {
    let blobs: [(u32, &[u8]); 4] = [
        (1, &[0xa1; 8]),
        (0, &[0xb2; 4]),
        (3, &[0xc3; 6]),
        (2, &[0xd4; 5]),
    ];
    let header = 8 + blobs.len() * 12;
    let mut bytes = Vec::new();
    bytes.extend_from_slice(&0u32.to_le_bytes());
    bytes.extend_from_slice(&(blobs.len() as u32).to_le_bytes());
    let mut payload = Vec::new();
    for (id, blob) in blobs {
        let offset = (header + payload.len()) as u32;
        bytes.extend_from_slice(&id.to_le_bytes());
        bytes.extend_from_slice(&(blob.len() as u32).to_le_bytes());
        bytes.extend_from_slice(&offset.to_le_bytes());
        payload.extend_from_slice(blob);
    }
    bytes.extend_from_slice(&payload);
    bytes
}

fn limits() -> Limits {
    Limits {
        max_bytes: 128 * 1024,
        max_regions: 64,
    }
}

#[test]
fn a_packed_catalog_round_trips_into_the_falcon_images() {
    let catalog = falcon_catalog();
    let stored = stored_deflate(&catalog);
    let bytes = build_pack(&[Row {
        descriptor: 0x1147e08,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored,
    }]);
    let pack = Pack::parse(&bytes).unwrap();
    assert_eq!(pack.len(), 1);
    let record: Record<'_> = pack.record(0).unwrap();
    // The GM107 descriptor address in the project's analysis database.
    assert_eq!(record.descriptor, 0x1147e08);
    assert_eq!(record.header.decoded_size as usize, catalog.len());
    assert_eq!(record.header.flags & 1, 1);

    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    let parsed = gr_netlist::decode(
        &record,
        &mut output,
        &mut workspace,
        limits(),
        4096,
        1 << 24,
    )
    .expect("catalog decodes");
    assert_eq!(parsed.region_count(), 4);
    assert_eq!(parsed.header_word0(), 0);

    // The region assignment of a Falcon owner650 state of 1.
    let images =
        Images::from_selected(&parsed, 0, Architecture::from_field_650(1).unwrap()).unwrap();
    assert_eq!(images.fecs.instructions.region.id, 1);
    assert_eq!(images.fecs.instructions.region.bytes, &[0xa1; 8]);
    assert_eq!(images.fecs.data.region.id, 0);
    assert_eq!(images.fecs.data.region.bytes, &[0xb2; 4]);
    assert_eq!(images.gpccs.instructions.region.id, 3);
    assert_eq!(images.gpccs.instructions.region.bytes, &[0xc3; 6]);
    assert_eq!(images.gpccs.data.region.id, 2);
    assert_eq!(images.gpccs.data.region.bytes, &[0xd4; 5]);
}

#[test]
fn an_over_budget_record_is_refused_before_the_destination_is_written() {
    let catalog = falcon_catalog();
    let stored = stored_deflate(&catalog);
    let bytes = build_pack(&[Row {
        descriptor: 0x1147e08,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored,
    }]);
    let pack = Pack::parse(&bytes).unwrap();
    let record = pack.record(0).unwrap();
    let mut output = vec![0xccu8; catalog.len()];
    let mut workspace = Workspace::new();
    let tight = Limits {
        max_bytes: 8,
        max_regions: 64,
    };
    assert!(matches!(
        gr_netlist::decode(&record, &mut output, &mut workspace, tight, 4096, 1 << 24),
        Err(DecodeError::Budget)
    ));
    assert!(output.iter().all(|byte| *byte == 0xcc));
}

#[test]
fn a_short_output_buffer_is_refused_and_a_non_deflate_record_is_rejected() {
    let catalog = falcon_catalog();
    let stored = stored_deflate(&catalog);
    let bytes = build_pack(&[Row {
        descriptor: 0x1147e08,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored,
    }]);
    let pack = Pack::parse(&bytes).unwrap();
    let record = pack.record(0).unwrap();
    let mut output = vec![0u8; catalog.len() - 1];
    let mut workspace = Workspace::new();
    assert!(matches!(
        gr_netlist::decode(
            &record,
            &mut output,
            &mut workspace,
            limits(),
            4096,
            1 << 24
        ),
        Err(DecodeError::OutputTooSmall)
    ));

    // A record whose flags clear bit 0 is not a raw-deflate payload.
    let plain = build_pack(&[Row {
        descriptor: 0x1147e08,
        decoded_size: catalog.len() as u32,
        flags: 0,
        stored: catalog.clone(),
    }]);
    let pack = Pack::parse(&plain).unwrap();
    let record = pack.record(0).unwrap();
    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    assert!(matches!(
        gr_netlist::decode(
            &record,
            &mut output,
            &mut workspace,
            limits(),
            4096,
            1 << 24
        ),
        Err(DecodeError::NotDeflate)
    ));
}

/// The container the extractor writes from the DKMS module. Run with
/// `NV_RS_GM107_FIRMWARE` pointing at that file.
#[test]
#[ignore = "requires the extracted GM107 firmware container"]
fn the_extracted_gm107_container_decodes_to_its_catalog() {
    let path = std::env::var_os("NV_RS_GM107_FIRMWARE").expect("extract the container first");
    let bytes = std::fs::read(path).unwrap();
    let pack = Pack::parse(&bytes).unwrap();
    assert_eq!(pack.len(), 1);
    // The record is found by its analysis-database descriptor address.
    let record = pack
        .descriptor(0x1147e08)
        .expect("the GM107 catalog record");
    assert_eq!(record.descriptor, 0x1147e08);
    // The catalog the 580.178.04 driver carries for GM107.
    assert_eq!(record.header.decoded_size, 71624);
    assert_eq!(record.header.flags & 1, 1);

    let mut output = vec![0u8; record.header.decoded_size as usize];
    let mut workspace = Workspace::new();
    let parsed = gr_netlist::decode(
        &record,
        &mut output,
        &mut workspace,
        limits(),
        4096,
        1 << 24,
    )
    .unwrap();
    assert_eq!(parsed.region_count(), 32);
    assert_eq!(parsed.header_word0(), 0);
    let ctx = gr_netlist::Gm107ContextTables::from_catalog(&parsed).unwrap();
    assert_eq!(
        (ctx.bundle.len(), ctx.context.len(), ctx.methods.len()),
        (923, 440, 1285)
    );
    // SHA-256 of contiguous address/value pairs in the original device trace.
    // The middle word in a region-5 record is firmware metadata.
    let mut direct = Vec::new();
    ctx.write_direct_context(|offset, value| {
        direct.extend_from_slice(&offset.to_le_bytes());
        direct.extend_from_slice(&value.to_le_bytes());
        Ok::<_, ()>(())
    })
    .unwrap();
    assert_eq!(
        sha256(&direct),
        "64a5b674752373c1d19efe5af54aeea567b6825fd3c323d4984b478796818a11"
    );
    assert_eq!(
        sha256(ctx.bundle.as_flattened()),
        "d24bc9f343d657df9dcda3c4f3d7deef38d93760a44a753299566d97415d025f"
    );
    assert_eq!(
        sha256(ctx.methods.as_flattened()),
        "2bf7211bb9d96839df345123da52bcef70dbff1473296e226d01c15b9535c83e"
    );
    // Every write to either method port from bind through save, in order,
    // including the latch updates and the two commands outside the catalog.
    let mut writes = Vec::new();
    ctx.write_m10_methods(|port, value| {
        writes.extend_from_slice(&port.to_le_bytes());
        writes.extend_from_slice(&value.to_le_bytes());
        Ok::<_, ()>(())
    })
    .unwrap();
    assert_eq!(writes.len(), 1507 * 8);
    assert_eq!(
        sha256(&writes),
        "f12e8f72907ac5dc78940b7aaedc0c11dbd75281ef98ebe72ce1320326cf1cf2"
    );
    use nv_rs_core::gpu::gr_golden::{self, Io};
    #[derive(Default)]
    struct BundleRecorder {
        writes: Vec<u8>,
        status_reads: usize,
        idle_checks: usize,
    }
    impl Io for BundleRecorder {
        fn write32(&mut self, port: u32, value: u32) {
            self.writes.extend_from_slice(&port.to_le_bytes());
            self.writes.extend_from_slice(&value.to_le_bytes());
        }
        fn read32(&mut self, port: u32) -> u32 {
            if port == gr_golden::GR_STATUS {
                self.status_reads += 1;
            } else if port == gr_golden::GR_CUR_CTX {
                self.idle_checks += 1;
            }
            0
        }
        fn delay_us(&mut self, _: u32) {
            panic!("ready device should not require another poll");
        }
    }
    let mut recorder = BundleRecorder::default();
    assert_eq!(
        gr_golden::replay_gm107_bundle(&mut recorder, &ctx),
        nv_rs_abi::NvStatus::OK
    );
    // Same-chip trace from broadcast enable through broadcast disable.
    assert_eq!(recorder.writes.len(), 1133 * 8);
    assert_eq!(
        sha256(&recorder.writes),
        "b6ee1e7a59b59c9d90ac6508e89649593c5c1400135d76575697c4464952ac1e"
    );
    assert_eq!(recorder.status_reads, 924);
    assert_eq!(recorder.idle_checks, 5);
    // Complete GR programming window, stock capture lines 704737..=708959.
    struct BoundRecorder(BundleRecorder);
    impl Io for BoundRecorder {
        fn write32(&mut self, reg: u32, value: u32) {
            self.0.write32(reg, value);
        }
        fn read32(&mut self, reg: u32) -> u32 {
            match reg {
                gr_golden::GR_CUR_CTX => 0x801ff560,
                gr_golden::FE_CTXSW_HALT_REG => 0x400,
                0x418c6c => 1,
                0x419c00 => 0x1a,
                0x4064c0 => 0x80400280,
                0x405800 => 0x0f8001bf,
                0x41be08 => 4,
                0x41980c => 0x10,
                0x418800 => 0x7006863a,
                0x41be10 => 0x0e3b8bc7,
                0x408804 => 0x40,
                gr_golden::PMC_ENABLE => 0xbc35f16d,
                _ => self.0.read32(reg),
            }
        }
        fn delay_us(&mut self, us: u32) {
            self.0.delay_us(us);
        }
    }
    let mut bound = BoundRecorder(BundleRecorder::default());
    let buffers = gr_golden::GlobalCtxBuffers {
        bundle_cb_va: 0x10001d000,
        bundle_cb_size: 0x3000,
        pagepool_va: 0x1000a0000,
        attrib_cb_va: 0x100200000,
        attrib_cb_size: 1635840,
    };
    let partitions =
        nv_rs_core::gpu::legacy_activation::Gm107Partitions::new(31, [21, 10]).unwrap();
    gr_golden::program_gm107_bound_context(&mut bound, 0x1ff560000, partitions, &buffers, &ctx)
        .unwrap();
    assert_eq!(bound.0.writes.len(), 3251 * 8);
    assert_eq!(
        sha256(&bound.0.writes),
        "b13fb96d19911f8deb10271d735774c1ffca3395fbf10242f950e0cffce090fd"
    );
    // The four regions a Falcon owner650 state of 1 selects.
    let images =
        Images::from_selected(&parsed, 0, Architecture::from_field_650(1).unwrap()).unwrap();
    assert_eq!(images.fecs.instructions.region.bytes.len(), 16212);
    assert_eq!(images.fecs.data.region.bytes.len(), 1944);
    assert_eq!(images.gpccs.instructions.region.bytes.len(), 9309);
    assert_eq!(images.gpccs.data.region.bytes.len(), 2044);
}

/// The container the bring-up path asks the firmware loader for, and the
/// descriptor its record is found by.
#[test]
fn the_gm107_container_is_the_one_the_bringup_path_selects() {
    use nv_rs_core::gpu::firmware_pack::{gr_netlist_container, GM107_GR_NETLIST};
    use nv_rs_core::gpu::legacy_hal::chip::ChipId;

    let container = gr_netlist_container(ChipId::Gm107).expect("the GM107 has a container");
    assert_eq!(container.file, b"nvidia-rs/580.178.04/gm107.fw\0");
    assert_eq!(container.descriptor, 0x1147e08);
    assert_eq!(container, GM107_GR_NETLIST);
    // The name is a C string: the loader takes it as one.
    assert_eq!(
        container.c_string(),
        Some(&b"nvidia-rs/580.178.04/gm107.fw\0"[..])
    );

    // No other chip of this ladder has a container, so none of them can be
    // given another chip's images.
    for chip in [ChipId::Gm108, ChipId::Gm200, ChipId::Gp100] {
        assert_eq!(gr_netlist_container(chip), None);
    }
}

/// The preparation the bring-up path runs on the container's bytes: parse the
/// container, find the chip's own record, decode the catalog.
///
/// The three failures are distinct: a container of another chip, a malformed
/// container and a container whose payload does not inflate. None of them
/// yields a catalog, so the caller refuses before it touches the FECS.
#[test]
fn the_preparation_the_bringup_path_runs_distinguishes_its_failures() {
    use nv_rs_core::gpu::firmware_pack::{GM107_GR_NETLIST, GV100_GR_NETLIST};
    use nv_rs_core::gpu::gr_netlist::{prepare_from_bytes, PrepareError};

    let catalog = falcon_catalog();
    let stored = stored_deflate(&catalog);
    let valid = build_pack(&[Row {
        descriptor: GM107_GR_NETLIST.descriptor,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored,
    }]);

    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    let parsed = prepare_from_bytes(
        &valid,
        &GM107_GR_NETLIST,
        &mut output,
        &mut workspace,
        limits(),
        4096,
        1 << 24,
    )
    .expect("the GM107 container prepares");
    assert_eq!(parsed.region_count(), 4);
    let images =
        Images::from_selected(&parsed, 0, Architecture::from_field_650(1).unwrap()).unwrap();
    assert_eq!(images.fecs.instructions.region.id, 1);
    assert_eq!(images.gpccs.data.region.id, 2);

    // A container of another chip: its record is not this chip's.
    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    assert!(matches!(
        prepare_from_bytes(
            &valid,
            &GV100_GR_NETLIST,
            &mut output,
            &mut workspace,
            limits(),
            4096,
            1 << 24,
        ),
        Err(PrepareError::MissingRecord)
    ));

    // A malformed container.
    let mut broken = valid.clone();
    broken[0] ^= 1;
    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    assert!(matches!(
        prepare_from_bytes(
            &broken,
            &GM107_GR_NETLIST,
            &mut output,
            &mut workspace,
            limits(),
            4096,
            1 << 24,
        ),
        Err(PrepareError::Container(_))
    ));

    // A container whose payload does not inflate: the record is found, the
    // catalog is not decoded.
    let truncated = build_pack(&[Row {
        descriptor: GM107_GR_NETLIST.descriptor,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored: stored_deflate(&catalog)[..4].to_vec(),
    }]);
    let mut output = vec![0u8; catalog.len()];
    let mut workspace = Workspace::new();
    assert!(matches!(
        prepare_from_bytes(
            &truncated,
            &GM107_GR_NETLIST,
            &mut output,
            &mut workspace,
            limits(),
            4096,
            1 << 24,
        ),
        Err(PrepareError::Catalog(_))
    ));
}

/// A loader that records what it was asked for and returns a prepared answer.
struct RecordingLoader {
    /// The container names it was asked for, in order.
    requested: Vec<Vec<u8>>,
    /// The answer: the container's bytes, or the loader's error.
    answer: Result<Vec<u8>, LoadError>,
}

impl ContainerLoader for RecordingLoader {
    fn load(&mut self, container: &GrNetlistContainer) -> Result<&[u8], LoadError> {
        self.requested.push(container.file.to_vec());
        match &self.answer {
            Ok(bytes) => Ok(bytes),
            Err(error) => Err(*error),
        }
    }
}

/// The test's owner of the staged image: the four region buffers.
struct VecOwner {
    fecs_code: Vec<u8>,
    fecs_data: Vec<u8>,
    gpccs_code: Vec<u8>,
    gpccs_data: Vec<u8>,
}

impl ByteOwner for VecOwner {
    fn fecs_code(&mut self) -> &mut [u8] {
        &mut self.fecs_code
    }

    fn fecs_data(&mut self) -> &mut [u8] {
        &mut self.fecs_data
    }

    fn gpccs_code(&mut self) -> &mut [u8] {
        &mut self.gpccs_code
    }

    fn gpccs_data(&mut self) -> &mut [u8] {
        &mut self.gpccs_data
    }
}

/// A consumer that records what it was given and keeps the staged image.
///
/// The continuation itself is the trait's default: it stages the image out
/// of the decoded catalog and hands the owner to the upload stage. This
/// consumer only records the hand-off and keeps what it was handed.
struct RecordingConsumer {
    /// The number of times the continuation ran.
    calls: usize,
    /// The sizes the owner was asked for.
    sizes: Option<Sizes>,
    /// Whether the continuation was given images.
    had_images: bool,
    /// The staged image the upload stage was handed, kept by the test.
    staged: Option<Staged<VecOwner>>,
    /// What the upload stage returns.
    upload_result: Result<(), i32>,
}

impl RecordingConsumer {
    fn new(upload_result: Result<(), i32>) -> Self {
        Self {
            calls: 0,
            sizes: None,
            had_images: false,
            staged: None,
            upload_result,
        }
    }
}

impl CatalogConsumer for RecordingConsumer {
    type Owner = VecOwner;

    fn owner(&mut self, sizes: Sizes) -> Option<VecOwner> {
        self.calls += 1;
        self.had_images = true;
        self.sizes = Some(sizes);
        Some(VecOwner {
            fecs_code: vec![0u8; sizes.fecs_code],
            fecs_data: vec![0u8; sizes.fecs_data],
            gpccs_code: vec![0u8; sizes.gpccs_code],
            gpccs_data: vec![0u8; sizes.gpccs_data],
        })
    }

    fn upload(&mut self, image: Staged<VecOwner>) -> Result<(), i32> {
        self.staged = Some(image);
        self.upload_result
    }

    fn no_container(&mut self) -> Result<(), i32> {
        self.calls += 1;
        self.had_images = false;
        Ok(())
    }
}

fn gm107_container_bytes() -> Vec<u8> {
    let catalog = falcon_catalog();
    build_pack(&[Row {
        descriptor: GM107_GR_NETLIST.descriptor,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored: stored_deflate(&catalog),
    }])
}

/// The orchestration the bring-up path runs: ask the loader for the chip's
/// container, decode its catalog and hand the Falcon images to the
/// continuation.
#[test]
fn the_bringup_orchestration_loads_the_gm107_container_and_stops_when_it_cannot() {
    use nv_rs_core::gpu::gr_netlist::{prepare_catalog, LoadError, PrepareError};

    let mut output = vec![0u8; 4096];
    let mut workspace = Workspace::new();

    // Below level 3 the FECS is not touched at all: nothing is loaded and
    // the continuation does not run.
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(gm107_container_bytes()),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    prepare_catalog(
        ChipId::Gm107,
        2,
        &mut loader,
        &mut output,
        &mut workspace,
        &mut consumer,
    )
    .expect("level 2 does not fail");
    assert!(loader.requested.is_empty());
    assert_eq!(consumer.calls, 0);

    // Level 3 asks the loader for the GM107 container and hands the images
    // to the continuation.
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(gm107_container_bytes()),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    prepare_catalog(
        ChipId::Gm107,
        3,
        &mut loader,
        &mut output,
        &mut workspace,
        &mut consumer,
    )
    .expect("the GM107 container prepares");
    assert_eq!(
        loader.requested,
        vec![b"nvidia-rs/580.178.04/gm107.fw\0".to_vec()]
    );
    assert_eq!(consumer.calls, 1);
    assert!(consumer.had_images);
    assert_eq!(
        consumer.sizes,
        Some(Sizes {
            fecs_code: 8,
            fecs_data: 4,
            gpccs_code: 6,
            gpccs_data: 5,
        })
    );

    // A container that is not installed: the continuation does not run.
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Err(LoadError::Request(-2)),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    assert!(matches!(
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        ),
        Err(PrepareError::Loader(LoadError::Request(-2)))
    ));
    assert_eq!(consumer.calls, 0);

    // A container that is installed but not well formed.
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Err(LoadError::Format),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    assert!(matches!(
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        ),
        Err(PrepareError::Loader(LoadError::Format))
    ));
    assert_eq!(consumer.calls, 0);

    // A container of another chip: its record is not this chip's.
    let catalog = falcon_catalog();
    let other = build_pack(&[Row {
        descriptor: GV100_GR_NETLIST.descriptor,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored: stored_deflate(&catalog),
    }]);
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(other),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    assert!(matches!(
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        ),
        Err(PrepareError::MissingRecord)
    ));
    assert_eq!(consumer.calls, 0);

    // A container whose payload does not inflate.
    let truncated = build_pack(&[Row {
        descriptor: GM107_GR_NETLIST.descriptor,
        decoded_size: catalog.len() as u32,
        flags: 1,
        stored: stored_deflate(&catalog)[..4].to_vec(),
    }]);
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(truncated),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    assert!(matches!(
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        ),
        Err(PrepareError::Catalog(_))
    ));
    assert_eq!(consumer.calls, 0);

    // A chip without a container keeps its own behaviour: nothing is loaded
    // and the continuation runs without images.
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(gm107_container_bytes()),
    };
    let mut consumer = RecordingConsumer::new(Ok(()));
    prepare_catalog(
        ChipId::Gm108,
        3,
        &mut loader,
        &mut output,
        &mut workspace,
        &mut consumer,
    )
    .expect("a chip without a container keeps its behaviour");
    assert!(loader.requested.is_empty());
    assert_eq!(consumer.calls, 1);
    assert!(!consumer.had_images);
}

/// The handoff: the staged image is copied out of the decoded catalog and
/// stays valid after that catalog is gone.
///
/// The owner of the staged bytes is handed to the upload stage by value, so
/// the upload stage can keep it. That is what makes the copy necessary: the
/// decoded catalog is alive only while the preparation runs.
#[test]
fn the_staged_image_outlives_the_decoded_catalog() {
    use nv_rs_core::gpu::gr_netlist::prepare_catalog;

    let mut consumer = RecordingConsumer::new(Ok(()));
    {
        let mut output = vec![0u8; 4096];
        let mut workspace = Workspace::new();
        let mut loader = RecordingLoader {
            requested: Vec::new(),
            answer: Ok(gm107_container_bytes()),
        };
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        )
        .expect("the GM107 container prepares");
    }
    // The decoded catalog and its workspace are gone; the staged image is
    // not.
    let staged = consumer
        .staged
        .expect("the upload stage was handed the image");
    assert_eq!(staged.sizes.fecs_code, 8);
    assert_eq!(staged.sizes.fecs_data, 4);
    assert_eq!(staged.sizes.gpccs_code, 6);
    assert_eq!(staged.sizes.gpccs_data, 5);
    assert_eq!(staged.owner.fecs_code, vec![0xa1u8; 8]);
    assert_eq!(staged.owner.fecs_data, vec![0xb2u8; 4]);
    assert_eq!(staged.owner.gpccs_code, vec![0xc3u8; 6]);
    assert_eq!(staged.owner.gpccs_data, vec![0xd4u8; 5]);
}

/// The upload stage that cannot upload says so, and the preparation reports
/// it: the caller stops before it touches the FECS.
#[test]
fn an_upload_that_is_unavailable_stops_the_preparation() {
    use nv_rs_core::gpu::gr_netlist::{prepare_catalog, PrepareError};

    let mut output = vec![0u8; 4096];
    let mut workspace = Workspace::new();
    let mut loader = RecordingLoader {
        requested: Vec::new(),
        answer: Ok(gm107_container_bytes()),
    };
    let mut consumer = RecordingConsumer::new(Err(-95));
    assert!(matches!(
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        ),
        Err(PrepareError::Consumer(-95))
    ));
    // The staged image was still handed over; only the upload refused.
    assert!(consumer.staged.is_some());
}

/// SHA-256 of a byte string, as a lower-case hexadecimal string.
///
/// The digests the test compares against are the ones
/// `reports/gm107-firmware-pack.json` records for the GM107 catalog's
/// regions.
fn sha256(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let mut message = data.to_vec();
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&((data.len() as u64) * 8).to_be_bytes());
    for block in message.as_chunks::<64>().0 {
        let mut w = [0u32; 64];
        for (index, word) in block.as_chunks::<4>().0.iter().enumerate() {
            w[index] = u32::from_be_bytes(*word);
        }
        for index in 16..64 {
            let s0 = w[index - 15].rotate_right(7)
                ^ w[index - 15].rotate_right(18)
                ^ (w[index - 15] >> 3);
            let s1 = w[index - 2].rotate_right(17)
                ^ w[index - 2].rotate_right(19)
                ^ (w[index - 2] >> 10);
            w[index] = w[index - 16]
                .wrapping_add(s0)
                .wrapping_add(w[index - 7])
                .wrapping_add(s1);
        }
        let mut h = state;
        for index in 0..64 {
            let s1 = h[4].rotate_right(6) ^ h[4].rotate_right(11) ^ h[4].rotate_right(25);
            let choose = (h[4] & h[5]) ^ (!h[4] & h[6]);
            let temp1 = h[7]
                .wrapping_add(s1)
                .wrapping_add(choose)
                .wrapping_add(K[index])
                .wrapping_add(w[index]);
            let s0 = h[0].rotate_right(2) ^ h[0].rotate_right(13) ^ h[0].rotate_right(22);
            let majority = (h[0] & h[1]) ^ (h[0] & h[2]) ^ (h[1] & h[2]);
            let temp2 = s0.wrapping_add(majority);
            h[7] = h[6];
            h[6] = h[5];
            h[5] = h[4];
            h[4] = h[3].wrapping_add(temp1);
            h[3] = h[2];
            h[2] = h[1];
            h[1] = h[0];
            h[0] = temp1.wrapping_add(temp2);
        }
        for (slot, value) in state.iter_mut().zip(h) {
            *slot = slot.wrapping_add(value);
        }
    }
    state
        .iter()
        .map(|word| format!("{word:08x}"))
        .collect::<Vec<String>>()
        .join("")
}

/// The extracted container, run through the production preparation with a
/// consumer that keeps the staged image.
///
/// The staged bytes are compared against the digests
/// `reports/gm107-firmware-pack.json` records for the GM107 catalog's four
/// Falcon regions, after the decoded catalog and the loader are gone.
#[test]
#[ignore = "requires the extracted GM107 firmware container"]
fn the_extracted_container_hands_over_the_fecs_image() {
    use nv_rs_core::gpu::gr_netlist::prepare_catalog;

    let path = std::env::var_os("NV_RS_GM107_FIRMWARE").expect("extract the container first");
    let bytes = std::fs::read(path).unwrap();

    // The preparation runs in its own scope: the decoded catalog and the
    // loader are dropped when it ends.
    let mut consumer = RecordingConsumer::new(Ok(()));
    {
        let mut output = vec![0u8; 71624];
        let mut workspace = Workspace::new();
        let mut loader = RecordingLoader {
            requested: Vec::new(),
            answer: Ok(bytes),
        };
        prepare_catalog(
            ChipId::Gm107,
            3,
            &mut loader,
            &mut output,
            &mut workspace,
            &mut consumer,
        )
        .expect("the GM107 container prepares");
    }

    let staged = consumer
        .staged
        .expect("the upload stage was handed the image");
    assert_eq!(staged.sizes.fecs_code, 16212);
    assert_eq!(staged.sizes.fecs_data, 1944);
    assert_eq!(staged.sizes.gpccs_code, 9309);
    assert_eq!(staged.sizes.gpccs_data, 2044);
    assert_eq!(
        sha256(&staged.owner.fecs_code),
        "bedd215f2dfd698c121559e52ed8a3f492ba5a7074614869adb0c2a9e29a5f1e"
    );
    assert_eq!(
        sha256(&staged.owner.fecs_data),
        "eee94d6fda1823f9b669fbba5679a21213ff4af38c919da3a4fe4757a7f0101b"
    );
    assert_eq!(
        sha256(&staged.owner.gpccs_code),
        "c4086994e68b42a6dbc611b6bba8576f0e9f07006290aa1b2b5df3a933ee9100"
    );
    assert_eq!(
        sha256(&staged.owner.gpccs_data),
        "a8d30c5cb5f864a85de6b5d6e9abed48b6b2d9a5101480a98d381cd7d2fb0ff5"
    );
}

#[test]
fn gm107_direct_context_stops_at_the_failed_write() {
    let records = [[0; 12]; 3];
    let tables = gr_netlist::Gm107ContextTables {
        context: &records,
        bundle: &[],
        methods: &[],
    };
    let mut writes = 0;
    let result = tables.write_direct_context(|_, _| {
        writes += 1;
        if writes == 2 {
            Err("write failed")
        } else {
            Ok(())
        }
    });
    assert_eq!(result, Err("write failed"));
    assert_eq!(writes, 2);
}
