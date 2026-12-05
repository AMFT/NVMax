// SPDX-License-Identifier: GPL-2.0
/* Character-device adapter for /dev/nvidia-rs-uvm. User memory is copied here;
 * all UVM ioctl and VA-space rules live in Rust (src/nvidia/src/uvm). */
#include <linux/dma-mapping.h>
#include <linux/pci.h>
#include <linux/sizes.h>
#include <linux/xarray.h>
#include "pci_adapter.h"
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/miscdevice.h>
#include "vma_compat.h"
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/workqueue.h>
#ifdef CONFIG_COMPAT
#include <linux/compat.h>
#endif
#include "gpu_owner.h"
#include "rmapi_node.h"
#include "uvm_node.h"
#include "kernel_compat.h"

#define NV_RS_UVM_MM_INITIALIZE 0x4b

extern size_t nv_rs_uvm_file_size(void);
extern size_t nv_rs_uvm_file_align(void);
extern int nv_rs_uvm_file_init(void *file);
extern int nv_rs_uvm_route_size(u32 command, size_t *size);
extern int nv_rs_uvm_route_status_offset(u32 command, size_t *offset);
extern int nv_rs_uvm_file_ioctl(void *file, u32 command, u8 *block, size_t length,
                                bool mm_same, void *mm_other);
extern int nv_rs_uvm_file_mmap(void *file, void *vma, u64 start, u64 end,
                               u64 offset, bool shared_rw, bool same_mm);
extern void nv_rs_uvm_file_vma_closed(void *file, u64 start);
extern void nv_rs_uvm_file_release(void *file);
extern void nv_rs_uvm_node_cleanup(void);
extern u32 nv_rs_uvm_service_replayable_faults(u32 *pages_mapped_out, u32 *replays_out,
                                               u32 *cancelled_gpu_id_out,
                                               u64 *cancelled_inst_ptr_out,
                                               u64 *cancelled_va_out);

static DEFINE_MUTEX(nv_rs_uvm_lock);
static atomic_t nv_rs_uvm_fault_poll_active = ATOMIC_INIT(0);
extern bool nv_rs_uvm_retry_retirement(void);
static void nv_rs_uvm_retire_work_fn(struct work_struct *work);
static DECLARE_DELAYED_WORK(nv_rs_uvm_retire_work, nv_rs_uvm_retire_work_fn);
static bool nv_rs_uvm_exiting;

/* Both scheduling and retries run under nv_rs_uvm_lock. */
void nv_rs_uvm_schedule_retirement(void)
{
    if (!nv_rs_uvm_exiting)
        schedule_delayed_work(&nv_rs_uvm_retire_work, msecs_to_jiffies(250));
}

static void nv_rs_uvm_retire_work_fn(struct work_struct *work)
{
    mutex_lock(&nv_rs_uvm_lock);
    if (!nv_rs_uvm_exiting && nv_rs_uvm_retry_retirement())
        nv_rs_uvm_schedule_retirement();
    mutex_unlock(&nv_rs_uvm_lock);
}

static void nv_rs_uvm_fault_work_fn(struct work_struct *work);
static DECLARE_DELAYED_WORK(nv_rs_uvm_fault_work, nv_rs_uvm_fault_work_fn);
static const struct file_operations nv_rs_uvm_fops;

/* Coherent zeroed 4 KiB sysmem page helpers for the 5-level GV100 GPU page-table tree
 * and UVM semaphore pools, plus 16 KiB contiguous ring for GV100 replayable faults. */
int nv_rs_uvm_alloc_pt_page(u64 *phys_out, void **cpu_out);
void nv_rs_uvm_free_pt_page(void *cpu_ptr);
int nv_rs_uvm_alloc_fault_ring(u64 *phys_out, void **cpu_out, u32 *entries_out);
void nv_rs_uvm_free_fault_ring(void *cpu_ptr);
u64 nv_rs_uvm_cpu_to_phys(void *cpu_ptr);
void nv_rs_uvm_fault_poll_start(void);
void nv_rs_uvm_fault_poll_stop(void);
void nv_rs_uvm_write64(void *cpu_ptr, u32 offset, u64 val);
void nv_rs_uvm_write32(void *cpu_ptr, u32 offset, u32 val);
int nv_rs_uvm_insert_page(void *vma_ptr, u64 addr, void *cpu_ptr);
void *nv_rs_uvm_kvzalloc(size_t size);
void nv_rs_uvm_kvfree(void *ptr);

