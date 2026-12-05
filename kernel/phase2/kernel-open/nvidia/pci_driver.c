// SPDX-License-Identifier: GPL-2.0
/* Opt-in ownership path. A bound PCI device is not a CUDA-ready GPU. */
#include <linux/pci.h>
#include <linux/bitfield.h>
#ifdef CONFIG_X86
#include <asm/cpufeature.h>
#endif
#include <linux/pm.h>
#include <linux/interrupt.h>
#include <linux/list.h>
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

extern u64 nv_rs_m10_video_end(void);
static unsigned long long m10_verified_end;
module_param(m10_verified_end, ullong, 0400);
MODULE_PARM_DESC(m10_verified_end, "Exclusive end of the measured M10 framebuffer heap (0 uses live measured GM107 capacity)");

static bool m10_runtime;
module_param(m10_runtime, bool, 0400);
MODULE_PARM_DESC(m10_runtime, "Opt-in Tesla M10 (10de:13bd) multi-die runtime activation on bare-metal host or VFIO guest");

static bool m10_test_engine_enable;
module_param(m10_test_engine_enable, bool, 0400);
MODULE_PARM_DESC(m10_test_engine_enable, "Guest level 2+ diagnostic of the observed GM107 PMC enable prefix");

static bool m10_init_ring;
module_param(m10_init_ring, bool, 0400);
MODULE_PARM_DESC(m10_init_ring, "Test the measured M10 ROM ring routine during the guest engine experiment");

static bool m10_cold_board;
module_param(m10_cold_board, bool, 0400);
MODULE_PARM_DESC(m10_cold_board, "Run the qualified GM107 board firmware during cold-start bring-up");
bool nv_rs_m10_board_requested(void) { return m10_cold_board || m10_runtime; }

static bool m10_probe_mc_reset;
module_param(m10_probe_mc_reset, bool, 0400);
MODULE_PARM_DESC(m10_probe_mc_reset, "Observe the GM107 cold full-reset acknowledgement in the level 2 guest diagnostic");
bool nv_rs_m10_mc_probe_requested(void) { return m10_probe_mc_reset; }

static bool m10_reset_wedged_on_remove;
module_param(m10_reset_wedged_on_remove, bool, 0644);
MODULE_PARM_DESC(m10_reset_wedged_on_remove,
                 "Opt-in secondary bus reset of an isolated PEX8747 downstream port when a single Tesla M10 die wedges on remove (default: 0)");

bool nv_rs_m10_ring_requested(void) { return m10_init_ring || m10_runtime; }

static bool nv_rs_is_tesla_m10_pdev(const struct pci_dev *pdev)
{
    return pdev && pdev->vendor == 0x10de && pdev->device == 0x13bd &&
           pdev->subsystem_vendor == 0x10de && pdev->subsystem_device == 0x1160;
}

static bool nv_rs_m10_verified_end_ok(void)
{
    return m10_verified_end == 0 || m10_verified_end == nv_rs_m10_video_end();
}

static bool m10_probe_only;
module_param(m10_probe_only, bool, 0400);
MODULE_PARM_DESC(m10_probe_only, "Allow PCI inventory only on a selected Tesla M10 function; runtime_engines must be off");

bool nv_rs_m10_engine_test_allowed(struct nv_rs_pci *pci)
{
    struct device *dev = pci ? nv_rs_pci_device(pci) : NULL;
    struct pci_dev *pdev;

    if (!dev || m10_probe_only)
        return false;
    if (!m10_runtime && (!m10_test_engine_enable || !nv_rs_is_hypervisor()))
        return false;
    pdev = to_pci_dev(dev);
    return nv_rs_is_tesla_m10_pdev(pdev) &&
           nv_rs_pci_target_matches(pci_target, pci_name(pdev)) &&
           nv_rs_m10_verified_end_ok();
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
    if (!active_fbps || !nv_rs_m10_engine_test_allowed(pci) ||
        !nv_rs_m10_ring_requested() ||
        !nv_rs_gm107_capacity(pci, nv_rs_m10_lease_read, &measured))
        return 0;
    *active_fbps = measured.active_fbps;
    return measured.common_mib;
}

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
/*
 * Identify the shared PCIe fault-domain bridge for a Tesla M10 card.
 *
 * Bare-metal M10 topology (including 2x M10 behind an outer PEX8748 switch):
 *   Root Port -> [outer switch] -> PEX8747 Upstream Port (PCI_EXP_TYPE_UPSTREAM)
 *     -> 4x PEX8747 Downstream Ports (PCI_EXP_TYPE_DOWNSTREAM) -> 4x GM107 dies.
 * Walking from the immediate downstream switch port to the shared PEX8747
 * upstream port groups all 4 sibling dies of one physical M10 card while
 * isolating separate M10 cards on distinct PEX8747 upstream ports.
 *
 * VFIO QEMU guest fallback:
 *   When passed-through dies sit directly beneath separate virtual
 *   PCI_EXP_TYPE_ROOT_PORT bridges (or root bus where upstream == NULL), there
 *   is no shared PEX8747 switch port; each die falls back to its immediate
 *   upstream bridge (or NULL -> self-only domain) and still receives full
 *   per-die AER fencing and fail-closed post-reset protection.
 */
