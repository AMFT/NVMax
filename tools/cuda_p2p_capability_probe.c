/* CUDA PCIe peer-to-peer capability probe.
 *
 * Answers one question with evidence instead of inference: can these GPUs
 * actually reach each other over PCIe, and how far does the answer go?
 *
 * The T620 fleet reports four distinct things, and only the last one is
 * proof. Each stage is recorded separately, because a failure at one stage
 * does not mean the others failed:
 *
 *   1. can_access   cuDeviceCanAccessPeer(). The driver's own advertised
 *                   answer. This is the "P2P flag" in the question. It is a
 *                   claim, not a measurement.
 *   2. enable       cuCtxEnablePeerAccess(). Whether the driver will
 *                   actually install the peer mapping. A denial here is the
 *                   kill table at work, and it is decisive on its own.
 *   3. memcpy_peer  cuMemcpyPeer() with a content check. Necessary but NOT
 *                   sufficient: CUDA is allowed to stage a peer copy through
 *                   host memory when peer access is not enabled, so a
 *                   correct result here can be a copy that never left the
 *                   host. The staged baseline is measured in the same run so
 *                   the two can be compared rather than trusted.
 *   4. kernel       A kernel on the source device that dereferences the
 *                   peer's buffer directly. A kernel cannot stage through
 *                   host memory, so a content-correct result here is proof
 *                   that the peer DMA path carried the bytes. This stage
 *                   needs a cubin; without one it is reported as skipped,
 *                   not as passed.
 *
 * The kernel stage is the one that answers the question the T620 raises.
 * `nvidia-smi topo -p2p r` reports GNS for every Tesla M10 pair and OK for
 * the Tesla P40 pair. GNS is the driver's verdict; only stage 4 says
 * whether the silicon behind that verdict can do the traffic.
 *
 * Build: cc -O2 -Wall -Wextra tools/cuda_p2p_capability_probe.c -ldl \
 *            -o target/hardware-hello/cuda-p2p-capability-probe
 *
 * Run:   target/hardware-hello/cuda-p2p-capability-probe \
 *            --cubin target/hardware-hello/p2p-probe-sm50/cuda_p2p_peer_probe.cubin
 *
 * The binary is architecture neutral: it loads a cubin and never embeds PTX,
 * so the same build serves sm_50 (Tesla M10) and sm_61 (Tesla P40). The
 * cubin must match the card under test; the T620's PTX JIT is broken, so
 * ptxas has to run ahead of time.
 *
 * Every result is printed as JSON on stdout and a human summary on stderr.
 */
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_GPUS 16
#define MAX_CUBINS 8
#define DEFAULT_WORDS (1024u * 1024u) /* 1M u32 = 4 MiB per buffer */
#define BLOCK 256u

/* CUDA driver API attribute ids used here. */
#define CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR 75
#define CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR 76

/* CUDA result codes the report names explicitly. */
#define CUDA_SUCCESS 0
#define CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED 213
#define CUDA_ERROR_PEER_ACCESS_UNSUPPORTED 217
#define CUDA_ERROR_INVALID_PEER_DEVICE 222
#define CUDA_ERROR_NO_DEVICE 100
#define CUDA_ERROR_NOT_INITIALIZED 3

typedef int CUresult;
typedef int CUdevice;
typedef void *CUcontext;
typedef void *CUmodule;
typedef void *CUfunction;
typedef uint64_t CUdeviceptr;

typedef struct {
    CUdevice dev;
    char name[128];
    char bdf[32];
    size_t total_mem;
    int cc_major;
    int cc_minor;
    CUcontext ctx;
    CUdeviceptr buf; /* source buffer, holds the pattern */
} gpu_t;

typedef struct {
    int src;
    int dst;
    int can_access;
    CUresult can_rc;
    CUresult enable_rc;
    int peer_enabled;
    CUresult memcpy_rc;
    int memcpy_ok;
    double memcpy_ms;
    double memcpy_gbps;
    CUresult staged_rc;
    int staged_ok;
    double staged_ms;
    double staged_gbps;
    int kernel_ran;
    CUresult kernel_fetch_rc;
    int kernel_fetch_ok;
    CUresult kernel_store_rc;
    int kernel_store_ok;
    double kernel_ms;
} pair_t;
/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

