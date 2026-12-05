/* SPDX-License-Identifier: GPL-2.0 */
/* Offline Linux kernel mock environment for deterministic host testing of
 * kernel-open/nvidia/{pci_driver.c,pci_adapter.c,gpu_owner.c,hwmon_adapter.c}.
 * Performs zero physical hardware access. */
#ifndef NV_RS_AER_MOCK_H
#define NV_RS_AER_MOCK_H

#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int32_t s32;
typedef int64_t s64;
typedef uint64_t resource_size_t;
typedef uint64_t dma_addr_t;
typedef unsigned short umode_t;
typedef long ssize_t;

#define __iomem
#define __user
#define U32_MAX UINT32_MAX
#define U16_MAX UINT16_MAX
#define S64_MAX INT64_MAX
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define container_of(ptr, type, member) \
    ((type *)((char *)(ptr) - offsetof(type, member)))
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define WARN_ON_ONCE(x) (!!(x))
#define WARN(cond, fmt, ...) do { (void)(cond); (void)(fmt); } while (0)
#define might_sleep() do {} while (0)
#define GFP_KERNEL 0
#define PAGE_SIZE 4096UL
#define SZ_1M (1U << 20)
#define NSEC_PER_SEC 1000000000ULL
#define NSEC_PER_USEC 1000ULL
#define ARCH_KMALLOC_MINALIGN 64
#define THIS_MODULE NULL
#define UTS_RELEASE "6.8.0"
#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + (c))
#define LINUX_VERSION_CODE KERNEL_VERSION(6, 8, 0)
#define CONFIG_X86 1
#if defined(__x86_64__)
#define CONFIG_X86_64 1
#elif defined(__aarch64__)
#define CONFIG_ARM64 1
#endif
#define CONFIG_PM 1
#define X86_FEATURE_HYPERVISOR 1

extern bool nv_mock_hypervisor;
static inline bool boot_cpu_has(int feat)
{
    (void)feat;
    return nv_mock_hypervisor;
}

/* Basic kernel list for PCI bus device hierarchy walks */
struct list_head {
    struct list_head *next, *prev;
};
static inline void INIT_LIST_HEAD(struct list_head *list)
{
    list->next = list;
    list->prev = list;
}
static inline void list_add_tail(struct list_head *entry, struct list_head *head)
{
    entry->next = head;
    entry->prev = head->prev;
    head->prev->next = entry;
    head->prev = entry;
}
#define list_for_each_entry(pos, head, member) \
    for ((pos) = container_of((head)->next, __typeof__(*(pos)), member); \
         &(pos)->member != (head); \
         (pos) = container_of((pos)->member.next, __typeof__(*(pos)), member))

/* Bitops & bitfields */
static inline void clear_bit(int nr, unsigned long *addr)
{
    *addr &= ~(1UL << nr);
}
#if !defined(__APPLE__)
static inline int fls(int x)
{
    int r = 0;
    unsigned int u = (unsigned int)x;
    while (u) {
        u >>= 1;
        r++;
    }
    return r;
}
#endif
#define FIELD_GET(mask, val) (((val) & (mask)) >> __builtin_ctz(mask))

static inline void *memchr_inv(const void *s, int c, size_t n)
{
    const unsigned char *p = (const unsigned char *)s;
    for (size_t i = 0; i < n; i++) {
        if (p[i] != (unsigned char)c)
            return (void *)(p + i);
    }
    return NULL;
}

/* Deterministic lifetime & refcount tracking for offline verification */
struct task_struct;
struct nv_mock_watch_slot {
    const void *ptr;
    bool in_use;
    bool freed;
};
struct nv_mock_lifetime_state {
    int module_refs;
    bool module_dying;
    int kthread_create_fail_err;
    int kthreads_created;
    int kthread_wakes;
    int kthread_stops;
    int caller_task_refs;
    int live_tasks;
    int tasks_freed;
    int kzalloc_live;
    int pci_freed_count;
    int owner_freed_count;
    void (*on_wake)(struct task_struct *t);
    struct nv_mock_watch_slot pci_watch[16];
    struct nv_mock_watch_slot owner_watch[16];
};
static struct nv_mock_lifetime_state nv_mock_lt __attribute__((unused));

static inline void nv_mock_lt_reset(void)
{
    void (*saved_on_wake)(struct task_struct *) = nv_mock_lt.on_wake;
    memset(&nv_mock_lt, 0, sizeof(nv_mock_lt));
    nv_mock_lt.on_wake = saved_on_wake;
}
static inline int nv_mock_watch_pci(const void *p)
{
    for (int i = 0; i < 16; i++) {
        if (!nv_mock_lt.pci_watch[i].in_use) {
            nv_mock_lt.pci_watch[i].ptr = p;
            nv_mock_lt.pci_watch[i].in_use = true;
            nv_mock_lt.pci_watch[i].freed = false;
            return i;
        }
    }
    assert(0 && "pci_watch full");
    return -1;
}
static inline int nv_mock_watch_owner(const void *p)
{
    for (int i = 0; i < 16; i++) {
        if (!nv_mock_lt.owner_watch[i].in_use) {
            nv_mock_lt.owner_watch[i].ptr = p;
            nv_mock_lt.owner_watch[i].in_use = true;
            nv_mock_lt.owner_watch[i].freed = false;
            return i;
        }
    }
    assert(0 && "owner_watch full");
    return -1;
}

/* MMIO & memory */
static inline u32 readl(const volatile void __iomem *a) { return *(const volatile u32 *)a; }
static inline void writel(u32 v, volatile void __iomem *a) { *(volatile u32 *)a = v; }
static inline u32 ioread32(const volatile void __iomem *a) { return *(const volatile u32 *)a; }
static inline void memset_io(void __iomem *a, int v, size_t n) { memset(a, v, n); }
static inline void memcpy_fromio(void *d, const void __iomem *s, size_t n) { memcpy(d, s, n); }
static inline void mb(void) {}
static inline void *kzalloc(size_t n, int f)
{
    (void)f;
    void *p = calloc(1, n);
    if (p) {
        nv_mock_lt.kzalloc_live++;
        for (int i = 0; i < 16; i++) {
            if (nv_mock_lt.pci_watch[i].in_use && nv_mock_lt.pci_watch[i].freed &&
                nv_mock_lt.pci_watch[i].ptr == p)
                nv_mock_lt.pci_watch[i].ptr = NULL;
            if (nv_mock_lt.owner_watch[i].in_use && nv_mock_lt.owner_watch[i].freed &&
                nv_mock_lt.owner_watch[i].ptr == p)
                nv_mock_lt.owner_watch[i].ptr = NULL;
        }
    }
    return p;
}
static inline void kfree(const void *p)
{
    if (!p)
        return;
    for (int i = 0; i < 16; i++) {
        if (nv_mock_lt.pci_watch[i].in_use && nv_mock_lt.pci_watch[i].ptr == p) {
            assert(!nv_mock_lt.pci_watch[i].freed);
            nv_mock_lt.pci_watch[i].freed = true;
            nv_mock_lt.pci_freed_count++;
        }
        if (nv_mock_lt.owner_watch[i].in_use && nv_mock_lt.owner_watch[i].ptr == p) {
            assert(!nv_mock_lt.owner_watch[i].freed);
            nv_mock_lt.owner_watch[i].freed = true;
            nv_mock_lt.owner_freed_count++;
        }
    }
    nv_mock_lt.kzalloc_live--;
    free((void *)p);
}
static inline char *kasprintf(int gfp, const char *fmt, ...)
{
    (void)gfp;
    (void)fmt;
    char *s = (char *)malloc(16);
    if (s) {
        memcpy(s, "mock", 5);
        nv_mock_lt.kzalloc_live++;
    }
    return s;
}