static struct pci_dev *nv_rs_m10_card_bridge(struct pci_dev *pdev)
{
    struct pci_dev *port;
    struct pci_dev *up;

    if (!pdev)
        return NULL;
    port = pci_upstream_bridge(pdev);
    if (!port)
        return NULL;
    if (pci_is_pcie(port) && pci_pcie_type(port) == PCI_EXP_TYPE_DOWNSTREAM) {
        up = pci_upstream_bridge(port);
        if (up)
            return up;
    }
    return port;
}

static bool nv_rs_m10_bridge_is_switch_upstream(struct pci_dev *bridge)
{
    return bridge && pci_is_pcie(bridge) &&
           pci_pcie_type(bridge) == PCI_EXP_TYPE_UPSTREAM;
}

/*
 * Walk a PEX8747 upstream bridge's subordinate hierarchy to detect sibling
 * Tesla M10 dies bound to a foreign driver (such as stock nvidia.ko, which
 * lacks PCIe AER error_detected recovery). Uses READ_ONCE(dev->driver) and
 * bounded depth so probe never acquires another device's device_lock.
 */
static bool nv_rs_m10_find_foreign_sibling_bus(struct pci_bus *bus,
                                               struct pci_dev *self,
                                               int depth,
                                               struct pci_dev **conflict,
                                               const char **conflict_driver)
{
    struct pci_dev *dev;

    if (!bus || depth > 4)
        return false;
    list_for_each_entry(dev, &bus->devices, bus_list) {
        if (dev != self && nv_rs_is_tesla_m10_pdev(dev)) {
            struct pci_driver *drv = READ_ONCE(dev->driver);
            if (drv && drv->name && strcmp(drv->name, "nvidia_rs") != 0) {
                *conflict = dev;
                *conflict_driver = drv->name;
                return true;
            }
        }
        if (dev->subordinate &&
            nv_rs_m10_find_foreign_sibling_bus(dev->subordinate, self,
                                               depth + 1, conflict,
                                               conflict_driver))
            return true;
    }
    return false;
}

static int nv_rs_m10_check_foreign_siblings(struct pci_dev *pdev,
                                            struct pci_dev *bridge)
{
    struct pci_dev *conflict = NULL;
    const char *conflict_driver = NULL;

    if (!nv_rs_m10_bridge_is_switch_upstream(bridge) || !bridge->subordinate)
        return 0;
    if (nv_rs_m10_find_foreign_sibling_bus(bridge->subordinate, pdev, 0,
                                           &conflict, &conflict_driver)) {
        dev_err(&pdev->dev,
                "nvidia_rs: refusing M10 probe on %s: sibling die %s on shared PEX8747 bridge %s is bound to foreign driver '%s'; bind all 4 dies to nvidia_rs (do not split with stock nvidia.ko)\n",
                pci_name(pdev), pci_name(conflict), pci_name(bridge),
                conflict_driver);
        return -EBUSY;
    }
    return 0;
}

#define NV_RS_MAX_BOUND_GPUS 32

struct nv_rs_bound_gpu {
    bool in_use;
    bool is_m10;
    bool aer_faulted;
    bool aer_perm_failed;
    bool aer_needs_rebind;
    bool aer_slot_reset_ok;
    bool aer_disabled;
    struct pci_dev *pdev;
    struct pci_dev *card_bridge;
    struct nv_rs_pci *lease;
    struct nv_rs_gpu_owner *owner;
};

static DEFINE_MUTEX(nv_rs_aer_lock);
static struct nv_rs_bound_gpu nv_rs_bound_gpus[NV_RS_MAX_BOUND_GPUS];

static struct nv_rs_bound_gpu *nv_rs_bound_find_locked(struct pci_dev *pdev)
{
    int i;

    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        if (nv_rs_bound_gpus[i].in_use && nv_rs_bound_gpus[i].pdev == pdev)
            return &nv_rs_bound_gpus[i];
    }
    return NULL;
}

static bool nv_rs_pdev_is_aer_fenced(struct pci_dev *pdev)
{
    struct nv_rs_bound_gpu *entry;
    bool fenced;

    if (!pdev)
        return false;
    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    fenced = entry && (entry->aer_faulted || entry->aer_perm_failed ||
                       entry->aer_needs_rebind ||
                       nv_rs_pci_is_aer_fenced(entry->lease));
    mutex_unlock(&nv_rs_aer_lock);
    return fenced;
}

