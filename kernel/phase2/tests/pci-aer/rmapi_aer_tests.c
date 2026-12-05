// SPDX-License-Identifier: GPL-2.0
/*
 * End-to-end offline regression suite exercising the ACTUAL PRODUCTION
 * kernel-open/nvidia/rmapi_node.c mmap + revoke + release + metadata paths
 * directly coupled with kernel-open/nvidia/{pci_driver.c,pci_adapter.c,gpu_owner.c}.
 *
 * ZERO stubbing of rmapi_node.c mmap/revoke logic!
 * Includes a runtime lock-order cycle detector verifying:
 *   - mmap_lock -> nv_rs_rmapi_lock -> p->access (acyclic)
 *   - nv_rs_aer_lock -> p->access (acyclic)
 *   - nv_rs_aer_lock and nv_rs_rmapi_lock NEVER nested in either direction
 *   - unmap_mapping_range (i_mmap_rwsem), remap_pfn_range, zap_vma_ptes, and
 *     synchronize_irq NEVER called while any driver lock is held
 *
 * Scenarios covered:
 *   A. Normal BAR0/BAR1/USERD nv_rs_rmapi_mmap -> AER nv_rs_aer_error_detected ->
 *      actual nv_rs_rmapi_revoke_pci_io zaps recorded PTEs & blocks new mmap (-ENODEV)
 *      and blocks new map_register/map_video/open (-ENODEV / INVALID_ARGUMENT).
 *   B. Replaced/cleared mapping metadata: VMA 1 mapped under metadata A, then
 *      metadata replaced with B (and VMA 2 mapped) or cleared -> AER revoke
 *      STILL zaps VMA 1 and VMA 2 cleanly!
 *   C. File closed with VMA retained: fd closed/released while VMA stays mapped
 *      on inode->i_mapping -> AER revoke STILL zaps the retained VMA via
 *      node->io_inode AND reports had_active=true (keeping card fail-closed!).
 *   D. mmap racing AER reset (TOCTOU): deterministic hook inside remap_pfn_range()
 *      fires nv_rs_aer_error_detected(frozen) -> nv_rs_rmapi_revoke_pci_io() while
 *      the new VMA is not yet linked in inode->i_mapping->i_mmap (matching real
 *      Linux mmap_region). Post-remap re-check detects io_fenced/io_revoke_seq,
 *      zaps the just-installed PTEs via zap_vma_ptes(), and returns -ENODEV
 *      with ZERO surviving live BAR PTEs!
 */
#define NV_RS_RMAPI_HOST_TEST 1
#include <linux/nv_rs_aer_mock.h>
#include "gpu_bridge.h"
#include "gpu_owner.h"
#include "rmapi_node.h"

bool nv_mock_hypervisor = false;
int nv_mock_sync_irq_calls = 0;
int nv_mock_last_sync_irq = 0;

static struct pid mock_tgid = { .nr = 1234, .refs = 1 };
static struct cred mock_cred = { .uid = 0 };
static struct files_struct mock_files = { 0 };
struct task_struct_cur nv_mock_current = {
    .files = &mock_files,
    .tgid = &mock_tgid,
    .cred = &mock_cred,
};

/* Lock-order runtime detector */
enum {
    LK_MMAP  = 1 << 0,
    LK_AER   = 1 << 1,
    LK_RMAPI = 1 << 2,
    LK_PCI   = 1 << 3,
    LK_IMMAP = 1 << 4,
};
static unsigned int lock_mask = 0;
static unsigned int lock_events = 0;

/* Tracked PTEs installed by remap_pfn_range and zapped by unmap_mapping_range / zap_vma_ptes */
#define MAX_MOCK_PTES 32
struct mock_pte_entry {
    bool in_use;
    bool live;
    struct vm_area_struct *vma;
    struct address_space *mapping;
    unsigned long addr;
    unsigned long pfn;
    unsigned long size;
};
static struct mock_pte_entry mock_ptes[MAX_MOCK_PTES];
static int mock_unmap_calls = 0;
static int mock_zap_calls = 0;

/* Optional deterministic race callback fired inside remap_pfn_range() */
static void (*mock_remap_race_hook)(struct vm_area_struct *vma) = NULL;

/* FD table for fget() in nv_rs_rmapi_os_map_register / nv_rs_rmapi_os_map_video */
#define MAX_MOCK_FDS 16
static struct file *mock_fd_table[MAX_MOCK_FDS];
struct file *nv_mock_fget(unsigned int fd)
{
    if (fd >= MAX_MOCK_FDS || !mock_fd_table[fd])
        return NULL;
    mock_fd_table[fd]->refs++;
    return mock_fd_table[fd];
}

/* External Rust symbols required to link rmapi_node.c + pci_driver.c standalone */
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
int nv_rs_gpu_registry_publish(void *s, struct nv_rs_pci *p, struct nv_rs_gpu_key *k) { (void)s; (void)p; (void)k; return 0; }
int nv_rs_gpu_registry_retire(void *s, const struct nv_rs_gpu_key *k) { (void)s; (void)k; return 0; }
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
int nv_rs_gpu_set_probe_identity(void *s, u32 d, u32 b, u32 sl, u32 f, u32 fl) { (void)s; (void)d; (void)b; (void)sl; (void)f; (void)fl; return 0; }
void nv_rs_gpu_mark_removed(void *s) { (void)s; }
void nv_rs_gpu_retry_cleanup(void *s) { (void)s; }

