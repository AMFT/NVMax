// SPDX-License-Identifier: GPL-2.0
/*
 * Repeatable offline test suite for Phase 2 Tesla M10 C kernel shims:
 *   - Card-wide PEX8747 PCIe AER fencing, IO revocation, IRQ sync, and
 *     fail-closed post-reset policy (active/opened vs idle dies)
 *   - Failed-sibling matrix (BOOT0 poison/mismatch/non-GM107, enable failure,
 *     retroactive pci_clear_master + fail-closed resume)
 *   - Asymmetric AER callback orders & enable_cnt balance
 *   - PM suspend / resume / freeze / runtime_suspend / runtime_resume racing AER
 *   - Probe-time foreign-sibling detection (-EBUSY when sibling bound to nvidia)
 *   - 2x M10 (8-die) isolation behind outer PEX8748 + VFIO fallback domains
 *   - BAR5 I/O quirk, .04 board validator, handoff arming, multi-BDF/bare-metal
 *     gating, and per-SKU hwmon (53W clamped [25W, 75W] vs V100 300W/83C/90C)
 *
 * Compiles the real kernel-open/nvidia/ C sources directly with zero hardware
 * access.
 */
#include <linux/nv_rs_aer_mock.h>
#include "gpu_bridge.h"
#include "gpu_owner.h"
#include "rmapi_node.h"

bool nv_mock_hypervisor = false;
int nv_mock_sync_irq_calls = 0;
int nv_mock_last_sync_irq = 0;

void nv_mock_on_mutex_lock(struct mutex *m) { (void)m; }
void nv_mock_on_mutex_unlock(struct mutex *m) { (void)m; }
void nv_mock_on_sync_irq(unsigned int irq) { (void)irq; }
struct file *nv_mock_fget(unsigned int fd) { (void)fd; return NULL; }

static int nv_mock_mark_removed_calls = 0;
static int nv_mock_pm_suspend_begin_calls = 0;
static int nv_mock_pm_resume_begin_calls = 0;
static int nv_mock_pm_runtime_suspend_calls = 0;
static int nv_mock_pm_runtime_resume_calls = 0;

#define MAX_MOCK_RMAPI_TRACK 16
static struct {
    struct pci_dev *pdev;
    bool open_fds;
    int active_io_vmas;
    bool io_fenced;
    int revoke_calls;
    int unfence_calls;
} nv_mock_rmapi[MAX_MOCK_RMAPI_TRACK];
static int nv_mock_rmapi_count = 0;

static void mock_rmapi_reset(void)
{
    memset(nv_mock_rmapi, 0, sizeof(nv_mock_rmapi));
    nv_mock_rmapi_count = 0;
}

static void mock_rmapi_track(struct pci_dev *pdev, bool has_open_fds)
{
    assert(nv_mock_rmapi_count < MAX_MOCK_RMAPI_TRACK);
    nv_mock_rmapi[nv_mock_rmapi_count].pdev = pdev;
    nv_mock_rmapi[nv_mock_rmapi_count].open_fds = has_open_fds;
    nv_mock_rmapi[nv_mock_rmapi_count].io_fenced = false;
    nv_mock_rmapi[nv_mock_rmapi_count].revoke_calls = 0;
    nv_mock_rmapi[nv_mock_rmapi_count].unfence_calls = 0;
    nv_mock_rmapi_count++;
}

static int mock_rmapi_find(struct pci_dev *pdev)
{
    for (int i = 0; i < nv_mock_rmapi_count; i++) {
        if (nv_mock_rmapi[i].pdev == pdev)
            return i;
    }
    return -1;
}

/* External Rust/RMAPI/modeset symbols required to link the C shims standalone */
u64 nv_rs_m10_video_end(void) { return 0x1fb8b0000ULL; }
bool nv_rs_pci_admitted(u8 c, u32 s, u16 v, u16 d, u16 sv, u16 sd)
{
    (void)c; (void)s; (void)v; (void)d; (void)sv; (void)sd;
    return true;
}
int nv_rs_gpu_pm_suspend_begin(void *s, u32 a, bool r, u32 *g)
{
    (void)s; (void)a; (void)r; (void)g;
    nv_mock_pm_suspend_begin_calls++;
    return 1;
}
void nv_rs_gpu_pm_suspend_rollback(void *s) { (void)s; }
int nv_rs_gpu_pm_resume_begin(void *s, u32 *f, u32 *g)
{
    (void)s; (void)f; (void)g;
    nv_mock_pm_resume_begin_calls++;
    return 1;
}
void nv_rs_gpu_pm_resume_finish(void *s) { (void)s; }
int nv_rs_gpu_pm_runtime_suspend(void *s, bool r)
{
    (void)s; (void)r;
    nv_mock_pm_runtime_suspend_calls++;
    return 1;
}
int nv_rs_gpu_pm_runtime_resume(void *s, u32 *f)
{
    (void)s; (void)f;
    nv_mock_pm_runtime_resume_calls++;
    return 1;
}
int nv_rs_gpu_pm_verify_alive(void *s) { (void)s; return 0; }
void nv_rs_modeset_notify_suspend(u32 g) { (void)g; }
void nv_rs_modeset_notify_resume(u32 g) { (void)g; }
int nv_rs_rmapi_node_gpu_add(struct pci_dev *p, u32 b) { (void)p; (void)b; return 0; }
void nv_rs_rmapi_node_gpu_remove(struct pci_dev *p) { (void)p; }
int nv_rs_rmapi_node_gpu_reader(struct pci_dev *p, int (*r)(void *, u64, u32 *),
                                void (*rel)(void *), void *c)
{
    (void)p; (void)r; (void)rel; (void)c;
    return 0;
}
int nv_rs_rmapi_node_gpu_runtime(struct pci_dev *p, struct nv_rs_gpu_owner *o)
{
    (void)p; (void)o;
    return 0;
}
int nv_rs_gpu_registry_publish(void *s, struct nv_rs_pci *p, struct nv_rs_gpu_key *k)
{
    (void)s; (void)p; (void)k;
    return 0;
}
int nv_rs_gpu_registry_retire(void *s, const struct nv_rs_gpu_key *k)
{
    (void)s; (void)k;
    return 0;
}
static int nv_mock_stop_runtime_rc_by_idx[8];
static int nv_mock_stop_runtime_calls = 0;
static struct nv_rs_gpu_owner *nv_mock_expect_fenced_on_release = NULL;
static bool nv_mock_release_driver_saw_fenced = false;

int nv_rs_gpu_first_open(const struct nv_rs_gpu_key *k)
{
    nv_mock_stop_runtime_calls++;
    if (k && k->index < 8)
        return nv_mock_stop_runtime_rc_by_idx[k->index];
    return 0;
}
size_t nv_rs_gpu_state_size(void) { return 64; }
size_t nv_rs_gpu_state_align(void) { return 8; }
int nv_rs_gpu_prepare_owned(struct nv_rs_pci *p, const struct nv_rs_probe_info *i,
                            void *s, void *o, void (*d)(void *), void (*r)(void *),
                            int (*l)(void *), void (*u)(void *))
{
    (void)p; (void)i; (void)s; (void)o; (void)d; (void)r; (void)l; (void)u;
    return 0;
}
int nv_rs_gpu_set_probe_identity(void *s, u32 d, u32 b, u32 sl, u32 f, u32 fl)
{
    (void)s; (void)d; (void)b; (void)sl; (void)f; (void)fl;
    return 0;
}
void nv_rs_gpu_mark_removed(void *s) { (void)s; nv_mock_mark_removed_calls++; }
void nv_rs_gpu_retry_cleanup(void *s) { (void)s; }