static void nv_rs_bound_register(struct pci_dev *pdev, struct nv_rs_pci *lease,
                                 struct nv_rs_gpu_owner *owner)
{
    int i;

    if (!pdev || !lease || !owner)
        return;
    mutex_lock(&nv_rs_aer_lock);
    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        if (!nv_rs_bound_gpus[i].in_use) {
            if (!nv_rs_pci_get(lease))
                break;
            nv_rs_bound_gpus[i].in_use = true;
            nv_rs_bound_gpus[i].is_m10 = nv_rs_is_tesla_m10_pdev(pdev);
            nv_rs_bound_gpus[i].aer_faulted = false;
            nv_rs_bound_gpus[i].aer_perm_failed = false;
            nv_rs_bound_gpus[i].aer_needs_rebind = false;
            nv_rs_bound_gpus[i].aer_slot_reset_ok = false;
            nv_rs_bound_gpus[i].aer_disabled = false;
            nv_rs_bound_gpus[i].pdev = pdev;
            nv_rs_bound_gpus[i].card_bridge = nv_rs_m10_card_bridge(pdev);
            nv_rs_bound_gpus[i].lease = lease;
            nv_rs_bound_gpus[i].owner = owner;
            break;
        }
    }
    mutex_unlock(&nv_rs_aer_lock);
}

static void nv_rs_bound_unregister(struct pci_dev *pdev)
{
    struct nv_rs_pci *lease = NULL;
    struct nv_rs_bound_gpu *entry;

    if (!pdev)
        return;
    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (entry) {
        lease = entry->lease;
        memset(entry, 0, sizeof(*entry));
    }
    mutex_unlock(&nv_rs_aer_lock);
    if (lease)
        nv_rs_pci_put(lease);
}

static bool nv_rs_aer_same_domain(const struct nv_rs_bound_gpu *a,
                                  const struct nv_rs_bound_gpu *b)
{
    if (a == b)
        return true;
    return a->is_m10 && b->is_m10 && a->card_bridge &&
           a->card_bridge == b->card_bridge;
}

static void nv_rs_aer_sync_device_irqs(struct pci_dev *pdev)
{
    unsigned int i;
    unsigned int limit;

    if (!pdev)
        return;
    limit = pdev->msix_enabled ? 64u : 1u;
    for (i = 0; i < limit; i++) {
        int irq = pci_irq_vector(pdev, i);
        if (irq <= 0)
            break;
        synchronize_irq(irq);
    }
}

/*
 * Drain PCIe in-flight transactions (PCI_EXP_DEVSTA_TRPND, e.g. GM107 GEQUAL
 * semaphore reads or 0x100c10 sysmembar flush writes) after clearing
 * PCI_COMMAND_MASTER. Sleeps via pci_wait_for_pending_transaction(), so MUST
 * NEVER be called while holding nv_rs_aer_lock, nv_rs_rmapi_lock, or spinlocks.
 */
static bool nv_rs_pci_drain_trpnd_unlocked(struct pci_dev *pdev)
{
    u16 cmd = 0;

    if (!pdev || pci_dev_is_disconnected(pdev))
        return true;
    if (pci_read_config_word(pdev, PCI_COMMAND, &cmd) != PCIBIOS_SUCCESSFUL ||
        cmd == 0xffff)
        return true;
    if (!pci_wait_for_pending_transaction(pdev)) {
        dev_warn(&pdev->dev,
                 "nvidia_rs: PCIe pending transactions (TRPND) did not drain on %s after clearing bus master\n",
                 pci_name(pdev));
        return false;
    }
    return true;
}

static void nv_rs_aer_fence_domain_locked(struct nv_rs_bound_gpu *src,
                                          bool perm_failure)
{
    int i;

    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        struct nv_rs_bound_gpu *e = &nv_rs_bound_gpus[i];

        if (!e->in_use || !nv_rs_aer_same_domain(src, e))
            continue;
        e->aer_faulted = true;
        e->aer_slot_reset_ok = false;
        if (perm_failure)
            e->aer_perm_failed = true;
        nv_rs_pci_set_aer_fenced(e->lease, true);
        /* Stop bus-mastering across EVERY sibling in the fault domain (including
         * dies that previously passed slot_reset before a later sibling failed). */
        pci_clear_master(e->pdev);
        if (perm_failure) {
            nv_rs_pci_mark_removed(e->lease);
            if (e->owner)
                nv_rs_gpu_mark_removed(nv_rs_gpu_owner_state(e->owner));
        }
        if (e != src) {
            dev_err(&e->pdev->dev,
                    "nvidia_rs: card-wide PCIe AER fence propagated from sibling %s on shared bridge %s (%s)\n",
                    pci_name(src->pdev),
                    src->card_bridge ? pci_name(src->card_bridge) : "unknown",
                    perm_failure ? "permanent disconnect" : "frozen");
        }
    }
}

