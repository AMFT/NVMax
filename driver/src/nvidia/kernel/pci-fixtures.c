#define NV_RS_PCI_HOST_FIXTURE
#include "../../../kernel-open/nvidia/pci_adapter.c"
#include "../../../kernel-open/nvidia/pci_driver.h"
#include "../../../kernel-open/nvidia/gm107_capacity.h"
#include "../../../kernel-open/nvidia/gm107_clock_snapshot.h"
#include <stdio.h>
static struct pci_driver own={"nvidia_rs"},other={"nvidia"};
static unsigned int checks;
#define CHECK(v) do{assert(v);checks++;}while(0)
static struct pci_dev initial(void){struct pci_dev p={0};p.driver=&own;p.vendor=0x10de;p.class=0x030200;p.references=1;p.start=0x100000;p.length=sizeof mmio;p.flags=IORESOURCE_MEM;return p;}
static void clean(struct pci_dev*p){CHECK(p->references==1&&p->enables==0&&p->region==0&&p->mappings==0&&allocations==0);}
static void check_m10_probe_modes(void)
{
    CHECK(nv_rs_is_gm107_boot_id(0x117000a1));
    CHECK(!nv_rs_is_gm107_boot_id(0x118000a1));
    CHECK(!nv_rs_is_gm107_boot_id(0xffffffff));
    CHECK(!nv_rs_is_gm107_boot_id(0));
    for (int inventory = 0; inventory <= 1; inventory++) {
        for (int runtime = 0; runtime <= 1; runtime++) {
            enum nv_rs_probe_mode expected = inventory && !runtime
                ? NV_RS_PROBE_M10_INVENTORY : NV_RS_PROBE_M10_UNSUPPORTED;
            CHECK(nv_rs_choose_probe_mode(0x10de, 0x13bd, inventory, runtime) == expected);
            CHECK(nv_rs_choose_probe_mode(0x10de, 0x1b38, inventory, runtime) == NV_RS_PROBE_NORMAL);
            CHECK(nv_rs_choose_probe_mode(0x1234, 0x13bd, inventory, runtime) == NV_RS_PROBE_NORMAL);
        }
    }
}

struct bank_fixture {
    unsigned int fbps, fbpas, disabled, sizes[32], touched;
};

static unsigned int bank_read(void *context, unsigned int offset)
{
    struct bank_fixture *fixture = context;
    if (offset == NV_RS_GM107_FBP_COUNT) return fixture->fbps;
    if (offset == NV_RS_GM107_FBPA_COUNT) return fixture->fbpas;
    if (offset == NV_RS_GM107_FBPA_DISABLED) return fixture->disabled;
    for (unsigned int n = 0; n < fixture->fbpas && n < 32; ++n) {
        if (offset == NV_RS_GM107_FBPA_MIB(n)) {
            CHECK(!(fixture->disabled & (1U << n)));
            CHECK(offset + 4 <= NV_RS_GM107_CAP_MAP_BYTES);
            fixture->touched |= 1U << n;
            return fixture->sizes[n];
        }
    }
    assert(0 && "unexpected capacity register");
    return 0;
}

static void check_m10_memory_probe(void)
{
    struct bank_fixture f = { .fbps=2, .fbpas=4, .sizes={2048,2048,2048,2048} };
    struct nv_rs_gm107_capacity r = {0};
    CHECK(nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 15);
    CHECK(r.physical_mib == 8192 && r.common_mib == 8192 && r.active_fbpas == 4);
    f.disabled = 2; f.touched = 0;
    CHECK(nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 13);
    CHECK(r.physical_mib == 6144 && r.common_mib == 4096 && r.active_fbps == 2);
    f.disabled = 3;
    CHECK(nv_rs_gm107_capacity(&f, bank_read, &r) && r.active_fbps == 1 && r.common_mib == 4096);
    f.disabled = ~0U; f.touched = 0;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 0);
    f.fbpas = 3;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 0);
    f.fbpas = 33;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 0);
    f.fbps = 0;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 0);
    f.fbps = 1; f.fbpas = 32; f.disabled = 0x7fffffff; f.sizes[31] = 8192;
    CHECK(nv_rs_gm107_capacity(&f, bank_read, &r) && f.touched == 0x80000000U);
    f.sizes[31] = 0xbadf3000U; /* reported by both real T620 devices */
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r));
    f.fbpas = 2; f.disabled = 0; f.sizes[0] = 4096; f.sizes[1] = 4097;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r));
    f.fbpas = 32; f.disabled = 0x7fffffff; f.sizes[31] = ~0U;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r));
    f.sizes[31] = 0;
    CHECK(!nv_rs_gm107_capacity(&f, bank_read, &r));
}

