// SPDX-License-Identifier: GPL-2.0
/* Opt-in ownership path. A bound PCI device is not a CUDA-ready GPU. */
#include <linux/pci.h>
#include <linux/bitfield.h>
#ifdef CONFIG_X86
#include <asm/cpufeature.h>
#endif
#include <linux/pm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/string.h>
#include "pci_adapter.h"
#include "pci_driver.h"
#include "gm107_capacity.h"
#include "gm107_clock_snapshot.h"
#include "gpu_owner.h"
#include "rmapi_node.h"
#include "hwmon_adapter.h"
extern bool nv_rs_pci_admitted(u8 class, u32 subclass, u16 vendor, u16 device,
                               u16 subvendor, u16 subdevice);
extern int nv_rs_gpu_pm_suspend_begin(void *storage, u32 action,
                                      bool runtime_was_active, u32 *out_gpu_id);
extern void nv_rs_gpu_pm_suspend_rollback(void *storage);
extern int nv_rs_gpu_pm_resume_begin(void *storage, u32 *out_flags,
                                     u32 *out_gpu_id);
extern void nv_rs_gpu_pm_resume_finish(void *storage);
extern int nv_rs_gpu_pm_runtime_suspend(void *storage, bool runtime_was_active);
extern int nv_rs_gpu_pm_runtime_resume(void *storage, u32 *out_flags);
extern int nv_rs_gpu_pm_verify_alive(void *storage);
extern void nv_rs_modeset_notify_suspend(u32 gpu_id);
extern void nv_rs_modeset_notify_resume(u32 gpu_id);

#define NV_RS_PM_ACTION_HIBERNATE 0u
#define NV_RS_PM_ACTION_STANDBY   1u
#define NV_RS_PM_RESUME_RESTART_RUNTIME (1u << 1)
static char *pci_target = "";
module_param(pci_target, charp, 0400);
MODULE_PARM_DESC(pci_target, "Explicit BDF (or comma-separated BDF list, or *) for ownership/bring-up; empty acquires no GPUs");

extern u64 nv_rs_m10_video_end(void);
static unsigned long long m10_verified_end;
module_param(m10_verified_end, ullong, 0400);
MODULE_PARM_DESC(m10_verified_end, "Exclusive end of the measured M10 framebuffer heap for one explicit guest PCI function");

static bool m10_test_engine_enable;
module_param(m10_test_engine_enable, bool, 0400);
MODULE_PARM_DESC(m10_test_engine_enable, "One-chip guest level 2 diagnostic of the observed GM107 PMC enable prefix");

static bool m10_init_ring;
module_param(m10_init_ring, bool, 0400);
MODULE_PARM_DESC(m10_init_ring, "Test the measured M10 ROM ring routine during the guest engine experiment");

static bool m10_cold_board;
module_param(m10_cold_board, bool, 0400);
MODULE_PARM_DESC(m10_cold_board, "Run the qualified one-chip GM107 board firmware in the isolated cold-start guest");
bool nv_rs_m10_board_requested(void) { return m10_cold_board; }

static bool m10_probe_mc_reset;
module_param(m10_probe_mc_reset, bool, 0400);
MODULE_PARM_DESC(m10_probe_mc_reset, "Observe the GM107 cold full-reset acknowledgement in the one-chip level 2 guest diagnostic");
bool nv_rs_m10_mc_probe_requested(void) { return m10_probe_mc_reset; }

bool nv_rs_m10_ring_requested(void) { return m10_init_ring; }

bool nv_rs_m10_engine_test_allowed(struct nv_rs_pci *pci)
{
#ifdef CONFIG_X86
    struct device *dev = pci ? nv_rs_pci_device(pci) : NULL;
    struct pci_dev *pdev;

    if (!m10_test_engine_enable || !dev)
        return false;
    pdev = to_pci_dev(dev);
    return boot_cpu_has(X86_FEATURE_HYPERVISOR) &&
           !strcmp(pci_target, pci_name(pdev)) && pdev->vendor == 0x10de &&
           pdev->device == 0x13bd && pdev->subsystem_vendor == 0x10de &&
           pdev->subsystem_device == 0x1160 && m10_verified_end == nv_rs_m10_video_end();
#else
    return false;
#endif
}

