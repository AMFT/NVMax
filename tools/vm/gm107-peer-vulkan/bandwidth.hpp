// Included in the single-file Linux probe, reusing its fd, DRM and Vulkan lifetimes.
namespace bandwidth {
using Clock=std::chrono::steady_clock;
constexpr unsigned objects=8, chunks=16, group_size=128, groups=128;
constexpr unsigned lanes=groups*group_size, object_words=lanes*chunks;
constexpr VkDeviceSize object_bytes=object_words*sizeof(uint32_t);
constexpr VkDeviceSize witness_bytes=lanes*sizeof(uint32_t);
constexpr VkDeviceSize total_bytes=objects*object_bytes, output_bytes=objects*witness_bytes;
constexpr unsigned trials=6;
static_assert(object_bytes==1024*1024 && total_bytes==8*1024*1024);
using Samples=std::array<double,trials>;
double elapsed(Clock::time_point t) {
    return std::chrono::duration<double,std::nano>(Clock::now()-t).count();
}
double median(Samples samples) {
    std::sort(samples.begin(),samples.end());
    return (samples[2]+samples[3])/2;
}
std::vector<uint32_t> fixture() {
    std::vector<uint32_t> data(objects*object_words);
    uint32_t state=0x1a4fc9b3;
    for(auto &v:data) {
        state ^= state<<13;
        state ^= state>>17;
        state ^= state<<5;
        v=state;
    }
    return data;
}
// Iterate by source address once, independent of the shader's lane-major loop.
std::vector<uint32_t> reference(const std::vector<uint32_t> &data,uint32_t nonce) {
    std::vector<uint32_t> expected(objects*lanes);
    for(size_t i=0;i<data.size();i++) {
        const unsigned chunk=(i%object_words)/lanes;
        const size_t output=(i/object_words)*lanes+(i%lanes);
        expected[output]+=data[i]^(nonce+0x9e3779b9u*chunk);
    }
    return expected;
}
struct Backing {
    // Reverse destruction releases all Vulkan imports before their owners.
    std::array<Owner,objects> owners;
    std::array<std::unique_ptr<Buffer>,objects> inputs;
    std::array<VkDescriptorSet,objects> sets{};
    Buffer witness;
    explicit Backing(Device &v):witness(v){}
    void init(Device &v,const std::string &id,const std::vector<uint32_t> &data,
              VkDescriptorPool pool,VkDescriptorSetLayout layout) {
        witness.init(VK_BUFFER_USAGE_STORAGE_BUFFER_BIT|VK_BUFFER_USAGE_TRANSFER_SRC_BIT,
                     VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT,-1,0,output_bytes);
        for(unsigned i=0;i<objects;i++) {
            auto &owner=owners[i];
            owner.create(id,1024);
            require(owner.bo.size==object_bytes,"unexpected 1 MiB owner allocation geometry");
            owner.write(data.data()+i*object_words,object_bytes);
            inputs[i]=std::make_unique<Buffer>(v);
            inputs[i]->init(usage,0,owner.dma.fd,owner.bo.size,object_bytes);
            VkDescriptorSetAllocateInfo ai{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
            ai.descriptorPool=pool; ai.descriptorSetCount=1; ai.pSetLayouts=&layout;
            check(vkAllocateDescriptorSets(v.d,&ai,&sets[i]),"allocate bandwidth descriptor");
            VkDescriptorBufferInfo buffers[2]={{inputs[i]->buf,0,object_bytes},
                                               {witness.buf,i*witness_bytes,witness_bytes}};
            VkWriteDescriptorSet writes[2]{};
            for(unsigned j=0;j<2;j++) {
                writes[j].sType=VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
                writes[j].dstSet=sets[i]; writes[j].dstBinding=j;
                writes[j].descriptorCount=1; writes[j].descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
                writes[j].pBufferInfo=&buffers[j];
            }
            vkUpdateDescriptorSets(v.d,2,writes,0,nullptr);
        }
    }
};
struct Sweep {
    Device &v;
    VkPipelineLayout pl{};
    VkPipeline pipeline{};
    VkDescriptorSetLayout layout{};
    VkDescriptorPool pool{};
    VkCommandBuffer cmd{};
    VkFence fence{};
    VkQueryPool query{};
    unsigned valid_bits=0;
    float period=0;
    Cleanup scope;
    explicit Sweep(Device &device):v(device){}
    void init(const std::vector<uint32_t> &spv) {
        VkPhysicalDeviceExternalBufferInfo ei{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_BUFFER_INFO};
        ei.usage=usage; ei.handleType=handle_type;
        VkExternalBufferProperties ep{VK_STRUCTURE_TYPE_EXTERNAL_BUFFER_PROPERTIES};
        vkGetPhysicalDeviceExternalBufferProperties(v.pd,&ei,&ep);
        require((ep.externalMemoryProperties.externalMemoryFeatures&VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT) &&
                (ep.externalMemoryProperties.compatibleHandleTypes&handle_type),"external buffer import unavailable");
        VkPhysicalDeviceProperties props{};
        vkGetPhysicalDeviceProperties(v.pd,&props);
        require(witness_bytes%props.limits.minStorageBufferOffsetAlignment==0 &&
                object_bytes<=props.limits.maxStorageBufferRange,"storage buffer geometry not supported");
        uint32_t count=0;
        vkGetPhysicalDeviceQueueFamilyProperties(v.pd,&count,nullptr);
        std::vector<VkQueueFamilyProperties> families(count);
        vkGetPhysicalDeviceQueueFamilyProperties(v.pd,&count,families.data());
        valid_bits=families[v.family].timestampValidBits;
        period=props.limits.timestampPeriod;
        if(valid_bits && period>0) {
            VkQueryPoolCreateInfo qi{VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO};
            qi.queryType=VK_QUERY_TYPE_TIMESTAMP; qi.queryCount=2;
            check(vkCreateQueryPool(v.d,&qi,nullptr,&query),"bandwidth timestamp pool");
            scope.actions.push_back([this]{vkDestroyQueryPool(v.d,query,nullptr);});
        }
        make_compute_pipeline(v,spv,sizeof(uint32_t),scope,layout,pl,pipeline);
        VkDescriptorPoolSize size{VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,4*objects};
        VkDescriptorPoolCreateInfo pi{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
        pi.maxSets=2*objects; pi.poolSizeCount=1; pi.pPoolSizes=&size;
        check(vkCreateDescriptorPool(v.d,&pi,nullptr,&pool),"bandwidth descriptor pool");
        scope.actions.push_back([this]{vkDestroyDescriptorPool(v.d,pool,nullptr);});
        VkCommandPoolCreateInfo cp{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
        cp.flags=VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT; cp.queueFamilyIndex=v.family;
        VkCommandPool commands{};
        check(vkCreateCommandPool(v.d,&cp,nullptr,&commands),"bandwidth command pool");
        scope.actions.push_back([this,commands]{vkDestroyCommandPool(v.d,commands,nullptr);});
        VkCommandBufferAllocateInfo ca{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
        ca.commandPool=commands; ca.level=VK_COMMAND_BUFFER_LEVEL_PRIMARY; ca.commandBufferCount=1;
        check(vkAllocateCommandBuffers(v.d,&ca,&cmd),"bandwidth command buffer");
        VkFenceCreateInfo fi{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
        check(vkCreateFence(v.d,&fi,nullptr,&fence),"bandwidth fence");
        scope.actions.push_back([this]{vkDestroyFence(v.d,fence,nullptr);});
    }
    // Returns the GPU timestamp interval and the host submit-to-readback-fence interval, in ns.
    std::array<double,2> sample(const Backing &b,Buffer &staging,uint32_t nonce,bool first) {
        check(vkResetCommandBuffer(cmd,0),"reset bandwidth commands");
        VkCommandBufferBeginInfo begin{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
        check(vkBeginCommandBuffer(cmd,&begin),"begin bandwidth commands");
        constexpr auto ignored=VK_QUEUE_FAMILY_IGNORED;
        barrier(cmd,staging.buf,ignored,ignored,VK_ACCESS_HOST_WRITE_BIT,VK_ACCESS_TRANSFER_WRITE_BIT,
                VK_PIPELINE_STAGE_HOST_BIT,VK_PIPELINE_STAGE_TRANSFER_BIT,output_bytes);
        if(first) {
            for(const auto &in:b.inputs)
                barrier(cmd,in->buf,ignored,ignored,VK_ACCESS_HOST_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
                        VK_PIPELINE_STAGE_HOST_BIT,VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,object_bytes);
        }
        if(query) {
            vkCmdResetQueryPool(cmd,query,0,2);
            vkCmdWriteTimestamp(cmd,VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,query,0);
        }
        vkCmdBindPipeline(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,pipeline);
        vkCmdPushConstants(cmd,pl,VK_SHADER_STAGE_COMPUTE_BIT,0,sizeof(nonce),&nonce);
        for(auto set:b.sets) {
            vkCmdBindDescriptorSets(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,pl,0,1,&set,0,nullptr);
            vkCmdDispatch(cmd,groups,1,1);
        }
        if(query) vkCmdWriteTimestamp(cmd,VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,query,1);
        // Hold the readback copy behind both the compute work and the end timestamp.
        barrier(cmd,b.witness.buf,ignored,ignored,VK_ACCESS_SHADER_WRITE_BIT,VK_ACCESS_TRANSFER_READ_BIT,
                VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,VK_PIPELINE_STAGE_TRANSFER_BIT,output_bytes);
        VkBufferCopy region{0,0,output_bytes};
        vkCmdCopyBuffer(cmd,b.witness.buf,staging.buf,1,&region);
        barrier(cmd,staging.buf,ignored,ignored,VK_ACCESS_TRANSFER_WRITE_BIT,VK_ACCESS_HOST_READ_BIT,
                VK_PIPELINE_STAGE_TRANSFER_BIT,VK_PIPELINE_STAGE_HOST_BIT,output_bytes);
        check(vkEndCommandBuffer(cmd),"end bandwidth commands");
        check(vkResetFences(v.d,1,&fence),"reset bandwidth fence");
        VkSubmitInfo submit{VK_STRUCTURE_TYPE_SUBMIT_INFO};
        submit.commandBufferCount=1; submit.pCommandBuffers=&cmd;
        const auto start=Clock::now();
        check(vkQueueSubmit(v.q,1,&submit,fence),"submit bandwidth sweep");
        wait_dispatch(v,fence);
        const double host=elapsed(start);
        double gpu=0;
        if(query) {
            uint64_t raw[2]{};
            check(vkGetQueryPoolResults(v.d,query,0,2,sizeof(raw),raw,sizeof(raw[0]),VK_QUERY_RESULT_64_BIT),
                  "bandwidth timestamp results");
            uint64_t delta=raw[1]-raw[0];
            if(valid_bits<64) delta&=(UINT64_C(1)<<valid_bits)-1;
            if(!delta) throw std::runtime_error("invalid zero timestamp interval");
            gpu=double(delta)*period;
        }
        return {gpu,host};
    }
};
void run(VkPhysicalDevice pd,const std::string &remote,const std::string &reader,const std::vector<uint32_t> &spv) {
    const auto started=Clock::now();
    Device v; v.open(pd,true);
    Sweep sweep(v); sweep.init(spv);
    const auto data=fixture();
    Backing local(v),peer(v);
    local.init(v,reader,data,sweep.pool,sweep.layout);
    peer.init(v,remote,data,sweep.pool,sweep.layout);
    Buffer staging(v);
    staging.init(VK_BUFFER_USAGE_TRANSFER_DST_BIT,VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT|VK_MEMORY_PROPERTY_HOST_COHERENT_BIT,
                 -1,0,output_bytes);
    void *mapping=nullptr;
    check(vkMapMemory(v.d,staging.mem,0,output_bytes,0,&mapping),"map bandwidth witnesses");
    Cleanup unmap; unmap.actions.push_back([&]{vkUnmapMemory(v.d,staging.mem);});
    std::cout<<std::fixed<<std::setprecision(3)<<"bandwidth_setup reader="<<reader<<" remote_owner="<<remote
             <<" allocations_per_backing="<<objects<<" bytes_per_allocation="<<object_bytes
             <<" bytes_per_sample="<<total_bytes<<" output_bytes="<<output_bytes
             <<" timestamp_valid_bits="<<sweep.valid_bits<<" timestamp_period_ns="<<sweep.period
             <<" setup_ms="<<elapsed(started)/1e6<<std::endl;
    std::array<Samples,2> gpu_rates{},host_rates{};
    for(unsigned round=0;round<=trials;round++) {
        const auto nonce=0xa27d23f1u+round*0x5317b2fbu;
        const auto expected=reference(data,nonce);
        for(unsigned slot=0;slot<2;slot++) {
            // Reverse order each round; three measured pairs start on either backing.
            const unsigned kind=(round+slot)%2;
            const auto &backing=kind?peer:local;
            // Reject stale readback even when two backings use identical data and nonce.
            auto destination=static_cast<uint32_t*>(mapping);
            for(size_t i=0;i<expected.size();i++) destination[i]=~expected[i];
            _mm_sfence();
            const auto times=sweep.sample(backing,staging,nonce,round==0);
            const auto got=static_cast<const uint32_t*>(mapping);
            for(size_t i=0;i<expected.size();i++)
                if(got[i]!=expected[i])
                    throw std::runtime_error("bandwidth witness mismatch backing="+std::to_string(kind)+
                        " round="+std::to_string(round)+" word="+std::to_string(i)+" got="+
                        std::to_string(got[i])+" expected="+std::to_string(expected[i]));
            const double gpu_rate=times[0]>0?total_bytes/times[0]:0;
            const double host_rate=total_bytes/times[1];
            std::cout<<"bw_sample backing="<<(kind?"remote":"local")<<" warmup="<<(round==0)
                     <<" round="<<round<<" slot="<<slot<<" gpu_ns="<<times[0]<<" gpu_GBps="<<gpu_rate
                     <<" host_submit_readback_ns="<<times[1]<<" host_GBps="<<host_rate
                     <<" checked_words="<<expected.size()<<std::endl;
            if(round) {gpu_rates[kind][round-1]=gpu_rate; host_rates[kind][round-1]=host_rate;}
        }
    }
    std::cout<<"PASS bandwidth reader="<<reader<<" remote_owner="<<remote<<" bytes_per_sample="<<total_bytes
             <<" paired_trials="<<trials<<" gpu_timestamps="<<bool(sweep.query)
             <<" local_median_gpu_GBps="<<median(gpu_rates[0])<<" remote_median_gpu_GBps="<<median(gpu_rates[1])
             <<" local_median_host_GBps="<<median(host_rates[0])<<" remote_median_host_GBps="<<median(host_rates[1])
             <<" total_ms="<<elapsed(started)/1e6<<std::endl;
}
} // namespace bandwidth
