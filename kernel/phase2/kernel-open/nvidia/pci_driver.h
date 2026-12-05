/* SPDX-License-Identifier: GPL-2.0 */
#ifndef NV_RS_PCI_DRIVER_H
#define NV_RS_PCI_DRIVER_H
enum nv_rs_probe_mode {
    NV_RS_PROBE_NORMAL,
    NV_RS_PROBE_M10_INVENTORY,
    NV_RS_PROBE_M10_UNSUPPORTED,
};

/* M10 has 8 GiB per PCI function. The legacy engine allocator assumes a
 * larger framebuffer and has no verified M10 physical bounds. */
static inline enum nv_rs_probe_mode nv_rs_choose_probe_mode(
    unsigned int vendor, unsigned int device, bool m10_probe_only,
    bool runtime_engines)
{
    if (vendor != 0x10de || device != 0x13bd)
        return NV_RS_PROBE_NORMAL;
    if (m10_probe_only && !runtime_engines)
        return NV_RS_PROBE_M10_INVENTORY;
    return NV_RS_PROBE_M10_UNSUPPORTED;
}

static inline bool nv_rs_is_gm107_boot_id(unsigned int boot0)
{
    return ((boot0 >> 20) & 0x1ff) == 0x117;
}

struct pci_dev;
struct nv_rs_m10_mc_target {
    struct pci_dev *die_pdev;
    unsigned long long bar1_offset;
};

bool nv_rs_is_hypervisor(void);
void nv_rs_pci_fence_wedged_single(struct pci_dev *pdev);
bool nv_rs_m10_can_reset_single_die_bus(struct pci_dev *pdev);
int nv_rs_m10_try_reset_wedged_die_bus(struct pci_dev *pdev);
void nv_rs_m10_set_pex_p2p_enable(bool enable);
bool nv_rs_m10_get_pex_p2p_enable(void);
int nv_rs_m10_pex_acs_acquire(struct pci_dev *pdev);
int nv_rs_m10_pex_acs_release(struct pci_dev *pdev);
int nv_rs_m10_pex_mc_configure(unsigned long long mc_base,
                               unsigned int index_pos,
                               const struct nv_rs_m10_mc_target *targets,
                               unsigned int target_count);
int nv_rs_m10_pex_mc_detach_die(struct pci_dev *pdev);
int nv_rs_m10_pex_mc_teardown(struct pci_dev *pdev);
bool nv_rs_m10_peer_die_is_fenced(struct pci_dev *pdev);
int nv_rs_pci_driver_register(void);
void nv_rs_pci_driver_unregister(void);
#endif
