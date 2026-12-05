/* Observe the CUDA client's own completed controls without touching their buffers. */
static void record_context_call(unsigned long request, unsigned long arg, int rc)
{
    uint32_t command, status;
    if (!arg || rc != 0)
        return;
    if (request == 0xc020462aUL) {
        struct rm_control block;
        struct iovec dst = { &block, sizeof(block) }, src = { (void *)arg, sizeof(block) };
        if (process_vm_readv(getpid(), &dst, 1, &src, 1, 0) != sizeof(block))
            return;
        command = block.command;
        status = block.status;
        if (command != 0x20801702 && command != 0x2080200a &&
            command != 0x83de0309 && command != 0x801909)
            return;
    } else if (request == 0x21) {
        /* UVM_MAP_EXTERNAL_ALLOCATION.rmStatus, after hMemory. */
        struct iovec dst = { &status, sizeof(status) };
        struct iovec src = { (void *)(arg + 0x242c), sizeof(status) };
        if (process_vm_readv(getpid(), &dst, 1, &src, 1, 0) != sizeof(status))
            return;
        command = 0x21;
    } else {
        return;
    }
    long tid = syscall(SYS_gettid);
    FILE *log = arch_log_open();
    fprintf(log, "context-call thread=%ld leader=%d command=%#x status=%#x\n",
            tid, tid == (long)getpid(), command, status);
    fclose(log);
}
