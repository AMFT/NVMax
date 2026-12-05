// SPDX-License-Identifier: GPL-2.0
/*
 * Repeatable offline test suite for Phase 3 Tesla M10 PEX8747 PCIe switch
 * ACS (`0x000d`) relaxation lease, `< 1 TiB` PCIe Multicast (`0x0012`)
 * group lifecycle, 2x M10 (8-die) switch isolation, and `P3-AC8` automatic
 * single-die wedge detach + card-wide AER dead-link (`0xffff`) safety.
 *
 * Compiles the actual `kernel-open/nvidia/` C sources directly with zero
 * physical hardware access.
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

u64 nv_rs_m10_video_end(void) { return 0x1fb8b0000ULL; }
bool nv_rs_pci_admitted(u8 c, u32 s, u16 v, u16 d, u16 sv, u16 sd)
{
    (void)c; (void)s; (void)v; (void)d; (void)sv; (void)sd;
    return true;
}
int nv_rs_gpu_pm_suspend_begin(void *s, u32 a, bool r, u32 *g) { (void)s; (void)a; (void)r; (void)g; return 1; }
void nv_rs_gpu_pm_suspend_rollback(void *s) { (void)s; }
int nv_rs_gpu_pm_resume_begin(void *s, u32 *f, u32 *g) { (void)s; (void)f; (void)g; return 1; }
void nv_rs_gpu_pm_resume_finish(void *s) { (void)s; }
int nv_rs_gpu_pm_runtime_suspend(void *s, bool r) { (void)s; (void)r; return 1; }
int nv_rs_gpu_pm_runtime_resume(void *s, u32 *f) { (void)s; (void)f; return 1; }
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
int nv_rs_gpu_first_open(const struct nv_rs_gpu_key *k) { (void)k; return 0; }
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
void nv_rs_gpu_mark_removed(void *s) { (void)s; }
void nv_rs_gpu_retry_cleanup(void *s) { (void)s; }
void nv_rs_gpu_release_driver(void *s) { (void)s; }

/* Include actual production C sources */
#include "gpu_owner.c"
#include "pci_adapter.c"
#include "hwmon_adapter.c"
#include "pci_driver.c"

void nv_mock_on_trpnd_wait(struct pci_dev *p)
{
    (void)p;
    assert(!nv_rs_aer_lock.held);
}
bool nv_rs_rmapi_revoke_pci_io(struct pci_dev *p) { (void)p; assert(!nv_rs_aer_lock.held); return false; }
void nv_rs_rmapi_unfence_pci_io(struct pci_dev *p) { (void)p; assert(!nv_rs_aer_lock.held); }
bool nv_rs_rmapi_has_active_clients(struct pci_dev *p) { (void)p; assert(!nv_rs_aer_lock.held); return false; }

static unsigned int total_checks = 0;
#define CHECK(expr) do { assert(expr); total_checks++; } while (0)

#define ACS_OFF   0x140u
#define MCAST_OFF 0x200u

static void put_u16_le(u8 *buf, u16 pos, u16 v)
{
    buf[pos] = (u8)(v & 0xffU);
    buf[pos + 1] = (u8)((v >> 8) & 0xffU);
}

static void put_u32_le(u8 *buf, u16 pos, u32 v)
{
    buf[pos] = (u8)(v & 0xffU);
    buf[pos + 1] = (u8)((v >> 8) & 0xffU);
    buf[pos + 2] = (u8)((v >> 16) & 0xffU);
    buf[pos + 3] = (u8)((v >> 24) & 0xffU);
}

static u16 get_u16_le(const u8 *buf, u16 pos)
{
    return (u16)(buf[pos] | ((u16)buf[pos + 1] << 8));
}

static u32 get_u32_le(const u8 *buf, u16 pos)
{
    return (u32)buf[pos] | ((u32)buf[pos + 1] << 8) |
           ((u32)buf[pos + 2] << 16) | ((u32)buf[pos + 3] << 24);
}

static void init_bus(struct pci_bus *bus, int domain, unsigned char num, struct pci_dev *self)
{
    memset(bus, 0, sizeof(*bus));
    bus->domain = domain;
    bus->number = num;
    bus->self = self;
    INIT_LIST_HEAD(&bus->devices);
    INIT_LIST_HEAD(&bus->children);
}

