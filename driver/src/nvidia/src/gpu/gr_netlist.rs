//! Bounds-checked borrowed GR netlist catalog, matching original032983's
//! first matching id lookup. Decoding, selected-firmware provenance and Falcon
//! authentication remain separate. Header word0 is deliberately uninterpreted.
use super::firmware_pack::{self, Record};
use super::firmware_unpack::{self, Workspace};

#[derive(Clone, Copy)]
pub struct Limits {
    pub max_bytes: usize,
    pub max_regions: u32,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Header,
    Budget,
    RegionBounds,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Region<'a> {
    pub id: u32,
    pub offset: u32,
    pub bytes: &'a [u8],
}
pub struct Netlist<'a> {
    bytes: &'a [u8],
    count: u32,
}
fn word(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap())
}
impl<'a> Netlist<'a> {
    pub fn parse(bytes: &'a [u8], limits: Limits) -> Result<Self, Error> {
        if bytes.len() > limits.max_bytes {
            return Err(Error::Budget);
        }
        if bytes.len() < 8 {
            return Err(Error::Header);
        }
        let count = word(bytes, 4);
        if count > limits.max_regions {
            return Err(Error::Budget);
        }
        let header = (count as usize)
            .checked_mul(12)
            .and_then(|n| n.checked_add(8))
            .ok_or(Error::Header)?;
        if header > bytes.len() {
            return Err(Error::Header);
        }
        for index in 0..count as usize {
            let entry = 8 + index * 12;
            let size = word(bytes, entry + 4) as usize;
            let offset = word(bytes, entry + 8) as usize;
            if offset.checked_add(size).is_none_or(|end| end > bytes.len()) {
                return Err(Error::RegionBounds);
            }
        }
        Ok(Self { bytes, count })
    }
    pub fn header_word0(&self) -> u32 {
        word(self.bytes, 0)
    }
    pub fn region_count(&self) -> u32 {
        self.count
    }
    pub fn regions(&self) -> impl Iterator<Item = Region<'a>> + '_ {
        (0..self.count as usize).map(|index| {
            let entry = 8 + index * 12;
            let size = word(self.bytes, entry + 4) as usize;
            let offset = word(self.bytes, entry + 8);
            Region {
                id: word(self.bytes, entry),
                offset,
                bytes: &self.bytes[offset as usize..offset as usize + size],
            }
        })
    }
    /// Original032983 returns the first matching id, including duplicate ids.
    /// Absence corresponds to its executed0xffff status, not a null region.
    pub fn get(&self, id: u32) -> Option<Region<'a>> {
        self.regions().find(|region| region.id == id)
    }
}

/// Tables consumed between a GM107 FECS bind and save. Each record has a
/// fixed width in the selected firmware catalog.
#[derive(Clone, Copy)]
pub struct Gm107ContextTables<'a> {
    pub bundle: &'a [[u8; 8]],
    pub context: &'a [[u8; 12]],
    pub methods: &'a [[u8; 8]],
}

impl<'a> Gm107ContextTables<'a> {
    /// Emit the direct context writes from region 5 in firmware order.
    /// Each record contains a register offset, metadata, and its value.
    /// The caller supplies the device writer and owns its bounds checks.
    pub fn write_direct_context<E>(
        &self,
        mut write: impl FnMut(u32, u32) -> Result<(), E>,
    ) -> Result<(), E> {
        for record in self.context {
            write(word(record, 0), word(record, 8))?;
        }
        Ok(())
    }

    /// Submit the GM107 region-7 methods and the two 2D methods that follow
    /// the catalog on the M10. A changed data word must precede its command.
    pub fn write_m10_methods<E>(
        &self,
        mut write: impl FnMut(u32, u32) -> Result<(), E>,
    ) -> Result<(), E> {
        const METHOD_DATA: u32 = 0x40448c;
        const METHOD_COMMAND: u32 = 0x404488;
        let mut latched = None;
        for record in self.methods {
            let data = word(record, 4);
            if latched != Some(data) {
                write(METHOD_DATA, data)?;
                latched = Some(data);
            }
            write(METHOD_COMMAND, word(record, 0) | 0x8000_0000)?;
        }
        // The same-chip capture explicitly reloads zero for each final method.
        for command in [0x8d04_902d, 0x8d05_902d] {
            write(METHOD_DATA, 0)?;
            write(METHOD_COMMAND, command)?;
        }
        Ok(())
    }