static void nv_rs_uvm_fault_work_fn(struct work_struct *work)
{
    u32 mapped = 0;
    u32 replays = 0;
    u32 raw = 0;
    u32 cancelled_gpu_id = 0;
    u64 cancelled_inst_ptr = 0;
    u64 cancelled_va = 0;
    (void)work;
    if (!atomic_read(&nv_rs_uvm_fault_poll_active))
        return;
    if (mutex_trylock(&nv_rs_uvm_lock)) {
        raw = nv_rs_uvm_service_replayable_faults(&mapped, &replays,
                                                  &cancelled_gpu_id,
                                                  &cancelled_inst_ptr,
                                                  &cancelled_va);
        mutex_unlock(&nv_rs_uvm_lock);
        if (raw > 0) {
            pr_info("nvidia_rs: UVM replayable fault batch serviced: raw=%u mapped=%u replays=%u\n",
                    raw, mapped, replays);
        }
        if (cancelled_inst_ptr != 0) {
            nv_rs_rmapi_handle_rc_fault(cancelled_gpu_id, cancelled_inst_ptr,
                                        cancelled_va, 31);
        }
    }
    if (atomic_read(&nv_rs_uvm_fault_poll_active))
        schedule_delayed_work(&nv_rs_uvm_fault_work, 1);
}

void nv_rs_uvm_fault_poll_start(void)
{
    atomic_set(&nv_rs_uvm_fault_poll_active, 1);
    schedule_delayed_work(&nv_rs_uvm_fault_work, 1);
}

void nv_rs_uvm_fault_poll_stop(void)
{
    atomic_set(&nv_rs_uvm_fault_poll_active, 0);
    cancel_delayed_work_sync(&nv_rs_uvm_fault_work);
}

int nv_rs_uvm_alloc_fault_ring(u64 *phys_out, void **cpu_out, u32 *entries_out)
{
    struct page *p;
    if (!phys_out || !cpu_out || !entries_out)
        return -EINVAL;
    /* Order 2 = 4 pages = 16 KiB = 512 x 32-byte NVC369_BUF_ENTRY slots. */
    p = alloc_pages(GFP_KERNEL | __GFP_ZERO, 2);
    if (!p)
        return -ENOMEM;
    *phys_out = (u64)PFN_PHYS(page_to_pfn(p));
    *cpu_out = page_address(p);
    *entries_out = (4 * PAGE_SIZE) / 32;
    return 0;
}

void nv_rs_uvm_free_fault_ring(void *cpu_ptr)
{
    if (cpu_ptr)
        __free_pages(virt_to_page(cpu_ptr), 2);
}

u64 nv_rs_uvm_cpu_to_phys(void *cpu_ptr)
{
    if (!cpu_ptr)
        return 0;
    return (u64)PFN_PHYS(page_to_pfn(virt_to_page(cpu_ptr)));
}

void nv_rs_uvm_write32(void *cpu_ptr, u32 offset, u32 val)
{
    if (cpu_ptr && offset <= PAGE_SIZE - sizeof(u32)) {
        smp_wmb();
        WRITE_ONCE(*(u32 *)((u8 *)cpu_ptr + offset), val);
    }
}

void *nv_rs_uvm_kvzalloc(size_t size)
{
    return kvzalloc(size, GFP_KERNEL);
}

void nv_rs_uvm_kvfree(void *ptr)
{
    kvfree(ptr);
}

/* A UVM address space owns the DMA translations until its root is revoked.
 * The caller serializes its mappings under nv_rs_uvm_lock. */
struct maxwell_ram_page {
    struct page *page;
    dma_addr_t dma;
};

struct maxwell_uvm_owner {
    struct nv_rs_pci *pci;
    struct device *device;
    struct xarray pinned;
};

