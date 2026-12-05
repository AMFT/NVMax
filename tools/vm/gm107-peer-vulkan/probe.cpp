// Standalone Linux Vulkan 1.1/DRM test. Run only on explicitly selected M10s.
#include <vulkan/vulkan.h>
#include <drm.h>
#include <drm_mode.h>
#include <linux/dma-buf.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <algorithm>
#include <array>
#include <memory>
#include <emmintrin.h>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <exception>
#include <mutex>
#include <thread>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <filesystem>
#include <functional>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

constexpr unsigned words = 64;
constexpr VkDeviceSize bytes = words * sizeof(uint32_t);
constexpr auto handle_type = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;
constexpr VkBufferUsageFlags usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT;
using Words = std::array<uint32_t, words>;

struct Unsupported : std::runtime_error { using std::runtime_error::runtime_error; };
void check(VkResult result, const char *step) {
    if (result != VK_SUCCESS) throw std::runtime_error(std::string(step) + " VkResult=" + std::to_string(result));
}
void syscheck(int result, const char *step) {
    if (result < 0) throw std::runtime_error(std::string(step) + ": " + std::strerror(errno));
}
void require(bool value, const std::string &reason) {
    if (!value) throw Unsupported(reason);
}
struct Cleanup {
    std::vector<std::function<void()>> actions;
    ~Cleanup() { for (auto it = actions.rbegin(); it != actions.rend(); ++it) (*it)(); }
};
struct Fd {
    int fd = -1;
    ~Fd() { if (fd >= 0) close(fd); }
};
Words pattern(uint32_t seed) {
    Words data;
    for (unsigned i=0; i<words; ++i) data[i] = seed ^ (0x85ebca6bu * (i+7));
    return data;
}
uint32_t transformed(uint32_t value, uint32_t i) {
    return (value ^ (0x9e3779b9u * (i+1))) + 0x5bd1e995u;
}
std::string bdf(const VkPhysicalDevicePCIBusInfoPropertiesEXT &p) {
    char s[32];
    snprintf(s,sizeof(s),"%04x:%02x:%02x.%x",p.pciDomain,p.pciBus,p.pciDevice,p.pciFunction);
    return s;
}
std::string file_text(const std::string &path) {
    std::ifstream f(path);
    std::string s;
    if (!std::getline(f,s)) throw std::runtime_error("read " + path);
    return s;
}
void check_m10(const std::string &id) {
    unsigned domain,bus,dev,fn;
    char tail;
    require(std::sscanf(id.c_str(),"%4x:%2x:%2x.%1x%c",&domain,&bus,&dev,&fn,&tail)==4 &&
            id.size()==12 && dev<32 && fn<8,"expected a full PCI bus address");
    auto path = "/sys/bus/pci/devices/" + id;
    require(file_text(path+"/vendor")=="0x10de" && file_text(path+"/device")=="0x13bd","not a Tesla M10");
}
template<class T> T proc(VkDevice dev, const char *name) {
    T result = reinterpret_cast<T>(vkGetDeviceProcAddr(dev,name));
    require(result != nullptr, std::string("missing device entrypoint ") + name);
    return result;
}
bool has_ext(VkPhysicalDevice pd, const char *name) {
    uint32_t n=0;
    check(vkEnumerateDeviceExtensionProperties(pd,nullptr,&n,nullptr),"extension count");
    std::vector<VkExtensionProperties> props(n);
    check(vkEnumerateDeviceExtensionProperties(pd,nullptr,&n,props.data()),"extensions");
    for (auto &p:props) if (!std::strcmp(p.extensionName,name)) return true;
    return false;
}
struct Device {
    VkDevice d{};
    VkPhysicalDevice pd{};
    VkPhysicalDeviceMemoryProperties mem{};
    VkQueue q{};
    uint32_t family=UINT32_MAX;
    ~Device() { if(d) vkDestroyDevice(d,nullptr); }
    void open(VkPhysicalDevice physical, bool external) {
        pd = physical;
        uint32_t n=0;
        vkGetPhysicalDeviceQueueFamilyProperties(pd,&n,nullptr);
        std::vector<VkQueueFamilyProperties> families(n);
        vkGetPhysicalDeviceQueueFamilyProperties(pd,&n,families.data());
        for (uint32_t i=0; i<n; ++i)
            if (families[i].queueFlags & VK_QUEUE_COMPUTE_BIT) { family=i; break; }
        require(family!=UINT32_MAX,"no compute queue");
        std::vector<const char*> exts;
        if (external) {
            exts={VK_KHR_EXTERNAL_MEMORY_FD_EXTENSION_NAME,VK_EXT_EXTERNAL_MEMORY_DMA_BUF_EXTENSION_NAME};
            for(auto e:exts) require(has_ext(pd,e),std::string("missing ")+e);
        }
        float priority=0.25f;
        VkDeviceQueueCreateInfo qi{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
        qi.queueFamilyIndex=family; qi.queueCount=1; qi.pQueuePriorities=&priority;
        VkDeviceCreateInfo ci{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
        ci.queueCreateInfoCount=1; ci.pQueueCreateInfos=&qi;
        ci.enabledExtensionCount=exts.size(); ci.ppEnabledExtensionNames=exts.data();
        check(vkCreateDevice(pd,&ci,nullptr,&d),"vkCreateDevice");
        vkGetDeviceQueue(d,family,0,&q);
        vkGetPhysicalDeviceMemoryProperties(pd,&mem);
    }
    uint32_t type(uint32_t bits,VkMemoryPropertyFlags required) const {
        for(uint32_t i=0;i<mem.memoryTypeCount;i++)
            if ((bits & (1u<<i)) && (mem.memoryTypes[i].propertyFlags & required)==required) return i;
        throw Unsupported("no compatible memory type bits="+std::to_string(bits));
    }
};
struct Buffer {
    Device &v;
    VkBuffer buf{};
    VkDeviceMemory mem{};
    explicit Buffer(Device &v):v(v){}
    ~Buffer(){ if(buf) vkDestroyBuffer(v.d,buf,nullptr); if(mem) vkFreeMemory(v.d,mem,nullptr); }
    void init(VkBufferUsageFlags flags, VkMemoryPropertyFlags required, int fd=-1, uint64_t size=0,
              VkDeviceSize requested=bytes) {
        VkExternalMemoryBufferCreateInfo ext{VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_BUFFER_CREATE_INFO};
        ext.handleTypes=handle_type;
        VkBufferCreateInfo b{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
        b.size=requested; b.usage=flags; b.sharingMode=VK_SHARING_MODE_EXCLUSIVE;
        b.pNext=(fd<0)?nullptr:&ext;
        check(vkCreateBuffer(v.d,&b,nullptr,&buf),"vkCreateBuffer");
        VkMemoryRequirements req{};
        vkGetBufferMemoryRequirements(v.d,buf,&req);
        VkMemoryAllocateInfo a{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
        Fd copy;
        VkImportMemoryFdInfoKHR import{VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR};
        VkMemoryDedicatedAllocateInfo dedicated{VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO};
        uint32_t bits=req.memoryTypeBits;
        a.allocationSize=req.size;
        if (fd>=0) {
            auto get=proc<PFN_vkGetMemoryFdPropertiesKHR>(v.d,"vkGetMemoryFdPropertiesKHR");
            VkMemoryFdPropertiesKHR props{VK_STRUCTURE_TYPE_MEMORY_FD_PROPERTIES_KHR};
            check(get(v.d,handle_type,fd,&props),"vkGetMemoryFdPropertiesKHR");
            bits &= props.memoryTypeBits;
            std::cout<<"import fd_type_bits="<<props.memoryTypeBits<<" buffer_type_bits="<<req.memoryTypeBits
                     <<" allocation_bytes="<<size<<std::endl;
            require(req.size<=size,"producer allocation smaller than import requirements");
            copy.fd=fcntl(fd,F_DUPFD_CLOEXEC,0); syscheck(copy.fd,"dup dma-buf");
            import.handleType=handle_type; import.fd=copy.fd; import.pNext=&dedicated;
            dedicated.buffer=buf; a.pNext=&import; a.allocationSize=size;
        }
        a.memoryTypeIndex=v.type(bits,required);
        check(vkAllocateMemory(v.d,&a,nullptr,&mem),"vkAllocateMemory");
        copy.fd=-1; // after successful import the driver owns the duplicate
        check(vkBindBufferMemory(v.d,buf,mem,0),"vkBindBufferMemory");
    }
};
struct Owner {
    Fd card, dma;
    drm_mode_create_dumb bo{};
    void *mapped=MAP_FAILED;
    ~Owner() {
        if(mapped!=MAP_FAILED) munmap(mapped,bo.size);
        if(bo.handle) {
            drm_mode_destroy_dumb destroy{}; destroy.handle=bo.handle;
            ioctl(card.fd,DRM_IOCTL_MODE_DESTROY_DUMB,&destroy);
        }
    }
    void create(const std::string &id, unsigned height=64) {
        std::string path;
        for (const auto &entry : std::filesystem::directory_iterator("/sys/bus/pci/devices/"+id+"/drm")) {
            const auto name=entry.path().filename().string();
            if(name.rfind("card",0)==0 && name.size()>4 && name.find_first_not_of("0123456789",4)==std::string::npos)
                path="/dev/dri/"+name;
        }
        require(!path.empty(),"no primary DRM node for owner");
        card.fd=open(path.c_str(),O_RDWR|O_CLOEXEC); syscheck(card.fd,"open DRM owner");
        bo.width=256; bo.height=height; bo.bpp=32;
        syscheck(ioctl(card.fd,DRM_IOCTL_MODE_CREATE_DUMB,&bo),"DRM_IOCTL_MODE_CREATE_DUMB");
        require(bo.size>=bytes && bo.size<=4*1024*1024,"unexpected dumb buffer size");
        drm_prime_handle ph{}; ph.handle=bo.handle; ph.flags=DRM_CLOEXEC|DRM_RDWR; ph.fd=-1;
        syscheck(ioctl(card.fd,DRM_IOCTL_PRIME_HANDLE_TO_FD,&ph),"DRM_IOCTL_PRIME_HANDLE_TO_FD");
        dma.fd=ph.fd;
        drm_mode_map_dumb md{}; md.handle=bo.handle;
        syscheck(ioctl(card.fd,DRM_IOCTL_MODE_MAP_DUMB,&md),"DRM_IOCTL_MODE_MAP_DUMB");
        mapped=mmap(nullptr,bo.size,PROT_READ|PROT_WRITE,MAP_SHARED,card.fd,md.offset);
        if(mapped==MAP_FAILED) syscheck(-1,"mmap own DRM allocation");
        std::cout<<"owner_created bdf="<<id<<" drm_allocation_bytes="<<bo.size<<std::endl;
    }
    void write(const uint32_t *data, size_t length) {
        require(length<=bo.size,"payload exceeds owner allocation");
        dma_buf_sync s{};
        s.flags=DMA_BUF_SYNC_START|DMA_BUF_SYNC_WRITE;
        syscheck(ioctl(dma.fd,DMA_BUF_IOCTL_SYNC,&s),"start cpu access");
        std::memcpy(mapped,data,length);
        // Order writes to the owner's write-combined VRAM mapping before ending CPU access.
        _mm_sfence();
        s.flags=DMA_BUF_SYNC_END|DMA_BUF_SYNC_WRITE;
        syscheck(ioctl(dma.fd,DMA_BUF_IOCTL_SYNC,&s),"end cpu access");
    }
    void write(const Words &p) { write(p.data(),bytes); }
};
void barrier(VkCommandBuffer cmd,VkBuffer buffer,uint32_t from,uint32_t to,
             VkAccessFlags src,VkAccessFlags dst,VkPipelineStageFlags before,VkPipelineStageFlags after,
             VkDeviceSize length=bytes) {
    VkBufferMemoryBarrier b{VK_STRUCTURE_TYPE_BUFFER_MEMORY_BARRIER};
    b.srcAccessMask=src; b.dstAccessMask=dst; b.srcQueueFamilyIndex=from; b.dstQueueFamilyIndex=to;
    b.buffer=buffer; b.size=length;
    vkCmdPipelineBarrier(cmd,before,after,0,0,nullptr,1,&b,0,nullptr);
}

using Vector = std::array<uint32_t,8>;
Words matrix_weights(uint32_t seed) {
    auto w=pattern(seed);
    for (auto &value:w) value=(value>>12)%97;
    return w;
}
Vector vector_for(unsigned reader) {
    Vector x{};
    for(unsigned i=0;i<x.size();i++) x[i]=(reader+1)*(i+1)+reader;
    return x;
}
Vector reference_product(const Words &weights,const Vector &x) {
    Vector y{};
    for(unsigned row=0;row<y.size();row++)
    {
        int64_t sum=0;
        for(unsigned col=0;col<x.size();col++) {
            int32_t weight;
            std::memcpy(&weight,&weights[row*x.size()+col],sizeof(weight));
            sum+=int64_t(weight)*x[col];
        }
        y[row]=static_cast<uint32_t>(sum);
    }
    return y;
}

// Two independent host submissions. A failed worker wakes its partner.
struct Pair {
    std::mutex lock;
    std::condition_variable changed;
    unsigned count=0, generation=0;
    std::exception_ptr first_error;
    const std::array<Words,2> *real_weights=nullptr;
    void fail(std::exception_ptr error) {
        std::lock_guard<std::mutex> guard(lock);
        if(!first_error) first_error=error;
        changed.notify_all();
    }
    void meet() {
        std::unique_lock<std::mutex> guard(lock);
        if(first_error) std::rethrow_exception(first_error);
        const unsigned initial=generation;
        if(++count==2) {
            count=0; ++generation; changed.notify_all();
        } else if(!changed.wait_for(guard,std::chrono::seconds(15),
                                    [&]{return generation!=initial || first_error!=nullptr;})) {
            throw std::runtime_error("timed out coordinating matvec workers");
        }
        if(first_error) std::rethrow_exception(first_error);
    }
};
void wait_dispatch(Device &v,VkFence fence) {
    auto result=vkWaitForFences(v.d,1,&fence,VK_TRUE,5000000000ull);
    if(result!=VK_SUCCESS) {
        std::cerr<<"ERROR GPU fence VkResult="<<result<<std::endl;
        std::_Exit(1);
    }
}
void make_compute_pipeline(Device &v,const std::vector<uint32_t> &spv,uint32_t push_bytes,Cleanup &scope,
                           VkDescriptorSetLayout &layout,VkPipelineLayout &pl,VkPipeline &pipeline) {
    VkShaderModuleCreateInfo sm{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
    sm.codeSize=spv.size()*4; sm.pCode=spv.data();
    VkShaderModule shader;
    check(vkCreateShaderModule(v.d,&sm,nullptr,&shader),"create shader");
    scope.actions.push_back([&v,shader]{vkDestroyShaderModule(v.d,shader,nullptr);});
    VkDescriptorSetLayoutBinding bindings[2]{};
    for (unsigned i=0;i<2;i++) {
        bindings[i].binding=i; bindings[i].descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
        bindings[i].descriptorCount=1; bindings[i].stageFlags=VK_SHADER_STAGE_COMPUTE_BIT;
    }
    VkDescriptorSetLayoutCreateInfo dl{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    dl.bindingCount=2; dl.pBindings=bindings;
    check(vkCreateDescriptorSetLayout(v.d,&dl,nullptr,&layout),"descriptor layout");
    scope.actions.push_back([&v,layout]{vkDestroyDescriptorSetLayout(v.d,layout,nullptr);});
    VkPipelineLayoutCreateInfo plci{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    plci.setLayoutCount=1; plci.pSetLayouts=&layout;
    VkPushConstantRange vector_range{VK_SHADER_STAGE_COMPUTE_BIT,0,push_bytes};
    if(push_bytes) { plci.pushConstantRangeCount=1; plci.pPushConstantRanges=&vector_range; }
    check(vkCreatePipelineLayout(v.d,&plci,nullptr,&pl),"pipeline layout");
    scope.actions.push_back([&v,pl]{vkDestroyPipelineLayout(v.d,pl,nullptr);});
    VkComputePipelineCreateInfo pci{VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO};
    pci.stage.sType=VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
    pci.stage.stage=VK_SHADER_STAGE_COMPUTE_BIT; pci.stage.module=shader; pci.stage.pName="main"; pci.layout=pl;
    check(vkCreateComputePipelines(v.d,VK_NULL_HANDLE,1,&pci,nullptr,&pipeline),"compute pipeline");
    scope.actions.push_back([&v,pipeline]{vkDestroyPipeline(v.d,pipeline,nullptr);});
}
void run(Device &v, const std::vector<uint32_t> &spv, Owner *owner,
         Pair *pair=nullptr,unsigned role=0) {
    if(owner) {
        VkPhysicalDeviceExternalBufferInfo info{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_BUFFER_INFO};
        info.usage=usage; info.handleType=handle_type;
        VkExternalBufferProperties props{VK_STRUCTURE_TYPE_EXTERNAL_BUFFER_PROPERTIES};
        vkGetPhysicalDeviceExternalBufferProperties(v.pd,&info,&props);
        auto &e=props.externalMemoryProperties;
        std::cout<<"external_memory_features="<<e.externalMemoryFeatures<<std::endl;
        require((e.externalMemoryFeatures&VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT) &&
                (e.compatibleHandleTypes&handle_type),"external storage buffer not importable");
    }
    Buffer input(v),out(v);
    if(owner) input.init(usage,0,owner->dma.fd,owner->bo.size);
    else input.init(usage,VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    out.init(VK_BUFFER_USAGE_STORAGE_BUFFER_BIT,VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT|VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);
    Cleanup scope;
    void *mapped=nullptr;
    check(vkMapMemory(v.d,out.mem,0,bytes,0,&mapped),"map readback");
    scope.actions.push_back([&v,&out]{vkUnmapMemory(v.d,out.mem);});
    VkDescriptorSetLayout layout;
    VkPipelineLayout pl;
    VkPipeline pipeline;
    make_compute_pipeline(v,spv,pair?sizeof(Vector):0,scope,layout,pl,pipeline);
    VkDescriptorPoolSize count{VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,2};
    VkDescriptorPoolCreateInfo dpci{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
    dpci.maxSets=1; dpci.poolSizeCount=1; dpci.pPoolSizes=&count;
    VkDescriptorPool dp;
    check(vkCreateDescriptorPool(v.d,&dpci,nullptr,&dp),"descriptor pool");
    scope.actions.push_back([&v,dp]{vkDestroyDescriptorPool(v.d,dp,nullptr);});
    VkDescriptorSetAllocateInfo dai{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    dai.descriptorPool=dp; dai.descriptorSetCount=1; dai.pSetLayouts=&layout;
    VkDescriptorSet set;
    check(vkAllocateDescriptorSets(v.d,&dai,&set),"descriptor set");
    VkDescriptorBufferInfo bufInfo[2]={{input.buf,0,bytes},{out.buf,0,bytes}};
    VkWriteDescriptorSet w[2]{};
    for(unsigned i=0;i<2;i++) {
        w[i].sType=VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET; w[i].dstSet=set; w[i].dstBinding=i;
        w[i].descriptorCount=1; w[i].descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; w[i].pBufferInfo=&bufInfo[i];
    }
    vkUpdateDescriptorSets(v.d,2,w,0,nullptr);
    VkCommandPoolCreateInfo cpci{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    cpci.flags=VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT; cpci.queueFamilyIndex=v.family;
    VkCommandPool cp;
    check(vkCreateCommandPool(v.d,&cpci,nullptr,&cp),"command pool");
    scope.actions.push_back([&v,cp]{vkDestroyCommandPool(v.d,cp,nullptr);});
    VkCommandBufferAllocateInfo cai{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    cai.commandPool=cp; cai.level=VK_COMMAND_BUFFER_LEVEL_PRIMARY; cai.commandBufferCount=1;
    VkCommandBuffer cmd;
    check(vkAllocateCommandBuffers(v.d,&cai,&cmd),"command buffer");
    VkFenceCreateInfo fci{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VkFence fence;
    check(vkCreateFence(v.d,&fci,nullptr,&fence),"create fence");
    scope.actions.push_back([&v,fence]{vkDestroyFence(v.d,fence,nullptr);});
    const auto x=vector_for(role);
    if(pair) pair->meet(); // Both descriptors refer to the single DRM allocation.
    unsigned round=0;
    for (auto seed : {0x49ade178u,0xbc39d2f5u}) {
        auto data=pair?matrix_weights(seed):pattern(seed);
        if(pair && pair->real_weights) data=(*pair->real_weights)[round];
        std::memset(mapped,0,bytes);
        if(owner && (!pair || role==0)) owner->write(data);
        if(pair) pair->meet(); // Seed is complete; neither worker mutates weights in flight.
        check(vkResetCommandBuffer(cmd,0),"reset commands");
        VkCommandBufferBeginInfo begin{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
        check(vkBeginCommandBuffer(cmd,&begin),"begin commands");
        if(owner) {
            // Only the host wrote the owner object; no scanout or producer GPU queue used it.
            // The compute queue is the first and only queue to own the imported VkBuffer.
            barrier(cmd,input.buf,VK_QUEUE_FAMILY_IGNORED,VK_QUEUE_FAMILY_IGNORED,
                    VK_ACCESS_HOST_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
                    VK_PIPELINE_STAGE_HOST_BIT,VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT);
        } else {
            vkCmdUpdateBuffer(cmd,input.buf,0,bytes,data.data());
            barrier(cmd,input.buf,VK_QUEUE_FAMILY_IGNORED,VK_QUEUE_FAMILY_IGNORED,
                    VK_ACCESS_TRANSFER_WRITE_BIT,VK_ACCESS_SHADER_READ_BIT,
                    VK_PIPELINE_STAGE_TRANSFER_BIT,VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT);
        }
        vkCmdBindPipeline(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,pipeline);
        vkCmdBindDescriptorSets(cmd,VK_PIPELINE_BIND_POINT_COMPUTE,pl,0,1,&set,0,nullptr);
        if(pair) vkCmdPushConstants(cmd,pl,VK_SHADER_STAGE_COMPUTE_BIT,0,sizeof(x),x.data());
        vkCmdDispatch(cmd,1,1,1);
        barrier(cmd,out.buf,VK_QUEUE_FAMILY_IGNORED,VK_QUEUE_FAMILY_IGNORED,VK_ACCESS_SHADER_WRITE_BIT,
                VK_ACCESS_HOST_READ_BIT,VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,VK_PIPELINE_STAGE_HOST_BIT);
        check(vkEndCommandBuffer(cmd),"end commands");
        check(vkResetFences(v.d,1,&fence),"reset fence");
        VkSubmitInfo submit{VK_STRUCTURE_TYPE_SUBMIT_INFO};
        submit.commandBufferCount=1; submit.pCommandBuffers=&cmd;
        if(pair) pair->meet(); // Each thread now owns a fully recorded independent submission.
        check(vkQueueSubmit(v.q,1,&submit,fence),"submit compute");
        if(pair) {
            try { pair->meet(); } // Neither CPU thread waits until both submit calls returned.
            catch(...) { wait_dispatch(v,fence); throw; }
        }
        wait_dispatch(v,fence);
        const auto *got=static_cast<const uint32_t*>(mapped);
        const auto expected_y=reference_product(data,x);
        const unsigned outputs=pair?expected_y.size():words;
        for(unsigned i=0;i<outputs;i++) {
            const auto expected=pair?expected_y[i]:transformed(data[i],i);
            if(got[i]!=expected)
                throw std::runtime_error("shader mismatch role="+std::to_string(role)+" index="+std::to_string(i)+
                                         " got="+std::to_string(got[i])+" expected="+std::to_string(expected));
        }
        if(pair) {
            {
                std::lock_guard<std::mutex> guard(pair->lock);
                std::cout<<"matvec_verified role="<<(role?"remote":"owner")<<" round="<<round
                         <<" outputs="<<outputs<<" result=";
                for(unsigned i=0;i<outputs;i++) std::cout<<(i?",":"")<<static_cast<int32_t>(got[i]);
                std::cout<<std::endl;
            }
            pair->meet(); // Both reads and fences complete before any rewrite.
        } else std::cout<<"shader_verified seed="<<seed<<" checked_words="<<words<<std::endl;
        ++round;
    }
}
void dual_matvec(VkPhysicalDevice local,VkPhysicalDevice remote,Owner &weights,
                 const std::vector<uint32_t> &spv,const std::array<Words,2> *real_weights) {
    Pair pair;
    pair.real_weights=real_weights;
    auto worker=[&](VkPhysicalDevice pd,unsigned role) {
        try {
            Device v; v.open(pd,true);
            run(v,spv,&weights,&pair,role);
        } catch(...) { pair.fail(std::current_exception()); }
    };
    std::thread local_worker(worker,local,0);
    worker(remote,1); // The calling thread owns the remote reader.
    local_worker.join();
    if(pair.first_error) std::rethrow_exception(pair.first_error);
}

std::array<Words,2> read_weights(const char *path) {
    std::array<Words,2> matrices{};
    std::ifstream f(path,std::ios::binary);
    for (auto &matrix:matrices) {
        for(auto &v:matrix) {
            unsigned char b[4];
            if(!f.read(reinterpret_cast<char*>(b),sizeof(b)))
                throw std::runtime_error("expected two 8x8 signed little-endian int32 matrices");
            v=uint32_t(b[0]) | (uint32_t(b[1])<<8) | (uint32_t(b[2])<<16) | (uint32_t(b[3])<<24);
            const int32_t sv=static_cast<int32_t>(v);
            if (sv < -127 || sv > 127) throw std::runtime_error("weight outside signed 8-bit test range");
        }
        if(reference_product(matrix,vector_for(0))==reference_product(matrix,vector_for(1)))
            throw std::runtime_error("weight slice does not distinguish the two input vectors");
    }
    if(f.peek()!=EOF || matrices[0]==matrices[1]) throw std::runtime_error("expected distinct 256-byte slices");
    return matrices;
}

std::vector<uint32_t> read_spv(const char *name) {
    std::ifstream f(name,std::ios::binary|std::ios::ate);
    if(!f) throw std::runtime_error("cannot open shader");
    auto size=static_cast<std::streamoff>(f.tellg());
    if(size<=0 || size>65536 || size%4) throw std::runtime_error("invalid shader size");
    std::vector<uint32_t> code(size/4);
    f.seekg(0);
    if(!f.read(reinterpret_cast<char*>(code.data()),size) || code[0]!=0x07230203)
        throw std::runtime_error("bad SPIR-V");
    return code;
}
int group_features(VkInstance instance, VkPhysicalDevice owner, VkPhysicalDevice reader) {
    uint32_t count=0;
    check(vkEnumeratePhysicalDeviceGroups(instance,&count,nullptr),"group count");
    std::vector<VkPhysicalDeviceGroupProperties> groups(count);
    for (auto &g:groups) g.sType=VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_GROUP_PROPERTIES;
    check(vkEnumeratePhysicalDeviceGroups(instance,&count,groups.data()),"groups");
    for (auto &g:groups) {
        bool found_owner=false,found_reader=false;
        for(uint32_t i=0;i<g.physicalDeviceCount;++i) {
            found_owner |= g.physicalDevices[i]==owner;
            found_reader |= g.physicalDevices[i]==reader;
        }
        if(found_owner || found_reader)
            std::cout<<"group_size="<<g.physicalDeviceCount<<" includes_owner="<<found_owner
                     <<" includes_reader="<<found_reader<<std::endl;
        if(!found_owner || !found_reader) continue;
        // Request exactly these two group members; 0 is the reader and 1 the owner.
        VkPhysicalDevice members[]={reader,owner};
        VkDeviceGroupDeviceCreateInfo gc{VK_STRUCTURE_TYPE_DEVICE_GROUP_DEVICE_CREATE_INFO};
        gc.physicalDeviceCount=2; gc.pPhysicalDevices=members;
        uint32_t nq=0;
        vkGetPhysicalDeviceQueueFamilyProperties(reader,&nq,nullptr);
        std::vector<VkQueueFamilyProperties> queues(nq);
        vkGetPhysicalDeviceQueueFamilyProperties(reader,&nq,queues.data());
        uint32_t family=0;
        while(family<nq && !(queues[family].queueFlags&VK_QUEUE_COMPUTE_BIT)) ++family;
        require(family<nq,"group has no compute queue");
        float priority=0.25f;
        VkDeviceQueueCreateInfo qi{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
        qi.queueCount=1; qi.pQueuePriorities=&priority; qi.queueFamilyIndex=family;
        VkDeviceCreateInfo ci{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
        ci.pNext=&gc; ci.queueCreateInfoCount=1; ci.pQueueCreateInfos=&qi;
        VkDevice device;
        check(vkCreateDevice(reader,&ci,nullptr,&device),"create two-GPU logical device");
        VkPhysicalDeviceMemoryProperties memory{};
        vkGetPhysicalDeviceMemoryProperties(reader,&memory);
        bool possible=false;
        for(uint32_t heap=0;heap<memory.memoryHeapCount;++heap) {
            auto hf=memory.memoryHeaps[heap].flags;
            const auto local_instances=VK_MEMORY_HEAP_DEVICE_LOCAL_BIT|VK_MEMORY_HEAP_MULTI_INSTANCE_BIT;
            if((hf&local_instances)!=local_instances) continue;
            VkPeerMemoryFeatureFlags features=0;
            vkGetDeviceGroupPeerMemoryFeatures(device,heap,0,1,&features);
            std::cout<<"device_local_multi_instance_heap="<<heap<<" peer_feature_mask="<<features<<std::endl;
            possible |= (features&VK_PEER_MEMORY_FEATURE_GENERIC_SRC_BIT)!=0;
        }
        vkDestroyDevice(device,nullptr);
        std::cout<<"group_generic_src="<<possible<<" remote_kernel_launched=0"<<std::endl;
        return possible?0:77;
    }
    std::cout<<"BLOCKED no common physical device group; remote_kernel_launched=0"<<std::endl;
    return 77;
}

#include "bandwidth.hpp"
#include "peer-write.hpp"
#include "activation.hpp"

int main(int argc,char **argv) {
    if(argc==2 && std::string(argv[1])=="--selftest") {
        auto a=pattern(0x49ade178u), b=pattern(0xbc39d2f5u);
        for(unsigned i=0;i<words;i++)
            if(a[i]==b[i] || transformed(a[i],i)==transformed(b[i],i)) return 1;
        const auto w=matrix_weights(0x49ade178u);
        Words identity{};
        for(unsigned i=0;i<8;i++) identity[8*i+i]=1;
        if(reference_product(identity,vector_for(0))!=vector_for(0) ||
           reference_product(w,vector_for(0))==reference_product(w,vector_for(1)) ||
           reference_product(w,vector_for(0))==reference_product(matrix_weights(0xbc39d2f5u),vector_for(0)))
            return 1;
        if(peer_write::expected(0,1)!=0x51ed270cu || peer_write::expected(1,0)!=0xf024a0c4u) return 1;
        std::cout<<"PASS cpu_store_reference gpu_commands=0"<<std::endl;
        const auto scan=bandwidth::reference(bandwidth::fixture(),0xa27d23f1u);
        if(scan.size()!=131072 || scan[0]!=1273059311u || scan[16383]!=2932739418u ||
           scan[49252]!=4057550391u || scan.back()!=3196183449u) return 1;
        std::cout<<"PASS cpu_bandwidth_reference bytes=8388608 witnesses=131072 gpu_commands=0"<<std::endl;
        std::cout<<"PASS cpu_pattern_control words=64 gpu_commands=0"<<std::endl; return 0;
    }
    if(argc!=5 && argc!=6) {std::cerr<<"usage: gm107-vk-peer shader.spv owner-BDF shader-BDF native|dmabuf|groups|matvec|bandwidth|peer-write|activation [fixture.bin]\n";return 2;}
    try {
        std::string owner=argv[2], reader=argv[3],mode=argv[4];
        require(mode=="native" || mode=="dmabuf" || mode=="groups" || mode=="matvec" || mode=="bandwidth" || mode=="peer-write" || mode=="activation","unknown probe mode");
        require(mode=="activation" ? argc==6 : (argc==5 || mode=="matvec"),"unexpected or missing fixture argument");
        check_m10(owner); check_m10(reader);
        if(mode=="native") require(owner==reader,"native test requires one identical BDF");
        if(mode=="groups" || mode=="matvec" || mode=="bandwidth" || mode=="peer-write" || mode=="activation") require(owner!=reader,"test requires two distinct BDFs");
        std::cout<<"owner="<<owner<<" reader="<<reader<<" mode="<<mode<<std::endl;
        VkApplicationInfo ai{VK_STRUCTURE_TYPE_APPLICATION_INFO}; ai.apiVersion=VK_API_VERSION_1_1;
        VkInstanceCreateInfo ci{VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO}; ci.pApplicationInfo=&ai;
        VkInstance instance;
        check(vkCreateInstance(&ci,nullptr,&instance),"vkCreateInstance");
        Cleanup scope;
        scope.actions.push_back([instance]{vkDestroyInstance(instance,nullptr);});
        uint32_t n=0;
        check(vkEnumeratePhysicalDevices(instance,&n,nullptr),"physical device count");
        std::vector<VkPhysicalDevice> devices(n);
        check(vkEnumeratePhysicalDevices(instance,&n,devices.data()),"physical devices");
        VkPhysicalDevice selected{},source{};
        for(auto pd:devices) {
            if(!has_ext(pd,VK_EXT_PCI_BUS_INFO_EXTENSION_NAME)) continue;
            VkPhysicalDevicePCIBusInfoPropertiesEXT pci{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PCI_BUS_INFO_PROPERTIES_EXT};
            VkPhysicalDeviceProperties2 props{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2}; props.pNext=&pci;
            vkGetPhysicalDeviceProperties2(pd,&props);
            if(bdf(pci)==owner && props.properties.vendorID==0x10de && props.properties.deviceID==0x13bd) source=pd;
            if(bdf(pci)==reader && props.properties.vendorID==0x10de && props.properties.deviceID==0x13bd) {
                require(selected==VK_NULL_HANDLE,"ambiguous physical device in Vulkan");
                std::cout<<"reader_verified="<<bdf(pci)<<" name="<<props.properties.deviceName<<std::endl;
                selected=pd;
            }
        }
        require(selected!=VK_NULL_HANDLE,"Vulkan physical M10 BDF unavailable");
        if(mode=="groups") {
            require(source!=VK_NULL_HANDLE,"Vulkan owner BDF unavailable");
            return group_features(instance,source,selected);
        }
        const auto shader=read_spv(argv[1]);
        if(mode=="activation") {
            require(source!=VK_NULL_HANDLE,"Vulkan owner BDF unavailable");
            auto second=std::filesystem::path(argv[1]).parent_path()/"activation-consume.spv";
            activation::run(selected,owner,reader,shader,read_spv(second.c_str()),argv[5]);
            return 0;
        }
        if(mode=="peer-write") {
            require(source!=VK_NULL_HANDLE,"Vulkan owner BDF unavailable");
            peer_write::run(selected,source,reader,owner,shader);
            return 0;
        }
        if(mode=="bandwidth") {
            require(source!=VK_NULL_HANDLE,"Vulkan owner BDF unavailable");
            bandwidth::run(selected,owner,reader,shader);
            return 0;
        }
        if(mode=="matvec") {
            require(source!=VK_NULL_HANDLE,"Vulkan owner BDF unavailable");
            Owner weights; weights.create(owner);
            std::array<Words,2> real{};
            if(argc==6) real=read_weights(argv[5]);
            std::cout<<"weight_source="<<(argc==6?"external_signed_fixture":"synthetic_uint")
                     <<" rows=8 columns=8 vectors=1,2,3,4,5,6,7,8/3,5,7,9,11,13,15,17"<<std::endl;
            dual_matvec(source,selected,weights,shader,argc==6?&real:nullptr);
            std::cout<<"PASS matvec owner="<<owner<<" remote="<<reader
                     <<" allocations=1 rounds=2 distinct_vectors=2 checked_outputs=32 submitted_before_wait=1"<<std::endl;
            return 0;
        }
        Device v; v.open(selected,mode=="dmabuf");
        Owner producer;
        if(mode=="dmabuf") producer.create(owner);
        run(v,shader,mode=="dmabuf"?&producer:nullptr);
        std::cout<<"PASS checked_words=128 owner="<<owner<<" reader="<<reader<<" mode="<<mode<<std::endl;
        return 0;
    } catch(const Unsupported &e) {
        std::cout<<"BLOCKED "<<e.what()<<std::endl; return 77;
    } catch(const std::exception &e) {
        std::cerr<<"ERROR "<<e.what()<<std::endl;return 1;
    }
}