/* The stock port descriptor refers to the PCIe port above the endpoint. */
bool nv_rs_m10_parent_link_cap(struct nv_rs_pci *pci, u32 *value)
{
    struct pci_dev *port;

    if (!value || !nv_rs_m10_engine_test_allowed(pci))
        return false;
    port = pci_upstream_bridge(to_pci_dev(nv_rs_pci_device(pci)));
    return port && pci_is_pcie(port) &&
           !pcie_capability_read_dword(port, PCI_EXP_LNKCAP, value) &&
           *value != U32_MAX;
}

/* Validate the cold function before publishing any framebuffer allocation. */
static unsigned int nv_rs_m10_lease_read(void *pci, unsigned int offset)
{
    u32 value;
    return nv_rs_pci_read32(pci, offset, &value) ? ~0U : value;
}

u32 nv_rs_m10_runtime_capacity(struct nv_rs_pci *pci, u32 *active_fbps)
{
    struct nv_rs_gm107_capacity measured;
    struct device *dev;
    u32 fbp_count = 0, fbpa_count = 0, fbp_disabled = 0;
    int fbp_err, fbpa_err, disabled_err;

    if (!nv_rs_m10_engine_test_allowed(pci) || !m10_init_ring)
        return 0;
    dev = nv_rs_pci_device(pci);
    fbp_err = nv_rs_pci_read32(pci, NV_RS_GM107_FBP_COUNT, &fbp_count);
    fbpa_err = nv_rs_pci_read32(pci, NV_RS_GM107_FBPA_COUNT, &fbpa_count);
    disabled_err = nv_rs_pci_read32(pci, NV_RS_GM107_FBPA_DISABLED, &fbp_disabled);
    /* The lease read collapses every failure to ~0U, so errno and the raw
     * value are logged here to tell -ERANGE, -ENODEV and an all-ones
     * response apart in the kernel log. */
    dev_info(dev,
             "nvidia_rs: capacity diagnostic: fbp_count@%05x err=%d val=%08x "
             "fbpa_count@%05x err=%d val=%08x fbpa_disabled@%05x err=%d val=%08x\n",
             NV_RS_GM107_FBP_COUNT, fbp_err, fbp_count,
             NV_RS_GM107_FBPA_COUNT, fbpa_err, fbpa_count,
             NV_RS_GM107_FBPA_DISABLED, disabled_err, fbp_disabled);
    if (!nv_rs_gm107_capacity(pci, nv_rs_m10_lease_read, &measured))
        return 0;
    *active_fbps = measured.active_fbps;
    return measured.common_mib;
}

static bool m10_probe_only;
module_param(m10_probe_only, bool, 0400);
MODULE_PARM_DESC(m10_probe_only, "Allow PCI inventory only on a selected Tesla M10 function; runtime_engines must be off");

static bool m10_read_chip_id;
module_param(m10_read_chip_id, bool, 0400);
MODULE_PARM_DESC(m10_read_chip_id, "Allow a fixed GM107 identification register read in an x86 guest with explicit BDF targets");

static bool m10_measure_vram;
module_param(m10_measure_vram, bool, 0400);
MODULE_PARM_DESC(m10_measure_vram, "Measure GM107 physical capacity inside an explicitly targeted inventory-only guest");

static bool m10_measure_clocks;
module_param(m10_measure_clocks, bool, 0400);
MODULE_PARM_DESC(m10_measure_clocks, "Read selected GM107 GPC/memory clock muxes in inventory-only guest");

static ssize_t m10_probe_status_show(struct device *dev,
                                     struct device_attribute *attr, char *buf)
{
    struct pci_dev *pdev = to_pci_dev(dev);