    pub fn from_catalog(catalog: &Netlist<'a>) -> Option<Self> {
        fn records<'a, const N: usize>(catalog: &Netlist<'a>, id: u32) -> Option<&'a [[u8; N]]> {
            let (entries, tail) = catalog.get(id)?.bytes.as_chunks::<N>();
            (!entries.is_empty() && tail.is_empty()).then_some(entries)
        }
        Some(Self {
            bundle: records(catalog, 4)?,
            context: records(catalog, 5)?,
            methods: records(catalog, 7)?,
        })
    }
}

/// Why a packed catalog could not be turned into a parsed [`Netlist`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DecodeError {
    /// The packed bytes are not the declared raw-deflate stream.
    Unpack(firmware_unpack::Kind),
    /// The decoded bytes are not a catalog this parser accepts.
    Parse(Error),
    /// The output buffer is shorter than the record's declared decoded size.
    OutputTooSmall,
    /// The record does not declare a raw-deflate payload (flags bit 0 clear).
    NotDeflate,
    /// The record's declared decoded size exceeds the caller's byte budget.
    Budget,
}

/// Decode the GR netlist catalog of a chip from its packed container.
///
/// The container's record is found by the chip's descriptor address, so a
/// container of another chip is not mistaken for this one's. The catalog is
/// decoded with the production unpacker; the result borrows `output`, which
/// must outlive it.
pub fn prepare<'a>(
    pack: &super::firmware_pack::Pack<'a>,
    container: &super::firmware_pack::GrNetlistContainer,
    output: &'a mut [u8],
    workspace: &mut Workspace,
    limits: Limits,
    max_blocks: u32,
    max_symbols: u64,
) -> Result<Netlist<'a>, PrepareError> {
    let record = pack
        .gr_netlist(container)
        .ok_or(PrepareError::MissingRecord)?;
    decode(&record, output, workspace, limits, max_blocks, max_symbols)
        .map_err(PrepareError::Catalog)
}

/// Prepare a chip's GR netlist catalog from the bytes of its container.
///
/// This is the step the bring-up path runs on the container the firmware
/// loader hands it: the container is parsed, the chip's own record is found
/// by its descriptor address, and the catalog is decoded. A container of
/// another chip, a malformed container and a container whose payload does
/// not inflate are three distinct failures, and none of them yields a
/// catalog.
pub fn prepare_from_bytes<'a>(
    bytes: &'a [u8],
    container: &super::firmware_pack::GrNetlistContainer,
    output: &'a mut [u8],
    workspace: &mut Workspace,
    limits: Limits,
    max_blocks: u32,
    max_symbols: u64,
) -> Result<Netlist<'a>, PrepareError> {
    let pack = super::firmware_pack::Pack::parse(bytes).map_err(PrepareError::Container)?;
    prepare(
        &pack,
        container,
        output,
        workspace,
        limits,
        max_blocks,
        max_symbols,
    )
}

/// Decode one packed GR netlist catalog record and parse the result.
///
/// The record's stored bytes are the payload the original carries in its own
/// read-only data. Decoding them here with an independent raw-deflate
/// implementation establishes what those bytes contain; it does not establish
/// that `original017879` inflates this payload on GM107, nor that the payload
/// is authenticated, nor that the GPU is ready.
pub fn decode<'a>(
    record: &Record<'a>,
    output: &'a mut [u8],
    workspace: &mut Workspace,
    limits: Limits,
    max_blocks: u32,
    max_symbols: u64,
) -> Result<Netlist<'a>, DecodeError> {
    if record.header.flags & 1 == 0 {
        return Err(DecodeError::NotDeflate);
    }
    let size = record.header.decoded_size as usize;
    if size > limits.max_bytes {
        return Err(DecodeError::Budget);
    }
    let output = output.get_mut(..size).ok_or(DecodeError::OutputTooSmall)?;
    firmware_unpack::unpack(
        record.header,
        record.stored,
        output,
        workspace,
        firmware_unpack::Limits {
            max_output: size,
            max_blocks,
            max_symbols,
        },
    )
    .map_err(|failure| DecodeError::Unpack(failure.kind))?;
    Netlist::parse(output, limits).map_err(DecodeError::Parse)
}

/// Why a chip's GR netlist could not be prepared from its packed container.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PrepareError {
    /// The firmware loader did not return the container.
    Loader(LoadError),
    /// The container is not well formed.
    Container(firmware_pack::Error),
    /// The container carries no GR netlist record for the chip.
    MissingRecord,
    /// The catalog could not be decoded.
    Catalog(DecodeError),
    /// The catalog does not carry the Falcon images.
    NoImages,
    /// The continuation failed.
    Consumer(i32),
}

