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
