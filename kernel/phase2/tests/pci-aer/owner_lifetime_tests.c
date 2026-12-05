// SPDX-License-Identifier: GPL-2.0
/*
 * Isolated offline verification of the defensive (THIS_MODULE, nv_rs_pci, task_struct)
 * runtime ownership invariant in kernel-open/nvidia/gpu_owner.c coupled end-to-end
 * with real production pci_driver.c, pci_adapter.c, hwmon_adapter.c, and rmapi_node.c.
 *
 * Performs zero physical hardware access, zero forced unloads, and zero Rust edits.
 *
 * Scenarios verified with exact lifetime counter snapshots at each transition:
 *   1a. Normal removal (RMAPI reader registered):
 *       module_refs: 0 -> 1 -> 0 -> 0 | task_refs: 0 -> 1 -> 0 (kthread_stops=1)
 *       pci_refs:    3 -> 4 -> 3 -> 0 | pci_freed=1, owner_freed=1, m10_saved_pmc restored
 *   1b. Normal removal (non-RMAPI):
 *       module_refs: 0 -> 1 -> 0 -> 0 | task_refs: 0 -> 1 -> 0 (kthread_stops=1)
 *       pci_refs:    2 -> 3 -> 2 -> 0 | pci_freed=1, owner_freed=1, m10_saved_pmc restored
 *   2a. Synchronous stop refusal (-EBUSY) WITH RMAPI reader across 4-die PEX8747 M10:
 *       kthread_stops=1, task_refs=0, owner_freed=1, single-die fence (PCI_COMMAND_MASTER=0,
 *       aer_fenced=true, m10_saved_pmc skipped), siblings 1..3 stay live & cleanly removable
 *       to 0 refs, while wedged Die 0 permanently retains module_refs=1 & pci_refs=2
 *       (+1 gpu_owner runtime pin + +1 rmapi_node->retained; pci_freed=0).
 *   2b. Synchronous stop refusal (-EIO) WITHOUT RMAPI reader (/dev/nvidia-rs-<bdf> path):
 *       kthread_stops=1, task_refs=0, owner_freed=1, single-die fence, while wedged Die 0
 *       permanently retains module_refs=1 & pci_refs=1 (+1 gpu_owner runtime pin; pci_freed=0),
 *       eliminating the Subcase 2b raw eng.pci UAF.
 *   3.  Pre-park startup failure, try_module_get failure, kthread_create failure, and
 *       idempotent repeat nv_rs_gpu_owner_runtime_stop() calls (0 leaked refs or double-stops).
 */
#include <linux/nv_rs_aer_mock.h>
#include "gpu_bridge.h"
#include "gpu_owner.h"
#include "rmapi_node.h"

bool nv_mock_hypervisor = false;
int nv_mock_sync_irq_calls = 0;
int nv_mock_last_sync_irq = 0;

static struct pid mock_tgid = { .nr = 4242, .refs = 1 };
static struct cred mock_cred = { .uid = 0 };
static struct files_struct mock_files = { 0 };
struct task_struct_cur nv_mock_current = {
    .files = &mock_files,
    .tgid = &mock_tgid,
    .cred = &mock_cred,
};

void nv_mock_on_mutex_lock(struct mutex *m) { (void)m; }
void nv_mock_on_mutex_unlock(struct mutex *m) { (void)m; }
void nv_mock_on_sync_irq(unsigned int irq) { (void)irq; }
extern void nv_mock_check_trpnd_unlocked(void);
void nv_mock_on_trpnd_wait(struct pci_dev *p) { (void)p; nv_mock_check_trpnd_unlocked(); }
struct file *nv_mock_fget(unsigned int fd) { (void)fd; return NULL; }
int nv_mock_remap_pfn_range(struct vm_area_struct *vma, unsigned long addr,
                            unsigned long pfn, unsigned long size, pgprot_t prot)
{
    (void)vma; (void)addr; (void)pfn; (void)size; (void)prot;
    return 0;
}
void nv_mock_zap_vma_ptes(struct vm_area_struct *vma, unsigned long addr, unsigned long size)
{
    (void)vma; (void)addr; (void)size;
}
void nv_mock_unmap_mapping_range(struct address_space *mapping, s64 holebegin, s64 holelen, int even_cows)
{
    (void)mapping; (void)holebegin; (void)holelen; (void)even_cows;
}

/* Mock KernelGpu storage header modeling Rust KernelGpu's destroy_owner callback */
struct mock_kernel_gpu_state {
    void *owner;
    void (*destroy)(void *);
    u32 slot_idx;
};