/* External Rust UVM symbols required to compile & link production uvm_node.c */
size_t nv_rs_uvm_file_size(void) { return 64; }
size_t nv_rs_uvm_file_align(void) { return 8; }
int nv_rs_uvm_file_init(void *f) { (void)f; return 0; }
int nv_rs_uvm_route_size(u32 c, size_t *s) { (void)c; *s = 0; return 1; }
int nv_rs_uvm_route_status_offset(u32 c, size_t *o) { (void)c; *o = 0; return -ENOENT; }
int nv_rs_uvm_file_ioctl(void *f, u32 c, u8 *b, size_t l, bool ms, void *mo)
{
    (void)f; (void)c; (void)b; (void)l; (void)ms; (void)mo;
    return 0;
}
int nv_rs_uvm_file_mmap(void *f, void *v, u64 s, u64 e, u64 o, bool srw, bool sm)
{
    (void)f; (void)v; (void)s; (void)e; (void)o; (void)srw; (void)sm;
    return 0;
}
void nv_rs_uvm_file_vma_closed(void *f, u64 s) { (void)f; (void)s; }
void nv_rs_uvm_file_release(void *f) { (void)f; }
void nv_rs_uvm_node_cleanup(void) {}
u32 nv_rs_uvm_service_replayable_faults(u32 *pm, u32 *rp, u32 *cg, u64 *ci, u64 *cv)
{
    *pm = 0; *rp = 0; *cg = 0; *ci = 0; *cv = 0;
    return 0;
}
bool nv_rs_uvm_retry_retirement(void) { return false; }
void nv_rs_rmapi_node_lock(void) {}
void nv_rs_rmapi_node_unlock(void) {}
u32 nv_rs_rmapi_os_page_phys(u64 t, u64 i, u64 *a) { (void)t; (void)i; *a = 0; return 1; }
void nv_rs_rmapi_log_uvm_backing(u64 t, u64 i) { (void)t; (void)i; }
u32 nv_rs_rmapi_handle_rc_fault(u32 g, u64 ip, u64 va, u32 x) { (void)g; (void)ip; (void)va; (void)x; return 0; }

/* Include the actual production C sources */
#include "gpu_owner.c"
#include "pci_adapter.c"
#include "hwmon_adapter.c"
#include "pci_driver.c"
#include "uvm_node.c"

void nv_mock_on_trpnd_wait(struct pci_dev *p)
{
    (void)p;
    /* pci_wait_for_pending_transaction sleeps (msleep): MUST NEVER run under nv_rs_aer_lock! */
    assert(!nv_rs_aer_lock.held);
}

void nv_rs_gpu_release_driver(void *s)
{
    if (nv_mock_expect_fenced_on_release && s == nv_mock_expect_fenced_on_release->gpu) {
        u16 cmd = 0;
        struct nv_rs_pci *lp = nv_mock_expect_fenced_on_release->pci;
        assert(lp && lp->aer_fenced && lp->removed);
        assert(pci_read_config_word(lp->pdev, PCI_COMMAND, &cmd) == 0 && !(cmd & PCI_COMMAND_MASTER));
        nv_mock_release_driver_saw_fenced = true;
    }
}

static void mock_on_kthread_wake(struct task_struct *t)
{
    struct nv_rs_gpu_owner *owner = (struct nv_rs_gpu_owner *)t->data;
    owner->runtime_parked = true;
    owner->runtime_error = 0;
    complete(&owner->runtime_ready);
    owner->runtime_stopped.parked_task = t;
}

/* Verified outside nv_rs_aer_lock! Asserts lock hierarchy at runtime. */
bool nv_rs_rmapi_revoke_pci_io(struct pci_dev *pdev)
{
    int idx;
    assert(!nv_rs_aer_lock.held);
    idx = mock_rmapi_find(pdev);
    if (idx < 0)
        return false;
    nv_mock_rmapi[idx].io_fenced = true;
    nv_mock_rmapi[idx].revoke_calls++;
    return nv_mock_rmapi[idx].open_fds;
}

void nv_rs_rmapi_unfence_pci_io(struct pci_dev *pdev)
{
    int idx;
    assert(!nv_rs_aer_lock.held);
    idx = mock_rmapi_find(pdev);
    if (idx >= 0) {
        nv_mock_rmapi[idx].io_fenced = false;
        nv_mock_rmapi[idx].unfence_calls++;
    }
}

bool nv_rs_rmapi_has_active_clients(struct pci_dev *pdev)
{
    int idx;
    assert(!nv_rs_aer_lock.held);
    idx = mock_rmapi_find(pdev);
    if (idx < 0)
        return false;
    return nv_mock_rmapi[idx].open_fds || nv_mock_rmapi[idx].active_io_vmas > 0;
}

static unsigned int total_checks = 0;
#define CHECK(expr) do { assert(expr); total_checks++; } while (0)

static void put_le32(u8 *p, u32 v)
{
    p[0] = (u8)(v & 0xff);
    p[1] = (u8)((v >> 8) & 0xff);
    p[2] = (u8)((v >> 16) & 0xff);
    p[3] = (u8)((v >> 24) & 0xff);
}

static void init_bus(struct pci_bus *bus, int domain, unsigned char num)
{
    memset(bus, 0, sizeof(*bus));
    bus->domain = domain;
    bus->number = num;
    INIT_LIST_HEAD(&bus->devices);
    INIT_LIST_HEAD(&bus->children);
}

static void init_m10_die(struct pci_dev *dev, struct nv_rs_pci *lease,
                         struct nv_rs_gpu_owner *owner, u32 *bar0_mem,
                         const char *bdf, struct pci_dev *ds_port,
                         int irq_num, u32 boot0)
{
    memset(dev, 0, sizeof(*dev));
    memset(lease, 0, sizeof(*lease));
    memset(owner, 0, sizeof(*owner));
    dev->dev.init_name = bdf;
    dev->vendor = 0x10de;
    dev->device = 0x13bd;
    dev->subsystem_vendor = 0x10de;
    dev->subsystem_device = 0x1160;
    dev->class = (PCI_BASE_CLASS_DISPLAY << 16);
    dev->pcie_type = PCI_EXP_TYPE_ENDPOINT;
    dev->upstream = ds_port;
    dev->enable_cnt = 1;
    dev->master = true;
    dev->dev_refs = 1;
    dev->irq = irq_num;
    dev->cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
    dev->cfg_bar1_lo = 0x90000004u;
    dev->cfg_bar1_hi = 0x0000003bu;
    dev->resource[0] = (struct resource){ .start = 0x90000000, .end = 0x90ffffff, .flags = IORESOURCE_MEM };
    dev->resource[5] = (struct resource){ .start = 0xe000, .end = 0xe07f, .flags = IORESOURCE_IO };
    pci_set_drvdata(dev, owner);
    lease->pdev = dev;
    lease->bar0 = bar0_mem;
    lease->length = 4096;
    lease->probe_boot0 = boot0;
    mutex_init(&lease->access);
    kref_init(&lease->refs);
    owner->pci = lease;
    owner->gpu = (void *)owner;
    bar0_mem[0] = boot0;
}

