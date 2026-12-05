# GM107 channel allocation checkpoint

An earlier standalone run reached channel allocation (class 0xa16f) after CUDA initialization and channel-group creation. The launcher stopped before kernel launch. No output words or successful context teardown were verified.

The archived stock MMIO trace contains one captured instance image with the same ring address (0x200000000) and entry count (1024) as the standalone request. The trace also contains a 1 MiB BAR1 mapping corresponding to the programmed USERD base. The two runs used the same physical chip. Matching ring geometry associates the captures but does not establish identical object lifetimes or physical addresses.

To regenerate the receipt, run the following from the repository root with the archived trace as the first argument.

```sh
python3 evidence/2026-12-03-m10-gpfifo/correlate.py "$TRACE" \
  evidence/2026-12-03-m10-channel-group/standalone-after.json > /tmp/m10-stock-instance.json
diff -u evidence/2026-12-03-m10-gpfifo/stock-instance.json /tmp/m10-stock-instance.json
```

The recorded VRAM and BAR addresses belong to that stock run. The standalone allocator must supply addresses from its own allocations.

### Standalone M10 progress · December 4

```mermaid
flowchart TD
    A["Verified on one M10 · Memory trained, CUDA initialized"]
    A --> B["Verified · Firmware saved a context, compute and copy channels allocated"]
    B --> C["Reached · CUDA accepted a kernel launch"]
    C --> D["Earlier completed readback · 0 of 64 kernel words matched"]
    B --> E["Earliest observed failure · Before launch, upload and fill each read back 64 zeros"]
    E --> F["Verified · Client publishes queue entries; consumed positions remain zero"]
    F --> G["Verified · All 12 channels report enabled with the corrected command"]
    G --> K["Measured · Runlists report 9 and 4 entries; both copy-engine enable bits remain clear"]
    K --> L["Next · Reproduce CE0 and CE2 initialization, then retest data transfers"]
    E -.-> H["Acceptance · Both transfer patterns match, then 64 kernel words match and cleanup finishes"]
    H -.-> I["Two chips · Verify direct peer transfer with real data"]
    H -.-> J["Under load · Verify clock changes and compare throughput"]
```

Trial `20261204-111519-3441961` exercised the scheduler observer at `519034f` after 37 preflight checks. Across [25 standalone polls](standalone-scheduler-state.json), runlists 0 and 4 reported 9 and 4 entries with the pending bit clear. The scheduling-disable register and PFIFO interrupt status were zero. Neither count indicates which command the chip fetched. Offline disassembly of 580.178.04 routine `_nv028191rm` confirmed the indexed register address and its bit-20 pending check.