    return sysfs_emit(buf,
        "mode=inventory-only vendor=%04x device=%04x subsystem=%04x:%04x bar0_bytes=%llu bar1_bytes=%llu bar3_bytes=%llu\n",
        pdev->vendor, pdev->device, pdev->subsystem_vendor, pdev->subsystem_device,
        (unsigned long long)pci_resource_len(pdev, 0),
        (unsigned long long)pci_resource_len(pdev, 1),
        (unsigned long long)pci_resource_len(pdev, 3));
}
static DEVICE_ATTR_RO(m10_probe_status);

/* These are the capabilities visible in this PCI domain. A passthrough
 * guest can be presented a different link or capability list from its host. */
static ssize_t m10_pcie_caps_show(struct device *dev,
                                  struct device_attribute *attr, char *buf)
{
    struct pci_dev *pdev = to_pci_dev(dev);
    u32 link_caps, device_caps;
    u16 link_status;

    if (!pci_is_pcie(pdev))
        return -ENODATA;
    if (pcie_capability_read_dword(pdev, PCI_EXP_LNKCAP, &link_caps) ||
        pcie_capability_read_word(pdev, PCI_EXP_LNKSTA, &link_status) ||
        pcie_capability_read_dword(pdev, PCI_EXP_DEVCAP, &device_caps) ||
        link_caps == U32_MAX || link_status == U16_MAX || device_caps == U32_MAX)
        return -EIO;

    return sysfs_emit(buf,
        "link_speed_code=%u link_width=%u max_link_speed_code=%u max_link_width=%u flr_cap=%u bar1_rebar_sizes=0x%llx\n",
        (unsigned int)FIELD_GET(PCI_EXP_LNKSTA_CLS, link_status),
        (unsigned int)FIELD_GET(PCI_EXP_LNKSTA_NLW, link_status),
        (unsigned int)FIELD_GET(PCI_EXP_LNKCAP_SLS, link_caps),
        (unsigned int)FIELD_GET(PCI_EXP_LNKCAP_MLW, link_caps),
        !!(device_caps & PCI_EXP_DEVCAP_FLR),
        (unsigned long long)pci_rebar_get_possible_sizes(pdev, 1));
}
static DEVICE_ATTR_RO(m10_pcie_caps);

#ifdef CONFIG_X86
static unsigned int nv_rs_m10_read_capacity_word(void *context, unsigned int offset)
{
    void __iomem *bar = *(void __iomem **)context;
    return ioread32(bar + offset);
}
#endif

/* Fixed ID and optional physical-capacity registers. No offset is supplied
 * by userspace. The underlying device must already be bound in inventory mode. */