static const char *cu_result_name(CUresult rc) {
    switch (rc) {
    case CUDA_SUCCESS: return "CUDA_SUCCESS";
    case CUDA_ERROR_NOT_INITIALIZED: return "CUDA_ERROR_NOT_INITIALIZED";
    case CUDA_ERROR_NO_DEVICE: return "CUDA_ERROR_NO_DEVICE";
    case CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED:
        return "CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED";
    case CUDA_ERROR_PEER_ACCESS_UNSUPPORTED:
        return "CUDA_ERROR_PEER_ACCESS_UNSUPPORTED";
    case CUDA_ERROR_INVALID_PEER_DEVICE: return "CUDA_ERROR_INVALID_PEER_DEVICE";
    default: return "CUDA_ERROR_other";
    }
}

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static void json_escape(const char *in, char *out, size_t cap) {
    size_t o = 0;
    if (cap == 0) return;
    for (size_t i = 0; in[i] != '\0' && o + 2 < cap; i++) {
        unsigned char c = (unsigned char)in[i];
        if (c == '"' || c == '\\') {
            out[o++] = '\\';
            out[o++] = (char)c;
        } else if (c == '\n') {
            out[o++] = '\\';
            out[o++] = 'n';
        } else if (c < 0x20) {
            o += (size_t)snprintf(out + o, cap - o, "\\u%04x", c);
        } else {
            out[o++] = (char)c;
        }
    }
    out[o] = '\0';
}

/* The CUDA driver prints the domain in full (00000000:44:00.0); the rest of
 * this repository uses the short form (0000:44:00.0). Normalize so the two
 * compare equal in the evidence. */
static void normalize_bdf(const char *in, char *out, size_t cap) {
    const char *colon = strchr(in, ':');
    if (!colon || cap < 16) {
        snprintf(out, cap, "%s", in);
        return;
    }
    char domain[16];
    size_t dlen = (size_t)(colon - in);
    if (dlen >= sizeof(domain)) dlen = sizeof(domain) - 1;
    memcpy(domain, in, dlen);
    domain[dlen] = '\0';
    if (dlen > 4) domain[dlen - 4] = '\0';
    snprintf(out, cap, "%s%s", domain, colon);
}

/* The pattern a device's buffer holds. Deterministic in the device index so
 * a wrong buffer or a stale page cannot pass as a correct one. */
static uint32_t pattern_word(int device_index, uint32_t i) {
    return (i * 2654435761u) ^ ((uint32_t)(device_index + 1) * 0x9E3779B9u) ^
           0xA5A55A5Au;
}

static int verify_pattern(const uint32_t *buf, int device_index, uint32_t words) {
    for (uint32_t i = 0; i < words; i++) {
        if (buf[i] != pattern_word(device_index, i)) return (int)(i + 1);
    }
    return 0;
}

/* ------------------------------------------------------------------ */
/* driver symbol loading                                               */
/* ------------------------------------------------------------------ */

#define LOAD_SYM(handle, name, ret, args)                  \
    typedef ret (*fn_##name##_t) args;                     \
    fn_##name##_t p_##name = (fn_##name##_t)dlsym(handle, #name); \
    if (!p_##name) {                                       \
        fprintf(stderr, "missing symbol %s\n", #name);     \
        return 2;                                          \
    }

/* ------------------------------------------------------------------ */
/* the peer kernel module (optional)                                   */
/* ------------------------------------------------------------------ */

static unsigned char *read_file(const char *path, size_t *size_out) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return NULL; }
    long n = ftell(f);
    if (n <= 0) { fclose(f); return NULL; }
    rewind(f);
    unsigned char *buf = (unsigned char *)malloc((size_t)n);
    if (!buf) { fclose(f); return NULL; }
    if (fread(buf, 1, (size_t)n, f) != (size_t)n) {
        free(buf);
        fclose(f);
        return NULL;
    }
    fclose(f);
    *size_out = (size_t)n;
    return buf;
}

/* ------------------------------------------------------------------ */
/* main                                                                */
/* ------------------------------------------------------------------ */

static void usage(void) {
    fprintf(stderr,
            "usage: cuda-p2p-capability-probe [options]\n"
            "  --cubin PATH     cubin with peer_fetch/peer_store, built for the\n"
            "                   card's exact compute capability. May be given\n"
            "                   more than once: each device takes the first\n"
            "                   cubin it accepts, so one run can carry both\n"
            "                   the sm_50 and the sm_61 cubin.\n"
            "  --devices LIST   comma separated CUDA device indices to test\n"
            "                   (default: all)\n"
            "  --words N        u32 words per buffer (default %u)\n"
            "  --out FILE       write the JSON result here as well as stdout\n"
            "  --label TEXT     label recorded in the JSON\n",
            DEFAULT_WORDS);
}