static u32 mock_next_reg_key = 0;
static int mock_stop_rc_by_key[16];
static bool mock_fail_pre_park = false;
static int mock_pre_park_err = -EIO;

u64 nv_rs_m10_video_end(void) { return 0x1fb8b0000ULL; }
bool nv_rs_pci_admitted(u8 c, u32 s, u16 v, u16 d, u16 sv, u16 sd)
{
    (void)c; (void)s; (void)v; (void)d; (void)sv; (void)sd;
    return true;
}
int nv_rs_gpu_pm_suspend_begin(void *s, u32 a, bool r, u32 *g) { (void)s; (void)a; (void)r; (void)g; return 0; }
void nv_rs_gpu_pm_suspend_rollback(void *s) { (void)s; }
int nv_rs_gpu_pm_resume_begin(void *s, u32 *f, u32 *g) { (void)s; (void)f; (void)g; return 0; }
void nv_rs_gpu_pm_resume_finish(void *s) { (void)s; }
int nv_rs_gpu_pm_runtime_suspend(void *s, bool r) { (void)s; (void)r; return 0; }
int nv_rs_gpu_pm_runtime_resume(void *s, u32 *f) { (void)s; (void)f; return 0; }
int nv_rs_gpu_pm_verify_alive(void *s) { (void)s; return 0; }
void nv_rs_modeset_notify_suspend(u32 g) { (void)g; }
void nv_rs_modeset_notify_resume(u32 g) { (void)g; }

size_t nv_rs_gpu_state_size(void) { return sizeof(struct mock_kernel_gpu_state); }
size_t nv_rs_gpu_state_align(void) { return 8; }
int nv_rs_gpu_prepare_owned(struct nv_rs_pci *p, const struct nv_rs_probe_info *i,
                            void *s, void *o, void (*d)(void *), void (*r)(void *),
                            int (*l)(void *), void (*u)(void *))
{
    struct mock_kernel_gpu_state *st = (struct mock_kernel_gpu_state *)s;
    (void)p; (void)i; (void)r; (void)l; (void)u;
    st->owner = o;
    st->destroy = d;
    return 0;
}
int nv_rs_gpu_set_probe_identity(void *s, u32 d, u32 b, u32 sl, u32 f, u32 fl)
{
    (void)s; (void)d; (void)b; (void)sl; (void)f; (void)fl;
    return 0;
}
int nv_rs_gpu_registry_publish(void *s, struct nv_rs_pci *p, struct nv_rs_gpu_key *k)
{
    struct mock_kernel_gpu_state *st = (struct mock_kernel_gpu_state *)s;
    (void)p;
    st->slot_idx = mock_next_reg_key++;
    k->index = st->slot_idx;
    k->reserved = 0;
    k->generation = 1;
    return 0;
}
int nv_rs_gpu_registry_retire(void *s, const struct nv_rs_gpu_key *k)
{
    (void)s; (void)k;
    return 0;
}
int nv_rs_gpu_first_open(const struct nv_rs_gpu_key *k)
{
    if (mock_fail_pre_park)
        return mock_pre_park_err;
    if (k && k->index < 16)
        return mock_stop_rc_by_key[k->index];
    return 0;
}
void nv_rs_gpu_mark_removed(void *s) { (void)s; }
void nv_rs_gpu_release_driver(void *s)
{
    struct mock_kernel_gpu_state *st = (struct mock_kernel_gpu_state *)s;
    if (st && st->destroy)
        st->destroy(st->owner);
}
void nv_rs_gpu_retry_cleanup(void *s) { (void)s; }

/* Include ALL ACTUAL PRODUCTION C SOURCES */
#include "gpu_owner.c"
#include "pci_adapter.c"
#include "hwmon_adapter.c"
#include "rmapi_node.c"
#define nv_rs_rmapi_release nv_rs_pci_drv_rmapi_release
#include "pci_driver.c"
#undef nv_rs_rmapi_release

void nv_mock_check_trpnd_unlocked(void)
{
    assert(!nv_rs_aer_lock.held && !nv_rs_rmapi_lock.held);
}

