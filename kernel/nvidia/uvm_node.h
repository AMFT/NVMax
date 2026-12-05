/* SPDX-License-Identifier: GPL-2.0 */
#ifndef NV_RS_UVM_NODE_H
#define NV_RS_UVM_NODE_H
struct nv_rs_pci;
void *nv_rs_uvm_maxwell_open(struct nv_rs_pci *pci);
void *nv_rs_uvm_maxwell_table(void *owner, size_t bytes, u64 *dma);
bool nv_rs_uvm_maxwell_write(void *cpu, size_t bytes, u32 index, u64 word);
void nv_rs_uvm_maxwell_free_table(void *owner, size_t bytes, void *cpu, u64 dma);
bool nv_rs_uvm_maxwell_map_ram(void *owner, u64 address, u64 *dma);
bool nv_rs_rmapi_map_uvm_page(void *owner, u64 token, u64 index, u64 *dma);
void nv_rs_uvm_schedule_retirement(void);
bool nv_rs_uvm_maxwell_stopped(void *owner);
void nv_rs_uvm_maxwell_close(void *owner);
int nv_rs_uvm_node_init(void);
void nv_rs_uvm_node_exit(void);
#endif