/* Include ALL ACTUAL PRODUCTION C SOURCES together (zero stubs between them!) */
#include "gpu_owner.c"
#include "pci_adapter.c"
#include "hwmon_adapter.c"
#include "rmapi_node.c"
#define nv_rs_rmapi_release nv_rs_pci_drv_rmapi_release
#include "pci_driver.c"
#undef nv_rs_rmapi_release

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

/* Rust RMAPI state stubs matching rmapi_node.c exact extern prototypes */
static int mock_next_minor = 0;
static struct { u32 domain; u8 bus; u8 slot; bool live; } mock_rmapi_gpus[32];
size_t nv_rs_rmapi_state_size(void) { return 64; }
size_t nv_rs_rmapi_state_align(void) { return 8; }
int nv_rs_rmapi_init(void *state) { (void)state; memset(mock_rmapi_gpus, 0, sizeof(mock_rmapi_gpus)); mock_next_minor = 0; return 0; }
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

/* Runtime lock-order verifier */
void nv_mock_on_mutex_lock(struct mutex *m)
{
    lock_events++;
    if (m == &nv_rs_aer_lock) {
        /* nv_rs_aer_lock MUST NEVER nest inside nv_rs_rmapi_lock, p->access, or i_mmap_rwsem */
        assert((lock_mask & (LK_RMAPI | LK_PCI | LK_IMMAP)) == 0);
        lock_mask |= LK_AER;
    } else if (m == &nv_rs_rmapi_lock) {
        /* nv_rs_rmapi_lock MUST NEVER nest inside nv_rs_aer_lock, p->access, or i_mmap_rwsem */
        assert((lock_mask & (LK_AER | LK_PCI | LK_IMMAP)) == 0);
        lock_mask |= LK_RMAPI;
    } else if (m->lock_id == LK_PCI) {
        /* p->access is leaf lock (may nest under AER or RMAPI, never under i_mmap_rwsem) */
        assert((lock_mask & LK_IMMAP) == 0);
        lock_mask |= LK_PCI;
    }
}

void nv_mock_on_mutex_unlock(struct mutex *m)
{
    if (m == &nv_rs_aer_lock)
        lock_mask &= ~LK_AER;
    else if (m == &nv_rs_rmapi_lock)
        lock_mask &= ~LK_RMAPI;
    else if (m->lock_id == LK_PCI)
        lock_mask &= ~LK_PCI;
}

void nv_mock_on_sync_irq(unsigned int irq)
{
    (void)irq;
    /* synchronize_irq MUST NEVER be called while any driver lock is held */
    assert((lock_mask & (LK_AER | LK_RMAPI | LK_PCI)) == 0);
}

void nv_mock_on_trpnd_wait(struct pci_dev *p)
{
    (void)p;
    /* pci_wait_for_pending_transaction sleeps (msleep): MUST NEVER run under any driver/mm lock! */
    assert((lock_mask & (LK_MMAP | LK_AER | LK_RMAPI | LK_PCI | LK_IMMAP)) == 0);
}

int nv_mock_remap_pfn_range(struct vm_area_struct *vma, unsigned long addr,
                            unsigned long pfn, unsigned long size, pgprot_t prot)
{
    (void)prot;
    /* Kernel holds mmap_lock during f_op->mmap; NO driver lock may be held here! */
    assert((lock_mask & LK_MMAP) != 0);
    assert((lock_mask & (LK_AER | LK_RMAPI | LK_PCI)) == 0);

    for (int i = 0; i < MAX_MOCK_PTES; i++) {
        if (!mock_ptes[i].in_use) {
            mock_ptes[i].in_use = true;
            mock_ptes[i].live = true;
            mock_ptes[i].vma = vma;
            mock_ptes[i].mapping = vma->vm_file && vma->vm_file->f_inode
                                       ? vma->vm_file->f_inode->i_mapping
                                       : NULL;
            mock_ptes[i].addr = addr;
            mock_ptes[i].pfn = pfn;
            mock_ptes[i].size = size;
            break;
        }
    }
    if (mock_remap_race_hook) {
        void (*hook)(struct vm_area_struct *) = mock_remap_race_hook;
        mock_remap_race_hook = NULL;
        /* Drop LK_MMAP around simulated concurrent AER thread on another CPU */
        unsigned int saved = lock_mask;
        lock_mask &= ~LK_MMAP;
        hook(vma);
        lock_mask = saved;
    }
    return 0;
}

void nv_mock_zap_vma_ptes(struct vm_area_struct *vma, unsigned long addr,
                          unsigned long size)
{
    (void)addr;
    (void)size;
    /* Called with mmap_lock held and ZERO driver locks held */
    assert((lock_mask & LK_MMAP) != 0);
    assert((lock_mask & (LK_AER | LK_RMAPI | LK_PCI)) == 0);
    mock_zap_calls++;
    for (int i = 0; i < MAX_MOCK_PTES; i++) {
        if (mock_ptes[i].in_use && mock_ptes[i].vma == vma)
            mock_ptes[i].live = false;
    }
}

