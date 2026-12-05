/*
 * Paired flush/bus-master sampler, guarded variant of
 * coordinator/stock-flush-comparison/sample.c (Claude, 2026-12-04).
 *
 * Same hooks, same API boundaries, same registers and the same line prefix and
 * field order as the stock sampler, so the stock summarize.py still parses it:
 *
 *   STOCK phase=<p> command_ok=<0|1> command=<hex16> flush=<hex32>
 *         unit0=<a>/<g>/<b> unit1=<a>/<g>/<b>
 *
 * Appended fields (ignored by the stock regexes):
 *   t_us=<CLOCK_MONOTONIC us> bar=<ok|unavailable|skipped_mem_off|
 *   skipped_command_unknown> faults=<n> driver=<bound driver name>
 *
 * Guards that the stock sampler does not have:
 *   - BAR0 is read only when the config read succeeded and memory decode
 *     (PCI_COMMAND bit 1) is on. Otherwise no BAR access is made.
 *   - Every BAR0 read runs under a per-thread SIGBUS/SIGSEGV guard. A faulting
 *     read prints "fault" in place of the value and is counted; the client
 *     keeps running. Faults in other threads go to the previous handler.
 *   - Values are printed raw; 0xffffffff and 0xbadXXXXX are classified by the
 *     summarizer, not hidden here.
 * Optional: PAIRED_SAMPLE_START=1 adds a "process_start" sample from a
 * constructor, before cuInit (the value the client inherits).
 * PAIRED_SAMPLE_DEVICE overrides the sysfs device directory (offline tests).
 *
 * Read-only. Reads the same five BAR0 offsets as the stock sampler
 * (0x100c10, 0x3080, 0x3084, 0x40014, 0x42014) and PCI_COMMAND via sysfs
 * config. Build: cc -O2 -shared -fPIC -o paired-flush-sample.so sample_guarded.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define BAR_BYTES 0x101000
#define DEFAULT_DEVICE "/sys/bus/pci/devices/0000:01:00.0"

static __thread sigjmp_buf guard_jump;
static __thread volatile sig_atomic_t guarding;
static struct sigaction previous_bus, previous_segv;
static volatile sig_atomic_t guard_installed;

static const char *device_dir(void) {
    const char *dir = getenv("PAIRED_SAMPLE_DEVICE");
    return dir && *dir ? dir : DEFAULT_DEVICE;
}

static void on_fault(int sig, siginfo_t *info, void *context) {
    (void)info; (void)context;
    if (guarding)
        siglongjmp(guard_jump, 1);
    /* Not ours: restore the previous disposition; the faulting instruction
     * re-executes and reaches it. */
    sigaction(sig, sig == SIGBUS ? &previous_bus : &previous_segv, NULL);
    guard_installed = 0; /* reinstalled before the next guarded read */
}

static void install_guard(void) {
    if (guard_installed) return;
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_fault;
    sa.sa_flags = SA_SIGINFO;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGBUS, &sa, &previous_bus);
    sigaction(SIGSEGV, &sa, &previous_segv);
    guard_installed = 1;
}

/* 1 = read, 0 = faulted. */
static int guarded_read(volatile uint32_t *bar, uint32_t offset, uint32_t *out) {
    if (sigsetjmp(guard_jump, 1)) {
        guarding = 0;
        return 0;
    }
    guarding = 1;
    *out = bar[offset / 4];
    guarding = 0;
    return 1;
}

static void print_word(const char *label, int ok, uint32_t value) {
    if (ok) fprintf(stderr, "%s%08x", label, value);
    else fprintf(stderr, "%sfault", label);
}