struct mock_m10_card {
    struct pci_dev root_port;
    struct pci_dev us_port;
    struct pci_bus sw_bus;
    struct pci_dev ds_port[4];
    struct pci_bus die_bus[4];
    struct pci_dev die[4];
    struct nv_rs_pci lease[4];
    struct nv_rs_gpu_owner owner[4];
    u32 bar0[4][16];
    u8 us_cfg_ext[4096];
    u8 ds_cfg_ext[4][4096];
};

static void setup_m10_card(struct mock_m10_card *c,
                           const char *us_bdf,
                           const char *const ds_bdfs[4],
                           const char *const die_bdfs[4],
                           u64 base_bar1_375t,
                           bool populate_acs,
                           bool populate_mcast)
{
    memset(c, 0, sizeof(*c));

    c->root_port.dev.init_name = "0000:40:02.0";
    c->root_port.pcie_type = PCI_EXP_TYPE_ROOT_PORT;
    c->root_port.cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;

    c->us_port.dev.init_name = us_bdf;
    c->us_port.vendor = 0x10b5;
    c->us_port.device = 0x8747;
    c->us_port.pcie_type = PCI_EXP_TYPE_UPSTREAM;
    c->us_port.upstream = &c->root_port;
    c->us_port.cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
    c->us_port.cfg_ext = c->us_cfg_ext;
    init_bus(&c->sw_bus, 0, 0x43, &c->us_port);
    c->us_port.subordinate = &c->sw_bus;

    if (populate_mcast) {
        /* Chain: 0x100 vendor-specific (0x000b) -> MCAST_OFF (0x0012) */
        put_u32_le(c->us_cfg_ext, 0x100, 0x000bU | (1U << 16) | ((u32)MCAST_OFF << 20));
        put_u32_le(c->us_cfg_ext, MCAST_OFF, PCI_EXT_CAP_ID_MCAST | (1U << 16));
        put_u16_le(c->us_cfg_ext, MCAST_OFF + NV_RS_MCAST_CTRL, 0x0007U);
        put_u32_le(c->us_cfg_ext, MCAST_OFF + NV_RS_MCAST_BASE_LO, 0x11110000U);
        put_u32_le(c->us_cfg_ext, MCAST_OFF + NV_RS_MCAST_BASE_HI, 0x00000022U);
        put_u32_le(c->us_cfg_ext, MCAST_OFF + NV_RS_MCAST_RCV_LO, 0x00000080U);
    }

    for (int i = 0; i < 4; i++) {
        u16 init_acs = (u16)(0x5000U | PCI_ACS_SV | PCI_ACS_TB | PCI_ACS_RR |
                             PCI_ACS_CR | PCI_ACS_UF | PCI_ACS_EC | (i << 8));
        u64 bar1_start = base_bar1_375t + (u64)i * (8ULL << 30);

        c->ds_port[i].dev.init_name = ds_bdfs[i];
        c->ds_port[i].vendor = 0x10b5;
        c->ds_port[i].device = 0x8747;
        c->ds_port[i].pcie_type = PCI_EXP_TYPE_DOWNSTREAM;
        c->ds_port[i].upstream = &c->us_port;
        c->ds_port[i].bus = &c->sw_bus;
        c->ds_port[i].cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
        c->ds_port[i].cfg_ext = c->ds_cfg_ext[i];
        list_add_tail(&c->ds_port[i].bus_list, &c->sw_bus.devices);

        if (populate_acs && populate_mcast) {
            put_u32_le(c->ds_cfg_ext[i], 0x100, 0x0001U | (1U << 16) | ((u32)ACS_OFF << 20));
            put_u32_le(c->ds_cfg_ext[i], ACS_OFF,
                       PCI_EXT_CAP_ID_ACS | (1U << 16) | ((u32)MCAST_OFF << 20));
            put_u16_le(c->ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL, init_acs);
            put_u32_le(c->ds_cfg_ext[i], MCAST_OFF, PCI_EXT_CAP_ID_MCAST | (1U << 16));
        } else if (populate_acs) {
            put_u32_le(c->ds_cfg_ext[i], 0x100, 0x0001U | (1U << 16) | ((u32)ACS_OFF << 20));
            put_u32_le(c->ds_cfg_ext[i], ACS_OFF, PCI_EXT_CAP_ID_ACS | (1U << 16));
            put_u16_le(c->ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL, init_acs);
        }
        if (populate_mcast) {
            put_u16_le(c->ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_CTRL, (u16)(0x0003U + i));
            put_u32_le(c->ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_RCV_LO, 0x00000040U);
            put_u32_le(c->ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_OVL_LO, 0xaaaa0000U);
            put_u32_le(c->ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_OVL_HI, 0x000000bbU);
        }

        init_bus(&c->die_bus[i], 0, (unsigned char)(0x44 + i), &c->ds_port[i]);
        c->ds_port[i].subordinate = &c->die_bus[i];

        c->die[i].dev.init_name = die_bdfs[i];
        c->die[i].vendor = 0x10de;
        c->die[i].device = 0x13bd;
        c->die[i].subsystem_vendor = 0x10de;
        c->die[i].subsystem_device = 0x1160;
        c->die[i].class = (PCI_BASE_CLASS_DISPLAY << 16);
        c->die[i].pcie_type = PCI_EXP_TYPE_ENDPOINT;
        c->die[i].upstream = &c->ds_port[i];
        c->die[i].bus = &c->die_bus[i];
        c->die[i].enable_cnt = 1;
        c->die[i].master = true;
        c->die[i].dev_refs = 1;
        c->die[i].irq = 100 + i;
        c->die[i].cfg_cmd = PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER;
        c->die[i].resource[0] = (struct resource){
            .start = 0x90000000ULL + (u64)i * 0x1000000ULL,
            .end   = 0x90ffffffULL + (u64)i * 0x1000000ULL,
            .flags = IORESOURCE_MEM,
        };
        c->die[i].resource[1] = (struct resource){
            .start = bar1_start,
            .end   = bar1_start + (8ULL << 30) - 1ULL,
            .flags = IORESOURCE_MEM,
        };
        list_add_tail(&c->die[i].bus_list, &c->die_bus[i].devices);

        c->bar0[i][0] = 0x117000a2U;
        c->lease[i].pdev = &c->die[i];
        c->lease[i].bar0 = c->bar0[i];
        c->lease[i].length = 4096;
        c->lease[i].probe_boot0 = 0x117000a2U;
        mutex_init(&c->lease[i].access);
        kref_init(&c->lease[i].refs);

        init_completion(&c->owner[i].runtime_ready);
        init_completion(&c->owner[i].runtime_stopped);
        c->owner[i].pci = &c->lease[i];
        c->owner[i].gpu = &c->owner[i];
        pci_set_drvdata(&c->die[i], &c->owner[i]);
        nv_rs_bound_register(&c->die[i], &c->lease[i], &c->owner[i]);
    }
}

