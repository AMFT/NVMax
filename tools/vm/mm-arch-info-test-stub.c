// A stand-in for the nvidia driver's ioctl, for verifying the arch-info
// observer's interception without a GPU.
//
// The stub answers the architecture-information control with the bytes the
// original's handler produces on the M10: architecture 0x110, implementation 7,
// revision 0xa2, subrevision 2, and the three bytes the original's RM leaves
// zeroed. It is a test fixture, not a driver: it is preloaded behind the
// observer's test build, which forwards to the next ioctl in the chain.
//
// Build:
//   cc -O2 -Wall -Wextra -Werror -shared -fPIC -o mm-arch-info-test-stub.so mm-arch-info-test-stub.c
#define _GNU_SOURCE
#include <errno.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>

struct rm_control {
    uint32_t client, object, command, flags;
    uint64_t params;
    uint32_t size, status;
};

#define NV_IOCTL_MAGIC 'F'
#define NV_ESC_RM_CONTROL 0x2a
#define NV2080_CTRL_CMD_MC_GET_ARCH_INFO 0x20801701U
#define ARCH_INFO_REPLY_BYTES 16U

/* The answer the original's handler produces on the M10. */
static const unsigned char arch_info_reply[ARCH_INFO_REPLY_BYTES] = {
    0x10, 0x01, 0x00, 0x00,     /* architecture 0x110 */
    0x07, 0x00, 0x00, 0x00,     /* implementation 7   */
    0xa2, 0x00, 0x00, 0x00,     /* revision 0xa2      */
    0x02, 0x00, 0x00, 0x00,     /* subrevision 2, then three zero bytes */
};

/* The symbol is named ioctl, as the observer's own interception expects, but
 * the function is not the variadic libc declaration: it takes the third
 * argument as the control block, which is what every caller here passes. */
int stub_ioctl(int fd, unsigned long request, unsigned long arg) __asm__("ioctl");

int stub_ioctl(int fd, unsigned long request, unsigned long arg)
{
    (void)fd;
    /* MM_ARCH_INFO_STUB_FAIL makes the call fail, so that the observer's
     * failure record can be exercised without a GPU. */
    if (getenv("MM_ARCH_INFO_STUB_FAIL")) {
        errno = EIO;
        return -1;
    }
    unsigned long control = _IOWR(NV_IOCTL_MAGIC, NV_ESC_RM_CONTROL, struct rm_control);
    if (request != control) {
        errno = EINVAL;
        return -1;
    }
    struct rm_control *c = (struct rm_control *)arg;
    if (c->command != NV2080_CTRL_CMD_MC_GET_ARCH_INFO ||
        c->size != ARCH_INFO_REPLY_BYTES) {
        c->status = 0x56;       /* NV_ERR_NOT_SUPPORTED */
        return 0;
    }
    memcpy((void *)(uintptr_t)c->params, arch_info_reply, ARCH_INFO_REPLY_BYTES);
    c->status = 0;
    return 0;
}
