// Compiled SM50 SASS checks a context-owned allocation on each enumerated GPU.
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
extern const unsigned char _binary_smoke_cubin_start[];
extern int cuInit(unsigned), cuDeviceGetCount(int*), cuDeviceGet(int*,int);
extern int cuDeviceGetName(char*,int,int),cuDeviceGetPCIBusId(char*,int,int);
extern int cuCtxCreate_v2(void**,unsigned,int),cuCtxDestroy_v2(void*);
extern int cuMemAlloc_v2(uint64_t*,size_t),cuMemFree_v2(uint64_t);
extern int cuModuleLoadData(void**,const void*),cuModuleGetFunction(void**,void*,const char*);
extern int cuLaunchKernel(void*,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,void*,void**,void**);
extern int cuMemcpyDtoH_v2(void*,uint64_t,size_t);
static int result(int rc,const char *call,int rank){
    printf("CUDA_SMOKE rank=%d call=%s rc=%d\n",rank,call,rc); return rc;
}
#define CALL(name,...) if(result(name(__VA_ARGS__),#name,rank))return 77
int main(void) {
    int rank=-1,count=0;
    setvbuf(stdout,NULL,_IOLBF,0);
    CALL(cuInit,0);
    CALL(cuDeviceGetCount,&count);
    printf("CUDA_SMOKE devices=%d\n",count);
    if(count<1 || count>8)return 77;
    for(rank=0;rank<count;rank++) {
        int dev=-1; char name[96]={0},bus[32]={0};
        void *ctx=NULL,*module=NULL,*fn=NULL;uint64_t ptr=0;uint32_t observed[64]={0};
        CALL(cuDeviceGet,&dev,rank);
        CALL(cuDeviceGetName,name,sizeof(name),dev);CALL(cuDeviceGetPCIBusId,bus,sizeof(bus),dev);
        printf("CUDA_SMOKE rank=%d device=%s bus=%s\n",rank,name,bus);
        if(strcmp(name,"Tesla M10"))return 1;
        CALL(cuCtxCreate_v2,&ctx,0,dev);
        CALL(cuModuleLoadData,&module,_binary_smoke_cubin_start);
        CALL(cuModuleGetFunction,&fn,module,"write_pattern");
        CALL(cuMemAlloc_v2,&ptr,sizeof(observed));
        void *args[]={&ptr};
        CALL(cuLaunchKernel,fn,1,1,1,64,1,1,0,NULL,args,NULL);
        CALL(cuMemcpyDtoH_v2,observed,ptr,sizeof(observed));
        for(unsigned i=0;i<64;i++)if(observed[i]!=i*17+103)return 1;
        printf("CUDA_SMOKE rank=%d verified_words=64\n",rank);
        CALL(cuMemFree_v2,ptr);CALL(cuCtxDestroy_v2,ctx);
    }
    return 0;
}