enum nv_rs_m10_inventory_kind { M10_CHIP_ID, M10_CAPACITY, M10_CLOCKS };
static ssize_t nv_rs_m10_read_inventory(struct device *dev, char *buf, enum nv_rs_m10_inventory_kind kind)
{
#ifdef CONFIG_X86
    struct pci_dev *pdev = to_pci_dev(dev);
    unsigned long length = kind == M10_CAPACITY ? NV_RS_GM107_CAP_MAP_BYTES :
                           kind == M10_CLOCKS ? NV_RS_GM107_CLOCK_MAP_BYTES : sizeof(u32);
    void __iomem *mapping;
    u32 boot0;
    int error;
    ssize_t result;

    if (!m10_read_chip_id || (kind == M10_CAPACITY && !m10_measure_vram) ||
        (kind == M10_CLOCKS && !m10_measure_clocks) || !strcmp(pci_target, "*") ||
        !boot_cpu_has(X86_FEATURE_HYPERVISOR))
        return -EOPNOTSUPP;
    if (pci_dev_is_disconnected(pdev) || pci_channel_offline(pdev) ||
        pdev->current_state != PCI_D0 ||
        !(pci_resource_flags(pdev, 0) & IORESOURCE_MEM) ||
        !pci_resource_start(pdev, 0) || pci_resource_len(pdev, 0) < length)
        return -ENODEV;
    error = pci_enable_device_mem(pdev);
    if (error)
        return error;
    error = pci_request_region(pdev, 0, "nvidia_rs M10 inventory");
    if (error) {
        result = error;
        goto disable;
    }
    mapping = pci_iomap_range(pdev, 0, 0, length);
    if (!mapping) {
        result = -ENOMEM;
        goto release;
    }
    boot0 = ioread32(mapping);
    if (!nv_rs_is_gm107_boot_id(boot0)) {
        result = -ENODEV;
    } else if (kind == M10_CLOCKS) {
        struct nv_rs_clock_snapshot one = {0}, two = {0};
        bool ok = nv_rs_gm107_clock_snapshot(&mapping,nv_rs_m10_read_capacity_word,&one) &&
                  nv_rs_gm107_clock_snapshot(&mapping,nv_rs_m10_read_capacity_word,&two);
        if (!ok) result = -ENODATA;
        else if (one.gpc_khz != two.gpc_khz || one.memory_pll_khz != two.memory_pll_khz ||
                 one.crystal_khz != two.crystal_khz) result = -EAGAIN;
        else result = sysfs_emit(buf,"crystal_khz=%u gpc_khz=%u memory_pll_khz=%u\n",
                                 one.crystal_khz,one.gpc_khz,one.memory_pll_khz);
    } else if (kind == M10_CAPACITY) {
        struct nv_rs_gm107_capacity measured;
        if (nv_rs_gm107_capacity(&mapping, nv_rs_m10_read_capacity_word, &measured))
            result = sysfs_emit(buf, "fbps=%u fbpas=%u disabled=0x%08x active_fbps=%u active_fbpas=%u physical_mib=%llu common_mib=%llu mixed_mib=%llu\n",
                                measured.fbps, measured.fbpas, measured.disabled,
                                measured.active_fbps, measured.active_fbpas,
                                measured.physical_mib, measured.common_mib,
                                measured.physical_mib - measured.common_mib);
        else
            result = -ENODATA;
    } else {
        result = sysfs_emit(buf, "boot0=0x%08x chipset=0x%03x revision=0x%02x model=GM107\n",
                            boot0, (boot0 >> 20) & 0x1ff, boot0 & 0xff);
    }
    pci_iounmap(pdev, mapping);
release:
    pci_release_region(pdev, 0);
disable:
    pci_disable_device(pdev);
    return result;
#else
    return -EOPNOTSUPP;
#endif
}
static ssize_t m10_chip_id_show(struct device *dev,
                                struct device_attribute *attr, char *buf)
{
    return nv_rs_m10_read_inventory(dev, buf, M10_CHIP_ID);
}
static DEVICE_ATTR_RO(m10_chip_id);

static ssize_t m10_vram_capacity_show(struct device *dev,
                                     struct device_attribute *attr, char *buf)
{
    return nv_rs_m10_read_inventory(dev, buf, M10_CAPACITY);
}
static DEVICE_ATTR_RO(m10_vram_capacity);

static ssize_t m10_clock_snapshot_show(struct device *dev, struct device_attribute *attr, char *buf)
{
    return nv_rs_m10_read_inventory(dev, buf, M10_CLOCKS);
}
static DEVICE_ATTR_RO(m10_clock_snapshot);

static struct attribute *nv_rs_m10_inventory_attrs[] = {
    &dev_attr_m10_probe_status.attr,
    &dev_attr_m10_pcie_caps.attr,
    &dev_attr_m10_chip_id.attr,
    &dev_attr_m10_vram_capacity.attr,
    &dev_attr_m10_clock_snapshot.attr,
    NULL,
};
static const struct attribute_group nv_rs_m10_inventory_group = {
    .attrs = nv_rs_m10_inventory_attrs,
};

