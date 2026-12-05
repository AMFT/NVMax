#include <dlfcn.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    if (strcmp(argv[1], "icd") == 0 || strcmp(argv[1], "icd-empty") == 0) {
        void *loader = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
        void *vendor = dlopen("libGLX_nvidia.so.0", RTLD_NOW | RTLD_LOCAL);
        typedef void *(*icd_proc)(void *, const char *);
        icd_proc get = vendor ? (icd_proc)dlsym(vendor, "vk_icdGetInstanceProcAddr") : NULL;
        if (!loader || !get || !dlsym(loader, "vkCreateInstance") ||
            !dlopen("libGLdispatch.so.0", RTLD_NOW | RTLD_LOCAL) ||
            (!get(NULL, "vkCreateInstance") && strcmp(argv[1], "icd-empty") != 0)) {
            fprintf(stderr, "Vulkan loader or ICD unavailable: %s\n", dlerror());
            return 1;
        }
        puts("NVR|ICD|loader-and-NVIDIA-entrypoints");
        return 0;
    }
    const char *program = NULL;
    if (strcmp(argv[1], "tester") == 0) program="/tester";
    else if (strcmp(argv[1], "matrix") == 0) program="/matrix";
    else if (strcmp(argv[1], "stream") == 0) program="/stream";
    else if (strcmp(argv[1], "egl-activation") == 0) program="/egl-activation";
    else return 2;
    if (setgroups(0, NULL) || setgid(65534) || setuid(65534) ||
        prctl(PR_SET_NO_NEW_PRIVS,1,0,0,0)) {perror("drop privileges"); return 1;}
    argv[1] = (char *)program;
    execv(argv[1], argv + 1);
    perror("exec tester");
    return 1;
}