void nv_mock_unmap_mapping_range(struct address_space *mapping,
                                 s64 holebegin, s64 holelen, int even_cows)
{
    (void)holebegin;
    (void)holelen;
    (void)even_cows;
    /* i_mmap_rwsem: MUST NEVER be called while any driver lock is held! */
    assert((lock_mask & (LK_AER | LK_RMAPI | LK_PCI)) == 0);
    lock_mask |= LK_IMMAP;
    mock_unmap_calls++;
    for (int i = 0; i < MAX_MOCK_PTES; i++) {
        /* Real Linux mmap_region only links VMA into i_mmap AFTER f_op->mmap returns 0 */
        if (mock_ptes[i].in_use && mock_ptes[i].live &&
            mock_ptes[i].mapping == mapping &&
            mock_ptes[i].vma && mock_ptes[i].vma->linked_in_i_mmap) {
            mock_ptes[i].live = false;
        }
    }
    lock_mask &= ~LK_IMMAP;
}

static int count_live_ptes(void)
{
    int n = 0;
    for (int i = 0; i < MAX_MOCK_PTES; i++) {
        if (mock_ptes[i].in_use && mock_ptes[i].live)
            n++;
    }
    return n;
}

static bool pte_is_live(struct vm_area_struct *vma)
{
    for (int i = 0; i < MAX_MOCK_PTES; i++) {
        if (mock_ptes[i].in_use && mock_ptes[i].vma == vma && mock_ptes[i].live)
            return true;
    }
    return false;
}

/* Simulates kernel do_mmap() -> f_op->mmap() -> vma_link_file() */
static int simulate_kernel_mmap(struct file *filp, struct vm_area_struct *vma,
                                unsigned long start, unsigned long len)
{
    int rc;
    memset(vma, 0, sizeof(*vma));
    vma->vm_start = start;
    vma->vm_end = start + len;
    vma->vm_pgoff = 0;
    vma->vm_flags = VM_SHARED | VM_WRITE | VM_MAYWRITE;
    vma->vm_file = filp;
    vma->linked_in_i_mmap = false;

    lock_mask |= LK_MMAP;
    rc = nv_rs_rmapi_mmap(filp, vma);
    lock_mask &= ~LK_MMAP;
    if (rc == 0)
        vma->linked_in_i_mmap = true;
    return rc;
}

static unsigned int checks = 0;
#define CHECK(e) do { assert(e); checks++; } while (0)

struct test_card {
    struct pci_dev root, pex_up, pex_ds[4], dev[4];
    struct pci_bus bus[4];
    struct nv_rs_pci lease[4];
    struct nv_rs_gpu_owner owner[4];
    struct inode dev_inode[4];
    u32 bar0[4][256];
    int minor[4];
};

