/* Host fixtures for the actual PCI adapter source; no physical device access. */
#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stddef.h>
#include <string.h>
#include <limits.h>
#include <errno.h>
#include <assert.h>
typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
typedef uint64_t resource_size_t;
#define __iomem
#define GFP_KERNEL 0
#define IORESOURCE_MEM 0x200
#define PCI_BASE_CLASS_DISPLAY 3
#define PCI_BASE_ADDRESS_1 0x14
#define PCI_BASE_ADDRESS_2 0x18
#define PCI_BASE_ADDRESS_SPACE 0x01
#define PCI_BASE_ADDRESS_MEM_TYPE_MASK 0x06
#define PCI_BASE_ADDRESS_MEM_TYPE_64 0x04
#define PCI_BASE_ADDRESS_MEM_MASK (~0x0fU)
#define PCIBIOS_SUCCESSFUL 0
#define PCI_DEVFN(slot,function) (((slot)<<3)|(function))
#define DMA_BIT_MASK(bits) ((bits)==64?UINT64_MAX:((1ULL<<(bits))-1))
#define READ_ONCE(v) (v)
#define WRITE_ONCE(v,n) ((v)=(n))
#define container_of(ptr,type,field) ((type*)((char*)(ptr)-offsetof(type,field)))
struct mutex {int placeholder;};
static void mutex_init(struct mutex*m){(void)m;}
static void mutex_lock(struct mutex*m){(void)m;}
static void mutex_unlock(struct mutex*m){(void)m;}
typedef struct { bool held; } raw_spinlock_t;
#define raw_spin_lock_init(lock) ((lock)->held = false)
#define raw_spin_lock_irqsave(lock, flags) do { \
    assert(!(lock)->held); (lock)->held = true; (flags) = 1; \
} while (0)
#define raw_spin_unlock_irqrestore(lock, flags) do { \
    assert((lock)->held && (flags) == 1); (lock)->held = false; \
} while (0)
struct kref {unsigned int count;};
static void kref_init(struct kref*k){k->count=1;}
static bool kref_get_unless_zero(struct kref*k){if(!k->count)return false;k->count++;return true;}
static void kref_put(struct kref*k,void(*release)(struct kref*)){assert(k->count);if(!--k->count)release(k);}
struct device {u64 mask,coherent_dma_mask;};
/* The kernel's dev_info() is a printk wrapper. The host fixture needs it to
 * compile and to keep the refusal paths quiet; the text of the messages is
 * not part of the fixture's contract, so it is counted and dropped. */