/* Rust RMAPI state stubs matching rmapi_node.c exact extern prototypes */
static int mock_next_minor = 0;
static struct { u32 domain; u8 bus; u8 slot; bool live; } mock_rmapi_gpus[32];
size_t nv_rs_rmapi_state_size(void) { return 64; }
size_t nv_rs_rmapi_state_align(void) { return 8; }
int nv_rs_rmapi_init(void *state)
{
    (void)state;
    memset(mock_rmapi_gpus, 0, sizeof(mock_rmapi_gpus));
    mock_next_minor = 0;
    return 0;
}
int nv_rs_rmapi_gpu_add(void *state, const struct nv_rs_rmapi_gpu *gpu)
{
    int m = mock_next_minor++;
    (void)state;
    mock_rmapi_gpus[m].domain = gpu->domain;
    mock_rmapi_gpus[m].bus = gpu->bus;
    mock_rmapi_gpus[m].slot = gpu->slot;
    mock_rmapi_gpus[m].live = true;
    return m;
}
int nv_rs_rmapi_gpu_remove(void *state, u32 domain, u8 bus, u8 slot)
{
    (void)state;
    for (int i = 0; i < 32; i++) {
        if (mock_rmapi_gpus[i].live && mock_rmapi_gpus[i].domain == domain &&
            mock_rmapi_gpus[i].bus == bus && mock_rmapi_gpus[i].slot == slot) {
            mock_rmapi_gpus[i].live = false;
            return 0;
        }
    }
    return -ENOENT;
}
int nv_rs_rmapi_gpu_minor(void *state, u32 domain, u8 bus, u8 slot)
{
    (void)state;
    for (int i = 0; i < 32; i++) {
        if (mock_rmapi_gpus[i].live && mock_rmapi_gpus[i].domain == domain &&
            mock_rmapi_gpus[i].bus == bus && mock_rmapi_gpus[i].slot == slot)
            return i;
    }
    return -ENOENT;
}
int nv_rs_rmapi_gpu_open(void *state, u32 minor) { (void)state; (void)minor; return 0; }
u32 nv_rs_rmapi_attach_register_count(void) { return 0; }
u32 nv_rs_rmapi_attach_register(u32 index) { (void)index; return 0; }
bool nv_rs_rmapi_gpu_needs_registers(void *state, u32 minor) { (void)state; (void)minor; return false; }
int nv_rs_rmapi_gpu_attach_registers(void *state, u32 minor, const u32 *v, u32 c) { (void)state; (void)minor; (void)v; (void)c; return 0; }
int nv_rs_rmapi_set_host_bridge(void *state, u16 v, u16 d) { (void)state; (void)v; (void)d; return 0; }
int nv_rs_rmapi_set_force_p2p(void *state, u32 f) { (void)state; (void)f; return 0; }
void nv_rs_rmapi_set_gsp_abi(u32 a) { (void)a; }
int nv_rs_rmapi_gpu_release(void *state, u32 minor) { (void)state; (void)minor; return 0; }
u32 nv_rs_rmapi_register_fd(bool a, bool b, bool c, bool d) { (void)a; (void)b; (void)c; (void)d; return 0; }
int nv_rs_rmapi_prepare(void *s, u64 o, bool ad, bool ctl, u32 g, u32 cmd, u8 *t, size_t sz, u64 *a, size_t *l, int *r)
{
    (void)s; (void)o; (void)ad; (void)ctl; (void)g; (void)cmd; (void)t; (void)sz; (void)a; (void)l; (void)r;
    return 1;
}
int nv_rs_rmapi_nested_plan(const u8 *t, size_t ts, const u8 *p, size_t ps, u64 *ni, u64 *no, size_t *nl)
{
    (void)t; (void)ts; (void)p; (void)ps; (void)ni; (void)no; (void)nl;
    return 0;
}
int nv_rs_rmapi_execute(void *s, u64 o, bool ad, bool ctl, u32 g, u32 cmd, u8 *t, size_t ts, u8 *p, size_t ps, u8 *n, size_t ns, struct nv_rs_rmapi_write *w, u32 *wc)
{
    (void)s; (void)o; (void)ad; (void)ctl; (void)g; (void)cmd; (void)t; (void)ts; (void)p; (void)ps; (void)n; (void)ns; (void)w; (void)wc;
    return 0;
}
int nv_rs_rmapi_copy_fault(u32 c, u8 *t, size_t s, bool w) { (void)c; (void)t; (void)s; (void)w; return -EFAULT; }
int nv_rs_rmapi_close(void *s, u64 o) { (void)s; (void)o; return 0; }
u32 nv_rs_rmapi_rc_recover_fault(u32 g, u64 ip, u32 x, u32 *ch, u32 *tsg, u32 *d) { (void)g; (void)ip; (void)x; (void)ch; (void)tsg; (void)d; return 0; }
bool nv_rs_modeset_register_gpu(u32 id, u32 d, u8 b, u8 s, u8 f, void *dev) { (void)id; (void)d; (void)b; (void)s; (void)f; (void)dev; return true; }
bool nv_rs_modeset_unregister_gpu(u32 id) { (void)id; return true; }
int nv_rs_dmabuf_export_bar1_fd(struct pci_dev *p, u64 o, u64 l) { (void)p; (void)o; (void)l; return -EOPNOTSUPP; }

