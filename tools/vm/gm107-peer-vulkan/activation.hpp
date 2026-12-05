// One Vulkan queue accesses the source buffer. Its owner only preloads it through a synchronized DRM mapping.
#include <cmath>
#include <cstdlib>
namespace activation {
constexpr uint32_t width=2048, rows=8, guard=0xb1a5742du, row_stride=width+3;
constexpr VkDeviceSize payload_bytes=rows*width*sizeof(uint32_t);
constexpr VkDeviceSize witness_bytes=rows*row_stride*sizeof(uint32_t);
struct Fixture {
    std::array<std::array<uint32_t,5>,rows> tags{};
    std::array<uint32_t,rows*width> inputs{},weights{};
};
template<class T> void read(std::istream &in,T &out) {
    if(!in.read(reinterpret_cast<char *>(&out),sizeof(out))) throw std::runtime_error("truncated activation fixture");
}
Fixture load(const char *path) {
    std::ifstream in(path,std::ios::binary);
    std::array<char,4> magic; read(in,magic);
    std::array<uint32_t,3> geometry; read(in,geometry);
    require(!std::memcmp(magic.data(),"A80P",4) && geometry==std::array<uint32_t,3>{1,width,rows},
            "unexpected activation fixture format");
    Fixture data;
    for(uint32_t r=0;r<rows;r++) {
        read(in,data.tags[r]);
        require(data.tags[r][1]<48 && data.tags[r][2]<32 && data.tags[r][3]<512,"bad activation tags");
        for(auto *target:{data.inputs.data()+r*width,data.weights.data()+r*width})
            if(!in.read(reinterpret_cast<char *>(target),width*4)) throw std::runtime_error("missing activation row");
    }
    require(in.peek()==std::char_traits<char>::eof(),"unexpected activation fixture tail");
    return data;
}
float as_float(uint32_t bits) { float f; std::memcpy(&f,&bits,sizeof(f)); return f; }
void verify(const Fixture &data,const uint32_t *got,uint32_t nonce) {
    for(uint32_t r=0;r<rows;r++) {
        const uint32_t *row=got+r*row_stride;
        if(row[0]!=guard || row[row_stride-1]!=guard) throw std::runtime_error("activation witness guard overwritten");
        double expected=0, magnitude=0;
        for(uint32_t col=0;col<width;col++) {
            uint32_t i=r*width+col;
            if((row[1+col]^(nonce+i*0x9e3779b9u))!=data.inputs[i])
                throw std::runtime_error("GPU consumer activation mismatch at word "+std::to_string(i));
            double term=double(as_float(data.inputs[i]))*as_float(data.weights[i]);
            expected+=term; magnitude+=std::abs(term);
        }
        // Each lane sums 32 products, then six reduce steps; allowance scales with the sum of absolute products.
        double dot=as_float(row[1+width]), limit=5e-6*magnitude+1e-8;
        std::cout<<std::setprecision(10)<<"activation_dot frame="<<data.tags[r][0]<<" layer="<<data.tags[r][1]
                 <<" token="<<data.tags[r][2]<<" expert="<<data.tags[r][3]<<" gate_row="<<data.tags[r][4]
                 <<" gpu="<<dot<<" fp64_reference="<<expected<<" abs_error="<<std::abs(dot-expected)<<" limit="<<limit<<std::endl;
        if(!std::isfinite(dot) || !std::isfinite(expected) || magnitude==0 || std::abs(dot-expected)>limit)
            throw std::runtime_error("routed expert gate dot mismatch at row "+std::to_string(r));
    }
}
VkDescriptorSet bind_buffers(bandwidth::Sweep &stage,const Buffer &src,VkDeviceSize src_bytes,
                             const Buffer &dst,VkDeviceSize dst_bytes) {
    VkDescriptorSetAllocateInfo a{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    a.descriptorPool=stage.pool; a.descriptorSetCount=1; a.pSetLayouts=&stage.layout;
    VkDescriptorSet set;
    check(vkAllocateDescriptorSets(stage.v.d,&a,&set),"activation descriptor allocation");
    VkDescriptorBufferInfo info[2]={{src.buf,0,src_bytes},{dst.buf,0,dst_bytes}};
    VkWriteDescriptorSet writes[2]{};
    for(unsigned j=0;j<2;j++) {
        writes[j].sType=VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET; writes[j].dstSet=set; writes[j].dstBinding=j;
        writes[j].descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; writes[j].descriptorCount=1; writes[j].pBufferInfo=&info[j];
    }
    vkUpdateDescriptorSets(stage.v.d,2,writes,0,nullptr);
    return set;
}
void dispatch(VkCommandBuffer cmd,const bandwidth::Sweep &stage,VkDescriptorSet set,uint32_t groups,uint32_t nonce) {
    vkCmdBindPipeline(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,stage.pipeline);
    vkCmdBindDescriptorSets(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,stage.pl,0,1,&set,0,nullptr);
    vkCmdPushConstants(cmd,stage.pl,VK_SHADER_STAGE_COMPUTE_BIT,0,sizeof(nonce),&nonce);
    vkCmdDispatch(cmd,groups,1,1);
}
void trial(Device &v,bandwidth::Sweep &pull,bandwidth::Sweep &consume,const Fixture &data,
           const std::string &source,const std::string &reader) {
    const uint32_t nonce=source==reader?0x8b029cf3u:0xde39a1f7u;
    std::cout<<"activation_trial source="<<source<<" reader="<<reader<<" setup=cpu_to_owned_drm_vram"
             <<" mode="<<(source==reader?"local_control":"remote_pull")<<std::endl;
    Owner owner; owner.create(source);
    require(owner.bo.size>=payload_bytes,"owner allocation too small");
    owner.write(data.inputs.data(),payload_bytes);
    // Remove the process's CPU mapping before import and before either shader is recorded.
    syscheck(munmap(owner.mapped,owner.bo.size),"unmap owner after preload"); owner.mapped=MAP_FAILED;
    Buffer imported(v),local(v),result(v),readback(v);
    imported.init(usage,0,owner.dma.fd,owner.bo.size,payload_bytes);
    local.init(usage,VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT,-1,0,2*payload_bytes);
    result.init(usage|VK_BUFFER_USAGE_TRANSFER_SRC_BIT,VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT,-1,0,witness_bytes);
    readback.init(VK_BUFFER_USAGE_TRANSFER_DST_BIT,VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT|VK_MEMORY_PROPERTY_HOST_COHERENT_BIT,
                  -1,0,witness_bytes);
    auto pull_set=bind_buffers(pull,imported,payload_bytes,local,payload_bytes);
    auto consume_set=bind_buffers(consume,local,2*payload_bytes,result,witness_bytes);
    VkCommandBuffer cmd=pull.cmd;
    check(vkResetCommandBuffer(cmd,0),"reset activation commands");
    VkCommandBufferBeginInfo begin{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    check(vkBeginCommandBuffer(cmd,&begin),"begin activation commands");
    // One immutable upload of the consumer's weights. The command carries no captured activations.
    static_assert(payload_bytes<=65536);
    vkCmdUpdateBuffer(cmd,local.buf,payload_bytes,payload_bytes,data.weights.data());
    vkCmdFillBuffer(cmd,result.buf,0,witness_bytes,guard);
    constexpr uint32_t local_family=VK_QUEUE_FAMILY_IGNORED;
    constexpr auto comp=VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, trans=VK_PIPELINE_STAGE_TRANSFER_BIT;
    barrier(cmd,local.buf,local_family,local_family,VK_ACCESS_TRANSFER_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
            trans,comp,2*payload_bytes);
    barrier(cmd,result.buf,local_family,local_family,VK_ACCESS_TRANSFER_WRITE_BIT,VK_ACCESS_SHADER_WRITE_BIT,
            trans,comp,witness_bytes);
    barrier(cmd,imported.buf,local_family,local_family,VK_ACCESS_HOST_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
            VK_PIPELINE_STAGE_HOST_BIT,comp,payload_bytes);
    const char *setting=std::getenv("M10_ACTIVATION_TIMESTAMPS");
    const bool timed=setting && std::string(setting)=="1";
    if(timed) {
        require(pull.query && pull.valid_bits && pull.period>0,"receiver compute queue lacks GPU timestamps");
        vkCmdResetQueryPool(cmd,pull.query,0,2);
        // A bottom-of-pipe sample completes command setup before starting the interval.
        // The following execution dependency holds the pull shader behind the sample.
        vkCmdWriteTimestamp(cmd,VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,pull.query,0);
        vkCmdPipelineBarrier(cmd,VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,comp,0,0,nullptr,0,nullptr,0,nullptr);
    }
    dispatch(cmd,pull,pull_set,rows*width/128u,nonce);
    if(timed) {
        vkCmdWriteTimestamp(cmd,VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,pull.query,1);
        // Exclude the dot-product dispatch and host witness readback from the measured interval.
        vkCmdPipelineBarrier(cmd,VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,comp,0,0,nullptr,0,nullptr,0,nullptr);
    }
    barrier(cmd,local.buf,local_family,local_family,VK_ACCESS_SHADER_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
            comp,comp,payload_bytes);
    dispatch(cmd,consume,consume_set,rows,nonce);
    // Readback includes untouched guard words originally written by vkCmdFillBuffer.
    barrier(cmd,result.buf,local_family,local_family,VK_ACCESS_SHADER_WRITE_BIT|VK_ACCESS_TRANSFER_WRITE_BIT,
            VK_ACCESS_TRANSFER_READ_BIT,comp|trans,trans,witness_bytes);
    VkBufferCopy copy{0,0,witness_bytes}; vkCmdCopyBuffer(cmd,result.buf,readback.buf,1,&copy);
    barrier(cmd,readback.buf,local_family,local_family,VK_ACCESS_TRANSFER_WRITE_BIT,VK_ACCESS_HOST_READ_BIT,
            trans,VK_PIPELINE_STAGE_HOST_BIT,witness_bytes);
    check(vkEndCommandBuffer(cmd),"end activation commands");
    check(vkResetFences(v.d,1,&pull.fence),"reset activation fence");
    VkSubmitInfo submit{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    submit.commandBufferCount=1; submit.pCommandBuffers=&cmd;
    check(vkQueueSubmit(v.q,1,&submit,pull.fence),"submit activation pair");
    wait_dispatch(v,pull.fence);
    void *mapped=nullptr;
    check(vkMapMemory(v.d,readback.mem,0,witness_bytes,0,&mapped),"activation witness readback");
    Cleanup map;
    map.actions.push_back([&]{vkUnmapMemory(v.d,readback.mem);});
    verify(data,static_cast<const uint32_t *>(mapped),nonce);
    if(timed) {
        uint64_t ticks[2]{};
        check(vkGetQueryPoolResults(v.d,pull.query,0,2,sizeof(ticks),ticks,sizeof(ticks[0]),VK_QUERY_RESULT_64_BIT),
              "activation pull GPU timestamps");
        uint64_t delta=ticks[1]-ticks[0];
        if(pull.valid_bits<64) delta&=(UINT64_C(1)<<pull.valid_bits)-1;
        require(delta!=0,"zero activation timestamp interval");
        double ns=double(delta)*pull.period;
        std::cout<<std::setprecision(10)<<"activation_pull_clock source="<<source<<" reader="<<reader
                 <<" start_ticks="<<ticks[0]<<" stop_ticks="<<ticks[1]<<" valid_bits="<<pull.valid_bits
                 <<" period_ns="<<pull.period<<" delta_ns="<<ns<<" payload_bytes="<<payload_bytes
                 <<" payload_GB_per_s="<<payload_bytes/ns
                 <<" scope=single_pull_shader_including_reader_vram_write dispatches=1 consumer_excluded=1"<<std::endl;
    }
    std::cout<<"PASS activation_trial source="<<source<<" reader="<<reader<<" checked_words="<<rows*width
             <<" checked_routed_gate_dots="<<rows<<" checked_guards="<<2*rows
             <<" source_cpu_unmapped_before_import=1 gpu_dispatches=2 source_gpu_produced=0"<<std::endl;
}
void run(VkPhysicalDevice pd,const std::string &source,const std::string &reader,
         const std::vector<uint32_t> &pull_spv,const std::vector<uint32_t> &consume_spv,const char *fixture) {
    auto samples=load(fixture);
    Device v; v.open(pd,true);
    bandwidth::Sweep pull(v),consume(v); pull.init(pull_spv); consume.init(consume_spv);
    trial(v,pull,consume,samples,reader,reader);
    trial(v,pull,consume,samples,source,reader);
    std::cout<<"PASS activation local_control=1 remote_pull=1 source="<<source<<" reader="<<reader<<std::endl;
}
}