static bool nv_rs_pci_target_matches(const char *target, const char *bdf)
{
    size_t bdf_len;
    const char *p;

    if (!target || !target[0] || !bdf)
        return false;
    if (target[0] == '*' && target[1] == '\0')
        return true;
    bdf_len = strlen(bdf);
    p = target;
    while (*p) {
        const char *comma = strchr(p, ',');
        size_t tok_len = comma ? (size_t)(comma - p) : strlen(p);
        if (tok_len == bdf_len && strncmp(p, bdf, bdf_len) == 0)
            return true;
        if (!comma)
            break;
        p = comma + 1;
    }
    return false;
}
/* Register reads for the RM API device node: the locked BAR0 read of the PCI lease. The
 * node only reads (rmapi_node.h); the lease reference taken at probe is dropped by it. */
static int nv_rs_rmapi_read32(void *cookie, u64 offset, u32 *value)
{
    return nv_rs_pci_read32(cookie, offset, value);
}
static void nv_rs_rmapi_release(void *cookie)
{
    nv_rs_pci_put(cookie);
}
static int nv_rs_probe(struct pci_dev *pdev, const struct pci_device_id *id)
{
    struct nv_rs_gpu_owner *owner;
    struct nv_rs_pci *lease;
    struct nv_rs_probe_info info;
    int error;
    (void)id;
    /* Every refusal of this function is a refusal of a device, and a refusal
     * that says nothing is indistinguishable from a device that was never
     * probed at all. Each gate therefore says what it saw. */
    dev_info(&pdev->dev, "nvidia_rs: probe entered: bdf=%s pci_target=%s class=%08x vendor=%04x device=%04x subvendor=%04x subdevice=%04x\n",
             pci_name(pdev), pci_target ? pci_target : "(null)", pdev->class,
             pdev->vendor, pdev->device, pdev->subsystem_vendor, pdev->subsystem_device);
    if (!nv_rs_pci_target_matches(pci_target, pci_name(pdev))) {
        dev_info(&pdev->dev, "nvidia_rs: probe refused: pci_target=%s does not match %s\n",
                 pci_target ? pci_target : "(null)", pci_name(pdev));
        return -ENODEV;
    }
    if (!nv_rs_pci_admitted((pdev->class >> 16) & 0xff,
            (pdev->class >> 8) & 0xff, pdev->vendor, pdev->device,
            pdev->subsystem_vendor, pdev->subsystem_device)) {
        dev_info(&pdev->dev, "nvidia_rs: probe refused: device not admitted\n");
        return -ENODEV;
    }
    /* Decide before the first lease, BAR resize/map, DMA or engine access.
     * Inventory reads cached PCI-core metadata and never publishes an owner. */
    switch (nv_rs_choose_probe_mode(pdev->vendor, pdev->device, m10_probe_only,
                                    nv_rs_runtime_engines())) {
    case NV_RS_PROBE_M10_UNSUPPORTED:
#ifdef CONFIG_X86
        if (!m10_probe_only && boot_cpu_has(X86_FEATURE_HYPERVISOR) &&
            !strcmp(pci_target, pci_name(pdev)) &&
            pdev->subsystem_vendor == 0x10de && pdev->subsystem_device == 0x1160 &&
            m10_verified_end == nv_rs_m10_video_end()) {
            dev_info(&pdev->dev, "M10 measured heap end %#llx admitted for guest bring-up\n",
                     m10_verified_end);
            break;
        }
#endif
        dev_info(&pdev->dev, "M10 runtime unsupported; inventory requires m10_probe_only=1 and runtime_engines=0\n");
        return -EOPNOTSUPP;
    case NV_RS_PROBE_M10_INVENTORY:
        error = devm_device_add_group(&pdev->dev, &nv_rs_m10_inventory_group);
        if (!error)
            dev_info(&pdev->dev, "Tesla M10 PCI inventory only\n");
        return error;
    case NV_RS_PROBE_NORMAL:
        break;
    }
    error = nv_rs_pci_open(pdev, &lease);
    if (error) {
        dev_info(&pdev->dev, "nvidia_rs: probe refused: pci open failed (%d)\n", error);
        return error;
    }
    error = nv_rs_pci_read32(lease, 0, &info.boot0);
    if (error) { dev_info(&pdev->dev, "nvidia_rs: probe refused: boot0 read failed (%d)\n", error); goto fail_lease; }
    error = nv_rs_pci_read32(lease, 4, &info.boot1);
    if (error) { dev_info(&pdev->dev, "nvidia_rs: probe refused: boot1 read failed (%d)\n", error); goto fail_lease; }
    error = nv_rs_pci_read32(lease, 0xa00, &info.boot42);
    if (error) { dev_info(&pdev->dev, "nvidia_rs: probe refused: boot42 read failed (%d)\n", error); goto fail_lease; }
    dev_info(&pdev->dev, "nvidia_rs: boot registers: boot0=%08x boot1=%08x boot42=%08x\n",
             info.boot0, info.boot1, info.boot42);
    if ((info.boot0 & info.boot42) == U32_MAX) {
        error = -ENODEV;
        dev_info(&pdev->dev, "nvidia_rs: probe refused: boot0 and boot42 read back as all ones\n");
        goto fail_lease;
    }
    info.vendor = pdev->vendor; info.device = pdev->device;
    info.subvendor = pdev->subsystem_vendor; info.subdevice = pdev->subsystem_device;
    error = nv_rs_gpu_owner_create(lease, &info, &owner);
    if (error) goto fail_lease;
    error = nv_rs_gpu_owner_register_open(owner);
    if (error) {
        nv_rs_gpu_owner_remove(owner);
        return error;
    }
    pci_set_drvdata(pdev, owner);
    /* RM API inventory (NV_ESC_CARD_INFO, probed ids). Failure only hides the GPU there. */
    error = nv_rs_rmapi_node_gpu_add(pdev, info.boot0);
    if (error < 0)
        dev_warn(&pdev->dev, "not listed on the RM API control node (%d)\n", error);
    else {
        if (nv_rs_pci_get(lease) &&
            nv_rs_rmapi_node_gpu_reader(pdev, nv_rs_rmapi_read32, nv_rs_rmapi_release, lease))
            nv_rs_pci_put(lease);
        nv_rs_rmapi_node_gpu_runtime(pdev, owner);
    }
    if (nv_rs_hwmon_register(pdev) < 0)
        dev_warn(&pdev->dev, "failed to register /sys/class/hwmon sensor node\n");
    dev_info(&pdev->dev, "Rust PCI/DMA preparation complete; engine initialization and CUDA unavailable\n");
    return 0;
fail_lease:
    dev_info(&pdev->dev, "nvidia_rs: probe gave up with %d\n", error);
    nv_rs_pci_mark_removed(lease);
    nv_rs_pci_put(lease);
    return error;
}
static void nv_rs_remove(struct pci_dev *pdev)
{
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    if (!owner) return;
    /* No engines/IRQs are active during current preparation. Future runtime
     * must quiesce them before this final driver-reference handoff. */
    nv_rs_hwmon_unregister(pdev);
    nv_rs_rmapi_node_gpu_remove(pdev);
    pci_set_drvdata(pdev, NULL);
    nv_rs_gpu_owner_remove(owner);
}