static void setup_card(struct test_card *c)
{
    const char *bdfs[4] = { "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0" };
    memset(c, 0, sizeof(*c));
    memset(mock_ptes, 0, sizeof(mock_ptes));
    memset(mock_fd_table, 0, sizeof(mock_fd_table));
    memset(nv_rs_rmapi_gpu_nodes, 0, sizeof(nv_rs_rmapi_gpu_nodes));
    mock_unmap_calls = 0;
    mock_zap_calls = 0;
    nv_mock_sync_irq_calls = 0;
    mock_remap_race_hook = NULL;

    CHECK(nv_rs_rmapi_node_init() == 0);
    c->root.dev.init_name = "0000:40:02.0";
    c->root.pcie_type = PCI_EXP_TYPE_ROOT_PORT;
    c->pex_up.dev.init_name = "0000:42:00.0";
    c->pex_up.pcie_type = PCI_EXP_TYPE_UPSTREAM;
    c->pex_up.upstream = &c->root;

    for (int i = 0; i < 4; i++) {
        c->bus[i].domain = 0;
        c->bus[i].number = (unsigned char)(0x44 + i);
        c->bus[i].self = &c->pex_ds[i];
        INIT_LIST_HEAD(&c->bus[i].devices);
        INIT_LIST_HEAD(&c->bus[i].children);
        c->pex_ds[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        c->pex_ds[i].upstream = &c->pex_up;
        c->pex_ds[i].subordinate = &c->bus[i];

        c->dev[i].dev.init_name = bdfs[i];
        c->dev[i].bus = &c->bus[i];
        list_add_tail(&c->dev[i].bus_list, &c->bus[i].devices);
        c->dev[i].vendor = 0x10de;
        c->dev[i].device = 0x13bd;
        c->dev[i].subsystem_vendor = 0x10de;
        c->dev[i].subsystem_device = 0x1160;
        c->dev[i].pcie_type = PCI_EXP_TYPE_ENDPOINT;
        c->dev[i].upstream = &c->pex_ds[i];
        c->dev[i].enable_cnt = 1;
        c->dev[i].master = true;
        c->dev[i].dev_refs = 1;
        c->dev[i].irq = 100 + i;
        c->dev[i].cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
        c->dev[i].resource[0] = (struct resource){ .start = 0x90000000ULL + (u64)i * 0x1000000ULL, .end = 0x90ffffffULL + (u64)i * 0x1000000ULL, .flags = IORESOURCE_MEM };
        c->dev[i].resource[1] = (struct resource){ .start = 0x3b00000000ULL + (u64)i * 0x10000000ULL, .end = 0x3b0fffffffULL + (u64)i * 0x10000000ULL, .flags = IORESOURCE_MEM };
        c->dev[i].resource[3] = (struct resource){ .start = 0x3c00000000ULL + (u64)i * 0x2000000ULL, .end = 0x3c01ffffffULL + (u64)i * 0x2000000ULL, .flags = IORESOURCE_MEM };
        c->dev[i].resource[5] = (struct resource){ .start = 0xe000, .end = 0xe07f, .flags = IORESOURCE_IO };

        c->bar0[i][0] = 0x1173d0a2u;
        c->lease[i].pdev = &c->dev[i];
        c->lease[i].bar0 = c->bar0[i];
        c->lease[i].length = 4096;
        c->lease[i].probe_boot0 = 0x1173d0a2u;
        mutex_init(&c->lease[i].access);
        c->lease[i].access.lock_id = LK_PCI;
        kref_init(&c->lease[i].refs);

        c->owner[i].pci = &c->lease[i];
        c->owner[i].gpu = (void *)&c->owner[i];
        mutex_init(&c->owner[i].operation);
        mutex_init(&c->owner[i].runtime_lock);
        pci_set_drvdata(&c->dev[i], &c->owner[i]);

        c->dev_inode[i].i_mapping = &c->dev_inode[i].mapping_storage;
        c->dev_inode[i].mapping_storage.id = i + 1;
        c->dev_inode[i].refcount = 1;

        nv_rs_bound_register(&c->dev[i], &c->lease[i], &c->owner[i]);
        c->minor[i] = nv_rs_rmapi_node_gpu_add(&c->dev[i], 0x1173d0a2u);
        CHECK(c->minor[i] == i);
    }
}

static void teardown_card(struct test_card *c)
{
    for (int i = 0; i < 4; i++) {
        nv_rs_bound_unregister(&c->dev[i]);
        nv_rs_rmapi_node_gpu_remove(&c->dev[i]);
        CHECK(c->dev_inode[i].refcount == 1);
    }
    nv_rs_rmapi_node_exit();
}

static void open_gpu_fd(struct test_card *c, int die, int fd_num, struct file *filp)
{
    memset(filp, 0, sizeof(*filp));
    filp->f_op = &nv_rs_rmapi_gpu_operations;
    filp->f_inode = &c->dev_inode[die];
    filp->f_cred = &mock_cred;
    filp->private_data = &nv_rs_rmapi_gpu_nodes[c->minor[die]].misc;
    filp->refs = 1;
    CHECK(nv_rs_rmapi_gpu_open_file(&c->dev_inode[die], filp) == 0);
    mock_fd_table[fd_num] = filp;
}

/* Scenario A: Normal mmap -> card-wide AER -> actual rmapi_node.c revoke zaps PTEs & blocks new opens/maps/mmaps */
static void test_a_normal_mmap_and_aer_revoke(void)
{
    struct test_card c;
    struct file f0, f1;
    struct vm_area_struct vma0, vma1, vma_new;
    u64 addr = 0;

    setup_card(&c);
    open_gpu_fd(&c, 0, 3, &f0);
    open_gpu_fd(&c, 1, 4, &f1);

    /* Attach BAR0 mapping on die 0 and BAR1 video mapping on die 1 via production functions */
    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_register(0x1000, PAGE_SIZE, true, 3, &addr) == 0);
    CHECK(nv_rs_rmapi_os_map_video(0x2000, PAGE_SIZE, 4, &addr) == 0);
    mutex_unlock(&nv_rs_rmapi_lock);

    CHECK(simulate_kernel_mmap(&f0, &vma0, 0x10000000UL, PAGE_SIZE) == 0);
    CHECK(simulate_kernel_mmap(&f1, &vma1, 0x20000000UL, PAGE_SIZE) == 0);
    CHECK(count_live_ptes() == 2 && pte_is_live(&vma0) && pte_is_live(&vma1));

    /* Fatal AER on die 0 -> propagates across all 4 dies and revokes BOTH die 0 and die 1 VMAs */
    CHECK(nv_rs_aer_error_detected(&c.dev[0], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(count_live_ptes() == 0);
    CHECK(!pte_is_live(&vma0) && !pte_is_live(&vma1));

    /* Subsequent mmap on fenced die MUST fail with -ENODEV */
    CHECK(simulate_kernel_mmap(&f0, &vma_new, 0x30000000UL, PAGE_SIZE) == -ENODEV);
    CHECK(count_live_ptes() == 0);

    /* Subsequent open on fenced die MUST fail with -ENODEV */
    struct file f_late;
    memset(&f_late, 0, sizeof(f_late));
    f_late.f_op = &nv_rs_rmapi_gpu_operations;
    f_late.f_inode = &c.dev_inode[2];
    f_late.private_data = &nv_rs_rmapi_gpu_nodes[c.minor[2]].misc;
    CHECK(nv_rs_rmapi_gpu_open_file(&c.dev_inode[2], &f_late) == -ENODEV);

    /* Active pre-reset open fds -> slot_reset + resume MUST keep card fail-closed! */
    for (int i = 0; i < 4; i++)
        CHECK(nv_rs_aer_slot_reset(&c.dev[i]) == PCI_ERS_RESULT_RECOVERED);
    for (int i = 0; i < 4; i++) {
        nv_rs_aer_resume(&c.dev[i]);
        CHECK(nv_rs_pci_is_aer_fenced(&c.lease[i]) && c.lease[i].removed);
        CHECK(nv_rs_rmapi_gpu_nodes[c.minor[i]].io_fenced);
    }

    /* Clean close of VMAs and files */
    vma0.vm_ops->close(&vma0);
    vma1.vm_ops->close(&vma1);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[0], &f0) == 0);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[1], &f1) == 0);
    teardown_card(&c);
}