int main(int argc, char **argv) {
    const char *cubin_paths[MAX_CUBINS];
    int n_cubins = 0;
    const char *out_path = NULL;
    const char *label = "unlabeled";
    int device_sel[MAX_GPUS];
    int device_sel_n = 0;
    uint32_t words = DEFAULT_WORDS;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--cubin") && i + 1 < argc) {
            if (n_cubins >= MAX_CUBINS) {
                fprintf(stderr, "at most %d cubins may be given\n", MAX_CUBINS);
                return 2;
            }
            cubin_paths[n_cubins++] = argv[++i];
        } else if (!strcmp(argv[i], "--out") && i + 1 < argc) {
            out_path = argv[++i];
        } else if (!strcmp(argv[i], "--label") && i + 1 < argc) {
            label = argv[++i];
        } else if (!strcmp(argv[i], "--words") && i + 1 < argc) {
            long w = strtol(argv[++i], NULL, 10);
            if (w <= 0 || w > (1L << 26)) {
                fprintf(stderr, "--words out of range\n");
                return 2;
            }
            words = (uint32_t)w;
        } else if (!strcmp(argv[i], "--devices") && i + 1 < argc) {
            char *spec = argv[++i];
            char *tok = strtok(spec, ",");
            while (tok && device_sel_n < MAX_GPUS) {
                device_sel[device_sel_n++] = (int)strtol(tok, NULL, 10);
                tok = strtok(NULL, ",");
            }
        } else if (!strcmp(argv[i], "--help") || !strcmp(argv[i], "-h")) {
            usage();
            return 0;
        } else {
            fprintf(stderr, "unknown option: %s\n", argv[i]);
            usage();
            return 2;
        }
    }

    const size_t bytes = (size_t)words * sizeof(uint32_t);

    void *lib = dlopen("libcuda.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!lib) {
        fprintf(stderr, "dlopen libcuda.so.1 failed: %s\n", dlerror());
        return 2;
    }

    LOAD_SYM(lib, cuInit, CUresult, (unsigned int));
    LOAD_SYM(lib, cuDriverGetVersion, CUresult, (int *));
    LOAD_SYM(lib, cuDeviceGetCount, CUresult, (int *));
    LOAD_SYM(lib, cuDeviceGet, CUresult, (CUdevice *, int));
    LOAD_SYM(lib, cuDeviceGetName, CUresult, (char *, int, CUdevice));
    LOAD_SYM(lib, cuDeviceTotalMem_v2, CUresult, (size_t *, CUdevice));
    LOAD_SYM(lib, cuDeviceGetPCIBusId, CUresult, (char *, int, CUdevice));
    LOAD_SYM(lib, cuDeviceGetAttribute, CUresult, (int *, int, CUdevice));
    LOAD_SYM(lib, cuCtxCreate_v2, CUresult, (CUcontext *, unsigned int, CUdevice));
    LOAD_SYM(lib, cuCtxDestroy_v2, CUresult, (CUcontext));
    LOAD_SYM(lib, cuCtxSetCurrent, CUresult, (CUcontext));
    LOAD_SYM(lib, cuCtxSynchronize, CUresult, (void));
    LOAD_SYM(lib, cuMemAlloc_v2, CUresult, (CUdeviceptr *, size_t));
    LOAD_SYM(lib, cuMemFree_v2, CUresult, (CUdeviceptr));
    LOAD_SYM(lib, cuMemcpyHtoD_v2, CUresult, (CUdeviceptr, const void *, size_t));
    LOAD_SYM(lib, cuMemcpyDtoH_v2, CUresult, (void *, CUdeviceptr, size_t));
    LOAD_SYM(lib, cuModuleLoadData, CUresult, (CUmodule *, const void *));
    LOAD_SYM(lib, cuModuleGetFunction, CUresult, (CUfunction *, CUmodule, const char *));
    LOAD_SYM(lib, cuModuleUnload, CUresult, (CUmodule));
    LOAD_SYM(lib, cuLaunchKernel, CUresult,
             (CUfunction, unsigned int, unsigned int, unsigned int,
              unsigned int, unsigned int, unsigned int, unsigned int,
              void *, void **, void **));
    LOAD_SYM(lib, cuDeviceCanAccessPeer, CUresult, (int *, CUdevice, CUdevice));
    LOAD_SYM(lib, cuCtxEnablePeerAccess, CUresult, (CUcontext, unsigned int));
    LOAD_SYM(lib, cuCtxDisablePeerAccess, CUresult, (CUcontext));
    LOAD_SYM(lib, cuMemcpyPeer, CUresult,
             (CUdeviceptr, CUcontext, CUdeviceptr, CUcontext, size_t));

    int driver_version = 0;
    CUresult rc = p_cuInit(0);
    if (rc != CUDA_SUCCESS) {
        fprintf(stderr, "cuInit failed: %s\n", cu_result_name(rc));
        return 2;
    }
    p_cuDriverGetVersion(&driver_version);

    int total_devices = 0;
    rc = p_cuDeviceGetCount(&total_devices);
    if (rc != CUDA_SUCCESS || total_devices <= 0) {
        fprintf(stderr, "cuDeviceGetCount failed: %s (count=%d)\n",
                cu_result_name(rc), total_devices);
        return 2;
    }
    if (total_devices > MAX_GPUS) total_devices = MAX_GPUS;

    /* Resolve the device selection to absolute CUDA indices. */
    int sel[MAX_GPUS];
    int nsel = 0;
    if (device_sel_n == 0) {
        for (int i = 0; i < total_devices; i++) sel[nsel++] = i;
    } else {
        for (int i = 0; i < device_sel_n; i++) {
            if (device_sel[i] < 0 || device_sel[i] >= total_devices) {
                fprintf(stderr, "device index %d out of range (have %d)\n",
                        device_sel[i], total_devices);
                return 2;
            }
            sel[nsel++] = device_sel[i];
        }
    }

    static gpu_t gpus[MAX_GPUS];
    memset(gpus, 0, sizeof(gpus));

    int enum_ok = 1;
    for (int g = 0; g < nsel; g++) {
        gpu_t *gpu = &gpus[g];
        gpu->dev = 0;
        if (p_cuDeviceGet(&gpu->dev, sel[g]) != CUDA_SUCCESS) { enum_ok = 0; break; }
        if (p_cuDeviceGetName(gpu->name, sizeof(gpu->name), gpu->dev) != CUDA_SUCCESS) {
            enum_ok = 0; break;
        }
        gpu->name[sizeof(gpu->name) - 1] = '\0';
        char raw_bus[32];
        memset(raw_bus, 0, sizeof(raw_bus));
        if (p_cuDeviceGetPCIBusId(raw_bus, sizeof(raw_bus), gpu->dev) != CUDA_SUCCESS) {
            enum_ok = 0; break;
        }
        normalize_bdf(raw_bus, gpu->bdf, sizeof(gpu->bdf));
        if (p_cuDeviceTotalMem_v2(&gpu->total_mem, gpu->dev) != CUDA_SUCCESS) {
            enum_ok = 0; break;
        }
        p_cuDeviceGetAttribute(&gpu->cc_major,
                               CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR, gpu->dev);
        p_cuDeviceGetAttribute(&gpu->cc_minor,
                               CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR, gpu->dev);
    }
    if (!enum_ok) {
        fprintf(stderr, "device enumeration failed\n");
        return 2;
    }

    /* Contexts, one per device. A context is created on every device before
     * any transfer runs, so the peer matrix is measured with every device
     * live rather than with a device opened on demand. */
    for (int g = 0; g < nsel; g++) {
        CUresult r = p_cuCtxCreate_v2(&gpus[g].ctx, 0, gpus[g].dev);
        if (r != CUDA_SUCCESS) {
            fprintf(stderr, "cuCtxCreate failed on device %d (%s): %s\n", g,
                    gpus[g].bdf, cu_result_name(r));
            return 2;
        }
    }

    /* One source buffer per device, filled with that device's pattern. */
    uint32_t *host_src = (uint32_t *)malloc(bytes);
    uint32_t *host_dst = (uint32_t *)malloc(bytes);
    if (!host_src || !host_dst) {
        fprintf(stderr, "host allocation failed\n");
        return 2;
    }

    for (int g = 0; g < nsel; g++) {
        for (uint32_t i = 0; i < words; i++) {
            host_src[i] = pattern_word(g, i);
        }
        p_cuCtxSetCurrent(gpus[g].ctx);
        if (p_cuMemAlloc_v2(&gpus[g].buf, bytes) != CUDA_SUCCESS) {
            fprintf(stderr, "cuMemAlloc failed on device %d\n", g);
            return 2;
        }
        if (p_cuMemcpyHtoD_v2(gpus[g].buf, host_src, bytes) != CUDA_SUCCESS) {
            fprintf(stderr, "cuMemcpyHtoD failed on device %d\n", g);
            return 2;
        }
    }

    /* The optional peer kernel modules. A cubin is built for one compute
     * capability, so a host that carries both sm_50 and sm_61 devices needs
     * one cubin per capability. Each device takes the first cubin it
     * accepts; the rest are ignored for that device. */
    static unsigned char *cubins[MAX_CUBINS];
    static size_t cubin_sizes[MAX_CUBINS];
    static char cubin_errors[MAX_CUBINS][128];
    CUmodule modules[MAX_GPUS];
    CUfunction fn_fetch[MAX_GPUS];
    CUfunction fn_store[MAX_GPUS];
    int cubin_ok[MAX_GPUS];
    char cubin_used[MAX_GPUS][256];
    memset(modules, 0, sizeof(modules));
    memset(fn_fetch, 0, sizeof(fn_fetch));
    memset(fn_store, 0, sizeof(fn_store));
    memset(cubin_ok, 0, sizeof(cubin_ok));
    memset(cubin_used, 0, sizeof(cubin_used));
    memset(cubin_errors, 0, sizeof(cubin_errors));

    int cubin_requested = (n_cubins > 0);
    int n_cubins_read = 0;
    for (int c = 0; c < n_cubins; c++) {
        cubins[c] = read_file(cubin_paths[c], &cubin_sizes[c]);
        if (!cubins[c]) {
            snprintf(cubin_errors[c], sizeof(cubin_errors[c]),
                     "cubin could not be read: %s", cubin_paths[c]);
            continue;
        }
        n_cubins_read++;
    }

    for (int g = 0; g < nsel; g++) {
        for (int c = 0; c < n_cubins; c++) {
            if (!cubins[c]) continue;
            p_cuCtxSetCurrent(gpus[g].ctx);
            CUresult r = p_cuModuleLoadData(&modules[g], cubins[c]);
            if (r != CUDA_SUCCESS) {
                /* The usual reason is that this cubin was built for a
                 * different compute capability. Try the next one. */
                continue;
            }
            if (p_cuModuleGetFunction(&fn_fetch[g], modules[g], "peer_fetch") != CUDA_SUCCESS ||
                p_cuModuleGetFunction(&fn_store[g], modules[g], "peer_store") != CUDA_SUCCESS) {
                p_cuModuleUnload(modules[g]);
                modules[g] = NULL;
                snprintf(cubin_errors[c], sizeof(cubin_errors[c]),
                         "cubin is missing peer_fetch/peer_store: %s", cubin_paths[c]);
                continue;
            }
            cubin_ok[g] = 1;
            snprintf(cubin_used[g], sizeof(cubin_used[g]), "%s", cubin_paths[c]);
            break;
        }
    }

    /* -------------------------------------------------------------- */
    /* the peer matrix                                                */
    /* -------------------------------------------------------------- */

    static pair_t pairs[MAX_GPUS * MAX_GPUS];
    int npairs = 0;

    for (int i = 0; i < nsel; i++) {
        for (int j = 0; j < nsel; j++) {
            if (i == j) continue;
            pair_t *pr = &pairs[npairs];
            memset(pr, 0, sizeof(*pr));
            pr->src = i;
            pr->dst = j;
            pr->can_rc = p_cuDeviceCanAccessPeer(&pr->can_access, gpus[i].dev, gpus[j].dev);
            npairs++;
        }
    }

    for (int p = 0; p < npairs; p++) {
        pair_t *pr = &pairs[p];
        if (pr->can_rc != CUDA_SUCCESS || !pr->can_access) continue;

        int i = pr->src;
        int j = pr->dst;

        /* Stage 2: install the peer mapping. */
        p_cuCtxSetCurrent(gpus[i].ctx);
        pr->enable_rc = p_cuCtxEnablePeerAccess(gpus[j].ctx, 0);
        if (pr->enable_rc == CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED) {
            pr->enable_rc = CUDA_SUCCESS;
            pr->peer_enabled = 1;
        } else if (pr->enable_rc == CUDA_SUCCESS) {
            pr->peer_enabled = 1;
        }

        CUdeviceptr dst_buf = 0;
        p_cuCtxSetCurrent(gpus[j].ctx);
        if (p_cuMemAlloc_v2(&dst_buf, bytes) != CUDA_SUCCESS) {
            pr->memcpy_rc = CUDA_ERROR_NOT_INITIALIZED;
            continue;
        }

        /* Stage 3: peer copy with a content check, timed against a host
         * staged baseline measured in the same run. */
        p_cuCtxSetCurrent(gpus[i].ctx);
        double t0 = now_ms();
        pr->memcpy_rc = p_cuMemcpyPeer(dst_buf, gpus[j].ctx, gpus[i].buf, gpus[i].ctx, bytes);
        p_cuCtxSynchronize();
        double t1 = now_ms();
        pr->memcpy_ms = t1 - t0;

        if (pr->memcpy_rc == CUDA_SUCCESS) {
            p_cuCtxSetCurrent(gpus[j].ctx);
            if (p_cuMemcpyDtoH_v2(host_dst, dst_buf, bytes) == CUDA_SUCCESS) {
                pr->memcpy_ok = (verify_pattern(host_dst, i, words) == 0);
            }
        }

        /* The staged baseline: the same bytes, device to host to device. If
         * the peer copy is not materially faster than this, the driver may
         * have staged it and no peer path was exercised. */
        double s0 = now_ms();
        CUresult sr = CUDA_SUCCESS;
        /* The source buffer belongs to context i, so context i must be
         * current for the read. */
        p_cuCtxSetCurrent(gpus[i].ctx);
        if (p_cuMemcpyDtoH_v2(host_src, gpus[i].buf, bytes) != CUDA_SUCCESS) sr = CUDA_ERROR_NOT_INITIALIZED;
        if (sr == CUDA_SUCCESS) {
            p_cuCtxSetCurrent(gpus[j].ctx);
            if (p_cuMemcpyHtoD_v2(dst_buf, host_src, bytes) != CUDA_SUCCESS) sr = CUDA_ERROR_NOT_INITIALIZED;
        }
        p_cuCtxSynchronize();
        double s1 = now_ms();
        pr->staged_rc = sr;
        pr->staged_ms = s1 - s0;
        if (sr == CUDA_SUCCESS) {
            p_cuCtxSetCurrent(gpus[j].ctx);
            if (p_cuMemcpyDtoH_v2(host_dst, dst_buf, bytes) == CUDA_SUCCESS) {
                pr->staged_ok = (verify_pattern(host_dst, i, words) == 0);
            }
        }

        if (pr->memcpy_ms > 0.0) {
            pr->memcpy_gbps = (double)bytes / (pr->memcpy_ms / 1000.0) / 1e9;
        }
        if (pr->staged_ms > 0.0) {
            pr->staged_gbps = (double)bytes / (pr->staged_ms / 1000.0) / 1e9;
        }

        /* Stage 4: the kernel test. A kernel on device i reads device j's
         * buffer and writes device i's own buffer. There is no host staging
         * path inside a kernel, so this is the proof stage.
         *
         * It runs only when the peer mapping was actually installed. Without
         * that mapping a peer address is not legal in this context and the
         * load would fault rather than fail cleanly, so the stage is gated
         * rather than attempted and left to chance. */
        if (cubin_ok[i] && pr->peer_enabled) {
            CUdeviceptr local_dst = 0;
            p_cuCtxSetCurrent(gpus[i].ctx);
            if (p_cuMemAlloc_v2(&local_dst, bytes) == CUDA_SUCCESS) {
                pr->kernel_ran = 1;

                /* fetch: peer buffer -> local buffer, through the peer's page
                 * table entry. The kernel reads device j's buffer, so the
                 * expected value is device j's pattern, not device i's. */
                uint32_t cnt = words;
                uint32_t xv = 0x5A5A5A5Au;
                void *fetch_params[4] = {&gpus[j].buf, &local_dst, &cnt, &xv};
                double k0 = now_ms();
                pr->kernel_fetch_rc = p_cuLaunchKernel(fn_fetch[i], (words + BLOCK - 1) / BLOCK,
                                                       1, 1, BLOCK, 1, 1, 0, NULL,
                                                       fetch_params, NULL);
                p_cuCtxSynchronize();
                if (pr->kernel_fetch_rc == CUDA_SUCCESS) {
                    if (p_cuMemcpyDtoH_v2(host_dst, local_dst, bytes) == CUDA_SUCCESS) {
                        int bad = 0;
                        for (uint32_t w = 0; w < words; w++) {
                            if (host_dst[w] != (pattern_word(j, w) ^ xv)) { bad = (int)(w + 1); break; }
                        }
                        pr->kernel_fetch_ok = (bad == 0);
                    }
                }

                /* store: local buffer -> peer buffer. The kernel reads device
                 * i's buffer, so the expected value is device i's pattern. */
                uint32_t cnt2 = words;
                uint32_t xv2 = 0xA5A5A5A5u;
                void *store_params[4] = {&gpus[i].buf, &dst_buf, &cnt2, &xv2};
                pr->kernel_store_rc = p_cuLaunchKernel(fn_store[i], (words + BLOCK - 1) / BLOCK,
                                                       1, 1, BLOCK, 1, 1, 0, NULL,
                                                       store_params, NULL);
                p_cuCtxSynchronize();
                pr->kernel_ms = now_ms() - k0;
                if (pr->kernel_store_rc == CUDA_SUCCESS) {
                    p_cuCtxSetCurrent(gpus[j].ctx);
                    if (p_cuMemcpyDtoH_v2(host_dst, dst_buf, bytes) == CUDA_SUCCESS) {
                        int bad = 0;
                        for (uint32_t w = 0; w < words; w++) {
                            if (host_dst[w] != (pattern_word(i, w) ^ xv2)) { bad = (int)(w + 1); break; }
                        }
                        pr->kernel_store_ok = (bad == 0);
                    }
                }
                p_cuCtxSetCurrent(gpus[i].ctx);
                p_cuMemFree_v2(local_dst);
            }
        }

        p_cuCtxSetCurrent(gpus[j].ctx);
        p_cuMemFree_v2(dst_buf);
    }

    /* -------------------------------------------------------------- */
    /* report                                                         */
    /* -------------------------------------------------------------- */

    int can_access_count = 0;
    int enabled_count = 0;
    int memcpy_ok_count = 0;
    int kernel_proved = 0;
    int kernel_attempted = 0;
    int devices_with_cubin = 0;
    for (int g = 0; g < nsel; g++) {
        if (cubin_ok[g]) devices_with_cubin++;
    }
    for (int p = 0; p < npairs; p++) {
        if (pairs[p].can_access) can_access_count++;
        if (pairs[p].peer_enabled) enabled_count++;
        if (pairs[p].memcpy_ok) memcpy_ok_count++;
        if (pairs[p].kernel_ran) {
            kernel_attempted++;
            if (pairs[p].kernel_fetch_ok && pairs[p].kernel_store_ok) kernel_proved++;
        }
    }

    FILE *out = stdout;
    if (out_path) {
        FILE *f = fopen(out_path, "w");
        if (f) out = f;
    }

    fprintf(out, "{\n");
    fprintf(out, "  \"label\": \"%s\",\n", label);
    fprintf(out, "  \"tool\": \"cuda_p2p_capability_probe\",\n");
    fprintf(out, "  \"cuda_driver_version\": %d,\n", driver_version);
    fprintf(out, "  \"cuda_devices_visible\": %d,\n", total_devices);
    fprintf(out, "  \"devices_tested\": %d,\n", nsel);
    fprintf(out, "  \"bytes_per_transfer\": %zu,\n", bytes);
    fprintf(out, "  \"cubins_given\": %d,\n", n_cubins);
    fprintf(out, "  \"cubins_read\": %d,\n", n_cubins_read);
    fprintf(out, "  \"devices_with_a_usable_cubin\": %d,\n", devices_with_cubin);
    for (int c = 0; c < n_cubins; c++) {
        if (cubin_errors[c][0]) {
            fprintf(out, "  \"cubin_error\": \"%s\",\n", cubin_errors[c]);
        }
    }

    fprintf(out, "  \"devices\": [\n");
    for (int g = 0; g < nsel; g++) {
        char esc[256];
        json_escape(gpus[g].name, esc, sizeof(esc));
        fprintf(out, "    {\"index\": %d, \"cuda_index\": %d, \"name\": \"%s\", \"pci_bus_id\": \"%s\", "
                      "\"total_mem\": %zu, \"compute_capability\": \"%d.%d\", "
                      "\"kernel_cubin_loaded\": %s}%s\n",
                g, sel[g], esc, gpus[g].bdf, gpus[g].total_mem,
                gpus[g].cc_major, gpus[g].cc_minor,
                cubin_ok[g] ? "true" : "false",
                (g + 1 < nsel) ? "," : "");
    }
    fprintf(out, "  ],\n");

    fprintf(out, "  \"pairs\": [\n");
    for (int p = 0; p < npairs; p++) {
        pair_t *pr = &pairs[p];
        fprintf(out,
                "    {\"src\": %d, \"dst\": %d, \"src_bdf\": \"%s\", \"dst_bdf\": \"%s\", "
                "\"can_access_peer\": %d, \"can_access_peer_rc\": %d, "
                "\"enable_peer_access_rc\": %d, \"peer_enabled\": %s, "
                "\"memcpy_peer_rc\": %d, \"memcpy_peer_content_ok\": %s, "
                "\"memcpy_peer_ms\": %.3f, \"memcpy_peer_gbps\": %.3f, "
                "\"staged_rc\": %d, \"staged_content_ok\": %s, "
                "\"staged_ms\": %.3f, \"staged_gbps\": %.3f, "
                "\"kernel_ran\": %s, \"kernel_fetch_rc\": %d, \"kernel_fetch_content_ok\": %s, "
                "\"kernel_store_rc\": %d, \"kernel_store_content_ok\": %s, "
                "\"kernel_ms\": %.3f}%s\n",
                pr->src, pr->dst, gpus[pr->src].bdf, gpus[pr->dst].bdf,
                pr->can_access, pr->can_rc,
                pr->enable_rc, pr->peer_enabled ? "true" : "false",
                pr->memcpy_rc, pr->memcpy_ok ? "true" : "false",
                pr->memcpy_ms, pr->memcpy_gbps,
                pr->staged_rc, pr->staged_ok ? "true" : "false",
                pr->staged_ms, pr->staged_gbps,
                pr->kernel_ran ? "true" : "false",
                pr->kernel_fetch_rc, pr->kernel_fetch_ok ? "true" : "false",
                pr->kernel_store_rc, pr->kernel_store_ok ? "true" : "false",
                pr->kernel_ms, (p + 1 < npairs) ? "," : "");
    }
    fprintf(out, "  ],\n");

    fprintf(out, "  \"summary\": {\n");
    fprintf(out, "    \"ordered_pairs_tested\": %d,\n", npairs);
    fprintf(out, "    \"pairs_reporting_can_access_peer\": %d,\n", can_access_count);
    fprintf(out, "    \"pairs_where_peer_access_was_enabled\": %d,\n", enabled_count);
    fprintf(out, "    \"pairs_with_verified_peer_copy\": %d,\n", memcpy_ok_count);
    fprintf(out, "    \"pairs_with_kernel_peer_test_run\": %d,\n", kernel_attempted);
    fprintf(out, "    \"pairs_with_verified_kernel_peer_access\": %d\n", kernel_proved);
    fprintf(out, "  }\n");
    fprintf(out, "}\n");
    if (out != stdout) fclose(out);

    /* Human summary on stderr, so stdout stays machine readable. */
    fprintf(stderr, "\npeer-to-peer capability summary (%s)\n", label);
    fprintf(stderr, "  cuda driver version: %d\n", driver_version);
    for (int g = 0; g < nsel; g++) {
        fprintf(stderr, "  gpu%d  %-16s  %-14s  sm_%d%d\n", g, gpus[g].name,
                gpus[g].bdf, gpus[g].cc_major, gpus[g].cc_minor);
    }
    fprintf(stderr, "  pairs tested                        : %d\n", npairs);
    fprintf(stderr, "  cuDeviceCanAccessPeer says yes      : %d\n", can_access_count);
    fprintf(stderr, "  cuCtxEnablePeerAccess succeeded     : %d\n", enabled_count);
    fprintf(stderr, "  peer copy content verified          : %d\n", memcpy_ok_count);
    if (devices_with_cubin > 0) {
        fprintf(stderr, "  kernel peer access verified         : %d of %d attempted\n",
                kernel_proved, kernel_attempted);
        if (kernel_proved == 0 && kernel_attempted == 0) {
            fprintf(stderr, "    (no pair reached the kernel stage: peer access was never enabled)\n");
        }
    } else {
        fprintf(stderr, "  kernel peer access                  : not measured (%s)\n",
                cubin_requested
                    ? (n_cubins_read == 0 ? "no cubin could be read" : "no device accepted a cubin")
                    : "no --cubin given");
    }
    for (int p = 0; p < npairs; p++) {
        pair_t *pr = &pairs[p];
        if (!pr->can_access && pr->can_rc == CUDA_SUCCESS) continue;
        fprintf(stderr,
                "  %s -> %s  can=%d enable=%s copy=%s peer=%.2fGB/s staged=%.2fGB/s kernel=%s/%s\n",
                gpus[pr->src].bdf, gpus[pr->dst].bdf, pr->can_access,
                cu_result_name(pr->enable_rc),
                pr->memcpy_ok ? "ok" : "FAIL",
                pr->memcpy_gbps, pr->staged_gbps,
                pr->kernel_fetch_ok ? "fetch-ok" : "fetch-no",
                pr->kernel_store_ok ? "store-ok" : "store-no");
    }
    fprintf(stderr, "\n");

    free(host_src);
    free(host_dst);
    for (int c = 0; c < n_cubins; c++) free(cubins[c]);
    for (int g = 0; g < nsel; g++) {
        /* The buffer belongs to its own context, so that context has to be
         * current for the free. */
        p_cuCtxSetCurrent(gpus[g].ctx);
        if (gpus[g].buf) p_cuMemFree_v2(gpus[g].buf);
        if (modules[g]) p_cuModuleUnload(modules[g]);
        if (gpus[g].ctx) p_cuCtxDestroy_v2(gpus[g].ctx);
    }
    dlclose(lib);
    return 0;
}