/* Atomics, locks, kref */
typedef struct { int v; } atomic_t;
#define ATOMIC_INIT(i) { (i) }
static inline int atomic_read(const atomic_t *a) { return a->v; }
static inline void atomic_set(atomic_t *a, int v) { a->v = v; }
static inline void atomic_inc(atomic_t *a) { a->v++; }
static inline void atomic_dec(atomic_t *a) { a->v--; }
static inline bool atomic_dec_and_test(atomic_t *a) { return --a->v == 0; }

struct mutex { int held; int lock_id; };
#define DEFINE_MUTEX(m) struct mutex m = {0, 0}
extern void nv_mock_on_mutex_lock(struct mutex *m);
extern void nv_mock_on_mutex_unlock(struct mutex *m);
static inline void mutex_init(struct mutex *m) { m->held = 0; m->lock_id = 0; }
static inline void mutex_lock(struct mutex *m) { assert(!m->held); nv_mock_on_mutex_lock(m); m->held = 1; }
static inline int mutex_lock_interruptible(struct mutex *m) { mutex_lock(m); return 0; }
static inline int mutex_trylock(struct mutex *m)
{
    if (m->held)
        return 0;
    nv_mock_on_mutex_lock(m);
    m->held = 1;
    return 1;
}
static inline void mutex_unlock(struct mutex *m) { assert(m->held); m->held = 0; nv_mock_on_mutex_unlock(m); }

typedef struct { int held; } spinlock_t;
typedef struct { int held; } raw_spinlock_t;
#define DEFINE_SPINLOCK(l) spinlock_t l = {0}
#define spin_lock_irqsave(l, f) do { assert(!(l)->held); (l)->held = 1; (f) = 1; } while (0)
#define spin_unlock_irqrestore(l, f) do { assert((l)->held && (f) == 1); (l)->held = 0; } while (0)
#define raw_spin_lock_init(l) ((l)->held = 0)
#define raw_spin_lock_irqsave(l, f) do { assert(!(l)->held); (l)->held = 1; (f) = 1; } while (0)
#define raw_spin_unlock_irqrestore(l, f) do { assert((l)->held && (f) == 1); (l)->held = 0; } while (0)

struct kref { unsigned int c; };
static inline void kref_init(struct kref *k) { k->c = 1; }
static inline bool kref_get_unless_zero(struct kref *k)
{
    if (!k->c)
        return false;
    k->c++;
    return true;
}
static inline void kref_put(struct kref *k, void (*rel)(struct kref *))
{
    assert(k->c > 0);
    if (!--k->c)
        rel(k);
}

/* Module & logging */
#define module_param(n, t, p)
#define module_param_named(n, v, t, p)
#define MODULE_PARM_DESC(n, d)
static inline bool try_module_get(void *m)
{
    (void)m;
    if (nv_mock_lt.module_dying)
        return false;
    nv_mock_lt.module_refs++;
    return true;
}
static inline void module_put(void *m)
{
    (void)m;
    assert(nv_mock_lt.module_refs > 0);
    nv_mock_lt.module_refs--;
}
static inline void nv_mock_pr_log(const char *fmt, ...) { (void)fmt; }
#define pr_info(fmt, ...) nv_mock_pr_log((fmt), ##__VA_ARGS__)
#define pr_err(fmt, ...) nv_mock_pr_log((fmt), ##__VA_ARGS__)
#define pr_warn_ratelimited(fmt, ...) nv_mock_pr_log((fmt), ##__VA_ARGS__)

/* Sysfs & device */
struct attribute { const char *name; umode_t mode; };
struct attribute_group { struct attribute **attrs; };
struct device;
struct device_attribute {
    struct attribute attr;
    ssize_t (*show)(struct device *, struct device_attribute *, char *);
};
#define DEVICE_ATTR_RO(_name) \
    struct device_attribute dev_attr_##_name = { \
        .attr = { .name = #_name, .mode = 0444 }, \
        .show = _name##_show, \
    }
#define ATTRIBUTE_GROUPS(_name) \
    static const struct attribute_group _name##_group = { .attrs = _name##_attrs }; \
    static const struct attribute_group *_name##_groups[] = { &_name##_group, NULL }
static inline int sysfs_emit(char *buf, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    int r = vsnprintf(buf, 4096, fmt, ap);
    va_end(ap);
    return r;
}
struct device {
    const char *init_name;
    void *drvdata;
    u64 dma_mask_val;
    u64 coherent_dma_mask;
};
static inline const char *dev_name(const struct device *d)
{
    return d && d->init_name ? d->init_name : "0000:00:00.0";
}
static inline void *dev_get_drvdata(const struct device *d) { return d->drvdata; }
static inline void dev_set_drvdata(struct device *d, void *p) { d->drvdata = p; }
static inline int devm_device_add_group(struct device *d, const struct attribute_group *g)
{
    (void)d;
    (void)g;
    return 0;
}
static inline void nv_mock_dev_log(const struct device *d, const char *fmt, ...)
{
    (void)d;
    (void)fmt;
}
#define dev_info(d, fmt, ...) nv_mock_dev_log((d), (fmt), ##__VA_ARGS__)
#define dev_warn(d, fmt, ...) nv_mock_dev_log((d), (fmt), ##__VA_ARGS__)
#define dev_err(d, fmt, ...) nv_mock_dev_log((d), (fmt), ##__VA_ARGS__)

/* PM & DMA */
struct dev_pm_ops {
    int (*suspend)(struct device *);
    int (*resume)(struct device *);
    int (*freeze)(struct device *);
    int (*thaw)(struct device *);
    int (*poweroff)(struct device *);
    int (*restore)(struct device *);
    int (*runtime_suspend)(struct device *);
    int (*runtime_resume)(struct device *);
};
static inline bool pm_runtime_enabled(struct device *d) { (void)d; return false; }
static inline int pm_runtime_resume_and_get(struct device *d) { (void)d; return 0; }
static inline void pm_runtime_get_noresume(struct device *d) { (void)d; }
static inline void pm_runtime_put_noidle(struct device *d) { (void)d; }
#define DMA_BIT_MASK(n) (((n) == 64) ? ~0ULL : ((1ULL << (n)) - 1))
static inline int dma_set_mask_and_coherent(struct device *d, u64 m)
{
    d->dma_mask_val = d->coherent_dma_mask = m;
    return 0;
}
static inline int dma_set_mask(struct device *d, u64 m)
{
    d->dma_mask_val = m;
    return 0;
}