static unsigned int checks = 0;
#define CHECK(e) do { assert(e); checks++; } while (0)

static void lifetime_on_kthread_wake(struct task_struct *t)
{
    struct nv_rs_gpu_owner *owner = (struct nv_rs_gpu_owner *)t->data;
    if (mock_fail_pre_park) {
        /* Execute runtime_kthread_fn immediately without setting runtime_parked */
        nv_mock_task_finish(t);
        return;
    }
    owner->runtime_parked = true;
    owner->runtime_error = 0;
    complete(&owner->runtime_ready);
    owner->runtime_stopped.parked_task = t;
}

static int watched_pci_refs(int watch_idx)
{
    assert(watch_idx >= 0 && watch_idx < 16 && nv_mock_lt.pci_watch[watch_idx].in_use);
    if (nv_mock_lt.pci_watch[watch_idx].freed)
        return 0;
    const struct nv_rs_pci *lp = (const struct nv_rs_pci *)nv_mock_lt.pci_watch[watch_idx].ptr;
    return (int)lp->refs.c;
}

static struct pci_driver mock_own_drv = { .name = "nvidia_rs" };

static void init_probe_m10_dev(struct pci_dev *dev, struct pci_bus *bus,
                               struct pci_dev *ds_port, u32 *bar0_mem,
                               const char *bdf, unsigned char bus_nr, int irq_nr)
{
    memset(dev, 0, sizeof(*dev));
    memset(bus, 0, sizeof(*bus));
    memset(bar0_mem, 0, 4096);
    bus->domain = 0;
    bus->number = bus_nr;
    bus->self = ds_port;
    INIT_LIST_HEAD(&bus->devices);
    INIT_LIST_HEAD(&bus->children);

    bar0_mem[0x000 / 4] = 0x1173d0a2u; /* GM107 PMC_BOOT_0 */
    bar0_mem[0x004 / 4] = 0x00000000u;
    bar0_mem[0xa00 / 4] = 0x1173d0a2u; /* PMC_BOOT_42 */

    dev->dev.init_name = bdf;
    dev->bus = bus;
    dev->driver = &mock_own_drv;
    dev->vendor = 0x10de;
    dev->device = 0x13bd;
    dev->subsystem_vendor = 0x10de;
    dev->subsystem_device = 0x1160;
    dev->class = (PCI_BASE_CLASS_DISPLAY << 16);
    dev->pcie_type = PCI_EXP_TYPE_ENDPOINT;
    dev->upstream = ds_port;
    dev->dev_refs = 1;
    dev->irq = irq_nr;
    dev->master = true;
    dev->cfg_cmd = PCI_COMMAND_IO | PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
    dev->bar0_backing = bar0_mem;
    dev->resource[0] = (struct resource){ .start = 0x90000000ULL, .end = 0x90ffffffULL, .flags = IORESOURCE_MEM };
    dev->resource[1] = (struct resource){ .start = 0x3b00000000ULL, .end = 0x3b0fffffffULL, .flags = IORESOURCE_MEM };
    dev->resource[5] = (struct resource){ .start = 0xe000ULL, .end = 0xe07fULL, .flags = IORESOURCE_IO };
    list_add_tail(&dev->bus_list, &bus->devices);
}

static void reset_env(bool with_rmapi)
{
    nv_mock_lt_reset();
    nv_mock_lt.on_wake = lifetime_on_kthread_wake;
    mock_next_reg_key = 0;
    mock_fail_pre_park = false;
    memset(mock_stop_rc_by_key, 0, sizeof(mock_stop_rc_by_key));
    memset(nv_rs_rmapi_gpu_nodes, 0, sizeof(nv_rs_rmapi_gpu_nodes));
    memset(nv_rs_hwmon_slots, 0, sizeof(nv_rs_hwmon_slots));
    pci_target = "*";
    m10_probe_only = false;
    m10_runtime = true;
    m10_init_ring = true;
    m10_verified_end = 0;
    runtime_engines = true;
    CHECK(nv_rs_gpu_owner_queue_init() == 0);
    if (with_rmapi)
        CHECK(nv_rs_rmapi_node_init() == 0);
}