/* Scenario B: Replaced / cleared mapping metadata MUST NOT orphan live VMAs from AER revocation */
static void test_b_replaced_and_cleared_metadata_still_revokes(void)
{
    struct test_card c;
    struct file f0, f1;
    struct vm_area_struct vma0_a, vma0_b, vma1;
    u64 addr = 0;

    setup_card(&c);
    open_gpu_fd(&c, 0, 3, &f0);
    open_gpu_fd(&c, 1, 4, &f1);

    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_register(0x1000, PAGE_SIZE, true, 3, &addr) == 0);
    CHECK(nv_rs_rmapi_os_map_video(0x4000, PAGE_SIZE, 4, &addr) == 0);
    mutex_unlock(&nv_rs_rmapi_lock);

    /* Map VMA A on f0 and VMA on f1 */
    CHECK(simulate_kernel_mmap(&f0, &vma0_a, 0x10000000UL, PAGE_SIZE) == 0);
    CHECK(simulate_kernel_mmap(&f1, &vma1, 0x20000000UL, PAGE_SIZE) == 0);

    /* Simulate metadata replacement on f0 (new BAR0 offset -> map VMA B), and
     * complete metadata clearing (valid=0, is_io=false) on f1 BEFORE AER fires! */
    struct nv_rs_rmapi_file *ctx0 = (struct nv_rs_rmapi_file *)f0.private_data;
    struct nv_rs_rmapi_file *ctx1 = (struct nv_rs_rmapi_file *)f1.private_data;
    mutex_lock(&nv_rs_rmapi_lock);
    ctx0->mapping.io_phys += PAGE_SIZE;
    ctx1->mapping.valid = 0;
    ctx1->mapping.is_io = false;
    mutex_unlock(&nv_rs_rmapi_lock);

    CHECK(simulate_kernel_mmap(&f0, &vma0_b, 0x10004000UL, PAGE_SIZE) == 0);
    CHECK(count_live_ptes() == 3);

    /* Now clear ctx0->mapping metadata too before AER */
    mutex_lock(&nv_rs_rmapi_lock);
    ctx0->mapping.valid = 0;
    ctx0->mapping.is_io = false;
    mutex_unlock(&nv_rs_rmapi_lock);

    /* AER fires -> MUST STILL zap ALL THREE VMAs (vma0_a, vma0_b, vma1)! */
    CHECK(nv_rs_aer_error_detected(&c.dev[0], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(count_live_ptes() == 0);
    CHECK(!pte_is_live(&vma0_a) && !pte_is_live(&vma0_b) && !pte_is_live(&vma1));

    vma0_a.vm_ops->close(&vma0_a);
    vma0_b.vm_ops->close(&vma0_b);
    vma1.vm_ops->close(&vma1);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[0], &f0) == 0);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[1], &f1) == 0);
    teardown_card(&c);
}