#ifdef CONFIG_PM
/* Faithful 580.178.04 S3/S4 & RTD3 power-management lifecycle matching
 * nvidia/nv.c (nv_pmops_*, nvidia_suspend/resume, nvidia_transition_dynamic_power)
 * and nv-kernel.o_binary (rm_power_management @ 0x6ee4bd0,
 * rm_transition_dynamic_power @ 0x6ee4ee0). */
static int nv_rs_pm_do_suspend(struct device *dev, u32 action)
{
    struct pci_dev *pdev = to_pci_dev(dev);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    void *gpu;
    u32 gpu_id = 0;
    int decision;

    if (!owner)
        return 0;
    gpu = nv_rs_gpu_owner_state(owner);
    decision = nv_rs_gpu_pm_suspend_begin(gpu, action,
                                          nv_rs_runtime_engines(), &gpu_id);
    if (decision < 0)
        return -EIO;
    if (decision == 0) {
        if (action == NV_RS_PM_ACTION_STANDBY)
            pci_save_state(pdev);
        return 0;
    }

    /* Notify modeset first (nv.c:4527), then quiesce runtime engines/channels. */
    nv_rs_modeset_notify_suspend(gpu_id);
    if (nv_rs_gpu_pm_verify_alive(gpu) == 0) {
        if (nv_rs_gpu_owner_runtime_stop(owner))
            /* The teardown failed: the engine is still live, so the device
             * is not powered down underneath it. */
            return -EIO;
    } else {
        dev_warn(dev, "GPU appears lost during PM suspend; skipping engine teardown\n");
    }

    pci_save_state(pdev);
    pci_disable_device(pdev);
    pci_set_power_state(pdev, PCI_D3hot);
    return 0;
}