static void cleanup_env(bool with_rmapi)
{
    if (with_rmapi)
        nv_rs_rmapi_node_exit();
    nv_rs_gpu_owner_queue_destroy();
}

/* Scenario 1: Normal removal (1a: RMAPI-registered, 1b: non-RMAPI) */
static void test_scenario_1_normal_removal(void)
{
    for (int mode = 0; mode < 2; mode++) {
        bool with_rmapi = (mode == 0);
        int base_refs = with_rmapi ? 3 : 2;
        struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
        struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
        struct pci_dev pex_ds = { .pcie_type = PCI_EXP_TYPE_DOWNSTREAM, .upstream = &pex_up };
        struct pci_dev dev;
        struct pci_bus bus;
        u32 bar0[1024];

        reset_env(with_rmapi);
        init_probe_m10_dev(&dev, &bus, &pex_ds, bar0, "0000:44:00.0", 0x44, 100);

        /* Phase A: Real nv_rs_probe */
        CHECK(nv_rs_probe(&dev, NULL) == 0);
        struct nv_rs_gpu_owner *owner = pci_get_drvdata(&dev);
        CHECK(owner != NULL && owner->pci != NULL);
        int wp = nv_mock_watch_pci(owner->pci);
        int wo = nv_mock_watch_owner(owner);
        CHECK(nv_rs_m10_arm_handoff(owner->pci, 0xd0012020u) == 0);
        bar0[0x200 / 4] = 0x12345678u;

        CHECK(nv_mock_lt.module_refs == 0);
        CHECK(nv_mock_lt.caller_task_refs == 0);
        CHECK(watched_pci_refs(wp) == base_refs);
        CHECK(dev.region0_held == 1);

        /* Phase B: nv_rs_gpu_owner_runtime_start -> +1 module_refs, +1 task_refs, +1 pci_refs */
        CHECK(nv_rs_gpu_owner_runtime_start(owner) == 0);
        CHECK(nv_mock_lt.module_refs == 1);
        CHECK(nv_mock_lt.caller_task_refs == 1 && nv_mock_lt.live_tasks == 1);
        CHECK(nv_mock_lt.kthread_stops == 0);
        CHECK(watched_pci_refs(wp) == base_refs + 1);

        /* Phase C: Explicit clean nv_rs_gpu_owner_runtime_stop -> joins kthread_stop, releases pins */
        CHECK(nv_rs_gpu_owner_runtime_stop(owner) == 0);
        CHECK(nv_mock_lt.module_refs == 0);
        CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
        CHECK(nv_mock_lt.kthread_stops == 1 && nv_mock_lt.tasks_freed == 1);
        CHECK(watched_pci_refs(wp) == base_refs);
        CHECK(!nv_mock_lt.pci_watch[wp].freed && !nv_mock_lt.owner_watch[wo].freed);

        /* Phase D: nv_rs_remove -> idempotent stop, 0 refs, pci & owner freed, PMC restored */
        nv_rs_remove(&dev);
        CHECK(nv_mock_lt.module_refs == 0);
        CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
        CHECK(nv_mock_lt.kthread_stops == 1);
        CHECK(watched_pci_refs(wp) == 0);
        CHECK(nv_mock_lt.pci_freed_count == 1 && nv_mock_lt.owner_freed_count == 1);
        CHECK(dev.region0_held == 0 && dev.dev_refs == 1);
        CHECK(nv_rs_gpu_owner_pending() == 0);
        CHECK(nv_mock_lt.kzalloc_live == 0);
        CHECK(bar0[0x200 / 4] == 0xd0012020u);

        cleanup_env(with_rmapi);
    }
}