struct clock_fixture { unsigned int offset, altered; };
static unsigned int clock_read(void *ctx, unsigned int offset)
{
    struct clock_fixture *f = ctx;
    CHECK(offset+4 <= NV_RS_GM107_CLOCK_MAP_BYTES && !(offset & 3));
    if (offset == f->offset) return f->altered;
    switch (offset) {
    case 0x101000: return 1U << 22;
    case 0x137100: return 1;
    case 0x137120: case 0x137320: return 0;
    case 0x137000: case 0x132020: case 0x132000: return 1;
    case 0x137004: return (1U<<16) | (40U<<8) | 1;
    case 0x132024: return (1U<<16) | (96U<<8) | 1;
    case 0x132030: return 0xf000U<<16;
    case 0x132004: return (2U<<8) | 1;
    case 0x137250: return 0;
    case 0x1373f4: return 1;
    case 0x137160: return 2;
    default: CHECK(0); return 0;
    }
}
static void check_clock_snapshot(void)
{
    struct clock_fixture f={0};
    struct nv_rs_clock_snapshot c={0};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c));
    CHECK(c.crystal_khz==27000 && c.gpc_khz==1080000 && c.memory_pll_khz==2592000);
    f=(struct clock_fixture){0x1373f4,2};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c) && c.memory_pll_khz==5184000);
    f=(struct clock_fixture){0x137100,0};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c) && c.gpc_khz==100000);
    f=(struct clock_fixture){0x137250,0x80000200};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c) && c.gpc_khz==540000);
    f=(struct clock_fixture){0x132024,0};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c) && !c.memory_pll_khz);
    f=(struct clock_fixture){0x137004,0xbadf3000};
    CHECK(nv_rs_gm107_clock_snapshot(&f,clock_read,&c) && !c.gpc_khz);
    f=(struct clock_fixture){0x101000,~0U};
    CHECK(!nv_rs_gm107_clock_snapshot(&f,clock_read,&c));
}