static int nv_rs_pm_do_resume(struct device *dev)
{
    struct pci_dev *pdev = to_pci_dev(dev);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    void *gpu;
    u32 flags = 0;
    u32 gpu_id = 0;
    int decision, error;

    if (!owner)
        return 0;
    gpu = nv_rs_gpu_owner_state(owner);
    decision = nv_rs_gpu_pm_resume_begin(gpu, &flags, &gpu_id);
    if (decision < 0)
        return -EIO;
    if (decision == 0)
        return 0;

    pci_set_power_state(pdev, PCI_D0);
    pci_restore_state(pdev);
    error = pci_enable_device_mem(pdev);
    if (error) {
        dev_err(dev, "pci_enable_device_mem failed on PM resume (%d)\n", error);
        return -EIO;
    }
    pci_set_master(pdev);

    error = nv_rs_gpu_pm_verify_alive(gpu);
    if (error) {
        dev_err(dev, "GPU BAR0 PMC_BOOT_0 verification failed on PM resume (%d)\n", error);
        return -EIO;
    }
    if ((flags & NV_RS_PM_RESUME_RESTART_RUNTIME) && nv_rs_runtime_engines()) {
        error = nv_rs_gpu_owner_runtime_start(owner);
        if (error) {
            dev_err(dev, "runtime engine bring-up failed on PM resume (%d)\n", error);
            return -EIO;
        }
    }

    nv_rs_gpu_pm_resume_finish(gpu);
    /* Notify modeset after GPU and runtime engines are restored (nv.c:4590). */
    nv_rs_modeset_notify_resume(gpu_id);
    return 0;
}

static int nv_rs_pmops_suspend(struct device *dev)
{
    int error = nv_rs_pm_do_suspend(dev, NV_RS_PM_ACTION_STANDBY);
    if (error) {
        struct nv_rs_gpu_owner *owner = pci_get_drvdata(to_pci_dev(dev));
        if (owner)
            nv_rs_gpu_pm_suspend_rollback(nv_rs_gpu_owner_state(owner));
        nv_rs_pm_do_resume(dev);
    }
    return error ? -EIO : 0;
}

static int nv_rs_pmops_resume(struct device *dev)
{
    return nv_rs_pm_do_resume(dev) ? -EIO : 0;
}

static int nv_rs_pmops_freeze(struct device *dev)
{
    int error = nv_rs_pm_do_suspend(dev, NV_RS_PM_ACTION_HIBERNATE);
    if (error) {
        struct nv_rs_gpu_owner *owner = pci_get_drvdata(to_pci_dev(dev));
        if (owner)
            nv_rs_gpu_pm_suspend_rollback(nv_rs_gpu_owner_state(owner));
        nv_rs_pm_do_resume(dev);
    }
    return error ? -EIO : 0;
}

static int nv_rs_pmops_thaw(struct device *dev)
{
    (void)dev;
    return 0;
}

