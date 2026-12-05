#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/mman.h>
#include <unistd.h>

#include <string.h>

/* Inspect only the synthetic workload's three expected client-owned RM mappings. */
static int client_region(unsigned long base, unsigned long length) {
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) return 0;
    char line[512], perms[5];
    unsigned long lo, hi;
    int found = 0;
    while (fgets(line, sizeof line, maps))
        if (sscanf(line,"%lx-%lx %4s",&lo,&hi,perms)==3 &&
            lo==base && hi==base+length && strcmp(perms,"rw-s")==0 &&
            strstr(line,"/dev/nvidiactl")) { found=1; break; }
    fclose(maps);
    return found;
}

/* Identity-check addition (2026-12-04, per MiniMax.md 4I).
 *
 * Enumerate every /dev/nvidiactl mapping the client actually holds, instead of
 * guessing a USERD virtual address. Bounded: extent and permissions for every
 * mapping, plus the first 16 words of any mapping of exactly 1 MiB (the size the
 * stock GM107 USERD slab occupies -- 256 pages of 4 KiB, per correlate.py).
 *
 * Reads only memory this process already has mapped. No BAR is opened, no
 * aperture is touched, no register is read here.
 */
static void mappings_dump(const char *phase) {
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) return;
    char line[512], perms[5];
    unsigned long lo, hi;
    unsigned index = 0;
    while (fgets(line, sizeof line, maps)) {
        if (!strstr(line, "/dev/nvidiactl")) continue;
        if (sscanf(line, "%lx-%lx %4s", &lo, &hi, perms) != 3) continue;
        fprintf(stderr, "MAP %s idx=%u lo=%lx hi=%lx size=%lx perms=%s\n",
                phase, index, lo, hi, hi - lo, perms);
        if (hi - lo == 0x100000ull && strcmp(perms, "rw-s") == 0) {
            /* Candidate USERD slab. Bounded prefix only. */
            volatile const uint32_t *p = (volatile const uint32_t *)lo;
            fprintf(stderr, "MAPW %s idx=%u", phase, index);
            for (unsigned w = 0; w < 16; w++) fprintf(stderr, " %08x", p[w]);
            fputc('\n', stderr);
        }
        index++;
    }
    fclose(maps);
}

static void queues(const char *phase) {
    const uintptr_t ring=0x200000000ULL, pb=0x200180000ULL, sem=0x202580000ULL;
    if (!client_region(sem,0x100000)) return;
    fprintf(stderr,"SEM %s ff70=%08x fff0=%08x\n",phase,
        *(volatile const uint32_t *)(sem+0xff70),*(volatile const uint32_t *)(sem+0xfff0));
    if (strcmp(phase,"after_context") || !client_region(ring,0x180000) ||
        !client_region(pb,0x2400000)) return;
    for(unsigned ch=0; ch<12; ch++) {
        volatile const uint32_t *gp=(void *)(ring+ch*0x20000);
        for(unsigned idx=0;idx<100;idx++) {
            uint32_t lo=gp[2*idx],hi=gp[2*idx+1];
            uint64_t addr=((uint64_t)(hi&255)<<32)|(lo&~3u);
            unsigned words=(hi>>10)&0x1fffff;
            if (!words || words>2048 || addr<pb || addr>sem-4ull*words) continue;
            fprintf(stderr,"PB %u %u %llx",ch,idx,(unsigned long long)addr);
            volatile const uint32_t *p=(void *)(uintptr_t)addr;
            for(unsigned j=0;j<words;j++) fprintf(stderr," %08x",p[j]);
            fputc('\n',stderr);
        }
    }
}

static void sample(const char *phase) {
    static volatile uint32_t *bar;
    static int config = -1;
    if (!bar) {
        int fd = open("/sys/bus/pci/devices/0000:01:00.0/resource0", O_RDONLY|O_SYNC);
        if (fd >= 0) {
            void *p = mmap(NULL, 0x510000, PROT_READ, MAP_SHARED, fd, 0);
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
            const unsigned off[] = {0x400500,0x400100,0x40013c,0x400700,0x400704,0x400708,0x409b00,0x2640,0x418880,0x418890,0x418894,0x4188b4,0x4188b8,0x4188ac,0x408850,0x408958,0x400124,0x409c24,0x503018,0x500910,0x500914,0x500918,0x418980,0x41bfd4};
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
            for(unsigned i=0;i<sizeof offsets/sizeof offsets[0];i++) words[i]=bar[(base+offsets[i])/4];
            const uint32_t last = bar[(base+0x120)/4];
            fprintf(stderr," unit%u channel=%08x put=%08x get=%08x fetch=%08x channel_end=%08x",u,first,put,get,fetch,last);
            for(unsigned i=0;i<sizeof offsets/sizeof offsets[0];i++) fprintf(stderr," r%02x=%08x",offsets[i],words[i]);
        }
    } else fprintf(stderr," bar_unavailable");
    fputc('\n',stderr);
    queues(phase);
    mappings_dump(phase);
    int marker=open("/sys/kernel/tracing/trace_marker", O_WRONLY);
    if (marker>=0) {dprintf(marker,"STOCK_PHASE_%s",phase);close(marker);}
}
/* Identity-capture banner (MiniMax.md 4I.0k).
 *
 * Proves which shared object was actually preloaded, and that its constructor
 * ran. The previous capture recorded a sampler digest for a file the guest
 * never loaded (MiniMax.md 4I.0j, Defect A), so the loaded path is printed by
 * the object itself instead of being inferred from the runner's variables.
 *
 * Reads only this process's own /proc/self/maps. No BAR, no register, no
 * aperture and no device node is touched, so nothing is read before cuInit
 * beyond the mapping table this process already owns.
 */
__attribute__((constructor))
static void identity_sampler_banner(void) {
    char line[512];
    const char *path = "unknown";
    FILE *maps = fopen("/proc/self/maps", "r");
    if (maps) {
        const unsigned long self = (unsigned long)(uintptr_t)&identity_sampler_banner;
        while (fgets(line, sizeof line, maps)) {
            unsigned long lo = 0, hi = 0;
            if (sscanf(line, "%lx-%lx", &lo, &hi) != 2) continue;
            if (self < lo || self >= hi) continue;
            char *slash = strchr(line, '/');
            if (slash) {
                char *newline = strchr(slash, '\n');
                if (newline) *newline = '\0';
                path = slash;
            }
            break;
        }
        fclose(maps);
    }
    fprintf(stderr, "IDENTITY_SAMPLER path=%s build=identity-2026-12-05\n", path);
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