/// Why the firmware loader did not return a container.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LoadError {
    /// The loader did not return the file; the errno is the loader's.
    Request(i32),
    /// The file was returned but is not well formed.
    Format,
}

/// The firmware loader the preparation asks for a container.
pub trait ContainerLoader {
    /// The container's bytes, or the loader's error. The bytes stay valid
    /// until the next call, so the loader must keep what it returned.
    fn load(&mut self, container: &firmware_pack::GrNetlistContainer) -> Result<&[u8], LoadError>;
}

/// The work that follows the preparation.
///
/// The continuation is the handoff of the GR image: the images borrow the
/// decoded catalog, which is alive only while the preparation runs, so the
/// continuation copies what it needs out of them and hands the owner of the
/// copy to [`CatalogConsumer::upload`]. The owner is passed by value, so the
/// upload stage can keep it.
pub trait CatalogConsumer {
    /// The owner of the staged image.
    type Owner: super::gr_falcon_upload::ByteOwner;

    /// The continuation.
    ///
    /// The default implementation stages the image out of the decoded
    /// catalog and hands the owner of the copy to the upload stage.
    fn consume(&mut self, images: Option<&super::gr_images::Images<'_>>) -> Result<(), i32> {
        let Some(images) = images else {
            return self.no_container();
        };
        let Some(owner) = self.owner(super::gr_falcon_upload::Sizes {
            fecs_code: images.fecs.instructions.region.bytes.len(),
            fecs_data: images.fecs.data.region.bytes.len(),
            gpccs_code: images.gpccs.instructions.region.bytes.len(),
            gpccs_data: images.gpccs.data.region.bytes.len(),
        }) else {
            return Err(-12);
        };
        let staged = super::gr_falcon_upload::stage(images, owner).map_err(|_| -22)?;
        self.upload(staged)
    }

    /// Allocate the owner of the staged image for the given buffer sizes.
    fn owner(&mut self, sizes: super::gr_falcon_upload::Sizes) -> Option<Self::Owner>;

    /// The upload stage: the owner of the staged image is passed by value.
    ///
    /// The staged bytes are the four GR regions — the FECS and the GPCCS
    /// instruction and data words — copied out of the decoded catalog.
    /// Handing them over is not the same as uploading them: a stage that
    /// cannot upload them must say so.
    fn upload(&mut self, image: super::gr_falcon_upload::Staged<Self::Owner>) -> Result<(), i32>;

    /// The chip has no GR netlist container in this driver version.
    fn no_container(&mut self) -> Result<(), i32>;
}

/// Prepare the GR netlist catalog of a chip and run the continuation.
///
/// This is the whole of the GR netlist step of the bring-up path:
///
/// 1. A level below 3 does not touch the FECS at all, so it neither asks the
///    loader for a container nor runs the continuation.
/// 2. A chip without a container in this driver version keeps its own
///    behaviour: the continuation runs with no images.
/// 3. Otherwise the loader is asked for the chip's container. The container's
///    own record is found by the chip's descriptor address, so a container of
///    another chip is refused, and the catalog must inflate into a catalog
///    that carries the Falcon images.
/// 4. A container that is missing, malformed, of another chip or whose
///    payload does not inflate stops the path: the continuation is not run,
///    because the original's own precondition for the context-switch
///    firmware is that its image was loaded.
///
/// Preparing the catalog is not starting the firmware: the continuation is
/// what the caller does with the images.
pub fn prepare_catalog<L, C>(
    chip: super::legacy_hal::chip::ChipId,
    level: u32,
    loader: &mut L,
    output: &mut [u8],
    workspace: &mut Workspace,
    consumer: &mut C,
) -> Result<(), PrepareError>
where
    L: ContainerLoader,
    C: CatalogConsumer,
{
    use super::firmware_pack::gr_netlist_container;
    use super::gr_images::{Architecture, Images};
    if level < 3 {
        return Ok(());
    }
    let Some(container) = gr_netlist_container(chip) else {
        consumer.consume(None).map_err(PrepareError::Consumer)?;
        return Ok(());
    };
    let bytes = loader.load(&container).map_err(PrepareError::Loader)?;
    let limits = Limits {
        max_bytes: output.len(),
        max_regions: 4096,
    };
    let catalog = prepare_from_bytes(bytes, &container, output, workspace, limits, 4096, 1 << 24)?;
    let images = Images::from_selected(&catalog, 0, Architecture::Falcon)
        .map_err(|_| PrepareError::NoImages)?;
    consumer
        .consume(Some(&images))
        .map_err(PrepareError::Consumer)?;
    Ok(())
}