static void sample(const char *phase) {
    static volatile uint32_t *bar;
    static int bar_tried;
    static int config = -1;
    static char driver[64];
    char path[PATH_MAX];
    int faults = 0;
    const char *bar_state = "ok";

    if (config < 0) {
        snprintf(path, sizeof path, "%s/config", device_dir());
        config = open(path, O_RDONLY);
        snprintf(path, sizeof path, "%s/driver", device_dir());
        char link[PATH_MAX];
        ssize_t n = readlink(path, link, sizeof link - 1);
        if (n > 0) {
            link[n] = 0;
            const char *base = strrchr(link, '/');
            snprintf(driver, sizeof driver, "%s", base ? base + 1 : link);
        } else {
            snprintf(driver, sizeof driver, "none");
        }
    }
    uint16_t cmd = 0;
    int ok = config >= 0 && pread(config, &cmd, sizeof cmd, 4) == (ssize_t)sizeof cmd;
    fprintf(stderr, "STOCK phase=%s command_ok=%d command=%04x", phase, ok, cmd);

    if (!ok) {
        bar_state = "skipped_command_unknown";
    } else if (!(cmd & 0x2)) {
        bar_state = "skipped_mem_off";
    } else {
        if (!bar && !bar_tried) {
            bar_tried = 1;
            snprintf(path, sizeof path, "%s/resource0", device_dir());
            int fd = open(path, O_RDONLY | O_SYNC);
            if (fd >= 0) {
                void *p = mmap(NULL, BAR_BYTES, PROT_READ, MAP_SHARED, fd, 0);
                if (p != MAP_FAILED) bar = p;
                close(fd);
            }
        }
        if (!bar) bar_state = "unavailable";
    }

    if (bar && strcmp(bar_state, "ok") == 0) {
        install_guard();
        uint32_t flush = 0;
        int r = guarded_read(bar, 0x100c10, &flush);
        faults += !r;
        print_word(" flush=", r, flush);
        for (unsigned u = 0; u < 2; u++) {
            uint32_t a = 0, g = 0, b = 0;
            int ra = guarded_read(bar, 0x3080 + 4 * u, &a);
            int rg = guarded_read(bar, 0x40014 + 0x2000 * u, &g);
            int rb = guarded_read(bar, 0x3080 + 4 * u, &b);
            faults += !ra + !rg + !rb;
            fprintf(stderr, " unit%u=", u);
            print_word("", ra, a);
            print_word("/", rg, g);
            print_word("/", rb, b);
        }
    } else {
        fprintf(stderr, " bar_unavailable");
    }
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    fprintf(stderr, " t_us=%llu bar=%s faults=%d driver=%s\n",
            (unsigned long long)ts.tv_sec * 1000000ull + (unsigned long long)(ts.tv_nsec / 1000),
            bar_state, faults, driver);
    int marker = open("/sys/kernel/tracing/trace_marker", O_WRONLY);
    if (marker >= 0) { dprintf(marker, "STOCK_PHASE_%s", phase); close(marker); }
}

__attribute__((constructor)) static void paired_start(void) {
    const char *start = getenv("PAIRED_SAMPLE_START");
    if (start && strcmp(start, "1") == 0) sample("process_start");
}

int cuCtxCreate_v2(void **ctx, unsigned flags, int dev) {
    int (*fn)(void **, unsigned, int) = dlsym(RTLD_NEXT, "cuCtxCreate_v2");
    int rc = fn(ctx, flags, dev); if (!rc) sample("after_context"); return rc;
}
int cuCtxSynchronize(void) {
    int (*fn)(void) = dlsym(RTLD_NEXT, "cuCtxSynchronize");
    sample("before_sync"); int rc = fn(); sample("after_sync"); return rc;
}
int cuMemcpyDtoH_v2(void *dst, uint64_t src, size_t size) {
    int (*fn)(void *, uint64_t, size_t) = dlsym(RTLD_NEXT, "cuMemcpyDtoH_v2");
    int rc = fn(dst, src, size); sample("after_download"); return rc;
}
int cuLaunchKernel(void *func, unsigned gx, unsigned gy, unsigned gz, unsigned bx, unsigned by,
                   unsigned bz, unsigned shared, void *stream, void **params, void **extra) {
    int (*fn)(void *, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned,
              void *, void **, void **) = dlsym(RTLD_NEXT, "cuLaunchKernel");
    sample("before_launch");
    int rc = fn(func, gx, gy, gz, bx, by, bz, shared, stream, params, extra);
    sample("after_launch");
    return rc;
}