/* PCI & AER */
#define PCI_ANY_ID (~0U)
#define PCI_BASE_CLASS_DISPLAY 3
#define PCIBIOS_SUCCESSFUL 0
#define PCI_COMMAND 0x04
#define PCI_COMMAND_IO 0x01
#define PCI_COMMAND_MEMORY 0x02
#define PCI_COMMAND_MASTER 0x04
#define PCI_BASE_ADDRESS_SPACE 0x01U
#define PCI_BASE_ADDRESS_MEM_MASK (~0x0fU)
#define PCI_BASE_ADDRESS_MEM_TYPE_MASK 0x06U
#define PCI_BASE_ADDRESS_MEM_TYPE_64 0x04U
#define PCI_BASE_ADDRESS_1 0x14
#define PCI_BASE_ADDRESS_2 0x18
#define PCI_BASE_ADDRESS_5 0x24
#define PCI_EXP_LNKCAP 0x0c
#define PCI_EXP_LNKCAP_SLS 0x000f
#define PCI_EXP_LNKCAP_MLW 0x03f0
#define PCI_EXP_LNKSTA 0x12
#define PCI_EXP_LNKSTA_CLS 0x000f
#define PCI_EXP_LNKSTA_NLW 0x03f0
#define PCI_EXP_DEVCAP 0x04
#define PCI_EXP_DEVCAP_FLR (1 << 28)
#define PCI_EXP_DEVSTA 10
#define PCI_EXP_DEVSTA_TRPND 0x0020
#define PCI_EXP_TYPE_ENDPOINT 0x0
#define PCI_EXP_TYPE_ROOT_PORT 0x4
#define PCI_EXP_TYPE_UPSTREAM 0x5
#define PCI_EXP_TYPE_DOWNSTREAM 0x6
#define PCI_EXT_CAP_ID(header) ((header) & 0x0000ffffU)
#define PCI_EXT_CAP_VER(header) (((header) >> 16) & 0xfU)
#define PCI_EXT_CAP_NEXT(header) (((header) >> 20) & 0xffcU)
#define PCI_EXT_CAP_ID_ACS 0x000d
#define PCI_EXT_CAP_ID_MCAST 0x0012
#define PCI_ACS_CAP 0x04
#define PCI_ACS_CTRL 0x06
#define PCI_ACS_SV 0x0001
#define PCI_ACS_TB 0x0002
#define PCI_ACS_RR 0x0004
#define PCI_ACS_CR 0x0008
#define PCI_ACS_UF 0x0010
#define PCI_ACS_EC 0x0020
#define PCI_ACS_DT 0x0040
#define IORESOURCE_IO 0x100
#define IORESOURCE_MEM 0x200
#define IORESOURCE_UNSET 0x20000000
#define PCI_D0 0
#define PCI_D3hot 3
#define PCI_SLOT(df) (((df) >> 3) & 0x1f)
#define PCI_FUNC(df) ((df) & 0x07)
#define PCI_DEVFN(s, f) (((s) << 3) | (f))

typedef enum {
    pci_channel_io_normal = 1,
    pci_channel_io_frozen = 2,
    pci_channel_io_perm_failure = 3,
} pci_channel_state_t;

typedef enum {
    PCI_ERS_RESULT_NONE = 1,
    PCI_ERS_RESULT_CAN_RECOVER = 2,
    PCI_ERS_RESULT_NEED_RESET = 3,
    PCI_ERS_RESULT_DISCONNECT = 4,
    PCI_ERS_RESULT_RECOVERED = 5,
} pci_ers_result_t;

struct resource {
    resource_size_t start, end;
    unsigned long flags;
    struct resource *parent, *child;
};
struct pci_dev;
struct pci_bus {
    unsigned char number;
    int domain;
    struct pci_dev *self;
    struct list_head devices;
    struct list_head children;
    int bus_resets;
    int reset_fail_rc;
};
struct pci_host_bridge { bool preserve_config; };
struct pci_driver;
struct pci_error_handlers {
    pci_ers_result_t (*error_detected)(struct pci_dev *dev, pci_channel_state_t error);
    pci_ers_result_t (*mmio_enabled)(struct pci_dev *dev);
    pci_ers_result_t (*slot_reset)(struct pci_dev *dev);
    void (*resume)(struct pci_dev *dev);
};

struct pci_dev {
    struct device dev;
    struct list_head bus_list;
    struct pci_bus *bus;
    struct pci_bus *subordinate;
    struct pci_driver *driver;
    struct pci_dev *upstream;
    int pcie_type;
    u16 vendor, device, subsystem_vendor, subsystem_device;
    u8 revision;
    u32 class;
    unsigned int devfn;
    int current_state;
    bool is_virtfn;
    bool disconnected;
    bool master;
    bool msix_enabled;
    bool msi_enabled;
    int irq;
    int irq_vectors[4];
    int irq_vector_count;
    int enable_cnt;
    int enable_fail_rc;
    int saved_cnt;
    int restored_cnt;
    int dev_refs;
    struct resource resource[6];
    u16 cfg_cmd;
    u16 cfg_devsta;
    bool trpnd_clear_on_wait;
    int trpnd_wait_calls;
    u32 cfg_bar1_lo;
    u32 cfg_bar1_hi;
    u32 cfg_bar5;
    int bar5_releases;
    void *bar0_backing;
    int region0_held;
    /* 4 KiB config-space image for PCIe extended capabilities (>= 0x100) */
    u8 *cfg_ext;
    bool cfg_dead;          /* link down / D3cold: config reads return all-ones */
    int cfg_ext_writes;     /* every attempted extended-config write (even on dead links) */
    u16 cfg_ext_ro_off;     /* non-zero: word at this offset ignores writes (sticky bits) */
};

struct pci_device_id { u32 vendor, device, subvendor, subdevice, class, class_mask; };
struct pci_driver {
    const char *name;
    const struct pci_device_id *id_table;
    int (*probe)(struct pci_dev *, const struct pci_device_id *);
    void (*remove)(struct pci_dev *);
    const struct pci_error_handlers *err_handler;
    struct { const struct dev_pm_ops *pm; } driver;
};

extern int nv_mock_sync_irq_calls;
extern int nv_mock_last_sync_irq;

