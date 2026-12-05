/* Observe both guest M10s while one child program exercises its private buffers. */
#include <dlfcn.h>
#include <errno.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_C 75
#define MAX_SECONDS 45

typedef int (*init_fn)(void);
typedef int (*device_fn)(const char *, void **);
typedef int (*temp_fn)(void *,unsigned,unsigned *);
typedef int (*query_fn)(void *,unsigned *);

struct nvml {
    void *lib, *gpus[2];
    int count;
    init_fn shutdown;
    temp_fn temp,clock;
    query_fn power,limit,gen,width;
};

static int setup(struct nvml *n, char **bdfs) {
    n->lib=dlopen("libnvidia-ml.so.1",RTLD_NOW|RTLD_LOCAL);
    if (!n->lib) return 1;
    init_fn init=(init_fn)dlsym(n->lib,"nvmlInit_v2");
    device_fn get=(device_fn)dlsym(n->lib,"nvmlDeviceGetHandleByPciBusId_v2");
    n->shutdown=(init_fn)dlsym(n->lib,"nvmlShutdown");
    n->temp=(temp_fn)dlsym(n->lib,"nvmlDeviceGetTemperature");
    n->clock=(temp_fn)dlsym(n->lib,"nvmlDeviceGetClockInfo");
    n->power=(query_fn)dlsym(n->lib,"nvmlDeviceGetPowerUsage");
    n->limit=(query_fn)dlsym(n->lib,"nvmlDeviceGetEnforcedPowerLimit");
    n->gen=(query_fn)dlsym(n->lib,"nvmlDeviceGetCurrPcieLinkGeneration");
    n->width=(query_fn)dlsym(n->lib,"nvmlDeviceGetCurrPcieLinkWidth");
    if (!init || !get || !n->shutdown || !n->temp || !n->power || !n->limit ||
        !n->gen || !n->width || init()) return 1;
    for (int i=0;i<n->count;i++) if (get(bdfs[i],&n->gpus[i])) return 1;
    return 0;
}

static double now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC,&t)) return -1;
    return (double)t.tv_sec+(double)t.tv_nsec/1.0e9;
}

static int sample(struct nvml *n, char **bdf, const char *stage, int idx, double elapsed) {
    int bad=0;
    for (int i=0;i<n->count;i++) {
        unsigned temp=0,cap=0,watts=0,gen=0,width=0,gfx=0,mem=0;
        if(n->temp(n->gpus[i],0,&temp) || n->limit(n->gpus[i],&cap)) {
            fprintf(stderr,"NVR|SENSOR_ERROR|%s\n",bdf[i]); bad=1; continue;
        }
        n->power(n->gpus[i],&watts);
        n->gen(n->gpus[i],&gen); n->width(n->gpus[i],&width);
        if (n->clock) {n->clock(n->gpus[i],0,&gfx);n->clock(n->gpus[i],2,&mem);}
        printf("NVR|SENSOR|%s|%d|%s|ms=%.0f c=%u cap_mw=%u power_mw=%u pcie_gen=%u pcie_width=%u graphics_mhz=%u memory_mhz=%u\n",
               stage,idx,bdf[i],1000*elapsed,temp,cap,watts,gen,width,gfx,mem);
        if (temp>=MAX_C || cap!=53000) bad=1;
    }
    fflush(stdout);
    return bad;
}

int main(int argc,char **argv) {
    if (argc<5 || !strcmp(argv[1],argv[2]) || strcmp(argv[3],"/helper") ||
        (strcmp(argv[4],"stream") && strcmp(argv[4],"egl-activation"))) return 2;
    struct nvml n={0};
    n.count = !strcmp(argv[2],"--local-only") ? 1 : 2;
    if (setup(&n,argv+1)) {fputs("NVR|GUARD|NVML setup failed\n",stderr);return 1;}
    const double start=now();
    if (start<0 || sample(&n,argv+1,"before",0,0)) {fputs("NVR|GUARD|stopped\n",stderr);return 1;}
    pid_t child=fork();
    if (child<0) {perror("fork");return 1;}
    if (!child) {
        if (setpgid(0,0)) _exit(2);
        execv(argv[3],argv+3);_exit(127);
    }
    if (setpgid(child,child) && errno!=EACCES && errno!=ESRCH) {kill(child,SIGKILL); waitpid(child,NULL,0);return 1;}
    int status=0,idx=0,abort=0;
    struct timespec delay={0,200000000};
    for (;;) {
        pid_t state=waitpid(child,&status,WNOHANG);
        if (state==child) break;
        if ((state<0 && errno!=EINTR) || now()-start>MAX_SECONDS ||
            sample(&n,argv+1,"during",++idx,now()-start)) {
            abort=1;kill(-child,SIGKILL);
            while (waitpid(child,&status,0)<0 && errno==EINTR) {}
            break;
        }
        nanosleep(&delay,NULL);
    }
    if (sample(&n,argv+1,"after",idx+1,now()-start)) abort=1;
    n.shutdown(); dlclose(n.lib);
    if (abort) {fputs("NVR|GUARD|stopped\n",stderr);return 1;}
    return WIFEXITED(status)?WEXITSTATUS(status):1;
}
