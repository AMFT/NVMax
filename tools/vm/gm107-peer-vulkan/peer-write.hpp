// Included after bandwidth.hpp to share its device queue, timestamp and pipeline lifetimes.
namespace peer_write {
constexpr unsigned max_objects=4, max_bytes=1024u*1024u, warmups=1, trials=6;
constexpr uint32_t canary=0xf0b36e12u;
using Clock=std::chrono::steady_clock;
uint32_t expected(unsigned i,uint32_t seed) {
    return (uint32_t(i)*2654435769u ^ seed) + 1374496523u;
}

struct Destination {
    std::array<Owner,max_objects> owners;
    std::array<std::unique_ptr<Buffer>,max_objects> views;
    std::array<VkDescriptorSet,max_objects> sets{};
    std::vector<uint32_t> snapshot;
    const unsigned objects, per_object;
    Destination(unsigned total):snapshot(std::min(total,max_bytes)/4),
        objects((total+max_bytes-1)/max_bytes),per_object(std::min(total,max_bytes)) {}
    void init(Device &v,bandwidth::Sweep &s,const std::string &owner) {
        for(unsigned i=0;i<objects;++i) {
            auto &o=owners[i];
            o.create(owner,std::max(64u,per_object/1024));
            require(o.bo.size>=per_object && o.bo.size<=max_bytes,"bad target allocation geometry");
            std::vector<uint32_t> initial(o.bo.size/4,canary);
            o.write(initial.data(),o.bo.size);
            views[i]=std::make_unique<Buffer>(v);
            views[i]->init(usage,0,o.dma.fd,o.bo.size,per_object);
            VkDescriptorSetAllocateInfo ai{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
            ai.descriptorPool=s.pool; ai.descriptorSetCount=1; ai.pSetLayouts=&s.layout;
            check(vkAllocateDescriptorSets(v.d,&ai,&sets[i]),"allocate store descriptor");
            VkDescriptorBufferInfo info{views[i]->buf,0,per_object};
            VkWriteDescriptorSet write{VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET};
            write.dstSet=sets[i]; write.dstBinding=1; write.descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
            write.descriptorCount=1; write.pBufferInfo=&info;
            vkUpdateDescriptorSets(v.d,1,&write,0,nullptr);
        }
    }
    void observe(unsigned object,uint32_t seed) {
        auto &o=owners[object];
        dma_buf_sync sync{DMA_BUF_SYNC_START|DMA_BUF_SYNC_READ};
        syscheck(ioctl(o.dma.fd,DMA_BUF_IOCTL_SYNC,&sync),"begin exporter CPU observation");
        // This is the original GEM mapping; no Vulkan copy/readback command was submitted.
        _mm_lfence();
        std::memcpy(snapshot.data(),o.mapped,per_object);
        uint32_t guard=canary;
        if(per_object<o.bo.size)
            std::memcpy(&guard,static_cast<const char*>(o.mapped)+per_object,sizeof(guard));
        _mm_lfence();
        sync.flags=DMA_BUF_SYNC_END|DMA_BUF_SYNC_READ;
        syscheck(ioctl(o.dma.fd,DMA_BUF_IOCTL_SYNC,&sync),"end exporter CPU observation");
        if(guard!=canary) throw std::runtime_error("value after destination range changed");
        for(unsigned i=0;i<snapshot.size();++i)
            if(snapshot[i]!=expected(i,seed))
                throw std::runtime_error("exporter word mismatch object="+std::to_string(object)+
                    " index="+std::to_string(i)+" expected="+std::to_string(expected(i,seed))+
                    " observed="+std::to_string(snapshot[i]));
    }
};

std::array<double,3> sample(Device &v,bandwidth::Sweep &s,Destination &dest,uint32_t seed) {
    constexpr auto ignored=VK_QUEUE_FAMILY_IGNORED;
    check(vkResetCommandBuffer(s.cmd,0),"reset store commands");
    VkCommandBufferBeginInfo bi{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    check(vkBeginCommandBuffer(s.cmd,&bi),"begin store commands");
    for(unsigned i=0;i<dest.objects;++i)
        barrier(s.cmd,dest.views[i]->buf,ignored,ignored,VK_ACCESS_HOST_WRITE_BIT|VK_ACCESS_HOST_READ_BIT,
                VK_ACCESS_SHADER_WRITE_BIT,VK_PIPELINE_STAGE_HOST_BIT,VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                dest.per_object);
    vkCmdResetQueryPool(s.cmd,s.query,0,2);
    vkCmdWriteTimestamp(s.cmd,VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,s.query,0);
    vkCmdBindPipeline(s.cmd,VK_PIPELINE_BIND_POINT_COMPUTE,s.pipeline);
    for(unsigned i=0;i<dest.objects;++i) {
        const uint32_t key=seed^(i*0x9573ac2du);
        vkCmdPushConstants(s.cmd,s.pl,VK_SHADER_STAGE_COMPUTE_BIT,0,sizeof(key),&key);
        vkCmdBindDescriptorSets(s.cmd,VK_PIPELINE_BIND_POINT_COMPUTE,s.pl,0,1,&dest.sets[i],0,nullptr);
        vkCmdDispatch(s.cmd,dest.per_object/(128*4),1,1);
    }
    vkCmdWriteTimestamp(s.cmd,VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,s.query,1);
    for(unsigned i=0;i<dest.objects;++i)
        barrier(s.cmd,dest.views[i]->buf,ignored,ignored,VK_ACCESS_SHADER_WRITE_BIT,VK_ACCESS_HOST_READ_BIT,
                VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,VK_PIPELINE_STAGE_HOST_BIT,dest.per_object);
    check(vkEndCommandBuffer(s.cmd),"finish store commands");
    check(vkResetFences(v.d,1,&s.fence),"reset store fence");
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.commandBufferCount=1; si.pCommandBuffers=&s.cmd;
    auto start=Clock::now();
    check(vkQueueSubmit(v.q,1,&si,s.fence),"submit shader stores");
    wait_dispatch(v,s.fence);
    double host=bandwidth::elapsed(start);
    for(unsigned i=0;i<dest.objects;++i) dest.observe(i,seed^(i*0x9573ac2du));
    double verified=bandwidth::elapsed(start);
    uint64_t timestamp[2]{};
    check(vkGetQueryPoolResults(v.d,s.query,0,2,sizeof(timestamp),timestamp,sizeof(uint64_t),
                                VK_QUERY_RESULT_64_BIT),"store timestamps");
    uint64_t delta=timestamp[1]-timestamp[0];
    if(s.valid_bits<64) delta&=(UINT64_C(1)<<s.valid_bits)-1;
    require(delta>0,"zero GPU timestamp interval");
    return {double(delta)*s.period, host, verified};
}

void run(VkPhysicalDevice writer,VkPhysicalDevice target,const std::string &writer_bdf,
         const std::string &target_bdf,const std::vector<uint32_t> &spv) {
    Device v; v.open(writer,true);
    std::cout<<"write_setup writer="<<writer_bdf<<" remote_owner="<<target_bdf
             <<" writer_foreign_ext="<<has_ext(writer,VK_EXT_QUEUE_FAMILY_FOREIGN_EXTENSION_NAME)
             <<" owner_foreign_ext="<<has_ext(target,VK_EXT_QUEUE_FAMILY_FOREIGN_EXTENSION_NAME)
             <<" observer=exporter_cpu owner_gpu_verified=0"<<std::endl;
    for(unsigned size:{4096u,8192u,max_objects*max_bytes}) {
        bandwidth::Sweep s(v); s.init(spv);
        require(s.query,"GPU timestamps unavailable");
        Destination local(size),remote(size);
        local.init(v,s,writer_bdf); remote.init(v,s,target_bdf);
        std::array<std::array<bandwidth::Samples,3>,2> times{};
        for(unsigned round=0;round<warmups+trials;++round) {
            for(unsigned slot=0;slot<2;++slot) {
                const unsigned owner=(round+slot)%2;
                auto &d=owner?remote:local;
                const uint32_t seed=0x9ca16743u+(round*2+owner)*0x79456913u;
                const auto ns=sample(v,s,d,seed);
                if(round>=warmups) {
                    for(unsigned k=0;k<ns.size();++k) times[owner][k][round-warmups]=ns[k];
                }
                std::cout<<std::fixed<<std::setprecision(3)<<"write_sample bytes="<<size
                         <<" backing="<<(owner?"remote":"local")<<" round="<<round<<" slot="<<slot
                         <<" warmup="<<(round<warmups)<<" gpu_ns="<<ns[0]<<" host_fence_ns="<<ns[1]
                         <<" exporter_verified_ns="<<ns[2]<<" checked_words="<<size/4<<std::endl;
            }
        }
        for(unsigned owner=0;owner<2;++owner) {
            const auto &t=times[owner];
            const double gpu=bandwidth::median(t[0]);
            std::cout<<"PASS peer_write writer="<<writer_bdf<<" target_owner="<<(owner?target_bdf:writer_bdf)
                     <<" backing="<<(owner?"remote":"local")<<" bytes="<<size<<" trials="<<trials
                     <<" median_gpu_ns="<<gpu<<" gpu_GBps="<<size/gpu
                     <<" median_fence_ns="<<bandwidth::median(t[1])
                     <<" median_exporter_verified_ns="<<bandwidth::median(t[2])
                     <<" observer=exporter_cpu"<<std::endl;
        }
    }
}
} // namespace peer_write