void *nv_rs_uvm_maxwell_open(struct nv_rs_pci *pci)
{
    struct maxwell_uvm_owner *owner;
    if (!pci || !nv_rs_pci_get(pci))
        return NULL;
    if (nv_rs_pci_dma_acquire_scoped(pci, 40))
        goto put;
    owner = kzalloc(sizeof(*owner), GFP_KERNEL);
    if (!owner)
        goto release;
    owner->pci = pci;
    owner->device = nv_rs_pci_device(pci);
    dev_info(owner->device, "Maxwell UVM owner DMA mask=%#llx\n", dma_get_mask(owner->device));
    xa_init(&owner->pinned);
    return owner;
release:
    nv_rs_pci_dma_release(pci);
put:
    nv_rs_pci_put(pci);
    return NULL;
}

void *nv_rs_uvm_maxwell_table(void *opaque, size_t bytes, u64 *address)
{
    struct maxwell_uvm_owner *owner = opaque;
    dma_addr_t dma;
    void *cpu;
    if (!owner || !address || nv_rs_pci_is_removed(owner->pci) ||
        (bytes != SZ_64K && bytes != SZ_256K))
        return NULL;
    cpu = dma_alloc_coherent(owner->device, bytes, &dma, GFP_KERNEL);
    if (!cpu)
        return NULL;
    if (!dma || !IS_ALIGNED(dma, SZ_4K) || dma > DMA_BIT_MASK(40) - (bytes - 1)) {
        dma_free_coherent(owner->device, bytes, cpu, dma);
        return NULL;
    }
    memset(cpu, 0, bytes);
    dma_wmb();
    dev_info(owner->device, "Maxwell UVM table bytes=%zu device_address=%pad\n", bytes, &dma);
    *address = dma;
    return cpu;
}

void nv_rs_uvm_maxwell_report_map(void *opaque, u64 root, u64 va, u64 bytes, u64 verified)
{
    struct maxwell_uvm_owner *owner = opaque;
    dev_info_ratelimited(owner->device,
        "Maxwell sysmem table readback root=%#llx va=%#llx bytes=%#llx verified=%#llx\n",
        root, va, bytes, verified);
}

bool nv_rs_uvm_maxwell_write(void *cpu, size_t bytes, u32 index, u64 word)
{
    if (!cpu || index >= bytes / sizeof(word))
        return false;
    WRITE_ONCE(((u64 *)cpu)[index], cpu_to_le64(word));
    dma_wmb();
    return true;
}

void nv_rs_uvm_maxwell_free_table(void *opaque, size_t bytes, void *cpu, u64 address)
{
    struct maxwell_uvm_owner *owner = opaque;
    dma_free_coherent(owner->device, bytes, cpu, address);
}

bool nv_rs_uvm_maxwell_map_ram(void *opaque, u64 address, u64 *out)
{
    struct maxwell_uvm_owner *owner = opaque;
    unsigned long pfn = PHYS_PFN(address);
    struct maxwell_ram_page *pin;
    if (!owner || !out || nv_rs_pci_is_removed(owner->pci) ||
        !IS_ALIGNED(address, PAGE_SIZE) || !pfn_valid(pfn)) {
        pr_warn_ratelimited("nvidia_rs: Maxwell UVM invalid RAM page or unavailable DMA owner\n");
        return false;
    }
    pin = xa_load(&owner->pinned, pfn);
    if (!pin) {
        pin = kzalloc(sizeof(*pin), GFP_KERNEL);
        if (!pin)
            return false;
        pin->page = pfn_to_page(pfn);
        get_page(pin->page);
        pin->dma = dma_map_page(owner->device, pin->page, 0, PAGE_SIZE, DMA_BIDIRECTIONAL);
        if (dma_mapping_error(owner->device, pin->dma)) {
            dev_warn_ratelimited(owner->device, "Maxwell UVM DMA map failed CPU page=%#llx\n", address);
            goto put_page;
        }
        /* These pages are also visible to CPU clients. A bounce or a
         * noncoherent mapping needs a different ownership protocol. */
        if (!IS_ALIGNED(pin->dma, SZ_4K) || pin->dma > DMA_BIT_MASK(40) - (PAGE_SIZE - 1)) {
            dev_warn_ratelimited(owner->device, "Maxwell UVM device address outside PTE range: %pad\n", &pin->dma);
            goto unmap;
        }
        if (dma_need_sync(owner->device, pin->dma)) {
            dev_warn_ratelimited(owner->device, "Maxwell UVM RAM mapping requires DMA sync: cpu=%#llx device=%pad\n", address, &pin->dma);
            goto unmap;
        }
        if (xa_insert(&owner->pinned, pfn, pin, GFP_KERNEL)) {
            dev_warn_ratelimited(owner->device, "Maxwell UVM failed to retain DMA page\n");
            goto unmap;
        }
    }
    *out = pin->dma;
    return true;
unmap:
    dma_unmap_page(owner->device, pin->dma, PAGE_SIZE, DMA_BIDIRECTIONAL);
put_page:
    put_page(pin->page);
    kfree(pin);
    return false;
}