/* Scenario 2a: Synchronous stop refusal (-EBUSY) WITH RMAPI reader on 4-die PEX8747 card */
static void test_scenario_2a_stop_refusal_with_rmapi_reader(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev pex_up = { .dev = { .init_name = "0000:42:00.0" }, .pcie_type = PCI_EXP_TYPE_UPSTREAM, .upstream = &root };
    struct pci_dev pex_ds[4], dev[4];
    struct pci_bus bus[4];
    u32 bar0[4][1024];
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };
    int wp[4], wo[4];
    struct nv_rs_pci *lease0 = NULL;
    u16 cmd = 0;
    u32 val = 0;

    reset_env(true);
    for (int i = 0; i < 4; i++) {
        memset(&pex_ds[i], 0, sizeof(pex_ds[i]));
        pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        pex_ds[i].upstream = &pex_up;
        init_probe_m10_dev(&dev[i], &bus[i], &pex_ds[i], bar0[i], bdfs[i], (unsigned char)(0x44 + i), 110 + i);
        CHECK(nv_rs_probe(&dev[i], NULL) == 0);
        struct nv_rs_gpu_owner *o = pci_get_drvdata(&dev[i]);
        wp[i] = nv_mock_watch_pci(o->pci);
        wo[i] = nv_mock_watch_owner(o);
        if (i == 0)
            lease0 = o->pci;
        CHECK(watched_pci_refs(wp[i]) == 3);
        CHECK(nv_rs_gpu_owner_runtime_start(o) == 0);
        CHECK(watched_pci_refs(wp[i]) == 4);
    }
    CHECK(nv_mock_lt.module_refs == 4);
    CHECK(nv_mock_lt.caller_task_refs == 4 && nv_mock_lt.live_tasks == 4);

    /* Arm PMC handoff on Die 0 (wedged) and Sibling Die 1 (healthy) */
    CHECK(nv_rs_m10_arm_handoff(lease0, 0xd0012020u) == 0);
    bar0[0][0x200 / 4] = 0xbad0fb6du;
    struct nv_rs_gpu_owner *owner1 = pci_get_drvdata(&dev[1]);
    CHECK(nv_rs_m10_arm_handoff(owner1->pci, 0xd0012020u) == 0);
    bar0[1][0x200 / 4] = 0x11111111u;

    /* Inject synchronous stop refusal (-EBUSY) ONLY on Die 0 */
    mock_stop_rc_by_key[0] = -EBUSY;

    /* Unbind Die 0 */
    nv_rs_remove(&dev[0]);

    /* Die 0 task joined & freed, owner freed, single-die fenced, +1 module & +2 pci_refs retained! */
    CHECK(nv_mock_lt.kthread_stops == 1 && nv_mock_lt.tasks_freed == 1);
    CHECK(nv_mock_lt.caller_task_refs == 3 && nv_mock_lt.live_tasks == 3);
    CHECK(nv_mock_lt.owner_watch[wo[0]].freed && nv_mock_lt.owner_freed_count == 1);
    CHECK(!nv_mock_lt.pci_watch[wp[0]].freed && nv_mock_lt.pci_freed_count == 0);
    CHECK(watched_pci_refs(wp[0]) == 2); /* +1 gpu_owner runtime pin + +1 rmapi_node->retained */
    CHECK(nv_rs_rmapi_gpu_nodes[0].retained);
    CHECK(nv_mock_lt.module_refs == 4);  /* Die 0's +1 THIS_MODULE pin stays retained! */
    CHECK(dev[0].region0_held == 1);
    CHECK(nv_rs_pci_is_aer_fenced(lease0) && nv_rs_pci_is_removed(lease0));
    CHECK(!dev[0].master);
    CHECK(pci_read_config_word(&dev[0], PCI_COMMAND, &cmd) == 0 && !(cmd & PCI_COMMAND_MASTER));
    CHECK(bar0[0][0x200 / 4] == 0xbad0fb6du);

    /* PEX8747 Sibling Dies 1..3 remain live, unfenced, bus-master enabled, and unbind cleanly to 0! */
    for (int i = 1; i < 4; i++) {
        struct nv_rs_gpu_owner *oi = pci_get_drvdata(&dev[i]);
        CHECK(!nv_rs_pci_is_aer_fenced(oi->pci) && !nv_rs_pci_is_removed(oi->pci));
        CHECK(dev[i].master);
        CHECK(pci_read_config_word(&dev[i], PCI_COMMAND, &cmd) == 0 && (cmd & PCI_COMMAND_MASTER) != 0);
        CHECK(nv_rs_pci_read32(oi->pci, 0, &val) == 0 && val == 0x1173d0a2u);
        nv_rs_remove(&dev[i]);
        CHECK(watched_pci_refs(wp[i]) == 0);
        CHECK(nv_mock_lt.pci_watch[wp[i]].freed && nv_mock_lt.owner_watch[wo[i]].freed);
        CHECK(dev[i].region0_held == 0);
    }
    CHECK(bar0[1][0x200 / 4] == 0xd0012020u);

    /* Final card state: siblings 1..3 completely freed; Die 0 keeps module_refs=1 & pci_refs=2! */
    CHECK(nv_mock_lt.kthread_stops == 4 && nv_mock_lt.tasks_freed == 4);
    CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
    CHECK(nv_mock_lt.owner_freed_count == 4);
    CHECK(nv_mock_lt.pci_freed_count == 3);
    CHECK(nv_mock_lt.module_refs == 1);
    CHECK(watched_pci_refs(wp[0]) == 2 && !nv_mock_lt.pci_watch[wp[0]].freed);

    cleanup_env(true);
    /* Even if rmapi_node_exit ran, neither cookie nor gpu_owner pin was dropped: pci_refs stays 2! */
    CHECK(watched_pci_refs(wp[0]) == 2 && nv_mock_lt.module_refs == 1);
}