static void nv_rs_aer_latch_rebind_locked(struct nv_rs_bound_gpu *src,
                                          bool mark_removed)
{
    int i;

    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        struct nv_rs_bound_gpu *e = &nv_rs_bound_gpus[i];

        if (!e->in_use || !nv_rs_aer_same_domain(src, e))
            continue;
        e->aer_needs_rebind = true;
        nv_rs_pci_set_aer_fenced(e->lease, true);
        pci_clear_master(e->pdev);
        if (mark_removed) {
            nv_rs_pci_mark_removed(e->lease);
            if (e->owner)
                nv_rs_gpu_mark_removed(nv_rs_gpu_owner_state(e->owner));
        }
    }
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
        if (!m10_probe_only && nv_rs_is_tesla_m10_pdev(pdev) &&
            nv_rs_pci_target_matches(pci_target, pci_name(pdev)) &&
            nv_rs_m10_verified_end_ok()) {
            if (m10_runtime) {
                struct pci_dev *bridge = nv_rs_m10_card_bridge(pdev);
                error = nv_rs_m10_check_foreign_siblings(pdev, bridge);
                if (error)
                    return error;
                dev_info(&pdev->dev,
                         "M10 runtime admitted for %s (%s, heap_end=%#llx)\n",
                         pci_name(pdev),
                         nv_rs_is_hypervisor() ? "guest" : "bare-metal",
                         m10_verified_end ? m10_verified_end : nv_rs_m10_video_end());
                if (nv_rs_m10_bridge_is_switch_upstream(bridge)) {
                    dev_warn(&pdev->dev,
                             "nvidia_rs: Tesla M10 %s shares PEX8747 PCIe AER fault domain (%s) across all 4 sibling dies; bind all 4 dies to nvidia_rs and do not split with stock nvidia.ko (which lacks error_detected recovery)\n",
                             pci_name(pdev), pci_name(bridge));
                } else {
                    dev_info(&pdev->dev,
                             "nvidia_rs: Tesla M10 %s bound in standalone/VFIO PCIe AER domain (upstream=%s)\n",
                             pci_name(pdev), bridge ? pci_name(bridge) : "root-bus");
                }
                break;
            }
            if (nv_rs_is_hypervisor() &&
                (m10_verified_end == nv_rs_m10_video_end() || m10_test_engine_enable)) {
                dev_info(&pdev->dev,
                         "M10 measured heap end %#llx admitted for guest bring-up\n",
                         m10_verified_end ? m10_verified_end : nv_rs_m10_video_end());
                break;
            }
        }
        dev_info(&pdev->dev,
                 "M10 runtime not enabled (pass m10_runtime=1 for runtime, or m10_probe_only=1 runtime_engines=0 for inventory)\n");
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
    nv_rs_pci_set_probe_boot0(lease, info.boot0);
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
    pci_save_state(pdev);
    nv_rs_bound_register(pdev, lease, owner);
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
/*
 * Single-die non-AER wedge fence (e.g. GM107 internal FB_TIMEOUT 0xbad0fbxx
 * where runtime_stop fails during unbind while PCIe link and PEX8747 sibling
 * dies remain healthy).
 *
 * Fences ONLY `pdev` (leaving sibling M10 dies untouched), clears
 * PCI_COMMAND_MASTER so uvm_node.c's nv_rs_uvm_maxwell_stopped() contract is
 * immediately satisfied (stopping UVM retirement retries), revokes lingering
 * BAR/USERD VMAs, drains device IRQs, and sets aer_fenced so nv_rs_pci_release
 * skips writing m10_saved_pmc to the wedged die.
 */