static void test_aer_idle_card_recovery_and_2card_isolation(void)
{
    /* Outer PEX8748 switch -> Card 0 PEX8747 (4 dies) & Card 1 PEX8747 (4 dies) */
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex8748_up = { .dev = { .init_name = "0000:41:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex8748_ds0 = { .dev = { .init_name = "0000:41:08.0" }, .pcie_type = PCI_EXP_TYPE_DOWNSTREAM, .upstream = &pex8748_up };
    struct pci_dev pex8748_ds1 = { .dev = { .init_name = "0000:41:09.0" }, .pcie_type = PCI_EXP_TYPE_DOWNSTREAM, .upstream = &pex8748_up };

    struct pci_dev c0_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &pex8748_ds0 };
    struct pci_dev c1_up = { .dev = { .init_name = "0000:4a:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &pex8748_ds1 };
    struct pci_dev c0_ds[4], c1_ds[4];
    struct pci_dev c0_dev[4], c1_dev[4];
    struct nv_rs_pci c0_lease[4], c1_lease[4];
    struct nv_rs_gpu_owner c0_owner[4], c1_owner[4];
    u32 c0_bar0[4][4], c1_bar0[4][4];
    const char *c0_bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };
    const char *c1_bdfs[4] = { "0000:4c:00.0", "0000:4d:00.0", "0000:4e:00.0", "0000:4f:00.0" };

    mock_rmapi_reset();
    nv_mock_lt_reset();
    nv_mock_lt.on_wake = mock_on_kthread_wake;
    nv_mock_sync_irq_calls = 0;

    for (int i = 0; i < 4; i++) {
        memset(&c0_ds[i], 0, sizeof(c0_ds[i]));
        c0_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        c0_ds[i].upstream = &c0_up;
        init_m10_die(&c0_dev[i], &c0_lease[i], &c0_owner[i], c0_bar0[i], c0_bdfs[i], &c0_ds[i], 50 + i, 0x1173d0a2u);
        CHECK(nv_rs_m10_card_bridge(&c0_dev[i]) == &c0_up);
        nv_rs_bound_register(&c0_dev[i], &c0_lease[i], &c0_owner[i]);
        mock_rmapi_track(&c0_dev[i], false);

        memset(&c1_ds[i], 0, sizeof(c1_ds[i]));
        c1_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        c1_ds[i].upstream = &c1_up;
        init_m10_die(&c1_dev[i], &c1_lease[i], &c1_owner[i], c1_bar0[i], c1_bdfs[i], &c1_ds[i], 60 + i, 0x1173d0a2u);
        CHECK(nv_rs_m10_card_bridge(&c1_dev[i]) == &c1_up);
        nv_rs_bound_register(&c1_dev[i], &c1_lease[i], &c1_owner[i]);
        mock_rmapi_track(&c1_dev[i], false);
    }

    /* Check BAR1 config address read works under p->access before AER */
    u64 bar1_addr = 0;
    CHECK(nv_rs_pci_bar1_config_address(&c0_lease[0], &bar1_addr) == 0 && bar1_addr == 0x3b90000000ULL);

    /* Frozen AER on Card 0 Die 0 -> all 4 Card 0 dies fenced, IO revoked, master cleared, IRQs synced */
    CHECK(nv_rs_aer_error_detected(&c0_dev[0], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(nv_mock_sync_irq_calls == 4);
    for (int i = 0; i < 4; i++) {
        u32 v = 0;
        CHECK(nv_rs_pci_is_aer_fenced(&c0_lease[i]));
        CHECK(!c0_dev[i].master);
        CHECK(c0_dev[i].trpnd_wait_calls == 1 && c1_dev[i].trpnd_wait_calls == 0);
        CHECK(nv_rs_pci_read32(&c0_lease[i], 0, &v) == -ENODEV);
        CHECK(nv_rs_pci_read32_irq(&c0_lease[i], 0, &v) == -ENODEV);
        CHECK(nv_rs_pci_bar1_config_address(&c0_lease[i], &bar1_addr) == -ENODEV);
        int idx = mock_rmapi_find(&c0_dev[i]);
        CHECK(idx >= 0 && nv_mock_rmapi[idx].io_fenced && nv_mock_rmapi[idx].revoke_calls == 1);
    }
    /* Card 1 behind outer PEX8748 must remain 100% isolated and online */
    for (int i = 0; i < 4; i++) {
        u32 v = 0;
        CHECK(!nv_rs_pci_is_aer_fenced(&c1_lease[i]));
        CHECK(c1_dev[i].master);
        CHECK(nv_rs_pci_read32(&c1_lease[i], 0, &v) == 0 && v == 0x1173d0a2u);
        int idx = mock_rmapi_find(&c1_dev[i]);
        CHECK(idx >= 0 && !nv_mock_rmapi[idx].io_fenced && nv_mock_rmapi[idx].revoke_calls == 0);
    }

    /* PM suspend/resume/freeze/runtime_* MUST refuse while AER-fenced without saving state or disabling */
    int saved_before = c0_dev[1].saved_cnt;
    int enables_before = c0_dev[1].enable_cnt;
    int pm_calls_before = nv_mock_pm_suspend_begin_calls + nv_mock_pm_resume_begin_calls +
                          nv_mock_pm_runtime_suspend_calls + nv_mock_pm_runtime_resume_calls;
    CHECK(nv_rs_pmops_suspend(&c0_dev[1].dev) == -EIO);
    CHECK(nv_rs_pmops_resume(&c0_dev[1].dev) == -EIO);
    CHECK(nv_rs_pmops_freeze(&c0_dev[1].dev) == -EIO);
    CHECK(nv_rs_pmops_runtime_suspend(&c0_dev[1].dev) == -EIO);
    CHECK(nv_rs_pmops_runtime_resume(&c0_dev[1].dev) == -EIO);
    CHECK(c0_dev[1].saved_cnt == saved_before);
    CHECK(c0_dev[1].enable_cnt == enables_before);
    CHECK((nv_mock_pm_suspend_begin_calls + nv_mock_pm_resume_begin_calls +
           nv_mock_pm_runtime_suspend_calls + nv_mock_pm_runtime_resume_calls) == pm_calls_before);

    /* Asymmetric test: error_detected ran ONLY on die 0 & die 2 (skipped die 1 & die 3!),
     * then slot_reset runs on all 4 -> enable_cnt MUST stay balanced at 1 on all 4! */
    CHECK(nv_rs_aer_error_detected(&c0_dev[2], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(c0_dev[0].enable_cnt == 0 && c0_dev[1].enable_cnt == 1 &&
          c0_dev[2].enable_cnt == 0 && c0_dev[3].enable_cnt == 1);

    for (int i = 0; i < 4; i++) {
        c0_dev[i].cfg_cmd = PCI_COMMAND_IO | PCI_COMMAND_MEMORY;
        CHECK(nv_rs_aer_slot_reset(&c0_dev[i]) == PCI_ERS_RESULT_RECOVERED);
        CHECK(c0_dev[i].enable_cnt == 1);
        CHECK(c0_dev[i].master);
        CHECK((c0_dev[i].cfg_cmd & PCI_COMMAND_IO) == 0);
    }
    /* All 4 dies were completely idle -> resume cleanly unfences all 4 + unfences RMAPI IO */
    for (int i = 0; i < 4; i++) {
        u32 v = 0;
        nv_rs_aer_resume(&c0_dev[i]);
        CHECK(!nv_rs_pci_is_aer_fenced(&c0_lease[i]));
        CHECK(nv_rs_pci_read32(&c0_lease[i], 0, &v) == 0 && v == 0x1173d0a2u);
        int idx = mock_rmapi_find(&c0_dev[i]);
        CHECK(idx >= 0 && !nv_mock_rmapi[idx].io_fenced && nv_mock_rmapi[idx].unfence_calls == 1);
    }

    for (int i = 0; i < 4; i++) {
        CHECK(c0_dev[i].dev_refs == 1);
        CHECK(c1_dev[i].dev_refs == 1);
        nv_rs_bound_unregister(&c0_dev[i]);
        nv_rs_bound_unregister(&c1_dev[i]);
    }
}

static void test_aer_active_die_fail_closed_until_rebind(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds[4], dev[4];
    struct nv_rs_pci lease[4];
    struct nv_rs_gpu_owner owner[4];
    u32 bar0[4][4];
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };

    mock_rmapi_reset();
    for (int i = 0; i < 4; i++) {
        memset(&pex_ds[i], 0, sizeof(pex_ds[i]));
        pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        pex_ds[i].upstream = &pex_up;
        init_m10_die(&dev[i], &lease[i], &owner[i], bar0[i], bdfs[i], &pex_ds[i], 70 + i, 0x1173d0a2u);
        nv_rs_bound_register(&dev[i], &lease[i], &owner[i]);
        /* Die 2 has an open CUDA/RMAPI device fd; Die 0 has started runtime */
        mock_rmapi_track(&dev[i], i == 2);
    }
    owner[0].runtime_started = true;

    for (int i = 0; i < 4; i++)
        CHECK(nv_rs_aer_error_detected(&dev[i], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);

    /* slot_reset recovers PCIe link & verifies BOOT0 cleanly, but MUST NOT enable bus-mastering */
    for (int i = 0; i < 4; i++) {
        CHECK(nv_rs_aer_slot_reset(&dev[i]) == PCI_ERS_RESULT_RECOVERED);
        CHECK(!dev[i].master);
        CHECK(nv_rs_pci_is_aer_fenced(&lease[i]));
    }

    /* resume() MUST keep ENTIRE 4-die card fail-closed (aer_fenced + removed + io_fenced + !master) */
    int marks_before = nv_mock_mark_removed_calls;
    for (int i = 0; i < 4; i++) {
        u32 v = 0;
        nv_rs_aer_resume(&dev[i]);
        CHECK(nv_rs_pci_is_aer_fenced(&lease[i]));
        CHECK(lease[i].removed);
        CHECK(!dev[i].master);
        CHECK(nv_rs_pci_read32(&lease[i], 0, &v) == -ENODEV);
        int idx = mock_rmapi_find(&dev[i]);
        CHECK(idx >= 0 && nv_mock_rmapi[idx].io_fenced && nv_mock_rmapi[idx].unfence_calls == 0);
    }
    CHECK(nv_mock_mark_removed_calls > marks_before);

    for (int i = 0; i < 4; i++)
        nv_rs_bound_unregister(&dev[i]);
}

static void test_aer_failed_sibling_matrix(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds[4], dev[4];
    struct nv_rs_pci lease[4];
    struct nv_rs_gpu_owner owner[4];
    u32 bar0[4][4];
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };

    /* Subcase 1..4: Dies 0..2 pass slot_reset (master=true), then Die 3 fails with:
     *   0: BOOT0 poison (0xbadf3000)
     *   1: BOOT0 probe mismatch (0x117000a1 != 0x1173d0a2)
     *   2: non-GM107 BOOT0 (0x140000a1, even if probe_boot0 cleared)
     *   3: pci_enable_device_mem failure (-EIO) */
    for (int mode = 0; mode < 4; mode++) {
        mock_rmapi_reset();
        for (int i = 0; i < 4; i++) {
            memset(&pex_ds[i], 0, sizeof(pex_ds[i]));
            pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
            pex_ds[i].upstream = &pex_up;
            init_m10_die(&dev[i], &lease[i], &owner[i], bar0[i], bdfs[i], &pex_ds[i], 80 + i, 0x1173d0a2u);
            nv_rs_bound_register(&dev[i], &lease[i], &owner[i]);
            mock_rmapi_track(&dev[i], false);
        }

        for (int i = 0; i < 4; i++)
            CHECK(nv_rs_aer_error_detected(&dev[i], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);

        for (int i = 0; i < 3; i++) {
            CHECK(nv_rs_aer_slot_reset(&dev[i]) == PCI_ERS_RESULT_RECOVERED);
            CHECK(dev[i].master);
        }

        if (mode == 0) {
            bar0[3][0] = 0xbadf3000u;
        } else if (mode == 1) {
            bar0[3][0] = 0x117000a1u;
        } else if (mode == 2) {
            lease[3].probe_boot0 = 0;
            bar0[3][0] = 0x140000a1u;
        } else {
            dev[3].enable_fail_rc = -EIO;
        }

        int waits_before[4];
        for (int i = 0; i < 4; i++)
            waits_before[i] = dev[i].trpnd_wait_calls;

        CHECK(nv_rs_aer_slot_reset(&dev[3]) == PCI_ERS_RESULT_DISCONNECT);

        /* Retroactive cleanup: Dies 0..2 MUST now have master==false, TRPND drained, aer_fenced, removed! */
        for (int i = 0; i < 4; i++) {
            u32 v = 0;
            CHECK(!dev[i].master);
            CHECK(dev[i].trpnd_wait_calls == waits_before[i] + 1);
            CHECK(nv_rs_pci_is_aer_fenced(&lease[i]));
            CHECK(lease[i].removed);
            nv_rs_aer_resume(&dev[i]);
            CHECK(nv_rs_pci_is_aer_fenced(&lease[i]));
            CHECK(nv_rs_pci_read32(&lease[i], 0, &v) == -ENODEV);
        }

        for (int i = 0; i < 4; i++)
            nv_rs_bound_unregister(&dev[i]);
    }
}

static void test_aer_asymmetric_skip_slot_reset_and_perm_after_frozen(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds = { .pcie_type = PCI_EXP_TYPE_DOWNSTREAM, .upstream = &pex_up };
    struct pci_dev dev;
    struct nv_rs_pci lease;
    struct nv_rs_gpu_owner owner;
    u32 bar0[4];

    /* Case 1: frozen -> perm_failure -> release must never underflow enable_cnt */
    mock_rmapi_reset();
    init_m10_die(&dev, &lease, &owner, bar0, "0000:44:00.0", &pex_ds, 90, 0x1173d0a2u);
    nv_rs_bound_register(&dev, &lease, &owner);
    mock_rmapi_track(&dev, false);

    CHECK(nv_rs_aer_error_detected(&dev, pci_channel_io_normal) == PCI_ERS_RESULT_CAN_RECOVER);
    CHECK(nv_rs_aer_error_detected(&dev, pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(dev.enable_cnt == 0);
    CHECK(nv_rs_aer_error_detected(&dev, pci_channel_io_normal) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(dev.enable_cnt == 0);
    CHECK(nv_rs_aer_error_detected(&dev, pci_channel_io_perm_failure) == PCI_ERS_RESULT_DISCONNECT);
    CHECK(dev.enable_cnt == 0 && lease.removed);
    /* Simulate unbind without slot_reset: pci_is_enabled guard prevents underflow */
    nv_rs_bound_unregister(&dev);
    CHECK(!pci_is_enabled(&dev));
}

static void test_probe_foreign_sibling_detection_and_vfio_fallback(void)
{
    /* Card 0 PEX8747 hierarchy: up -> bus_up -> ds0..ds3 -> bus_ds0..3 -> die0..die3 */
    struct pci_driver drv_nvidia = { .name = "nvidia" };
    struct pci_driver drv_ours = { .name = "nvidia_rs" };
    struct pci_bus bus_up, bus_ds[4], bus_c1_up, bus_c1_ds0;
    struct pci_dev root0 = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex0_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root0, .subordinate = &bus_up };
    struct pci_dev pex0_ds[4], die[4];

    init_bus(&bus_up, 0, 0x43);
    for (int i = 0; i < 4; i++) {
        init_bus(&bus_ds[i], 0, (unsigned char)(0x44 + i));
        memset(&pex0_ds[i], 0, sizeof(pex0_ds[i]));
        pex0_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        pex0_ds[i].upstream = &pex0_up;
        pex0_ds[i].subordinate = &bus_ds[i];
        list_add_tail(&pex0_ds[i].bus_list, &bus_up.devices);

        memset(&die[i], 0, sizeof(die[i]));
        die[i].vendor = 0x10de;
        die[i].device = 0x13bd;
        die[i].subsystem_vendor = 0x10de;
        die[i].subsystem_device = 0x1160;
        die[i].class = PCI_BASE_CLASS_DISPLAY << 16;
        die[i].pcie_type = PCI_EXP_TYPE_ENDPOINT;
        die[i].upstream = &pex0_ds[i];
        die[i].bus = &bus_ds[i];
        list_add_tail(&die[i].bus_list, &bus_ds[i].devices);
    }
    die[0].dev.init_name = "0000:44:00.0";
    die[1].dev.init_name = "0000:45:00.0";
    die[2].dev.init_name = "0000:46:00.0";
    die[3].dev.init_name = "0000:47:00.0";

    /* All siblings unbound -> check passes */
    CHECK(nv_rs_m10_check_foreign_siblings(&die[0], &pex0_up) == 0);
    /* Sibling bound to nvidia_rs -> check passes */
    die[1].driver = &drv_ours;
    CHECK(nv_rs_m10_check_foreign_siblings(&die[0], &pex0_up) == 0);
    /* Sibling bound to stock nvidia.ko -> MUST reject with -EBUSY! */
    die[2].driver = &drv_nvidia;
    CHECK(nv_rs_m10_check_foreign_siblings(&die[0], &pex0_up) == -EBUSY);

    /* Full nv_rs_probe gate returns -EBUSY under m10_runtime=1 when sibling is on nvidia */
    m10_runtime = true;
    m10_probe_only = false;
    m10_verified_end = 0;
    pci_target = "*";
    CHECK(nv_rs_probe(&die[0], NULL) == -EBUSY);

    /* Separate Card 1 on distinct PEX8747 bound to nvidia does NOT block Card 0 */
    die[2].driver = NULL;
    init_bus(&bus_c1_up, 0, 0x4b);
    init_bus(&bus_c1_ds0, 0, 0x4c);
    struct pci_dev pex1_up = { .dev = { .init_name = "0000:4a:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .subordinate = &bus_c1_up };
    struct pci_dev pex1_ds0 = { .pcie_type = PCI_EXP_TYPE_DOWNSTREAM, .upstream = &pex1_up, .subordinate = &bus_c1_ds0 };
    struct pci_dev c1_die0 = { .dev = { .init_name = "0000:4c:00.0" }, .vendor = 0x10de, .device = 0x13bd,
                               .subsystem_vendor = 0x10de, .subsystem_device = 0x1160,
                               .pcie_type = PCI_EXP_TYPE_ENDPOINT, .upstream = &pex1_ds0, .driver = &drv_nvidia };
    list_add_tail(&pex1_ds0.bus_list, &bus_c1_up.devices);
    list_add_tail(&c1_die0.bus_list, &bus_c1_ds0.devices);
    CHECK(nv_rs_m10_check_foreign_siblings(&die[0], &pex0_up) == 0);

    /* VFIO fallback: direct virtual root port and NULL upstream root bus */
    struct pci_dev vfio_rp = { .dev = { .init_name = "0000:00:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev vfio_d0, vfio_d1;
    struct nv_rs_pci vfio_l0, vfio_l1;
    struct nv_rs_gpu_owner vfio_o0, vfio_o1;
    u32 vbar0[4], vbar1[4];
    init_m10_die(&vfio_d0, &vfio_l0, &vfio_o0, vbar0, "0000:01:00.0", &vfio_rp, 30, 0x1173d0a2u);
    init_m10_die(&vfio_d1, &vfio_l1, &vfio_o1, vbar1, "0000:00:04.0", NULL, 31, 0x1173d0a2u);
    CHECK(nv_rs_m10_card_bridge(&vfio_d0) == &vfio_rp);
    CHECK(!nv_rs_m10_bridge_is_switch_upstream(&vfio_rp));
    CHECK(nv_rs_m10_check_foreign_siblings(&vfio_d0, &vfio_rp) == 0);
    CHECK(nv_rs_m10_card_bridge(&vfio_d1) == NULL);
    CHECK(nv_rs_m10_check_foreign_siblings(&vfio_d1, NULL) == 0);

    nv_rs_bound_register(&vfio_d0, &vfio_l0, &vfio_o0);
    nv_rs_bound_register(&vfio_d1, &vfio_l1, &vfio_o1);
    vfio_o1.runtime_started = true;
    CHECK(nv_rs_aer_error_detected(&vfio_d1, pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(nv_rs_pci_is_aer_fenced(&vfio_l1));
    CHECK(!nv_rs_pci_is_aer_fenced(&vfio_l0));
    CHECK(nv_rs_aer_slot_reset(&vfio_d1) == PCI_ERS_RESULT_RECOVERED);
    nv_rs_aer_resume(&vfio_d1);
    CHECK(nv_rs_pci_is_aer_fenced(&vfio_l1) && vfio_l1.removed);
    nv_rs_bound_unregister(&vfio_d0);
    nv_rs_bound_unregister(&vfio_d1);
}

static void test_phase2_bar5_board_gating_and_hwmon(void)
{
    /* 1. Hypervisor + multi-BDF / wildcard / bare-metal gating */
    nv_mock_hypervisor = false;
    CHECK(!nv_rs_is_hypervisor());
    nv_mock_hypervisor = true;
    CHECK(nv_rs_is_hypervisor());

    struct pci_dev m10_0 = { .dev = { .init_name = "0000:44:00.0" }, .vendor = 0x10de, .device = 0x13bd,
                             .subsystem_vendor = 0x10de, .subsystem_device = 0x1160 };
    struct pci_dev m10_4 = { .dev = { .init_name = "0000:4c:00.0" }, .vendor = 0x10de, .device = 0x13bd,
                             .subsystem_vendor = 0x10de, .subsystem_device = 0x1160 };
    struct pci_dev v100 = { .dev = { .init_name = "0000:b3:00.0" }, .vendor = 0x10de, .device = 0x1db5,
                            .subsystem_vendor = 0x10de, .subsystem_device = 0x1249 };
    struct nv_rs_pci lease0 = { .pdev = &m10_0 };
    struct nv_rs_pci lease4 = { .pdev = &m10_4 };
    struct nv_rs_pci leasev = { .pdev = &v100 };

    nv_mock_hypervisor = false;
    m10_runtime = false;
    m10_test_engine_enable = false;
    m10_init_ring = false;
    m10_cold_board = false;
    m10_verified_end = 0;
    pci_target = "*";
    CHECK(!nv_rs_m10_engine_test_allowed(&lease0));
    CHECK(!nv_rs_m10_ring_requested() && !nv_rs_m10_board_requested());

    m10_runtime = true;
    CHECK(nv_rs_m10_engine_test_allowed(&lease0));
    CHECK(nv_rs_m10_engine_test_allowed(&lease4));
    CHECK(!nv_rs_m10_engine_test_allowed(&leasev));
    CHECK(nv_rs_m10_ring_requested() && nv_rs_m10_board_requested());

    pci_target = "0000:44:00.0,0000:45:00.0";
    CHECK(nv_rs_m10_engine_test_allowed(&lease0));
    CHECK(!nv_rs_m10_engine_test_allowed(&lease4));

    m10_verified_end = 0x12345000ULL;
    CHECK(!nv_rs_m10_engine_test_allowed(&lease0));
    m10_verified_end = nv_rs_m10_video_end();
    CHECK(nv_rs_m10_engine_test_allowed(&lease0));
    m10_verified_end = 0;

    /* 2. Handoff arming (cold + already-POSTed + poison rejection) */
    CHECK(nv_rs_m10_arm_handoff(&lease0, 0) == -EPERM);
    CHECK(nv_rs_m10_arm_handoff(&lease0, U32_MAX) == -EPERM);
    CHECK(nv_rs_m10_arm_handoff(&lease0, 0xbadf3000u) == -EPERM);
    CHECK(nv_rs_m10_arm_handoff(&lease0, 0xd0012020u) == 0);
    CHECK(nv_rs_m10_arm_handoff(&lease0, 0xd0012020u) == -EBUSY);
    pci_target = "*";
    CHECK(nv_rs_m10_arm_handoff(&lease4, 0xbc35f16du) == 0 && lease4.m10_saved_pmc == 0xbc35f16du);

    /* 3. .04 ROM board structural validator */
    u8 prog[64] = {0};
    put_le32(prog + 0, 0x9360); put_le32(prog + 4, 1); put_le32(prog + 8, 0x100); put_le32(prog + 12, 0x42);
    put_le32(prog + 32, 0x9368); put_le32(prog + 36, 9); put_le32(prog + 40, 500);
    CHECK(nv_rs_m10_board_program_valid(prog, sizeof(prog)));
    CHECK(!nv_rs_m10_board_program_valid(prog, 0));
    CHECK(!nv_rs_m10_board_program_valid(prog, 31));
    put_le32(prog + 40, 1001);
    CHECK(!nv_rs_m10_board_program_valid(prog, sizeof(prog)));
    put_le32(prog + 40, 100);
    put_le32(prog + 8, 0x101);
    CHECK(!nv_rs_m10_board_program_valid(prog, sizeof(prog)));
    put_le32(prog + 8, 0x1000000);
    CHECK(!nv_rs_m10_board_program_valid(prog, sizeof(prog)));

    /* 4. BAR5 quirk (assigned, unassigned, non-M10 untouched) */
    struct resource parent_io = { .start = 0x1000, .end = 0xffff, .flags = IORESOURCE_IO };
    m10_0.cfg_cmd = PCI_COMMAND_IO | PCI_COMMAND_MEMORY;
    m10_0.cfg_bar5 = 0xe001;
    m10_0.resource[0] = (struct resource){ .start = 0x90000000, .end = 0x90ffffff, .flags = IORESOURCE_MEM, .parent = &parent_io };
    m10_0.resource[5] = (struct resource){ .start = 0xe000, .end = 0xe07f, .flags = IORESOURCE_IO, .parent = &parent_io };
    nv_rs_m10_disable_io_bar5(&m10_0);
    CHECK((m10_0.cfg_cmd & PCI_COMMAND_IO) == 0 && (m10_0.cfg_cmd & PCI_COMMAND_MEMORY) != 0);
    CHECK(m10_0.cfg_bar5 == 0 && m10_0.bar5_releases == 1);
    CHECK(m10_0.resource[0].start == 0x90000000 && m10_0.resource[0].parent == &parent_io);
    nv_rs_m10_disable_io_bar5(&m10_0);
    CHECK(m10_0.bar5_releases == 1);
    v100.cfg_cmd = PCI_COMMAND_IO | PCI_COMMAND_MEMORY;
    v100.resource[5] = (struct resource){ .start = 0xd000, .end = 0xd07f, .flags = IORESOURCE_IO, .parent = &parent_io };
    nv_rs_m10_disable_io_bar5(&v100);
    CHECK((v100.cfg_cmd & PCI_COMMAND_IO) != 0 && v100.bar5_releases == 0);

    /* 5. Per-SKU hwmon (M10 53W clamped [25W, 75W] / 75C / 85C vs V100 300W / 83C / 90C) */
    struct pci_bus bus_m10 = { .domain = 0, .number = 0x44 };
    struct pci_bus bus_v100 = { .domain = 0, .number = 0xb3 };
    m10_0.bus = &bus_m10;
    v100.bus = &bus_v100;
    CHECK(nv_rs_hwmon_register(&m10_0) == 0);
    CHECK(nv_rs_hwmon_register(&v100) == 0);
    long val = 0;
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_temp, hwmon_temp_max, 0, &val) == 0 && val == 75000);
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_temp, hwmon_temp_crit, 0, &val) == 0 && val == 85000);
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 53000000L);
    m10_power_cap_mw = 65000;
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 65000000L);
    m10_power_cap_mw = 999999;
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 75000000L);
    m10_power_cap_mw = 1000;
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 25000000L);
    m10_power_cap_mw = 0;
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[0].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 53000000L);
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[1].hwmon_dev, hwmon_temp, hwmon_temp_max, 0, &val) == 0 && val == 83000);
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[1].hwmon_dev, hwmon_temp, hwmon_temp_crit, 0, &val) == 0 && val == 90000);
    CHECK(nv_rs_hwmon_read(nv_rs_hwmon_slots[1].hwmon_dev, hwmon_power, hwmon_power_cap, 0, &val) == 0 && val == 300000000L);
    nv_rs_hwmon_unregister(&m10_0);
    nv_rs_hwmon_unregister(&v100);
}

/*
 * Models Codex live trial 148a29c (short FB_TIMEOUT 0x2a04=0x8000_03ff):
 * Die 0 suffers an internal GM107 FB_TIMEOUT (0x2100 = 0x0100_0000, PRAMIN
 * poison 0xbad0fb6d) WITHOUT tripping a PCIe root-port AER. Sibling dies 1..3
 * behind the same PEX8747 switch stay 100% healthy.
 *
 * When Die 0 is unbound (nv_rs_remove) and runtime_stop fails:
 *   1. Die 0 ONLY is fenced (aer_fenced=true, removed=true), bus-mastering is
 *      cleared in PCI_COMMAND, RMAPI IO is revoked on Die 0, and Die 0 IRQs are
 *      synchronized.
 *   2. uvm_node.c's nv_rs_uvm_maxwell_stopped() contract
 *      (nv_rs_pci_is_removed(pci) && !(PCI_COMMAND & PCI_COMMAND_MASTER))
 *      immediately transitions false -> true, stopping infinite UVM retirement.
 *   3. Dropping the final nv_rs_pci lease ref runs nv_rs_pci_release() WITHOUT
 *      overwriting BAR0+0x200 with m10_saved_pmc on the wedged die.
 *   4. Healthy PEX8747 sibling dies 1..3 remain 100% live, unfenced, and
 *      bus-master enabled.
 */
static void test_single_die_non_aer_wedge_fence_148a29c(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds[4], dev[4];
    struct nv_rs_pci sib_lease[4];
    struct nv_rs_gpu_owner owner[4];
    u32 bar0[4][256];
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };
    struct nv_rs_pci *lease0, *lease3;
    u16 cmd = 0;
    u32 val = 0;

    mock_rmapi_reset();
    nv_mock_lt_reset();
    nv_mock_lt.on_wake = mock_on_kthread_wake;
    nv_mock_sync_irq_calls = 0;
    nv_mock_last_sync_irq = 0;
    nv_mock_stop_runtime_calls = 0;
    nv_mock_release_driver_saw_fenced = false;
    memset(nv_mock_stop_runtime_rc_by_idx, 0, sizeof(nv_mock_stop_runtime_rc_by_idx));
    memset(bar0, 0, sizeof(bar0));

    lease0 = kzalloc(sizeof(*lease0), GFP_KERNEL);
    lease3 = kzalloc(sizeof(*lease3), GFP_KERNEL);
    CHECK(lease0 != NULL && lease3 != NULL);

    runtime_engines = true;
    for (int i = 0; i < 4; i++) {
        memset(&pex_ds[i], 0, sizeof(pex_ds[i]));
        pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        pex_ds[i].upstream = &pex_up;
        struct nv_rs_pci *lp = (i == 0) ? lease0 : ((i == 3) ? lease3 : &sib_lease[i]);
        init_m10_die(&dev[i], lp, &owner[i], bar0[i], bdfs[i], &pex_ds[i], 200 + i, 0x1173d0a2u);
        owner[i].key.index = (u32)i;
        mutex_init(&owner[i].operation);
        mutex_init(&owner[i].runtime_lock);
        mock_rmapi_track(&dev[i], true);
        nv_rs_bound_register(&dev[i], lp, &owner[i]);

        /* Start runtime via real nv_rs_gpu_owner_runtime_start():
         * runtime_started == true, runtime_stop_failed == false (CLEAR!), runtime_stop_error == 0 */
        CHECK(nv_rs_gpu_owner_runtime_start(&owner[i]) == 0);
        CHECK(nv_rs_gpu_owner_runtime_is_started(&owner[i]));
        CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&owner[i]));
        CHECK(owner[i].runtime_stop_error == 0);
    }

    /* Arm M10 PMC handoff on Die 0 (wedged) and Die 3 (healthy control) */
    bar0[0][0x200 / 4] = 0xbad0fb6du;
    lease0->m10_trial_armed = true;
    lease0->m10_saved_pmc = 0xd0012020u;
    CHECK(nv_rs_pci_get(lease0));
    dev[0].dev_refs++;

    bar0[3][0x200 / 4] = 0x11111111u;
    lease3->m10_trial_armed = true;
    lease3->m10_saved_pmc = 0xd0012020u;
    dev[3].dev_refs++;

    /* Inject failing stop_runtime (-EIO) ONLY for Die 0; runtime_stop_failed starts FALSE (0)! */
    nv_mock_stop_runtime_rc_by_idx[0] = -EIO;
    nv_mock_expect_fenced_on_release = &owner[0];

    CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&owner[0]));
    CHECK(!nv_rs_pci_is_removed(lease0));
    CHECK(pci_read_config_word(&dev[0], PCI_COMMAND, &cmd) == 0 && (cmd & PCI_COMMAND_MASTER) != 0);

    /* Unbind Die 0: runtime_stop_failed transitions false -> true FOR THE FIRST TIME
     * inside nv_rs_remove() (even without rmapi_node_gpu_remove!), and fencing MUST
     * happen BEFORE nv_rs_gpu_owner_remove -> nv_rs_gpu_release_driver! */
    int mark_before = nv_mock_mark_removed_calls;
    nv_rs_remove(&dev[0]);
    nv_mock_expect_fenced_on_release = NULL;

    CHECK(nv_mock_stop_runtime_calls == 1);
    CHECK(nv_rs_gpu_owner_runtime_stop_failed(&owner[0]));
    CHECK(nv_mock_release_driver_saw_fenced);

    /* 1 & 2. Die 0 is fenced, bus-master disabled, and satisfies nv_rs_uvm_maxwell_stopped() */
    CHECK(nv_rs_pci_is_aer_fenced(lease0));
    CHECK(nv_rs_pci_is_removed(lease0));
    CHECK(!dev[0].master);
    CHECK(pci_read_config_word(&dev[0], PCI_COMMAND, &cmd) == 0 && !(cmd & PCI_COMMAND_MASTER));
    CHECK(nv_rs_pci_read32(lease0, 0, &val) == -ENODEV);
    CHECK(nv_mock_mark_removed_calls >= mark_before + 2);

    int r0 = mock_rmapi_find(&dev[0]);
    CHECK(r0 >= 0 && nv_mock_rmapi[r0].io_fenced && nv_mock_rmapi[r0].revoke_calls == 1);
    CHECK(nv_mock_sync_irq_calls == 1 && nv_mock_last_sync_irq == 200);
    CHECK(pci_get_drvdata(&dev[0]) == NULL);

    /* 4. Sibling dies 1..3 on the SAME PEX8747 stay 100% live, unfenced, bus-master enabled! */
    for (int i = 1; i < 4; i++) {
        struct nv_rs_pci *lp = (i == 3) ? lease3 : &sib_lease[i];
        int ri = mock_rmapi_find(&dev[i]);
        CHECK(!nv_rs_pci_is_aer_fenced(lp));
        CHECK(!nv_rs_pci_is_removed(lp));
        CHECK(dev[i].master);
        CHECK(pci_read_config_word(&dev[i], PCI_COMMAND, &cmd) == 0 && (cmd & PCI_COMMAND_MASTER) != 0);
        CHECK(nv_rs_pci_read32(lp, 0, &val) == 0 && val == 0x1173d0a2u);
        CHECK(ri >= 0 && !nv_mock_rmapi[ri].io_fenced && nv_mock_rmapi[ri].revoke_calls == 0);
    }

    /* 3. Drop owner/UVM refs on lease0 -> gpu_owner's runtime pin retains +1 ref on
     * lease0 and +1 ref on THIS_MODULE, and BAR0+0x200 is untouched! */
    int w0 = nv_mock_watch_pci(lease0);
    nv_rs_pci_put(lease0);
    nv_rs_pci_put(lease0);
    CHECK(!nv_mock_lt.pci_watch[w0].freed && lease0->refs.c == 1);
    CHECK(nv_mock_lt.module_refs == 4);
    CHECK(bar0[0][0x200 / 4] == 0xbad0fb6du);

    /* Control check on healthy Sibling Die 3: clean runtime_stop (rc == 0) during
     * nv_rs_remove MUST NOT wedge-fence Die 3, releases runtime pins, and restores
     * m10_saved_pmc on final nv_rs_pci_release! */
    int w3 = nv_mock_watch_pci(lease3);
    nv_rs_remove(&dev[3]);
    CHECK(nv_mock_stop_runtime_calls == 2);
    CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&owner[3]));
    CHECK(!nv_rs_pci_is_aer_fenced(lease3));
    CHECK(nv_mock_lt.module_refs == 3);
    nv_rs_pci_put(lease3);
    CHECK(nv_mock_lt.pci_watch[w3].freed);
    CHECK(bar0[3][0x200 / 4] == 0xd0012020u);

    for (int i = 1; i < 3; i++) {
        CHECK(nv_rs_gpu_owner_runtime_stop(&owner[i]) == 0);
        nv_rs_bound_unregister(&dev[i]);
    }
    /* Only wedged Die 0 retains its +1 THIS_MODULE ref; all 4 task_structs exited & freed */
    CHECK(nv_mock_lt.module_refs == 1);
    CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
    runtime_engines = false;
}