/* Scenario 2b: Synchronous stop refusal (-EIO) WITHOUT RMAPI reader (/dev/nvidia-rs-<bdf> path) */
static void test_scenario_2b_stop_refusal_without_rmapi_reader(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev dev;
    struct pci_bus bus;
    u32 bar0[1024];
    u16 cmd = 0;

    reset_env(false); /* nv_rs_rmapi_state == NULL -> node->release absent! */
    init_probe_m10_dev(&dev, &bus, &root, bar0, "0000:44:00.0", 0x44, 120);

    CHECK(nv_rs_probe(&dev, NULL) == 0);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(&dev);
    struct nv_rs_pci *lease = owner->pci;
    int wp = nv_mock_watch_pci(lease);
    int wo = nv_mock_watch_owner(owner);
    CHECK(watched_pci_refs(wp) == 2); /* +1 owner->owns_pci + +1 bound_gpus */

    CHECK(nv_rs_m10_arm_handoff(lease, 0xd0012020u) == 0);
    bar0[0x200 / 4] = 0xbad0fb6du;

    CHECK(nv_rs_gpu_owner_runtime_start(owner) == 0);
    CHECK(nv_mock_lt.module_refs == 1);
    CHECK(nv_mock_lt.caller_task_refs == 1 && nv_mock_lt.live_tasks == 1);
    CHECK(watched_pci_refs(wp) == 3); /* +1 gpu_owner runtime pin */

    mock_stop_rc_by_key[0] = -EIO;
    nv_rs_remove(&dev);

    /* Subcase 2b verified: owner freed, kthread exited, single-die fenced, AND
     * gpu_owner's runtime pin keeps module_refs=1 and pci_refs=1 (NO raw eng.pci UAF!) */
    CHECK(nv_mock_lt.kthread_stops == 1 && nv_mock_lt.tasks_freed == 1);
    CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
    CHECK(nv_mock_lt.owner_watch[wo].freed && nv_mock_lt.owner_freed_count == 1);
    CHECK(nv_mock_lt.module_refs == 1);
    CHECK(watched_pci_refs(wp) == 1 && !nv_mock_lt.pci_watch[wp].freed && nv_mock_lt.pci_freed_count == 0);
    CHECK(dev.region0_held == 1);
    CHECK(nv_rs_pci_is_aer_fenced(lease) && nv_rs_pci_is_removed(lease));
    CHECK(pci_read_config_word(&dev, PCI_COMMAND, &cmd) == 0 && !(cmd & PCI_COMMAND_MASTER));
    CHECK(bar0[0x200 / 4] == 0xbad0fb6du);

    cleanup_env(false);
}