#define to_pci_dev(d) container_of(d, struct pci_dev, dev)
static inline const char *pci_name(const struct pci_dev *p) { return dev_name(&p->dev); }
static inline int pci_domain_nr(struct pci_bus *b) { return b ? b->domain : 0; }
static inline void *pci_get_drvdata(struct pci_dev *p) { return dev_get_drvdata(&p->dev); }
static inline void pci_set_drvdata(struct pci_dev *p, void *d) { dev_set_drvdata(&p->dev, d); }
static inline unsigned long pci_resource_flags(struct pci_dev *p, int b) { return p->resource[b].flags; }
static inline resource_size_t pci_resource_start(struct pci_dev *p, int b) { return p->resource[b].start; }
static inline resource_size_t pci_resource_len(struct pci_dev *p, int b)
{
    return p->resource[b].flags && p->resource[b].end >= p->resource[b].start
               ? (p->resource[b].end - p->resource[b].start + 1)
               : 0;
}
static inline bool pci_dev_is_disconnected(struct pci_dev *p) { return p && p->disconnected; }
static inline bool pci_channel_offline(struct pci_dev *p) { (void)p; return false; }
static inline bool pci_is_pcie(struct pci_dev *p) { return p != NULL; }
static inline int pci_pcie_type(const struct pci_dev *p)
{
    return p ? p->pcie_type : PCI_EXP_TYPE_ENDPOINT;
}
static inline struct pci_dev *pci_upstream_bridge(struct pci_dev *p)
{
    return p ? p->upstream : NULL;
}
static inline int pcie_capability_read_dword(struct pci_dev *p, int pos, u32 *v)
{
    (void)p;
    (void)pos;
    *v = 0;
    return 0;
}
static inline int pcie_capability_read_word(struct pci_dev *p, int pos, u16 *v)
{
    if (p && pos == PCI_EXP_DEVSTA) {
        *v = p->cfg_devsta;
        return 0;
    }
    *v = 0;
    return 0;
}
extern void nv_mock_on_trpnd_wait(struct pci_dev *p);
static inline bool pci_wait_for_pending_transaction(struct pci_dev *p)
{
    if (!p)
        return true;
    nv_mock_on_trpnd_wait(p);
    p->trpnd_wait_calls++;
    if (p->trpnd_clear_on_wait)
        p->cfg_devsta &= (u16)~PCI_EXP_DEVSTA_TRPND;
    return !(p->cfg_devsta & PCI_EXP_DEVSTA_TRPND);
}
static inline int pci_reset_bus(struct pci_dev *p)
{
    if (!p || !p->bus || !p->bus->self)
        return -ENOTTY;
    if (p->bus->reset_fail_rc)
        return p->bus->reset_fail_rc;
    p->bus->bus_resets++;
    return 0;
}
static inline unsigned long pci_rebar_get_possible_sizes(struct pci_dev *p, int b)
{
    (void)p;
    (void)b;
    return 0;
}
static inline int pci_rebar_bytes_to_size(u64 bytes) { (void)bytes; return 0; }
static inline struct pci_host_bridge *pci_find_host_bridge(struct pci_bus *b)
{
    (void)b;
    return NULL;
}
static inline int pci_read_config_word(struct pci_dev *p, int pos, u16 *v)
{
    if (p->cfg_dead) {
        *v = 0xffff;
        return PCIBIOS_SUCCESSFUL;
    }
    if (pos >= 0x100 && pos <= 0xffe && p->cfg_ext) {
        *v = (u16)(p->cfg_ext[pos] | ((u16)p->cfg_ext[pos + 1] << 8));
        return PCIBIOS_SUCCESSFUL;
    }
    *v = (pos == PCI_COMMAND) ? p->cfg_cmd : 0;
    return PCIBIOS_SUCCESSFUL;
}
static inline int pci_write_config_word(struct pci_dev *p, int pos, u16 v)
{
    if (pos >= 0x100 && pos <= 0xffe) {
        p->cfg_ext_writes++;
        if (!p->cfg_dead && p->cfg_ext && pos != p->cfg_ext_ro_off) {
            p->cfg_ext[pos] = (u8)(v & 0xff);
            p->cfg_ext[pos + 1] = (u8)(v >> 8);
        }
        return PCIBIOS_SUCCESSFUL;
    }
    if (pos == PCI_COMMAND && !p->cfg_dead)
        p->cfg_cmd = v;
    return PCIBIOS_SUCCESSFUL;
}
static inline int pci_read_config_dword(struct pci_dev *p, int pos, u32 *v)
{
    if (p->cfg_dead) {
        *v = 0xffffffffu;
        return PCIBIOS_SUCCESSFUL;
    }
    if (pos >= 0x100 && pos <= 0xffc && p->cfg_ext) {
        *v = (u32)p->cfg_ext[pos] | ((u32)p->cfg_ext[pos + 1] << 8) |
             ((u32)p->cfg_ext[pos + 2] << 16) | ((u32)p->cfg_ext[pos + 3] << 24);
        return PCIBIOS_SUCCESSFUL;
    }
    if (pos == PCI_BASE_ADDRESS_1)
        *v = p->cfg_bar1_lo;
    else if (pos == PCI_BASE_ADDRESS_2)
        *v = p->cfg_bar1_hi;
    else if (pos == PCI_BASE_ADDRESS_5)
        *v = p->cfg_bar5;
    else
        *v = 0;
    return PCIBIOS_SUCCESSFUL;
}
static inline int pci_write_config_dword(struct pci_dev *p, int pos, u32 v)
{
    if (pos >= 0x100 && pos <= 0xffc) {
        p->cfg_ext_writes++;
        if (!p->cfg_dead && p->cfg_ext && pos != p->cfg_ext_ro_off) {
            p->cfg_ext[pos] = (u8)(v & 0xffU);
            p->cfg_ext[pos + 1] = (u8)((v >> 8) & 0xffU);
            p->cfg_ext[pos + 2] = (u8)((v >> 16) & 0xffU);
            p->cfg_ext[pos + 3] = (u8)((v >> 24) & 0xffU);
        }
        return PCIBIOS_SUCCESSFUL;
    }
    if (pos == PCI_BASE_ADDRESS_5 && !p->cfg_dead)
        p->cfg_bar5 = v;
    return PCIBIOS_SUCCESSFUL;
}
static inline u16 pci_find_ext_capability(struct pci_dev *p, int cap)
{
    u16 pos = 0x100;
    int hops = 0;

    if (!p || p->cfg_dead || !p->cfg_ext)
        return 0;
    while (pos >= 0x100 && pos <= 0xffc && hops++ < 48) {
        u32 hdr = 0;
        if (pci_read_config_dword(p, pos, &hdr) != PCIBIOS_SUCCESSFUL ||
            hdr == 0 || hdr == 0xffffffffU)
            return 0;
        if ((int)PCI_EXT_CAP_ID(hdr) == cap)
            return pos;
        pos = (u16)PCI_EXT_CAP_NEXT(hdr);
    }
    return 0;
}
static inline void pci_release_resource(struct pci_dev *p, int b)
{
    if (b == 5) {
        p->bar5_releases++;
        p->resource[5].parent = NULL;
        p->resource[5].flags |= IORESOURCE_UNSET;
    }
}
static inline int pci_resize_resource(struct pci_dev *p, int b, int s)
{
    (void)p;
    (void)b;
    (void)s;
    return 0;
}
static inline void pci_assign_unassigned_bus_resources(struct pci_bus *b) { (void)b; }
static inline bool pci_is_enabled(struct pci_dev *p) { return p && p->enable_cnt > 0; }
static inline int pci_enable_device_mem(struct pci_dev *p)
{
    if (p->enable_fail_rc)
        return p->enable_fail_rc;
    p->enable_cnt++;
    return 0;
}
static inline void pci_disable_device(struct pci_dev *p)
{
    assert(p->enable_cnt > 0);
    p->enable_cnt--;
}
static inline int pci_request_region(struct pci_dev *p, int b, const char *n)
{
    (void)n;
    if (p && b == 0) {
        assert(!p->region0_held);
        p->region0_held = 1;
    }
    return 0;
}
static inline void pci_release_region(struct pci_dev *p, int b)
{
    if (p && b == 0 && p->region0_held)
        p->region0_held = 0;
}
static inline void __iomem *pci_iomap(struct pci_dev *p, int b, unsigned long l)
{
    (void)l;
    if (p && b == 0)
        return p->bar0_backing;
    return NULL;
}
static inline void __iomem *pci_iomap_range(struct pci_dev *p, int b, unsigned long o, unsigned long l)
{
    (void)p;
    (void)b;
    (void)o;
    (void)l;
    return NULL;
}
static inline void pci_iounmap(struct pci_dev *p, void __iomem *m) { (void)p; (void)m; }
static inline struct pci_dev *pci_dev_get(struct pci_dev *p)
{
    if (p)
        p->dev_refs++;
    return p;
}
static inline void pci_dev_put(struct pci_dev *p)
{
    if (p) {
        assert(p->dev_refs > 0);
        p->dev_refs--;
    }
}
static inline void pci_set_master(struct pci_dev *p) { p->master = true; p->cfg_cmd |= PCI_COMMAND_MASTER; }
static inline void pci_clear_master(struct pci_dev *p) { p->master = false; p->cfg_cmd &= (u16)~PCI_COMMAND_MASTER; }
static inline int pci_save_state(struct pci_dev *p) { p->saved_cnt++; return 0; }
static inline void pci_restore_state(struct pci_dev *p) { p->restored_cnt++; }
static inline void pci_set_power_state(struct pci_dev *p, int s) { p->current_state = s; }
static inline struct pci_dev *pci_get_domain_bus_and_slot(int d, unsigned int b, unsigned int df)
{
    (void)d;
    (void)b;
    (void)df;
    return NULL;
}
static inline int pci_irq_vector(struct pci_dev *p, unsigned int nr)
{
    if (!p)
        return -EINVAL;
    if (p->msix_enabled) {
        if ((int)nr < p->irq_vector_count)
            return p->irq_vectors[nr];
        return -EINVAL;
    }
    if (nr == 0)
        return p->irq;
    return -EINVAL;
}
static inline int pci_register_driver(struct pci_driver *d) { (void)d; return 0; }
static inline void pci_unregister_driver(struct pci_driver *d) { (void)d; }