static unsigned int dev_infos;
static void dev_info(const struct device *dev,const char *fmt,...){(void)dev;(void)fmt;dev_infos++;}
struct pci_driver {const char *name;};
struct pci_dev {struct pci_driver *driver;unsigned int vendor,device,subsystem_vendor,subsystem_device,class,domain,bus,slot,function;struct device dev;int references,enables,region,mappings;bool disconnected,master;resource_size_t start,length;unsigned long flags;};
static int fail_at,allocations,warnings;
static struct pci_dev *current,*lookup_device;
static unsigned int lookup_calls,lookup_gets,lookup_puts,mmio_reads,mmio_writes;
#ifndef NV_RS_PCI_MOCK_MMIO_DWORDS
#define NV_RS_PCI_MOCK_MMIO_DWORDS 1024
#endif
static u32 mmio[NV_RS_PCI_MOCK_MMIO_DWORDS],config_space[1024];
#define SZ_1M (1U << 20)
#define PAGE_SIZE 4096
static int corrupt_bulk_read;
static void memset_io(void *address, int byte, size_t len)
{
    assert(address == (void *)mmio && len <= sizeof(mmio));
    memset(address, byte, len);
}
static void memcpy_fromio(void *dest, const void *address, size_t len)
{
    assert((const char *)address >= (const char *)mmio &&
           (const char *)address + len <= (const char *)mmio + sizeof(mmio));
    memcpy(dest, address, len);
    if (corrupt_bulk_read && (const char *)address + len == (const char *)mmio + sizeof(mmio))
        ((unsigned char *)dest)[len - 1] ^= 1;
}
static void *memchr_inv(const void *src, int byte, size_t len)
{
    const unsigned char *p = src;
    for (size_t i = 0; i < len; ++i)
        if (p[i] != (unsigned char)byte) return (void *)(p + i);
    return NULL;
}
static unsigned int config_reads;
static int config_read_error;
#define WARN_ON_ONCE(v) ((v)?(++warnings,true):false)
static void *kzalloc(size_t n,int flags){(void)flags;if(fail_at==1)return NULL;void*p=calloc(1,n);if(p)allocations++;return p;}
static void kfree(void*p){if(p){allocations--;free(p);}}
static struct pci_dev*pci_dev_get(struct pci_dev*p){p->references++;return p;}
static void pci_dev_put(struct pci_dev*p){assert(p->references>1);p->references--;if(p==lookup_device)lookup_puts++;}
static struct pci_dev*pci_get_domain_bus_and_slot(int domain,unsigned int bus,unsigned int devfn){
 assert(domain>=0&&bus<=255&&devfn<=255);lookup_calls++;
 if(!lookup_device || lookup_device->domain!=(unsigned int)domain || lookup_device->bus!=bus || PCI_DEVFN(lookup_device->slot,lookup_device->function)!=devfn)return NULL;
 lookup_gets++;return pci_dev_get(lookup_device);
}
static int pci_read_config_dword(struct pci_dev*p,unsigned int offset,u32*value){
 assert(p==lookup_device&&offset<=0xffc&&!(offset&3));config_reads++;
 *value=config_read_error?UINT32_MAX:config_space[offset/4];return config_read_error;
}
static unsigned long pci_resource_flags(struct pci_dev*p,int bar){(void)bar;return p->flags;}
static resource_size_t pci_resource_start(struct pci_dev*p,int bar){(void)bar;return p->start;}
static resource_size_t pci_resource_len(struct pci_dev*p,int bar){(void)bar;return p->length;}
static int pci_enable_device_mem(struct pci_dev*p){if(fail_at==2)return -EIO;p->enables++;return 0;}
static void pci_disable_device(struct pci_dev*p){assert(p->enables);p->enables--;}
static int pci_request_region(struct pci_dev*p,int bar,const char*name){(void)bar;(void)name;if(fail_at==3||p->region)return -EBUSY;p->region=1;return 0;}
static void pci_release_region(struct pci_dev*p,int bar){(void)bar;assert(p->region);p->region=0;}
static void*pci_iomap(struct pci_dev*p,int bar,int length){(void)bar;(void)length;if(fail_at==4)return NULL;p->mappings++;return mmio;}
/* A partial mapping of one BAR; the mock has a single window. */
static void*pci_iomap_range(struct pci_dev*p,int bar,unsigned long offset,unsigned long length){(void)offset;return pci_iomap(p,bar,(int)length);}
static void pci_iounmap(struct pci_dev*p,void*mem){assert(mem==mmio&&p->mappings);p->mappings--;}
static int dma_set_mask_and_coherent(struct device*d,u64 mask){if(fail_at==5)return -EIO;d->coherent_dma_mask=d->mask=mask;return 0;}
static int dma_set_mask(struct device *d,u64 mask){if(fail_at==6)return -EIO;d->mask=mask;return 0;}
static bool pci_dev_is_disconnected(struct pci_dev*p){return p->disconnected;}
static void pci_set_master(struct pci_dev*p){p->master=true;}
static void pci_clear_master(struct pci_dev*p){p->master=false;}
#ifdef NV_RS_PCI_MOCK_FALCON
static u32 nv_rs_fixture_mmio_read(const u32 *address);
#endif
static u32 readl(const void *address)
{
    mmio_reads++;
    assert(address >= (void *)mmio && (const char *)address < (const char *)mmio + sizeof mmio);
#ifdef NV_RS_PCI_MOCK_FALCON
    return nv_rs_fixture_mmio_read(address);
#else
    return *(const u32 *)address;
#endif
}
static void writel(u32 value,void*address){mmio_writes++;assert(address>=(void*)mmio&&(char*)address<(char*)mmio+sizeof mmio);*(u32*)address=value;}