void nv_rs_pci_fence_wedged_single(struct pci_dev *pdev)
{
    struct nv_rs_gpu_owner *owner;
    struct nv_rs_pci *lease = NULL;
    struct nv_rs_bound_gpu *entry;
    u16 cmd = 0;

    if (!pdev)
        return;
    owner = pci_get_drvdata(pdev);
    if (owner)
        lease = nv_rs_gpu_owner_pci(owner);

    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (entry) {
        if (!lease)
            lease = entry->lease;
        if (!owner)
            owner = entry->owner;
        entry->aer_faulted = true;
        entry->aer_perm_failed = true;
        entry->aer_needs_rebind = true;
        entry->aer_slot_reset_ok = false;
    }
    if (lease) {
        nv_rs_pci_set_aer_fenced(lease, true);
        nv_rs_pci_mark_removed(lease);
    }
    if (owner)
        nv_rs_gpu_mark_removed(nv_rs_gpu_owner_state(owner));
    pci_clear_master(pdev);
    if (pci_read_config_word(pdev, PCI_COMMAND, &cmd) == PCIBIOS_SUCCESSFUL &&
        (cmd & PCI_COMMAND_MASTER))
        pci_write_config_word(pdev, PCI_COMMAND, cmd & ~PCI_COMMAND_MASTER);
    mutex_unlock(&nv_rs_aer_lock);

    (void)nv_rs_pci_drain_trpnd_unlocked(pdev);
    (void)nv_rs_rmapi_revoke_pci_io(pdev);
    nv_rs_aer_sync_device_irqs(pdev);
}

/*
 * Verify that `pdev` is a Tesla M10 endpoint isolated as the sole function on
 * its own dedicated PCIe switch Downstream Port secondary bus (PEX8747 layout:
 * 44:00.0, 45:00.0, 46:00.0, 47:00.0), with no sibling devices or child buses.
 * Rejects root ports (VFIO/host root bus), upstream bridges, and shared buses.
 */
bool nv_rs_m10_can_reset_single_die_bus(struct pci_dev *pdev)
{
    struct pci_bus *bus;
    struct pci_dev *bridge;

    if (!nv_rs_is_tesla_m10_pdev(pdev) || pdev->subordinate)
        return false;
    bus = pdev->bus;
    if (!bus || !bus->self)
        return false;
    bridge = bus->self;
    if (!pci_is_pcie(bridge) || pci_pcie_type(bridge) != PCI_EXP_TYPE_DOWNSTREAM)
        return false;
    if (!list_is_singular(&bus->devices) ||
        list_first_entry(&bus->devices, struct pci_dev, bus_list) != pdev)
        return false;
    if (!list_empty(&bus->children))
        return false;
    return true;
}

/*
 * Tier 2 per-die recovery helper: issues a Secondary Bus Reset ONLY on the
 * isolated PEX8747 Downstream Port above `pdev` after verifying topology
 * isolation (-EXDEV) and full DMA/TRPND/VMA/fd quiescence (-EBUSY), leaving
 * PEX8747 sibling dies 1..3 completely untouched. Restores BAR decoding and
 * BAR5 I/O quirk afterward while keeping PCI_COMMAND_MASTER cleared.
 */
int nv_rs_m10_try_reset_wedged_die_bus(struct pci_dev *pdev)
{
    u16 cmd = 0;
    u16 devsta = 0;
    int rc;

    if (!pdev)
        return -EINVAL;
    if (!nv_rs_m10_can_reset_single_die_bus(pdev))
        return -EXDEV;
    if (!nv_rs_pdev_is_aer_fenced(pdev))
        return -EBUSY;
    if (pci_dev_is_disconnected(pdev) ||
        pci_read_config_word(pdev, PCI_COMMAND, &cmd) != PCIBIOS_SUCCESSFUL ||
        cmd == 0xffff || (cmd & PCI_COMMAND_MASTER))
        return -EBUSY;
    if (pcie_capability_read_word(pdev, PCI_EXP_DEVSTA, &devsta) == 0 &&
        (devsta == 0xffff || (devsta & PCI_EXP_DEVSTA_TRPND)))
        return -EBUSY;
    if (nv_rs_rmapi_has_active_clients(pdev))
        return -EBUSY;

    rc = pci_reset_bus(pdev);
    if (rc) {
        dev_warn(&pdev->dev,
                 "nvidia_rs: isolated PEX8747 downstream-port bus reset failed on %s (%d)\n",
                 pci_name(pdev), rc);
        return rc;
    }

    pci_restore_state(pdev);
    nv_rs_m10_disable_io_bar5(pdev);
    pci_clear_master(pdev);
    if (pci_read_config_word(pdev, PCI_COMMAND, &cmd) == PCIBIOS_SUCCESSFUL &&
        cmd != 0xffff && (cmd & PCI_COMMAND_MASTER))
        pci_write_config_word(pdev, PCI_COMMAND, cmd & ~PCI_COMMAND_MASTER);
    dev_info(&pdev->dev,
             "nvidia_rs: completed isolated PEX8747 downstream-port bus reset on wedged die %s (siblings untouched)\n",
             pci_name(pdev));
    return 0;
}