/* Keep the RM object alive until the mapping owns its page reference. */
extern void nv_rs_rmapi_node_lock(void);
extern void nv_rs_rmapi_node_unlock(void);
extern u32 nv_rs_rmapi_os_page_phys(u64 token, u64 index, u64 *address);
extern void nv_rs_rmapi_log_uvm_backing(u64 token, u64 index);
bool nv_rs_rmapi_map_uvm_page(void *owner, u64 token, u64 index, u64 *dma)
{
    u64 address;
    bool mapped;
    nv_rs_rmapi_node_lock();
    if (nv_rs_rmapi_os_page_phys(token, index, &address)) {
        pr_warn_ratelimited("nvidia_rs: Maxwell UVM RM allocation page unavailable: index=%llu\n", index);
        mapped = false;
    } else {
        mapped = nv_rs_uvm_maxwell_map_ram(owner, address, dma);
        if (!mapped)
            nv_rs_rmapi_log_uvm_backing(token, index);
    }
    nv_rs_rmapi_node_unlock();
    return mapped;
}

bool nv_rs_uvm_maxwell_stopped(void *opaque)
{
    struct maxwell_uvm_owner *owner = opaque;
    struct pci_dev *pdev;
    u16 command = 0;
    u16 devsta = 0;

    if (!owner || !nv_rs_pci_is_removed(owner->pci))
        return false;
    if (!owner->device)
        return true;
    pdev = to_pci_dev(owner->device);
    /* Gap 3: if PCIe function is disconnected or config space reads 0xffff
     * (link-down / D3cold), no further endpoint TLPs can complete; treat as
     * stopped so nv_rs_uvm_retire_work does not spin forever. */
    if (pci_dev_is_disconnected(pdev) ||
        pci_read_config_word(pdev, PCI_COMMAND, &command) != PCIBIOS_SUCCESSFUL ||
        command == 0xffff)
        return true;
    if (command & PCI_COMMAND_MASTER)
        return false;
    /* Require PCI_EXP_DEVSTA_TRPND == 0 before unmapping UVM PDB/PTE/sysmem
     * pages so in-flight GEQUAL read TLPs or 0x100c10 sysmembar flush writes
     * drain before host DMA pages are returned to the allocator. */
    if (pcie_capability_read_word(pdev, PCI_EXP_DEVSTA, &devsta) == 0 &&
        devsta != 0xffff && (devsta & PCI_EXP_DEVSTA_TRPND))
        return false;
    return true;
}

void nv_rs_uvm_maxwell_close(void *opaque)
{
    struct maxwell_uvm_owner *owner = opaque;
    struct maxwell_ram_page *pin;
    unsigned long index;
    xa_for_each(&owner->pinned, index, pin) {
        /* xa_for_each assigns index; nothing in this teardown reads it. */
        (void)index;
        dma_unmap_page(owner->device, pin->dma, PAGE_SIZE, DMA_BIDIRECTIONAL);
        put_page(pin->page);
        kfree(pin);
    }
    xa_destroy(&owner->pinned);
    nv_rs_pci_dma_release(owner->pci);
    nv_rs_pci_put(owner->pci);
    kfree(owner);
}