/* Scenario 3: Pre-park startup failure, try_module_get / kthread_create failures, & idempotency */
static void test_scenario_3_startup_failures_and_stop_idempotency(void)
{
    struct pci_dev root = { .dev = { .init_name = "0000:40:02.0" }, .pcie_type = PCI_EXP_TYPE_ROOT_PORT };
    struct pci_dev dev;
    struct pci_bus bus;
    u32 bar0[1024];

    reset_env(true);
    init_probe_m10_dev(&dev, &bus, &root, bar0, "0000:44:00.0", 0x44, 130);
    CHECK(nv_rs_probe(&dev, NULL) == 0);
    struct nv_rs_gpu_owner *owner = pci_get_drvdata(&dev);
    int wp = nv_mock_watch_pci(owner->pci);
    int wo = nv_mock_watch_owner(owner);
    CHECK(watched_pci_refs(wp) == 3);

    /* 3a: Dying module (try_module_get == false) -> -ENODEV, zero leaked refs */
    nv_mock_lt.module_dying = true;
    CHECK(nv_rs_gpu_owner_runtime_start(owner) == -ENODEV);
    nv_mock_lt.module_dying = false;
    CHECK(nv_mock_lt.module_refs == 0 && watched_pci_refs(wp) == 3 && nv_mock_lt.caller_task_refs == 0);

    /* 3b: kthread_create failure (-ENOMEM) -> rolls back pci_put & module_put */
    nv_mock_lt.kthread_create_fail_err = -ENOMEM;
    CHECK(nv_rs_gpu_owner_runtime_start(owner) == -ENOMEM);
    nv_mock_lt.kthread_create_fail_err = 0;
    CHECK(nv_mock_lt.module_refs == 0 && watched_pci_refs(wp) == 3 && nv_mock_lt.caller_task_refs == 0);

    /* 3c: Pre-park startup failure (-EIO before runtime_parked) -> joins kthread_stop & releases pins */
    mock_fail_pre_park = true;
    mock_pre_park_err = -EIO;
    CHECK(nv_rs_gpu_owner_runtime_start(owner) == -EIO);
    mock_fail_pre_park = false;
    CHECK(!nv_rs_gpu_owner_runtime_is_started(owner));
    CHECK(!nv_rs_gpu_owner_runtime_stop_failed(owner));
    CHECK(nv_mock_lt.kthread_stops == 1 && nv_mock_lt.tasks_freed == 1);
    CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
    CHECK(nv_mock_lt.module_refs == 0 && watched_pci_refs(wp) == 3);

    /* 3d-1: Start cleanly, then call nv_rs_gpu_owner_runtime_stop() 3x -> idempotent! */
    CHECK(nv_rs_gpu_owner_runtime_start(owner) == 0);
    CHECK(nv_mock_lt.module_refs == 1 && watched_pci_refs(wp) == 4);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner) == 0);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner) == 0);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner) == 0);
    CHECK(nv_mock_lt.kthread_stops == 2 && nv_mock_lt.tasks_freed == 2);
    CHECK(nv_mock_lt.module_refs == 0 && watched_pci_refs(wp) == 3);

    /* Clean remove after pre-park + clean-restart cycle -> 0 refs, NOT wedge-fenced! */
    nv_rs_remove(&dev);
    CHECK(watched_pci_refs(wp) == 0 && nv_mock_lt.pci_watch[wp].freed && nv_mock_lt.owner_watch[wo].freed);
    CHECK(nv_mock_lt.module_refs == 0 && nv_mock_lt.kzalloc_live == 0);

    /* 3d-2: Refused stop idempotency: 3x repeat calls return -EBUSY without double-stop or double-put */
    struct pci_dev dev2;
    struct pci_bus bus2;
    u32 bar0_2[1024];
    init_probe_m10_dev(&dev2, &bus2, &root, bar0_2, "0000:45:00.0", 0x45, 131);
    CHECK(nv_rs_probe(&dev2, NULL) == 0);
    struct nv_rs_gpu_owner *owner2 = pci_get_drvdata(&dev2);
    int wp2 = nv_mock_watch_pci(owner2->pci);
    mock_stop_rc_by_key[owner2->key.index] = -EBUSY;
    CHECK(nv_rs_gpu_owner_runtime_start(owner2) == 0);
    CHECK(nv_mock_lt.module_refs == 1 && watched_pci_refs(wp2) == 4);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner2) == -EBUSY);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner2) == -EBUSY);
    CHECK(nv_rs_gpu_owner_runtime_stop(owner2) == -EBUSY);
    CHECK(nv_mock_lt.kthread_stops == 3 && nv_mock_lt.tasks_freed == 3);
    CHECK(nv_mock_lt.module_refs == 1 && watched_pci_refs(wp2) == 4);
    nv_rs_remove(&dev2);
    CHECK(nv_mock_lt.module_refs == 1 && watched_pci_refs(wp2) == 2);

    cleanup_env(true);
}

int main(void)
{
    test_scenario_1_normal_removal();
    test_scenario_2a_stop_refusal_with_rmapi_reader();
    test_scenario_2b_stop_refusal_without_rmapi_reader();
    test_scenario_3_startup_failures_and_stop_idempotency();
    printf("{\"owner_lifetime_checks\":%u,\"scenarios_verified\":[\"1a_normal_rmapi\",\"1b_normal_non_rmapi\",\"2a_refused_with_rmapi\",\"2b_refused_without_rmapi\",\"3_startup_and_idempotency\"],\"physical_device_access\":false}\n",
           checks);
    return 0;
}