static void nv_rs_remove(struct pci_dev *pdev)
{
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
    int stop_err;
    if (!owner) return;
    nv_rs_hwmon_unregister(pdev);
    nv_rs_rmapi_node_gpu_remove(pdev);
    /* Ensure runtime teardown has run before checking runtime_stop_failed or
     * calling nv_rs_gpu_owner_remove() (which may release/free owner and drop
     * its PCI lease). Idempotent if nv_rs_rmapi_node_gpu_remove() already ran
     * it; essential if RMAPI node registration failed or was skipped at probe. */
    stop_err = nv_rs_gpu_owner_runtime_stop(owner);
    if (stop_err || nv_rs_gpu_owner_runtime_stop_failed(owner)) {
        dev_warn(&pdev->dev,
                 "nvidia_rs: runtime teardown failed (%d) during remove; fencing wedged die %s (siblings untouched)\n",
                 stop_err, pci_name(pdev));
        nv_rs_pci_fence_wedged_single(pdev);
        if (m10_reset_wedged_on_remove) {
            int rst_err = nv_rs_m10_try_reset_wedged_die_bus(pdev);
            if (rst_err)
                dev_warn(&pdev->dev,
                         "nvidia_rs: skipped isolated downstream-port bus reset on wedged die %s (%d)\n",
                         pci_name(pdev), rst_err);
        }
    }
    nv_rs_bound_unregister(pdev);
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
    if (nv_rs_pdev_is_aer_fenced(pdev)) {
        dev_warn(dev, "nvidia_rs: refusing PM suspend while GPU is PCIe AER-fenced\n");
        return -EIO;
    }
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
    if (nv_rs_pdev_is_aer_fenced(pdev)) {
        dev_warn(dev, "nvidia_rs: refusing PM resume while GPU is PCIe AER-fenced\n");
        return -EIO;
    }
    gpu = nv_rs_gpu_owner_state(owner);
    decision = nv_rs_gpu_pm_resume_begin(gpu, &flags, &gpu_id);
    if (decision < 0)
        return -EIO;
    if (decision == 0)
        return 0;

    pci_set_power_state(pdev, PCI_D0);
    pci_restore_state(pdev);
    nv_rs_m10_disable_io_bar5(pdev);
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
    struct pci_dev *pdev = to_pci_dev(dev);
    int error;

    if (nv_rs_pdev_is_aer_fenced(pdev))
        return -EIO;
    error = nv_rs_pm_do_suspend(dev, NV_RS_PM_ACTION_STANDBY);
    if (error) {
        struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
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
    struct pci_dev *pdev = to_pci_dev(dev);
    int error;

    if (nv_rs_pdev_is_aer_fenced(pdev))
        return -EIO;
    error = nv_rs_pm_do_suspend(dev, NV_RS_PM_ACTION_HIBERNATE);
    if (error) {
        struct nv_rs_gpu_owner *owner = pci_get_drvdata(pdev);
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
    if (nv_rs_pdev_is_aer_fenced(pdev)) {
        dev_warn(dev, "nvidia_rs: refusing runtime suspend while GPU is PCIe AER-fenced\n");
        return -EIO;
    }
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
    if (nv_rs_pdev_is_aer_fenced(pdev)) {
        dev_warn(dev, "nvidia_rs: refusing runtime resume while GPU is PCIe AER-fenced\n");
        return -EIO;
    }
    gpu = nv_rs_gpu_owner_state(owner);
    decision = nv_rs_gpu_pm_runtime_resume(gpu, &flags);
    if (decision < 0)
        return -EIO;
    if (decision == 1) {
        pci_set_power_state(pdev, PCI_D0);
        pci_restore_state(pdev);
        nv_rs_m10_disable_io_bar5(pdev);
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

/*
 * PCIe AER error recovery policy (card-wide for 4-die Tesla M10):
 *  - On frozen/perm_failure: immediately fence BAR0/BAR1/BAR2/DMA/IRQ and
 *    clear bus-mastering across ALL bound sibling dies sharing the PEX8747
 *    upstream bridge, revoke all userspace remap_pfn_range BAR/USERD VMAs and
 *    synchronize active IRQs outside nv_rs_aer_lock.
 *  - Fail-closed post-reset policy: a secondary bus reset wipes GM107 back to
 *    cold reset (untrained VRAM, wiped FECS/FIFO/page tables). If ANY sibling
 *    in the fault domain had active runtime engines or open RMAPI device fds,
 *    latch aer_needs_rebind across the entire domain so resume() keeps the
 *    card permanently fenced/removed until clean unbind/rebind (never exposing
 *    a cold post-reset GPU to stale live contexts). Completely idle/unopened
 *    dies unfence on resume() only if every sibling passes exact BOOT0 check.
 */
static pci_ers_result_t nv_rs_aer_error_detected(struct pci_dev *pdev,
                                                 pci_channel_state_t state)
{
    struct nv_rs_bound_gpu *entry;
    struct pci_dev *sib_devs[NV_RS_MAX_BOUND_GPUS];
    int i, sib_count = 0;
    bool perm_failure = (state == pci_channel_io_perm_failure);
    bool domain_was_active = false;
    bool had_open_io = false;
    bool need_revoke = false;
    pci_ers_result_t res;

    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (!entry) {
        mutex_unlock(&nv_rs_aer_lock);
        return perm_failure ? PCI_ERS_RESULT_DISCONNECT
                            : PCI_ERS_RESULT_CAN_RECOVER;
    }

    switch (state) {
    case pci_channel_io_perm_failure:
        dev_err(&pdev->dev,
                "nvidia_rs: PCIe AER permanent failure detected; disconnecting %s\n",
                entry->is_m10 ? "M10 card fault domain" : "GPU");
        nv_rs_aer_fence_domain_locked(entry, true);
        need_revoke = true;
        res = PCI_ERS_RESULT_DISCONNECT;
        break;
    case pci_channel_io_frozen:
        dev_err(&pdev->dev,
                "nvidia_rs: PCIe AER link frozen detected; fencing %s and requesting slot reset\n",
                entry->is_m10 ? "all sibling M10 dies" : "GPU");
        nv_rs_aer_fence_domain_locked(entry, false);
        need_revoke = true;
        res = entry->aer_perm_failed ? PCI_ERS_RESULT_DISCONNECT
                                     : PCI_ERS_RESULT_NEED_RESET;
        break;
    case pci_channel_io_normal:
    default:
        if (entry->aer_perm_failed) {
            res = PCI_ERS_RESULT_DISCONNECT;
        } else if (entry->aer_faulted) {
            need_revoke = true;
            res = PCI_ERS_RESULT_NEED_RESET;
        } else {
            dev_warn(&pdev->dev,
                     "nvidia_rs: PCIe AER non-fatal error reported; link remains active\n");
            res = PCI_ERS_RESULT_CAN_RECOVER;
        }
        break;
    }

    if (need_revoke) {
        for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
            struct nv_rs_bound_gpu *e = &nv_rs_bound_gpus[i];

            if (!e->in_use || !nv_rs_aer_same_domain(entry, e))
                continue;
            if (e->aer_needs_rebind || nv_rs_gpu_owner_runtime_is_started(e->owner))
                domain_was_active = true;
            sib_devs[sib_count++] = pci_dev_get(e->pdev);
        }
    }
    mutex_unlock(&nv_rs_aer_lock);

    if (!need_revoke)
        return res;

    /* Drain TRPND, revoke userspace BAR/USERD VMAs, and drain in-flight IRQs
     * outside nv_rs_aer_lock so sleeping calls never invert lock hierarchy. */
    for (i = 0; i < sib_count; i++) {
        if (!perm_failure)
            (void)nv_rs_pci_drain_trpnd_unlocked(sib_devs[i]);
        if (nv_rs_rmapi_revoke_pci_io(sib_devs[i]))
            had_open_io = true;
        nv_rs_aer_sync_device_irqs(sib_devs[i]);
    }

    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (entry) {
        if (domain_was_active || had_open_io)
            nv_rs_aer_latch_rebind_locked(entry, perm_failure);
        if (!entry->aer_disabled && pci_is_enabled(pdev)) {
            pci_clear_master(pdev);
            pci_disable_device(pdev);
            entry->aer_disabled = true;
        }
        if (entry->aer_perm_failed)
            res = PCI_ERS_RESULT_DISCONNECT;
    }
    mutex_unlock(&nv_rs_aer_lock);

    for (i = 0; i < sib_count; i++)
        pci_dev_put(sib_devs[i]);
    return res;
}

static void nv_rs_aer_fence_and_drain_failed_reset(struct nv_rs_bound_gpu *entry)
{
    struct pci_dev *sib_devs[NV_RS_MAX_BOUND_GPUS];
    int i, sib_count = 0;

    nv_rs_aer_fence_domain_locked(entry, true);
    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        struct nv_rs_bound_gpu *e = &nv_rs_bound_gpus[i];

        if (!e->in_use || !nv_rs_aer_same_domain(entry, e))
            continue;
        sib_devs[sib_count++] = pci_dev_get(e->pdev);
    }
    mutex_unlock(&nv_rs_aer_lock);

    for (i = 0; i < sib_count; i++) {
        (void)nv_rs_pci_drain_trpnd_unlocked(sib_devs[i]);
        pci_dev_put(sib_devs[i]);
    }
}

static pci_ers_result_t nv_rs_aer_slot_reset(struct pci_dev *pdev)
{
    struct nv_rs_bound_gpu *entry;
    u32 boot0 = 0;
    int err;

    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (!entry) {
        mutex_unlock(&nv_rs_aer_lock);
        return PCI_ERS_RESULT_RECOVERED;
    }
    if (entry->aer_perm_failed || pci_dev_is_disconnected(pdev)) {
        nv_rs_aer_fence_domain_locked(entry, true);
        mutex_unlock(&nv_rs_aer_lock);
        return PCI_ERS_RESULT_DISCONNECT;
    }
    /* Normalize enable_cnt even under asymmetric AER callbacks where
     * error_detected() ran on a sibling die but not this die before reset. */
    if (!entry->aer_disabled && pci_is_enabled(pdev)) {
        pci_clear_master(pdev);
        pci_disable_device(pdev);
        entry->aer_disabled = true;
    }
    err = pci_enable_device_mem(pdev);
    if (err) {
        dev_err(&pdev->dev,
                "nvidia_rs: PCIe AER slot_reset pci_enable_device_mem failed (%d)\n",
                err);
        nv_rs_aer_fence_and_drain_failed_reset(entry);
        return PCI_ERS_RESULT_DISCONNECT;
    }
    entry->aer_disabled = false;

    pci_restore_state(pdev);
    nv_rs_m10_disable_io_bar5(pdev);
    pci_save_state(pdev);

    err = nv_rs_pci_aer_probe_boot0(entry->lease, &boot0);
    if (err || (entry->is_m10 && !nv_rs_is_gm107_boot_id(boot0))) {
        dev_err(&pdev->dev,
                "nvidia_rs: PCIe AER slot_reset BAR0 BOOT0 check failed (err=%d boot0=0x%08x); failing closed across fault domain\n",
                err, boot0);
        nv_rs_aer_fence_and_drain_failed_reset(entry);
        return PCI_ERS_RESULT_DISCONNECT;
    }
    if (!entry->aer_needs_rebind)
        pci_set_master(pdev);
    else
        pci_clear_master(pdev);
    entry->aer_slot_reset_ok = true;
    dev_info(&pdev->dev,
             "nvidia_rs: PCIe AER slot_reset succeeded (boot0=0x%08x%s)\n",
             boot0, entry->aer_needs_rebind ? ", fail-closed pending rebind" : "");
    mutex_unlock(&nv_rs_aer_lock);
    return PCI_ERS_RESULT_RECOVERED;
}

static void nv_rs_aer_resume(struct pci_dev *pdev)
{
    struct nv_rs_bound_gpu *entry;
    int i;
    bool domain_healthy = true;
    bool domain_needs_rebind = false;
    bool unfence_rmapi = false;

    mutex_lock(&nv_rs_aer_lock);
    entry = nv_rs_bound_find_locked(pdev);
    if (!entry) {
        mutex_unlock(&nv_rs_aer_lock);
        return;
    }
    for (i = 0; i < NV_RS_MAX_BOUND_GPUS; i++) {
        struct nv_rs_bound_gpu *e = &nv_rs_bound_gpus[i];

        if (!e->in_use || !nv_rs_aer_same_domain(entry, e))
            continue;
        if (e->aer_needs_rebind)
            domain_needs_rebind = true;
        if (e->aer_perm_failed || (e->aer_faulted && !e->aer_slot_reset_ok)) {
            domain_healthy = false;
            break;
        }
    }
    if (!domain_healthy) {
        dev_err(&pdev->dev,
                "nvidia_rs: PCIe AER resume refused; fault domain did not cleanly recover\n");
        nv_rs_aer_fence_domain_locked(entry, true);
        mutex_unlock(&nv_rs_aer_lock);
        return;
    }
    if (domain_needs_rebind) {
        dev_warn(&pdev->dev,
                 "nvidia_rs: PCIe AER link recovered, but pre-reset GPU state was active; keeping fault domain fail-closed until clean unbind/rebind\n");
        nv_rs_aer_latch_rebind_locked(entry, true);
        mutex_unlock(&nv_rs_aer_lock);
        return;
    }
    entry->aer_faulted = false;
    entry->aer_slot_reset_ok = false;
    nv_rs_pci_set_aer_fenced(entry->lease, false);
    unfence_rmapi = true;
    dev_info(&pdev->dev,
             "nvidia_rs: PCIe AER recovery complete on idle device; device unfenced\n");
    mutex_unlock(&nv_rs_aer_lock);

    if (unfence_rmapi)
        nv_rs_rmapi_unfence_pci_io(pdev);
}

static const struct pci_error_handlers nv_rs_err_handler = {
    .error_detected = nv_rs_aer_error_detected,
    .slot_reset     = nv_rs_aer_slot_reset,
    .resume         = nv_rs_aer_resume,
};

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
    .err_handler = &nv_rs_err_handler,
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