int nv_rs_uvm_alloc_pt_page(u64 *phys_out, void **cpu_out)
{
    struct page *p;
    if (!phys_out || !cpu_out)
        return -EINVAL;
    p = alloc_page(GFP_KERNEL | __GFP_ZERO);
    if (!p)
        return -ENOMEM;
    *phys_out = (u64)PFN_PHYS(page_to_pfn(p));
    *cpu_out = page_address(p);
    return 0;
}

void nv_rs_uvm_free_pt_page(void *cpu_ptr)
{
    if (cpu_ptr)
        free_page((unsigned long)cpu_ptr);
}

void nv_rs_uvm_write64(void *cpu_ptr, u32 offset, u64 val)
{
    if (cpu_ptr && offset <= PAGE_SIZE - sizeof(u64))
        WRITE_ONCE(*(u64 *)((u8 *)cpu_ptr + offset), val);
}

int nv_rs_uvm_insert_page(void *vma_ptr, u64 addr, void *cpu_ptr)
{
    struct vm_area_struct *vma = vma_ptr;
    struct page *page;
    if (!vma || !cpu_ptr)
        return -EINVAL;
    page = virt_to_page(cpu_ptr);
    return vm_insert_page(vma, (unsigned long)addr, page);
}

struct nv_rs_uvm_handle {
    void *state;
};

static int nv_rs_uvm_open(struct inode *inode, struct file *file)
{
    struct nv_rs_uvm_handle *handle;
    int err;
    (void)inode;
    if (nv_rs_uvm_file_align() > ARCH_KMALLOC_MINALIGN ||
        nv_rs_uvm_file_size() > 4 * 1024 * 1024)
        return -EINVAL;
    handle = kzalloc(sizeof(*handle), GFP_KERNEL);
    if (!handle)
        return -ENOMEM;
    handle->state = kvzalloc(nv_rs_uvm_file_size(), GFP_KERNEL);
    if (!handle->state) {
        kfree(handle);
        return -ENOMEM;
    }
    err = nv_rs_uvm_file_init(handle->state);
    if (err) {
        kvfree(handle->state);
        kfree(handle);
        return err;
    }
    file->private_data = handle;
    return 0;
}

static int nv_rs_uvm_release(struct inode *inode, struct file *file)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    (void)inode;
    if (!handle)
        return 0;
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_file_release(handle->state);
    mutex_unlock(&nv_rs_uvm_lock);
    kvfree(handle->state);
    kfree(handle);
    return 0;
}

static long nv_rs_uvm_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    struct file *target_file = NULL;
    void *mm_other = NULL;
    bool mm_same = false;
    size_t size = 0;
    u8 *buf = NULL;
    int route, rc;

    route = nv_rs_uvm_route_size(cmd, &size);
    if (route < 0)
        return route;
    if (route == 1)
        return 0;
    buf = kvmalloc(size ? size : 1, GFP_KERNEL);
    if (!buf)
        return -ENOMEM;
    if (size && copy_from_user(buf, (void __user *)arg, size)) {
        kvfree(buf);
        return -EFAULT;
    }
    if (cmd == NV_RS_UVM_MM_INITIALIZE && size >= 4) {
        s32 target_fd;
        memcpy(&target_fd, buf, sizeof(target_fd));
        target_file = fget(target_fd);
        if (target_file && target_file->f_op == &nv_rs_uvm_fops) {
            struct nv_rs_uvm_handle *other = target_file->private_data;
            if (other == handle)
                mm_same = true;
            else if (other)
                mm_other = other->state;
        }
    }
    if (mutex_lock_interruptible(&nv_rs_uvm_lock)) {
        if (target_file)
            fput(target_file);
        kvfree(buf);
        return -ERESTARTSYS;
    }
    rc = nv_rs_uvm_file_ioctl(handle->state, cmd, buf, size, mm_same, mm_other);
    if (nv_rs_runtime_engines()) {
        size_t status_off = 0;
        u32 rm_st = 0;
        if (nv_rs_uvm_route_status_offset(cmd, &status_off) == 0 && status_off + 4 <= size)
            memcpy(&rm_st, buf + status_off, sizeof(rm_st));
        if (rc != 0 || rm_st != 0) {
            u64 a0 = 0, a1 = 0;
            if (size >= 8)
                memcpy(&a0, buf, sizeof(a0));
            if (size >= 16)
                memcpy(&a1, buf + 8, sizeof(a1));
            pr_info("nvidia_rs: rt UVM cmd=0x%x rc=%d rmStatus=0x%x a0=0x%llx a1=0x%llx\n",
                    cmd, rc, rm_st, (unsigned long long)a0, (unsigned long long)a1);
        }
    }
    mutex_unlock(&nv_rs_uvm_lock);
    if (target_file)
        fput(target_file);
    if (rc == 0 && size && copy_to_user((void __user *)arg, buf, size))
        rc = -EFAULT;
    kvfree(buf);
    return rc;
}

