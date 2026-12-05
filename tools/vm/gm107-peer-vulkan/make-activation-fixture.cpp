// Extract eight actual activation vectors and one routed expert gate projection row per vector.
// Build with the same ggml-base used to read the unsharded GGUF. This reads only the GGUF index and selected rows.
#include "ggml.h"
#include "gguf.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <vector>

static void ensure(bool ok, const char *msg) { if (!ok) throw std::runtime_error(msg); }
template<class T> static void read(std::istream &in, T *dest, size_t count) {
    ensure(bool(in.read(reinterpret_cast<char *>(dest), sizeof(T)*count)), "incomplete source");
}
template<class T> static void write(std::ostream &out, const T *src, size_t count) {
    ensure(bool(out.write(reinterpret_cast<const char *>(src), sizeof(T)*count)), "write failed");
}
int main(int argc, char **argv) {
    try {
        ensure(argc==4,"usage: make-activation-fixture MODEL.gguf reference.bin activation.bin");
        std::ifstream model(argv[1],std::ios::binary), capture(argv[2],std::ios::binary);
        ensure(model.good() && capture.good() && !std::ifstream(argv[3]).good(),"missing input or output exists");
        ggml_context *meta=nullptr;
        auto *index=gguf_init_from_file(argv[1], {true,&meta});
        ensure(index && meta,"GGUF metadata");
        constexpr std::array<uint32_t,8> frames{0,23,47,67,95,119,143,190};
        constexpr uint32_t width=2048, top=10;
        std::ofstream out(argv[3],std::ios::binary);
        write(out,"A80P",4);
        uint32_t geometry[]{1,width,frames.size()}; write(out,geometry,3);
        size_t made=0;
        while(made<frames.size()) {
            char magic[4]; read(capture,magic,4);
            std::array<uint32_t,5> shape{}; read(capture,shape.data(),shape.size());
            auto [seq,layer,d,k,n]=shape;
            ensure(!std::memcmp(magic,"M8Q3",4) && layer<48 && d==width && k==top && n && n<=32,"bad capture");
            std::vector<float> x(n*d);
            std::vector<int32_t> ids(n*k);
            read(capture,x.data(),x.size()); read(capture,ids.data(),ids.size());
            capture.seekg((n*k+n*d)*sizeof(float), std::ios::cur);
            if(seq!=frames[made]) continue;
            uint32_t token=n-1;
            int expert=ids[token*k];
            std::string name="blk."+std::to_string(layer)+".ffn_gate_exps.weight";
            auto id=gguf_find_tensor(index,name.c_str());
            auto *t=ggml_get_tensor(meta,name.c_str());
            ensure(id>=0 && t && t->ne[0]==width && t->ne[1]>0 && t->ne[2]==512 && expert>=0 && expert<512,
                   "invalid routed gate projection");
            uint32_t start=(13*layer+token)%t->ne[1], gate=start;
            size_t stride=ggml_row_size(t->type,width), span=stride*t->ne[1];
            ensure(gguf_get_tensor_size(index,id)==span*512,"unexpected gate layout");
            std::vector<uint8_t> packed(stride);
            std::array<float,width> coeff{};
            auto convert=ggml_get_type_traits(t->type)->to_float;
            ensure(convert,"missing native dequantizer");
            double energy=0, expected=0;
            for(int64_t offset=0;offset<t->ne[1];offset++) {
                gate=(start+offset)%t->ne[1];
                model.seekg(gguf_get_data_offset(index)+gguf_get_tensor_offset(index,id)+span*expert+stride*gate);
                read(model,packed.data(),packed.size());
                convert(packed.data(),coeff.data(),width);
                expected=0; energy=0;
                for(uint32_t i=0;i<width;i++) {
                    double term=double(x[token*d+i])*coeff[i];
                    expected+=term; energy+=std::abs(term);
                }
                ensure(std::isfinite(energy) && std::isfinite(expected),"nonfinite reference");
                if(energy>1e-6 && std::abs(expected)>1e-8) break;
            }
            ensure(energy>1e-6 && std::abs(expected)>1e-8,"all candidate projections are trivial");
            std::cout<<"prepared_cpu_dot="<<expected<<" absolute_products="<<energy<<" ";
            uint32_t tags[]{seq,layer,token,uint32_t(expert),gate};
            write(out,tags,5); write(out,x.data()+token*d,width); write(out,coeff.data(),width);
            std::cout<<"frame="<<seq<<" layer="<<layer<<" token="<<token<<" expert="<<expert<<" gate_row="<<gate<<"\n";
            ++made;
        }
        out.close();
        ensure(out.good(),"close output");
        gguf_free(index); ggml_free(meta);
    } catch(const std::exception &e) { std::cerr<<e.what()<<"\n"; return 1; }
}
