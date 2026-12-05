## Physical launch comparison on 0000:44:00.0

Stock trial 20261204-151529-3726316 and standalone trial 20261204-151657-3727484 ran the identical SM50 cubin, native-hello-words client, seed 8675309 and read-only sampler in the one-chip guest. Driver revision 6a91ef8. Each sample brackets PUT, GET and FETCH with two reads of the loaded channel. The low twelve bits of a valid CHANNEL identify the hardware channel within that run.

| Driver and PBDMA | Channel | PUT / GET / FETCH immediately before launch | Immediately after launch |
|---|---:|---|---|
| Stock unit 0 | 8 | 37 / 37 / 37 | 38 / 38 / 38 |
| Stock unit 1 | 16 | 59 / 59 / 59 | 59 / 59 / 59 |
| Standalone unit 0 | 0 | 2 / 1 / 2 | 2 / 1 / 2 |
| Standalone unit 1 | 8 | 3 / 2 / 3 | 3 / 2 / 3 |

Pointer values are hexadecimal. Both standalone queues already showed the same backlog immediately after context creation. Stock returned 64/64. Standalone returned 64 zero words, with 0 matches. CUDA free, module unload and context destroy returned success. Private runtime teardown returned -16 and module removal was refused. The host reacquired the card and the upstream fatal PCI error total remained two.

A separate standalone capture (20261204-151950-3729464) found a pending GEQUAL semaphore acquisition on unit 1, address 0x20258fff0, payload 7 (state 0x81004), while unit 0 retained a valid cached graphics method entry (raw 0x80010249, data 0x14033). The pending acquire alone does not identify its producer.

### Graphics FIFO correction, driver 6baa119

The physical stock trace L304296 writes 0x10001 to 0x400500 before allowing runnable channels. The API sampler on the stock control 152349 read 0x10001, and standalone 152510 read zero. Restoring the write in the GM107 setup and preserving its initial value for idle restoration passed the 37 validation steps. Module SHA-256 was 23d4121b2dcfca5e34892f886edb8e5f1e32179f863cce7693df03fd32d14afb.

Corrected trial 153606 read 0x10001. Unit 0 CHID 0 reached PUT/GET/FETCH 0xa/9/0xa, with a pending GEQUAL for payload 0x41 at GPU VA 0x20258ff70. Unit 1 CHID 8 stayed at 3/2/3, pending GEQUAL for 7 at 0x20258fff0. Both states were present after context creation and held across launch. All 64 words were zero. At client exit every sampled instance pointer was unbound; unit 1 still showed channel 8 valid and channel 8 status 0x11000000, while GR no longer had a valid current context. Private stop returned -16 and module removal was refused. Host restoration passed, fatal PCI error count stayed at two.

### Where the completion chain stops

In paired runs 153911 (stock) and 154036 (standalone with the GR FIFO open), the client observer verified the three synthetic workload mappings in its own process before reading them. The first seven graphics pushbuffers matched stock byte for byte. They issued B0C0 REPORT_SEMAPHORE releases of payloads 1 through 7 to 0x20258fff0. The standalone CPU read zero there at all six boundaries; stock went from 0x33 after context to 0x38 after launch. The other semaphore at 0x20258ff70 remained at 1 under standalone. This explains both outstanding GEQUAL waits. It does not establish whether a particular graphics release was lost before address translation or during writeback.

### Framebuffer partitions and queue identity

Trial 155605 on c8acc61 brought three partition readbacks into agreement with the stock capture. Registers 0x4188ac, 0x408850 and 0x408958 reported 2, 2 and 0x32 respectively. Graphics GET stayed at 9 and neither observed semaphore advanced. The 64-word comparison, retained channel and busy teardown reproduced. Host restoration passed.

MiniMax identified two competing scheduler encodings across branches. Linux Nouveau's chip-specific GM107 channel writer uses the CHID and instance page, and selects a group writer with the same field positions as this branch. Before changing the encoder, correlate the submitted USERD with the loaded CHID, instance, RAMFC and raw runlist words under both drivers. The logical graphics and copy channels use different numeric IDs between runs. [GM107 channel writer](https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/nouveau/nvkm/engine/fifo/gm107.c) and [group writer](https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/nouveau/nvkm/engine/fifo/gk110.c).