int main(void){
 check_clock_snapshot();
 check_m10_probe_modes();
 check_m10_memory_probe();
 struct pci_dev p=initial();struct nv_rs_pci *lease=(void*)1;current=&p;(void)current;
 p.driver=&other;CHECK(nv_rs_pci_open(&p,&lease)==-EPERM&&lease==NULL);clean(&p);
 p=initial();p.class=0x030100;CHECK(nv_rs_pci_open(&p,&lease)==-ENODEV);clean(&p);
 p=initial();p.length=0xa00;CHECK(nv_rs_pci_open(&p,&lease)==-ENXIO);clean(&p);
 for(fail_at=1;fail_at<=5;fail_at++){p=initial();lease=(void*)1;CHECK(nv_rs_pci_open(&p,&lease)!=0&&lease==NULL);clean(&p);}fail_at=0;
 p=initial();p.device=0x13bd;p.subsystem_vendor=0x10de;p.subsystem_device=0x1160;
 CHECK(!nv_rs_pci_open(&p,&lease));
 CHECK(p.dev.mask==DMA_BIT_MASK(40)&&p.dev.coherent_dma_mask==DMA_BIT_MASK(32));
 CHECK(!nv_rs_pci_dma_acquire(lease,32)&&!nv_rs_pci_dma_acquire_scoped(lease,40));
 CHECK(p.dev.mask==DMA_BIT_MASK(40)&&p.dev.coherent_dma_mask==DMA_BIT_MASK(32));
 nv_rs_pci_dma_release(lease);nv_rs_pci_dma_release(lease);
 CHECK(nv_rs_pci_negotiate_dma(lease,48)==-ERANGE);
 nv_rs_pci_put(lease);clean(&p);
 fail_at=6;CHECK(!nv_rs_pci_open(&p,&lease));CHECK(p.dev.mask==DMA_BIT_MASK(32));
 nv_rs_pci_put(lease);clean(&p);fail_at=0;
 p=initial();CHECK(!nv_rs_pci_open(&p,&lease));CHECK(p.references==2&&p.region&&p.enables==1&&p.mappings==1);CHECK(p.dev.mask==UINT32_MAX);
 CHECK(nv_rs_pci_bar1_clear_userd(lease, sizeof mmio) == -ENODEV);
 CHECK(nv_rs_pci_bar1_map(lease, 0, sizeof mmio) == 0);
 memset(mmio, 0xa5, sizeof mmio);
 CHECK(nv_rs_pci_bar1_clear_userd(lease, 512) == -EINVAL && mmio[0] == 0xa5a5a5a5);
 CHECK(nv_rs_pci_bar1_clear_userd(lease, sizeof mmio) == 0);
 CHECK(!memchr_inv(mmio, 0, sizeof mmio));
 corrupt_bulk_read = 1;
 CHECK(nv_rs_pci_bar1_clear_userd(lease, sizeof mmio) == -EIO);
 corrupt_bulk_read = 0;
 nv_rs_pci_bar1_unmap(lease);
 struct pci_dev second=initial();
 struct nv_rs_pci *second_lease=NULL;
 CHECK(!nv_rs_pci_open(&second,&second_lease));
 unsigned long first_flags=nv_rs_pci_timer_irq_lock(lease);
 CHECK(lease->timer_irq.held&&!second_lease->timer_irq.held);
 unsigned long fifo_flags=nv_rs_pci_fifo_irq_lock(lease);
 CHECK(lease->fifo_irq.held&&!second_lease->fifo_irq.held);
 nv_rs_pci_fifo_irq_unlock(lease,fifo_flags);
 CHECK(!lease->fifo_irq.held&&lease->timer_irq.held);
 unsigned long second_flags=nv_rs_pci_timer_irq_lock(second_lease);
 nv_rs_pci_timer_irq_unlock(lease,first_flags);
 CHECK(!lease->timer_irq.held&&second_lease->timer_irq.held);
 nv_rs_pci_timer_irq_unlock(second_lease,second_flags);
 CHECK(!second_lease->timer_irq.held);
 nv_rs_pci_put(second_lease);
 CHECK(second.references==1&&!second.enables&&!second.region&&!second.mappings&&allocations==1);
 u64 mapped=1,physical=2,extent=3;
 CHECK(!nv_rs_pci_bar0_info(lease,&mapped,&physical,&extent));
 CHECK(mapped==(u64)(unsigned long)mmio&&physical==p.start&&extent==p.length);
 CHECK(mmio_reads==0&&mmio_writes==0);
 CHECK(nv_rs_pci_bar0_info(lease,NULL,&physical,&extent)==-EINVAL);
 CHECK(nv_rs_pci_bar0_info(NULL,&mapped,&physical,&extent)==-EINVAL);
 p.disconnected=true;CHECK(nv_rs_pci_bar0_info(lease,&mapped,&physical,&extent)==-ENODEV);p.disconnected=false;
 /* Lookup never acquires resources or changes another driver's device. */
 struct pci_dev target=initial();target.driver=&other;target.domain=0x12345;target.bus=255;target.slot=31;target.function=7;lookup_device=&target;
 bool present=true;unsigned int queries=lookup_calls;
 CHECK(!nv_rs_pci_function_present(lease,target.domain,target.bus,target.slot,target.function,&present)&&present);
 CHECK(target.references==1&&lookup_gets==1&&lookup_puts==1&&target.enables==0&&target.region==0&&target.mappings==0&&target.driver==&other);
 CHECK(mmio_reads==0&&mmio_writes==0);
 CHECK(!nv_rs_pci_function_present(lease,target.domain,target.bus,target.slot,6,&present)&&!present);CHECK(lookup_calls==queries+2&&lookup_gets==1&&lookup_puts==1);
 target.disconnected=true;CHECK(!nv_rs_pci_function_present(lease,target.domain,target.bus,target.slot,target.function,&present)&&!present);CHECK(target.references==1&&lookup_gets==lookup_puts);target.disconnected=false;
 queries=lookup_calls;
 const u32 bad[][4]={{0x80000000u,0,0,0},{UINT32_MAX,0,0,0},{0,256,0,0},{0,0,32,0},{0,0,0,8}};
 for(unsigned int i=0;i<sizeof bad/sizeof bad[0];i++){present=true;CHECK(nv_rs_pci_function_present(lease,bad[i][0],bad[i][1],bad[i][2],bad[i][3],&present)==-EINVAL&&!present);}
 CHECK(lookup_calls==queries);CHECK(nv_rs_pci_function_present(lease,0,0,0,0,NULL)==-EINVAL);CHECK(nv_rs_pci_function_present(NULL,0,0,0,0,&present)==-EINVAL&&!present);
 target.domain=INT_MAX;CHECK(!nv_rs_pci_function_present(lease,target.domain,target.bus,target.slot,target.function,&present)&&present);CHECK(target.references==1&&lookup_gets==lookup_puts);
 /* Config reads are separate from presence and preserve absent/error values. */
 u32 cfg=0;config_space[0xffc/4]=UINT32_MAX;
 CHECK(!nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,target.function,0xffc,&cfg)&&cfg==UINT32_MAX);
 CHECK(target.references==1&&lookup_gets==lookup_puts&&config_reads==1);
 cfg=123;CHECK(nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,6,0,&cfg)==-ENOENT&&cfg==0);
 target.disconnected=true;cfg=123;CHECK(nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,target.function,0,&cfg)==-ENODEV&&cfg==0);target.disconnected=false;
 config_read_error=0x86;cfg=123;CHECK(nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,target.function,0,&cfg)==-EIO&&cfg==0);config_read_error=0;
 CHECK(target.references==1&&lookup_gets==lookup_puts);
 queries=lookup_calls;CHECK(nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,target.function,1,&cfg)==-EINVAL);CHECK(nv_rs_pci_read_config32(lease,target.domain,target.bus,target.slot,target.function,0x1000,&cfg)==-ERANGE);
 for(unsigned int i=0;i<sizeof bad/sizeof bad[0];i++)CHECK(nv_rs_pci_read_config32(lease,bad[i][0],bad[i][1],bad[i][2],bad[i][3],0,&cfg)==-EINVAL);
 CHECK(lookup_calls==queries);CHECK(nv_rs_pci_read_config32(lease,0,0,0,0,0,NULL)==-EINVAL);
 CHECK(!mmio_reads&&!mmio_writes&&target.enables==0&&target.region==0&&target.mappings==0);
 /* Looking up our own owned device balances its extra temporary reference too. */
 lookup_device=&p;CHECK(!nv_rs_pci_function_present(lease,0,0,0,0,&present)&&present);CHECK(p.references==2);
 lookup_device=NULL;
 u32 v=0xabcdef;CHECK(nv_rs_pci_read32(lease,1,&v)==-EINVAL&&v==0xabcdef);CHECK(nv_rs_pci_read32(lease,sizeof mmio,&v)==-ERANGE);
 CHECK(!nv_rs_pci_write32(lease,4,0x12345678));CHECK(!nv_rs_pci_read32(lease,4,&v)&&v==0x12345678);CHECK(!nv_rs_pci_flush32(lease,4,&v));
 CHECK(!nv_rs_pci_dma_acquire(lease,48));CHECK(!nv_rs_pci_dma_acquire(lease,48));CHECK(nv_rs_pci_negotiate_dma(lease,32)==-EBUSY);CHECK(nv_rs_pci_dma_acquire(lease,32)==-EBUSY);CHECK(p.dev.mask==((1ULL<<48)-1));
 nv_rs_pci_dma_release(lease);CHECK(nv_rs_pci_negotiate_dma(lease,32)==-EBUSY);nv_rs_pci_dma_release(lease);CHECK(!nv_rs_pci_negotiate_dma(lease,32));
 CHECK(!nv_rs_pci_dma_acquire_scoped(lease,40));CHECK(p.dev.mask==DMA_BIT_MASK(40));
 CHECK(!nv_rs_pci_dma_acquire(lease,40));nv_rs_pci_dma_release(lease);CHECK(p.dev.mask==DMA_BIT_MASK(40));
 nv_rs_pci_dma_release(lease);CHECK(p.dev.mask==DMA_BIT_MASK(32));
 CHECK(!nv_rs_pci_dma_acquire(lease,32));CHECK(!nv_rs_pci_dma_acquire_scoped(lease,40));
 CHECK(p.dev.mask==DMA_BIT_MASK(32));nv_rs_pci_dma_release(lease);nv_rs_pci_dma_release(lease);
 CHECK(nv_rs_pci_negotiate_dma(lease,0)==-EINVAL);CHECK(nv_rs_pci_negotiate_dma(lease,65)==-EINVAL);
 CHECK(!nv_rs_pci_bus_master(lease,true)&&p.master);CHECK(nv_rs_pci_get(lease));nv_rs_pci_mark_removed(lease);CHECK(nv_rs_pci_is_removed(lease));CHECK(nv_rs_pci_read32(lease,0,&v)==-ENODEV);CHECK(nv_rs_pci_write32(lease,0,0)==-ENODEV);CHECK(nv_rs_pci_dma_acquire(lease,32)==-ENODEV);CHECK(nv_rs_pci_bus_master(lease,true)==-ENODEV);
 queries=lookup_calls;present=true;CHECK(nv_rs_pci_function_present(lease,0,0,0,0,&present)==-ENODEV&&!present&&lookup_calls==queries);
 mapped=11;physical=22;extent=33;CHECK(nv_rs_pci_bar0_info(lease,&mapped,&physical,&extent)==-ENODEV);
 CHECK(mapped==11&&physical==22&&extent==33);
 nv_rs_pci_put(lease);CHECK(p.references==2&&p.region==1);nv_rs_pci_put(lease);clean(&p);CHECK(!p.master);CHECK(warnings==0);
 printf("{\"production_pci_mock_checks\":%u,\"physical_device_access\":false}\n",checks);return 0;
}