/* Interrupts */
static inline bool in_interrupt(void) { return false; }
static inline bool irqs_disabled(void) { return false; }
static inline bool in_atomic(void) { return false; }
extern void nv_mock_on_sync_irq(unsigned int irq);
static inline void synchronize_irq(unsigned int irq)
{
    nv_mock_on_sync_irq(irq);
    nv_mock_sync_irq_calls++;
    nv_mock_last_sync_irq = (int)irq;
}

/* hwmon */
enum hwmon_sensor_types { hwmon_temp, hwmon_power, hwmon_in };
enum { hwmon_temp_input, hwmon_temp_max, hwmon_temp_crit };
enum { hwmon_power_average, hwmon_power_cap };
enum { hwmon_in_input };
#define HWMON_T_INPUT 1
#define HWMON_T_MAX 2
#define HWMON_T_CRIT 4
#define HWMON_P_AVERAGE 1
#define HWMON_P_CAP 2
#define HWMON_I_INPUT 1
struct hwmon_channel_info { enum hwmon_sensor_types type; const u32 *config; };
#define HWMON_CHANNEL_INFO(t, c) \
    (&(const struct hwmon_channel_info){ .type = hwmon_##t, .config = (const u32[]){ (c), 0 } })
struct hwmon_ops {
    umode_t (*is_visible)(const void *, enum hwmon_sensor_types, u32, int);
    int (*read)(struct device *, enum hwmon_sensor_types, u32, int, long *);
};
struct hwmon_chip_info {
    const struct hwmon_ops *ops;
    const struct hwmon_channel_info * const *info;
};
static inline struct device *hwmon_device_register_with_info(
    struct device *dev, const char *name, void *drvdata,
    const struct hwmon_chip_info *ci, const struct attribute_group **g)
{
    struct device *h = (struct device *)calloc(1, sizeof(*h));
    (void)dev;
    (void)name;
    (void)ci;
    (void)g;
    h->drvdata = drvdata;
    return h;
}
static inline void hwmon_device_unregister(struct device *h) { free(h); }

/* Workqueue, completions, kthread, wait, misc, firmware, crypto, time */
struct work_struct { int x; };
struct delayed_work { struct work_struct work; };
struct workqueue_struct { int x; };
#define WQ_MEM_RECLAIM 1
#define INIT_DELAYED_WORK(w, fn) do { (void)(w); (void)(fn); } while (0)
#define to_delayed_work(w) container_of(w, struct delayed_work, work)
static inline struct workqueue_struct *alloc_ordered_workqueue(const char *n, unsigned int f)
{
    static struct workqueue_struct mock_wq = { 1 };
    (void)n;
    (void)f;
    return &mock_wq;
}
static inline void destroy_workqueue(struct workqueue_struct *q) { (void)q; }
static inline bool queue_delayed_work(struct workqueue_struct *q, struct delayed_work *w, unsigned long d)
{
    (void)q;
    (void)w;
    (void)d;
    return true;
}
static inline unsigned long msecs_to_jiffies(unsigned int m) { return m; }

struct task_struct {
    int (*fn)(void *);
    void *data;
    int refs;
    bool woken;
    bool exited;
    bool stopped_joined;
    int exit_code;
};

static inline void nv_mock_task_finish(struct task_struct *t)
{
    assert(t && !t->exited && t->refs > 0);
    t->exit_code = t->fn(t->data);
    t->exited = true;
    /* Mirrors do_exit(): drops the kthread's own execution ref. Without a prior
     * get_task_struct(t), t->refs hits 0 here and frees t before kthread_stop! */
    if (--t->refs == 0) {
        nv_mock_lt.live_tasks--;
        nv_mock_lt.tasks_freed++;
        free(t);
    }
}

struct completion {
    int done;
    struct task_struct *parked_task;
};
static inline void init_completion(struct completion *c)
{
    c->done = 0;
    c->parked_task = NULL;
}
static inline void reinit_completion(struct completion *c) { c->done = 0; }
static inline void complete(struct completion *c) { c->done = 1; }
static inline void wait_for_completion(struct completion *c)
{
    if (!c->done && c->parked_task) {
        struct task_struct *t = c->parked_task;
        c->parked_task = NULL;
        nv_mock_task_finish(t);
    }
}
static inline unsigned long wait_for_completion_timeout(struct completion *c, unsigned long t)
{
    wait_for_completion(c);
    return t;
}

static inline struct task_struct *nv_mock_kthread_create(int (*fn)(void *), void *data)
{
    struct task_struct *t;
    if (nv_mock_lt.kthread_create_fail_err)
        return (struct task_struct *)ERR_PTR(nv_mock_lt.kthread_create_fail_err);
    t = (struct task_struct *)calloc(1, sizeof(*t));
    assert(t != NULL);
    t->fn = fn;
    t->data = data;
    t->refs = 1;
    nv_mock_lt.kthreads_created++;
    nv_mock_lt.live_tasks++;
    return t;
}
#define kthread_create(fn, data, fmt, ...) nv_mock_kthread_create((fn), (data))

static inline struct task_struct *get_task_struct(struct task_struct *t)
{
    assert(t && !IS_ERR(t) && t->refs > 0);
    t->refs++;
    nv_mock_lt.caller_task_refs++;
    return t;
}
static inline void put_task_struct(struct task_struct *t)
{
    assert(t && !IS_ERR(t) && t->refs > 0 && nv_mock_lt.caller_task_refs > 0);
    nv_mock_lt.caller_task_refs--;
    if (--t->refs == 0) {
        assert(t->exited);
        nv_mock_lt.live_tasks--;
        nv_mock_lt.tasks_freed++;
        free(t);
    }
}
static inline int wake_up_process(struct task_struct *t)
{
    assert(t && !IS_ERR(t) && !t->woken && t->refs > 0);
    t->woken = true;
    nv_mock_lt.kthread_wakes++;
    if (nv_mock_lt.on_wake)
        nv_mock_lt.on_wake(t);
    return 1;
}
static inline int kthread_stop(struct task_struct *t)
{
    assert(t && !IS_ERR(t) && t->woken && !t->stopped_joined && t->refs > 0);
    if (!t->exited)
        nv_mock_task_finish(t);
    assert(t->exited);
    t->stopped_joined = true;
    nv_mock_lt.kthread_stops++;
    return t->exit_code;
}
#define kthread_run(fn, data, fmt, ...) ({ \
    struct task_struct *__k = kthread_create((fn), (data), (fmt), ##__VA_ARGS__); \
    if (!IS_ERR(__k)) wake_up_process(__k); \
    __k; \
})

typedef struct { int x; } wait_queue_head_t;
#define DECLARE_WAIT_QUEUE_HEAD(n) wait_queue_head_t n = {0}
static inline void init_waitqueue_head(wait_queue_head_t *q) { (void)q; }
static inline void wake_up(wait_queue_head_t *q) { (void)q; }
static inline void wake_up_all(wait_queue_head_t *q) { (void)q; }
#define wait_event(q, c) do { (void)(q); (void)(c); } while (0)
#define wait_event_timeout(q, c, t) ((void)(q), (void)(c), (t))

struct inode;
struct vm_area_struct;
struct cred;
typedef unsigned int __poll_t;
typedef struct poll_table_struct { int dummy; } poll_table;
struct file_operations;
struct file {
    void *private_data;
    const struct file_operations *f_op;
    struct inode *f_inode;
    const struct cred *f_cred;
    unsigned int f_flags;
    int refs;
};
struct file_operations {
    void *owner;
    int (*open)(struct inode *, struct file *);
    int (*release)(struct inode *, struct file *);
    long (*unlocked_ioctl)(struct file *, unsigned int, unsigned long);
    long (*compat_ioctl)(struct file *, unsigned int, unsigned long);
    int (*mmap)(struct file *, struct vm_area_struct *);
    __poll_t (*poll)(struct file *, poll_table *);
    long (*llseek)(struct file *, long, int);
};
static inline long no_llseek(struct file *f, long o, int w)
{
    (void)f;
    (void)o;
    (void)w;
    return -ESPIPE;
}

#define MISC_DYNAMIC_MINOR 255
struct miscdevice {
    int minor;
    const char *name;
    const struct file_operations *fops;
    struct device *parent;
    umode_t mode;
};
static inline int misc_register(struct miscdevice *m) { (void)m; return 0; }
static inline void misc_deregister(struct miscdevice *m) { (void)m; }

struct firmware { size_t size; const u8 *data; };
static inline int request_firmware(const struct firmware **fw, const char *name, struct device *dev)
{
    (void)fw;
    (void)name;
    (void)dev;
    return -ENOENT;
}
static inline int firmware_request_nowarn(const struct firmware **fw, const char *name, struct device *dev)
{
    (void)fw;
    (void)name;
    (void)dev;
    return -ENOENT;
}
static inline void release_firmware(const struct firmware *fw) { (void)fw; }

#define SHA256_DIGEST_SIZE 32
static inline void sha256(const u8 *d, size_t l, u8 *out)
{
    (void)d;
    (void)l;
    memset(out, 0, SHA256_DIGEST_SIZE);
}

struct timespec64 { s64 tv_sec; long tv_nsec; };
static inline void ktime_get_real_ts64(struct timespec64 *ts)
{
    ts->tv_sec = 0;
    ts->tv_nsec = 0;
}

/* Additional Linux kernel shims to compile production rmapi_node.c directly */
typedef u64 atomic64_t;
#define ATOMIC64_INIT(i) (i)
static inline s64 atomic64_read(const atomic64_t *a) { return (s64)(*a); }
static inline void atomic64_inc(atomic64_t *a) { (*a)++; }
static inline void atomic64_dec(atomic64_t *a) { (*a)--; }

#define BIT_ULL(nr) (1ULL << (nr))
#define PAGE_SHIFT 12
#define PAGE_MASK (~(PAGE_SIZE - 1))
#define PAGE_ALIGN(addr) (((addr) + PAGE_SIZE - 1) & PAGE_MASK)
#define U64_MAX UINT64_MAX
#define CAP_SYS_ADMIN 21
#define O_NONBLOCK 0x800
#define GFP_DMA32 0x04
#define __GFP_ZERO 0x100
#define FOLL_WRITE 0x01
#define FOLL_LONGTERM 0x02
#define VM_MAP 0x04
#define PCI_CLASS_BRIDGE_HOST 0x0600
#define PIDTYPE_TGID 0
#define PCI_VENDOR_ID_NVIDIA 0x10de

#define smp_load_acquire(p) (*(p))
#define smp_store_release(p, v) (*(p) = (v))
#define struct_size(p, member, count) (sizeof(*(p)) + (size_t)(count) * sizeof((p)->member[0]))
#define list_head_init INIT_LIST_HEAD
#define LIST_HEAD(name) struct list_head name = { &(name), &(name) }
static inline void list_add(struct list_head *entry, struct list_head *head)
{
    entry->next = head->next;
    entry->prev = head;
    head->next->prev = entry;
    head->next = entry;
}
static inline void list_del(struct list_head *entry)
{
    entry->prev->next = entry->next;
    entry->next->prev = entry->prev;
    entry->next = entry->prev = NULL;
}
static inline void list_del_init(struct list_head *entry)
{
    list_del(entry);
    INIT_LIST_HEAD(entry);
}
static inline int list_empty(const struct list_head *head)
{
    return head->next == head;
}
static inline int list_is_singular(const struct list_head *head)
{
    return head->next && !list_empty(head) && (head->next == head->prev);
}
#define list_first_entry(ptr, type, member) container_of((ptr)->next, type, member)
#define list_last_entry(ptr, type, member) container_of((ptr)->prev, type, member)
static inline void list_move(struct list_head *list, struct list_head *head)
{
    list_del(list);
    list_add(list, head);
}
#define list_for_each_entry_safe(pos, n, head, member) \
    for ((pos) = container_of((head)->next, __typeof__(*(pos)), member), \
         (n) = container_of((pos)->member.next, __typeof__(*(pos)), member); \
         &(pos)->member != (head); \
         (pos) = (n), (n) = container_of((n)->member.next, __typeof__(*(n)), member))

#define _IOC_READ  2U
#define _IOC_WRITE 1U
#define _IOC_NR(nr)   (((nr) >> 0) & 0xffU)
#define _IOC_TYPE(nr) (((nr) >> 8) & 0xffU)
#define _IOC_SIZE(nr) (((nr) >> 16) & 0x3fffU)
#define _IOC_DIR(nr)  (((nr) >> 30) & 0x3U)
static inline unsigned long totalram_pages(void) { return (16ULL << 30) >> PAGE_SHIFT; }

static inline void *kmalloc(size_t n, int f) { (void)f; return malloc(n); }
static inline void *kvmalloc(size_t n, int f) { (void)f; return malloc(n); }
static inline void *kvzalloc(size_t n, int f) { (void)f; return calloc(1, n); }
static inline void kvfree(const void *p) { free((void *)p); }
#define pr_warn(fmt, ...) nv_mock_pr_log((fmt), ##__VA_ARGS__)
#define pr_info_ratelimited(fmt, ...) nv_mock_pr_log((fmt), ##__VA_ARGS__)

struct address_space { int id; };
struct inode {
    struct address_space *i_mapping;
    struct address_space mapping_storage;
    int refcount;
};
static inline struct inode *igrab(struct inode *inode)
{
    if (!inode || inode->refcount <= 0)
        return NULL;
    inode->refcount++;
    return inode;
}
static inline void iput(struct inode *inode)
{
    if (inode) {
        assert(inode->refcount > 0);
        inode->refcount--;
    }
}

struct pid { int nr; int refs; };
struct cred { int uid; };
struct files_struct { int dummy; };
struct task_struct_cur { struct files_struct *files; struct pid *tgid; const struct cred *cred; };
extern struct task_struct_cur nv_mock_current;
#define current (&nv_mock_current)
static inline struct pid *get_task_pid(struct task_struct_cur *t, int type)
{
    (void)type;
    if (t->tgid) t->tgid->refs++;
    return t->tgid;
}
static inline struct pid *task_tgid(struct task_struct_cur *t) { return t->tgid; }
static inline void put_pid(struct pid *p) { if (p && p->refs > 0) p->refs--; }
static inline const struct cred *current_cred(void) { return nv_mock_current.cred; }
static inline bool capable(int cap) { (void)cap; return true; }

#ifndef ERESTARTSYS
#define ERESTARTSYS 512
#endif
static inline void poll_wait(struct file *f, wait_queue_head_t *q, poll_table *p)
{
    (void)f; (void)q; (void)p;
}
static inline struct inode *file_inode(const struct file *f) { return f ? f->f_inode : NULL; }
extern struct file *nv_mock_fget(unsigned int fd);
static inline struct file *fget(unsigned int fd) { return nv_mock_fget(fd); }
static inline void fput(struct file *f) { if (f && f->refs > 0) f->refs--; }
static inline int nonseekable_open(struct inode *in, struct file *f) { (void)in; (void)f; return 0; }
static inline int iterate_fd(struct files_struct *fs, unsigned int n,
                             int (*fn)(const void *, struct file *, unsigned int),
                             const void *arg)
{
    (void)fs; (void)n; (void)fn; (void)arg;
    return 0;
}

typedef unsigned long vm_flags_t;
typedef unsigned long pgprot_t;
typedef unsigned int vm_fault_t;
#define VM_FAULT_SIGBUS 0x0002
#define VM_READ       0x0001UL
#define VM_WRITE      0x0002UL
#define VM_SHARED     0x0008UL
#define VM_MAYWRITE   0x0020UL
#define VM_IO         0x00004000UL
#define VM_PFNMAP     0x00000400UL
#define VM_MIXEDMAP   0x10000000UL
#define VM_DONTEXPAND 0x00040000UL
#define VM_DONTCOPY   0x00020000UL
#define VM_DONTDUMP   0x04000000UL
#define PAGE_KERNEL   0x1UL

struct vm_fault { unsigned long address; };
struct vm_area_struct;
struct vm_operations_struct {
    void (*open)(struct vm_area_struct *area);
    void (*close)(struct vm_area_struct *area);
    vm_fault_t (*fault)(struct vm_fault *vmf);
};
struct vm_area_struct {
    unsigned long vm_start;
    unsigned long vm_end;
    unsigned long vm_pgoff;
    vm_flags_t vm_flags;
    pgprot_t vm_page_prot;
    const struct vm_operations_struct *vm_ops;
    void *vm_private_data;
    struct file *vm_file;
    bool linked_in_i_mmap;
};
static inline void vm_flags_set(struct vm_area_struct *vma, vm_flags_t f) { vma->vm_flags |= f; }
static inline void vm_flags_clear(struct vm_area_struct *vma, vm_flags_t f) { vma->vm_flags &= ~f; }
static inline pgprot_t vm_get_page_prot(vm_flags_t f) { return f; }
static inline pgprot_t pgprot_writecombine(pgprot_t p) { return p | 0x100UL; }
static inline pgprot_t pgprot_noncached(pgprot_t p) { return p | 0x200UL; }

extern int nv_mock_remap_pfn_range(struct vm_area_struct *vma, unsigned long addr,
                                   unsigned long pfn, unsigned long size, pgprot_t prot);
extern void nv_mock_zap_vma_ptes(struct vm_area_struct *vma, unsigned long addr,
                                 unsigned long size);
extern void nv_mock_unmap_mapping_range(struct address_space *mapping,
                                        s64 holebegin, s64 holelen, int even_cows);
static inline int remap_pfn_range(struct vm_area_struct *vma, unsigned long addr,
                                  unsigned long pfn, unsigned long size, pgprot_t prot)
{
    return nv_mock_remap_pfn_range(vma, addr, pfn, size, prot);
}
static inline void zap_vma_ptes(struct vm_area_struct *vma, unsigned long addr,
                                unsigned long size)
{
    nv_mock_zap_vma_ptes(vma, addr, size);
}
static inline void unmap_mapping_range(struct address_space *mapping,
                                       s64 holebegin, s64 holelen, int even_cows)
{
    nv_mock_unmap_mapping_range(mapping, holebegin, holelen, even_cows);
}

struct page { struct list_head lru; u64 phys; void *addr; };
static inline struct page *alloc_page(int gfp)
{
    struct page *p = (struct page *)calloc(1, sizeof(*p));
    (void)gfp;
    if (p) { p->addr = calloc(1, PAGE_SIZE); p->phys = (u64)(uintptr_t)p->addr; }
    return p;
}
static inline void __free_page(struct page *p) { if (p) { free(p->addr); free(p); } }
static inline void clear_highpage(struct page *p) { if (p && p->addr) memset(p->addr, 0, PAGE_SIZE); }
static inline u64 page_to_phys(struct page *p) { return p ? p->phys : 0; }
static inline void *page_address(struct page *p) { return p ? p->addr : NULL; }
static inline void *vmap(struct page **pages, unsigned int count, unsigned long flags, pgprot_t prot)
{
    (void)pages; (void)count; (void)flags; (void)prot;
    return NULL;
}
static inline void vunmap(const void *addr) { (void)addr; }
static inline int vm_insert_page(struct vm_area_struct *vma, unsigned long addr, struct page *page)
{
    (void)vma; (void)addr; (void)page;
    return 0;
}
static inline int pin_user_pages_fast(unsigned long start, int nr_pages,
                                      unsigned int gup_flags, struct page **pages)
{
    (void)start; (void)nr_pages; (void)gup_flags; (void)pages;
    return -EOPNOTSUPP;
}
static inline void unpin_user_pages(struct page **pages, unsigned long npages)
{
    (void)pages; (void)npages;
}
static inline void unpin_user_pages_dirty_lock(struct page **pages, unsigned long npages, bool make_dirty)
{
    (void)pages; (void)npages; (void)make_dirty;
}
static inline int page_count(struct page *p) { (void)p; return 1; }
static inline void *u64_to_user_ptr(u64 x) { return (void *)(uintptr_t)x; }
static inline unsigned long copy_from_user(void *to, const void __user *from, unsigned long n)
{
    memcpy(to, from, n);
    return 0;
}
static inline unsigned long copy_to_user(void __user *to, const void *from, unsigned long n)
{
    memcpy(to, from, n);
    return 0;
}
static inline struct pci_dev *pci_get_class(unsigned int cls, struct pci_dev *from)
{
    (void)cls; (void)from;
    return NULL;
}

/* Additional shims for kernel-open/nvidia/uvm_node.c syntax & host testing */
#ifndef EBADFD
#define EBADFD 77
#endif
#define SZ_4K   4096UL
#define SZ_64K  65536UL
#define SZ_256K 262144UL
#define IS_ALIGNED(x, a) (((x) & ((__typeof__(x))(a) - 1)) == 0)
#define DECLARE_DELAYED_WORK(name, fn) struct delayed_work name = { { 0 } }
static inline bool schedule_delayed_work(struct delayed_work *w, unsigned long d)
{
    (void)w; (void)d;
    return true;
}
static inline bool cancel_delayed_work_sync(struct delayed_work *w)
{
    (void)w;
    return false;
}
static inline void smp_wmb(void) {}
static inline void dma_wmb(void) {}
static inline u64 cpu_to_le64(u64 v) { return v; }
#define dev_info_ratelimited(d, fmt, ...) nv_mock_dev_log((d), (fmt), ##__VA_ARGS__)
#define dev_warn_ratelimited(d, fmt, ...) nv_mock_dev_log((d), (fmt), ##__VA_ARGS__)

#define DMA_BIDIRECTIONAL 0
static inline u64 dma_get_mask(struct device *d) { return d ? d->dma_mask_val : 0; }
static inline void *dma_alloc_coherent(struct device *d, size_t sz, dma_addr_t *dma, int gfp)
{
    void *p = calloc(1, sz);
    (void)d; (void)gfp;
    if (dma) *dma = p ? 0x100000ULL : 0;
    return p;
}
static inline void dma_free_coherent(struct device *d, size_t sz, void *cpu, dma_addr_t dma)
{
    (void)d; (void)sz; (void)dma;
    free(cpu);
}
static inline dma_addr_t dma_map_page(struct device *d, struct page *p, size_t off, size_t sz, int dir)
{
    (void)d; (void)sz; (void)dir;
    return (p ? p->phys : 0) + off;
}
static inline int dma_mapping_error(struct device *d, dma_addr_t addr) { (void)d; return addr == 0; }
static inline bool dma_need_sync(struct device *d, dma_addr_t addr) { (void)d; (void)addr; return false; }
static inline void dma_unmap_page(struct device *d, dma_addr_t addr, size_t sz, int dir)
{
    (void)d; (void)addr; (void)sz; (void)dir;
}

static inline struct page *alloc_pages(int gfp, unsigned int order)
{
    struct page *p = (struct page *)calloc(1, sizeof(*p));
    (void)gfp;
    if (p) {
        p->addr = calloc(1UL << order, PAGE_SIZE);
        p->phys = (u64)(uintptr_t)p->addr;
    }
    return p;
}
static inline void __free_pages(struct page *p, unsigned int order) { (void)order; __free_page(p); }
static inline void free_page(unsigned long addr) { (void)addr; }
static inline struct page *virt_to_page(const void *addr)
{
    static struct page mock_pg;
    mock_pg.addr = (void *)addr;
    mock_pg.phys = (u64)(uintptr_t)addr;
    return &mock_pg;
}
static inline unsigned long page_to_pfn(const struct page *p) { return p ? (unsigned long)(p->phys >> PAGE_SHIFT) : 0; }
static inline struct page *pfn_to_page(unsigned long pfn) { return virt_to_page((const void *)(uintptr_t)(pfn << PAGE_SHIFT)); }
#define PHYS_PFN(phys) ((unsigned long)((phys) >> PAGE_SHIFT))
#define PFN_PHYS(pfn)  ((u64)(pfn) << PAGE_SHIFT)
static inline bool pfn_valid(unsigned long pfn) { return pfn != 0; }
static inline void get_page(struct page *p) { (void)p; }
static inline void put_page(struct page *p) { (void)p; }

struct xarray { void *entry0; unsigned long idx0; bool used0; };
static inline void xa_init(struct xarray *xa) { memset(xa, 0, sizeof(*xa)); }
static inline void *xa_load(struct xarray *xa, unsigned long idx)
{
    return (xa && xa->used0 && xa->idx0 == idx) ? xa->entry0 : NULL;
}
static inline int xa_insert(struct xarray *xa, unsigned long idx, void *entry, int gfp)
{
    (void)gfp;
    if (!xa || xa->used0) return -EBUSY;
    xa->used0 = true;
    xa->idx0 = idx;
    xa->entry0 = entry;
    return 0;
}
static inline void xa_destroy(struct xarray *xa) { if (xa) memset(xa, 0, sizeof(*xa)); }
#define xa_for_each(xa, idx, entry) \
    for ((idx) = (xa)->idx0, (entry) = (xa)->used0 ? (xa)->entry0 : NULL; \
         (entry) != NULL; (entry) = NULL)

#endif /* NV_RS_AER_MOCK_H */