static void teardown_m10_card(struct mock_m10_card *c)
{
    for (int i = 0; i < 4; i++)
        nv_rs_bound_unregister(&c->die[i]);
}

static void test_acs_selective_clear_refcount_rollback_and_vfio_guard(void)
{
    static const char *const ds_a[4] = {
        "0000:43:08.0", "0000:43:09.0", "0000:43:10.0", "0000:43:11.0"
    };
    static const char *const die_a[4] = {
        "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0"
    };
    struct mock_m10_card card;
    u16 orig_ctrl[4];

    nv_mock_lt_reset();
    nv_rs_m10_set_pex_p2p_enable(false);
    setup_m10_card(&card, "0000:42:00.0", ds_a, die_a, 0x3bff00000000ULL, true, true);
    for (int i = 0; i < 4; i++)
        orig_ctrl[i] = get_u16_le(card.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL);

    /* 1. Fail-closed default when m10_pex_p2p_enable == false */
    CHECK(!nv_rs_m10_get_pex_p2p_enable());
    CHECK(nv_rs_m10_pex_acs_acquire(&card.die[0]) == -EPERM);
    for (int i = 0; i < 4; i++)
        CHECK(card.ds_port[i].cfg_ext_writes == 0);

    nv_rs_m10_set_pex_p2p_enable(true);
    CHECK(nv_rs_m10_get_pex_p2p_enable());

    /* 2. Sticky RO bit on port 2 rolls back ports 0..1 cleanly with -EIO */
    card.ds_port[2].cfg_ext_ro_off = ACS_OFF + PCI_ACS_CTRL;
    CHECK(nv_rs_m10_pex_acs_acquire(&card.die[0]) == -EIO);
    for (int i = 0; i < 4; i++)
        CHECK(get_u16_le(card.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL) == orig_ctrl[i]);
    card.ds_port[2].cfg_ext_ro_off = 0;

    /* 3. Refcount 0 -> 1 -> 2 -> 1 -> 0 clears ONLY RR|CR (0x000c), preserving SV/TB/UF/EC/high bits */
    CHECK(nv_rs_m10_pex_acs_acquire(&card.die[0]) == 0);
    for (int i = 0; i < 4; i++) {
        u16 now = get_u16_le(card.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL);
        CHECK((now & (PCI_ACS_RR | PCI_ACS_CR)) == 0);
        CHECK(now == (u16)(orig_ctrl[i] & ~(u16)(PCI_ACS_RR | PCI_ACS_CR)));
        CHECK((now & (PCI_ACS_SV | PCI_ACS_TB | PCI_ACS_UF | PCI_ACS_EC)) ==
              (PCI_ACS_SV | PCI_ACS_TB | PCI_ACS_UF | PCI_ACS_EC));
    }

    /* Second session (1 -> 2): no additional config writes, preserves original snapshot */
    int writes_before = card.ds_port[0].cfg_ext_writes;
    CHECK(nv_rs_m10_pex_acs_acquire(&card.die[3]) == 0);
    CHECK(card.ds_port[0].cfg_ext_writes == writes_before);

    /* Release first session (2 -> 1): RR|CR stay cleared while second session holds lease */
    CHECK(nv_rs_m10_pex_acs_release(&card.die[0]) == 0);
    for (int i = 0; i < 4; i++)
        CHECK((get_u16_le(card.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL) &
               (PCI_ACS_RR | PCI_ACS_CR)) == 0);

    /* Release second session (1 -> 0): exact original ACS_CTRL restored on all 4 ports! */
    CHECK(nv_rs_m10_pex_acs_release(&card.die[3]) == 0);
    for (int i = 0; i < 4; i++)
        CHECK(get_u16_le(card.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL) == orig_ctrl[i]);
    CHECK(nv_rs_m10_pex_acs_release(&card.die[3]) == -ENOENT);

    /* 4. VFIO root-port topology rejected with -EXDEV */
    card.die[0].upstream = &card.root_port;
    CHECK(nv_rs_m10_pex_acs_acquire(&card.die[0]) == -EXDEV);
    card.die[0].upstream = &card.ds_port[0];

    teardown_m10_card(&card);
}