static void test_trpnd_uvm_stopped_and_single_die_bus_reset(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds[4], dev[4];
    struct pci_bus bus[4];
    struct nv_rs_pci lease[4];
    struct nv_rs_gpu_owner owner[4];
    u32 bar0[4][256];
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };
    struct maxwell_uvm_owner uvm_owner;
    u16 cmd = 0;

    mock_rmapi_reset();
    nv_mock_lt_reset();
    nv_mock_lt.on_wake = mock_on_kthread_wake;
    memset(bar0, 0, sizeof(bar0));
    memset(nv_mock_stop_runtime_rc_by_idx, 0, sizeof(nv_mock_stop_runtime_rc_by_idx));

    for (int i = 0; i < 4; i++) {
        memset(&pex_ds[i], 0, sizeof(pex_ds[i]));
        pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        pex_ds[i].upstream = &pex_up;
        init_bus(&bus[i], 0, (unsigned char)(0x44 + i));
        bus[i].self = &pex_ds[i];
        pex_ds[i].subordinate = &bus[i];
        init_m10_die(&dev[i], &lease[i], &owner[i], bar0[i], bdfs[i], &pex_ds[i], 300 + i, 0x1173d0a2u);
        dev[i].bus = &bus[i];
        list_add_tail(&dev[i].bus_list, &bus[i].devices);
        owner[i].key.index = (u32)i;
        mutex_init(&owner[i].operation);
        mutex_init(&owner[i].runtime_lock);
        mock_rmapi_track(&dev[i], false);
        nv_rs_bound_register(&dev[i], &lease[i], &owner[i]);
    }

    /* 1. Production uvm_node.c::nv_rs_uvm_maxwell_stopped() truth table (TRPND + Gap 3 0xffff) */
    memset(&uvm_owner, 0, sizeof(uvm_owner));
    uvm_owner.pci = &lease[0];
    uvm_owner.device = &dev[0].dev;

    /* Live GPU -> false */
    CHECK(!nv_rs_uvm_maxwell_stopped(&uvm_owner));

    /* Set TRPND=1 on Die 0, do NOT auto-clear on first wait -> fence clears BME & calls TRPND wait unlocked */
    dev[0].cfg_devsta = PCI_EXP_DEVSTA_TRPND;
    dev[0].trpnd_clear_on_wait = false;
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == -EBUSY); /* unfenced -> refused */

    nv_rs_pci_fence_wedged_single(&dev[0]);
    CHECK(dev[0].trpnd_wait_calls == 1);
    for (int i = 1; i < 4; i++)
        CHECK(dev[i].trpnd_wait_calls == 0);

    /* BME == 0, removed == true, BUT PCI_EXP_DEVSTA_TRPND == 1 -> MUST return FALSE! */
    CHECK(!nv_rs_uvm_maxwell_stopped(&uvm_owner));
    /* Stuck TRPND also blocks isolated bus reset with -EBUSY! */
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == -EBUSY && bus[0].bus_resets == 0);

    /* Once in-flight GEQUAL / 0x100c10 TLP completes (TRPND -> 0), uvm_maxwell_stopped -> TRUE! */
    dev[0].cfg_devsta = 0;
    CHECK(nv_rs_uvm_maxwell_stopped(&uvm_owner));

    /* Gap 3: PCI_COMMAND == 0xffff (link-down / D3cold, even with bit 2 == 1 in 0xffff) -> TRUE! */
    dev[0].cfg_cmd = 0xffffu;
    dev[0].cfg_devsta = PCI_EXP_DEVSTA_TRPND;
    CHECK(nv_rs_uvm_maxwell_stopped(&uvm_owner));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == -EBUSY); /* unreachable config -> -EBUSY */
    dev[0].cfg_cmd = PCI_COMMAND_MEMORY;
    dev[0].cfg_devsta = 0;

    /* 2. Per-die PEX8747 Downstream-Port pci_reset_bus guard (active clients, success, & topology) */
    int r0 = mock_rmapi_find(&dev[0]);
    nv_mock_rmapi[r0].active_io_vmas = 1;
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == -EBUSY && bus[0].bus_resets == 0);
    nv_mock_rmapi[r0].active_io_vmas = 0;
    nv_mock_rmapi[r0].open_fds = true;
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == -EBUSY && bus[0].bus_resets == 0);
    nv_mock_rmapi[r0].open_fds = false;

    /* Isolated PEX8747 Downstream Port with 0 clients & TRPND == 0 -> resets ONLY bus[0]! */
    dev[0].cfg_cmd = PCI_COMMAND_IO | PCI_COMMAND_MEMORY;
    CHECK(nv_rs_m10_can_reset_single_die_bus(&dev[0]));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[0]) == 0);
    CHECK(bus[0].bus_resets == 1 && dev[0].restored_cnt == 1);
    CHECK(pci_read_config_word(&dev[0], PCI_COMMAND, &cmd) == 0 &&
          !(cmd & PCI_COMMAND_MASTER) && !(cmd & PCI_COMMAND_IO));
    for (int i = 1; i < 4; i++) {
        CHECK(bus[i].bus_resets == 0 && dev[i].master && !nv_rs_pci_is_aer_fenced(&lease[i]));
    }

    /* Opt-in m10_reset_wedged_on_remove=1 inside nv_rs_remove(&dev[1]) on refused runtime_stop */
    runtime_engines = true;
    m10_reset_wedged_on_remove = true;
    CHECK(nv_rs_gpu_owner_runtime_start(&owner[1]) == 0);
    nv_mock_stop_runtime_rc_by_idx[1] = -EBUSY;
    dev[1].cfg_devsta = PCI_EXP_DEVSTA_TRPND;
    dev[1].trpnd_clear_on_wait = true; /* drains during nv_rs_pci_fence_wedged_single */
    nv_rs_remove(&dev[1]);
    CHECK(dev[1].trpnd_wait_calls == 1 && (dev[1].cfg_devsta & PCI_EXP_DEVSTA_TRPND) == 0);
    CHECK(bus[1].bus_resets == 1 && bus[2].bus_resets == 0 && bus[3].bus_resets == 0);
    m10_reset_wedged_on_remove = false;
    runtime_engines = false;

    /* 3. Negative topology checks: Root Port (VFIO), Upstream Port, shared 2-dev bus, child bus, V100 */
    bus[2].self = &root; /* PCI_EXP_TYPE_ROOT_PORT */
    nv_rs_pci_fence_wedged_single(&dev[2]);
    CHECK(!nv_rs_m10_can_reset_single_die_bus(&dev[2]));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == -EXDEV && bus[2].bus_resets == 0);

    bus[2].self = &pex_up; /* PCI_EXP_TYPE_UPSTREAM */
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == -EXDEV && bus[2].bus_resets == 0);
    bus[2].self = &pex_ds[2];

    /* Second device sharing bus[2] -> !list_is_singular -> -EXDEV */
    struct pci_dev extra_fn = { .dev = { .init_name = "0000:46:00.1" } };
    list_add_tail(&extra_fn.bus_list, &bus[2].devices);
    CHECK(!nv_rs_m10_can_reset_single_die_bus(&dev[2]));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == -EXDEV && bus[2].bus_resets == 0);
    list_del(&extra_fn.bus_list);

    /* Non-empty bus[2].children -> -EXDEV */
    struct list_head dummy_child;
    list_add_tail(&dummy_child, &bus[2].children);
    CHECK(!nv_rs_m10_can_reset_single_die_bus(&dev[2]));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == -EXDEV && bus[2].bus_resets == 0);
    list_del(&dummy_child);

    /* Non-M10 device (V100 0x1db5) -> -EXDEV */
    dev[2].device = 0x1db5;
    CHECK(!nv_rs_m10_can_reset_single_die_bus(&dev[2]));
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == -EXDEV && bus[2].bus_resets == 0);
    dev[2].device = 0x13bd;

    /* Restore valid isolated topology -> now succeeds on bus[2], leaving bus[3] untouched! */
    CHECK(nv_rs_m10_try_reset_wedged_die_bus(&dev[2]) == 0 && bus[2].bus_resets == 1 && bus[3].bus_resets == 0);

    nv_rs_bound_unregister(&dev[0]);
    nv_rs_bound_unregister(&dev[2]);
    nv_rs_bound_unregister(&dev[3]);
}

int main(void)
{
    test_aer_idle_card_recovery_and_2card_isolation();
    test_aer_active_die_fail_closed_until_rebind();
    test_aer_failed_sibling_matrix();
    test_aer_asymmetric_skip_slot_reset_and_perm_after_frozen();
    test_probe_foreign_sibling_detection_and_vfio_fallback();
    test_phase2_bar5_board_gating_and_hwmon();
    test_single_die_non_aer_wedge_fence_148a29c();
    test_trpnd_uvm_stopped_and_single_die_bus_reset();
    printf("{\"m10_aer_and_phase2_checks\":%u,\"physical_device_access\":false}\n", total_checks);
    return 0;
}