#ifdef CONFIG_COMPAT
static long nv_rs_uvm_compat_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    return nv_rs_uvm_ioctl(file, cmd, (unsigned long)compat_ptr(arg));
}
#endif

static void nv_rs_uvm_vma_close(struct vm_area_struct *vma)
{
    struct nv_rs_uvm_handle *handle;
    if (!vma || !vma->vm_file)
        return;
    handle = vma->vm_file->private_data;
    if (!handle)
        return;
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_file_vma_closed(handle->state, (u64)vma->vm_start);
    mutex_unlock(&nv_rs_uvm_lock);
}

static const struct vm_operations_struct nv_rs_uvm_vm_ops = {
    .close = nv_rs_uvm_vma_close,
};

static int nv_rs_uvm_mmap(struct file *file, struct vm_area_struct *vma)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    bool shared_rw;
    int rc;

    if (!handle)
        return -EBADFD;
    shared_rw = (vma->vm_flags & (VM_SHARED | VM_READ | VM_WRITE)) ==
                (VM_SHARED | VM_READ | VM_WRITE);
    NV_RS_VM_FLAGS_SET(vma, VM_MIXEDMAP | VM_DONTEXPAND | VM_DONTCOPY);
    vma->vm_ops = &nv_rs_uvm_vm_ops;

    if (mutex_lock_interruptible(&nv_rs_uvm_lock))
        return -ERESTARTSYS;
    rc = nv_rs_uvm_file_mmap(handle->state, vma, (u64)vma->vm_start,
                             (u64)vma->vm_end,
                             (u64)vma->vm_pgoff << PAGE_SHIFT,
                             shared_rw, true);
    mutex_unlock(&nv_rs_uvm_lock);
    if (nv_rs_runtime_engines() && rc != 0)
        pr_info("nvidia_rs: rt UVM mmap [0x%lx, 0x%lx) off=0x%lx rc=%d\n",
                vma->vm_start, vma->vm_end, vma->vm_pgoff << PAGE_SHIFT, rc);
    return rc;
}

static const struct file_operations nv_rs_uvm_fops = {
    .owner = THIS_MODULE,
    .open = nv_rs_uvm_open,
    .release = nv_rs_uvm_release,
    .mmap = nv_rs_uvm_mmap,
    .unlocked_ioctl = nv_rs_uvm_ioctl,
#ifdef CONFIG_COMPAT
    .compat_ioctl = nv_rs_uvm_compat_ioctl,
#endif
    NV_RS_LLSEEK_NONE
};

static struct miscdevice nv_rs_uvm_device = {
    .minor = MISC_DYNAMIC_MINOR,
    .name = "nvidia-rs-uvm",
    .fops = &nv_rs_uvm_fops,
    .mode = 0600,
};

int nv_rs_uvm_node_init(void)
{
    return misc_register(&nv_rs_uvm_device);
}

void nv_rs_uvm_node_exit(void)
{
    nv_rs_uvm_fault_poll_stop();
    misc_deregister(&nv_rs_uvm_device);
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_exiting = true;
    mutex_unlock(&nv_rs_uvm_lock);
    cancel_delayed_work_sync(&nv_rs_uvm_retire_work);
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_node_cleanup();
    mutex_unlock(&nv_rs_uvm_lock);
}
