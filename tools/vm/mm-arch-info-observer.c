// Linux x86-64 observer for the native CUDA validation client in the disposable guest.
//
// It records the raw 16 bytes of the client's own 0x20801701
// (NV2080_CTRL_CMD_MC_GET_ARCH_INFO) call, the request as the client sent it
// and the reply the RM wrote back. The reply bytes are compared against the
// driver's own GM107 answer and against the stock measurement on the same
// physical chip.
//
// Every control call is recorded, including the calls that fail. A request
// that the driver refused is recorded as a `fail` line carrying the ioctl's
// return value and errno, and never as a reply. Each call carries the same
// sequence number on its request line and on its completion line, so a call
// whose completion is missing - the client was killed between the two - is
// visible as an incomplete call rather than as silence.
//
// This observer records the arch-info control only. It is preloaded into the
// client on its own: its production forwarding uses a direct
// syscall(SYS_ioctl, ...), which bypasses any second interposer in the
// preload chain, so it must not be combined with the earlier observer.
//
// Build:
//   cc -O2 -Wall -Wextra -Werror -shared -fPIC -o mm-arch-info-observer.so mm-arch-info-observer.c
//
// Preload it into the client only:
//   LD_PRELOAD=/repo/mm-arch-info-observer.so <client> <cubin> <bdf> <seed>
#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <string.h>
#include <unistd.h>

struct rm_control {
    uint32_t client, object, command, flags;
    uint64_t params;
    uint32_t size, status;
};

_Static_assert(sizeof(struct rm_control) == 32, "RM ABI");

/* The architecture information control and its reply block. */
#define NV2080_CTRL_CMD_MC_GET_ARCH_INFO 0x20801701U
#define ARCH_INFO_REPLY_BYTES 16U

/* The observer's own log. It is separate from the earlier observer's log, so
 * both survive a run that preloads this one alone or both together. The
 * environment override exists so the interception can be tested without a
 * guest; the guest's default is the path below. */
#define ARCH_LOG_DEFAULT "/repo/mm-arch-info-client.log"
static const char *arch_log_path(void)
{
    const char *override = getenv("NV_ARCH_INFO_LOG");
    return (override && *override) ? override : ARCH_LOG_DEFAULT;
}

/* The sequence number of the control calls this process has seen. The request
 * line and the completion line of one call carry the same number. */
static unsigned long arch_call_sequence;

static FILE *arch_log_open(void)
{
    FILE *out = fopen(arch_log_path(), "a");
    if (!out)
        _exit(66);
    return out;
}

/*
 * Record the block verbatim.
 *
 * The reply block is 16 bytes: three dwords (architecture, implementation,
 * revision) and the subrevision byte, then the three bytes the original's RM
 * leaves zeroed. They are written as raw hex so nothing is lost to a
 * formatting choice, and the four fields are also decoded so a reader does not
 * have to know the layout.
 */
static void record_arch_info(const struct rm_control *c, const char *phase,
                              unsigned long sequence)
{
    if (!c->params)
        return;
    const uint8_t *bytes = (const void *)(uintptr_t)c->params;
    uint32_t architecture, implementation, revision;
    memcpy(&architecture, bytes + 0, sizeof(architecture));
    memcpy(&implementation, bytes + 4, sizeof(implementation));
    memcpy(&revision, bytes + 8, sizeof(revision));

    FILE *out = arch_log_open();
    fprintf(out, "%s seq=%lu cmd=%#x status=%#x size=%u raw=", phase, sequence,
            c->command, c->status, c->size);
    for (unsigned i = 0; i < ARCH_INFO_REPLY_BYTES; ++i)
        fprintf(out, "%02x", bytes[i]);
    fprintf(out, " architecture=%#x implementation=%#x revision=%#x subrevision=%#x",
            architecture, implementation, revision, bytes[12]);
    fputc('\n', out);
    fclose(out);
}

/*
 * Record a call that did not come back.
 *
 * The ioctl's return value and errno are recorded, and the block is not
 * recorded as a reply: a failed call has no answer, and a reader that counted
 * it as one would be counting the client's request buffer.
 */
static void record_arch_failure(const struct rm_control *c, unsigned long sequence,
                                int rc, int failure)
{
    FILE *out = arch_log_open();
    fprintf(out, "fail seq=%lu cmd=%#x size=%u rc=%d errno=%d\n", sequence,
            c->command, c->size, rc, failure);
    fclose(out);
}

/* Forward the third syscall register verbatim, including for no-argument ioctls.
 *
 * The production build forwards with syscall(SYS_ioctl, ...), which reaches the
 * kernel directly and cannot be interposed. The test build
 * (-DNV_ARCH_INFO_TEST_FORWARD) forwards to the next ioctl in the preload
 * chain instead, so the interception can be exercised without a GPU. The
 * production build has no such branch.
 */
#ifdef NV_ARCH_INFO_TEST_FORWARD
#include <dlfcn.h>
static int forward_ioctl(int fd, unsigned long request, unsigned long arg)
{
    static int (*next_ioctl)(int, unsigned long, unsigned long);
    if (!next_ioctl) {
        next_ioctl = dlsym(RTLD_NEXT, "ioctl");
        if (!next_ioctl)
            _exit(67);
    }
    return next_ioctl(fd, request, arg);
}
#define FORWARD_IOCTL forward_ioctl
#else
#define FORWARD_IOCTL(f, r, a) syscall(SYS_ioctl, (f), (r), (a))
#endif

#include "m10-channel-window.h"
#include "m10-context-call.h"

int trace_ioctl(int fd, unsigned long request, unsigned long arg) __asm__("ioctl");
int trace_ioctl(int fd, unsigned long request, unsigned long arg)
{
    int tracing = request == 0xc020462aUL && arg;
    int original_errno = errno;
    unsigned long sequence = 0;
    if (tracing) {
        const struct rm_control *c = (const void *)arg;
        if (c->command == NV2080_CTRL_CMD_MC_GET_ARCH_INFO &&
            c->size == ARCH_INFO_REPLY_BYTES) {
            sequence = ++arch_call_sequence;
            record_arch_info(c, "in", sequence);
        }
    }
    errno = original_errno;
    int rc = FORWARD_IOCTL(fd, request, arg);
    int saved_errno = errno;
    record_context_call(request, arg, rc);
    if (request == 0x1b && arg)
        record_channel_window(arg, rc);
    if (rc == 0 && tracing && sequence) {
        const struct rm_control *c = (const void *)arg;
        record_arch_info(c, "out", sequence);
    } else if (rc != 0 && tracing && sequence) {
        const struct rm_control *c = (const void *)arg;
        record_arch_failure(c, sequence, rc, saved_errno);
    }
    errno = saved_errno;
    return rc;
}
