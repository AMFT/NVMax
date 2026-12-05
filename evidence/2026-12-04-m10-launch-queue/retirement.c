#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/mman.h>
#include <unistd.h>

/* Same isolated guest BDF as the launch sampler. Only read after client exit. */
int main(void)
{
    const char *path = "/sys/bus/pci/devices/0000:01:00.0/resource0";
    const size_t bytes = 0x801000;
    int fd = open(path, O_RDONLY | O_SYNC);
    if (fd < 0) return 1;
    volatile const uint32_t *bar = mmap(NULL, bytes, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (bar == MAP_FAILED) return 1;
    const unsigned regs[] = {0x2284, 0x22a4, 0x2630, 0x2634, 0x2640, 0x3080, 0x3084,
                             0x40120, 0x42120, 0x400500, 0x400700, 0x409b00, 0x100c10};
    for (size_t i = 0; i < sizeof regs / sizeof regs[0]; ++i)
        printf("after_client reg=%06x value=%08x\n", regs[i], bar[regs[i] / 4]);
    for (unsigned ch = 0; ch < 12; ++ch) {
        unsigned at = (0x800000 + 8 * ch) / 4;
        printf("after_client chid=%u instance=%08x status=%08x\n", ch, bar[at], bar[at + 1]);
    }
    return munmap((void *)bar, bytes) != 0;
}
