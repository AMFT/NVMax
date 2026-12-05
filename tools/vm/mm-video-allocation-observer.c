// Linux x86-64 observer for NV01_MEMORY_LOCAL_USER in the isolated CUDA guest.
#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>

struct rm_alloc {
    uint32_t client, parent, handle, class_id;
    uint64_t params, rights;
    uint32_t size, flags, status, pad;
};
_Static_assert(sizeof(struct rm_alloc) == 48, "RM allocation wrapper");

static int copy_local(void *dst, uintptr_t src, size_t size)
{
    struct iovec local = {dst, size}, remote = {(void *)src, size};
    return process_vm_readv(getpid(), &local, 1, &remote, 1, 0) == (ssize_t)size;
}

static void record(const char *phase, uintptr_t arg)
{
    struct rm_alloc alloc;
    if (!copy_local(&alloc, arg, sizeof(alloc)) || alloc.class_id != 0x40)
        return;
    const char *path = getenv("NV_ARCH_INFO_LOG");
    if (!path) return;
    FILE *out = fopen(path, "a");
    if (!out) return;
    unsigned char data[128];  // class 0x40 schema, also used when size is implicit
    uint32_t length = alloc.size ? alloc.size : sizeof(data);
    fprintf(out, "video-%s handle=%#x size=%u status=%#x ", phase, alloc.handle, alloc.size, alloc.status);
    if (length <= sizeof(data) && copy_local(data, alloc.params, length)) {
        fputs("bytes=", out);
        for (unsigned i = 0; i < length; ++i) fprintf(out, "%02x", data[i]);
    } else {
        fputs("unavailable", out);
    }
    fputc('\n', out);
    fclose(out);
}

int observe_ioctl(int fd, unsigned long request, unsigned long arg) __asm__("ioctl");
int observe_ioctl(int fd, unsigned long request, unsigned long arg)
{
    int saved = errno;
    if (request == 0xc030462bUL) record("in", arg);
    errno = saved;
    int rc = syscall(SYS_ioctl, fd, request, arg);
    saved = errno;
    if (request == 0xc030462bUL) record(rc < 0 ? "error" : "out", arg);
    errno = saved;
    return rc;
}