static void test_mcast_bounds_2card_isolation_and_p3_ac8_wedge_aer_coupling(void)
{
    static const char *const ds_a[4] = {
        "0000:43:08.0", "0000:43:09.0", "0000:43:10.0", "0000:43:11.0"
    };
    static const char *const die_a[4] = {
        "0000:44:00.0", "0000:45:00.0", "0000:46:00.0", "0000:47:00.0"
    };
    static const char *const ds_b[4] = {
        "0000:49:08.0", "0000:49:09.0", "0000:49:10.0", "0000:49:11.0"
    };
    static const char *const die_b[4] = {
        "0000:4a:00.0", "0000:4b:00.0", "0000:4c:00.0", "0000:4d:00.0"
    };
    struct mock_m10_card card_a, card_b;
    struct nv_rs_m10_mc_target targets_a[4];
    struct nv_rs_m10_mc_target targets_b[4];

    nv_mock_lt_reset();
    nv_rs_m10_set_pex_p2p_enable(true);
    setup_m10_card(&card_a, "0000:42:00.0", ds_a, die_a, 0x3bff00000000ULL, true, true);
    setup_m10_card(&card_b, "0000:48:00.0", ds_b, die_b, 0x3c1f00000000ULL, true, true);

    for (int i = 0; i < 4; i++) {
        targets_a[i] = (struct nv_rs_m10_mc_target){
            .die_pdev = &card_a.die[i],
            .bar1_offset = 0x30000ULL + (u64)i * 0x10000ULL,
        };
        targets_b[i] = (struct nv_rs_m10_mc_target){
            .die_pdev = &card_b.die[i],
            .bar1_offset = 0x100000ULL,
        };
        CHECK(!nv_rs_m10_peer_die_is_fenced(&card_a.die[i]));
        CHECK(!nv_rs_m10_peer_die_is_fenced(&card_b.die[i]));
    }

    /* 1. Bounds enforcement: reject >= 1 TiB (3.75 TiB unmapped BAR1), < 64 KiB, unaligned, out-of-BAR1, cross-switch */
    CHECK(nv_rs_m10_pex_mc_configure(0x3bff00000000ULL, 16, targets_a, 4) == -ERANGE);
    CHECK(nv_rs_m10_pex_mc_configure(1ULL << 40, 16, targets_a, 4) == -ERANGE);
    CHECK(nv_rs_m10_pex_mc_configure((1ULL << 40) - 0x8000ULL, 16, targets_a, 4) == -EINVAL);
    CHECK(nv_rs_m10_pex_mc_configure(0x80000000ULL, 15, targets_a, 4) == -EINVAL); /* < 64 KiB */
    CHECK(nv_rs_m10_pex_mc_configure(0x80008000ULL, 16, targets_a, 4) == -EINVAL); /* unaligned mc_base */

    targets_a[1].bar1_offset = 0x28000ULL; /* not 64 KiB aligned */
    CHECK(nv_rs_m10_pex_mc_configure(0x80000000ULL, 16, targets_a, 4) == -EINVAL);
    targets_a[1].bar1_offset = (8ULL << 30); /* >= 8 GiB BAR1 end */
    CHECK(nv_rs_m10_pex_mc_configure(0x80000000ULL, 16, targets_a, 4) == -ERANGE);
    targets_a[1].bar1_offset = 0x40000ULL;

    /* Cross-switch target (Card A + Card B mixed) -> -EXDEV */
    struct nv_rs_m10_mc_target mixed[2] = { targets_a[0], targets_b[0] };
    CHECK(nv_rs_m10_pex_mc_configure(0x80000000ULL, 16, mixed, 2) == -EXDEV);

    /* 2. Valid < 1 TiB 64 KiB-aligned multicast on Card A leaves Card B completely untouched */
    u64 mc_base_a = 0x000000f800000000ULL; /* 992 GiB < 1 TiB */
    CHECK(nv_rs_m10_pex_mc_configure(mc_base_a, 16, targets_a, 4) == 0);
    CHECK(nv_rs_m10_pex_mc_configure(mc_base_a, 16, targets_a, 4) == -EBUSY);
    CHECK(card_b.us_port.cfg_ext_writes == 0);
    for (int i = 0; i < 4; i++) {
        u64 exp_ovl = (u64)pci_resource_start(&card_a.die[i], 1) + targets_a[i].bar1_offset;
        CHECK(card_b.ds_port[i].cfg_ext_writes == 0);
        CHECK((get_u16_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_CTRL) &
               NV_RS_MCAST_CTRL_ENABLE) != 0);
        CHECK((get_u32_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_RCV_LO) & 1U) == 1U);
        CHECK(get_u32_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_OVL_LO) ==
              ((u32)(exp_ovl & ~0x3fULL) | 16U));
        CHECK(get_u32_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_OVL_HI) ==
              (u32)(exp_ovl >> 32));
    }

    /* Clean teardown restores original registers on upstream + all 4 downstream ports */
    CHECK(nv_rs_m10_pex_mc_teardown(&card_a.die[0]) == 0);
    CHECK(get_u16_le(card_a.us_cfg_ext, MCAST_OFF + NV_RS_MCAST_CTRL) == 0x0007U);
    CHECK(get_u32_le(card_a.us_cfg_ext, MCAST_OFF + NV_RS_MCAST_BASE_LO) == 0x11110000U);
    for (int i = 0; i < 4; i++) {
        CHECK(get_u16_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_CTRL) == (u16)(0x0003U + i));
        CHECK(get_u32_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_OVL_LO) == 0xaaaa0000U);
    }

    /* 3. `P3-AC8` Coupling: single-die wedge automatically detaches ONLY Die 0 while Dies 1..3 continue */
    CHECK(nv_rs_m10_pex_acs_acquire(&card_a.die[0]) == 0);
    CHECK(nv_rs_m10_pex_mc_configure(mc_base_a, 16, targets_a, 4) == 0);

    nv_rs_pci_fence_wedged_single(&card_a.die[0]);
    CHECK(nv_rs_m10_peer_die_is_fenced(&card_a.die[0]));
    CHECK(get_u32_le(card_a.ds_cfg_ext[0], MCAST_OFF + NV_RS_MCAST_RCV_LO) == 0);
    CHECK(get_u32_le(card_a.ds_cfg_ext[0], MCAST_OFF + NV_RS_MCAST_OVL_LO) == 0);
    CHECK(get_u32_le(card_a.ds_cfg_ext[0], MCAST_OFF + NV_RS_MCAST_OVL_HI) == 0);
    CHECK((get_u16_le(card_a.ds_cfg_ext[0], MCAST_OFF + NV_RS_MCAST_CTRL) &
           NV_RS_MCAST_CTRL_ENABLE) == 0);

    /* Healthy sibling dies 1..3 remain unfenced and still active in the multicast group! */
    for (int i = 1; i < 4; i++) {
        CHECK(!nv_rs_m10_peer_die_is_fenced(&card_a.die[i]));
        CHECK((get_u16_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_CTRL) &
               NV_RS_MCAST_CTRL_ENABLE) != 0);
        CHECK((get_u32_le(card_a.ds_cfg_ext[i], MCAST_OFF + NV_RS_MCAST_RCV_LO) & 1U) == 1U);
    }

    /* Wedging Dies 1 and 2 drops healthy receivers to 1 (< 2) -> group auto-tears down! */
    nv_rs_pci_fence_wedged_single(&card_a.die[1]);
    CHECK((get_u16_le(card_a.us_cfg_ext, MCAST_OFF + NV_RS_MCAST_CTRL) &
           NV_RS_MCAST_CTRL_ENABLE) != 0); /* 2 receivers (2 & 3) still alive */
    nv_rs_pci_fence_wedged_single(&card_a.die[2]);
    CHECK(get_u16_le(card_a.us_cfg_ext, MCAST_OFF + NV_RS_MCAST_CTRL) == 0x0007U);
    CHECK(get_u16_le(card_a.ds_cfg_ext[3], MCAST_OFF + NV_RS_MCAST_CTRL) == 0x0006U);
    CHECK(!nv_rs_m10_peer_die_is_fenced(&card_a.die[3]));

    /* Unregistering all 4 dies on Card A automatically restores its lingering ACS lease! */
    teardown_m10_card(&card_a);
    for (int i = 0; i < 4; i++)
        CHECK((get_u16_le(card_a.ds_cfg_ext[i], ACS_OFF + PCI_ACS_CTRL) &
               (PCI_ACS_RR | PCI_ACS_CR)) == (PCI_ACS_RR | PCI_ACS_CR));

    /* 4. Card-wide AER `perm_failure` on dead `0xffff` link tears down state with ZERO 0xffff config writes */
    CHECK(nv_rs_m10_pex_acs_acquire(&card_b.die[0]) == 0);
    CHECK(nv_rs_m10_pex_mc_configure(0x000000f900000000ULL, 16, targets_b, 4) == 0);

    card_b.us_port.cfg_dead = true;
    int b_us_writes = card_b.us_port.cfg_ext_writes;
    int b_ds_writes[4];
    for (int i = 0; i < 4; i++) {
        card_b.ds_port[i].cfg_dead = true;
        card_b.die[i].cfg_dead = true;
        b_ds_writes[i] = card_b.ds_port[i].cfg_ext_writes;
    }

    CHECK(nv_rs_err_handler.error_detected(&card_b.die[0], pci_channel_io_perm_failure) ==
          PCI_ERS_RESULT_DISCONNECT);
    CHECK(card_b.us_port.cfg_ext_writes == b_us_writes);
    for (int i = 0; i < 4; i++) {
        CHECK(card_b.ds_port[i].cfg_ext_writes == b_ds_writes[i]);
        CHECK(nv_rs_m10_peer_die_is_fenced(&card_b.die[i]));
    }

    teardown_m10_card(&card_b);
    nv_rs_m10_set_pex_p2p_enable(false);
}

int main(void)
{
    test_acs_selective_clear_refcount_rollback_and_vfio_guard();
    test_mcast_bounds_2card_isolation_and_p3_ac8_wedge_aer_coupling();
    printf("{\"p3_pex_lifecycle_checks\":%u,\"physical_device_access\":false}\n", total_checks);
    return 0;
}