The [board's topology and stock transactions](copy-engine-state.json) associate CE0 with runlist 4 and PMC bit 6, and CE2 with runlist 0 and PMC bit 21. Stock enabled them in that order and later cleared the bits in reverse order. Both bits were clear in every standalone poll. The topology decoding follows the [Linux Nouveau GK104-family parser](https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/nouveau/nvkm/subdev/top/gk104.c). Stock also read and wrote each engine's offset 0xf10 immediately after its enable. The [CUDA client](standalone-scheduler-client.log) read back 64 zeros after upload and timed out on the download after fill before kernel launch. Host restoration and both services passed. The next experiment concerns copy-engine initialization; the register discrepancy alone does not establish whether fixing it will restore data transfer.

Trial `20261204-102751-3388898` checked the channel-enable command in build `77e2934` after 37 validation checks. The [original handler replay](original-channel-enable.json) resolved GM107 KernelFifo slot +0x2d0 to _nv040207rm and reproduced all 17 captured off-to-on transitions. The previous helper reproduced _nv027818rm, which writes a different command. The [one-chip hardware measurements](standalone-channel-enable.json) show that all 12 channel status registers read 0x11000001 immediately after enabling. In 25 polls all 12 consumed positions remained zero, while the busiest graphics and copy submitted positions reached 57 and 91. The [client](standalone-enable-client.log) returned 64 zeros on the upload check, then timed out on the fill download before kernel launch. Host restoration and service health checks passed. The earlier kernel-output count in the diagram belongs to a different run.

The [stock runlist entries](stock-runlist-submits.json) immediately before the 27 submit-register writes distinguish the two hardware queues. Every populated graphics list (runlist 0) included group headers. Every populated copy list (runlist 4) contained channel entries alone. Run `python3 check_runlist_submits.py /path/to/stock-guest-mmio.trace` in this directory to reproduce the receipt. The Rust builder had emitted a group header on both. Build `5e0ae57` checks the graphics runlist reported by the M10 before emitting a header. This comparison covers the list layout in the recorded workload. Queue consumption and correct data require separate hardware checks.

Trial `20261204-101334-3366069` tested build `5e0ae57` on the isolated M10 after 37 validation checks. The [CUDA client transcript](standalone-copy-runlist.log) shows that upload and fill each read back 64 zeros. Kernel launch and synchronization returned success. The final download did not return before timeout, so this trial produced no kernel-output comparison. Host restoration passed, the P40 service was active and the dashboard health check passed. The [original GM107 selector](original-runlist-selector.json) independently confirmed the queue-selection rule with both real and substituted graphics queue IDs. Correcting the runlist headers alone did not restore the data path.

Trial `20261204-102057-3377718` ran build `2b9866c` after 37 validation checks. In [25 hardware samples](standalone-queue-positions.jsonl), the submitted index on copy channel 8 (runlist 4) advanced from 1 to 91. On graphics channel 0 it advanced from 1 to 57. The consumed index was zero in all 300 observations across all 12 channels. The reads used the two adjacent USERD words in the verified channel slab. In the [stock teardown samples](stock-queue-positions.json), the comparable busy copy and graphics channels showed 88/88 and 51/51. Stock and standalone channel IDs differ. The pre-launch upload read back 64 zeros, then the download after fill timed out before kernel launch. The trial restores the host chip and both services. The next hardware distinction is whether FIFO selected a scheduled channel and fetched its ring, or whether hardware consumed entries without updating the observed USERD slot.

The [TLB observation trial](standalone-tlb-poll.json) recorded status 0x00208000 from the GM107 invalidate poll. The diagnostic reused the final register read and recorded the first occurrence of each outcome; the guest log contained only the acknowledged outcome. In the [archived stock capture](stock-tlb-triggers.json), each of 128 directory-specific triggers was immediately followed by the same status. The standalone requested an all-directory invalidation. The matching acknowledgement establishes neither page-table contents nor copy completion. All 64 words were zero after upload and again after a device fill. The guest timed out after entering kernel synchronization; host restoration succeeded. The next distinction is whether a copy command reached the hardware queue and whether its source and destination translated to the intended allocations.

Trial `20261204-095622-3340779` isolated a [pre-launch data transfer failure](prelaunch-copy.log). The client uploaded 64 distinct words (0x12345600 through 0x1234563f), initialized the host destination to 0xb4b4b4b4, then downloaded from the same GPU allocation. Both API calls returned zero status. Each host word changed to zero, and none matched the source. The guest timed out during the next download after a device fill. This run never entered kernel launch. The result rules out an untouched host destination and localizes the first observable failure to the upload/download round trip. The trace does not determine which direction or backing memory caused it.

Two phase-logged runs recorded successful CUDA context creation, launch, synchronization and device-to-host copy. In trial `20261204-095300-3338155` the [client captured all 64 host words before cleanup](standalone-readback.log). The [independent comparison](check_readback.py) found **0 of 64 matched** for seed 8675309. All host words were zero. The expected first word was 0x00845fed. The host buffer began zeroed, so the trace cannot distinguish a missing copy from zero device data. The last recorded call was entry to memory free. In the preceding trial (`20261204-095036-3336409`), memory free returned success and module unload was the last entry. Neither trial verified context destruction. The host restored the same physical M10 and the prior board image after both runs.

In the [one-chip CUDA-limit trial](cuda-limit-hardware.json), control 0x801909 accepted the acquisition with reply byte 01. The original replay's outer control likewise succeeds when the underlying policy apply returns 0x56. The standalone change accounts for the vote without changing clocks. Twelve channel registrations and 26 external memory mappings succeeded. After the first successful limit request, CUDA allocated another class 0x40 object and made two more mappings than in the preceding trial. All 27 interrupt polls saw the bus fault. The guest timed out before the client printed a CUDA result. Zero kernel words were verified, and guest module unload was unconfirmed. The host restored its driver and the prior board image. The P40 and dashboard services reported active afterward.

The [instrumented one-chip trial](bus-onset-trial.json) sampled the same fault after the initial engine enable and before the board reset, then at four more checkpoints through memory training and graphics enable. The samples establish when the fault was visible. Its producer and its relationship to CUDA status 801 remain open. The [additional board routine](post-memory-replay.json) matched 232 consecutive archived accesses. Both the original and extended board images also passed the Rust interpreter's private trace test (1,555 and 1,787 accesses respectively).

The [extended board hardware trial](post-memory-hardware.json) ran on the same M10 after 37 preflight checks and a 60-second quiet interval. The final board instruction advanced from ROM offset 0xd8a4 to 0xe3b4. Both partitions reported 4,096 MiB and the scratch test passed. The same fault was visible at all five checkpoints. Context creation again returned 801 before launch. The guest module unloaded and the original host binding and staged board image were restored. Idle release still returned busy. Decoding all six calls in this ROM's startup script confirms the remaining three callees immediately return. This establishes coverage of this script only.

In the [acknowledgement trial](bus-service-trials.json), the M10 recorded a PRIVRING write fault at 0x10eb14 with payload 0x80000099. The [archived original driver](stock-bus-fault-service.json) encountered the same address and status with payload 0x8000009c. On the standalone build `d255cb9`, every one of 25 calls cleared both interrupt leaves to zero and returned success. The same event was pending again on each following poll. The guest hit its timeout before CUDA returned, and module unload and context destruction were unverified. The host recovered the chip. The repeated acknowledgement was removed from the branch pending diagnosis of the producer. The producer may be internal to the GPU; this trace does not establish its identity or the cause of the issue.

The [paired one-chip interrupt trials](interrupt-poll-comparison.json) identify 24 successful UVM external allocation mappings on CUDA's main thread. In trial `20261204-085146-3230115`, all 22 interrupt polls read 0x10000000 in the stall status and zero in non-stall status. This identifies a persistent bus source. The source and the final CUDA error occurred in the same trial; causality still needs a targeted test. The [GM107 device definition](https://github.com/torvalds/linux/blob/v6.12/drivers/gpu/drm/nouveau/nvkm/engine/device/base.c) selects the [GK20A interrupt controller](https://github.com/torvalds/linux/blob/v6.12/drivers/gpu/drm/nouveau/nvkm/subdev/mc/gk20a.c), which uses the [GK104 source table](https://github.com/torvalds/linux/blob/v6.12/drivers/gpu/drm/nouveau/nvkm/subdev/mc/gk104.c).

The [offline comparison of later controls](context-control-replay.json) reproduces two differences using the original RM binary and the captured M10 topology. Interrupt servicing (0x20801702) read offsets 0 and 0x108 and returned success for this snapshot. The CUDA clock-limit control (0x801909) accepted two acquires and two releases, then returned 0x3f on an unmatched release. The standalone trial rejected the first acquire. Both the performance-boost and debugger replays lack sufficient runtime state to establish their expected replies. Reproduce with the class-list replay command, adding `--command 0x801909 --context-controls /tmp/cuda-limit.json` or substituting `0x20801702`. Neither offline result identifies the cause of CUDA status 801 by itself.

The [two-client original-RM replay](cuda-limit-two-clients.json) followed device control 0x801909 through 12 requests and one device free. Each device handle has its own acquisition count. KernelPerf has a shared count of devices holding the limit. A second client's unmatched release returned 0x3f while the first still held it. Freeing a device with two acquisitions dropped its one shared vote. The standalone dispatch reaches a GV100-only guard before its existing handler, and that handler stores a single counter in GPU properties. Moving the handler above the guard alone would allow one client to release another's vote. The original's policy transition is also conditional on performance state. The replay used the archived M10 fixture with engine load disabled and does not measure changes to physical clocks.

At 08:35 Central on December 4, the standalone M10 used a 40-bit streaming DMA mask. All twelve registrations succeeded, the earlier pinned-page rejection disappeared, and CUDA reached later debugger and performance controls. Context creation returned 801. The trace records multiple unsupported replies and does not isolate the one that determined the CUDA result. Zero kernel words were verified. The chip returned to the original host driver. [Hardware receipt](streaming-mask-trial.json).

On December 4 at 08:22 Central, revision `6fc9e6c` passed all 37 preflight checks and ran on the same isolated M10. The previous build advertised 116 KiB for a 1,756 KiB channel resource. With the corrected size, CUDA requested 1,760 KiB for eight channels. Those and the four zero-length registrations all succeeded. UVM then returned invalid argument on external allocation mapping (command 0x21, status 0x1f). Context creation returned CUDA status 1 before kernel launch. The module unloaded and the chip returned to its host driver. Idle release still returned busy. [Before and after hardware measurements](channel-window-comparison.json).

Trial `20261204-082942-3199027` located the failure on page zero of a 256-page user-pinned allocation. The effective device mask was 32 bits. Linux returned a mapping requiring synchronization, and the driver rejected it before publishing that page. CUDA stopped in context creation. [Pinned-page diagnostic](external-map-pinned-pages.json).

The [preceding trial](standalone-maxwell-copy-allocation.json) had stopped at copy-engine allocation. The earlier checkpoints below document how the driver reached that point.


On commit `8fe65dc`, the one-chip trial allocated the channel and then requested a Maxwell compute object on that channel. The compute allocation returned `0x56` and context creation returned 801. Zero output words were verified. The runner recorded module removal and restoration of the chip. The clean-unload marker was absent. [Trial record](standalone-compute-request.json).

The instrumented repeat on `17ad142` confirmed the actual Linux page mapping succeeded (4096 bytes, return code 0). The compute-child allocation again returned `0x56`. Source inspection found the Maxwell class in the resource descriptor table, but absent from the constructor dispatch in `rmapi/gpu.rs`. Separately, `activate_legacy` in `kernel/rmapi_engine.rs` clears the context image it reserves. This run did not establish that a usable graphics-engine context exists. [Repeat trial](standalone-compute-repeat.json).

The [compute-parameter trial](compute-params.json) observed a non-null allocation parameter pointer and captured its 16 bytes. The original RM in the offline fixture reached the graphics constructor with those exact bytes and returned invalid state (`0x40`, diagnostic `Ac1`). The standalone hardware trial stopped earlier with unsupported class (`0x56`). The fixture lacks a ready graphics-engine context. Its result does not establish the correct reply on initialized hardware. To reproduce the offline comparison, pass the receipt's `params_hex` to `tools/check_gm107_implicit_userd.py --compute-params HEX` with the same archived inputs documented below.

The [archived M10 bind/save interval](original-golden-netlist.json) contains a single adjacent FECS bind (method 3) and golden save (method 9). The mailbox reads reached 0x10 and 1 respectively. All 440 direct context entries appear in order among other BAR0 writes. All 923 latched bundle address/value pairs match the firmware sequence exactly. All 1,285 firmware method pairs precede two additional commands. This comparison covers command traffic and acknowledgements. It does not reconstruct channel memory or prove standalone execution. Reproduce it with `tools/check_gm107_golden_trace.py MODULE TRACE GUEST_PCI_RESOURCES`.

On `a958744`, all 37 build and preflight checks passed. The [one-chip test](standalone-compute-constructor.json) allocated its channel and reached the GM107 compute constructor. It returned invalid state (`0x40`) while the per-group context was unavailable. CUDA returned 401 from context creation. Zero kernel output words were verified. The runner removed the module and restored the device. Its clean-unload marker was absent. The regression on a simulated graphics provider separately checks refusal, retry with the same handle and successful child destruction.

The reference saved a 108,800-byte image. The captured bundle registers agree on a 12,288-byte buffer. Three attribute registers agree on one virtual base. The [trace checker](../../tools/check_gm107_golden_trace.py) decodes the run-specific GPU virtual addresses independently of driver VRAM placement. The GM107 backing planner sizes the bundle and page pool from the [GM107 Nouveau profile](https://github.com/torvalds/linux/blob/v6.12/drivers/gpu/drm/nouveau/nvkm/engine/gr/ctxgm107.c) and the attributes from the active TPC count using the [shared sizing function](https://github.com/torvalds/linux/blob/v6.12/drivers/gpu/drm/nouveau/nvkm/engine/gr/ctxgf100.c). The trace confirms the bundle size. The page-pool and attribute allocation sizes come from that public implementation.

At runtime on the isolated M10, the standalone driver retained all three tables from its installed firmware. It reported 923 bundle records, 440 direct context records and 1,285 method records. These counts agree with the independently decoded archive. The compute call still returned invalid state before kernel launch. [Live catalog receipt](standalone-context-tables.json).

Trial `20261204-005240-2722378` measured the same 108,800-byte context size as stock, found five active TPCs and reserved 1,635,840 bytes of attribute storage. Both scratch-page markers matched, and the subsequent scan reported 1,024 cleared words. CUDA stopped at context creation, so no kernel output words were read. The serial log records successful GM107 runtime release on the same guest device before module removal. Older receipts also carry a false `clean_unload_marker` field because that field searches for the GV100-specific unload operation. The new runner reports GM107 runtime release separately. CUDA context destruction requires a successful context creation and a later successful destruction call. [Live backing and release receipt](standalone-context-backing.json).

The later full-destination readback build (`ffc7b49`) passed all 37 preflight checks. Its runner completed the quiet interval and then declined to start the guest because the authorized recovery window no longer covered both execution and restoration. No live destination readback or CUDA result is recorded for that build. The device remained bound to its original host driver.

Offline, the Rust firmware bind and golden-save routines consumed the M10's [captured handshake transactions](original-fecs-bind-save.txt) exactly, including the four intermediate mailbox reads before save completion. The fixture contains the BAR0 transactions at lines 704634–704637 and 709142–709149 of the archived trace, with addresses expressed as offsets from the guest's BAR0 base. Run `cargo test --locked -p nv-rs-core --test gm107_fecs_handshake`. This tests the two helper routines separately from the intervening initialization and the hardware's output image. The firmware-pack test also compares digests of the three Rust-decoded command streams with contiguous command sequences observed in that interval.

Trial 20261203-232923-2562630 allocated the full root and two leaf tables. Mapping the shared command ring then required a DMA synchronization step, which the driver rejected. The CPU page was above 4 GiB and the device had a 32-bit DMA mask. Context creation stopped before the channel request. [Hardware receipt](standalone-dma-window.json).

Trial 20261203-233754-2575685 allocated the command channel with status 0. Both directory pointer words were read back and the subsequent channel-list control succeeded. The next control, 0xd01, returned 0x56 for the channel handle. CUDA returned 801 during context creation. [Hardware receipt](standalone-dma32-ring.json).

Trial 20261203-234504-2588005 returned the same 12 bytes as the original-driver replay for the channel address-space query. Context creation still returned 801. The client observer recorded no later control or class allocation. [Hardware receipt](standalone-channel-address.json).

Trial 20261203-235016-2597866 recorded the refused map of the same channel handle at offset zero, length 512 bytes, status 0x56. The current map handler only supports memory objects. The kernel never launched and the runner restored the chip. [Map trace](standalone-channel-map.json).

Trial 20261203-235617-2608206 identified the parent as the CUDA subdevice (class 0x2080) and recorded input flags of zero. The offline replay tried device and subdevice parents, control and device files, and four flag combinations. All 16 returned INVALID_BASE. The inherited memory fixture omits the original BAR1 address space, so these results cannot verify the successful hardware mapping. The standalone slot-layout regression checks the VRAM and BAR1 offsets for all 2,048 slots. [Live input](standalone-channel-map-input.json) and [offline replay matrix](original-channel-map-limits.json).

Trial 20261204-000932-2636198 cleared the entire private 1 MiB USERD slab and checked every byte through BAR1 before enabling FIFO access. The returned byte count was 0x100000. The channel allocation succeeded. The user mapping remained unsupported and CUDA stopped at context creation. An offline owner-lifetime test separately verified slot and page exclusion until the last mapped-file reference is released. [Hardware receipt](standalone-channel-slab-clear.json).

In the original-driver replay, changing only the number of page-directory entries from 512 to 8,192 changed registration from invalid argument (0x1f) to success. The full-size fixture then completed channel allocation and release. [Original-driver results](original-implicit-userd.json).

On the same M10, trial `20261203-222731-2473654` reached the new Rust constructor. The class stayed `0xa16f`, but the allocation result changed from unsupported (`0x56`) to invalid state (`0x40`). The constructor recorded 512 directory entries. The native UVM path allocated a single 4 KiB root and registered 512 entries. This M10 uses a two-level Maxwell format with an 8,192-entry (64 KiB) root. Correcting the registration count alone would let the GPU read beyond the allocation. The root, leaf tables and the addresses they publish must all use the Maxwell format. CUDA stopped at context creation (401), before any kernel output or CUDA context teardown. The guest removed the module and the host recovered the device. The separate clean-unload marker was absent. [Paired hardware receipts](standalone-channel-constructor.json).

### Replaying the captured group and channel with the original driver offline

The captured group identifies VA space `0x5c000005`. The 368-byte channel request specifies 1024 entries. Both replays consume the actual allocation bytes. In the [first run](original-directory-empty.json), the original constructor looked up the externally owned space's page directory, received NULL and returned invalid state (`0x40`). In the [second run](original-directory-registered.json), the original RM accepted a synthetic coherent system-memory directory with 8192 entries. The constructor found it and proceeded to a later missing fixture object in `_nv043696rm`. This establishes an object dependency in the original code. Neither run establishes a working channel or verifies a hardware address.

To reproduce, set `NVDRIVER_ORIGINAL_BINARY` to the original 580.178.04 object, `M10_MMIO_DIR` to the directory containing the archived trace and PCI resources, and `M10_PCI_HEADER` to the archived PCI header. With the repository's Unicorn and ELF tooling:

```sh
python3 tools/check_gm107_channel_directory.py
python3 tools/check_gm107_channel_directory.py --register
```

The emulator uses fixtures for unobserved register reads and OS services. The two runs above omit backing objects for the ring and notifier. The standalone's physical failure remains the earlier unsupported class.

In the follow-up one-chip trial `20261203-213209-2360721`, the standalone launcher reached the same channel request. Its ring backing was a 1.5 MiB system-memory object, the next allocation was 36 MiB and the notifier was 4 KiB. The observer captured all 128 input bytes for each allocation. The kernel did not launch (`cuCtxCreate` 801, zero words verified). The module was removed, the runner's clean-unload marker was absent and the chip was restored.

Run the original oracle with `--register --backing` to include all three objects. All three allocations succeed and the original proceeds past directory lookup. It still stops at the same NULL-object read in the fixture. Supplying the backing objects alone does not resolve that later dependency. [Replay result](original-directory-backing.json).

Trial `20261203-215041-2398491` (46c279a) passed 37 validation checks. On the isolated M10, 259 private table entries passed readback. The BAR1 aperture probe verified zero markers and returned INVALID_DATA (0x25) on the first read. This check combines a read error and a mismatched value. CUDA stopped at cuInit (100) before requesting class 0xa16f. No kernel words were verified. The module was removed and the chip restored, but the clean-unload marker was absent.

The offline GM107 RAMFC writer is checked against three full 512-byte images produced by the original writer, with the next 512 bytes preserved. See [original writer results](original-ramfc.json) and `tools/check_gm107_ramfc_image.py`. This covers construction of the image before USERD setup. Live channel allocation remains unverified.

The stock trace at lines 120517–120520 changes MMU control from 0x208001 to 0x208000 and writes partition broadcast config 0x17e264 with bit 1 set. These writes precede the BAR1 instance bind at line 305952. The original 580.178.04 routine _nv045759rm implements both operations for a 128 KiB big-page geometry. Run tools/check_gm107_page_mode.py with NVDRIVER_ORIGINAL_BINARY pointing to the corresponding object to check both sizes and two initial register states. The emulator substitutes the partition-broadcast adapter and register accessors. The cold probe now establishes that geometry and restores the inherited bits after unbinding.

On the physical M10, trial 20261203-215635-2409604 read back the correct backing word via PRAMIN, but the successful PCI BAR1 read returned 0xbad0ac14. Trial 20261203-220640-2430013 measured inherited BAR2 0x40000000 (enable bit clear), MMU control 0x208001 and partition config 0x3f800ff3. With the stock 128 KiB settings, BAR1 and PRAMIN agreed for both independent markers (0x6d31a075 and 0x92ce5f8a). The driver released the temporary binding. CUDA again reached context creation and stopped there. This proves CPU access through the translated BAR1 page on one chip. Channel construction, kernel launch and peer transfers remain unverified. [Before and after hardware measurements](standalone-page-mode.json).

## One-chip context-save checkpoint

The hardware trial at 00:52 Central on December 4 (tag `20261204-005240-2722378`) reached the private context backing allocation. The CUDA client reported `cuCtxCreate: CUDA status 401`. The guest recorded module unload and the host recorded restoration of `0000:44:00.0`. The kernel had not launched.

Build `73aa2dc` includes a later diagnostic path through bind, context programming, save, release, and readback. It returns an error even after a successful readback because the saved image remains private. The following notes from a single guest trial distinguish its stopping points. The values are emitted by the standalone module.

| Note | Observation |
| --- | --- |
| `4d470014`, `4d470015` | Nonzero word counts for the payload and padding before bind. Both must be zero. |
| `4d470020 = 1` | FECS bound the expected private instance. |
| `4d470021 = 1` | Context programming returned successfully. |
| `4d470022`, `4d470023` | Payload and padding word counts after save, release, and flush. The constructor requires more than the single initialized payload word and zero nonzero padding words. |
| `4d470024` | Status returned by the private generation attempt on error. An unobserved stage has no implied status. |

These counts describe memory changes. The acceptance result comes from the CUDA client after the kernel has executed, all 64 seeded words have matched, and context destruction has succeeded.

## Copy-engine activation and one-chip CUDA readback

Trial `20261204-113759-3467884` used the standalone module from `5569623`
on T620 M10 die `0000:44:00.0`. All 37 preflight checks passed. The guest
read zero at both copy-engine control addresses, matching the stock trace.
During the test PMC_ENABLE read 0xa031316d, with both engine bits set.
The [CUDA client transcript](ce-enabled-cuda.log) records successful launch,
synchronization and download calls. The independent checker found 0 of 64
matches for seed 8675309. All 64 returned words were zero. The last client
entry was cuMemFree and the guest timed out. Host restoration passed.

## Channel status during the 64-word kernel trial

Trial `20261204-114448-3478807` ran build `68bc07e` on the same M10 die.
The [25 paired hardware observations](channel-status-polls.json) include the
channel status register (CCSR) and the two USERD indices. Channel 0 showed
CCSR 0x15000003 throughout and channel 8 showed 0x15000001 throughout.
In the first 20 polls the producer indices rose from 1 to 51 and 1 to 88,
respectively, while both sampled consumer indices remained zero. The last
five polls yielded 0xbad0fbxx values in the USERD reads on both channels.
Those words cannot establish fetch progress. Stock also read these channel
status addresses, but its reads at enable and teardown are different phases.

The [client log](channel-status-cuda.log) returned 64 zeros and stopped at
cuMemFree. The independent seed checker matched 0/64. The host restored the
die and both services remained active. The observations narrow the question
to whether commands were fetched and whether the sampled USERD backing
reflects the hardware consumer. They do not establish either cause.

## Two views of the queue indices

Trial `20261204-115123-3489620` ran standalone build `6edda38` on the
same die. All 37 build and validation checks passed before the hardware run.
For the first six polls the driver compared two owned queue slots via
PRAMIN and a bounded BAR1 mapping. Both paths agreed on all 12 pairs.
The consumer stayed at zero. The channel 0 producer rose from 1 to 16
and the channel 8 producer rose from 1 to 83. These are sequential reads
of the same backing memory. They corroborate the observer across two
access paths, but do not establish what the DMA engine fetched.
The client downloaded 64 zeros, then timed out in cleanup. Host restoration
passed. [Paired indices](dual-userd-pairs.json) and
[CUDA transcript](dual-userd-cuda.log).

## Ring addresses in channel memory

Run `20261204-115641-3498958`, source `8f92ffc`, read four configuration
words from each of the 12 channel instances before binding. All ring
addresses and counts matched the corresponding CUDA allocation requests.
Each ring had 1,024 entries. The USERD addresses read back matched the
driver's assigned values across 12 distinct 512-byte slots.
[Allocation requests](ring-allocation-requests.log),
[instance reads](ring-instance-words.log), and
[decoded pairs](ring-instance-readback.json) can be compared with
`python3 ring_readback.py ring-allocation-requests.log ring-instance-words.log`.

The [CUDA client](ring-instance-cuda.log) returned from launch and synchronization
but timed out in the download. No output words were available to grade on
this run. The host restored the M10 driver and both services remained active.

## Page-table readback covering all twelve command rings

Run `20261204-120205-3508631` used `d2df7ba` after 37 validation checks.
The driver read the directory and leaf words from the owned coherent DMA
allocations as each external system-memory page was mapped. All 384 pages
of the 1.5 MiB range at 0x200000000 matched the entries generated from the
DMA mapping. The directory was 0x4880000, the same base read back from the
twelve channel instances. Every requested 8 KiB ring fit entirely in that
range. This verifies the host-programmed translation at mapping time.
The DMA engine's fetch of the data remains unverified.

The [CUDA transcript](ring-table-cuda.log) records 64 zeros after launch,
synchronization and download, followed by a timeout during cuMemFree.
Host restoration passed. Reproduce the
[ring coverage](ring-table-coverage.json) by running
`python3 ring_mapping.py ring-table-requests.log ring-table-reads.log`.

## Hardware selection of two active command rings

Build `8eae905`, trial `20261204-120720-3518233`, sampled the channel
register before and after the low ring-base word on each M10 DMA unit.
In all six early polls, unit 0 returned 0x2000 twice around base low 0.
Unit 1 returned 0x2008 twice around base low 0x100000. These correspond to
active channels 0 and 8 and to the unique low words of their requested
ring addresses. This measures selection, without establishing entry fetch
or execution. All 64 downloaded words differed from the expected words.
cuMemFree returned; cuModuleUnload had no recorded return. Host restoration
passed. [DMA selections](dma-engine-selection.json) and [CUDA transcript](dma-engine-cuda.log).

The [stock FIFO startup excerpt](stock-fifo-start.log) uses original line
numbers from the archive identified in stock-instance.json. The early GR
enable changes bits 12, 27 and 28. Later FIFO startup resets bit 8, programs
both PBDMA units and writes the GM107 clock-gating and timeout settings.
The register at PBDMA offset 0x58 is labeled IB_ENTRY_HIGH_RO and 0x5c is
DMA_PUT in the [Envytools register description](https://github.com/envytools/envytools/blob/master/rnndb/fifo/gf100_pfifo.xml).

## First DMA fault sample with the pre-GR PMC bits enabled

Trial `20261204-121241-3528426` recorded local-buffer acknowledge and data
timeout flags (bits 9 and 11, raw status 0xa00) on both PBDMA units at the
first queue poll. The second status word, indirect entry high word, and
pushbuffer pointer were zero on both. This single snapshot cannot date
the faults. The CUDA download returned 64 zeros, with 0/64 matching.
Memory release returned; the trial timed out during module unload. The
host restoration check passed. [Register samples](pregr-fifo-registers.log)
and [CUDA transcript](pregr-fifo-cuda.log).

## FIFO settings trial and upstream PCIe failure

Build 4ba0e76, trial 20261204-122020-3545106, passed all 37 preflight
checks. At the first queue sample both DMA timeout registers read 0xffff,
0x2a04 read 0xbfffffff, and both primary fault words read zero. 0x26a4
read 0x4042 after a programmed value of 0xc242. Both 0x13c registers
still had bit 11 set. This build did not implement the stock interrupt
setup, including the 0x1140 write on stock line 304921. PMC read
0xb811312d before the copy-engine enables and 0xb831316d at the queue
sample. There was no subsequent sample to establish persistence.
CUDA entered context creation. No kernel launch or download was recorded.
The host reported fatal AER at 0000:40:02.0, a port reset and failed
recovery. The other three endpoints on the card were named in the host
log. Register causality is unresolved. [Trial excerpt](fifo-load-first-poll.log).

### Stock register access chronology

The full stock guest MMIO trace contains one access to BAR0 offset
0x26a4, the write of 0xc242 at L304948. It provides no expected readback
for the standalone sample of 0x4042.

Stock writes 0x8c0001fe to 0x1140 five times, at L78820 (7.421016 s),
L80607, L271034, L271046 and L304921. A read at L291645 returns
0x8c0001fe. The sixth write, at L830116, clears it to zero. The first
write precedes the FIFO reset at L304917–304919 by about 1.36 s. The
capture establishes ordering; it does not attribute the PCIe failure
to the missing interrupt setup.

### Correlating the fatal completion timeout

Host journal time 12:21:50.977 Central marks the first fatal AER on
40:02.0. The root port reported requester-side transaction-layer
completion timeout (bit 14, 0x4000), then repeated the report after a
link reset. Its later read-only AER header log was all zero. No captured
transaction header identifies the address or target of the timed-out read.

Inside cuCtxCreate, the last outstanding client operation was interrupt
service (RM_CONTROL 0x20801702, sequence 135). The baseline completed
that same sequence with status 0x56. The fatal trial had already completed
an earlier interrupt-service poll: note 4d490021 sampled 0x1140 as
0x8c0001fe, matching stock. Later guest records show five verified
1 MiB mappings and a 256 KiB UVM table at 0x74c0000 before the VFIO
error notification. The syscall trace lacks timestamps and does not
observe MMIO, including userspace mapped accesses. An outstanding
interrupt-service call therefore does not identify a particular PCIe
read or establish the cause. [Host and guest excerpts](fifo-aer-correlation.log).

## Short framebuffer timeout on the same M10

Trial `20261204-130849-3600443` ran build `ef61413` on host function
`0000:44:00.0` after all 37 offline stages passed. Preflight was 35 °C.
The first queue poll read 0x800003ff at 0x2a04, 0xffff at both PBDMA
timeouts and zero at both primary PBDMA status registers. Interrupt-service
request 135 returned 0x56. Context creation, launch, synchronization and
device-to-host copy returned success. All 64 downloaded words were zero.
The independent comparator matched 0/64 with seed 8675309. Launch API
success therefore provides no evidence of correct device execution.

The final CUDA entry was cuMemFree. The last instrumented service pass
completed its 0x2100 read (0x01000000), exited the graphics interrupt
loop and reached queue poll 25. Its last sampled BAR0 read was 0x104
returning 0x40000000; observer request 162 returned. The logs identify
no stuck MMIO read. The guest timed out before clean CUDA teardown and
module unload. Host driver rebind and service restoration passed; the
upstream fatal AER count stayed at 2 and the P40 health endpoint returned
ok. This single run with diagnostics did not reproduce the prior fatal AER.

[CUDA client output](shortfb-cuda.log) and [guest and observer excerpts](shortfb-notes.log).