/* Scenario C: File closed / removed from open_devices while VMA is still retained on inode->i_mapping */
static void test_c_file_closed_with_retained_vma_still_revokes(void)
{
    struct test_card c;
    struct file f0;
    struct vm_area_struct vma0;
    u64 addr = 0;

    setup_card(&c);
    open_gpu_fd(&c, 0, 3, &f0);

    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_video(0x8000, PAGE_SIZE, 3, &addr) == 0);
    mutex_unlock(&nv_rs_rmapi_lock);

    CHECK(simulate_kernel_mmap(&f0, &vma0, 0x40000000UL, PAGE_SIZE) == 0);
    CHECK(count_live_ptes() == 1 && pte_is_live(&vma0));

    /* Simulate file closing / releasing from nv_rs_rmapi_open_devices while VMA stays mapped */
    CHECK(nv_rs_rmapi_release(&c.dev_inode[0], &f0) == 0);
    mock_fd_table[3] = NULL;
    CHECK(list_empty(&nv_rs_rmapi_open_devices));
    CHECK(count_live_ptes() == 1);

    /* AER fires with open_devices EMPTY -> node->io_inode MUST STILL zap retained vma0
     * AND ever_had_io_mmap MUST STILL keep the card fail-closed across resume! */
    CHECK(nv_rs_aer_error_detected(&c.dev[0], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    CHECK(count_live_ptes() == 0 && !pte_is_live(&vma0));

    for (int i = 0; i < 4; i++)
        CHECK(nv_rs_aer_slot_reset(&c.dev[i]) == PCI_ERS_RESULT_RECOVERED);
    for (int i = 0; i < 4; i++) {
        nv_rs_aer_resume(&c.dev[i]);
        CHECK(nv_rs_pci_is_aer_fenced(&c.lease[i]) && c.lease[i].removed);
    }

    teardown_card(&c);
}

/* Scenario D: mmap racing AER reset mid-remap_pfn_range() (TOCTOU) -> zero surviving BAR PTEs! */
static struct test_card *race_card = NULL;
static void race_fire_aer_mid_remap(struct vm_area_struct *vma)
{
    /* Verify the racing VMA is NOT yet linked in i_mmap (matching real Linux mmap_region) */
    assert(!vma->linked_in_i_mmap);
    assert(pte_is_live(vma));
    /* Fire full card-wide AER right in the middle of remap_pfn_range! */
    assert(nv_rs_aer_error_detected(&race_card->dev[0], pci_channel_io_frozen) == PCI_ERS_RESULT_NEED_RESET);
    /* Because vma is not linked in i_mmap yet, unmap_mapping_range could NOT zap it! */
    assert(pte_is_live(vma));
}

static void test_d_mmap_races_aer_reset_toctou(void)
{
    struct test_card c;
    struct file f0, f1;
    struct vm_area_struct vma_race;
    u64 addr = 0;

    setup_card(&c);
    open_gpu_fd(&c, 0, 3, &f0);
    open_gpu_fd(&c, 1, 4, &f1);

    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_video(0x1000, PAGE_SIZE, 3, &addr) == 0);
    mutex_unlock(&nv_rs_rmapi_lock);

    race_card = &c;
    mock_remap_race_hook = race_fire_aer_mid_remap;

    int zap_before = mock_zap_calls;
    CHECK(simulate_kernel_mmap(&f0, &vma_race, 0x50000000UL, PAGE_SIZE) == -ENODEV);
    CHECK(mock_zap_calls == zap_before + 1);
    CHECK(count_live_ptes() == 0 && !pte_is_live(&vma_race));
    CHECK(!vma_race.linked_in_i_mmap);

    /* On sibling die 1 (which already had an open fd f1), attempting map_register or
     * map_video after the card-wide AER MUST be rejected! */
    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_register(0x1000, PAGE_SIZE, true, 4, &addr) == NV_RS_STATUS_INVALID_ARGUMENT);
    CHECK(nv_rs_rmapi_os_map_video(0x1000, PAGE_SIZE, 4, &addr) == NV_RS_STATUS_INVALID_ARGUMENT);
    mutex_unlock(&nv_rs_rmapi_lock);

    CHECK(nv_rs_rmapi_release(&c.dev_inode[0], &f0) == 0);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[1], &f1) == 0);
    teardown_card(&c);
}

/*
 * Scenario E (Trial 148a29c): Non-AER single-die GM107 internal FB_TIMEOUT
 * (0x2100 = 0x0100_0000, 0xbad0fbxx) starting with runtime_stop_failed == false (CLEAR)
 * and runtime_stop_error == 0!
 *
 * Covers BOTH paths where stop_failed transitions false -> true FOR THE FIRST TIME
 * inside nv_rs_remove(pdev):
 *   1. Die 0 (normal RMAPI-registered GPU): runtime started via nv_rs_rmapi_gpu_open_file,
 *      client maps BAR1 VMA, client is SIGKILLed / closes fd (nv_rs_rmapi_release leaves
 *      runtime_stop_failed == false while VMA stays retained on io_inode), then
 *      nv_rs_remove(&c.dev[0]) runs -> failing stop callback transitions stop_failed
 *      false -> true inside remove -> Die 0 is fenced BEFORE nv_rs_gpu_owner_remove,
 *      retained VMA is zapped, PCI_COMMAND_MASTER == 0 (uvm_maxwell_stopped == true),
 *      and nv_rs_pci_release skips writing m10_saved_pmc to BAR0+0x200!
 *   2. Die 2 (RMAPI gpu_runtime NOT registered / rmapi_node_gpu_remove does not stop
 *      owner): runtime started via nv_rs_gpu_owner_runtime_start with stop_failed == false,
 *      live BAR0 VMA mapped -> nv_rs_remove(&c.dev[2]) runs -> direct idempotent
 *      nv_rs_gpu_owner_runtime_stop(owner) in nv_rs_remove catches it, transitions
 *      stop_failed false -> true BEFORE nv_rs_gpu_owner_remove, zaps Die 2 VMA, and
 *      fences Die 2 ONLY while Sibling Die 1 & Die 3 stay 100% live and unfenced!
 */
