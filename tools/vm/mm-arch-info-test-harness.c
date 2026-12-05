// A harness that issues the architecture-information control so that the
// arch-info observer's interception can be verified without a GPU.
//
// The block is seeded with 0xa5 in every byte, as the recorded replay seeded
// its request, so that the reply the observer records is visibly the stub's
// answer and not the seed. This is the harness's own seed; it is not a
// statement about what the live CUDA client sends.
//
// The file descriptor is -1. The stub answers the control, so the call never
// reaches the kernel; if the preload is wrong the call fails with EBADF
// instead of touching a GPU.
//
// Build:
//   cc -O2 -Wall -Wextra -Werror -o mm-arch-info-test-harness mm-arch-info-test-harness.c
#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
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

int main(void)
{
    unsigned char block[ARCH_INFO_REPLY_BYTES];
    memset(block, 0xa5, sizeof(block));

    struct rm_control ctrl;
    memset(&ctrl, 0, sizeof(ctrl));
    ctrl.client = 1;
    ctrl.object = 2;
    ctrl.command = NV2080_CTRL_CMD_MC_GET_ARCH_INFO;
    ctrl.flags = 0;
    ctrl.params = (uintptr_t)block;
    ctrl.size = ARCH_INFO_REPLY_BYTES;
    ctrl.status = 0xffffffffU;

    unsigned long request = _IOWR(NV_IOCTL_MAGIC, NV_ESC_RM_CONTROL, struct rm_control);
    int rc = ioctl(-1, request, &ctrl);

    printf("ioctl rc=%d errno=%d status=%#x\n", rc, errno, ctrl.status);
    printf("block=");
    for (unsigned index = 0; index < ARCH_INFO_REPLY_BYTES; ++index)
        printf("%02x", block[index]);
    printf("\n");
    return rc == 0 ? 0 : 1;
}
