/* Disposable native-client observer. Read only the fixed UVM registration
 * fields of this process, after ioctl has returned. Leave argv untouched. */
#include <inttypes.h>
#include <sys/uio.h>
static void record_channel_window(unsigned long arg, int rc)
{
    struct {
        uint8_t uuid[16];
        uint32_t fd, client, channel, padding;
        uint64_t base, length;
        uint32_t status, tail;
    } block;
    _Static_assert(sizeof(block) == 0x38, "UVM_REGISTER_CHANNEL layout");
    struct iovec dst = { &block, sizeof(block) };
    struct iovec src = { (void *)arg, sizeof(block) };
    if (process_vm_readv(getpid(), &dst, 1, &src, 1, 0) != sizeof(block))
        return;
    FILE *log = arch_log_open();
    fprintf(log, "channel-window channel=%#" PRIx32 " base=%#" PRIx64
            " length=%#" PRIx64 " rc=%d status=%#" PRIx32 "\n",
            block.channel, block.base, block.length, rc, block.status);
    fclose(log);
}
