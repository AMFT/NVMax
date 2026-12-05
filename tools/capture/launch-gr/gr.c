#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/mman.h>
#include <unistd.h>

static void sample(const char *phase) {
    static volatile uint32_t *bar;
    static int config = -1;
    if (!bar) {
        int fd = open("/sys/bus/pci/devices/0000:01:00.0/resource0", O_RDONLY|O_SYNC);
        if (fd >= 0) {
            void *p = mmap(NULL, 0x40a000, PROT_READ, MAP_SHARED, fd, 0);
            if (p != MAP_FAILED) bar=p;
            close(fd);
        }
        if (config < 0) config=open("/sys/bus/pci/devices/0000:01:00.0/config", O_RDONLY);
    }
    uint16_t cmd=0;
    int ok=pread(config,&cmd,sizeof cmd,4)==sizeof cmd;
    fprintf(stderr,"STOCK phase=%s command_ok=%d command=%04x",phase,ok,cmd);
    if (bar) {
        uint32_t flush=bar[0x100c10/4];
        fprintf(stderr," flush=%08x",flush);
        if (!__builtin_strcmp(phase, "after_context") || !__builtin_strcmp(phase, "after_launch")) {
            const unsigned off[] = {0x400500,0x400100,0x40013c,0x400700,0x400704,0x400708,0x409b00,0x2640};
            for(unsigned i=0;i<sizeof off/sizeof off[0];i++) fprintf(stderr," gr%x=%08x",off[i],bar[off[i]/4]);
        }
        for (unsigned u=0;u<2;u++) {
            const unsigned base = 0x40000 + u*0x2000;
            const uint32_t first = bar[(base+0x120)/4];
            const uint32_t put = bar[base/4];
            const uint32_t get = bar[(base+0x14)/4];
            const uint32_t fetch = bar[(base+0x50)/4];
            const unsigned offsets[] = {0x18,0x1c,0x54,0x58,0x5c,0x60,0x84,0x88,0xc0,0xc4,0x30,0x38,0x3c,0x40,0x44};
            uint32_t words[sizeof offsets / sizeof offsets[0]];
            for(unsigned i=0;i<sizeof offsets / sizeof offsets[0];i++) words[i]=bar[(base+offsets[i])/4];
            const uint32_t last = bar[(base+0x120)/4];
            fprintf(stderr," unit%u channel=%08x put=%08x get=%08x fetch=%08x channel_end=%08x",u,first,put,get,fetch,last);
            for(unsigned i=0;i<sizeof offsets / sizeof offsets[0];i++) fprintf(stderr," r%02x=%08x",offsets[i],words[i]);
        }
    } else fprintf(stderr," bar_unavailable");
    fputc('\n',stderr);
    int marker=open("/sys/kernel/tracing/trace_marker", O_WRONLY);
    if (marker>=0) {dprintf(marker,"STOCK_PHASE_%s",phase);close(marker);}
}
int cuCtxCreate_v2(void **ctx,unsigned flags,int dev) {
    int (*fn)(void**,unsigned,int)=dlsym(RTLD_NEXT,"cuCtxCreate_v2");
    int rc=fn(ctx,flags,dev); if (!rc) sample("after_context");return rc;
}
int cuCtxSynchronize(void) {
    int (*fn)(void)=dlsym(RTLD_NEXT,"cuCtxSynchronize");
    sample("before_sync");int rc=fn();sample("after_sync");return rc;
}
int cuMemcpyDtoH_v2(void *dst,uint64_t src,size_t size) {
    int (*fn)(void*,uint64_t,size_t)=dlsym(RTLD_NEXT,"cuMemcpyDtoH_v2");
    int rc=fn(dst,src,size);sample("after_download");return rc;
}
int cuLaunchKernel(void *func,unsigned gx,unsigned gy,unsigned gz,unsigned bx,unsigned by,unsigned bz,unsigned shared,void *stream,void **params,void **extra) {
    int (*fn)(void*,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,void*,void**,void**)=dlsym(RTLD_NEXT,"cuLaunchKernel");
    sample("before_launch");
    int rc=fn(func,gx,gy,gz,bx,by,bz,shared,stream,params,extra);
    sample("after_launch");
    return rc;
}