static int nv_rs_pmops_poweroff(struct device *dev)
{
    (void)dev;
    return 0;
}

static int nv_rs_pmops_restore(struct device *dev)
{
    return nv_rs_pm_do_resume(dev) ? -EIO : 0;
}

static int nv_rs_pmops_runtime_suspend(struct device *dev)
{
    struct pci_dev *pdev = to_pci_dev(dev);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    int decision;

    if (!owner)
        return 0;
    decision = nv_rs_gpu_pm_runtime_suspend(nv_rs_gpu_owner_state(owner),
                                            nv_rs_runtime_engines());
    if (decision == -EAGAIN)
        return -EAGAIN;
    if (decision < 0)
        return -EIO;
    if (decision == 1) {
        if (nv_rs_gpu_owner_runtime_stop(owner))
            /* The teardown failed: the engine is still live, so the device is
             * not powered down underneath it. */
            return -EIO;
        pci_save_state(pdev);
        pci_disable_device(pdev);
        pci_set_power_state(pdev, PCI_D3hot);
    }
    return 0;
}

static int nv_rs_pmops_runtime_resume(struct device *dev)
{
    struct pci_dev *pdev = to_pci_dev(dev);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    void *gpu;
    u32 flags = 0;
    int decision, error;

    if (!owner)
        return 0;
    gpu = nv_rs_gpu_owner_state(owner);
    decision = nv_rs_gpu_pm_runtime_resume(gpu, &flags);
    if (decision < 0)
        return -EIO;
    if (decision == 1) {
        pci_set_power_state(pdev, PCI_D0);
        pci_restore_state(pdev);
        error = pci_enable_device_mem(pdev);
        if (error)
            return -EIO;
        pci_set_master(pdev);
        if (nv_rs_gpu_pm_verify_alive(gpu))
            return -EIO;
        if ((flags & NV_RS_PM_RESUME_RESTART_RUNTIME) && nv_rs_runtime_engines()) {
            if (nv_rs_gpu_owner_runtime_start(owner))
                return -EIO;
        }
    }
    return 0;
}

static const struct dev_pm_ops nv_rs_pm_ops = {
    .suspend         = nv_rs_pmops_suspend,
    .resume          = nv_rs_pmops_resume,
    .freeze          = nv_rs_pmops_freeze,
    .thaw            = nv_rs_pmops_thaw,
    .poweroff        = nv_rs_pmops_poweroff,
    .restore         = nv_rs_pmops_restore,
    .runtime_suspend = nv_rs_pmops_runtime_suspend,
    .runtime_resume  = nv_rs_pmops_runtime_resume,
};
#endif /* CONFIG_PM */

static const struct pci_device_id nv_rs_ids[] = {
    { .vendor = 0x10de, .device = PCI_ANY_ID, .subvendor = PCI_ANY_ID,
      .subdevice = PCI_ANY_ID, .class = PCI_BASE_CLASS_DISPLAY << 16,
      .class_mask = 0xff0000 },
    {0}
};
/* No MODULE_DEVICE_TABLE: do not autoload/compete for devices by product list. */
static struct pci_driver nv_rs_driver = {
    .name = "nvidia_rs", .id_table = nv_rs_ids,
    .probe = nv_rs_probe, .remove = nv_rs_remove,
#ifdef CONFIG_PM
    .driver.pm = &nv_rs_pm_ops,
#endif
};
int nv_rs_pci_driver_register(void)
{
    int error;
    error = nv_rs_gpu_owner_queue_init();
    if (error) return error;
    error = pci_register_driver(&nv_rs_driver);
    if (error) nv_rs_gpu_owner_queue_destroy();
    return error;
}
void nv_rs_pci_driver_unregister(void)
{
    pci_unregister_driver(&nv_rs_driver);
    /* External GPU leases pin the module. Base-only removal may queue cleanup
     * during exit; the owner queue waits for every pending timer/worker owner. */
    nv_rs_gpu_owner_queue_destroy();
}
