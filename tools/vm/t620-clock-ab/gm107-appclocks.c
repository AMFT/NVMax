// NVML factory-bin clock experiment for a disposable guest with eight M10s.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
typedef void *Device;
typedef unsigned U;
extern int nvmlInit_v2(void),nvmlShutdown(void),nvmlDeviceGetCount_v2(U*);
extern int nvmlDeviceGetHandleByIndex_v2(U,Device*),nvmlDeviceGetUUID(Device,char*,U),nvmlDeviceGetName(Device,char*,U);
extern int nvmlDeviceGetApplicationsClock(Device,U,U*),nvmlDeviceGetDefaultApplicationsClock(Device,U,U*);
extern int nvmlDeviceGetMaxClockInfo(Device,U,U*),nvmlDeviceGetClockInfo(Device,U,U*);
extern int nvmlDeviceGetSupportedMemoryClocks(Device,U*,U*),nvmlDeviceGetSupportedGraphicsClocks(Device,U,U*,U*);
extern int nvmlDeviceGetAutoBoostedClocksEnabled(Device,U*,U*),nvmlDeviceSetAutoBoostedClocksEnabled(Device,U);
extern int nvmlDeviceResetApplicationsClocks(Device),nvmlDeviceSetApplicationsClocks(Device,U,U);
enum { GFX=0, MEM=2, N=8, BINS=1024, UNSUPPORTED=3 };
typedef struct {
    char uuid[96];U previous_g,previous_m,boost,target_g,target_m;
    int have_apps,have_boost,used_apps,used_boost;
} Clock;
static const char path[]="/tmp/gm107-appclocks.state";
static int inspect(Device d,Clock *c) {
    U cap_g=0,cap_m=0,size=BINS,freq[BINS],current_g=0,current_m=0,default_g=0,default_m=0,default_boost=0;
    int a=nvmlDeviceGetApplicationsClock(d,GFX,&c->previous_g);
    int b=nvmlDeviceGetApplicationsClock(d,MEM,&c->previous_m);
    int t=nvmlDeviceGetAutoBoostedClocksEnabled(d,&c->boost,&default_boost);
    c->have_apps=(!a&&!b);c->have_boost=!t;
    int dg=nvmlDeviceGetDefaultApplicationsClock(d,GFX,&default_g);
    int dm=nvmlDeviceGetDefaultApplicationsClock(d,MEM,&default_m);
    int mg=nvmlDeviceGetMaxClockInfo(d,GFX,&cap_g),mm=nvmlDeviceGetMaxClockInfo(d,MEM,&cap_m);
    int cg=nvmlDeviceGetClockInfo(d,GFX,&current_g),cm=nvmlDeviceGetClockInfo(d,MEM,&current_m);
    int m=nvmlDeviceGetSupportedMemoryClocks(d,&size,freq);
    if(!m&&!mm && size<=BINS)for(U j=0;j<size;j++)if(freq[j]<=cap_m && freq[j]>c->target_m)c->target_m=freq[j];
    size=BINS;int g=c->target_m?nvmlDeviceGetSupportedGraphicsClocks(d,c->target_m,&size,freq):-1;
    if(!g&&!mg && size<=BINS)for(U j=0;j<size;j++)if(freq[j]<=cap_g && freq[j]>c->target_g)c->target_g=freq[j];
    printf("CLOCK_CAPS uuid=%s app_rc=%d,%d app=%u,%u default_rc=%d,%d default=%u,%u boost_rc=%d boost=%u default_boost=%u max_rc=%d,%d max=%u,%u factory_enum_rc=%d,%d target=%u,%u current_rc=%d,%d current=%u,%u order=core,memory\n",
           c->uuid,a,b,c->previous_g,c->previous_m,dg,dm,default_g,default_m,t,c->boost,default_boost,mg,mm,cap_g,cap_m,g,m,c->target_g,c->target_m,cg,cm,current_g,current_m);
    return 0;
}
static int restore(Device d,Clock *c) {
    int r=0;U g=0,m=0,cur=0,def=0;
    if(c->used_apps){
        r=c->have_apps?nvmlDeviceSetApplicationsClocks(d,c->previous_m,c->previous_g):nvmlDeviceResetApplicationsClocks(d);
        printf("CLOCK_RESTORE uuid=%s apps_rc=%d\n",c->uuid,r);
        if(r)return 1;
        if(c->have_apps && (nvmlDeviceGetApplicationsClock(d,GFX,&g)||nvmlDeviceGetApplicationsClock(d,MEM,&m)||g!=c->previous_g||m!=c->previous_m))return 1;
    }
    if(c->have_boost && (c->used_apps||c->used_boost)){
        if(nvmlDeviceGetAutoBoostedClocksEnabled(d,&cur,&def))return 1;
        if(cur!=c->boost && (nvmlDeviceSetAutoBoostedClocksEnabled(d,c->boost)||nvmlDeviceGetAutoBoostedClocksEnabled(d,&cur,&def)||cur!=c->boost))return 1;
    }
    return 0;
}
int main(int argc,char **argv) {
    if(argc!=2)return 1;
    int get=!strcmp(argv[1],"inspect"), apply=!strcmp(argv[1],"apply"),undo=!strcmp(argv[1],"restore");
    if(!get&&!apply&&!undo)return 1;
    if(!get && geteuid()!=0)return 1;
    setvbuf(stdout,NULL,_IOLBF,0);
    Clock c[N]={0};Device dev[N];U n=0;
    int init=nvmlInit_v2(), rc=init?init:nvmlDeviceGetCount_v2(&n);
    if(rc||n!=N){printf("CLOCK_INIT rc=%d count=%u\n",rc,n);return 77;}
    for(U i=0;i<n;i++){
        char name[96];
        if(nvmlDeviceGetHandleByIndex_v2(i,&dev[i])||nvmlDeviceGetUUID(dev[i],c[i].uuid,sizeof(c[i].uuid))||nvmlDeviceGetName(dev[i],name,sizeof(name))||strcmp(name,"Tesla M10"))return 1;
        inspect(dev[i],&c[i]);
    }
    if(get)return nvmlShutdown()!=0;
    int fd=open(path,undo?O_RDONLY|O_NOFOLLOW:O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW,0600);
    if(fd<0){if(undo&&errno==ENOENT)return 0;perror(path);return 1;}
    if(undo){
        Clock stored[N];
        if(read(fd,stored,sizeof(stored))!=sizeof(stored))return 1;
        close(fd);
        for(U i=0;i<n;i++)if(memcmp(stored[i].uuid,c[i].uuid,sizeof(c[i].uuid)))return 1;
        for(U i=0;i<n;i++)rc|=restore(dev[i],&stored[i]);
        if(!rc)unlink(path);
        return rc;
    }
    int changed=0;
    for(U i=0;i<n;i++){
        Clock *p=&c[i];U g=0,m=0,b=0,df=0;int a=UNSUPPORTED;
        if(p->target_g&&p->target_m){
            if(p->have_apps && p->previous_g==p->target_g && p->previous_m==p->target_m)continue;
            a=nvmlDeviceSetApplicationsClocks(dev[i],p->target_m,p->target_g);
            printf("CLOCK_SET uuid=%s core=%u mem=%u rc=%d\n",p->uuid,p->target_g,p->target_m,a);
            if(!a){
                p->used_apps=1;
                if(nvmlDeviceGetApplicationsClock(dev[i],GFX,&g)||nvmlDeviceGetApplicationsClock(dev[i],MEM,&m)||g!=p->target_g||m!=p->target_m){rc=77;break;}
                ++changed;continue;
            }
        }
        if(a==UNSUPPORTED && p->have_boost && !p->boost){
            a=nvmlDeviceSetAutoBoostedClocksEnabled(dev[i],1);
            printf("CLOCK_SET_BOOST uuid=%s rc=%d\n",p->uuid,a);
            if(!a){p->used_boost=1;if(nvmlDeviceGetAutoBoostedClocksEnabled(dev[i],&b,&df)||b!=1){rc=77;break;}++changed;continue;}
        }
        rc=(a==UNSUPPORTED?77:1);break;
    }
    if(!rc && !changed)rc=77;
    if(write(fd,c,sizeof(c))!=sizeof(c) || fsync(fd))rc=1;
    close(fd);
    if(rc){int restored=0;for(U i=0;i<n;i++)restored|=restore(dev[i],&c[i]);if(restored)return 1;unlink(path);}
    printf("CLOCK_APPLY changed=%d rc=%d\n",changed,rc);
    return rc;
}