static void test_e_non_aer_single_die_wedge_remove_148a29c(void)
{
    struct test_card c;
    struct file f0, f1, f2;
    struct vm_area_struct vma0, vma1, vma2, vma_retry;
    struct nv_rs_pci *lease0_heap;
    u64 addr = 0;
    u16 cmd = 0;

    nv_mock_stop_runtime_calls = 0;
    nv_mock_lt_reset();
    nv_mock_lt.on_wake = mock_on_kthread_wake;
    memset(nv_mock_stop_runtime_rc_by_idx, 0, sizeof(nv_mock_stop_runtime_rc_by_idx));
    setup_card(&c);

    /* Allocate heap lease for Die 0 so we can exercise real nv_rs_pci_release() */
    lease0_heap = kzalloc(sizeof(*lease0_heap), GFP_KERNEL);
    CHECK(lease0_heap != NULL);
    *lease0_heap = c.lease[0];
    mutex_init(&lease0_heap->access);
    lease0_heap->access.lock_id = LK_PCI;
    kref_init(&lease0_heap->refs);
    c.owner[0].pci = lease0_heap;
    nv_rs_bound_unregister(&c.dev[0]);
    nv_rs_bound_register(&c.dev[0], lease0_heap, &c.owner[0]);
    c.bar0[0][0x200 / 4] = 0xbad0fb6du;
    lease0_heap->m10_trial_armed = true;
    lease0_heap->m10_saved_pmc = 0xd0012020u;
    CHECK(nv_rs_pci_get(lease0_heap));
    c.dev[0].dev_refs++;

    for (int i = 0; i < 4; i++)
        c.owner[i].key.index = (u32)i;

    /* Register RMAPI runtime on Dies 0, 1, 3 — intentionally OMIT Die 2 to test
     * the non-RMAPI-registered nv_rs_remove ordering path too! */
    CHECK(nv_rs_rmapi_node_gpu_runtime(&c.dev[0], &c.owner[0]) == 0);
    CHECK(nv_rs_rmapi_node_gpu_runtime(&c.dev[1], &c.owner[1]) == 0);
    CHECK(nv_rs_rmapi_node_gpu_runtime(&c.dev[3], &c.owner[3]) == 0);

    runtime_engines = true;
    open_gpu_fd(&c, 0, 3, &f0); /* automatically calls nv_rs_gpu_owner_runtime_start(&c.owner[0])! */
    open_gpu_fd(&c, 1, 4, &f1);
    open_gpu_fd(&c, 2, 5, &f2);
    CHECK(nv_rs_gpu_owner_runtime_start(&c.owner[2]) == 0);

    for (int i = 0; i < 3; i++) {
        CHECK(nv_rs_gpu_owner_runtime_is_started(&c.owner[i]));
        CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&c.owner[i]));
        CHECK(c.owner[i].runtime_stop_error == 0);
    }

    mutex_lock(&nv_rs_rmapi_lock);
    CHECK(nv_rs_rmapi_os_map_video(0x1000, PAGE_SIZE, 3, &addr) == 0);
    CHECK(nv_rs_rmapi_os_map_video(0x2000, PAGE_SIZE, 4, &addr) == 0);
    CHECK(nv_rs_rmapi_os_map_register(0x1000, PAGE_SIZE, true, 5, &addr) == 0);
    mutex_unlock(&nv_rs_rmapi_lock);

    CHECK(simulate_kernel_mmap(&f0, &vma0, 0x60000000UL, PAGE_SIZE) == 0);
    CHECK(simulate_kernel_mmap(&f1, &vma1, 0x60010000UL, PAGE_SIZE) == 0);
    CHECK(simulate_kernel_mmap(&f2, &vma2, 0x60020000UL, PAGE_SIZE) == 0);
    CHECK(count_live_ptes() == 3);

    /* Simulate SIGKILL closing /dev/nvidia0 BEFORE PCI unbind (while VMA stays retained):
     * nv_rs_rmapi_release does NOT stop the runtime, so stop_failed stays FALSE (0)! */
    CHECK(nv_rs_rmapi_release(&c.dev_inode[0], &f0) == 0);
    mock_fd_table[3] = NULL;
    CHECK(nv_rs_gpu_owner_runtime_is_started(&c.owner[0]));
    CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&c.owner[0]));
    CHECK(c.owner[0].runtime_stop_error == 0);
    CHECK(nv_mock_stop_runtime_calls == 0);
    CHECK(pte_is_live(&vma0));

    /* Inject failing stop_runtime (-EIO) on Die 0 and Die 2 */
    nv_mock_stop_runtime_rc_by_idx[0] = -EIO;
    nv_mock_stop_runtime_rc_by_idx[2] = -EIO;

    /* 1. Run nv_rs_remove on Die 0 (starting with runtime_stop_failed == false!)
     * With m10_reset_wedged_on_remove=true while vma0 is still retained (not yet munmapped),
     * nv_rs_rmapi_has_active_clients() MUST block bus reset (-EBUSY, bus_resets == 0)! */
    m10_reset_wedged_on_remove = true;
    c.dev[0].cfg_devsta = PCI_EXP_DEVSTA_TRPND;
    c.dev[0].trpnd_clear_on_wait = true;
    nv_mock_release_driver_saw_fenced = false;
    nv_mock_expect_fenced_on_release = &c.owner[0];
    nv_rs_remove(&c.dev[0]);
    nv_mock_expect_fenced_on_release = NULL;
    m10_reset_wedged_on_remove = false;

    CHECK(c.dev[0].trpnd_wait_calls == 1 && (c.dev[0].cfg_devsta & PCI_EXP_DEVSTA_TRPND) == 0);
    CHECK(c.bus[0].bus_resets == 0); /* blocked by retained vma0 active_io_vmas == 1! */
    CHECK(nv_rs_rmapi_has_active_clients(&c.dev[0]));
    vma0.vm_ops->close(&vma0);
    CHECK(!nv_rs_rmapi_has_active_clients(&c.dev[0]));

    CHECK(nv_mock_stop_runtime_calls == 1);
    CHECK(nv_rs_gpu_owner_runtime_stop_failed(&c.owner[0]));
    CHECK(nv_mock_release_driver_saw_fenced);
    CHECK(nv_rs_rmapi_gpu_nodes[c.minor[0]].retained);
    CHECK(nv_rs_pci_is_aer_fenced(lease0_heap));
    CHECK(nv_rs_pci_is_removed(lease0_heap));
    CHECK(!c.dev[0].master);
    CHECK(pci_read_config_word(&c.dev[0], PCI_COMMAND, &cmd) == 0 && !(cmd & PCI_COMMAND_MASTER));
    CHECK(!pte_is_live(&vma0));
    CHECK(nv_mock_sync_irq_calls == 1 && nv_mock_last_sync_irq == c.dev[0].irq);

    /* Drop owner + UVM refs on lease0_heap -> gpu_owner runtime pin retains +1 ref
     * on lease0_heap and +1 THIS_MODULE ref, and BAR0+0x200 is untouched! */
    int w0 = nv_mock_watch_pci(lease0_heap);
    nv_rs_pci_put(lease0_heap);
    nv_rs_pci_put(lease0_heap);
    CHECK(!nv_mock_lt.pci_watch[w0].freed && lease0_heap->refs.c == 1);
    CHECK(c.bar0[0][0x200 / 4] == 0xbad0fb6du);

    /* Sibling Dies 1..3 remain 100% live, unfenced, VMAs intact! */
    CHECK(count_live_ptes() == 2 && pte_is_live(&vma1) && pte_is_live(&vma2));
    for (int i = 1; i < 4; i++) {
        CHECK(!nv_rs_pci_is_aer_fenced(&c.lease[i]));
        CHECK(!nv_rs_pci_is_removed(&c.lease[i]));
        CHECK(c.dev[i].master);
        CHECK(pci_read_config_word(&c.dev[i], PCI_COMMAND, &cmd) == 0 && (cmd & PCI_COMMAND_MASTER) != 0);
        CHECK(nv_rs_rmapi_gpu_nodes[c.minor[i]].live && !nv_rs_rmapi_gpu_nodes[c.minor[i]].io_fenced);
    }

    /* 2. Run nv_rs_remove on Die 2 where RMAPI gpu_runtime was NOT registered and
     * runtime_stop_failed starts FALSE (0): direct nv_rs_gpu_owner_runtime_stop(owner)
     * in nv_rs_remove MUST catch it and fence Die 2 BEFORE nv_rs_gpu_owner_remove! */
    CHECK(!nv_rs_gpu_owner_runtime_stop_failed(&c.owner[2]));
    nv_mock_release_driver_saw_fenced = false;
    nv_mock_expect_fenced_on_release = &c.owner[2];
    nv_rs_remove(&c.dev[2]);
    nv_mock_expect_fenced_on_release = NULL;

    CHECK(nv_mock_stop_runtime_calls == 2);
    CHECK(nv_rs_gpu_owner_runtime_stop_failed(&c.owner[2]));
    CHECK(nv_mock_release_driver_saw_fenced);
    CHECK(nv_rs_pci_is_aer_fenced(&c.lease[2]) && nv_rs_pci_is_removed(&c.lease[2]));
    CHECK(!c.dev[2].master && (c.dev[2].cfg_cmd & PCI_COMMAND_MASTER) == 0);
    CHECK(!pte_is_live(&vma2));
    CHECK(simulate_kernel_mmap(&f2, &vma_retry, 0x60030000UL, PAGE_SIZE) == -ENODEV);

    /* Sibling Die 1 & Die 3 STILL remain 100% live, unfenced, and bus-master enabled! */
    CHECK(count_live_ptes() == 1 && pte_is_live(&vma1));
    CHECK(!nv_rs_pci_is_aer_fenced(&c.lease[1]) && (c.dev[1].cfg_cmd & PCI_COMMAND_MASTER) != 0);
    CHECK(!nv_rs_pci_is_aer_fenced(&c.lease[3]) && (c.dev[3].cfg_cmd & PCI_COMMAND_MASTER) != 0);

    vma1.vm_ops->close(&vma1);
    vma2.vm_ops->close(&vma2);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[1], &f1) == 0);
    CHECK(nv_rs_rmapi_release(&c.dev_inode[2], &f2) == 0);
    runtime_engines = false;
    teardown_card(&c);
    /* Die 1 stopped cleanly during teardown_card; wedged Die 0 and Die 2 retain +2 THIS_MODULE refs */
    CHECK(nv_mock_lt.module_refs == 2);
    CHECK(nv_mock_lt.caller_task_refs == 0 && nv_mock_lt.live_tasks == 0);
}

int main(void)
{
    test_a_normal_mmap_and_aer_revoke();
    test_b_replaced_and_cleared_metadata_still_revokes();
    test_c_file_closed_with_retained_vma_still_revokes();
    test_d_mmap_races_aer_reset_toctou();
    test_e_non_aer_single_die_wedge_remove_148a29c();
    CHECK(lock_mask == 0);
    CHECK(lock_events > 0);
    printf("{\"production_rmapi_aer_checks\":%u,\"lock_events_checked\":%u,\"physical_device_access\":false}\n",
           checks, lock_events);
    return 0;
}
